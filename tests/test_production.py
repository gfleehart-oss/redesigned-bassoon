"""Production session secret, and the company quote-desk access rule."""

from __future__ import annotations

import pytest

pytest.importorskip("flask")

from web.app import create_app  # noqa: E402
from web.auth import create_user  # noqa: E402
from web.config import load_settings  # noqa: E402
from web.db import connect  # noqa: E402
from test_web import (  # noqa: E402,F401
    PASSWORD, app, fake, login, make_app, new_quote, page, post, rep, sleeps, stocked,
)


def test_local_dev_still_generates_a_secret_when_none_is_set(monkeypatch):
    monkeypatch.delenv("K_SERVICE", raising=False)
    settings = load_settings(env={})
    assert settings.generated_secret is True
    assert settings.secret_key
    assert settings.secure_cookies is False


def test_cloud_run_refuses_a_missing_secret(monkeypatch):
    monkeypatch.delenv("WBS_SECRET_KEY", raising=False)
    with pytest.raises(ValueError, match="WBS_SECRET_KEY is required"):
        load_settings(env={"K_SERVICE": "wbs-ltl-quoter"})
    monkeypatch.setenv("K_SERVICE", "wbs-ltl-quoter")
    with pytest.raises(ValueError, match="WBS_SECRET_KEY is required"):
        load_settings(env={})


def test_secure_cookies_refuse_a_missing_secret(monkeypatch):
    monkeypatch.delenv("K_SERVICE", raising=False)
    with pytest.raises(ValueError, match="WBS_SECRET_KEY is required"):
        load_settings(env={"WBS_SECURE_COOKIES": "1"})
    settings = load_settings(env={"WBS_SECURE_COOKIES": "1", "WBS_SECRET_KEY": "kept"})
    assert settings.secret_key == "kept" and settings.generated_secret is False


def test_a_blank_secret_is_treated_as_missing_on_cloud_run():
    with pytest.raises(ValueError, match="WBS_SECRET_KEY is required"):
        load_settings(env={"K_SERVICE": "wbs-ltl-quoter", "WBS_SECRET_KEY": "   "})


def test_create_app_refuses_an_empty_secret(tmp_path):
    settings = load_settings(env={"WBS_SECRET_KEY": "k"}, database_path=str(tmp_path / "t.sqlite3"))
    object.__setattr__(settings, "secret_key", "")
    with pytest.raises(ValueError, match="WBS_SECRET_KEY is required"):
        create_app(settings)


def test_a_colleague_can_open_and_update_another_users_quote(app, rep):
    stocked(rep)
    url = new_quote(rep)
    conn = connect(app.config["DATABASE"])
    create_user(conn, "pat@example.com", "Pat Peer", PASSWORD)
    conn.close()
    peer = app.test_client()
    login(peer, "pat@example.com")
    assert "SO12345" in page(peer, "/")
    assert "SO12345" in page(peer, url)
    changed = post(peer, url + "/lines", url, lines="CAN24 4")
    assert "Order lines updated" in changed.get_data(as_text=True)
    assert "CAN24 4" in page(rep, url)


def test_price_and_dispatch_roles_still_gate_another_users_quote(app, rep, fake):
    from test_web import confirmed

    url = confirmed(rep, fake)
    conn = connect(app.config["DATABASE"])
    create_user(conn, "pat@example.com", "Pat Peer", PASSWORD)
    conn.close()
    peer = app.test_client()
    login(peer, "pat@example.com")
    assert peer.post(
        url + "/price",
        data={"_csrf": page(peer, url).split('name="_csrf" value="')[1].split('"')[0],
              "price": "1", "reason": "x", "expect_cents": "1"},
    ).status_code == 403
    assert peer.post(
        url + "/route/veto",
        data={"_csrf": page(peer, url).split('name="_csrf" value="')[1].split('"')[0],
              "route_id": "r1", "reason": "no"},
    ).status_code == 403


def test_unsigned_visitors_cannot_open_a_quote(app, rep):
    stocked(rep)
    url = new_quote(rep)
    guest = app.test_client()
    response = guest.get(url)
    assert response.status_code == 302 and "/login" in response.headers["Location"]
    sku = guest.get("/skus")
    customers = guest.get("/customers")
    assert sku.status_code == 302 and customers.status_code == 302
