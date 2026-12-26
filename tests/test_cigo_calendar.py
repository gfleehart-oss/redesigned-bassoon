"""Cigo webhook, Odoo-confirmed step, and the shared calendar writer. All fakes, no network."""

from __future__ import annotations

import json
import time

import pytest

pytest.importorskip("flask")

from integrations import gcal  # noqa: E402
from web import calendar_sync, cigowebhook  # noqa: E402
from web.db import connect  # noqa: E402
from test_web import PASSWORD, app, fake, login, make_app, new_quote, page, post, rep, sleeps, stocked  # noqa: E402,F401
from test_routes import boss  # noqa: E402,F401


class FakeCalendar:
    def __init__(self):
        self.events, self.calls, self.fail = {}, [], False

    def get(self, event_id):
        self.calls.append(("get", event_id))
        if self.fail:
            raise gcal.CalendarError("down", 500)
        return self.events.get(event_id)

    def insert(self, event_id, body):
        self.calls.append(("insert", event_id))
        if self.fail:
            raise gcal.CalendarError("down", 500)
        if event_id in self.events:
            return False
        self.events[event_id] = dict(body)
        return True

    def patch(self, event_id, body):
        self.calls.append(("patch", event_id))
        if self.fail:
            raise gcal.CalendarError("down", 500)
        self.events[event_id].update(body)


def _confirmed_quote(client, app):
    stocked(client)
    url = new_quote(client, lines="CAN24 20")
    qid = int(url.rstrip("/").split("/")[-1])
    conn = connect(app.config["DATABASE"])
    conn.execute("UPDATE quotes SET status = 'confirmed', plan_json = ? WHERE id = ?",
                 (json.dumps({"pallets": [{"weight_lb": 900, "items": [{"sku": "CAN24", "case_count": 20}]}]}), qid))
    conn.execute("INSERT INTO cigo_links (job_id, quote_id, created_at) VALUES ('J1', ?, 'x')", (qid,))
    conn.commit()
    conn.close()
    return url, qid


def _payload(job="J1", day="2026-12-30", removed=False):
    body = {"itinerary_id": "IT9", "date": day, "vehicle": {"name": "905"},
            "stops": [{"job_id": job, "position": 1}, {"job_id": "other", "position": 2}]}
    return {"event": "itinerary.deleted" if removed else "itinerary.updated", "itinerary": body}


def _post_signed(client, app, body, *, secret="s3", account="acct", stamp=None, sig=None):
    stamp = str(int(time.time())) if stamp is None else stamp
    sig = cigowebhook.sign(account, secret, body, stamp) if sig is None else sig
    return client.post("/webhooks/cigo", data=json.dumps(body), content_type="application/json",
                       headers={"X-Cigo-Tracker-Timestamp": stamp, "X-Cigo-Tracker-Signature": sig})


@pytest.fixture
def hooked(app):
    s = app.config["SETTINGS"]
    object.__setattr__(s, "cigo_webhook_id", "acct") if s.__class__.__dataclass_params__.frozen else setattr(s, "cigo_webhook_id", "acct")
    object.__setattr__(s, "cigo_webhook_secret", "s3") if s.__class__.__dataclass_params__.frozen else setattr(s, "cigo_webhook_secret", "s3")
    app.config["CALENDAR"] = FakeCalendar()
    return app


def test_rejects_bad_stale_and_unset(hooked):
    c = hooked.test_client()
    assert _post_signed(c, hooked, _payload(), sig="00").status_code == 401
    assert _post_signed(c, hooked, _payload(), stamp=str(int(time.time()) - 4000)).status_code == 401
    s = hooked.config["SETTINGS"]
    object.__setattr__(s, "cigo_webhook_secret", "")
    assert _post_signed(c, hooked, _payload()).status_code == 401


def test_route_is_recorded_and_repeat_is_ignored(hooked):
    client = hooked.test_client()
    owner = hooked.test_client()
    login(owner, "rep@example.com")
    url, qid = _confirmed_quote(owner, hooked)
    plain = hooked.test_client()
    body = _payload()
    assert _post_signed(plain, hooked, body, stamp="1").status_code == 401
    now = str(int(time.time()))
    assert _post_signed(plain, hooked, body, stamp=now).status_code == 200
    again = _post_signed(plain, hooked, body, stamp=now)
    assert again.get_json()["status"] == "repeat"
    conn = connect(hooked.config["DATABASE"])
    row = conn.execute("SELECT * FROM cigo_route_state WHERE quote_id = ?", (qid,)).fetchone()
    assert row["route_date"] == "2026-12-30" and row["truck"] == "905" and row["stop_count"] == 2
    conn.close()
    assert hooked.config["CALENDAR"].events == {}  # Odoo not confirmed yet


def test_calendar_waits_for_odoo_then_writes_and_keeps_markers(hooked, boss):
    owner = hooked.test_client()
    login(owner, "rep@example.com")
    url, qid = _confirmed_quote(owner, hooked)
    plain = hooked.test_client()
    _post_signed(plain, hooked, _payload())
    cal = hooked.config["CALENDAR"]
    assert cal.events == {}
    resp = post(boss, url + "/odoo-confirmed", url)
    assert len(cal.events) == 1
    event_id, event = next(iter(cal.events.items()))
    assert event["start"] == {"date": "2026-12-30"} and event["end"] == {"date": "2026-12-31"}
    assert "905" in event["summary"] and " - 1P" in event["summary"]
    cal.events[event_id]["summary"] = "L - P - " + event["summary"]  # warehouse marks it
    _post_signed(plain, hooked, _payload(day="2027-01-04"), stamp=str(int(time.time()) + 1))
    assert cal.events[event_id]["summary"].startswith("L - P - ")
    assert cal.events[event_id]["start"] == {"date": "2027-01-04"}


