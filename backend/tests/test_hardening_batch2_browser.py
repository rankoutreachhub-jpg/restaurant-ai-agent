"""
Hardening Batch 2 — real-browser regression tests.

B2-1  login.html: when the API asks for a challenge (429
      sign_in_challenge_required) the page loads Cloudflare Turnstile and
      sends its token with the next attempt; it never loads Turnstile
      otherwise. Cloudflare is replaced by a local stub — no real network.
"""

import json
import pathlib

import test_staging_configuration_browser as base

browser = base.browser          # re-exported pytest fixtures
open_page = base.open_page

TURNSTILE_STUB_JS = """
window.turnstile = {
  render: function (el, opts) { el.setAttribute('data-sitekey', opts.sitekey); return 'w1'; },
  getResponse: function () { return 'human-token'; },
  reset: function () { window.__turnstileResets = (window.__turnstileResets || 0) + 1; }
};
if (window.onJantarTurnstileLoad) window.onJantarTurnstileLoad();
"""


class Net(base.FakeInternet):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.bodies = []

    def handle(self, route, request):
        if "challenges.cloudflare.com" in request.url:
            self.requests.append((request.method, request.url))
            return route.fulfill(status=200, content_type="application/javascript", body=TURNSTILE_STUB_JS)
        if request.method == "POST" and request.post_data:
            self.bodies.append((request.url, json.loads(request.post_data)))
        return super().handle(route, request)


LOGIN = ("POST", "/auth/login")
CONFIG = ("GET", "/signup/config")


def _submit(page):
    page.fill("#email", "owner@example.test")
    page.fill("#password", "a long enough password")
    page.click("#login-btn")
    page.wait_for_function("document.getElementById('login-btn').textContent === 'Sign in'")


def test_login_shows_the_challenge_only_when_asked_and_sends_its_token(open_page):
    net = Net(api={LOGIN: (429, {"detail": "sign_in_challenge_required"}),
                   CONFIG: (200, {"turnstile_site_key": "public-site-key"})})
    page = open_page(f"{base.STAGING_SITE}/login.html", net)
    assert not any("challenges.cloudflare.com" in u for _, u in net.requests)  # not loaded up front
    _submit(page)
    page.wait_for_selector("#captcha[data-sitekey='public-site-key']", state="attached")
    assert "hidden" not in (page.get_attribute("#captcha", "class") or "")
    assert "complete the verification" in page.inner_text("#login-status")
    _submit(page)
    logins = [b for u, b in net.bodies if u.endswith("/auth/login")]
    assert "captcha_token" not in logins[0]
    assert logins[1]["captcha_token"] == "human-token"
    # Only the staging API (plus Cloudflare's widget script) was contacted.
    assert net.api_hosts_contacted() - {"challenges.cloudflare.com"} == {base.STAGING_API_HOST}
    assert not net.api_hosts_contacted() & base.PRODUCTION_API_HOSTS


def test_login_without_turnstile_configured_shows_the_plain_message(open_page):
    net = Net(api={LOGIN: (429, {"detail": "Rate limit exceeded: max 10 requests per 60 seconds."}),
                   CONFIG: (200, {"turnstile_site_key": None})})
    page = open_page(f"{base.STAGING_SITE}/login.html", net)
    _submit(page)
    assert "Too many attempts" in page.inner_text("#login-status")
    assert not any("challenges.cloudflare.com" in u for _, u in net.requests)


# --- B2-5: clickjacking protection on the Vercel-hosted pages ---


VERCEL_JSON = pathlib.Path(base.FRONTEND_DIR) / "vercel.json"
EVIL_SITE = "https://evil-framer.example"


def vercel_headers():
    rules = json.loads(VERCEL_JSON.read_text())["headers"]
    assert [r["source"] for r in rules] == ["/(.*)"]
    return {h["key"]: h["value"] for h in rules[0]["headers"]}


def test_vercel_config_sets_only_strict_frame_and_type_headers():
    config = json.loads(VERCEL_JSON.read_text())
    assert set(config) == {"headers"}          # no rewrites/builds/redirects: headers only
    headers = vercel_headers()
    # Receptionist Task 18: the CSP also forbids plugins, <base> hijacking and
    # form posts to other origins (stricter, never looser).
    assert headers == {
        "Content-Security-Policy": "frame-ancestors 'self'; object-src 'none'; base-uri 'self'; form-action 'self'",
        "X-Frame-Options": "SAMEORIGIN",
        "X-Content-Type-Options": "nosniff",
    }
    assert "*" not in headers["Content-Security-Policy"] and "http" not in headers["Content-Security-Policy"]


class VercelNet(base.FakeInternet):
    """Serves frontend files WITH the vercel.json headers, like Vercel."""

    def __init__(self, *args, extra_pages=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.extra_pages = extra_pages or {}
        self.headers = vercel_headers()

    def handle(self, route, request):
        url = request.url
        for prefix, html in self.extra_pages.items():
            if url.startswith(prefix):
                return route.fulfill(status=200, content_type="text/html", body=html)
        host = url.split("/")[2]
        if host in base.SITE_HOSTS and "/api/" not in url:
            path = (pathlib.Path(base.FRONTEND_DIR) / url.split(host, 1)[1].split("?")[0].split("#")[0].lstrip("/")).resolve()
            if path.is_file():
                self.requests.append((request.method, url))
                return route.fulfill(status=200, body=path.read_bytes(), headers=dict(self.headers),
                                     content_type=base.CONTENT_TYPES.get(path.suffix, "application/octet-stream"))
        return super().handle(route, request)


def _framed(page, src):
    page.evaluate("""(src) => new Promise((done) => {
        const f = document.createElement('iframe'); f.id = 'victim'; f.src = src;
        f.onload = () => done(); document.body.appendChild(f); setTimeout(done, 3000);
    })""", src)
    frame = next((f for f in page.frames if f != page.main_frame), None)
    try:
        return frame is not None and frame.evaluate("!!document.getElementById('login-form')")
    except Exception:
        return False


def test_a_foreign_site_cannot_frame_the_login_page(open_page):
    net = VercelNet(extra_pages={EVIL_SITE: "<html><body>evil</body></html>"})
    page = open_page(f"{EVIL_SITE}/", net)
    assert _framed(page, f"{base.PRODUCTION_SITE}/login.html") is False


def test_same_origin_framing_still_works(open_page):
    net = VercelNet()
    page = open_page(f"{base.PRODUCTION_SITE}/index.html", net)
    assert _framed(page, f"{base.PRODUCTION_SITE}/login.html") is True


def test_dashboard_srcdoc_preview_still_runs_under_the_headers(open_page):
    net = VercelNet(config_js=base.SANDBOX_CONFIG)
    page = open_page(f"{base.STAGING_SITE}/admin.html", net)
    ok = page.evaluate("""() => new Promise((done) => {
        const f = document.createElement('iframe');
        f.setAttribute('sandbox', 'allow-scripts allow-same-origin');
        f.srcdoc = '<p id="x">preview</p><script>document.getElementById("x").dataset.ran = "1"<\\/script>';
        f.onload = () => done(f.contentDocument.getElementById('x').dataset.ran === '1');
        document.body.appendChild(f);
    })""")
    assert ok is True
