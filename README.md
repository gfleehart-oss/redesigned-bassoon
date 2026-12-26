# PalletQuote

PalletQuote is a multi-company freight quote desk. It plans pallets from a SKU catalog, ranks LTL carrier quotes, and keeps a shared desk for one company's signed-in users.

The quoting engine is the `palletquote` package: compact, safe, and split pallet plans, freight class, markup, and quote ranking. The `web/` app sits on top of it. HTTP to Priority1 lives in `integrations/priority1.py`. Production booking stays off unless `WBS_ALLOW_PRODUCTION_BOOKING=1`. Leave `P1_BASE_URL` unset to keep the Priority1 sandbox.

Each company needs its own:

- database (`DATABASE_URL` or `WBS_DB`)
- origin (`ORIGIN_JSON`, `WBS_ORIGIN_FILE`, or `WBS_ORIGIN_ZIP`)
- allowed email domains (`ALLOWED_EMAIL_DOMAINS`) for Google sign-in
- SKU catalog
- rates, if that company prices anything besides carrier LTL

Nothing in this repo is a live customer database, origin, or catalog for a new company. `config/wbs_rates.json` is an example rate file, not a default.

## Run locally

Python 3.11+.

```bash
pip install -e ".[web,dev]"
export WBS_LOCAL_LOGIN=1
export WBS_ORIGIN_ZIP=10001
# optional: export P1_API_KEY=...   never commit a key
flask --app web:create_app create-user you@example.com "Your Name" --admin
flask --app web:create_app run
```

Local password login works when `WBS_LOCAL_LOGIN=1`. Google sign-in stays off until `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, and `ALLOWED_EMAIL_DOMAINS` are all set. An unset domain list does not fall back to any company domain.

Without `WBS_ORIGIN_ZIP` or an origin file / `ORIGIN_JSON`, the app will not guess a ship-from ZIP.

## Environment

Existing `WBS_*` names still work. A new company must set at least:

| Variable | Why |
| --- | --- |
| `WBS_SECRET_KEY` | Session secret. Required on Cloud Run and when `WBS_SECURE_COOKIES=1` |
| `WBS_ORIGIN_ZIP` or `ORIGIN_JSON` | Ship-from ZIP and booking address. No default ZIP |
| `ALLOWED_EMAIL_DOMAINS` | Required for Google sign-in |
| `DATABASE_URL` or `WBS_DB` | This company's quote database |
| `P1_API_KEY` | Priority1 key, when quoting carriers |

Optional:

| Variable | Default |
| --- | --- |
| `COMPANY_PROFILE` | `generic`. Set `wbs` only to turn on house-truck pricing, can-pallet and pulp rules, Cigo, CRM lookup, Virginia ZIP tables, and Google Calendar dispatch |
| `WBS_RATES_FILE` | Unset. Generic profile does not load `config/wbs_rates.json` |
| `WBS_ALLOW_PRODUCTION_BOOKING` | Unset. Production booking stays off |
| `P1_BASE_URL` | Priority1 sandbox |
| `WBS_LOCAL_LOGIN` | Unset. Password form hidden |
| `WBS_ORIGIN_FILE` | `instance/origin.json` when that file exists |
| `CRM_DATABASE_URL` | Used only with `COMPANY_PROFILE=wbs` |

See `docs/production-placement.md` and `docs/deploy-cloud-run.md` for hosted placement.

## Tests

```bash
python3 -m pytest -q
```

## Engine

`build_plans` turns order lines into compact, safe, and split pallet plans and a per-pallet handoff. `rank_quotes` filters carrier offers, adds the markup, and returns up to three distinct picks. `confirm_quote` re-quotes one carrier until two consecutive clean readings agree. The package itself makes no HTTP calls.