def test_deleted_event_is_not_recreated_and_removed_route_is_marked(hooked, boss):
    owner = hooked.test_client()
    login(owner, "rep@example.com")
    url, qid = _confirmed_quote(owner, hooked)
    plain = hooked.test_client()
    _post_signed(plain, hooked, _payload())
    post(boss, url + "/odoo-confirmed", url)
    cal = hooked.config["CALENDAR"]
    event_id = next(iter(cal.events))
    _post_signed(plain, hooked, _payload(removed=True), stamp=str(int(time.time()) + 1))
    assert cal.events[event_id]["summary"].startswith("CANCELLED - ")
    del cal.events[event_id]
    conn = connect(hooked.config["DATABASE"])
    assert calendar_sync.sync_quote(conn, qid, cal) == "deleted_on_calendar"
    assert cal.events == {}
    conn.close()


def test_calendar_error_is_recorded_not_raised(hooked, boss):
    owner = hooked.test_client()
    login(owner, "rep@example.com")
    url, qid = _confirmed_quote(owner, hooked)
    _post_signed(hooked.test_client(), hooked, _payload())
    hooked.config["CALENDAR"].fail = True
    assert post(boss, url + "/odoo-confirmed", url).status_code in (200, 302)
    conn = connect(hooked.config["DATABASE"])
    assert conn.execute("SELECT state FROM calendar_events WHERE quote_id = ?", (qid,)).fetchone()["state"] == "error"
    hooked.config["CALENDAR"].fail = False
    assert calendar_sync.sync_all_pending(conn, hooked.config["CALENDAR"]).get("ok") == 1
    conn.close()


def test_only_dispatch_users_confirm_odoo(hooked):
    owner = hooked.test_client()
    login(owner, "rep@example.com")
    url, qid = _confirmed_quote(owner, hooked)
    assert owner.post(url + "/odoo-confirmed", data={"_csrf": "x"}).status_code in (400, 403)


def test_event_id_is_valid_and_stable():
    one = gcal.event_id_for(7)
    assert one == gcal.event_id_for(7) != gcal.event_id_for(8)
    assert set(one) <= set("0123456789abcdefghijklmnopqrstuv") and 5 <= len(one) <= 1024


def test_google_client_insert_conflict_and_get_deleted():
    seen = []

    def send(method, url, headers, body):
        seen.append((method, url.split("/events")[-1]))
        if method == "POST":
            return 409, b"{}"
        return 200, b'{"status": "cancelled"}'

    cal = gcal.GoogleCalendar("cal@group", lambda: "tok", send=send)
    assert cal.insert("qbabc12", {"summary": "x"}) is False
    assert cal.get("qbabc12") is None
    assert "tok" not in repr(cal)


def test_keyless_token_chain_and_cache():
    calls = []

    def send(method, url, headers, body):
        calls.append(url.split("?")[0].rsplit("/", 1)[-1])
        if "metadata" in url:
            assert headers["Metadata-Flavor"] == "Google"
            return 200, b'{"access_token": "own"}'
        if "signJwt" in url:
            assert headers["Authorization"] == "Bearer own"
            assert b"calendar.events" in body
            return 200, b'{"signedJwt": "signed"}'
        assert b"assertion=signed" in body
        return 200, b'{"access_token": "cal"}'

    token = gcal.keyless_token("w@p.iam.gserviceaccount.com", send=send, clock=lambda: 100.0)
    assert token() == "cal" and token() == "cal"
    assert len(calls) == 3  # second call came from the cache


def test_keyless_refusal_is_a_calendar_error():
    token = gcal.keyless_token("w@p.iam.gserviceaccount.com", send=lambda *a: (403, b"{}"))
    with pytest.raises(gcal.CalendarError):
        token()


def _cigo_sample(event="ITINERARY_ACTION_UPDATED", stops=("stop1", "stop2")):
    """The shape Cigo's own test button sent on 2026-12-21: id at the top, vehicle is a list, stops carry stop_id."""

    return {"event": event, "itinerary_id": "3fcd", "status": "Itinerary Updated", "timestamp": "2026-12-21T16:09:55+00:00",
            "itinerary": {"date": "2026-12-23", "stops_count": len(stops), "stops": [{"stop_id": s} for s in stops],
                          "vehicle": [{"id": "veh-001", "plate": "ABC123", "type": "truck"}]}}


def test_cigo_sample_shape_is_read(hooked):
    owner = hooked.test_client()
    login(owner, "rep@example.com")
    url, qid = _confirmed_quote(owner, hooked)
    conn = connect(hooked.config["DATABASE"])
    conn.execute("UPDATE cigo_links SET job_id = 'stop2' WHERE quote_id = ?", (qid,))
    conn.commit()
    conn.close()
    assert _post_signed(hooked.test_client(), hooked, _cigo_sample()).status_code == 200
    conn = connect(hooked.config["DATABASE"])
    row = conn.execute("SELECT * FROM cigo_route_state WHERE quote_id = ?", (qid,)).fetchone()
    assert (row["itinerary_id"], row["route_date"], row["truck"], row["position"], row["removed"]) == ("3fcd", "2026-12-23", "ABC123", 2, 0)
    conn.close()
    _post_signed(hooked.test_client(), hooked, _cigo_sample("ITINERARY_ACTION_DELETED"), stamp=str(int(time.time()) + 1))
    conn = connect(hooked.config["DATABASE"])
    assert conn.execute("SELECT removed FROM cigo_route_state WHERE quote_id = ?", (qid,)).fetchone()["removed"] == 1
    conn.close()
