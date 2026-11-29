"""Flask application factory; mounts Dash under /dashboard/ (design decision 11.1).

    flask --app webapp.app:create_app run        # development
    gunicorn "webapp.app:create_app()"           # production (Stage 10)

Flask owns the server: login, the health check, security headers and the
session. Dash is mounted on it (`server=app`), so every Dash route goes
through the same login and role checks.
"""

from __future__ import annotations

import os
from typing import Any

from flask import Flask, jsonify, redirect

from pipeline.config import load_settings
from pipeline.logging_utils import configure_logging, get_logger
from webapp import data_access
from webapp.auth import init_auth

log = get_logger("webapp")


PLACEHOLDERS = {"", "change-me"}


def _check_secrets(secret_key: str, env: dict[str, str]) -> None:
    """Refuse placeholder secrets in production; allow them, loudly, for a local demo.

    `cp .env.example .env && docker compose up` must work from a fresh clone, so the
    example file's placeholders are accepted when APP_ENV=development (the default).
    """
    weak = [
        name
        for name in (
            "FLASK_SECRET_KEY",
            "DASHBOARD_VIEWER_PASSWORD",
            "DASHBOARD_FINANCE_PASSWORD",
            "DASHBOARD_ADMIN_PASSWORD",
            "PII_HMAC_KEY",
        )
        if (secret_key if name == "FLASK_SECRET_KEY" else env.get(name, "")) == "change-me"
    ]
    if not secret_key:
        raise RuntimeError("FLASK_SECRET_KEY must be set (see .env.example)")
    if weak and env.get("APP_ENV", "development") == "production":
        raise RuntimeError(f"placeholder values not allowed in production: {', '.join(weak)}")
    if weak:
        log.warning(
            "placeholder_secrets", names=weak, hint="fine for a local demo; set real values in production"
        )


def create_app(config: dict[str, Any] | None = None) -> Flask:
    """Build the app. `config` overrides settings (tests pass DATABASE_URL and the user passwords)."""
    settings = load_settings()  # also loads .env into the environment
    configure_logging(settings.log_level)  # JSON lines, like the pipeline
    env = dict(os.environ)
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=env.get("FLASK_SECRET_KEY") or "",
        DATABASE_URL=settings.db.url(),
        CACHE_TYPE="SimpleCache",  # per process; fine for one container. Redis for several (README).
        CACHE_DEFAULT_TIMEOUT=int(env.get("DASH_CACHE_TIMEOUT_SECONDS", "300")),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=env.get("SESSION_COOKIE_SECURE", "false").lower() == "true",
        REMEMBER_COOKIE_HTTPONLY=True,
        USER_ENV=env,
    )
    app.config.update(config or {})
    _check_secrets(app.config["SECRET_KEY"], app.config["USER_ENV"])

    data_access.init_engine(app.config["DATABASE_URL"])
    data_access.cache.init_app(app)
    init_auth(app, app.config["USER_ENV"])

    @app.route("/health")
    def health():
        """For Docker/load balancers: is the app up and can it reach the warehouse?"""
        try:
            status = data_access.get_run_status()
        except Exception as exc:  # noqa: BLE001 (report any database problem as unhealthy)
            return jsonify(status="unhealthy", error=type(exc).__name__), 503
        latest = status["latest"]
        return jsonify(status="ok", last_run_status=latest["status"] if latest else None)

    @app.route("/")
    def index():
        return redirect("/dashboard/")

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    from webapp.dashboard import init_dashboard  # imported here: Dash needs the Flask app first

    init_dashboard(app)
    return app
