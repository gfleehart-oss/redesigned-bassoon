# Deploy PalletQuote to Cloud Run

The container serves the Flask app with gunicorn on `0.0.0.0:$PORT`. `GET /healthz` returns 200 and does not touch a database. Use that path for the Cloud Run startup probe.

The app does not run migrations. Apply `claude/migrations/` yourself with a privileged role, via `python -m web.migrate <url>`. On Cloud Run (`K_SERVICE` is set) that command refuses.

Runtime Postgres uses a dedicated role through a transaction pooler. The app connects with psycopg `prepare_threshold=None` and does not set `search_path`. The role's `search_path` must be `public, extensions` so citext comparisons stay case-insensitive.

`WBS_ALLOW_PRODUCTION_BOOKING` stays unset. Leave `P1_BASE_URL` unset so Priority1 stays on the sandbox default. Leave `WBS_LOCAL_LOGIN` unset so password sign-in is off.

Google sign-in is Authlib OIDC. The redirect path is `/auth/google/callback` (https, via `ProxyFix` behind Cloud Run). `email_verified` must be true and the domain must be in `ALLOWED_EMAIL_DOMAINS`. There is no default domain. The first sign-in creates a user who is not an admin. To make the first admin, after that person has signed in once:

```sql
UPDATE users SET is_admin = 1 WHERE email = 'person@example.com';
```

A CRM failure is logged and does not stop the process. Quoting works without `CRM_DATABASE_URL`. CRM lookup runs only when `COMPANY_PROFILE=wbs`. `GET /healthz?deep=1` is signed-in admins only and reports the quoting connection and the CRM connection separately, as an error class only.

## Secrets

Create each secret out of band. Do not put the values in git, in the image, or in this document.

| Secret | Cloud Run env var | What the value is |
| --- | --- | --- |
| `DATABASE_URL` | `DATABASE_URL` | This company's Postgres URL |
| `WBS_SECRET_KEY` | `WBS_SECRET_KEY` | Flask session secret |
| `P1_API_KEY` | `P1_API_KEY` | Priority1 key |
| `GOOGLE_OAUTH_CLIENT_ID` | `GOOGLE_OAUTH_CLIENT_ID` | OAuth client id |
| `GOOGLE_OAUTH_CLIENT_SECRET` | `GOOGLE_OAUTH_CLIENT_SECRET` | OAuth client secret |
| `ORIGIN_JSON` | `ORIGIN_JSON` | This company's ship-from address, contact, and emergency contact |

Set `ALLOWED_EMAIL_DOMAINS` to this company's domains. Set `WBS_ORIGIN_ZIP` if the origin ZIP is not already in `ORIGIN_JSON`.

## Environment variables

| Variable | Hosted | Local / test |
| --- | --- | --- |
| `DATABASE_URL` | Secret Manager | Unset uses SQLite (`WBS_DB` or `instance/palletquote.sqlite3`) |
| `CRM_DATABASE_URL` | Only with `COMPANY_PROFILE=wbs` | Unset. Quoting still starts |
| `WBS_SECRET_KEY` | Secret Manager | Unset generates a key for the process lifetime. Required on Cloud Run and when `WBS_SECURE_COOKIES=1` |
| `P1_API_KEY` | Secret Manager | Sandbox key in the environment, never in git |
| `P1_BASE_URL` | Not set (sandbox default) | Not set |
| `GOOGLE_OAUTH_CLIENT_ID` | Secret Manager | Unset locally unless trying Google sign-in |
| `GOOGLE_OAUTH_CLIENT_SECRET` | Secret Manager | Unset locally |
| `ALLOWED_EMAIL_DOMAINS` | This company's domains | Unset. Google sign-in stays off |
| `COMPANY_PROFILE` | `generic` unless this company needs the WBS rules | `generic` |
| `WBS_SECURE_COOKIES` | `1` | Unset |
| `WBS_CONFIRM_DELAYS` | Optional | Optional comma-separated seconds |
| `ORIGIN_JSON` | This company's origin | Or `WBS_ORIGIN_FILE` / `instance/origin.json` |
| `WBS_LOCAL_LOGIN` | Not set | `1` to keep the local password form |
| `WBS_ALLOW_PRODUCTION_BOOKING` | Not set | Not set. `1` would allow a production Priority1 host |
| `WBS_DB` | Not set | Optional SQLite file path when `DATABASE_URL` is unset |
| `WBS_ORIGIN_FILE` | Not set | Optional path to the origin JSON file |
| `WBS_ORIGIN_ZIP` | Required if origin JSON has no postal code | Required. No default ZIP |
| `WBS_RATES_FILE` | This company's rate file, if any | Unset. The example `config/wbs_rates.json` is not loaded by default |
| `PORT` | Cloud Run sets this | Dockerfile default `8080` |
| `K_SERVICE` | Cloud Run sets this | Unset. When set, the app trusts one proxy and refuses migrations |
