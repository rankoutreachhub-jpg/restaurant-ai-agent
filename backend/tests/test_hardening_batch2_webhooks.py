"""
Hardening Batch 2 — Paddle webhook signature header (B2-2) and signature
timestamp freshness (B2-3).

Every request goes through the real HTTP endpoint, so a malformed header
must produce 401 (never 500). Signatures are computed locally with the
test secret; no real Paddle request is made.
"""

import hashlib
import hmac
import json
import time
import uuid

import pytest

from app import config, models, paddle_webhooks
from app.database import SessionLocal

URL = "/webhooks/paddle"


def _body(event_id=None):
    return json.dumps({
        "event_id": event_id or f"evt_{uuid.uuid4().hex}",
        "event_type": "subscription.created",
        "occurred_at": "2026-12-17T12:00:00.000000Z",
        "data": {"id": f"sub_{uuid.uuid4().hex[:16]}", "status": "active", "items": [], "custom_data": {}},
    }).encode()


def _h1(ts, raw, secret=None):
    secret = config.PADDLE_WEBHOOK_SECRET if secret is None else secret
    return hmac.new(secret.encode(), str(ts).encode() + b":" + raw, hashlib.sha256).hexdigest()


def _post(client, raw, header):
    return client.post(URL, content=raw, headers={"Paddle-Signature": header})


def _now():
    return int(time.time())


def _event_count(event_id):
    db = SessionLocal()
    try:
        return db.query(models.PaddleWebhookEvent).filter_by(event_id=event_id).count()
    finally:
        db.close()


# --- B2-2: malformed signature components ---

def test_valid_signature_is_accepted(client):
    raw = _body()
    ts = _now()
    assert _post(client, raw, f"ts={ts};h1={_h1(ts, raw)}").status_code == 200


@pytest.mark.parametrize("header", [
    "ts={ts};h1=" + "é" * 64,                       # non-ASCII h1
    "ts={ts};h1={sig}é",                            # non-ASCII suffix
    "ts={ts}é;h1={sig}",                            # non-ASCII ts
    "ts={ts};h1=" + "g" * 64,                       # not hex
    "ts={ts};h1=" + "0" * 63,                       # too short
    "ts={ts};h1=" + "0" * 65,                       # too long
    "ts={ts};h1={sig};h1=" + "z" * 64,              # one malformed h1 among several
    "h1={sig}",                                     # no ts
    "ts={ts}",                                      # no h1
    "ts={ts};ts={ts};h1={sig}",                     # duplicate ts
    "ts=abc;h1={sig}",                              # non-numeric ts
    "ts=-1;h1={sig}",                               # negative ts
    "ts={ts} h1={sig}",                             # missing separator
    "garbage",                                      # no key=value at all
    "",                                             # empty
    "ts={ts};" + ";".join(["h1={sig}"] * 5),        # too many h1 values
    "ts={ts};h1={sig};" + "x=" + "a" * 2000,        # oversized header
])
def test_malformed_signature_headers_are_401_never_500(client, header):
    raw = _body()
    ts = _now()
    value = header.format(ts=ts, sig=_h1(ts, raw))
    response = client.post(URL, content=raw, headers={"Paddle-Signature": value.encode("utf-8")})
    assert response.status_code == 401, (value[:80], response.status_code)


def test_missing_header_is_401(client):
    assert client.post(URL, content=_body()).status_code == 401


def test_wrong_secret_is_401(client):
    raw = _body()
    ts = _now()
    assert _post(client, raw, f"ts={ts};h1={_h1(ts, raw, secret='not-the-secret')}").status_code == 401


def test_signature_for_a_different_body_is_401(client):
    raw = _body()
    ts = _now()
    assert _post(client, _body(), f"ts={ts};h1={_h1(ts, raw)}").status_code == 401


def test_any_matching_h1_is_accepted_for_secret_rotation(client):
    raw = _body()
    ts = _now()
    header = f"ts={ts};h1={'0' * 64};h1={_h1(ts, raw)}"
    assert _post(client, raw, header).status_code == 200


def test_uppercase_hex_and_harmless_formatting_are_accepted(client):
    raw = _body()
    ts = _now()
    header = f" ts={ts} ; h1={_h1(ts, raw).upper()} ; future_scheme=abc ;"
    assert _post(client, raw, header).status_code == 200


def test_every_candidate_is_compared_in_constant_time(monkeypatch):
    calls = []
    real = hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(paddle_webhooks.hmac, "compare_digest", spy)
    raw = b"{}"
    ts = _now()
    good = _h1(ts, raw)
    assert paddle_webhooks.verify_paddle_signature(raw, f"ts={ts};h1={good};h1={'0' * 64}") is True
    assert len(calls) == 2  # no early exit after the first match


def test_verification_uses_the_raw_body_bytes(client):
    payload = {"event_id": f"evt_{uuid.uuid4().hex}", "event_type": "subscription.created",
               "occurred_at": "2026-12-17T12:00:00.000000Z", "data": {"items": []}}
    raw = json.dumps(payload, indent=2).encode()           # formatting as sent
    reformatted = json.dumps(payload).encode()             # same JSON, different bytes
    ts = _now()
    assert _post(client, reformatted, f"ts={ts};h1={_h1(ts, raw)}").status_code == 401
    assert _post(client, raw, f"ts={ts};h1={_h1(ts, raw)}").status_code == 200


# --- B2-3: signature timestamp freshness ---

FIXED_NOW = 1_800_000_000


