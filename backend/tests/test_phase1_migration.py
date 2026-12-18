"""
Phase 1 migration (b7c3d9e1f2a4): upgrade from the previous head with
pre-existing data, no model/migration drift, clean downgrade, re-upgrade.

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

_SEED_PRE_EXISTING = """
import os, sqlalchemy as sa
e = sa.create_engine(os.environ["DATABASE_URL"])
with e.begin() as c:
    c.execute(sa.text("INSERT INTO restaurants (name,address,phone,email,seating_capacity) VALUES ('R','a','p','e@x.com',10)"))
    c.execute(sa.text("INSERT INTO admin_users (key_id,key_hash,label,is_active) VALUES ('k_pre','h','pre-existing',true)"))
    c.execute(sa.text("INSERT INTO admin_restaurant_access (admin_user_id,restaurant_id) SELECT (SELECT max(id) FROM admin_users),(SELECT max(id) FROM restaurants)"))
"""

_CHECK_UPGRADED = """
import os, sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.autogenerate import compare_metadata
from app import models
from app.database import Base
e = sa.create_engine(os.environ["DATABASE_URL"])
with e.connect() as c:
    assert c.execute(sa.text("SELECT role FROM admin_restaurant_access")).scalar() == "owner"
    row = c.execute(sa.text("SELECT email,password_hash,platform_role,key_id FROM admin_users")).one()
    assert tuple(row) == (None, None, None, "k_pre"), row
    diff = compare_metadata(MigrationContext.configure(c), Base.metadata)
    assert not diff, diff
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
    _alembic(env, "upgrade", PREVIOUS_HEAD)
    _python(env, _SEED_PRE_EXISTING)
    _alembic(env, "upgrade", "head")
    assert _alembic(env, "current").strip().endswith(f"{PHASE1_REVISION} (head)")
    assert "OK" in _python(env, _CHECK_UPGRADED)
    _alembic(env, "downgrade", "-1")
    assert "OK" in _python(env, _CHECK_DOWNGRADED)
    _alembic(env, "upgrade", "head")
    assert "OK" in _python(env, _CHECK_UPGRADED)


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
