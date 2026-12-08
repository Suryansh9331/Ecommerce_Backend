"""
Daily settlement generator.

Phase 2 Sprint 3. Runs once per day (02:00 IST via APScheduler) and builds
one Settlement row per merchant per cycle. An order becomes eligible after
it has been DELIVERED for long enough:

  * Prepaid orders — T+7 days after delivery
  * COD orders      — T+10 days after delivery

The "delivered at" timestamp comes from `OrderStatusHistory` — the most
recent row where `status=DELIVERED`. We don't use `Order.updated_at`
because it moves on every unrelated mutation.

Each (order, merchant) pair can only be rolled into one Settlement row —
the UniqueConstraint on SettlementOrder enforces this. Subsequent events
(late refunds, chargebacks) land in the NEXT cycle as a signed
carry_forward, not as a retroactive edit to a released settlement.

Negative carry-forward beyond the configured threshold raises an AdminAlert.
"""
import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Iterable, List, Optional

from sqlalchemy import and_, exists

from common.database import db
from models.admin_alert import AdminAlert  # noqa: F401 — ensures model is registered
from models.enums import OrderStatusEnum, PaymentMethodEnum
from models.invoice import Invoice
from models.order import Order, OrderItem, OrderStatusHistory
from models.settlement import Settlement, SettlementOrder
from auth.models.models import MerchantProfile
from services.admin_alert_service import (
    ALERT_TYPE_SETTLEMENT_NEGATIVE,
    ALERT_TYPE_SETTLEMENT_RUN_FAILED,
    raise_alert,
)
from services.commission_service import (
    calculate_settlement,
    resolve_commission_pct,
)


logger = logging.getLogger(__name__)


PREPAID_WINDOW_DAYS = 7
COD_WINDOW_DAYS = 10

# Merchant negative carry-forward beyond this (in rupees) pages the admin.
# Below this we silently roll it over — small returns are normal, not alerts.
NEGATIVE_ALERT_THRESHOLD = Decimal("-5000.00")

# COD-flavoured payment methods — anything else is treated as prepaid for
# the window calculation. If we add more payment methods, update here.
_COD_METHODS = {PaymentMethodEnum.COD}


# ---------- small helpers ----------

def _delivered_at(order: Order) -> Optional[datetime]:
    row = (
        OrderStatusHistory.query
        .filter_by(order_id=order.order_id, status=OrderStatusEnum.DELIVERED)
        .order_by(OrderStatusHistory.changed_at.desc())
        .first()
    )
    return row.changed_at if row else None


def _window_days_for(order: Order) -> int:
    if order.payment_method and order.payment_method in _COD_METHODS:
        return COD_WINDOW_DAYS
    return PREPAID_WINDOW_DAYS


def _as_dt(cycle_date: date, hour: int = 23, minute: int = 59, second: int = 59) -> datetime:
    """End-of-day UTC for the given cycle date — orders delivered AT-OR-BEFORE
    this instant AND past their window are eligible."""
    return datetime(
        cycle_date.year, cycle_date.month, cycle_date.day,
        hour, minute, second, tzinfo=timezone.utc,
    )


# ---------- eligibility ----------

