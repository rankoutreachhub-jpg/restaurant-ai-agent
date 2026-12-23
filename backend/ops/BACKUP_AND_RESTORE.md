# Jantar AI — database backup and restore

Tool: `backend/ops/db_backup.py` (Receptionist Task 18). Tested by
`backend/tests/test_db_backup.py` against a disposable PostgreSQL server.

## What exists, and what doesn't

* **Railway's managed PostgreSQL backups** are configured in the Railway
  project, not in this repository. Whether they're enabled, how often they
  run and how long they're kept can only be confirmed by the account
  owner in the Railway dashboard. **Confirm this before the pilot.**
* This repository previously had **no backup, verification or restore
  tooling**. `db_backup.py` adds an independent, encrypted, verifiable
  backup that the owner controls, plus a repeatable restore drill.

## Requirements (operator machine or scheduled job — not the app image)

* PostgreSQL client tools `pg_dump`, `pg_restore` and `psql` **of the same
  major version as the server** (production runs PostgreSQL 16). A newer
  client writes settings an older server doesn't have: pg_restore 17 issues
  `SET transaction_timeout`, so every restore into PostgreSQL 16 fails. CI
  found exactly this. The tool picks `/usr/lib/postgresql/<major>/bin` when
  it's installed (Debian/Ubuntu: `apt install postgresql-client-16`), or
  `PG_BIN_DIR` if you set it. Otherwise it uses `PATH`. If the versions
  don't match, it refuses up front with an instruction rather than failing
  halfway through.
* GnuPG 2 for encryption (`gpg`).
* Python 3.11+ (standard library only).

## Secrets

* The database URL is read from an environment variable that you name
  (`--database-url-env`). It is never accepted on the command line, never
  written to the manifest and never printed. libpq receives the password
  through `PGPASSWORD` in the child process environment only.
* The encryption passphrase is read from the variable named by
  `--passphrase-env` (16+ characters; use 32+ random characters) and handed to
  gpg on a pipe. **Keep it in a password manager, separate from the backups.**
  A backup without its passphrase cannot be restored; a passphrase stored next
  to the backups protects nothing.
* Encryption: GnuPG symmetric, AES-256, SHA-512 key derivation.

## Taking a backup

```sh
export JANTAR_DB_URL='postgresql://…'          # from the Railway dashboard, never committed
export JANTAR_BACKUP_PASSPHRASE='…'            # from the password manager
python backend/ops/db_backup.py backup \
    --database-url-env JANTAR_DB_URL --passphrase-env JANTAR_BACKUP_PASSPHRASE \
    --out-dir /secure/backups/jantar
```

This writes `jantar-<db>-<UTC time>.dump.gpg` and a `.manifest.json` beside it
(sha256, size, the row count of every table, the Alembic revision and the
pg_dump version). Both files have mode 600. The dump is written under a
temporary name and renamed only when it is complete. An existing file is
never overwritten.

**Failed backups:** the command exits non-zero with a message that contains
no secrets. Only that run's own temporary files are removed, and earlier
backups are never touched. A scheduler must alert on a non-zero exit.

## Verifying a backup (do this after every backup, and before relying on one)

```sh
python backend/ops/db_backup.py verify /secure/backups/jantar/jantar-…dump.gpg \
    --passphrase-env JANTAR_BACKUP_PASSPHRASE
```

This checks the sha256 and size against the manifest, decrypts into a private
temporary file and confirms `pg_restore` can read the archive. A damaged or
altered file, a missing manifest or a wrong passphrase fails the check.

## Restore drill (prove the backup can actually be restored)

1. Create an **empty, disposable** database whose name contains `drill`,
   `restore` or `scratch`, such as `jantar_restore_drill_2027_01`, on a
   non-production server. The tool refuses any other name and any database
   that already has tables, so it cannot overwrite a real database.
2. Run:

```sh
export JANTAR_DRILL_URL='postgresql://…/jantar_restore_drill_2027_01'
python backend/ops/db_backup.py restore-drill /secure/backups/jantar/jantar-…dump.gpg \
    --target-url-env JANTAR_DRILL_URL --passphrase-env JANTAR_BACKUP_PASSPHRASE
```

The tool verifies the backup first, then restores it in a single
transaction with `--exit-on-error`. It then compares every table's row count
and the Alembic revision against the manifest. Any difference fails the
drill. Drop the drill database afterwards.

## Real restore (incident)

Restore into a NEW, empty database (never over the damaged one), using
`pg_restore --no-owner --no-privileges --single-transaction --exit-on-error`.
Check it with the drill's row-count comparison, then repoint `DATABASE_URL`
at it. Keep the damaged database until the incident is closed.

## Retention

```sh
python backend/ops/db_backup.py prune --out-dir /secure/backups/jantar --keep 14          # lists only
python backend/ops/db_backup.py prune --out-dir /secure/backups/jantar --keep 14 --apply  # deletes
```

`prune` only ever deletes files the tool itself named (`jantar-*.dump[.gpg]`
and their manifests), always keeps at least one backup, and deletes nothing
without `--apply`.

## Drill record

The restore drill was run against synthetic data on a disposable
PostgreSQL 16 server. The results are recorded in the Task 18 report and
re-run in CI by `tests/test_db_backup.py`.
