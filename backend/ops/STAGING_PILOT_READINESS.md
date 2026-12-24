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

With the staging environment variables loaded (never production; the tool
refuses `APP_ENV=production`):

```
python ops/verify_integrations.py            # all six
python ops/verify_integrations.py --only gemini,sentry
python ops/verify_integrations.py --send-whatsapp   # also one WhatsApp test message
```

The tool makes one small real call per service with synthetic data, and
prints a status per integration. It never prints credentials or recipient
addresses, and it only reports PASSED for something a real service
accepted.

| Integration | What the tool does | What the owner must provide |
|---|---|---|
| Gemini | One synthetic prompt | `GEMINI_API_KEY` (staging key) |
| Resend | Sends one email to Resend's test inbox `delivered@resend.dev` (or `INTEGRATION_TEST_EMAIL_TO`, an inbox you own) | `RESEND_API_KEY`, `EMAIL_FROM` on a domain verified in Resend |
| WhatsApp | Read-only lookup of the sender number; with `--send-whatsapp`, one message to your own test phone | `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `INTEGRATION_TEST_WHATSAPP_TO` (your test phone, registered as a Meta test recipient) |
| Paddle (sandbox) | Confirms each configured price exists and is active in the **sandbox** (read-only; no checkout or charge). Refuses anything not sandbox | `PADDLE_ENVIRONMENT=sandbox`, `PADDLE_SANDBOX_API_KEY` (`pdl_sdbx_…`), `PADDLE_WEBHOOK_SECRET`, the sandbox price ids |
| Turnstile | One siteverify call with a dummy token (proves the secret is valid). Cloudflare's dummy test keys are rejected as proof | `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET_KEY` for the staging hostname |
| Sentry | Sends one synthetic event | `SENTRY_DSN` for a staging project, `SENTRY_ENVIRONMENT=staging` |

Two things the tool cannot test from a shell, which need a deployed staging
site (owner approval required): a Paddle sandbox checkout delivering a
signed webhook to staging, and an inbound WhatsApp message delivered to the
staging webhook URL.

## 3. Staging configuration checklist
* `APP_ENV=staging`; PostgreSQL `DATABASE_URL`; `alembic upgrade head` succeeds.
* `ADMIN_API_KEY` (32+), `ACTIVATION_TOKEN_SECRET` (32+), `MFA_ENCRYPTION_KEY` (32+).
  The app refuses to start without them (`app/config.py`, `deployed_environment_problems`).
* `FRONTEND_BASE_URL` and `ALLOWED_ORIGINS` = the staging frontend over https.
* `FORWARDED_ALLOW_IPS` set to the proxy's addresses (see `.env.example`).
* `GET /health` answers 200; the API docs are off in staging.
* Backups: `ops/BACKUP_AND_RESTORE.md` (take one before the first migration).
