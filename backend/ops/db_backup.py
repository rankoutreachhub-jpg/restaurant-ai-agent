#!/usr/bin/env python3
"""
Jantar AI PostgreSQL backup, verification and restore-drill tool
(Receptionist Task 18). Run by an operator from a machine with the
PostgreSQL client tools (pg_dump / pg_restore, same major version as the
server or newer) and, for encryption, GnuPG. Not part of the app image.

Commands
  backup         pg_dump (custom format) -> <out-dir>/jantar-<db>-<UTC time>.dump[.gpg]
                 plus a .manifest.json (sha256, size, per-table row counts,
                 alembic revision). Written to a temporary name and renamed
                 only when complete; a failed run leaves nothing behind but
                 never touches an existing file.
  verify         recomputes the sha256 against the manifest and checks the
                 archive is a readable pg_dump archive (decrypting to a
                 private temporary file when encrypted).
  restore-drill  restores a verified backup into an EMPTY database whose name
                 contains "drill", "restore" or "scratch", then compares every
                 table's row count and the alembic revision with the manifest.
                 Refuses any other target, so it can't overwrite a real database.
  prune          lists backups beyond the newest --keep; deletes them (and their
                 manifests) only with --apply, and never anything that isn't a
                 file this tool named.

Secrets
  Database URLs are read from an ENVIRONMENT VARIABLE you name
  (--database-url-env / --target-url-env), never from the command line, and
  are never printed. The encryption passphrase is read from the variable
  named by --passphrase-env and handed to gpg on a pipe, never as an argument.
  Exit status is non-zero on any failure; messages never include secrets.
"""

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlparse

NAME_RE = re.compile(r"^jantar-(?P<db>[A-Za-z0-9_.-]+)-(?P<ts>\d{8}T\d{6}Z)\.dump(?P<gpg>\.gpg)?$")
DRILL_MARKERS = ("drill", "restore", "scratch")


class BackupError(Exception):
    """A failure with a message that is safe to print (no secrets)."""


# --- connection details: never on a command line, never printed -------------------------

def _url_from_env(var: str) -> str:
    url = os.environ.get(var, "").strip()
    if not url:
        raise BackupError(f"Environment variable {var} is not set.")
    if not url.startswith(("postgresql://", "postgresql+psycopg2://", "postgres://")):
        raise BackupError(f"{var} must be a PostgreSQL URL.")
    return url.replace("postgresql+psycopg2://", "postgresql://", 1)


def _pg_env(url: str) -> dict:
    """libpq environment variables for one database (password included), so
    nothing sensitive appears in the process list."""
    u = urlparse(url)
    env = dict(os.environ)
    for key in ("PGHOST", "PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE"):
        env.pop(key, None)
    if u.hostname:
        env["PGHOST"] = u.hostname
    if u.port:
        env["PGPORT"] = str(u.port)
    if u.username:
        env["PGUSER"] = unquote(u.username)
    if u.password:
        env["PGPASSWORD"] = unquote(u.password)
    env["PGDATABASE"] = unquote(u.path.lstrip("/")) or "postgres"
    env["PGCONNECT_TIMEOUT"] = "10"
    return env


def _db_name(url: str) -> str:
    return unquote(urlparse(url).path.lstrip("/")) or "postgres"


def _run(cmd, env, *, input_bytes=None, what):
    try:
        result = subprocess.run(cmd, env=env, input=input_bytes, capture_output=True, timeout=3600)
    except FileNotFoundError:
        raise BackupError(f"{cmd[0]} is not installed or not on PATH.")
    except subprocess.TimeoutExpired:
        raise BackupError(f"{what} timed out.")
    if result.returncode != 0:
        # The tools' own error text can mention host or database names but not passwords.
        detail = result.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or ["no detail"]
        raise BackupError(f"{what} failed: {detail[0][:300]}")
    return result


