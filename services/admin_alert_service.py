"""
Thin helpers around the AdminAlert table.

Keep this file tiny — it's a light wrapper, not a notification engine. Email
fan-out IS triggered here for critical alerts, but we swallow email failures
so a broken SMTP never blocks the alert from being recorded.
"""
import logging
import os
from datetime import datetime, timezone
from typing import Optional

from common.database import db
from models.admin_alert import AdminAlert


logger = logging.getLogger(__name__)


def _admin_notification_emails():
    """Comma-separated list of admin emails to notify on critical alerts.

    Read from env ADMIN_ALERT_EMAILS so prod ops can edit without a deploy.
    Falls back to empty — alerts still land on the dashboard regardless.
    """
    raw = os.getenv("ADMIN_ALERT_EMAILS", "").strip()
    if not raw:
        return []
    return [e.strip() for e in raw.split(",") if e.strip()]


# Known types used across the codebase — keep as module constants so the
# admin UI and the callers share a single source of truth.
ALERT_TYPE_SETTLEMENT_NEGATIVE = "settlement_negative_carry_forward"
ALERT_TYPE_SETTLEMENT_RUN_FAILED = "settlement_run_failed"


def raise_alert(
    *,
    alert_type: str,
    subject: str,
    message: str,
    severity: str = "warning",
    related_entity_type: Optional[str] = None,
    related_entity_id: Optional[str] = None,
    dedupe: bool = True,
) -> AdminAlert:
    """Insert (or dedupe) a single admin alert.

    When `dedupe=True` we won't create a second UNRESOLVED alert with the
    same (alert_type, related_entity_type, related_entity_id) triple —
    this prevents the dashboard from drowning in repeat alerts on each
    cron run. Resolved alerts are allowed to re-fire; that's the signal
    the situation came back.
    """
    if dedupe:
        existing = (
            AdminAlert.query
            .filter_by(
                alert_type=alert_type,
                related_entity_type=related_entity_type,
                related_entity_id=str(related_entity_id) if related_entity_id is not None else None,
                resolved=False,
            )
            .first()
        )
        if existing:
            return existing

    alert = AdminAlert(
        alert_type=alert_type,
        subject=subject[:255],
        message=message,
        severity=severity,
        related_entity_type=related_entity_type,
        related_entity_id=str(related_entity_id) if related_entity_id is not None else None,
    )
    db.session.add(alert)
    db.session.commit()
    logger.info(
        "admin_alert raised: type=%s severity=%s subject=%s",
        alert_type, severity, subject[:80],
    )

    # Fan-out: email the admin list ONLY for critical alerts. 'warning' and
    # 'info' stay on the dashboard — fan-out spam defeats the purpose.
    if severity == "critical":
        try:
            recipients = _admin_notification_emails()
            if recipients:
                from auth.email_utils import send_admin_alert_email
                send_admin_alert_email(recipients, alert)
        except Exception as e:
            # Swallow — the alert is already recorded; email is a nice-to-have.
            logger.warning("admin_alert email fan-out failed: %s", e)

    return alert


def resolve_alert(alert_id: int, *, user_id: Optional[int] = None, notes: Optional[str] = None) -> AdminAlert:
    alert = AdminAlert.query.get(alert_id)
    if not alert:
        raise ValueError(f"Alert {alert_id} not found")
    if alert.resolved:
        return alert
    alert.resolved = True
    alert.resolved_at = datetime.now(timezone.utc)
    alert.resolved_by_user_id = user_id
    if notes:
        alert.resolution_notes = notes
    db.session.commit()
    return alert


def list_unresolved(alert_type: Optional[str] = None, limit: int = 100):
    q = AdminAlert.query.filter_by(resolved=False)
    if alert_type:
        q = q.filter_by(alert_type=alert_type)
    return q.order_by(AdminAlert.created_at.desc()).limit(limit).all()
