"""Google Calendar client for the shared WBS calendar. One calendar, events keyed by our own id.

The service account must be shared on that calendar as an editor. Nothing here
deletes an event. The app only inserts and patches.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://www.googleapis.com/calendar/v3"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/calendar.events"


class CalendarError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _send(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=20) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except (urllib.error.URLError, http.client.HTTPException, OSError):
        raise CalendarError("Google Calendar did not answer.") from None


def event_id_for(quote_id: int) -> str:
    """A stable Google event id for one quote. Google allows only a-v and 0-9."""

    return "qb" + hashlib.sha1(f"wbs-quote-{quote_id}".encode()).hexdigest()[:24]


def service_account_token(info: dict, send=_send, clock=time.time):
    """A function that returns a bearer token for this service account, cached until near expiry."""

    from authlib.jose import jwt

    cache = {"token": "", "until": 0.0}

    def token() -> str:
        now = clock()
        if cache["token"] and now < cache["until"]:
            return cache["token"]
        claims = {"iss": info["client_email"], "scope": SCOPE, "aud": TOKEN_URL, "iat": int(now), "exp": int(now) + 3600}
        assertion = jwt.encode({"alg": "RS256", "typ": "JWT"}, claims, info["private_key"]).decode()
        form = urllib.parse.urlencode(
            {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion}).encode()
        status, raw = send("POST", TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"}, form)
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            data = {}
        if status != 200 or not data.get("access_token"):
            raise CalendarError("Google rejected the calendar service account.", status)
        cache["token"], cache["until"] = data["access_token"], now + 3000
        return cache["token"]

    return token


METADATA_TOKEN = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
SIGN_JWT = "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{email}:signJwt"


def keyless_token(email: str, send=_send, clock=time.time):
    """A token provider that needs no key file. Cloud Run's own identity asks Google to sign
    a login for ``email`` (it needs Service Account Token Creator on that account), and the
    signed login is traded for a calendar token. Org policies that block key files do not block this."""

    cache = {"token": "", "until": 0.0}

    def _json(status, raw):
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            data = {}
        return data if isinstance(data, dict) else {}

    def token() -> str:
        now = clock()
        if cache["token"] and now < cache["until"]:
            return cache["token"]
        status, raw = send("GET", METADATA_TOKEN, {"Metadata-Flavor": "Google"}, None)
        own = _json(status, raw).get("access_token")
        if status != 200 or not own:
            raise CalendarError("Could not get this service's own Google identity.", status)
        claims = {"iss": email, "sub": email, "scope": SCOPE, "aud": TOKEN_URL, "iat": int(now), "exp": int(now) + 3600}
        status, raw = send("POST", SIGN_JWT.format(email=urllib.parse.quote(email, safe="@")),
                           {"Authorization": "Bearer " + own, "Content-Type": "application/json"},
                           json.dumps({"payload": json.dumps(claims)}).encode())
        signed = _json(status, raw).get("signedJwt")
        if status != 200 or not signed:
            raise CalendarError("Google would not sign for the calendar account (check Token Creator access).", status)
        form = urllib.parse.urlencode(
            {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": signed}).encode()
        status, raw = send("POST", TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"}, form)
        data = _json(status, raw)
        if status != 200 or not data.get("access_token"):
            raise CalendarError("Google rejected the calendar account's login.", status)
        cache["token"], cache["until"] = data["access_token"], now + 3000
        return cache["token"]

    return token


class GoogleCalendar:
    def __init__(self, calendar_id: str, token, send=_send):
        self.calendar_id = calendar_id
        self._token = token
        self._send = send

    def __repr__(self) -> str:  # never print credentials
        return f"GoogleCalendar({self.calendar_id!r})"

    def _call(self, method: str, event_id: str | None, payload: dict | None = None) -> tuple[int, dict]:
        path = f"{API}/calendars/{urllib.parse.quote(self.calendar_id, safe='')}/events"
        if event_id:
            path += "/" + urllib.parse.quote(event_id, safe="")
        headers = {"Authorization": "Bearer " + self._token(), "Content-Type": "application/json"}
        status, raw = self._send(method, path, headers, None if payload is None else json.dumps(payload).encode())
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        return status, data if isinstance(data, dict) else {}

    def get(self, event_id: str) -> dict | None:
        status, data = self._call("GET", event_id)
        if status == 404 or (status == 200 and data.get("status") == "cancelled"):
            return None  # never made, or deleted from the calendar
        if status != 200:
            raise CalendarError(f"Google Calendar refused the read ({status}).", status)
        return data

    def insert(self, event_id: str, body: dict) -> bool:
        """True when created. False when an event with this id already exists."""

        status, _ = self._call("POST", None, {**body, "id": event_id})
        if status == 409:
            return False
        if status not in (200, 201):
            raise CalendarError(f"Google Calendar refused the new event ({status}).", status)
        return True

    def patch(self, event_id: str, body: dict) -> None:
        status, _ = self._call("PATCH", event_id, body)
        if status != 200:
            raise CalendarError(f"Google Calendar refused the change ({status}).", status)
