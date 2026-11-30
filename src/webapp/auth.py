"""Login, roles and the finance-only rule (design decision 11.2).

Roles: viewer (funnel + marketing), finance (+ revenue), admin (same data as
finance; reserved for operating the app).

Users: three demo accounts whose passwords come from the environment
(DASHBOARD_VIEWER_PASSWORD, DASHBOARD_FINANCE_PASSWORD, DASHBOARD_ADMIN_PASSWORD).
An account with no password set is disabled. Passwords are hashed at startup
and only the hashes are kept in memory.

SSO hook: `authenticate()` is the single place that decides who someone is
and what role they have. To use SSO, replace the /login view with an OIDC
callback (e.g. Authlib with Google or Microsoft Entra ID) that maps the
identity provider's groups to the same three roles and calls `login_user()`.
Nothing else changes: every view and callback only looks at `current_user.role`.

Finance data is protected three times:
1. the Revenue tab is not in the layout for a viewer;
2. any Dash callback request that would update a revenue component is answered
   403 before it reaches Dash (`guard_dash_callbacks`);
3. queries run as the matching database role, and bi_viewer cannot read the
   revenue marts at all.
"""

from __future__ import annotations

import hmac
import os
import secrets
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from urllib.parse import urlparse

from flask import (
    Blueprint,
    Flask,
    abort,
    jsonify,
    redirect,
    render_template_string,
    request,
    session,
    url_for,
)
from flask_login import LoginManager, UserMixin, current_user, login_user, logout_user
from werkzeug.security import check_password_hash, generate_password_hash

ROLES = ("viewer", "finance", "admin")
FINANCE_ROLES = ("finance", "admin")
# Component IDs starting with this prefix hold finance data.
FINANCE_COMPONENT_PREFIX = "revenue-"

login_manager = LoginManager()
bp = Blueprint("auth", __name__)


@dataclass(frozen=True)
class User(UserMixin):
    id: str
    role: str
    password_hash: str

    @property
    def can_see_finance(self) -> bool:
        return self.role in FINANCE_ROLES


_users: dict[str, User] = {}


def load_users(env: dict[str, str] | None = None) -> dict[str, User]:
    env = dict(os.environ) if env is None else env
    users = {}
    for role in ROLES:
        password = env.get(f"DASHBOARD_{role.upper()}_PASSWORD")
        if password:
            users[role] = User(role, role, generate_password_hash(password))
    return users


def authenticate(username: str, password: str) -> User | None:
    """THE SSO hook point: return the user and role, or None. Replace with an OIDC flow."""
    user = _users.get(username)
    if user and check_password_hash(user.password_hash, password):
        return user
    return None


@login_manager.user_loader
def _load_user(user_id: str) -> User | None:
    return _users.get(user_id)


def user_role() -> str:
    """Role of the signed-in user (used to pick the database role)."""
    return current_user.role if current_user.is_authenticated else "viewer"


# =============================================================================
# Login and logout
# =============================================================================

LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Sign in · Moringa BI</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="{{ url_for('static', filename='login.css') }}"></head>
<body><main class="card">
<h1>Moringa admissions &amp; revenue</h1>
<p class="sub">Sign in to see the dashboard.</p>
{% if error %}<p class="error" role="alert">{{ error }}</p>{% endif %}
<form method="post">
  <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
  <label for="username">User name</label>
  <input id="username" name="username" autocomplete="username" required autofocus>
  <label for="password">Password</label>
  <input id="password" name="password" type="password" autocomplete="current-password" required>
  <button type="submit">Sign in</button>
</form>
<p class="hint">Demo accounts: viewer, finance, admin (passwords are set in .env).</p>
</main></body></html>"""


def _csrf_token() -> str:
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def _safe_next(target: str | None) -> str:
    """Only redirect to a path on this site (no open redirect to another host)."""
    if target and not urlparse(target).netloc and target.startswith("/") and not target.startswith("//"):
        return target
    return "/dashboard/"


# Brute-force protection: failed sign-ins per client address, over a sliding window. Kept in
# each worker process's memory (gunicorn runs 2, so up to 2x the limit in total); production
# behind a proxy would use a shared store or the proxy's own rate limiting, and ProxyFix so
# that remote_addr is the client's address rather than the proxy's.
MAX_FAILED_LOGINS = 5
LOGIN_WINDOW_SECONDS = 15 * 60
_failed_logins: dict[str, deque[float]] = defaultdict(deque)
_failed_lock = threading.Lock()


def _recent_failures(client: str, now: float) -> deque[float]:
    failures = _failed_logins[client]
    while failures and now - failures[0] > LOGIN_WINDOW_SECONDS:
        failures.popleft()
    return failures


@bp.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        sent = request.form.get("csrf_token", "")
        if not hmac.compare_digest(sent, session.get("csrf_token", "")):
            abort(400, "invalid form token: reload the page and try again")
        client, now = request.remote_addr or "unknown", time.monotonic()
        with _failed_lock:
            failures = _recent_failures(client, now)
            if len(failures) >= MAX_FAILED_LOGINS:
                wait = int(LOGIN_WINDOW_SECONDS - (now - failures[0])) + 1
                page = render_template_string(
                    LOGIN_PAGE,
                    error=f"Too many failed sign-ins. Try again in {wait // 60 + 1} minutes.",
                    csrf_token=_csrf_token(),
                )
                return page, 429, {"Retry-After": str(wait)}
        user = authenticate(request.form.get("username", "").strip(), request.form.get("password", ""))
        if user:
            with _failed_lock:
                _failed_logins.pop(client, None)
            session.clear()  # new session on login (no session fixation)
            login_user(user)
            return redirect(_safe_next(request.args.get("next")))
        with _failed_lock:
            _recent_failures(client, now).append(now)
        error = "Wrong user name or password."
    return render_template_string(LOGIN_PAGE, error=error, csrf_token=_csrf_token()), 401 if error else 200


@bp.route("/logout")
def logout():
    logout_user()
    session.clear()
    return redirect(url_for("auth.login"))


# =============================================================================
# Guards
# =============================================================================

PUBLIC_ENDPOINTS = {"auth.login", "static", "health"}


def require_login():
    """Every route needs a signed-in user, except login, health and static files."""
    if request.endpoint in PUBLIC_ENDPOINTS or current_user.is_authenticated:
        return None
    if request.path.startswith("/dashboard/_dash") or request.is_json:
        return jsonify(error="sign in required"), 401  # Dash's background requests: no HTML redirect
    return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))


def _callback_outputs(payload: dict) -> list[str]:
    outputs = payload.get("outputs", [])
    outputs = outputs if isinstance(outputs, list) else [outputs]
    ids = [str(o.get("id", "")) for o in outputs if isinstance(o, dict)]
    return ids + [payload.get("output", "")]


def guard_dash_callbacks():
    """403 for a non-finance user asking Dash to compute any revenue component."""
    if request.method != "POST" or not request.path.startswith("/dashboard/_dash-update-component"):
        return None
    payload = request.get_json(silent=True) or {}
    wants_finance = any(
        o.lstrip(".").startswith(FINANCE_COMPONENT_PREFIX) for o in _callback_outputs(payload)
    )
    if wants_finance and not (current_user.is_authenticated and current_user.can_see_finance):
        abort(403)
    return None


def init_auth(app: Flask, env: dict[str, str] | None = None) -> None:
    global _users
    _users = load_users(env)
    login_manager.init_app(app)
    app.register_blueprint(bp)
    app.before_request(require_login)
    app.before_request(guard_dash_callbacks)
