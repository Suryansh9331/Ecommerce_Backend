"""
Admin alert queue — generic lightweight alerting for ops events.

Phase 2 Sprint 3 kicks this off because a merchant with a persistently
negative carry-forward needs admin eyes before we keep auto-generating
settlements. Future callers: settlement reconciliation mismatches, SLA
breach counters above threshold, Shiprocket API outage detection.

Kept deliberately simple — no email/SMS dispatch here. The admin dashboard
polls the table, badges count unresolved alerts, and ops acts on them.
Email delivery can come later as a scheduler that iterates unresolved rows
once per hour.
"""
from datetime import datetime, timezone

from common.database import db, BaseModel


class AdminAlert(BaseModel):
    __tablename__ = 'admin_alerts'

    alert_id = db.Column(db.Integer, primary_key=True)

    # 'info' | 'warning' | 'critical' — free string so we can add tiers
    # without a migration. Admin UI maps these to colour badges.
    severity = db.Column(db.String(16), nullable=False, default='warning', index=True)

    # 'settlement_negative_carry_forward' | 'sla_breach_spike' | ...
    # Caller-owned namespace; indexed so the dashboard can filter by type.
    alert_type = db.Column(db.String(64), nullable=False, index=True)

    subject = db.Column(db.String(255), nullable=False)
    message = db.Column(db.Text, nullable=False)

    # Free-form pointer to the row that triggered this alert so the UI can
    # link directly to the offending object. No FK — different alerts point
    # at different tables.
    related_entity_type = db.Column(db.String(64), nullable=True)
    related_entity_id = db.Column(db.String(64), nullable=True)

    resolved = db.Column(db.Boolean, nullable=False, default=False, server_default='0', index=True)
    resolved_at = db.Column(db.DateTime, nullable=True)
    resolved_by_user_id = db.Column(
        db.Integer,
        db.ForeignKey('users.id', ondelete='SET NULL'),
        nullable=True,
    )
    resolution_notes = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    def __repr__(self):
        return (
            f"<AdminAlert id={self.alert_id} type={self.alert_type} "
            f"severity={self.severity} resolved={self.resolved}>"
        )

    def serialize(self):
        return {
            "alert_id": self.alert_id,
            "severity": self.severity,
            "alert_type": self.alert_type,
            "subject": self.subject,
            "message": self.message,
            "related_entity_type": self.related_entity_type,
            "related_entity_id": self.related_entity_id,
            "resolved": bool(self.resolved),
            "resolved_at": self.resolved_at.isoformat() if self.resolved_at else None,
            "resolved_by_user_id": self.resolved_by_user_id,
            "resolution_notes": self.resolution_notes,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
