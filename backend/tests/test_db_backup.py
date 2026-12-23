"""
Receptionist Task 18 — backup, integrity verification and restore drill
(backend/ops/db_backup.py) against a DISPOSABLE PostgreSQL server only
(PHASE1_TEST_POSTGRES_URL). Each test run creates its own uniquely named
source and drill databases, fills the source with synthetic data through the
real migrations and models, and drops only those databases afterwards.
No real database, backup or customer data is ever touched.
"""

import datetime as dt
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND / "ops"))
import db_backup  # noqa: E402

URL = os.environ.get("PHASE1_TEST_POSTGRES_URL")
PASSPHRASE = "drill-passphrase-" + secrets.token_hex(8)
SECRET_PASSWORD = "Sup3rSecretPw" + secrets.token_hex(4)
needs_pg = pytest.mark.skipif(not URL, reason="PHASE1_TEST_POSTGRES_URL not set (disposable local PostgreSQL)")


def _with_db(url, name, password=None):
    u = urlparse(url)
    netloc = u.netloc
    if password is not None:
        user = (u.username or "postgres")
        host = u.hostname + (f":{u.port}" if u.port else "")
        netloc = f"{user}:{password}@{host}"
    return urlunparse(u._replace(path=f"/{name}", netloc=netloc))


@pytest.fixture(scope="module")
def databases(tmp_path_factory):
    if not URL:
        pytest.skip("PHASE1_TEST_POSTGRES_URL not set (disposable local PostgreSQL)")
    suffix = secrets.token_hex(4)
    names = {"source": f"jantar_backup_src_{suffix}", "drill": f"jantar_restore_drill_{suffix}",
             "drill2": f"jantar_restore_drill2_{suffix}", "real": f"jantar_live_{suffix}"}
    admin = sa.create_engine(URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        for name in names.values():
            conn.execute(sa.text(f'CREATE DATABASE "{name}"'))
    source_url = _with_db(URL, names["source"])
    env = dict(os.environ, DATABASE_URL=source_url, GEMINI_API_KEY="AIzaPGTEST", ADMIN_API_KEY="pg-test-admin-key",
               LOG_DIR=str(tmp_path_factory.mktemp("logs")))
    result = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=BACKEND, env=env,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-2000:]
    _synthetic_data(source_url)
    with sa.create_engine(_with_db(URL, names["real"])).begin() as conn:      # a non-empty, non-drill database
        conn.execute(sa.text("CREATE TABLE keep_me (id int)"))
        conn.execute(sa.text("INSERT INTO keep_me VALUES (1)"))
    yield {k: _with_db(URL, v) for k, v in names.items()} | {"names": names}
    with admin.connect() as conn:
        for name in names.values():
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


def _synthetic_data(url):
    from app import models
    engine = sa.create_engine(url)
    db = sessionmaker(bind=engine)()
    try:
        for i in range(3):
            r = models.Restaurant(name=f"Synthetic {i}", address="1 Test St", phone="0000", email=f"s{i}@example.com")
            db.add(r)
            db.flush()
            db.add(models.MenuItem(restaurant_id=r.id, category="Mains", name="Dish", price=10))
            for b in range(4):
                db.add(models.Booking(restaurant_id=r.id, customer_name="Synthetic Guest", phone="0700",
                                      email="guest@example.com", booking_date=dt.date(2030, 1, 1 + b),
                                      booking_time=dt.time(19, 0), party_size=2))
        db.commit()
    finally:
        db.close()
        engine.dispose()


def _env(monkeypatch, **urls):
    for var, url in urls.items():
        monkeypatch.setenv(var, url)
    monkeypatch.setenv("BACKUP_PASSPHRASE", PASSPHRASE)


@needs_pg
@pytest.mark.parametrize("encrypted", [True, False], ids=["encrypted", "plain"])
def test_backup_verify_and_restore_drill(databases, tmp_path, monkeypatch, encrypted):
    drill = "drill" if encrypted else "drill2"
    _env(monkeypatch, SRC_URL=databases["source"], DRILL_URL=databases[drill])
    passphrase_env = "BACKUP_PASSPHRASE" if encrypted else None
    path = db_backup.backup("SRC_URL", tmp_path, passphrase_env)
    manifest = json.loads(db_backup.manifest_path(path).read_text())
    assert path.name.endswith(".dump.gpg" if encrypted else ".dump") and manifest["encrypted"] is encrypted
    assert manifest["table_row_counts"]["restaurants"] == 3 and manifest["table_row_counts"]["bookings"] == 12
    assert manifest["alembic_revision"]
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    if encrypted:
        assert b"Synthetic Guest" not in path.read_bytes()                     # really encrypted
    checked = db_backup.verify(path, passphrase_env)
    assert checked["sha256_ok"] and checked["archive_entries"] > 10
    report = db_backup.restore_drill(path, "DRILL_URL", passphrase_env)
    assert report["row_count_mismatches"] == {} and report["alembic_matches"]
    assert report["rows"] == sum(manifest["table_row_counts"].values())


