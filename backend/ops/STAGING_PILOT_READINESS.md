# Staging pilot readiness (Receptionist Task 19)

Two things must be true before a pilot: platform administrators sign in
individually with mandatory two-step verification (MFA), and every external
integration has passed a real test against staging. This document is the
procedure for both. Nothing here deploys anything; each step is run by the
owner (or an operator they authorise).

## 1. Platform-admin sign-in with mandatory MFA

### What changed
* Super admins and platform support staff sign in at `login.html` with
  their own email and password, then enter a 6-digit code from an
  authenticator app (TOTP, RFC 6238). Until that code is accepted, the
  session has **no** privileges: the server returns 403 for every platform
  and restaurant endpoint (`app/auth.py`, `mfa_pending`).
* Passing MFA issues a brand-new session and CSRF token and revokes the
  password-only one. A password-only session expires after 10 minutes.
* Codes work once (replay protection). 5 wrong codes lock MFA for 15
  minutes; MFA attempts are also rate-limited per IP.
* 10 single-use recovery codes are shown once at enrollment; only their
  hashes are stored. Authenticator secrets are stored AES-256-GCM
  encrypted with `MFA_ENCRYPTION_KEY`.
* With `APP_ENV=staging` or `production`, the shared `ADMIN_API_KEY` no
  longer signs anyone in. Emergency override: `ADMIN_API_KEY_BREAK_GLASS=true`
  (every use is logged and audit-recorded; remove it afterwards).
* Restaurant owners and staff are unchanged: no MFA prompt.

### Rollout for existing admins (do this in staging first)
1. Generate the encryption key and put it in the host's secret store as
   `MFA_ENCRYPTION_KEY`:
   `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
   The app refuses to start in staging/production without it.
2. Run the migration (`alembic upgrade head`). It is additive only: new
   tables `admin_mfa`, `admin_mfa_recovery_codes` and the column
   `admin_sessions.mfa_verified_at`.
3. Create an individual account for each person who used the shared key
   (from a shell with the environment's `DATABASE_URL`; the password is read
   from an environment variable, never typed on the command line):
   ```
   export NEW_ADMIN_PASSWORD='…at least 12 characters…'
   python ops/platform_admin.py create --email person@yourcompany.example --role super_admin --password-env NEW_ADMIN_PASSWORD
   unset NEW_ADMIN_PASSWORD
   ```
   Existing accounts that already have a `platform_role` need nothing:
   they are asked to set up MFA at their next sign-in.
4. Each admin signs in at `login.html`, scans the setup key into an
   authenticator app, enters the code, and saves the recovery codes.
5. Check that everyone is enrolled: `python ops/platform_admin.py list`
   (shows `mfa_enrolled`; never secrets).
6. **Only once at least two super admins are enrolled**, deploy with
   `APP_ENV=staging`/`production` and without `ADMIN_API_KEY_BREAK_GLASS`.
   The shared key then stops working. Rotate it as well (the scoped `ra_`
   keys for automation are unaffected).

### Recovery, without bypassing MFA
* Lost phone: sign in with the password and use a recovery code ("Use a
  recovery code instead"). Then generate new codes.
* Lost phone **and** codes: another super admin uses the platform API
  `POST /admin/platform/admin-users/{id}/reset-mfa` (audit-recorded; signs
  the person out everywhere; they enroll again at the next sign-in). Nobody
  can reset their own MFA.
* No other super admin available: an operator with database access runs
  `python ops/platform_admin.py reset-mfa --email …` (audit-recorded).
  Database access is already a higher privilege than the app grants, so
  this is not a bypass.
* Suspected compromise: `POST /admin/platform/admin-users/{id}/revoke-sessions`.

## 2. Real integration tests against staging

### 2a. How to enter secrets safely
* Type or paste each secret **only** into the hosting dashboard's variable
  editor: Railway (staging service, Variables tab) for the backend, Vercel
  (Project Settings, Environment Variables, scoped to the staging/preview
  environment only) for the frontend. Never into chat, email, tickets, a
  commit, a `.env` file in the repository, or a shell command line.
* Use **staging / sandbox / test** credentials only. Never copy a value from
  the production service. Paddle: use the separate sandbox account
  (sandbox-vendors.paddle.com); its keys start with `pdl_sdbx_` / `test_`.
* Generate the random ones locally and paste them straight in:
  `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
* After saving, check the variable list shows the **names** you expect; do
  not reveal values on screen while sharing it.
* The checker-only values (`PADDLE_SANDBOX_API_KEY`,
  `INTEGRATION_TEST_*`) are needed only where the checker runs (e.g.
  `railway run` against the staging service); the app never reads them.

### 2b. Owner checklist
The exact Railway staging configuration, in entry order, is in section 3
below. Run the checks in 2c only once section 3 is complete.

