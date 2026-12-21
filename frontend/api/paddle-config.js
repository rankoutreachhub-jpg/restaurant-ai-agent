// Vercel Serverless Function: GET /api/paddle-config.js
//
// Supplies the browser, at request time, with this deployment's Paddle
// settings, read from environment variables configured directly in the
// Vercel project (Project Settings > Environment Variables) -- never
// committed to this repository:
//
//   PADDLE_CLIENT_TOKEN        the Paddle CLIENT-SIDE token
//   PADDLE_ENVIRONMENT         "production" (default, unchanged) or
//                              "sandbox" (staging only)
//   PADDLE_PRICE_ID_STARTER    monthly price ids. In production they
//   PADDLE_PRICE_ID_GROWTH     default to the real, live prices below.
//   PADDLE_PRICE_ID_PRO        In sandbox all three are REQUIRED, must be
//                              distinct and must not be live price ids.
//
// Any invalid configuration yields NO token and NO price ids, so checkout
// stays disabled instead of running against the wrong Paddle account.
// js/jantar-env.js additionally refuses a token whose prefix does not
// belong to the declared environment, or an environment the page's own
// host does not allow. The backend applies the same price-id rules
// (backend/app/config.py:resolve_paddle_price_ids).
//
// A Paddle client-side token is designed by Paddle to be safe in
// frontend code (see
// https://developer.paddle.com/build/transactions/user-client-tokens);
// it is not a secret API key. This function does not read, hold, or
// expose any server-side Paddle API key/secret.
const ENVIRONMENTS = ["production", "sandbox"];
const LIVE_PRICE_IDS = {
  starter: "pri_01m2gvtqa1h6ecyq45nt61wkk8",
  growth: "pri_01m2gw4307t3zt670b86mfzs5d",
  pro: "pri_01m2gw98h023yskcr1cfw3qhw6",
};
const PRICE_ID_RE = /^pri_[a-z0-9]{26}$/;

function resolveConfig(env) {
  const environment = String(env.PADDLE_ENVIRONMENT || "production").trim().toLowerCase() || "production";
  const problems = [];
  if (!ENVIRONMENTS.includes(environment)) {
    return { token: "", environment: "invalid", priceIds: null, problems: ["invalid PADDLE_ENVIRONMENT"] };
  }
  const priceIds = {};
  for (const [plan, liveId] of Object.entries(LIVE_PRICE_IDS)) {
    const name = "PADDLE_PRICE_ID_" + plan.toUpperCase();
    let value = String(env[name] || "").trim();
    if (!value) {
      if (environment === "sandbox") { problems.push(name + " is required in sandbox"); continue; }
      value = liveId;
    }
    if (!PRICE_ID_RE.test(value)) { problems.push(name + " is not a valid price id"); continue; }
    if (environment === "sandbox" && Object.values(LIVE_PRICE_IDS).includes(value)) {
      problems.push(name + " is a live price id but PADDLE_ENVIRONMENT=sandbox");
      continue;
    }
    priceIds[plan] = value;
  }
  if (!problems.length && new Set(Object.values(priceIds)).size !== Object.keys(priceIds).length) {
    problems.push("price ids must be distinct");
  }
  if (problems.length) return { token: "", environment, priceIds: null, problems };
  return { token: String(env.PADDLE_CLIENT_TOKEN || "").trim(), environment, priceIds, problems };
}

module.exports = (req, res) => {
  const config = resolveConfig(process.env);
  res.setHeader("Content-Type", "application/javascript; charset=utf-8");
  res.setHeader("Cache-Control", "no-store");
  res.status(200).send(
    "window.PADDLE_CLIENT_TOKEN = " + JSON.stringify(config.token) + ";\n" +
    "window.PADDLE_ENVIRONMENT = " + JSON.stringify(config.environment) + ";\n" +
    "window.PADDLE_PRICE_IDS = " + JSON.stringify(config.priceIds) + ";\n"
  );
};
module.exports.resolveConfig = resolveConfig;