def _eligible_order_items(merchant_id: int, cycle_date: date) -> List[tuple]:
    """Return list of (order, items-for-this-merchant, delivered_at) tuples
    eligible for this cycle. Fetches once per merchant — the per-order checks
    (delivered_at, window) happen in Python so we don't pay the join cost
    inside SQL for OrderStatusHistory.

    Excludes orders already in a SettlementOrder for this merchant.
    """
    boundary = _as_dt(cycle_date)

    # Pull DELIVERED orders that have at least one item from this merchant
    # AND aren't yet settled (no SettlementOrder row).
    settled_subquery = exists().where(
        and_(
            SettlementOrder.order_id == Order.order_id,
            SettlementOrder.merchant_id == merchant_id,
        )
    )
    candidates = (
        Order.query
        .join(OrderItem)
        .filter(OrderItem.merchant_id == merchant_id)
        .filter(Order.order_status == OrderStatusEnum.DELIVERED)
        .filter(~settled_subquery)
        .distinct()
        .all()
    )

    eligible = []
    for order in candidates:
        delivered_at = _delivered_at(order)
        if delivered_at is None:
            continue
        # SQLAlchemy may return naive datetimes from MySQL; coerce to UTC
        # before comparing with our tz-aware boundary.
        if delivered_at.tzinfo is None:
            delivered_at = delivered_at.replace(tzinfo=timezone.utc)
        window = timedelta(days=_window_days_for(order))
        if delivered_at + window > boundary:
            continue
        items = [i for i in order.items if i.merchant_id == merchant_id]
        if not items:
            continue
        eligible.append((order, items, delivered_at))
    return eligible


def _compute_for_order(order: Order, items: Iterable, merchant: MerchantProfile) -> dict:
    """Aggregate this merchant's slice of the order into a per-order
    SettlementBreakdown. Uses `line_item_total_inclusive_gst` as the gross.
    """
    gross = Decimal("0.00")
    for item in items:
        gross += Decimal(item.line_item_total_inclusive_gst or 0)

    # One commission_pct per order — pick the merchant override if set,
    # else fall back to the first item's category pct (if any), else
    # platform default (handled inside resolve_commission_pct).
    category_pct = None
    for item in items:
        prod = getattr(item, "product", None)
        cat = getattr(prod, "category", None) if prod else None
        if cat is not None and getattr(cat, "commission_pct", None) is not None:
            category_pct = cat.commission_pct
            break

    pct = resolve_commission_pct(
        merchant_override=getattr(merchant, "commission_pct_override", None),
        category_pct=category_pct,
    )
    b = calculate_settlement(gross_collected=gross, commission_pct=pct, shipping_deducted=0)
    return {
        "gross": b.gross_collected,
        "commission_pct": b.commission_pct_applied,
        "commission": b.commission_amount,
        "gst_on_fee": b.gst_on_commission,
        "tcs": b.tcs_amount,
        "tds": b.tds_amount,
        "net": b.net_to_merchant,
    }


# ---------- main entry points ----------

def _previous_carry_forward(merchant_id: int) -> Decimal:
    """Pick up a negative net_payable from the merchant's last cycle, if any.

    Positive settlements are paid out (they don't carry forward). Negative
    ones (rare — heavy returns) ARE carried forward so we don't pay the
    merchant from a different cycle's money."""
    last = (
        Settlement.query
        .filter_by(merchant_id=merchant_id)
        .order_by(Settlement.cycle_date.desc())
        .first()
    )
    if not last:
        return Decimal("0.00")
    if Decimal(last.net_payable) < 0:
        return Decimal(last.net_payable)
    return Decimal("0.00")