### 2c. Running the checks
1. `python ops/verify_integrations.py --config-only` makes no network call.
   It lists every setting as set / MISSING (never a secret value) and
   applies the app's own rules (e.g. live Paddle price ids are refused).
2. When everything is set, tell Claude the credentials are ready; then
   `python ops/verify_integrations.py` (and `--send-whatsapp` for one
   message to your own test phone).

The checker makes one small real call per service with synthetic data and
reports a status per integration. It refuses `APP_ENV=production`, never
prints credentials or recipient addresses, and reports PASSED only for
something a real service accepted:

| Integration | What the real check does |
|---|---|
| Gemini | One synthetic prompt |
| Resend | One email to Resend's test inbox (or your own) |
| WhatsApp | Read-only lookup of the test number, signed with `appsecret_proof` (so the app secret is checked too); with `--send-whatsapp`, one message to your own phone |
| Paddle (sandbox) | Each configured price exists and is active in the **sandbox**. Read-only: no checkout, transaction or charge. Refuses anything not sandbox |
| Turnstile | One siteverify with a dummy token: proves the secret is valid. Cloudflare's dummy keys are refused as proof |
| Sentry | One synthetic event, tagged with `SENTRY_ENVIRONMENT` (refuses `production`) |

Not testable from a shell (needs the approved staging deploy): a Paddle
sandbox checkout delivering a signed webhook to staging, and an inbound
WhatsApp message reaching the staging webhook.

## 3. Railway staging setup (exact order)

