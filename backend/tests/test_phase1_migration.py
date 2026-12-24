"""
Phase 1 migrations — b7c3d9e1f2a4 (foundation) and f3a91c7d2b6e (PR #21
review fixes): upgrade step by step from the previous head with
pre-existing data at each step, no model/migration drift at head, a clean
downgrade of each revision with existing data preserved, and re-upgrade.

Runs Alembic in a subprocess against a throwaway database — never the
suite's own database, and never a remote one. SQLite always runs.
PostgreSQL (the production dialect) runs only when PHASE1_TEST_POSTGRES_URL
points at a DISPOSABLE local database (its tables are dropped); otherwise
that case is reported as skipped, not passed.
"""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
PREVIOUS_HEAD = "e939329b9fc1"
PHASE1_REVISION = "b7c3d9e1f2a4"
REVIEW_FIXES_REVISION = "f3a91c7d2b6e"
BATCH2_REVISION = "c4e8a2d6b1f9"   # activation re-delivery counter (B2-4)
HANDOFF_REVISION = "d7b3f1a9c2e4"  # conversation staff handoff (Receptionist Task 4)
ORDERS_REVISION = "e4a8c2f6b9d1"   # kitchen order management (Receptionist Task 12)
SUPPORT_REVISION = "f5b9d3a7c1e2"  # customer support cases (Receptionist Task 13)
INVENTORY_REVISION = "a6c4e8f2d0b3"  # inventory management (Receptionist Task 14)
MFA_REVISION = "b8e2d4f6a0c1"  # platform admin MFA (Receptionist Task 19)

_SEED_PRE_EXISTING = """
import os, sqlalchemy as sa
e = sa.create_engine(os.environ["DATABASE_URL"])
with e.begin() as c:
    c.execute(sa.text("INSERT INTO restaurants (name,address,phone,email,seating_capacity) VALUES ('R','a','p','e@x.com',10)"))
    c.execute(sa.text("INSERT INTO admin_users (key_id,key_hash,label,is_active) VALUES ('k_pre','h','pre-existing',true)"))
    c.execute(sa.text("INSERT INTO admin_restaurant_access (admin_user_id,restaurant_id) SELECT (SELECT max(id) FROM admin_users),(SELECT max(id) FROM restaurants)"))
"""

_CHECK_PHASE1_DATA = """
import os, sqlalchemy as sa
e = sa.create_engine(os.environ["DATABASE_URL"])
with e.connect() as c:
    assert c.execute(sa.text("SELECT role FROM admin_restaurant_access")).scalar() == "owner"
    row = c.execute(sa.text("SELECT email,password_hash,platform_role,key_id FROM admin_users")).one()
    assert tuple(row) == (None, None, None, "k_pre"), row
print("OK")
"""

# A Phase 1 signup that already exists when the review-fix revision runs.
_SEED_PHASE1_SIGNUP = """
import os, sqlalchemy as sa
e = sa.create_engine(os.environ["DATABASE_URL"])
with e.begin() as c:
    c.execute(sa.text(
        "INSERT INTO pending_signups (restaurant_id, owner_email, email_verification_token_hash,"
        " email_verification_expires_at, activation_status, activation_attempts, activation_outcome_uncertain)"
        " SELECT max(id), 'pre@example.com', 'vhash', '2030-01-01 00:00:00', 'not_needed', 0, false FROM restaurants"))
print("OK")
"""

_CHECK_HEAD = """
import os, sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.autogenerate import compare_metadata
from app import models
from app.database import Base
e = sa.create_engine(os.environ["DATABASE_URL"])
expect_signup = os.environ["EXPECT_PRE_SIGNUP"] == "1"
with e.connect() as c:
    rows = c.execute(sa.text(
        "SELECT owner_email, checkout_reference_hash, checkout_started_at, activation_delivery_seq"
        " FROM pending_signups")).all()
    if expect_signup:
        assert [tuple(r) for r in rows] == [("pre@example.com", None, None, 0)], rows
    assert c.execute(sa.text("SELECT count(*) FROM trusted_devices")).scalar() == 0
    diff = compare_metadata(MigrationContext.configure(c), Base.metadata)
    assert not diff, diff
print("OK")
"""

_SEED_REVIEW_FIX_DATA = """
import os, sqlalchemy as sa
e = sa.create_engine(os.environ["DATABASE_URL"])
with e.begin() as c:
    c.execute(sa.text("UPDATE pending_signups SET checkout_reference_hash='rhash', checkout_started_at='2026-01-01 00:00:00'"))
    c.execute(sa.text(
        "INSERT INTO trusted_devices (admin_user_id, device_hash, expires_at)"
        " SELECT max(id), 'dhash', '2030-01-01 00:00:00' FROM admin_users"))
print("OK")
"""

