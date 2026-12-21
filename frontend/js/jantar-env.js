/*
 * Jantar AI deployment environments (staging configuration).
 *
 * The ONE place that decides which backend and which Paddle environment a
 * page may use. It is chosen from the page's own hostname, never from
 * anything a visitor can type:
 *
 *   jantarai.com, www.jantarai.com  -> production (unchanged endpoints)
 *   staging.jantarai.com            -> staging (staging API, Paddle sandbox)
 *   localhost, 127.0.0.1            -> local development / automated tests
 *   file:// (dashboard opened from  -> production API-key endpoint only
 *            disk, as before)          (no session API, no Paddle)
 *   ANY other host (e.g. a Vercel   -> unconfigured: no API and no Paddle
 *   preview URL)                       at all, so it can never reach
 *                                      production or take a live payment
 *
 * apiBase       - account/session API (signup, login, activation, the
 *                 dashboard's session mode). Must share the page's site so
 *                 the __Host- session cookies work.
 * directApiBase - API-key dashboard calls, widget embed snippet, demo chat.
 *
 * window.JANTAR_API_BASE / window.JANTAR_DIRECT_API_BASE / a
 * window.JANTAR_PADDLE_ENVIRONMENT requirement are honoured ONLY on
 * localhost (tests and development); production and staging endpoints are
 * fixed constants that no page variable can redirect.
 *
 * Paddle: initPaddle() opens Paddle.js only when the page's environment,
 * the declared Paddle environment (window.PADDLE_ENVIRONMENT, from
 * /api/paddle-config.js) and the client token prefix all agree:
 * production <-> "live_" token, sandbox <-> "test_" token. Sandbox pages
 * call Paddle.Environment.set("sandbox"); production pages never do
 * (unchanged behaviour).
 */
