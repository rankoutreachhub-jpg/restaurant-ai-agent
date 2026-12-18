"""
Operator CLI for platform administrators (app/manage.py) — the ONLY way a
platform role can be granted.
"""

import pytest

from app import manage, models
from phase1_support import create_password_user, login, unique_email


def test_create_platform_admin_hashes_password_and_audits(db, https_client):
    email = unique_email("ops")
    message = manage.create_platform_admin(db, email, "super_admin", "an operator passphrase")
    assert "platform_admin_created" in message and "passphrase" not in message
    user = db.query(models.AdminUser).filter_by(email=email).one()
    assert user.platform_role == "super_admin"
    assert user.password_hash.startswith("$argon2id$")
    assert db.query(models.AuditEvent).filter_by(
        action="operator.platform_admin_created", actor_admin_user_id=user.id).count() == 1
    assert login(https_client, email, "an operator passphrase").json()["platform_role"] == "super_admin"


def test_cli_refuses_to_elevate_a_restaurant_user(db, second_restaurant):
    email = unique_email()
    create_password_user(db, email, "restaurant owner passphrase", restaurant_roles=[(second_restaurant, "owner")])
    with pytest.raises(SystemExit):
        manage.create_platform_admin(db, email, "super_admin", "an operator passphrase")
    db.expire_all()
    assert db.query(models.AdminUser).filter_by(email=email).one().platform_role is None


def test_cli_rejects_weak_password_and_mismatch():
    answers = iter(["short", "short"])
    with pytest.raises(SystemExit):
        manage._read_password(prompt=lambda _: next(answers))
    answers = iter(["a long enough passphrase", "a different passphrase!"])
    with pytest.raises(SystemExit):
        manage._read_password(prompt=lambda _: next(answers))


def test_revoke_platform_admin_deactivates_and_revokes_sessions(db, https_client):
    email = unique_email("ops")
    manage.create_platform_admin(db, email, "support_admin", "an operator passphrase")
    login(https_client, email, "an operator passphrase")
    assert https_client.get("/admin/me").status_code == 200
    manage.revoke_platform_admin(db, email)
    assert https_client.get("/admin/me").status_code == 401
    assert email not in "\n".join(manage.list_platform_admins(db))


def test_write_commands_require_typing_the_target_host(monkeypatch, db):
    """A DATABASE_URL left exported (e.g. production's) must never be
    written to by accident: the operator has to type its host back."""
    from app import config
    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://user:s3cret-pw@db.prod.example:5432/jantar")
    description, word = manage.describe_target(config.DATABASE_URL)
    assert word == "db.prod.example"
    assert "s3cret-pw" not in description
    email = unique_email("ops")
    for wrong in ("", "y", "yes", "local", "db.prod"):
        with pytest.raises(SystemExit):
            manage.main(["create-platform-admin", "--email", email, "--role", "super_admin"],
                        prompt=lambda _, w=wrong: w)
    assert db.query(models.AdminUser).filter_by(email=email).count() == 0
    with pytest.raises(SystemExit):
        manage.main(["revoke-platform-admin", "--email", email], prompt=lambda _: "nope")


def test_sqlite_target_is_confirmed_with_local(monkeypatch):
    assert manage.describe_target("sqlite:////tmp/x.db")[1] == "local"
