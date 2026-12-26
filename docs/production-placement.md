# Production placement

Host PalletQuote on Cloud Run with managed Postgres. Keep one deployment per company until a later pass adds real tenant isolation. Do not turn on production booking as part of that placement.

See `docs/deploy-cloud-run.md` for the hosted service, secrets, and env table.

## Runtime

Cloud Run already runs the container. Bind gunicorn to `0.0.0.0:$PORT`. `GET /healthz` returns `200` and does not touch a database; use it as the startup probe. `GET /healthz?deep=1` is for signed-in admins and reports quoting and CRM connection errors as classes only.

Use managed Postgres (`DATABASE_URL`) for quoting. Cloud Run's disk is ephemeral: a restart, deploy, or spin-down throws away SQLite and `instance/` files. SQLite is for local development only.

Apply `claude/migrations/` out of band with a privileged role. The app refuses migrations when `K_SERVICE` is set.

## Secrets

Set `WBS_SECRET_KEY` from Secret Manager. On Cloud Run (`K_SERVICE`) or when `WBS_SECURE_COOKIES=1`, the app refuses to start if that key is missing. It does not invent a process-lifetime secret in those cases, because a restart would sign everyone out and a guessed or rotated cookie key would not be under operator control.

Local development without those flags may still generate a key for the process lifetime.

Keep `P1_API_KEY`, Google OAuth, `DATABASE_URL`, and any CRM or Cigo credentials in Secret Manager. Never commit them. `WBS_ALLOW_PRODUCTION_BOOKING` stays unset unless an operator explicitly wants live Priority1 dispatch. Leave `P1_BASE_URL` unset so the sandbox host remains the default.

## Quote desk access

This deployment is one company. One SKU catalog, one customer list, one origin.

Any active signed-in user may list, open, and work any quote, including a quote another person started. Privileged actions still need a role:

- `is_admin`: add or disable accounts, and read the deep health report
- `can_price`: change a confirmed customer price
- `can_dispatch`: veto a route, set a delivery date, or mark an order confirmed

Unsigned visitors are sent to sign-in. Disabled accounts cannot keep a session.

Google sign-in requires an explicit `ALLOWED_EMAIL_DOMAINS` list. There is no default company domain.

## Company profile

The default profile is `generic`. It quotes LTL through Priority1 when credentials are present, and it supports the SKU catalog, customers, and quote desk.

Set `COMPANY_PROFILE=wbs` only for a deployment that still needs:

- Can and crowler pallets, 10/11-layer mixes, and full-height can pallets
- Pulp inserts, nested trays, and `SET-*` expansions
- The house truck, region prices, piggyback, and loose stragglers
- Cigo routes, webhooks, and the shared delivery calendar
- CRM lookup against a CRM database
- Virginia ZIP region tables

A new company needs its own database, origin, allowed email domains, SKU catalog, and rates. This pass does not add multi-tenant isolation.
