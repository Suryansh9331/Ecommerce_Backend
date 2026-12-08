"""
Settlement registry — one row per merchant per daily payout cycle.

Phase 2 Sprint 3: merchants need to see "₹X payable on <date>" per cycle and
we need an audit trail for every rupee that leaves the platform to a merchant
bank account. This table is the ledger. The commission MATH lives in
`services/commission_service.py`; this table stores the RESULT of that math
scoped to a payout cycle.

Design notes:
  * One Settlement row per (merchant, cycle_date). Multiple orders per cycle
    live in the join table `settlement_orders`.
  * Each (order, merchant) can only appear in ONE settlement (uq constraint
    on the join table) — this is what prevents the "late refund silently
    reopens settled money" bug.
  * `carry_forward_prev` captures the signed delta from the merchant's
    previous cycle. Negative means the merchant owed us (e.g. heavy returns);
    we holdback against the next cycle rather than invoicing the merchant.
  * `status` moves pending → released once admin marks the NEFT paid.
    `held` is a manual pause for compliance review.
"""
from datetime import datetime, timezone
from decimal import Decimal

from common.database import db, BaseModel


class Settlement(BaseModel):
    __tablename__ = 'settlements'

    settlement_id = db.Column(db.Integer, primary_key=True)
    merchant_id = db.Column(
        db.Integer,
        db.ForeignKey('merchant_profiles.id', ondelete='RESTRICT'),
        nullable=False,
        index=True,
    )
    cycle_date = db.Column(db.Date, nullable=False, index=True)

    # Summary numbers. Each is a rolling sum of the SettlementOrder children.
    gross_collected      = db.Column(db.Numeric(14, 2), nullable=False, default=Decimal('0.00'))
    commission           = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0.00'))
    gst_on_fee           = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0.00'))
    tcs                  = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0.00'))
    tds                  = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0.00'))
    shipping_deducted    = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0.00'))
    carry_forward_prev   = db.Column(db.Numeric(14, 2), nullable=False, default=Decimal('0.00'))
    net_payable          = db.Column(db.Numeric(14, 2), nullable=False, default=Decimal('0.00'))

    # 'pending' -> created by cron, awaiting NEFT
    # 'released' -> admin paid out and marked in UI
    # 'held' -> admin paused this cycle (fraud check / compliance review)
    status = db.Column(
        db.String(16),
        nullable=False,
        default='pending',
        index=True,
    )
    released_at = db.Column(db.DateTime, nullable=True)
    released_by_user_id = db.Column(
        db.Integer,
        db.ForeignKey('users.id', ondelete='SET NULL'),
        nullable=True,
    )
    # UTR / bank reference captured when admin marks released. Lets ops
    # answer "did I get paid?" by cross-checking with the bank statement.
    bank_reference = db.Column(db.String(100), nullable=True)
    notes = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    merchant = db.relationship('MerchantProfile', lazy='joined')
    order_lines = db.relationship(
        'SettlementOrder',
        back_populates='settlement',
        cascade='all, delete-orphan',
        lazy='dynamic',
    )

    __table_args__ = (
        db.UniqueConstraint('merchant_id', 'cycle_date', name='uq_settlement_merchant_cycle'),
        db.Index('idx_settlement_status', 'status'),
    )

    def __repr__(self):
        return (
            f"<Settlement id={self.settlement_id} merchant={self.merchant_id} "
            f"cycle={self.cycle_date} net={self.net_payable} status={self.status}>"
        )

    def serialize(self, include_lines=False):
        data = {
            "settlement_id": self.settlement_id,
            "merchant_id": self.merchant_id,
            "cycle_date": self.cycle_date.isoformat() if self.cycle_date else None,
            "gross_collected": str(self.gross_collected),
            "commission": str(self.commission),
            "gst_on_fee": str(self.gst_on_fee),
            "tcs": str(self.tcs),
            "tds": str(self.tds),
            "shipping_deducted": str(self.shipping_deducted),
            "carry_forward_prev": str(self.carry_forward_prev),
            "net_payable": str(self.net_payable),
            "status": self.status,
            "released_at": self.released_at.isoformat() if self.released_at else None,
            "released_by_user_id": self.released_by_user_id,
            "bank_reference": self.bank_reference,
            "notes": self.notes,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "order_count": self.order_lines.count() if self.order_lines else 0,
        }
        if include_lines:
            data["order_lines"] = [line.serialize() for line in self.order_lines.all()]
        return data


