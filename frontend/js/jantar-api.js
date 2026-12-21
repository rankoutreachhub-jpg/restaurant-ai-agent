/*
 * Shared helper for the Jantar AI account pages (signup, verification,
 * plan confirmation, activation, login, password reset) and the
 * dashboard's session mode.
 *
 * API host: session cookies are __Host- cookies set by the API host and
 * sent only same-site (SameSite=Lax), so the pages must call the API on
 * the SAME SITE as the page. The host comes ONLY from js/jantar-env.js
 * (loaded first): https://api.jantarai.com in production (requires that
 * custom domain to be configured), https://api-staging.jantarai.com on
 * staging, port 8000 on localhost (where window.JANTAR_API_BASE may
 * override it for automated tests). On any other host there is no API:
 * every request fails locally without sending anything.
 *
 * Tokens from emailed links arrive in the URL FRAGMENT (#token=...), which
 * browsers never send to any server. takeFragmentToken() reads it and
 * immediately removes it from the address bar and history entry. Tokens
 * are only ever sent to the API in a POST body, after the user clicks.
 *
 * CSRF: the __Host-csrf_token cookie is host-only to the API host
 * (api.jantarai.com). A page on jantarai.com is a different host, so it
 * can NEVER read that cookie through document.cookie — and this code never
 * tries. The browser still SENDS the cookie on credentialed requests to the
 * API (same site, SameSite=Lax); the page proves it is the real frontend by
 * echoing the same value in the X-CSRF-Token header, which the server
 * compares with the cookie. The page learns the value only from the API's
 * own JSON responses (login, activation, GET /auth/csrf), which only an
 * allowed origin can read (credentialed CORS). It is held in a JavaScript
 * variable for this page only — never persisted to any storage — and is
 * re-fetched from GET /auth/csrf after a navigation or a rotation.
 */
(function () {
  "use strict";

  // null when js/jantar-env.js is missing or this host is not a known
  // Jantar environment: fail closed rather than guess a backend.
  var base = window.JantarEnv ? window.JantarEnv.apiBase : null;
  var NOT_CONFIGURED = "This site is not connected to the Jantar AI service.";
  var csrfToken = "";

  function getCsrf() {
    return csrfToken;
  }

  function setCsrf(value) {
    csrfToken = value ? String(value) : "";
  }

  // Asks the API for the CSRF token bound to the current session (the
  // value of its own host-only CSRF cookie). Returns "" when not signed in.
  async function refreshCsrf() {
    if (!base) { setCsrf(""); return ""; }
    try {
      var response = await fetch(base + "/auth/csrf", {
        credentials: "include", cache: "no-store", referrerPolicy: "no-referrer"
      });
      if (!response.ok) { setCsrf(""); return ""; }
      setCsrf((await response.json()).csrf_token);
    } catch (e) {
      setCsrf("");
    }
    return csrfToken;
  }

  function describe(status, data) {
    if (status === 429) return "Too many attempts. Please wait a few minutes and try again.";
    if (data && typeof data.detail === "string") return data.detail;
    if (data && Array.isArray(data.detail) && data.detail.length) {
      var first = data.detail[0] || {};
      var field = first.loc ? String(first.loc[first.loc.length - 1]) : "";
      if (field === "owner_email" || field === "email") return "Please enter a valid email address.";
      return "Please check the form: " + (first.msg || "a value is invalid") + ".";
    }
    if (status >= 500) return "Something went wrong on our side. Please try again shortly.";
    return "Something went wrong. Please try again.";
  }

  async function request(method, path, body, options) {
    options = options || {};
    var headers = {};
    if (body !== undefined) headers["Content-Type"] = "application/json";
    if (options.csrf && method !== "GET") headers["X-CSRF-Token"] = getCsrf();
    if (!base) return { ok: false, status: 0, data: null, message: NOT_CONFIGURED };
    var response;
    try {
      response = await fetch(base + path, {
        method: method,
        headers: headers,
        credentials: "include",
        cache: "no-store",
        referrerPolicy: "no-referrer",
        body: body === undefined ? undefined : JSON.stringify(body)
      });
    } catch (e) {
      return {
        ok: false, status: 0, data: null,
        message: "We couldn't reach Jantar AI. Please check your connection and try again."
      };
    }
    var data = null;
    try { data = await response.json(); } catch (e) { /* empty or non-JSON body */ }
    return { ok: response.ok, status: response.status, data: data, message: describe(response.status, data) };
  }

  function takeFragmentToken() {
    var hash = window.location.hash || "";
    var match = /(?:^#|&)token=([A-Za-z0-9_-]+)/.exec(hash);
    if (hash) history.replaceState(null, "", window.location.pathname);
    return match ? match[1] : null;
  }

  function show(el, message, kind) {
    if (!el) return;
    el.textContent = message || "";
    el.className = "status" + (message ? " visible " + (kind || "error") : "");
  }

  window.JantarApi = {
    base: base,
    request: request,
    getCsrf: getCsrf,
    setCsrf: setCsrf,
    refreshCsrf: refreshCsrf,
    takeFragmentToken: takeFragmentToken,
    show: show,
    MIN_PASSWORD_LENGTH: 12
  };
})();