@needs_pg
def test_damaged_or_altered_backups_fail_verification(databases, tmp_path, monkeypatch):
    _env(monkeypatch, SRC_URL=databases["source"])
    path = db_backup.backup("SRC_URL", tmp_path, "BACKUP_PASSPHRASE")
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 0xFF
    path.write_bytes(bytes(data))
    with pytest.raises(db_backup.BackupError, match="does not match its manifest"):
        db_backup.verify(path, "BACKUP_PASSPHRASE")
    plain = db_backup.backup("SRC_URL", tmp_path / "p")
    db_backup.manifest_path(plain).unlink()
    with pytest.raises(db_backup.BackupError, match="No manifest"):
        db_backup.verify(plain)


@needs_pg
def test_wrong_passphrase_is_refused(databases, tmp_path, monkeypatch):
    _env(monkeypatch, SRC_URL=databases["source"])
    path = db_backup.backup("SRC_URL", tmp_path, "BACKUP_PASSPHRASE")
    monkeypatch.setenv("WRONG_PASSPHRASE", "not-the-right-passphrase-at-all")
    with pytest.raises(db_backup.BackupError, match="wrong passphrase"):
        db_backup.verify(path, "WRONG_PASSPHRASE")


@needs_pg
def test_the_drill_refuses_real_or_non_empty_targets(databases, tmp_path, monkeypatch):
    _env(monkeypatch, SRC_URL=databases["source"], REAL_URL=databases["real"], SOURCE_AS_TARGET=databases["source"])
    path = db_backup.backup("SRC_URL", tmp_path)
    with pytest.raises(db_backup.BackupError, match="name must contain"):
        db_backup.restore_drill(path, "REAL_URL")
    with pytest.raises(db_backup.BackupError, match="the database this backup was taken from"):
        db_backup.restore_drill(path, "SOURCE_AS_TARGET")
    engine = sa.create_engine(databases["real"])
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT count(*) FROM keep_me")).scalar() == 1  # untouched
    engine.dispose()


@needs_pg
def test_a_used_drill_database_is_refused(databases, tmp_path, monkeypatch):
    _env(monkeypatch, SRC_URL=databases["source"], DRILL_URL=databases["drill2"])
    path = db_backup.backup("SRC_URL", tmp_path)
    try:
        db_backup.restore_drill(path, "DRILL_URL")
    except db_backup.BackupError:
        pass                                             # empty already restored by another test case
    with pytest.raises(db_backup.BackupError, match="not empty"):
        db_backup.restore_drill(path, "DRILL_URL")


@needs_pg
def test_existing_backups_are_never_overwritten(databases, tmp_path, monkeypatch):
    _env(monkeypatch, SRC_URL=databases["source"])
    now = dt.datetime(2030, 5, 1, 12, 0, tzinfo=dt.timezone.utc)
    first = db_backup.backup("SRC_URL", tmp_path, now=now)
    before = first.read_bytes()
    with pytest.raises(db_backup.BackupError, match="refusing to overwrite"):
        db_backup.backup("SRC_URL", tmp_path, now=now)
    assert first.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir() if p.is_dir()] == []          # no temporary leftovers


@needs_pg
def test_cli_never_prints_the_database_password(databases, tmp_path):
    names = databases["names"]
    with_password = _with_db(URL, names["source"], password=SECRET_PASSWORD)
    env = dict(os.environ, SRC_URL=with_password)
    result = subprocess.run([sys.executable, str(BACKEND / "ops" / "db_backup.py"), "backup",
                             "--database-url-env", "SRC_URL", "--out-dir", str(tmp_path)],
                            env=env, capture_output=True, text=True)
    combined = result.stdout + result.stderr
    assert SECRET_PASSWORD not in combined and "SRC_URL" not in result.stdout
    failed = subprocess.run([sys.executable, str(BACKEND / "ops" / "db_backup.py"), "backup",
                             "--database-url-env", "SRC_URL", "--out-dir", str(tmp_path)],
                            env=dict(env, SRC_URL=_with_db(URL, "jantar_no_such_db_x", SECRET_PASSWORD)),
                            capture_output=True, text=True)
    assert failed.returncode == 1 and SECRET_PASSWORD not in failed.stdout + failed.stderr


