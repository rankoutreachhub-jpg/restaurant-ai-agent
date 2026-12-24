#!/usr/bin/env python3
"""
Platform-admin accounts: bootstrap and last-resort MFA reset
(Receptionist Task 19). Run by an operator WITH DIRECT DATABASE ACCESS, a
higher privilege than anything the app grants, so this is not an MFA bypass
for anyone who doesn't already control the database.

  create   creates an individual super admin (or platform support) account.
           The password (12+ characters, the app's policy) is asked for
           without echo, or read from the environment variable named by
           --password-env; never from the command line. The account must enroll MFA at its first sign-in.
  list     lists platform-admin accounts and whether MFA is enrolled (never
           secrets).
  reset-mfa  removes an account's authenticator and recovery codes and
           revokes its sessions, for when NO other super admin can do it via
           POST /admin/platform/admin-users/{id}/reset-mfa. The account must
           sign in with its password and enroll again.

Every change is recorded in the audit log (actor "operator_cli"). DATABASE_URL
comes from the environment, as for the app itself, and is never printed.
"""

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROLES = ("super_admin", "support_admin")


def _app():
    # Imported lazily so --help works without a configured environment.
    from app import mfa, models
    from app.admin_keys import generate_key
    from app.audit import record_audit_event
    from app.database import SessionLocal
    from app.password_hashing import hash_password, password_policy_error
    from app.sessions import revoke_all_sessions
    from app.signup_tokens import utcnow
    return {"mfa": mfa, "models": models, "generate_key": generate_key, "record_audit_event": record_audit_event,
            "SessionLocal": SessionLocal, "hash_password": hash_password,
            "password_policy_error": password_policy_error, "revoke_all_sessions": revoke_all_sessions,
            "utcnow": utcnow}


def _prompt_password():
    import getpass
    first = getpass.getpass("New admin password (not shown): ")
    if getpass.getpass("Repeat it: ") != first:
        raise SystemExit("ERROR: the two passwords did not match.")
    return first


def create(email, role, password_env=None, label=None, password=None):
    a = _app()
    if password is None:
        password = os.environ.get(password_env, "") if password_env else _prompt_password()
    problem = a["password_policy_error"](password)
    if problem:
        raise SystemExit(f"ERROR: {problem}" + (f" (from {password_env})" if password_env else ""))
    if role not in ROLES:
        raise SystemExit(f"ERROR: role must be one of {', '.join(ROLES)}")
    email = email.strip().lower()
    db = a["SessionLocal"]()
    try:
        models = a["models"]
        if db.query(models.AdminUser).filter_by(email=email).first():
            raise SystemExit("ERROR: an account with that email already exists.")
        _, key_id, key_hash = a["generate_key"]()            # unused scoped-key slot (schema requires one)
        user = models.AdminUser(key_id=key_id, key_hash=key_hash, label=label or email, email=email,
                                password_hash=a["hash_password"](password), password_updated_at=a["utcnow"](),
                                platform_role=role, is_active=True)
        db.add(user)
        db.flush()
        a["record_audit_event"](db, "operator.platform_admin_created", actor_type="operator_cli",
                                details={"admin_user_id": user.id, "platform_role": role})
        db.commit()
        return {"created": user.id, "email": email, "platform_role": role,
                "next_step": "Sign in at /login.html and set up two-step verification."}
    finally:
        db.close()


def list_admins():
    a = _app()
    db = a["SessionLocal"]()
    try:
        models = a["models"]
        rows = db.query(models.AdminUser).filter(models.AdminUser.platform_role.in_(ROLES)).order_by(
            models.AdminUser.id).all()
        return [{"id": u.id, "email": u.email, "platform_role": u.platform_role, "active": u.is_active,
                 "mfa_enrolled": a["mfa"].is_enrolled(db, u.id)} for u in rows]
    finally:
        db.close()


def reset_mfa(email):
    a = _app()
    db = a["SessionLocal"]()
    try:
        models = a["models"]
        user = db.query(models.AdminUser).filter_by(email=email.strip().lower()).first()
        if user is None or user.platform_role not in ROLES:
            raise SystemExit("ERROR: no platform-admin account with that email.")
        a["mfa"].reset(db, user.id)
        revoked = a["revoke_all_sessions"](db, user.id)
        a["record_audit_event"](db, "operator.platform_admin_mfa_reset", actor_type="operator_cli",
                                details={"admin_user_id": user.id, "sessions_revoked": revoked})
        db.commit()
        return {"reset": user.id, "sessions_revoked": revoked,
                "next_step": "They sign in with their password and set up two-step verification again."}
    finally:
        db.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("create")
    c.add_argument("--email", required=True)
    c.add_argument("--role", default="super_admin", choices=ROLES)
    c.add_argument("--password-env", help="environment variable holding the password; "
                   "omit it to be asked for the password without echo")
    c.add_argument("--label")
    sub.add_parser("list")
    r = sub.add_parser("reset-mfa")
    r.add_argument("--email", required=True)
    args = parser.parse_args(argv)
    if args.command == "create":
        result = create(args.email, args.role, args.password_env, args.label)
    elif args.command == "list":
        result = list_admins()
    else:
        result = reset_mfa(args.email)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
