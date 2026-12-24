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

Staging backend (`api-staging.jantarai.com`, Railway staging service):

| Setting | Value / where to get it |
|---|---|
| `APP_ENV` | `staging` |
| `DATABASE_URL` | the staging PostgreSQL URL (never production) |
| `ADMIN_API_KEY`, `ACTIVATION_TOKEN_SECRET`, `MFA_ENCRYPTION_KEY`, `PADDLE_CHECKOUT_TOKEN_SECRET` | each a new random 32+ character value (command above) |
| `ADMIN_API_KEY_BREAK_GLASS` | leave unset |
| `FRONTEND_BASE_URL` | `https://staging.jantarai.com` |
| `ALLOWED_ORIGINS` | `https://staging.jantarai.com` |
| `FORWARDED_ALLOW_IPS` | the Railway proxy addresses (see `.env.example`) |
| `GEMINI_API_KEY` | Google AI Studio, API keys, a key used only for staging (`AIza…`) |
| `RESEND_API_KEY` | Resend, API Keys, a new key with "sending access" (`re_…`) |
| `EMAIL_FROM` | e.g. `Jantar AI <noreply@staging.jantarai.com>`; the domain must show *Verified* in Resend, Domains |
| `WHATSAPP_ACCESS_TOKEN` | Meta Business, System users, token with `whatsapp_business_messaging` for the app |
| `WHATSAPP_APP_SECRET` | Meta app dashboard, App settings, Basic, App secret |
| `WHATSAPP_VERIFY_TOKEN` | any random string; the same value goes into Meta's webhook settings |
| `PADDLE_ENVIRONMENT` | `sandbox` |
| `PADDLE_PRICE_ID_STARTER`, `_GROWTH`, `_PRO` | the three monthly **sandbox** price ids (`pri_…`), Catalog, Products |
| `PADDLE_WEBHOOK_SECRET` | Paddle sandbox, Developer tools, Notifications, the destination's secret key |
| `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET_KEY` | Cloudflare, Turnstile, a widget for `staging.jantarai.com` (not the dummy test keys) |
| `SENTRY_DSN` | Sentry, a project for staging, Client Keys (DSN) |
| `SENTRY_ENVIRONMENT` | `staging` (the app defaults to `production`) |

Staging frontend (`staging.jantarai.com`, Vercel, staging scope only):
`PADDLE_ENVIRONMENT=sandbox`, `PADDLE_CLIENT_TOKEN` (sandbox client-side
token, starts `test_`), and the same three sandbox `PADDLE_PRICE_ID_*`.

Checker only (where you run `ops/verify_integrations.py`):
`PADDLE_SANDBOX_API_KEY` (sandbox API key with *prices: read*, starts
`pdl_sdbx_`), `INTEGRATION_TEST_WHATSAPP_PHONE_NUMBER_ID` (the Meta **test**
number's phone number id), `INTEGRATION_TEST_WHATSAPP_TO` (your own phone,
added as a test recipient in Meta), optional `INTEGRATION_TEST_EMAIL_TO`
(an inbox you own; otherwise Resend's test inbox `delivered@resend.dev`).

External dashboard settings (needed for end-to-end, after an approved
staging deploy): Meta webhook callback
`https://api-staging.jantarai.com/webhooks/whatsapp` with the verify token
and the `messages` field subscribed; Paddle sandbox notification destination
`https://api-staging.jantarai.com/webhooks/paddle`; the test WhatsApp number
registered to a synthetic test restaurant in the platform dashboard.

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

## 3. Staging configuration checklist
* `APP_ENV=staging`; PostgreSQL `DATABASE_URL`; `alembic upgrade head` succeeds.
* `ADMIN_API_KEY` (32+), `ACTIVATION_TOKEN_SECRET` (32+), `MFA_ENCRYPTION_KEY` (32+).
  The app refuses to start without them (`app/config.py`, `deployed_environment_problems`).
* `FRONTEND_BASE_URL` and `ALLOWED_ORIGINS` = the staging frontend over https.
* `FORWARDED_ALLOW_IPS` set to the proxy's addresses (see `.env.example`).
* `GET /health` answers 200; the API docs are off in staging.
* Backups: `ops/BACKUP_AND_RESTORE.md` (take one before the first migration).
