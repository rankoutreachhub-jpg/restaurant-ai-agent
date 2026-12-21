"""
Helpers for browser tests that serve a COPY of a frontend page from a
temporary directory on 127.0.0.1 (a "local" environment in
frontend/js/jantar-env.js).

Staging configuration: pages no longer hard-code an API URL that tests
could rewrite. On localhost only, js/jantar-env.js honours
window.JANTAR_API_BASE / window.JANTAR_DIRECT_API_BASE, so the copy gets
those two variables set in a script placed immediately before
js/jantar-env.js. The real frontend files are never modified.
"""

import json
import shutil
from pathlib import Path

FRONTEND_DIR = Path(__file__).resolve().parent.parent.parent / "frontend"
ENV_SCRIPT_TAG = '<script src="js/jantar-env.js"></script>'


def write_page_with_api_override(directory: Path, page: str, api_server: str) -> None:
    original = (FRONTEND_DIR / page).read_text()
    assert original.count(ENV_SCRIPT_TAG) == 1, f"{page} must load js/jantar-env.js exactly once"
    override = (
        "<script>window.JANTAR_API_BASE = " + json.dumps(api_server)
        + "; window.JANTAR_DIRECT_API_BASE = " + json.dumps(api_server) + ";</script>\n"
    )
    (directory / page).write_text(original.replace(ENV_SCRIPT_TAG, override + ENV_SCRIPT_TAG, 1))
    shutil.copytree(FRONTEND_DIR / "js", directory / "js", dirs_exist_ok=True)