(function () {
  "use strict";

  var PRODUCTION = Object.freeze({
    name: "production",
    siteOrigin: "https://jantarai.com",
    apiBase: "https://api.jantarai.com",
    directApiBase: "https://restaurant-ai-agent-production-834f.up.railway.app",
    paddleEnvironment: "production"
  });

  var STAGING = Object.freeze({
    name: "staging",
    siteOrigin: "https://staging.jantarai.com",
    apiBase: "https://api-staging.jantarai.com",
    directApiBase: "https://api-staging.jantarai.com",
    paddleEnvironment: "sandbox"
  });

  var PRODUCTION_API_HOSTS = [
    "api.jantarai.com",
    "restaurant-ai-agent-production-834f.up.railway.app"
  ];

  var HOSTS = {
    "jantarai.com": PRODUCTION,
    "www.jantarai.com": PRODUCTION,
    "staging.jantarai.com": STAGING
  };

  var TOKEN_PREFIX = { production: "live_", sandbox: "test_" };

  function hostOf(url) {
    try { return new URL(url).hostname; } catch (e) { return ""; }
  }

  // Guard against a future edit pointing staging at production.
  [STAGING.apiBase, STAGING.directApiBase].forEach(function (url) {
    if (PRODUCTION_API_HOSTS.indexOf(hostOf(url)) !== -1) {
      throw new Error("Jantar staging configuration points at a production API host");
    }
  });

  function strip(url) { return String(url).replace(/\/+$/, ""); }

  function resolve(loc) {
    var host = loc.hostname;
    if (Object.prototype.hasOwnProperty.call(HOSTS, host)) return HOSTS[host];
    if (host === "localhost" || host === "127.0.0.1") {
      var local = loc.protocol + "//" + host + ":8000";
      var api = window.JANTAR_API_BASE ? strip(window.JANTAR_API_BASE) : local;
      return {
        name: "local",
        siteOrigin: loc.origin,
        apiBase: api,
        directApiBase: window.JANTAR_DIRECT_API_BASE ? strip(window.JANTAR_DIRECT_API_BASE) : api,
        // null = whichever Paddle environment the local config declares.
        paddleEnvironment: window.JANTAR_PADDLE_ENVIRONMENT || null
      };
    }
    if (loc.protocol === "file:") {
      return {
        name: "file",
        siteOrigin: null,
        apiBase: null,
        directApiBase: PRODUCTION.directApiBase,
        paddleEnvironment: "unavailable"
      };
    }
    return {
      name: "unconfigured",
      siteOrigin: null,
      apiBase: null,
      directApiBase: null,
      paddleEnvironment: "unavailable"
    };
  }

  var env = resolve(window.location);
  var paddleResult = null;

  // Why checkout is unavailable (Batch 1, S2). Configuration problems are
  // detected BEFORE the "Paddle.js did not load" case, so a visitor is
  // only ever told about ad-blockers when the script really is missing.
  var REASON_CATEGORY = {
    unavailable_host: "missing_configuration",
    missing_token: "missing_configuration",
    missing_price_ids: "missing_configuration",
    invalid_environment: "environment_mismatch",
    environment_mismatch: "environment_mismatch",
    backend_environment_mismatch: "environment_mismatch",
    token_mismatch: "token_mismatch",
    not_loaded: "not_loaded"
  };
  var CATEGORY_MESSAGE = {
    not_loaded: "Secure checkout couldn't load. An ad-blocker or privacy extension may be blocking it — please allow it for this page and try again.",
    missing_configuration: "Checkout isn't set up on this site yet. Please contact support.",
    environment_mismatch: "Checkout is unavailable because this site's payment settings don't match the payment service. Please contact support.",
    token_mismatch: "Checkout is unavailable because this site's payment key doesn't match its payment settings. Please contact support."
  };

  function checkoutErrorCategory(reason) {
    return REASON_CATEGORY[reason] || "missing_configuration";
  }

  function checkoutErrorMessage(reason) {
    return CATEGORY_MESSAGE[checkoutErrorCategory(reason)];
  }

  function fail(reason, detail) {
    paddleResult = { ok: false, reason: reason, environment: null };
    if (window.console && console.warn) console.warn("Paddle checkout disabled: " + reason + (detail ? " (" + detail + ")" : ""));
    return paddleResult;
  }

  function initPaddle() {
    if (paddleResult) return paddleResult;
    if (env.paddleEnvironment === "unavailable") return fail("unavailable_host", "this site is not a Jantar environment");
    var token = typeof window.PADDLE_CLIENT_TOKEN === "string" ? window.PADDLE_CLIENT_TOKEN : "";
    if (!token) return fail("missing_token", "no Paddle client token configured");
    var declared = window.PADDLE_ENVIRONMENT === undefined ? "production" : window.PADDLE_ENVIRONMENT;
    if (!Object.prototype.hasOwnProperty.call(TOKEN_PREFIX, declared)) {
      return fail("invalid_environment", "invalid Paddle environment");
    }
    if (env.paddleEnvironment && declared !== env.paddleEnvironment) {
      return fail("environment_mismatch", "Paddle environment " + declared + " is not allowed on " + env.name);
    }
    if (token.indexOf(TOKEN_PREFIX[declared]) !== 0) {
      return fail("token_mismatch", "client token does not belong to the " + declared + " Paddle environment");
    }
    if (!window.Paddle || typeof window.Paddle.Checkout === "undefined") {
      return fail("not_loaded", "Paddle.js did not load");
    }
    if (declared === "sandbox") window.Paddle.Environment.set("sandbox");
    window.Paddle.Initialize({ token: token });
    paddleResult = { ok: true, reason: null, environment: declared };
    return paddleResult;
  }

  // A checkout may open only if Paddle initialised AND the backend that
  // issued the checkout reports the same Paddle environment.
  function checkoutAllowed(backendEnvironment) {
    var result = initPaddle();
    return result.ok && backendEnvironment === result.environment;
  }

  window.JantarEnv = Object.freeze({
    name: env.name,
    siteOrigin: env.siteOrigin,
    apiBase: env.apiBase,
    directApiBase: env.directApiBase,
    paddleEnvironment: env.paddleEnvironment,
    initPaddle: initPaddle,
    checkoutAllowed: checkoutAllowed,
    checkoutErrorCategory: checkoutErrorCategory,
    checkoutErrorMessage: checkoutErrorMessage,
    paddlePriceIds: function () {
      var ids = window.PADDLE_PRICE_IDS;
      return ids && typeof ids === "object" ? ids : null;
    }
  });
})();
