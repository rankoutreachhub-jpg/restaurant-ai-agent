"""
Review fixes M1 (an attacker who knows an owner's email cannot lock the
owner out) and M2 (client IP from X-Forwarded-For only via explicitly
trusted proxies). Real requests through the app with distinct peer
addresses (TestClient(client=(ip, port))).
"""

import ipaddress
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from app import config, models
from app.client_ip import client_ip
from app.login_protection import DEVICE_COOKIE_NAME
from app.main import app
from phase1_support import ORIGIN, FakeResend, configure_email, create_password_user, unique_email

PASSWORD = "owner lockout passphrase"
OWNER_IP, ATTACKER_IP = "198.51.100.10", "203.0.113.66"


@contextmanager
def browser(ip, **kwargs):
    with TestClient(app, base_url="https://testserver", client=(ip, 40000), **kwargs) as c:
        yield c


def _login(c, email, password, headers=None):
    return c.post("/auth/login", json={"email": email, "password": password},
                  headers={"Origin": ORIGIN, **(headers or {})})


@pytest.fixture()
def owner(db, second_restaurant):
    email = unique_email()
    user_id = create_password_user(db, email, PASSWORD, restaurant_roles=[(second_restaurant, "owner")])
    return {"email": email, "id": user_id}


# --- M1: lockout-safe sign-in limits ---

def test_attacker_failures_from_another_ip_never_block_the_owner(owner):
    with browser(ATTACKER_IP) as attacker:
        statuses = [_login(attacker, owner["email"], "wrong guess number x").status_code for _ in range(15)]
    assert statuses[:10] == [401] * 10 and set(statuses[10:]) == {429}
    with browser(OWNER_IP) as real_owner:
        assert _login(real_owner, owner["email"], PASSWORD).status_code == 200


def test_trusted_device_is_exempt_even_from_the_attackers_own_ip(owner):
    with browser(OWNER_IP) as real_owner:
        assert _login(real_owner, owner["email"], PASSWORD).status_code == 200   # device becomes trusted
        with browser(OWNER_IP) as attacker_same_network:
            for _ in range(40):
                _login(attacker_same_network, owner["email"], "wrong guess number x")
            assert _login(attacker_same_network, owner["email"], PASSWORD).status_code == 429
        # The owner's own, previously used browser still gets in.
        assert _login(real_owner, owner["email"], PASSWORD).status_code == 200
        # ...but the device cookie never skips password verification.
        assert _login(real_owner, owner["email"], "still the wrong password").status_code == 401


def test_successful_sign_ins_are_never_counted(owner):
    with browser(OWNER_IP) as c:
        assert all(_login(c, owner["email"], PASSWORD).status_code == 200 for _ in range(15))
    with browser(OWNER_IP) as fresh:
        assert _login(fresh, owner["email"], PASSWORD).status_code == 200


def test_unknown_email_is_limited_exactly_like_a_known_one(owner):
    with browser(ATTACKER_IP) as attacker:
        known = [_login(attacker, owner["email"], "wrong guess number x") for _ in range(11)][-1]
    with browser("203.0.113.67") as attacker:
        unknown = [_login(attacker, unique_email(), "wrong guess number x") for _ in range(11)][-1]
    assert known.status_code == unknown.status_code == 429
    assert known.json() == unknown.json()


def test_device_cookie_is_hardened_and_stored_only_as_a_hash(owner, db):
    with browser(OWNER_IP) as c:
        response = _login(c, owner["email"], PASSWORD)
        header = next(v for k, v in response.headers.multi_items()
                      if k.lower() == "set-cookie" and v.startswith(DEVICE_COOKIE_NAME + "="))
        value = c.cookies.get(DEVICE_COOKIE_NAME)
    lowered = header.lower()
    for attribute in ("httponly", "secure", "samesite=lax", "path=/", "max-age=7776000"):
        assert attribute in lowered
    assert "domain=" not in lowered
    db.expire_all()
    devices = db.query(models.TrustedDevice).filter_by(admin_user_id=owner["id"]).all()
    assert devices and all(value not in d.device_hash for d in devices)


def test_one_accounts_device_cookie_does_not_exempt_another_account(owner, db, second_restaurant):
    other = unique_email()
    create_password_user(db, other, PASSWORD, restaurant_roles=[(second_restaurant, "manager")])
    with browser(OWNER_IP) as c:
        _login(c, owner["email"], PASSWORD)
        for _ in range(10):
            _login(c, other, "wrong guess number x")
        assert _login(c, other, PASSWORD).status_code == 429


