"""
Client IP resolution behind explicitly trusted proxies only (review fix M2).

Rate limiting and security logging key on the client's IP. Behind a
reverse proxy (Railway's edge) the TCP peer is the PROXY, so every visitor
looks identical unless the original address is recovered from
X-Forwarded-For. That header is attacker-controlled unless it was written
by a proxy we trust, so:

  - With TRUSTED_PROXY_CIDRS unset (the default), X-Forwarded-For is
    IGNORED entirely and the TCP peer address is used — exactly the
    previous behaviour.
  - When the TCP peer is inside TRUSTED_PROXY_CIDRS, X-Forwarded-For is
    walked from RIGHT to LEFT (the order proxies append to it), skipping
    addresses that are themselves trusted proxies; the first untrusted
    address is the client. Entries to its left — which the client could
    have forged — are never consulted.
  - A request whose TCP peer is NOT a trusted proxy has its
    X-Forwarded-For ignored, however it looks.
  - Malformed entries stop the walk; the last trusted hop's peer is used
    rather than trusting anything unparseable.
  - Catch-all ranges (0.0.0.0/0, ::/0) are refused at configuration time:
    "trust everyone" would let any client choose its own rate-limit key.

This composes safely with uvicorn's own --forwarded-allow-ips handling: if
uvicorn already rewrote the peer to the real client, that address is not
in TRUSTED_PROXY_CIDRS, so it is used as-is.

X-Real-IP (and Forwarded, CF-Connecting-IP, True-Client-IP, ...) are
NEVER read. Railway's staff recommend X-Real-IP, but Railway publishes no
edge address ranges to prove a request really passed its edge, does not
guarantee the header contractually, reports it as wrong behind its CDN
layer, and private-network callers bypass the edge entirely. Trusting it
would let any caller pick its own rate-limit key, so on Railway the
fail-safe behaviour (one shared per-IP bucket) is kept deliberately —
see backend/.env.example, "Client IP behind a reverse proxy".
"""

import ipaddress
from typing import Optional

from starlette.requests import Request

from . import config


def _parse_ip(value: str) -> Optional[ipaddress._BaseAddress]:
    value = value.strip()
    if value.startswith("[") and "]" in value:          # [IPv6]:port
        value = value[1:value.index("]")]
    elif value.count(":") == 1 and "." in value:          # IPv4:port
        value = value.split(":", 1)[0]
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _is_trusted(address) -> bool:
    return any(address in network for network in config.TRUSTED_PROXY_NETWORKS)


def client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    if not config.TRUSTED_PROXY_NETWORKS:
        return peer
    peer_ip = _parse_ip(peer)
    if peer_ip is None or not _is_trusted(peer_ip):
        return peer
    forwarded = request.headers.get("x-forwarded-for")
    if not forwarded:
        return peer
    client = peer
    for hop in reversed([h for h in forwarded.split(",") if h.strip()]):
        hop_ip = _parse_ip(hop)
        if hop_ip is None:
            return client
        if not _is_trusted(hop_ip):
            return str(hop_ip)
        client = str(hop_ip)
    return client
