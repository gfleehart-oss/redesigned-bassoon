"""Developer tools for price permission and price changes. Run from the repo root.

    python3 scripts/price_admin.py allow EMAIL
    python3 scripts/price_admin.py deny EMAIL
    python3 scripts/price_admin.py price QUOTE_ID AMOUNT "REASON"

Uses DATABASE_URL when set, else WBS_DB. A price change is written to the quote's history
and price versions as "developer".
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from web.adjust import AdjustError, add_version, override_price, parse_price  # noqa: E402
from web.db import connect, now  # noqa: E402


def open_db():
    url = os.environ.get("DATABASE_URL", "")
    if url:
        from web.pg import connect_postgres

        return connect_postgres(url)
    return connect(os.environ.get("WBS_DB", "instance/palletquote.sqlite3"))


def set_permission(db, email: str, allowed: bool) -> str:
    done = db.execute("UPDATE users SET can_price = ? WHERE lower(email) = lower(?)", (int(allowed), email))
    if done.rowcount != 1:
        raise AdjustError(f"No user with the email {email}. They need to sign in or be added first.")
    db.commit()
    return f"{email} {'can now' if allowed else 'can no longer'} change prices."


def set_price(db, quote_id: int, amount: str, reason: str) -> str:
    price, reason = parse_price({"price": amount, "reason": reason})
    quote = db.execute("SELECT * FROM quotes WHERE id = ?", (quote_id,)).fetchone()
    if quote is None or quote["status"] != "confirmed" or not quote["selected_json"]:
        raise AdjustError("That quote has no confirmed price to change. A booked quote is not changed.")
    at = now()
    selected = override_price(json.loads(quote["selected_json"]), price, reason, "developer", at)
    lines = [" ".join(str(part) for part in line) for line in json.loads(quote["lines_json"])]
    versions = add_version(quote["versions_json"], selected, json.loads(quote["plan_json"]), lines, "developer", at)
    done = db.execute(
        "UPDATE quotes SET selected_json = ?, versions_json = ?, version = version + 1 "
        "WHERE id = ? AND version = ? AND status = 'confirmed'",
        (json.dumps(selected), versions, quote_id, quote["version"]),
    )
    if done.rowcount != 1:
        db.rollback()
        raise AdjustError("The quote changed while this ran. Run it again.")
    db.execute(
        "INSERT INTO events (quote_id, user_id, at, kind, detail_json) VALUES (?, NULL, ?, 'price_override', ?)",
        (quote_id, at, json.dumps({**selected["override"], "carrier": selected["carrier"]})),
    )
    db.commit()
    return f"Quote {quote_id} is now ${price:,.2f}."


def main(argv: list[str]) -> int:
    commands = {"allow": 1, "deny": 1, "price": 3}
    if not argv or argv[0] not in commands or len(argv) != 1 + commands[argv[0]]:
        print(__doc__, file=sys.stderr)
        return 2
    db = open_db()
    try:
        if argv[0] == "price":
            print(set_price(db, int(argv[1]), argv[2], argv[3]))
        else:
            print(set_permission(db, argv[1], argv[0] == "allow"))
    except (AdjustError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