def test_password_reset_and_logout_all_revoke_trusted_devices(owner, db, monkeypatch):
    configure_email(monkeypatch)
    fake = FakeResend(monkeypatch)
    with browser(OWNER_IP) as c:
        r = _login(c, owner["email"], PASSWORD)
        c.post("/auth/logout-all", headers={"X-CSRF-Token": r.json()["csrf_token"]})
        db.expire_all()
        assert db.query(models.TrustedDevice).filter_by(admin_user_id=owner["id"]).count() == 0
        _login(c, owner["email"], PASSWORD)
        c.post("/auth/request-password-reset", json={"email": owner["email"]}, headers={"Origin": ORIGIN})
        token = fake.last_token_for(owner["email"], "Reset")
        c.post("/auth/reset-password", json={"token": token, "new_password": "brand new passphrase!"},
               headers={"Origin": ORIGIN})
        db.expire_all()
        assert db.query(models.TrustedDevice).filter_by(admin_user_id=owner["id"]).count() == 0


# --- M2: trusted-proxy client IP resolution ---

def _request(peer, forwarded=None):
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded is not None else []
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers,
                    "client": (peer, 1234), "query_string": b""})


@pytest.fixture()
def trusted_proxy(monkeypatch):
    monkeypatch.setattr(config, "TRUSTED_PROXY_NETWORKS", [ipaddress.ip_network("10.0.0.0/8")])


def test_forwarded_header_is_ignored_when_no_proxy_is_trusted(monkeypatch):
    monkeypatch.setattr(config, "TRUSTED_PROXY_NETWORKS", [])
    assert client_ip(_request("10.1.2.3", "1.2.3.4")) == "10.1.2.3"
    assert client_ip(_request("198.51.100.7")) == "198.51.100.7"


def test_direct_request_without_proxy_uses_peer(trusted_proxy):
    assert client_ip(_request("198.51.100.7")) == "198.51.100.7"


def test_trusted_proxy_reports_the_real_client(trusted_proxy):
    assert client_ip(_request("10.1.2.3", "198.51.100.20")) == "198.51.100.20"


def test_untrusted_peer_cannot_supply_a_forwarded_address(trusted_proxy):
    assert client_ip(_request("203.0.113.9", "1.1.1.1")) == "203.0.113.9"


def test_client_forged_left_entries_are_never_used(trusted_proxy):
    assert client_ip(_request("10.1.2.3", "6.6.6.6, 198.51.100.20")) == "198.51.100.20"


def test_multiple_trusted_hops_are_skipped(trusted_proxy):
    assert client_ip(_request("10.1.2.3", "198.51.100.20, 10.9.9.9")) == "198.51.100.20"


def test_malformed_entry_falls_back_safely(trusted_proxy):
    assert client_ip(_request("10.1.2.3", "not-an-ip")) == "10.1.2.3"


def test_ipv6_and_port_forms(monkeypatch):
    monkeypatch.setattr(config, "TRUSTED_PROXY_NETWORKS", [ipaddress.ip_network("fd00::/8")])
    assert client_ip(_request("fd00::1", "[2001:db8::5]:443")) == "2001:db8::5"
    monkeypatch.setattr(config, "TRUSTED_PROXY_NETWORKS", [ipaddress.ip_network("10.0.0.0/8")])
    assert client_ip(_request("10.1.2.3", "198.51.100.20:5555")) == "198.51.100.20"


def test_catch_all_and_invalid_trusted_proxy_entries_are_rejected():
    networks, rejected = config._parse_trusted_proxies("0.0.0.0/0, ::/0, garbage, 10.0.0.0/8, 192.0.2.1")
    assert [str(n) for n in networks] == ["10.0.0.0/8", "192.0.2.1/32"]
    assert sorted(rejected) == sorted(["0.0.0.0/0", "::/0", "garbage"])


def test_rate_limits_key_on_the_real_client_behind_a_trusted_proxy(monkeypatch):
    monkeypatch.setattr(config, "TRUSTED_PROXY_NETWORKS", [ipaddress.ip_network("10.0.0.0/8")])
    with browser("10.0.0.5") as proxy:
        a = [proxy.post("/auth/login", json={"email": unique_email(), "password": "x" * 12},
                        headers={"X-Forwarded-For": "198.51.100.1"}).status_code for _ in range(11)]
        b = proxy.post("/auth/login", json={"email": unique_email(), "password": "x" * 12},
                       headers={"X-Forwarded-For": "198.51.100.2"}).status_code
    assert a[-1] == 429 and b == 401   # visitor 2 is not punished for visitor 1


def test_spoofed_forwarded_for_from_untrusted_peer_cannot_evade_limits(monkeypatch):
    monkeypatch.setattr(config, "TRUSTED_PROXY_NETWORKS", [ipaddress.ip_network("10.0.0.0/8")])
    with browser(ATTACKER_IP) as attacker:
        statuses = [attacker.post("/auth/login", json={"email": unique_email(), "password": "x" * 12},
                                  headers={"X-Forwarded-For": f"198.51.100.{i}"}).status_code for i in range(11)]
    assert statuses[-1] == 429