class SettlementAdjustment(BaseModel):
    """
    Admin-authored adjustment applied as a signed delta to a merchant's NEXT
    pending settlement (or to a specific settlement when linked). Used for:

      * Clawing back money from a merchant after a post-release return
      * One-off fee refunds ("sorry, we miscalculated the commission")
      * Promotional credits / penalties

    Each adjustment is immutable once created — if you need to reverse one,
    author a second adjustment with the opposite sign. This keeps the audit
    trail clean and matches how every real accounting system works.
    """
    __tablename__ = 'settlement_adjustments'

    adjustment_id = db.Column(db.Integer, primary_key=True)
    merchant_id = db.Column(
        db.Integer,
        db.ForeignKey('merchant_profiles.id', ondelete='RESTRICT'),
        nullable=False,
        index=True,
    )
    # Signed value. Negative = we're clawing money back (merchant owes us).
    amount = db.Column(db.Numeric(14, 2), nullable=False)
    reason_code = db.Column(db.String(32), nullable=False)
    description = db.Column(db.Text, nullable=False)

    applied_to_settlement_id = db.Column(
        db.Integer,
        db.ForeignKey('settlements.settlement_id', ondelete='SET NULL'),
        nullable=True,
        index=True,
    )
    created_by_user_id = db.Column(
        db.Integer,
        db.ForeignKey('users.id', ondelete='SET NULL'),
        nullable=True,
    )
    created_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))

    def serialize(self):
        return {
            "adjustment_id": self.adjustment_id,
            "merchant_id": self.merchant_id,
            "amount": str(self.amount),
            "reason_code": self.reason_code,
            "description": self.description,
            "applied_to_settlement_id": self.applied_to_settlement_id,
            "created_by_user_id": self.created_by_user_id,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class SettlementOrder(BaseModel):
    """
    Links an order to the settlement that paid it out.

    The unique constraint on (order_id, merchant_id) is what makes
    settlements safe under late refunds — the order can only ever be
    rolled into one settlement, so subsequent refunds show up as
    carry_forward on the NEXT cycle instead of silently re-opening
    the released one.
    """
    __tablename__ = 'settlement_orders'

    settlement_order_id = db.Column(db.Integer, primary_key=True)
    settlement_id = db.Column(
        db.Integer,
        db.ForeignKey('settlements.settlement_id', ondelete='CASCADE'),
        nullable=False,
        index=True,
    )
    order_id = db.Column(
        db.String(50),
        db.ForeignKey('orders.order_id', ondelete='RESTRICT'),
        nullable=False,
        index=True,
    )
    merchant_id = db.Column(
        db.Integer,
        db.ForeignKey('merchant_profiles.id', ondelete='RESTRICT'),
        nullable=False,
        index=True,
    )
    invoice_id = db.Column(
        db.Integer,
        db.ForeignKey('invoices.invoice_id', ondelete='SET NULL'),
        nullable=True,
        index=True,
    )

    delivered_at = db.Column(db.DateTime, nullable=True)
    payment_method = db.Column(db.String(32), nullable=True)

    # Snapshot of the per-order breakdown (from commission_service).
    gross_amount      = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0.00'))
    commission_pct    = db.Column(db.Numeric(5, 2), nullable=False, default=Decimal('0.00'))
    commission_amount = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0.00'))
    gst_on_fee        = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0.00'))
    tcs               = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0.00'))
    tds               = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0.00'))
    net_payable       = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0.00'))

    created_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))

    settlement = db.relationship('Settlement', back_populates='order_lines')
    invoice = db.relationship('Invoice', lazy='select')

    __table_args__ = (
        db.UniqueConstraint('order_id', 'merchant_id', name='uq_settlement_order_merchant'),
    )

    def serialize(self):
        return {
            "settlement_order_id": self.settlement_order_id,
            "settlement_id": self.settlement_id,
            "order_id": self.order_id,
            "merchant_id": self.merchant_id,
            "invoice_id": self.invoice_id,
            "delivered_at": self.delivered_at.isoformat() if self.delivered_at else None,
            "payment_method": self.payment_method,
            "gross_amount": str(self.gross_amount),
            "commission_pct": str(self.commission_pct),
            "commission_amount": str(self.commission_amount),
            "gst_on_fee": str(self.gst_on_fee),
            "tcs": str(self.tcs),
            "tds": str(self.tds),
            "net_payable": str(self.net_payable),
        }