Project layout: a **staging** environment with its own PostgreSQL service
(called `Postgres` below; use your service's exact name) and the backend
service `pacific-victory`, deploying branch
`claude/jantar-staging-pilot-readiness` from the repository root
`Dockerfile`. The container runs `alembic upgrade head` and then starts
uvicorn on Railway's `PORT`.

Kinds: **secret**: never shown or shared; **config**: a non-secret value;
**reference**: Railway fills it in from another service.

Before you start, check that the environment picker at the top of the
Railway dashboard says **staging** on every screen. Enter each variable on
`pacific-victory`, Variables tab, in the staging environment only.

### Step 1: required before the first deploy (the app refuses to start without them)
| # | Variable | Kind | Value |
|---|---|---|---|
| 1 | `APP_ENV` | config | `staging` |
| 2 | `DATABASE_URL` | reference | `${{Postgres.DATABASE_URL}}`, typed exactly so (with your Postgres service's name). This is the private-network URL; Railway's private network is scoped to this environment, so it cannot reach production's database. Never paste a URL, and never use `DATABASE_PUBLIC_URL`: the app refuses `*.rlwy.net` proxy addresses when `APP_ENV=staging`. |
| 3 | `ADMIN_API_KEY` | secret | new random value (command below). In staging it no longer signs anyone in (MFA does), but it must still be 32+ characters. |
| 4 | `ACTIVATION_TOKEN_SECRET` | secret | new random value |
| 5 | `MFA_ENCRYPTION_KEY` | secret | new random value. Encrypts admins' authenticator secrets; changing or losing it means every platform admin must have MFA reset. To rotate later, move the old value to `MFA_ENCRYPTION_KEY_PREVIOUS` first. Keep a copy in your password manager. |
| 6 | `FRONTEND_BASE_URL` | config | `https://staging.jantarai.com` |
| 7 | `ALLOWED_ORIGINS` | config | `https://staging.jantarai.com` (exactly this; the localhost defaults are for development) |
| 8 | `PADDLE_ENVIRONMENT` | config | `sandbox`. The app refuses to start on staging with anything else, and refuses live price ids in sandbox. |
| 9 | `PADDLE_PRICE_ID_STARTER`, `PADDLE_PRICE_ID_GROWTH`, `PADDLE_PRICE_ID_PRO` | config | the three monthly prices from the Paddle **sandbox** account (`pri_` + 26 characters), all different. Required whenever `PADDLE_ENVIRONMENT=sandbox`. |
| 10 | `GEMINI_API_KEY` | secret | a staging-only key from Google AI Studio (`AIza…`). The app needs it to start. |
| 11 | `SENTRY_ENVIRONMENT` | config | `staging` (it defaults to `production`). Set it now even if Sentry comes later. |

Generate each random secret on your own computer and paste it straight
into Railway (a different value for each, never copied from production):
```
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

### Step 2: leave unset on Railway
| Variable | Why |
|---|---|
| `FORWARDED_ALLOW_IPS`, `TRUSTED_PROXY_CIDRS` | Railway publishes no stable proxy address range (see `.env.example`); trusting a guessed one would let visitors fake their IP. Never set `*`. |
| `ADMIN_API_KEY_BREAK_GLASS`, `ADMIN_API_KEY_PREVIOUS`, `MFA_ENCRYPTION_KEY_PREVIOUS` | emergencies and rotations only |
| `DISABLE_DOCS` | already forced off when `APP_ENV=staging` |
| `DEMO_CHAT_RESTAURANT_ID` | optional; set to a synthetic test restaurant's id only if you want the public demo chat on staging |
| `PORT`, `RAILWAY_*` | Railway sets these itself |
| `BACKGROUND_JOBS_ENABLED`, `LOG_DIR`, `GEMINI_MODEL_NAME`, `WHATSAPP_API_VERSION`, `SIGNUP_EMAIL_HOURLY_BUDGET`, `SENTRY_TRACES_SAMPLE_RATE`, `WIDGET_PREVIEW_ORIGIN` | the defaults are correct |

### Step 3: integrations (can be added after the first deploy; Railway then asks you to deploy the change)
| Variable | Kind | Where it comes from |
|---|---|---|
| `RESEND_API_KEY` | secret | Resend, API Keys, a new key with sending access (`re_…`) |
| `EMAIL_FROM` | config | e.g. `Jantar AI <noreply@staging.jantarai.com>`; the domain must be *Verified* in Resend, Domains |
| `TURNSTILE_SITE_KEY` | config (public) | Cloudflare, Turnstile, a widget for `staging.jantarai.com` |
| `TURNSTILE_SECRET_KEY` | secret | the same widget. Strongly recommended on Railway, because every visitor shares one per-IP rate-limit bucket there. Not Cloudflare's dummy test keys. |
| `SENTRY_DSN` | secret | Sentry, a project for staging, Client Keys (DSN) |
| `WHATSAPP_ACCESS_TOKEN` | secret | Meta Business settings, System users, a token with `whatsapp_business_messaging` |
| `WHATSAPP_APP_SECRET` | secret | Meta app dashboard, App settings, Basic. **Required whenever the access token is set** (the app refuses to start otherwise). |
| `WHATSAPP_VERIFY_TOKEN` | secret | a new random value; the same value goes into Meta's webhook settings |
| `PADDLE_WEBHOOK_SECRET` | secret | Paddle **sandbox**, Developer tools, Notifications, the destination's secret key |
| `PADDLE_CHECKOUT_TOKEN_SECRET` | secret | a new random value. Set it together with `PADDLE_WEBHOOK_SECRET` (the app refuses one without the other). |

Paddle safety: use only the sandbox account (sandbox-vendors.paddle.com).
The backend never calls the Paddle API, so no Paddle API key belongs on
`pacific-victory`. The staging frontend (Vercel, staging scope) takes
`PADDLE_ENVIRONMENT=sandbox`, the sandbox `PADDLE_CLIENT_TOKEN` (`test_…`;
the page refuses a `live_` token in sandbox) and the same three price ids.

### Step 4: domain and health check (owner)
1. `pacific-victory`, Settings, Networking: add the custom domain
   `api-staging.jantarai.com` and create the DNS record Railway shows.
   The staging frontend is fixed to this address (`frontend/js/jantar-env.js`),
   and sign-in cookies need it to share the `jantarai.com` site.
2. Settings, Deploy: set the healthcheck path to `/health` (Railway ignores
   the Dockerfile's own `HEALTHCHECK`).
3. Deploy only after Step 1 is complete; the deploy log must end without
   `STARTUP FAILED`, and `https://api-staging.jantarai.com/health` must answer.

### Step 5: first super admin (after the first deploy)
The static key does not work on staging, so create an individual admin
from a shell inside the running staging container. The private
`DATABASE_URL` is reachable there and not from your laptop:
```
railway ssh --service pacific-victory --environment staging
python ops/platform_admin.py create --email you@yourcompany.example --role super_admin
#   (asks for the password twice, without showing it or saving it in history)
python ops/platform_admin.py list
```
Then sign in at `https://staging.jantarai.com/login.html` and set up MFA.
Create a second super admin the same way (needed for MFA recovery).

### Step 6: checker-only values (never on `pacific-victory`)
Put these before the command when you run the checker
(`railway run --environment staging …`), not in Railway:
`PADDLE_SANDBOX_API_KEY` (secret; sandbox key with prices: read,
`pdl_sdbx_…`), `INTEGRATION_TEST_WHATSAPP_PHONE_NUMBER_ID` (config; the
Meta test number's id), `INTEGRATION_TEST_WHATSAPP_TO` (your own phone,
a Meta test recipient), optional `INTEGRATION_TEST_EMAIL_TO`.
`railway run` runs on your computer, where the private `DATABASE_URL` does
not resolve. That is fine: the checker never opens the database.

Also: take a backup before the first migration once real test data exists
(`ops/BACKUP_AND_RESTORE.md`).