def generate_settlement_for_merchant(
    merchant: MerchantProfile,
    cycle_date: date,
) -> Optional[Settlement]:
    """Build (or no-op) the settlement for one merchant on one date.

    Returns the Settlement row if created, or None if there was nothing
    eligible AND no existing carry-forward to roll. Idempotent: if a
    settlement for (merchant, date) already exists we return it unchanged.
    """
    existing = Settlement.query.filter_by(
        merchant_id=merchant.id, cycle_date=cycle_date
    ).first()
    if existing:
        return existing

    carry = _previous_carry_forward(merchant.id)
    eligible = _eligible_order_items(merchant.id, cycle_date)
    if not eligible and carry == Decimal("0.00"):
        return None

    totals = {
        "gross": Decimal("0.00"),
        "commission": Decimal("0.00"),
        "gst_on_fee": Decimal("0.00"),
        "tcs": Decimal("0.00"),
        "tds": Decimal("0.00"),
        "net": Decimal("0.00"),
    }

    settlement = Settlement(
        merchant_id=merchant.id,
        cycle_date=cycle_date,
        carry_forward_prev=carry,
        status="pending",
    )
    db.session.add(settlement)
    db.session.flush()

    for order, items, delivered_at in eligible:
        b = _compute_for_order(order, items, merchant)
        inv = (
            Invoice.query
            .filter_by(order_id=order.order_id, merchant_id=merchant.id)
            .first()
        )
        line = SettlementOrder(
            settlement_id=settlement.settlement_id,
            order_id=order.order_id,
            merchant_id=merchant.id,
            invoice_id=inv.invoice_id if inv else None,
            delivered_at=delivered_at,
            payment_method=order.payment_method.value if order.payment_method else None,
            gross_amount=b["gross"],
            commission_pct=b["commission_pct"],
            commission_amount=b["commission"],
            gst_on_fee=b["gst_on_fee"],
            tcs=b["tcs"],
            tds=b["tds"],
            net_payable=b["net"],
        )
        db.session.add(line)
        totals["gross"]       += b["gross"]
        totals["commission"]  += b["commission"]
        totals["gst_on_fee"]  += b["gst_on_fee"]
        totals["tcs"]         += b["tcs"]
        totals["tds"]         += b["tds"]
        totals["net"]         += b["net"]

    settlement.gross_collected = totals["gross"]
    settlement.commission      = totals["commission"]
    settlement.gst_on_fee      = totals["gst_on_fee"]
    settlement.tcs             = totals["tcs"]
    settlement.tds             = totals["tds"]
    settlement.shipping_deducted = Decimal("0.00")  # we absorb shipping at checkout
    settlement.net_payable = totals["net"] + carry

    db.session.commit()

    if settlement.net_payable < NEGATIVE_ALERT_THRESHOLD:
        raise_alert(
            alert_type=ALERT_TYPE_SETTLEMENT_NEGATIVE,
            severity="critical",
            subject=(
                f"Merchant {merchant.business_name} settlement negative "
                f"by Rs {abs(settlement.net_payable)}"
            ),
            message=(
                f"Settlement for merchant_id={merchant.id} on {cycle_date} "
                f"came out at Rs {settlement.net_payable}. Previous "
                f"carry-forward was Rs {carry}. Review before releasing."
            ),
            related_entity_type="settlement",
            related_entity_id=settlement.settlement_id,
        )

    return settlement


def run_settlement_cycle(cycle_date: Optional[date] = None, logger_=None) -> dict:
    """Iterate all merchants and build their settlement for the given date.

    Returns a summary dict for scheduler logging. Failures on one merchant
    do not abort the rest — they land as AdminAlerts.
    """
    log = logger_ or logger
    cycle_date = cycle_date or datetime.now(timezone.utc).date()
    merchants = MerchantProfile.query.all()

    summary = {
        "cycle_date": cycle_date.isoformat(),
        "merchants_scanned": len(merchants),
        "settlements_created": 0,
        "settlements_skipped_empty": 0,
        "errors": 0,
    }

    for merchant in merchants:
        try:
            settlement = generate_settlement_for_merchant(merchant, cycle_date)
            if settlement is None:
                summary["settlements_skipped_empty"] += 1
            else:
                summary["settlements_created"] += 1
        except Exception as e:
            db.session.rollback()
            summary["errors"] += 1
            log.error(
                "settlement_cycle failed for merchant_id=%s cycle=%s: %s",
                merchant.id, cycle_date, e, exc_info=True,
            )
            try:
                raise_alert(
                    alert_type=ALERT_TYPE_SETTLEMENT_RUN_FAILED,
                    severity="critical",
                    subject=f"Settlement run failed for merchant {merchant.id}",
                    message=f"{type(e).__name__}: {e}",
                    related_entity_type="merchant",
                    related_entity_id=merchant.id,
                )
            except Exception:
                # Alerting itself failed — nothing more we can do here.
                pass

    log.info(
        "settlement_cycle complete: scanned=%s created=%s skipped=%s errors=%s date=%s",
        summary["merchants_scanned"], summary["settlements_created"],
        summary["settlements_skipped_empty"], summary["errors"],
        cycle_date,
    )
    return summary


