"""
Operator CLI for platform administrator accounts (Jantar AI Phase 1).

There is deliberately NO API endpoint that can create a platform
administrator or set AdminUser.platform_role — so no restaurant user can
ever be elevated through the API. Platform admins are provisioned only by
an operator running this command with direct database access:

    cd backend
    DATABASE_URL=... python -m app.manage create-platform-admin \\
        --email ops@example.com --role super_admin

    python -m app.manage list-platform-admins
    python -m app.manage revoke-platform-admin --email ops@example.com

The CLI writes to whatever DATABASE_URL is set in the environment. Before
ANY write it prints the target (driver, host, database — never the
password) and requires the operator to type that host back ("local" for
SQLite); anything else aborts with nothing changed. There is no flag to
skip this, so a production DATABASE_URL left exported in a shell can
never be written to by accident.

The password is read with getpass (never a command-line argument, so it
never lands in shell history or the process list), checked against the
password policy, and stored only as an Argon2id hash. Nothing secret is
ever printed. An email that already holds restaurant roles is refused,
keeping platform and restaurant identities separate. Every change writes
an AuditEvent (actor_type "operator_cli").
"""

import argparse
import getpass
import sys

from sqlalchemy.engine import make_url

from . import config, models
from .admin_keys import generate_key
from .audit import record_audit_event
from .database import SessionLocal
from .password_hashing import hash_password, password_policy_error
from .roles import PLATFORM_ROLES
from .sessions import revoke_all_sessions
from .signup_tokens import utcnow

ACTOR = "operator_cli"


def _read_password(prompt=getpass.getpass) -> str:
    password = prompt("New password (input hidden): ")
    confirm = prompt("Repeat password: ")
    if password != confirm:
        raise SystemExit("Passwords do not match. Nothing was changed.")
    error = password_policy_error(password)
    if error:
        raise SystemExit(f"{error} Nothing was changed.")
    return password


def create_platform_admin(db, email: str, role: str, password: str) -> str:
    email = email.strip().lower()
    if role not in PLATFORM_ROLES:
        raise SystemExit(f"Role must be one of {', '.join(PLATFORM_ROLES)}.")
    user = db.query(models.AdminUser).filter(models.AdminUser.email == email).first()
    now = utcnow()
    if user is not None:
        if user.restaurant_access:
            raise SystemExit("This email holds restaurant roles; use a separate email for platform administration.")
        user.platform_role = role
        user.password_hash = hash_password(password)
        user.password_updated_at = now
        user.is_active = True
        revoke_all_sessions(db, user.id)
        action = "operator.platform_admin_updated"
    else:
        _discarded, key_id, key_hash = generate_key()
        user = models.AdminUser(
            key_id=key_id, key_hash=key_hash, label=f"platform:{email}", email=email,
            password_hash=hash_password(password), password_updated_at=now,
            platform_role=role, is_active=True,
        )
        db.add(user)
        db.flush()
        action = "operator.platform_admin_created"
    record_audit_event(db, action, actor_type=ACTOR, actor_admin_user_id=user.id, details={"platform_role": role})
    db.commit()
    return f"{action.split('.', 1)[1]}: admin_user_id={user.id} role={role}"


def revoke_platform_admin(db, email: str) -> str:
    user = db.query(models.AdminUser).filter(models.AdminUser.email == email.strip().lower()).first()
    if user is None or user.platform_role is None:
        raise SystemExit("No platform administrator with that email.")
    old_role = user.platform_role
    user.platform_role = None
    user.is_active = False
    revoked = revoke_all_sessions(db, user.id)
    record_audit_event(db, "operator.platform_admin_revoked", actor_type=ACTOR, actor_admin_user_id=user.id,
                       details={"old_platform_role": old_role, "sessions_revoked": revoked})
    db.commit()
    return f"revoked: admin_user_id={user.id} sessions_revoked={revoked}"


def list_platform_admins(db) -> list[str]:
    users = (
        db.query(models.AdminUser)
        .filter(models.AdminUser.platform_role.isnot(None))
        .order_by(models.AdminUser.id)
        .all()
    )
    return [f"{u.id}\t{u.email}\t{u.platform_role}\tactive={u.is_active}" for u in users]


def describe_target(database_url: str) -> tuple[str, str]:
    """(redacted description, confirmation word) for the database this
    CLI would write to. The password is never included. The confirmation
    word is the host for a server database, or "local" for SQLite."""
    url = make_url(database_url)
    if url.get_backend_name() == "sqlite":
        return f"sqlite (local file: {url.database})", "local"
    host = url.host or "localhost"
    return f"{url.get_backend_name()} host={host} port={url.port or 'default'} database={url.database}", host


def confirm_target(database_url: str, prompt=input) -> None:
    """Every WRITE command must be confirmed by typing the target's host,
    so a DATABASE_URL left exported in the shell (e.g. production's) can
    never be written to by accident. No flag bypasses this."""
    description, word = describe_target(database_url)
    print(f"This will WRITE to: {description}")
    if prompt(f"Type '{word}' to continue: ").strip() != word:
        raise SystemExit("Not confirmed. Nothing was changed.")


def main(argv=None, prompt=input) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.manage")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-platform-admin")
    create.add_argument("--email", required=True)
    create.add_argument("--role", required=True, choices=PLATFORM_ROLES)
    revoke = sub.add_parser("revoke-platform-admin")
    revoke.add_argument("--email", required=True)
    sub.add_parser("list-platform-admins")
    args = parser.parse_args(argv)

    if args.command != "list-platform-admins":
        confirm_target(config.DATABASE_URL, prompt=prompt)

    db = SessionLocal()
    try:
        if args.command == "create-platform-admin":
            print(create_platform_admin(db, args.email, args.role, _read_password()))
        elif args.command == "revoke-platform-admin":
            print(revoke_platform_admin(db, args.email))
        else:
            print("\n".join(list_platform_admins(db)) or "(none)")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
