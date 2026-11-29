"""Alerts: post to Slack if SLACK_WEBHOOK_URL is set; always record in ops.alert and the log.

Delivery never raises. An alert is sent because something already went wrong,
and a Slack outage must not hide the original error. If the webhook fails, the
alert row says `delivered = false` and the log carries the reason.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid

import psycopg

from pipeline.logging_utils import get_logger

log = get_logger("pipeline.alerts")


def post_to_slack(webhook_url: str, text: str, timeout: float = 10) -> bool:
    """POST {"text": ...} to a Slack incoming webhook. True if Slack answered 2xx."""
    request = urllib.request.Request(
        webhook_url,
        data=json.dumps({"text": text}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return 200 <= response.status < 300
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        log.error("alert_delivery_failed", error=str(exc))
        return False


def send_alert(
    conn: psycopg.Connection,
    run_id: uuid.UUID | None,
    severity: str,
    title: str,
    message: str,
    webhook_url: str | None,
) -> bool:
    """Raise an alert. Returns whether it was delivered (always True when only logging)."""
    if webhook_url:
        via = "slack"
        icon = ":red_circle:" if severity == "critical" else ":warning:"
        delivered = post_to_slack(webhook_url, f"{icon} *{title}*\n{message}")
    else:
        via, delivered = "log_only", True

    log_fn = log.error if severity == "critical" else log.warning
    log_fn("alert", severity=severity, title=title, message=message, delivered_via=via, delivered=delivered)
    with conn.transaction():
        conn.execute(
            """INSERT INTO ops.alert (run_id, severity, title, message, delivered_via, delivered)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (run_id, severity, title, message, via, delivered),
        )
    return delivered