# ---------- release / hold ----------

def mark_released(
    settlement_id: int,
    *,
    user_id: int,
    bank_reference: str,
    notes: Optional[str] = None,
) -> Settlement:
    """Admin marks a pending settlement as paid out."""
    if not bank_reference or not bank_reference.strip():
        raise ValueError("bank_reference is required (NEFT UTR)")

    s = Settlement.query.get(settlement_id)
    if not s:
        raise ValueError(f"Settlement {settlement_id} not found")
    if s.status == "released":
        return s  # idempotent
    if s.status == "held":
        raise ValueError("Settlement is on hold — un-hold before releasing")

    s.status = "released"
    s.released_at = datetime.now(timezone.utc)
    s.released_by_user_id = user_id
    s.bank_reference = bank_reference.strip()
    if notes:
        s.notes = notes
    db.session.commit()
    return s


def mark_held(settlement_id: int, *, user_id: int, notes: str) -> Settlement:
    if not notes or not notes.strip():
        raise ValueError("notes are required when placing a settlement on hold")
    s = Settlement.query.get(settlement_id)
    if not s:
        raise ValueError(f"Settlement {settlement_id} not found")
    if s.status == "released":
        raise ValueError("Settlement already released — cannot hold")
    s.status = "held"
    s.released_by_user_id = user_id
    s.notes = notes.strip()
    db.session.commit()
    return s


def unhold(settlement_id: int, *, user_id: int) -> Settlement:
    s = Settlement.query.get(settlement_id)
    if not s:
        raise ValueError(f"Settlement {settlement_id} not found")
    if s.status != "held":
        return s
    s.status = "pending"
    s.released_by_user_id = user_id
    db.session.commit()
    return s


# ---------- preview (merchant dashboard) ----------

def preview_next_cycle(merchant_id: int, as_of: Optional[date] = None) -> dict:
    """Show the merchant what their NEXT settlement is likely to look like
    if the cron ran right now. Does not touch the DB.
    """
    as_of = as_of or datetime.now(timezone.utc).date()
    merchant = MerchantProfile.query.get(merchant_id)
    if not merchant:
        raise ValueError(f"Merchant {merchant_id} not found")

    eligible = _eligible_order_items(merchant.id, as_of)
    totals = {
        "gross": Decimal("0.00"),
        "commission": Decimal("0.00"),
        "gst_on_fee": Decimal("0.00"),
        "tcs": Decimal("0.00"),
        "tds": Decimal("0.00"),
        "net": Decimal("0.00"),
    }
    order_lines = []
    for order, items, delivered_at in eligible:
        b = _compute_for_order(order, items, merchant)
        order_lines.append({
            "order_id": order.order_id,
            "delivered_at": delivered_at.isoformat(),
            "payment_method": order.payment_method.value if order.payment_method else None,
            **{k: str(v) for k, v in b.items() if k != "commission_pct"},
            "commission_pct": str(b["commission_pct"]),
        })
        totals["gross"]      += b["gross"]
        totals["commission"] += b["commission"]
        totals["gst_on_fee"] += b["gst_on_fee"]
        totals["tcs"]        += b["tcs"]
        totals["tds"]        += b["tds"]
        totals["net"]        += b["net"]

    carry = _previous_carry_forward(merchant.id)
    return {
        "cycle_date": as_of.isoformat(),
        "order_count": len(order_lines),
        "carry_forward_prev": str(carry),
        "gross_collected": str(totals["gross"]),
        "commission": str(totals["commission"]),
        "gst_on_fee": str(totals["gst_on_fee"]),
        "tcs": str(totals["tcs"]),
        "tds": str(totals["tds"]),
        "estimated_net_payable": str(totals["net"] + carry),
        "orders": order_lines,
    }