@pytest.fixture()
def clock(monkeypatch):
    """Freezes the verifier's clock (only app.paddle_webhooks' view of it)."""
    import types
    monkeypatch.setattr(paddle_webhooks, "time", types.SimpleNamespace(time=lambda: FIXED_NOW))
    return FIXED_NOW


def test_tolerance_is_paddles_documented_five_seconds():
    assert paddle_webhooks.PADDLE_SIGNATURE_TOLERANCE_SECONDS == 5


# Literal values on purpose: these fail if the tolerance is ever loosened.
@pytest.mark.parametrize("offset, accepted", [
    (0, True),
    (-1, True),
    (-4, True),
    (-5, True),        # exactly 5 s old: the oldest accepted
    (-6, False),       # 6 s old: rejected
    (-300, False),     # the previous (too lenient) 300 s window
    (-86_400, False),  # a day old
    (1, True),
    (4, True),
    (5, True),         # exactly 5 s in the future: the furthest accepted
    (6, False),        # 6 s in the future: rejected
    (60, False),       # the previous (too lenient) 60 s skew
    (3_600, False),    # far future
])
def test_signature_timestamp_window(client, clock, offset, accepted):
    raw = _body()
    ts = clock + offset
    response = _post(client, raw, f"ts={ts};h1={_h1(ts, raw)}")
    assert response.status_code == (200 if accepted else 401)


@pytest.mark.parametrize("ts", ["0", "1", "17000000000000", "1.5", "1e9", "+1700000000", " "])
def test_malformed_or_absurd_timestamps_are_401(client, clock, ts):
    raw = _body()
    response = client.post(URL, content=raw, headers={"Paddle-Signature": f"ts={ts};h1={_h1(ts.strip(), raw)}"})
    assert response.status_code == 401


def test_stale_signature_never_touches_the_database(client, clock):
    event_id = f"evt_{uuid.uuid4().hex}"
    raw = _body(event_id)
    ts = clock - 3_600
    assert _post(client, raw, f"ts={ts};h1={_h1(ts, raw)}").status_code == 401
    assert _event_count(event_id) == 0


def test_replay_inside_the_window_stays_a_duplicate(client, clock):
    event_id = f"evt_{uuid.uuid4().hex}"
    raw = _body(event_id)
    header = f"ts={clock};h1={_h1(clock, raw)}"
    assert _post(client, raw, header).status_code == 200
    assert _post(client, raw, header).status_code == 200   # identical replay
    assert _event_count(event_id) == 1                        # applied/recorded once


def test_replay_after_the_window_is_rejected(client, monkeypatch, clock):
    import types
    event_id = f"evt_{uuid.uuid4().hex}"
    raw = _body(event_id)
    header = f"ts={clock};h1={_h1(clock, raw)}"
    assert _post(client, raw, header).status_code == 200
    later = clock + 6  # one second past the 5 s tolerance
    monkeypatch.setattr(paddle_webhooks, "time", types.SimpleNamespace(time=lambda: later))
    assert _post(client, raw, header).status_code == 401


def test_old_event_with_a_fresh_signature_is_accepted(client, clock):
    """Signature freshness is not event age: Paddle re-signs each delivery,
    so an event that occurred days ago (a late retry) is still accepted."""
    event_id = f"evt_{uuid.uuid4().hex}"
    payload = json.loads(_body(event_id))
    payload["occurred_at"] = "2020-01-01T00:00:00.000000Z"
    raw = json.dumps(payload).encode()
    assert _post(client, raw, f"ts={clock};h1={_h1(clock, raw)}").status_code == 200
    assert _event_count(event_id) == 1


@pytest.mark.parametrize("now_fraction, offset, accepted", [
    (0.5, -5, False),   # 5.5 s old
    (0.5, -4, True),    # 4.5 s old
    (0.5, 5, True),     # 4.5 s in the future
    (0.5, 6, False),    # 5.5 s in the future
    (0.999, -5, False), # 5.999 s old: the boundary is exactly 5 s, not "5 whole seconds"
])
def test_sub_second_clock_positions(client, monkeypatch, now_fraction, offset, accepted):
    import types
    now = FIXED_NOW + now_fraction
    monkeypatch.setattr(paddle_webhooks, "time", types.SimpleNamespace(time=lambda: now))
    raw = _body()
    ts = FIXED_NOW + offset
    assert _post(client, raw, f"ts={ts};h1={_h1(ts, raw)}").status_code == (200 if accepted else 401)


def test_a_late_redelivery_signed_at_send_time_is_accepted(client, monkeypatch, clock):
    """Delivery delay is not signature staleness: an event first attempted
    an hour ago and re-delivered now carries a fresh ts and is accepted,
    while the hour-old signed request itself would be rejected."""
    import types
    event_id = f"evt_{uuid.uuid4().hex}"
    raw = _body(event_id)
    original_ts = clock
    later = clock + 3_600
    monkeypatch.setattr(paddle_webhooks, "time", types.SimpleNamespace(time=lambda: later))
    assert _post(client, raw, f"ts={original_ts};h1={_h1(original_ts, raw)}").status_code == 401
    assert _event_count(event_id) == 0
    assert _post(client, raw, f"ts={later};h1={_h1(later, raw)}").status_code == 200
    assert _event_count(event_id) == 1
    assert _post(client, raw, f"ts={later};h1={_h1(later, raw)}").status_code == 200   # duplicate
    assert _event_count(event_id) == 1