_CHECK_REVIEW_FIXES_DOWNGRADED = """
import os, sqlalchemy as sa
e = sa.create_engine(os.environ["DATABASE_URL"])
insp = sa.inspect(e)
assert "trusted_devices" not in insp.get_table_names()
cols = [c["name"] for c in insp.get_columns("pending_signups")]
assert "checkout_reference_hash" not in cols and "checkout_started_at" not in cols, cols
with e.connect() as c:
    assert c.execute(sa.text("SELECT owner_email FROM pending_signups")).scalar() == "pre@example.com"
    assert c.execute(sa.text("SELECT key_id FROM admin_users")).scalar() == "k_pre"
print("OK")
"""

_CHECK_DOWNGRADED = """
import os, sqlalchemy as sa
e = sa.create_engine(os.environ["DATABASE_URL"])
insp = sa.inspect(e)
assert not {"pending_signups","admin_sessions","audit_events","password_reset_tokens"} & set(insp.get_table_names())
assert "role" not in [c["name"] for c in insp.get_columns("admin_restaurant_access")]
assert "email" not in [c["name"] for c in insp.get_columns("admin_users")]
with e.connect() as c:
    assert c.execute(sa.text("SELECT count(*) FROM admin_restaurant_access")).scalar() == 1
    assert c.execute(sa.text("SELECT key_id FROM admin_users")).scalar() == "k_pre"
print("OK")
"""


def _env(database_url, tmp_path):
    env = dict(os.environ)
    env.update({
        "DATABASE_URL": database_url,
        "GEMINI_API_KEY": "AIzaMIGRATIONTEST",
        "ADMIN_API_KEY": "migration-test-admin-key",
        "LOG_DIR": str(tmp_path / "logs"),
    })
    return env


def _run(args, env):
    result = subprocess.run(args, cwd=BACKEND_DIR, env=env, capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-4000:]
    return result.stdout


def _alembic(env, *args):
    return _run([sys.executable, "-m", "alembic", *args], env)


def _python(env, code):
    return _run([sys.executable, "-c", textwrap.dedent(code)], env)


def _exercise(database_url, tmp_path):
    env = _env(database_url, tmp_path)
    # Phase 1 foundation over pre-existing (pre-Phase-1) data.
    _alembic(env, "upgrade", PREVIOUS_HEAD)
    _python(env, _SEED_PRE_EXISTING)
    _alembic(env, "upgrade", PHASE1_REVISION)
    assert "OK" in _python(env, _CHECK_PHASE1_DATA)
    # Review fixes over pre-existing Phase 1 data (an in-flight signup).
    _python(env, _SEED_PHASE1_SIGNUP)
    _alembic(env, "upgrade", "head")
    assert _alembic(env, "current").strip().endswith(f"{MFA_REVISION} (head)")
    head_env = dict(env, EXPECT_PRE_SIGNUP="1")
    assert "OK" in _python(head_env, _CHECK_HEAD)
    assert "OK" in _python(env, _CHECK_PHASE1_DATA)
    # Downgrade the review fixes with data in the new columns/table:
    # pre-existing rows survive.
    _python(env, _SEED_REVIEW_FIX_DATA)
    _alembic(env, "downgrade", PHASE1_REVISION)
    assert "OK" in _python(env, _CHECK_REVIEW_FIXES_DOWNGRADED)
    # Re-upgrade, then downgrade all the way to the pre-Phase-1 head.
    _alembic(env, "upgrade", "head")
    assert "OK" in _python(head_env, _CHECK_HEAD)
    _alembic(env, "downgrade", PREVIOUS_HEAD)
    assert "OK" in _python(env, _CHECK_DOWNGRADED)
    _alembic(env, "upgrade", "head")
    assert "OK" in _python(dict(env, EXPECT_PRE_SIGNUP="0"), _CHECK_HEAD)
    assert "OK" in _python(env, _CHECK_PHASE1_DATA)


def test_phase1_migration_on_sqlite(tmp_path):
    _exercise(f"sqlite:///{tmp_path / 'migration.db'}", tmp_path)


def test_phase1_migration_on_postgresql(tmp_path):
    url = os.environ.get("PHASE1_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("PHASE1_TEST_POSTGRES_URL not set (needs a disposable local PostgreSQL database)")
    import sqlalchemy as sa
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        conn.execute(sa.text("DROP SCHEMA public CASCADE"))
        conn.execute(sa.text("CREATE SCHEMA public"))
    engine.dispose()
    _exercise(url, tmp_path)