def test_a_failed_backup_leaves_nothing_and_touches_nothing(tmp_path, monkeypatch):
    existing = tmp_path / "jantar-shop-20300101T000000Z.dump"
    existing.write_bytes(b"an existing backup")
    monkeypatch.setenv("BROKEN_URL", "postgresql://nobody@127.0.0.1:1/jantar_unreachable")
    with pytest.raises(db_backup.BackupError):
        db_backup.backup("BROKEN_URL", tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == [existing.name]
    assert existing.read_bytes() == b"an existing backup"
    monkeypatch.setenv("NOT_PG", "sqlite:///x.db")
    with pytest.raises(db_backup.BackupError, match="must be a PostgreSQL URL"):
        db_backup.backup("NOT_PG", tmp_path)
    with pytest.raises(db_backup.BackupError, match="is not set"):
        db_backup.backup("JANTAR_UNSET_VARIABLE_X", tmp_path)


def test_prune_keeps_the_newest_and_only_ever_touches_its_own_files(tmp_path):
    """Synthetic files created by this test in a private temp folder."""
    for ts in ("20300101T000000Z", "20300102T000000Z", "20300103T000000Z", "20300104T000000Z"):
        p = tmp_path / f"jantar-shop-{ts}.dump.gpg"
        p.write_bytes(b"x")
        db_backup.manifest_path(p).write_text("{}")
    unrelated = tmp_path / "someone-elses-backup.dump"
    unrelated.write_bytes(b"keep")
    plan = db_backup.prune(tmp_path, keep=2)
    assert plan["would_delete"] == ["jantar-shop-20300102T000000Z.dump.gpg", "jantar-shop-20300101T000000Z.dump.gpg"]
    assert len(list(tmp_path.iterdir())) == 9                                 # dry run: nothing deleted
    done = db_backup.prune(tmp_path, keep=2, apply=True)
    assert done["kept"] == ["jantar-shop-20300104T000000Z.dump.gpg", "jantar-shop-20300103T000000Z.dump.gpg"]
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([
        "jantar-shop-20300104T000000Z.dump.gpg", "jantar-shop-20300104T000000Z.dump.gpg.manifest.json",
        "jantar-shop-20300103T000000Z.dump.gpg", "jantar-shop-20300103T000000Z.dump.gpg.manifest.json",
        "someone-elses-backup.dump"])
    with pytest.raises(db_backup.BackupError, match="never deletes every backup"):
        db_backup.prune(tmp_path, keep=0, apply=True)


def _fake_tools(directory, version):
    """Stand-in pg_dump / pg_restore that only report a version (never run)."""
    directory.mkdir()
    for name in ("pg_dump", "pg_restore"):
        tool = directory / name
        tool.write_text(f"#!/bin/sh\necho '{name} (PostgreSQL) {version}.1'\n")
        tool.chmod(0o755)
    return directory


@needs_pg
@pytest.mark.parametrize("client", [99, 1], ids=["client-newer-than-server", "client-older-than-server"])
def test_mismatched_client_tools_are_refused_with_a_clear_instruction(databases, tmp_path, monkeypatch, client):
    """CI found it: a newer pg_restore (17) writes settings PostgreSQL 16 lacks
    (SET transaction_timeout), so tools must match the server's major version."""
    _env(monkeypatch, SRC_URL=databases["source"], DRILL_URL=databases["drill"])
    good = db_backup.backup("SRC_URL", tmp_path / "good")                 # matching tools
    assert json.loads(db_backup.manifest_path(good).read_text())["server_major"] >= 13
    monkeypatch.setenv("PG_BIN_DIR", str(_fake_tools(tmp_path / "fake", client)))
    with pytest.raises(db_backup.BackupError, match="Install the PostgreSQL .* client tools"):
        db_backup.backup("SRC_URL", tmp_path / "bad")
    assert not (tmp_path / "bad").exists() or not any((tmp_path / "bad").iterdir())
