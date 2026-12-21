"""
Genuinely parallel concurrency tests on PostgreSQL (the production
dialect). SQLite serializes writers, so the SQLite-backed tests elsewhere
prove the logic but not true parallelism; these run N real connections
at once against PostgreSQL's row-level locking.

Only runs when PHASE1_TEST_POSTGRES_URL points at a DISPOSABLE local
PostgreSQL database (its schema is dropped and rebuilt). Otherwise every
test here is reported as SKIPPED — never as passed.
"""

import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest

URL = os.environ.get("PHASE1_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not URL, reason="PHASE1_TEST_POSTGRES_URL not set (disposable local PostgreSQL)")

T0 = datetime(2026, 12, 17, 12, 0, 0)
WORKERS = 12


@pytest.fixture(scope="module")
def pg_sessionmaker(tmp_path_factory):
    import sqlalchemy as sa
    from sqlalchemy.orm import sessionmaker

    engine = sa.create_engine(URL, pool_size=WORKERS + 2, max_overflow=0)
    with engine.begin() as conn:
        conn.execute(sa.text("DROP SCHEMA public CASCADE"))
        conn.execute(sa.text("CREATE SCHEMA public"))
    env = dict(os.environ, DATABASE_URL=URL, GEMINI_API_KEY="AIzaPGTEST", ADMIN_API_KEY="pg-test-admin-key",
               LOG_DIR=str(tmp_path_factory.mktemp("pglogs")))
    result = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                            cwd=Path(__file__).resolve().parent.parent, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-3000:]
    yield sessionmaker(bind=engine, autocommit=False, autoflush=False)
    engine.dispose()


def _queued_row(Session):
    from app import account_provisioning as outbox
    from app import models
    from app.signup_tokens import generate_token

    db = Session()
    try:
        restaurant = models.Restaurant(name="PG", address="", phone="", email="pg@example.com")
        db.add(restaurant)
        db.flush()
        db.add(models.Subscription(restaurant_id=restaurant.id, plan_code="growth", status="active"))
        _, vh = generate_token()
        row = models.PendingSignup(restaurant_id=restaurant.id, owner_email=f"pg-{restaurant.id}@example.com",
                                   email_verification_token_hash=vh, email_verification_expires_at=T0 + timedelta(days=1),
                                   email_verified_at=T0, created_at=T0)
        db.add(row)
        db.flush()
        outbox.queue_activation(db, row, now=T0)
        db.commit()
        return row.id
    finally:
        db.close()


def _race(fn):
    barrier = threading.Barrier(WORKERS)
    results, errors = [], []

    def worker():
        try:
            barrier.wait()
            results.append(fn())
        except Exception as exc:  # surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(WORKERS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    return results


def test_parallel_claims_exactly_one_winner(pg_sessionmaker):
    from app import account_provisioning as outbox

    row_id = _queued_row(pg_sessionmaker)

    def claim():
        db = pg_sessionmaker()
        try:
            return outbox.claim_activation(db, row_id, T0)
        finally:
            db.close()

    leases = _race(claim)
    assert sum(1 for lease in leases if lease) == 1


def test_parallel_expired_lease_reclaims_exactly_one_winner(pg_sessionmaker):
    from app import account_provisioning as outbox

    row_id = _queued_row(pg_sessionmaker)
    db = pg_sessionmaker()
    assert outbox.claim_activation(db, row_id, T0)
    db.close()
    later = T0 + timedelta(seconds=61)

    def reclaim():
        s = pg_sessionmaker()
        try:
            return outbox.claim_activation(s, row_id, later)
        finally:
            s.close()

    assert sum(1 for lease in _race(reclaim) if lease) == 1


def test_parallel_token_consumption_exactly_one_winner(pg_sessionmaker):
    from app import models
    from app.signup_tokens import atomic_consume

    row_id = _queued_row(pg_sessionmaker)
    db = pg_sessionmaker()
    db.query(models.PendingSignup).filter_by(id=row_id).update(
        {"activation_expires_at": T0 + timedelta(days=3)}
    )
    db.commit()
    db.close()

    def consume():
        s = pg_sessionmaker()
        try:
            ok = atomic_consume(s, models.PendingSignup, row_id, "activated_at")
            s.commit()
            return ok
        finally:
            s.close()

    assert sum(1 for ok in _race(consume) if ok) == 1


def test_parallel_unverified_signups_for_one_email_exactly_one_row(pg_sessionmaker):
    from sqlalchemy.exc import IntegrityError
    from app import models
    from app.signup_tokens import generate_token

    email = f"race-{datetime.utcnow().timestamp()}@example.com"

    def insert():
        s = pg_sessionmaker()
        try:
            restaurant = models.Restaurant(name="Race", address="", phone="", email=email)
            s.add(restaurant)
            s.flush()
            _, vh = generate_token()
            s.add(models.PendingSignup(restaurant_id=restaurant.id, owner_email=email,
                                       email_verification_token_hash=vh,
                                       email_verification_expires_at=T0 + timedelta(days=1), created_at=T0))
            s.commit()
            return True
        except IntegrityError:
            s.rollback()
            return False
        finally:
            s.close()

    assert sum(1 for ok in _race(insert) if ok) == 1
