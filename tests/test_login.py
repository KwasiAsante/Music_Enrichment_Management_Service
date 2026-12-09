"""Session login page (GitHub issue #15) — app/ui/auth.py."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import settings


def _login(client: TestClient, user: str, password: str, next_path: str = "/"):
    return client.post(
        "/login",
        data={"username": user, "password": password, "next": next_path},
        follow_redirects=False,
    )


def test_login_page_renders(client: TestClient):
    r = client.get("/login")
    assert r.status_code == 200
    assert 'action="/login"' in r.text
    assert 'name="password"' in r.text


def test_logged_out_page_redirect_carries_next(client: TestClient):
    r = client.get("/library?view=enriched", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login?next=%2Flibrary%3Fview%3Denriched"


def test_login_success_redirects_to_next_and_grants_access(client: TestClient, auth):
    r = _login(client, *auth, next_path="/logs")
    assert r.status_code == 303
    assert r.headers["location"] == "/logs"
    assert client.get("/logs", follow_redirects=False).status_code == 200
    # The session also covers the protected APIs.
    assert client.get("/api/v1/settings").status_code == 200


def test_login_failure_rerenders_with_error(client: TestClient, auth):
    r = _login(client, auth[0], "wrong")
    assert r.status_code == 401
    assert "Incorrect username or password." in r.text
    assert client.get("/", follow_redirects=False).status_code == 303


@pytest.mark.parametrize("evil", [
    "//evil.example", "/\\evil.example", "https://evil.example", "evil", "/login", "/logout?x",
])
def test_open_redirects_blocked(client: TestClient, auth, evil):
    r = _login(client, *auth, next_path=evil)
    assert r.headers["location"] == "/"


def test_login_page_redirects_when_already_logged_in(client: TestClient, auth):
    _login(client, *auth)
    r = client.get("/login?next=/help", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/help"


def test_logout_clears_session(client: TestClient, auth):
    _login(client, *auth)
    r = client.post("/logout", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login"
    assert client.get("/", follow_redirects=False).status_code == 303


def test_api_401_when_logged_out_has_login_header(client: TestClient):
    r = client.get("/api/v1/settings")
    assert r.status_code == 401
    assert r.headers["x-login-required"] == "1"
    assert "www-authenticate" not in r.headers


def test_basic_auth_still_accepted_for_scripts(client: TestClient, auth):
    assert client.get("/api/v1/settings", auth=auth).status_code == 200


def test_idle_session_expires_with_expired_flag(client: TestClient, auth, monkeypatch):
    _login(client, *auth)
    real_time = time.time
    # Patch only auth's clock — the cookie signature (itsdangerous) stays
    # valid, as it would for a cookie still inside its longer Max-Age.
    monkeypatch.setattr(
        "app.ui.auth.time",
        SimpleNamespace(time=lambda: real_time() + settings.session_max_age_days * 86400 + 60),
    )
    r = client.get("/help", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login?next=%2Fhelp&expired=1"
    follow = client.get(r.headers["location"])
    assert "session has expired" in follow.text


def test_activity_slides_expiry(client: TestClient, auth, monkeypatch):
    _login(client, *auth)
    start = time.time()
    day = 86400
    max_days = settings.session_max_age_days
    # Visit just before expiry twice; total elapsed exceeds max age but
    # no single idle gap does.
    for elapsed in (max_days * day - 60, 2 * max_days * day - 120):
        monkeypatch.setattr("app.ui.auth.time", SimpleNamespace(time=lambda e=elapsed: start + e))
        assert client.get("/help", follow_redirects=False).status_code == 200


def test_password_change_invalidates_sessions(client: TestClient, auth, monkeypatch):
    _login(client, *auth)
    monkeypatch.setattr(settings, "web_ui_pass", "a-new-password")
    assert client.get("/", follow_redirects=False).status_code == 303


def test_placeholder_password_blocks_login(client: TestClient, monkeypatch):
    monkeypatch.setattr(settings, "web_ui_pass", "PLACEHOLDER_ME")
    page = client.get("/login")
    assert "WEB_UI_PASS" in page.text
    r = _login(client, settings.web_ui_user, "PLACEHOLDER_ME")
    assert r.status_code == 503
    assert client.get("/", follow_redirects=False).status_code == 303


def test_disable_web_ui_auth_skips_login(client: TestClient, monkeypatch):
    monkeypatch.setattr(settings, "disable_web_ui_auth", True)
    assert client.get("/", follow_redirects=False).status_code == 200
    assert "logout-btn" not in client.get("/").text


def test_sidebar_has_logout_when_logged_in(client: TestClient, auth):
    _login(client, *auth)
    assert 'action="/logout"' in client.get("/").text
