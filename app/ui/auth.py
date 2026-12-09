"""Session-cookie login for the browser-facing web UI.

Replaces the old HTTP Basic Auth popup (GitHub issue #15) with a real
``/login`` page:

* Signing in via ``POST /login`` stores the user in a signed session
  cookie (Starlette's ``SessionMiddleware``, installed by :func:`install`).
* Sessions **slide**: every authenticated request refreshes the
  ``seen`` timestamp, and a session idle for longer than
  ``SESSION_MAX_AGE_DAYS`` is rejected and the visitor is sent to
  ``/login?expired=1``.
* Changing ``WEB_UI_USER``/``WEB_UI_PASS`` invalidates every existing
  session — each one carries an HMAC fingerprint of the credentials it was
  issued against (keyed by the session secret, so the cookie never carries
  anything crackable offline).

Two dependencies, differing only in what happens when nobody is logged in:

* :func:`require_login_page` — the HTML pages in ``app.ui.router``. Responds
  ``303`` to ``/login?next=<where you were going>``.
* :func:`require_login` — the protected API routers (``/api/v1/settings``,
  ``/api/v1/backup``, ``/proxy``). Responds with a JSON ``401`` carrying an
  ``X-Login-Required: 1`` header; ``static/js/url-base.js`` watches for that
  header on every ``fetch()`` and sends the browser to the login page, which
  is how a session expiring under an open page gets handled.

HTTP Basic credentials are still accepted as a fallback (no
``WWW-Authenticate`` challenge is ever sent, so browsers never show the old
popup) — handy for ``curl`` against the protected APIs, and what the test
suite uses.

Deliberately NOT covering the rest of ``/api/v1/*`` or ``/health`` — see the
note in ``app/config.py`` next to ``web_ui_user``/``web_ui_pass``: the Lidarr
hook scripts and Docker's healthcheck call those with no browser involved.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import secrets
import time
from urllib.parse import quote

from fastapi import APIRouter, FastAPI, Form, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.middleware.sessions import SessionMiddleware

from app.config import settings
from app.ui.templates import templates

log = logging.getLogger("music-lib-helper.ui.auth")

PLACEHOLDER = "PLACEHOLDER_ME"
_SECRET_FILENAME = "session_secret"

# Resolved once by install(); also keys the credential fingerprint.
_secret: str = ""


# ── session secret ───────────────────────────────────────────────────────────
def _resolve_secret() -> str:
    """``SESSION_SECRET`` if set; otherwise a random secret persisted to
    ``<APP_DATA_DIR>/session_secret`` so logins survive a restart. If the
    data dir isn't writable, fall back to an in-memory secret (everyone is
    logged out on restart, nothing worse)."""
    if settings.session_secret:
        return settings.session_secret
    path = settings.app_data_dir / _SECRET_FILENAME
    try:
        if path.is_file():
            existing = path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        path.parent.mkdir(parents=True, exist_ok=True)
        new = secrets.token_urlsafe(48)
        path.write_text(new, encoding="utf-8")
        path.chmod(0o600)
        return new
    except OSError as exc:
        log.warning(
            "could not read/write %s (%s) — using a per-process session secret; "
            "logins will not survive a restart. Set SESSION_SECRET to avoid this.",
            path, exc,
        )
        return secrets.token_urlsafe(48)


def _max_age_seconds() -> int:
    return max(1, int(settings.session_max_age_days * 86400))


def _fingerprint(user: str, password: str) -> str:
    msg = f"{user}\0{password}".encode()
    return hmac.new(_secret.encode(), msg, hashlib.sha256).hexdigest()[:32]


def _credentials_configured() -> bool:
    return bool(settings.web_ui_pass) and settings.web_ui_pass != PLACEHOLDER


def _check_credentials(user: str, password: str) -> bool:
    if not _credentials_configured():
        return False
    # Evaluate both (no short-circuit) so timing doesn't reveal which was wrong.
    user_ok = secrets.compare_digest(user.encode(), settings.web_ui_user.encode())
    pass_ok = secrets.compare_digest(password.encode(), settings.web_ui_pass.encode())
    return user_ok and pass_ok


# ── authentication ───────────────────────────────────────────────────────────
class LoginRequired(Exception):
    """Raised by the dependencies below; turned into a redirect (pages) or
    a JSON 401 (APIs) by the handler :func:`install` registers."""

    def __init__(self, redirect: bool) -> None:
        super().__init__("login required")
        self.redirect = redirect


def _session_user(request: Request) -> str | None:
    session = request.session
    user = session.get("user")
    if not user:
        return None
    seen = session.get("seen", 0)
    now = int(time.time())
    if (
        now - seen > _max_age_seconds()
        or session.get("fp") != _fingerprint(settings.web_ui_user, settings.web_ui_pass)
        or not _credentials_configured()
    ):
        session.clear()
        request.state.session_expired = True
        return None
    session["seen"] = now  # sliding expiry
    return user


def _basic_user(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    scheme, _, encoded = header.partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return None
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None
    user, sep, password = decoded.partition(":")
    if not sep:
        return None
    return user if _check_credentials(user, password) else None


def current_user(request: Request) -> str | None:
    if settings.disable_web_ui_auth:
        return settings.web_ui_user
    return _session_user(request) or _basic_user(request)


def require_login(request: Request) -> str:
    """API dependency: JSON 401 (+ ``X-Login-Required``) when logged out."""
    user = current_user(request)
    if user is None:
        raise LoginRequired(redirect=False)
    return user


def require_login_page(request: Request) -> str:
    """Page dependency: redirect to ``/login?next=…`` when logged out."""
    user = current_user(request)
    if user is None:
        raise LoginRequired(redirect=True)
    return user


# ── redirect helpers ─────────────────────────────────────────────────────────
def _app_path(request: Request) -> str:
    """The request's path + query relative to URL_BASE (``request.url.path``
    includes the mount prefix when served under a subpath)."""
    path = request.url.path
    base = settings.url_base
    if base and (path == base or path.startswith(base + "/")):
        path = path[len(base):] or "/"
    if request.url.query:
        path += "?" + request.url.query
    return path


def safe_next(target: str | None) -> str:
    """Only allow local, app-relative paths — never ``//evil.example`` or
    ``/\\evil.example`` (both treated as off-site by browsers) — and never
    bounce back to the login/logout routes themselves."""
    if (
        not target
        or not target.startswith("/")
        or target.startswith("//")
        or "\\" in target
        or any(ord(c) < 0x20 for c in target)
    ):
        return "/"
    bare = target.split("?", 1)[0]
    if bare in ("/login", "/logout"):
        return "/"
    return target


def login_url(next_path: str | None = None) -> str:
    url = f"{settings.url_base}/login"
    if next_path and next_path != "/":
        url += "?next=" + quote(next_path, safe="")
    return url


# ── routes ───────────────────────────────────────────────────────────────────
router = APIRouter(tags=["ui"])


def _render_login(request: Request, next_path: str, *, error: str | None = None,
                  username: str = "", status_code: int = 200) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "next": next_path,
            "error": error,
            "username": username,
            "not_configured": not _credentials_configured(),
        },
        status_code=status_code,
    )


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str | None = None) -> Response:
    next_path = safe_next(next)
    if current_user(request) is not None:
        return RedirectResponse(settings.url_base + next_path, status_code=status.HTTP_303_SEE_OTHER)
    expired = request.query_params.get("expired") == "1"
    return _render_login(
        request, next_path,
        error="Your session has expired — please sign in again." if expired else None,
    )


@router.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    username: str = Form(default=""),
    password: str = Form(default=""),
    next: str = Form(default="/"),
) -> Response:
    next_path = safe_next(next)
    if not _credentials_configured():
        return _render_login(request, next_path, username=username,
                             status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    if not _check_credentials(username, password):
        log.warning("failed web UI login for user %r from %s",
                    username, request.client.host if request.client else "?")
        return _render_login(request, next_path, username=username,
                             error="Incorrect username or password.",
                             status_code=status.HTTP_401_UNAUTHORIZED)

    request.session.clear()  # fresh session on every login
    request.session.update({
        "user": username,
        "fp": _fingerprint(settings.web_ui_user, settings.web_ui_pass),
        "seen": int(time.time()),
    })
    log.info("web UI login for user %r", username)
    return RedirectResponse(settings.url_base + next_path, status_code=status.HTTP_303_SEE_OTHER)


@router.post("/logout")
def logout(request: Request) -> Response:
    request.session.clear()
    return RedirectResponse(login_url(), status_code=status.HTTP_303_SEE_OTHER)


# ── wiring ───────────────────────────────────────────────────────────────────
def install(app: FastAPI) -> None:
    """Add the session middleware, the LoginRequired handler, and the
    ``/login``/``/logout`` routes to ``app``."""
    global _secret
    _secret = _resolve_secret()

    app.add_middleware(
        SessionMiddleware,
        secret_key=_secret,
        session_cookie="mlh_session",
        # Twice the idle window: the server-side ``seen`` check in
        # _session_user is what actually enforces expiry. Letting the
        # browser keep the cookie a while longer means a stale session
        # still arrives, so the login page can say "your session expired"
        # instead of looking like a first visit.
        max_age=_max_age_seconds() * 2,
        same_site="lax",
        https_only=settings.session_cookie_secure,
    )

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired) -> Response:
        if exc.redirect:
            url = login_url(_app_path(request))
            if getattr(request.state, "session_expired", False):
                url += ("&" if "?" in url else "?") + "expired=1"
            return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)
        return JSONResponse(
            {"detail": "Not authenticated."},
            status_code=status.HTTP_401_UNAUTHORIZED,
            headers={"X-Login-Required": "1"},
        )

    templates.env.globals["auth_enabled"] = lambda: not settings.disable_web_ui_auth
    app.include_router(router)
