"""
Order fulfillment SLA breach detector.

Flips `orders.sla_breached` to True when a merchant has accepted an order
(accepted_at stamped) but hasn't marked RTS within the SLA window. The default
window is 48 hours — Meesho uses the same for standard merchants, and our
fulfillment process doesn't need more time at the 1k-user scale.

Runs daily via APScheduler (see app.py). Idempotent — orders already flagged
are left alone; flipped orders never un-flip (they're reported in the daily
admin digest and the merchant dashboard badge).
"""
from datetime import datetime, timedelta, timezone

from common.database import db
from models.enums import OrderStatusEnum
from models.order import Order


# SLA window from accepted_at to rts_marked_at. 48 hours is the Meesho norm.
SLA_WINDOW_HOURS = 48

# Statuses we still consider "in-flight" — DELIVERED / cancelled orders are
# past the point where a breach matters.
_IN_FLIGHT_STATUSES = {
    OrderStatusEnum.PENDING_PAYMENT,
    OrderStatusEnum.AWAITING_FULFILLMENT,
    OrderStatusEnum.PROCESSING,
}


def detect_sla_breaches(logger=None, window_hours: int = SLA_WINDOW_HOURS):
    """
    Scan accepted-but-not-RTS'd orders and flip sla_breached where applicable.

    Returns a dict summary: {total_flagged, scanned, cutoff_iso}.
    """
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=window_hours)

    candidates = (
        Order.query
        .filter(Order.accepted_at.isnot(None))
        .filter(Order.rts_marked_at.is_(None))
        .filter(Order.sla_breached.is_(False))
        .filter(Order.accepted_at < cutoff)
        .filter(Order.order_status.in_(_IN_FLIGHT_STATUSES))
        .all()
    )

    # Group by merchant_id as we flag — the digest email batches the
    # affected orders into one notification per merchant per run.
    by_merchant = {}  # merchant_id -> list[Order]
    flagged = 0
    for order in candidates:
        order.sla_breached = True
        flagged += 1
        # One order can have items from multiple merchants. Only the
        # merchants with an item on this order should be alerted, since
        # SLA is a merchant-level KPI.
        from models.order import OrderItem
        merchant_ids = {
            i.merchant_id for i in OrderItem.query.filter_by(order_id=order.order_id).all()
            if i.merchant_id is not None
        }
        for mid in merchant_ids:
            by_merchant.setdefault(mid, []).append(order)

    if flagged:
        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            if logger:
                logger.error(f"SLA breach commit failed: {e}", exc_info=True)
            raise

    # Fire the per-merchant digest. Email failures are swallowed — the DB
    # flip already happened and is the source of truth for the UI badge.
    emailed_merchants = 0
    if by_merchant:
        try:
            from auth.email_utils import send_sla_breach_digest_email
            from auth.models.models import MerchantProfile, User
            for merchant_id, orders in by_merchant.items():
                merchant = MerchantProfile.query.get(merchant_id)
                if not merchant or not merchant.user_id:
                    continue
                user = User.query.get(merchant.user_id)
                if not user or not user.email:
                    continue
                try:
                    if send_sla_breach_digest_email(user, merchant, orders):
                        emailed_merchants += 1
                except Exception as e:
                    if logger:
                        logger.warning(
                            "SLA digest email failed for merchant %s: %s",
                            merchant_id, e,
                        )
        except ImportError:
            # Helper not available in tests that don't load email stack.
            pass

    summary = {
        "scanned": len(candidates),
        "total_flagged": flagged,
        "merchants_notified": emailed_merchants,
        "cutoff_iso": cutoff.isoformat(),
        "window_hours": window_hours,
    }
    if logger and flagged:
        logger.info(
            f"SLA breach scan: flagged {flagged} orders accepted before "
            f"{cutoff.isoformat()} and not RTS'd; emailed {emailed_merchants} merchants"
        )
    return summary