def _psql_rows(env, sql):
    out = _run(["psql", "-X", "-A", "-t", "-F", "\t", "-v", "ON_ERROR_STOP=1", "-c", sql], env, what="psql").stdout
    return [line.split("\t") for line in out.decode().splitlines() if line.strip()]


def _table_counts(env) -> dict:
    tables = [r[0] for r in _psql_rows(env, "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                                            "ORDER BY tablename")]
    counts = {}
    for table in tables:
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", table):
            raise BackupError(f"Unexpected table name {table!r}.")
        # Identifier from pg_tables, matched against a strict pattern above and quoted.
        counts[table] = int(_psql_rows(env, f'SELECT count(*) FROM public."{table}"')[0][0])  # nosec B608
    return counts


def _alembic_revision(env):
    rows = _psql_rows(env, "SELECT to_regclass('public.alembic_version') IS NOT NULL")
    if rows and rows[0][0] == "t":
        rev = _psql_rows(env, "SELECT version_num FROM alembic_version")
        return rev[0][0] if rev else None
    return None


# --- client tools matching the server's major version ------------------------------------
#
# A pg_dump/pg_restore NEWER than the server can write settings the server
# doesn't have (e.g. version 17 issues "SET transaction_timeout", unknown to
# PostgreSQL 16), and an OLDER pg_dump refuses to dump a newer server. So the
# tools are chosen per server: PG_BIN_DIR if set, else the Debian/Ubuntu
# location /usr/lib/postgresql/<major>/bin when installed, else PATH; and a
# mismatch is refused up front with a clear instruction.

def _server_major(env) -> int:
    return int(_psql_rows(env, "SHOW server_version_num")[0][0]) // 10000


def _tool(name: str, server_major: int) -> str:
    explicit = os.environ.get("PG_BIN_DIR", "").strip()
    if explicit:
        return str(Path(explicit) / name)
    versioned = Path(f"/usr/lib/postgresql/{server_major}/bin/{name}")
    return str(versioned) if versioned.exists() else name


def _client_major(tool: str) -> int:
    text = _run([tool, "--version"], dict(os.environ), what=f"{Path(tool).name} --version").stdout.decode()
    match = re.search(r"\(PostgreSQL\)\s*(\d+)", text)            # "pg_dump (PostgreSQL) 16.15 (Ubuntu …)"
    if not match:
        raise BackupError(f"Could not read the version of {Path(tool).name}.")
    return int(match.group(1))


def _matching_tool(name: str, server_major: int, *, allow_newer: bool) -> str:
    tool = _tool(name, server_major)
    client = _client_major(tool)
    if client < server_major or (client > server_major and not allow_newer):
        raise BackupError(f"{name} is version {client} but the server is PostgreSQL {server_major}. Install the "
                          f"PostgreSQL {server_major} client tools, or point PG_BIN_DIR at them.")
    return tool


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _passphrase(var):
    if not var:
        return None
    value = os.environ.get(var, "")
    if len(value) < 16:
        raise BackupError(f"Environment variable {var} must hold a passphrase of at least 16 characters.")
    return value


def _gpg(args, passphrase, src: Path, dest: Path, what):
    r_fd, w_fd = os.pipe()
    os.write(w_fd, passphrase.encode() + b"\n")
    os.close(w_fd)
    try:
        cmd = ["gpg", "--batch", "--yes", "--quiet", "--pinentry-mode", "loopback", "--passphrase-fd", str(r_fd),
               *args, "--output", str(dest), str(src)]
        try:
            result = subprocess.run(cmd, pass_fds=(r_fd,), capture_output=True, timeout=3600)
        except FileNotFoundError:
            raise BackupError("gpg is not installed or not on PATH.")
        if result.returncode != 0:
            raise BackupError(f"{what} failed (wrong passphrase or damaged file).")
    finally:
        os.close(r_fd)


def manifest_path(backup: Path) -> Path:
    return backup.with_name(backup.name + ".manifest.json")


# --- commands --------------------------------------------------------------------------------

def backup(database_url_env, out_dir, passphrase_env=None, now=None) -> Path:
    url = _url_from_env(database_url_env)
    env = _pg_env(url)
    passphrase = _passphrase(passphrase_env)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stamp = (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    db = re.sub(r"[^A-Za-z0-9_.-]", "_", _db_name(url))
    final = out / f"jantar-{db}-{stamp}.dump{'.gpg' if passphrase else ''}"
    if final.exists() or manifest_path(final).exists():
        raise BackupError(f"{final.name} already exists; refusing to overwrite an existing backup.")
    counts = _table_counts(env)                     # before the dump: the drill compares against these
    revision = _alembic_revision(env)
    work = Path(tempfile.mkdtemp(prefix="jantar-backup-", dir=out))
    try:
        dump = work / "db.dump"
        server_major = _server_major(env)
        pg_dump = _matching_tool("pg_dump", server_major, allow_newer=False)
        _run([pg_dump, "--format=custom", "--no-owner", "--no-privileges", "--file", str(dump)], env,
             what="pg_dump")
        payload = dump
        if passphrase:
            payload = work / "db.dump.gpg"
            _gpg(["--symmetric", "--cipher-algo", "AES256", "--s2k-digest-algo", "SHA512"], passphrase, dump,
                 payload, "Encryption")
        version = _run([pg_dump, "--version"], env, what="pg_dump --version").stdout.decode().strip()
        manifest = {
            "file": final.name, "sha256": _sha256(payload), "bytes": payload.stat().st_size,
            "encrypted": bool(passphrase), "created_at_utc": stamp, "database": db,
            "alembic_revision": revision, "table_row_counts": counts, "pg_dump": version,
            "server_major": server_major,
            "format": "pg_dump custom (-Fc), --no-owner --no-privileges",
        }
        payload.rename(final)                       # complete file appears atomically
        manifest_path(final).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        os.chmod(final, 0o600)
        os.chmod(manifest_path(final), 0o600)
        return final
    finally:
        shutil.rmtree(work, ignore_errors=True)     # only this run's own temporary files


def _readable_archive(path: Path, passphrase_env=None) -> int:
    """Number of entries pg_restore can list; decrypts privately when needed."""
    work = Path(tempfile.mkdtemp(prefix="jantar-verify-"))
    try:
        archive = path
        if path.name.endswith(".gpg"):
            passphrase = _passphrase(passphrase_env)
            if passphrase is None:
                raise BackupError("This backup is encrypted: pass --passphrase-env.")
            archive = work / "db.dump"
            _gpg(["--decrypt"], passphrase, path, archive, "Decryption")
        manifest = json.loads(manifest_path(path).read_text()) if manifest_path(path).is_file() else {}
        pg_restore = _tool("pg_restore", int(manifest.get("server_major") or 0)) if manifest.get("server_major") \
            else "pg_restore"
        listing = _run([pg_restore, "--list", str(archive)], dict(os.environ), what="pg_restore --list")
        entries = [line for line in listing.stdout.decode().splitlines() if line and not line.startswith(";")]
        if not entries:
            raise BackupError("The archive contains no entries.")
        return len(entries)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def verify(backup_file, passphrase_env=None) -> dict:
    path = Path(backup_file)
    if not path.is_file():
        raise BackupError(f"{path.name} does not exist.")
    mpath = manifest_path(path)
    if not mpath.is_file():
        raise BackupError(f"No manifest for {path.name}; cannot verify integrity.")
    manifest = json.loads(mpath.read_text())
    if manifest.get("file") != path.name:
        raise BackupError("The manifest belongs to a different file.")
    if path.stat().st_size != manifest["bytes"] or _sha256(path) != manifest["sha256"]:
        raise BackupError(f"{path.name} does not match its manifest checksum: the file is damaged or altered.")
    entries = _readable_archive(path, passphrase_env)
    return {"file": path.name, "sha256_ok": True, "archive_entries": entries, "encrypted": manifest["encrypted"]}


def restore_drill(backup_file, target_url_env, passphrase_env=None) -> dict:
    path = Path(backup_file)
    verify(path, passphrase_env)                    # never restore an unverified file
    manifest = json.loads(manifest_path(path).read_text())
    target_url = _url_from_env(target_url_env)
    target = _db_name(target_url)
    if target == manifest.get("database"):
        raise BackupError(f"Refusing to restore into {target!r}: that is the database this backup was taken from.")
    if not any(marker in target.lower() for marker in DRILL_MARKERS):
        raise BackupError(f"Refusing to restore into {target!r}: a drill target's name must contain one of "
                          f"{', '.join(DRILL_MARKERS)}.")
    env = _pg_env(target_url)
    if _psql_rows(env, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")[0][0] != "0":
        raise BackupError(f"Refusing to restore into {target!r}: it is not empty.")
    work = Path(tempfile.mkdtemp(prefix="jantar-drill-"))
    try:
        archive = path
        if path.name.endswith(".gpg"):
            archive = work / "db.dump"
            _gpg(["--decrypt"], _passphrase(passphrase_env), path, archive, "Decryption")
        pg_restore = _matching_tool("pg_restore", _server_major(env), allow_newer=False)
        _run([pg_restore, "--no-owner", "--no-privileges", "--exit-on-error", "--single-transaction",
              "--dbname", env["PGDATABASE"], str(archive)], env, what="pg_restore")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    restored = _table_counts(env)
    expected = manifest["table_row_counts"]
    mismatches = {t: {"expected": expected.get(t), "restored": restored.get(t)}
                  for t in sorted(set(expected) | set(restored)) if expected.get(t) != restored.get(t)}
    revision = _alembic_revision(env)
    report = {"file": path.name, "target": target, "tables": len(restored), "rows": sum(restored.values()),
              "row_count_mismatches": mismatches, "alembic_revision": revision,
              "alembic_matches": revision == manifest["alembic_revision"]}
    if mismatches or not report["alembic_matches"]:
        raise BackupError("Restore drill FAILED: " + json.dumps(report, sort_keys=True))
    return report


def prune(out_dir, keep: int, apply=False) -> dict:
    if keep < 1:
        raise BackupError("--keep must be at least 1; this tool never deletes every backup.")
    out = Path(out_dir)
    ours = sorted((p for p in out.iterdir() if p.is_file() and NAME_RE.match(p.name)),
                  key=lambda p: NAME_RE.match(p.name).group("ts"), reverse=True)
    doomed = ours[keep:]
    if apply:
        for p in doomed:
            p.unlink()
            m = manifest_path(p)
            if m.is_file():
                m.unlink()
    return {"kept": [p.name for p in ours[:keep]], "deleted" if apply else "would_delete": [p.name for p in doomed]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("backup")
    b.add_argument("--database-url-env", required=True)
    b.add_argument("--out-dir", required=True)
    b.add_argument("--passphrase-env")
    v = sub.add_parser("verify")
    v.add_argument("backup_file")
    v.add_argument("--passphrase-env")
    d = sub.add_parser("restore-drill")
    d.add_argument("backup_file")
    d.add_argument("--target-url-env", required=True)
    d.add_argument("--passphrase-env")
    p = sub.add_parser("prune")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--keep", type=int, required=True)
    p.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            result = {"backup": backup(args.database_url_env, args.out_dir, args.passphrase_env).name}
        elif args.command == "verify":
            result = verify(args.backup_file, args.passphrase_env)
        elif args.command == "restore-drill":
            result = restore_drill(args.backup_file, args.target_url_env, args.passphrase_env)
        else:
            result = prune(args.out_dir, args.keep, args.apply)
    except BackupError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
