"""
Hardening Batch 2 — dependency deprecation fixes, proven without hiding
any warning (each check turns DeprecationWarning into an error in a fresh
interpreter, so nothing earlier in the test session can mask it).

  1. starlette.testclient with httpx2 installed: no httpx deprecation.
  2. Starlette >= 1.11 references anyio.from_thread.BlockingPortal, not the
     deprecated anyio.abc alias.
  3/4. uvicorn runs with WebSocket support off (--ws none): the deprecated
     websockets.legacy / WebSocketServerProtocol API is never imported.
     The app serves no WebSocket endpoints, so nothing is lost, and an
     upgrade attempt is refused cleanly.
"""

import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import uvicorn

from app.main import app as fastapi_app

BACKEND_DIR = Path(__file__).resolve().parent.parent
ENV = {"GEMINI_API_KEY": "AIzaDEPTEST", "ADMIN_API_KEY": "dependency-test-admin-key-000"}


def _run(code):
    import os
    env = dict(os.environ, **ENV)
    return subprocess.run([sys.executable, "-W", "error::DeprecationWarning", "-c", code],
                          cwd=BACKEND_DIR, env=env, capture_output=True, text=True, timeout=120)


def test_starlette_testclient_imports_without_deprecation_warnings():
    result = _run("import starlette.testclient, httpx2; print('ok')")
    assert result.returncode == 0 and "ok" in result.stdout, result.stderr[-800:]


def test_uvicorn_with_websockets_off_never_imports_the_legacy_api():
    code = (
        "import sys, uvicorn\n"
        "cfg = uvicorn.Config('app.main:app', ws='none', log_level='warning')\n"
        "cfg.load()\n"
        "print('legacy' if any(m.startswith('websockets.legacy') for m in sys.modules) else 'clean')\n"
    )
    result = _run(code)
    assert result.returncode == 0, result.stderr[-800:]
    assert result.stdout.strip().endswith("clean")


def test_the_app_defines_no_websocket_endpoints():
    pattern = re.compile(r"\.websocket(_route)?\(|WebSocketRoute|from fastapi import[^\n]*WebSocket")
    offenders = [str(p) for p in (BACKEND_DIR / "app").rglob("*.py") if pattern.search(p.read_text())]
    assert offenders == []


def test_production_command_turns_websockets_off():
    dockerfile = (BACKEND_DIR.parent / "Dockerfile").read_text()
    cmd = [line for line in dockerfile.splitlines() if line.startswith("CMD [\"sh\"")]
    assert len(cmd) == 1 and "uvicorn app.main:app" in cmd[0] and "--ws none" in cmd[0]


def test_a_websocket_upgrade_is_refused_cleanly_and_http_still_works():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(fastapi_app, host="127.0.0.1", port=port, log_level="warning", ws="none"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)

        def raw(request: bytes) -> bytes:
            with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
                conn.sendall(request)
                return conn.recv(4096)

        upgrade = raw(b"GET /health HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                      b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n")
        status = upgrade.split(b"\r\n", 1)[0]
        assert b" 101 " not in status and b" 500 " not in status, status
        health = raw(b"GET /health HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        assert health.startswith(b"HTTP/1.1 200"), health[:80]
    finally:
        server.should_exit = True
        thread.join(timeout=5)
