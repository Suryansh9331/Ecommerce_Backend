"""
Integration tests for the daily settlement generator.

These hit the real in-memory SQLite DB because the service's correctness
depends on the uniqueness constraint behaviour, the OrderStatusHistory
lookup, and interaction with the Invoice registry — all of which are
cheap to exercise but impossible to fake well.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app import create_app
from common.database import db


@pytest.fixture
def app():
    application = create_app("testing")
    with application.app_context():
        db.create_all()
        yield application
        db.session.remove()
        db.drop_all()


# ---------- fixtures ----------

def _mk_user(email):
    from auth.models.models import User, UserRole
    u = User(email=email, first_name="X", last_name="Y",
             role=UserRole.USER, is_email_verified=True)
    u.set_password("StrongPass123")
    db.session.add(u); db.session.flush()
    return u


def _mk_merchant(email="m@ex.com", override_pct=None):
    from auth.models.models import User, UserRole, MerchantProfile
    u = User(email=email, first_name="Mer", last_name="Chant",
             role=UserRole.MERCHANT, is_email_verified=True)
    u.set_password("StrongPass123")
    db.session.add(u); db.session.flush()
    m = MerchantProfile(
        user_id=u.id, business_name="Acme Store",
        business_email=f"biz{u.id}@ex.com", business_phone="+919876543210",
        business_address="1 Market Rd", country_code="IN",
        state_province="Maharashtra", city="Pune", postal_code="411001",
        gstin="27ABCDE1234F1Z5",
        # Sprint 3.5: generator gates on valid bank details — seed defaults
        # so existing settlement tests keep working.
        bank_account_number="123456789012",
        bank_ifsc_code="HDFC0001234",
    )
    if override_pct is not None:
        m.commission_pct_override = override_pct
    db.session.add(m); db.session.flush()
    return u, m


def _mk_address(user):
    from models.user_address import UserAddress
    from models.enums import AddressTypeEnum
    a = UserAddress(
        user_id=user.id, contact_name="Buyer", contact_phone="+919811111111",
        address_line1="1 Rd", city="Pune", state_province="Maharashtra",
        postal_code="411001", country_code="IN",
        address_type=AddressTypeEnum.SHIPPING,
    )
    db.session.add(a); db.session.flush()
    return a


def _mk_delivered_order(buyer, merchant, addr, *, days_since_delivered, gross=Decimal("1000.00"), cod=False):
    """Create a DELIVERED order with a DELIVERED entry in OrderStatusHistory."""
    from models.order import Order, OrderItem, OrderStatusHistory
    from models.enums import OrderStatusEnum, PaymentStatusEnum, PaymentMethodEnum

    order = Order(
        user_id=buyer.id,
        order_status=OrderStatusEnum.DELIVERED,
        subtotal_amount=gross - (gross * Decimal("18") / Decimal("118")),
        discount_amount=Decimal("0.00"),
        tax_amount=(gross * Decimal("18") / Decimal("118")).quantize(Decimal("0.01")),
        shipping_amount=Decimal("0.00"),
        total_amount=gross,
        currency="INR",
        payment_method=PaymentMethodEnum.COD if cod else PaymentMethodEnum.CREDIT_CARD,
        payment_status=PaymentStatusEnum.SUCCESSFUL,
        shipping_address_id=addr.address_id,
        billing_address_id=addr.address_id,
    )
    db.session.add(order); db.session.flush()

    item = OrderItem(
        order_id=order.order_id, product_id=None, merchant_id=merchant.id,
        product_name_at_purchase="Widget", sku_at_purchase="W-1",
        quantity=1,
        final_base_price_for_gst_calc=order.subtotal_amount,
        gst_rate_applied_at_purchase=Decimal("18.00"),
        gst_amount_per_unit=order.tax_amount,
        unit_price_inclusive_gst=gross,
        line_item_total_inclusive_gst=gross,
    )
    db.session.add(item)

    delivered_at = datetime.now(timezone.utc) - timedelta(days=days_since_delivered)
    hist = OrderStatusHistory(
        order_id=order.order_id,
        status=OrderStatusEnum.DELIVERED,
        changed_at=delivered_at,
        notes="test fixture",
    )
    db.session.add(hist)
    db.session.commit()
    return order


# ---------- happy path ----------

def test_generates_settlement_for_eligible_prepaid_order(app):
    from services.settlement_service import generate_settlement_for_merchant
    with app.app_context():
        _, merchant = _mk_merchant()
        buyer = _mk_user("b1@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8)

        s = generate_settlement_for_merchant(merchant, date.today())

        assert s is not None
        assert s.status == "pending"
        assert s.gross_collected == Decimal("1000.00")
        # 3% commission + 18% GST on fee + 1% TCS + 0.1% TDS
        assert s.commission == Decimal("30.00")
        assert s.gst_on_fee == Decimal("5.40")
        assert s.tcs == Decimal("10.00")
        assert s.tds == Decimal("1.00")
        # Net = 1000 - 30 - 5.40 - 10 - 1 = 953.60
        assert s.net_payable == Decimal("953.60")


def test_prepaid_window_is_7_days(app):
    from services.settlement_service import generate_settlement_for_merchant
    with app.app_context():
        _, merchant = _mk_merchant()
        buyer = _mk_user("b2@ex.com"); addr = _mk_address(buyer)
        # Delivered 5 days ago — inside the 7-day window -> NOT eligible
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=5)

        s = generate_settlement_for_merchant(merchant, date.today())
        assert s is None


def test_cod_window_is_10_days(app):
    from services.settlement_service import generate_settlement_for_merchant
    with app.app_context():
        _, merchant = _mk_merchant()
        buyer = _mk_user("b3@ex.com"); addr = _mk_address(buyer)
        # Delivered 8 days ago — past T+7 but not past T+10 for COD
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8, cod=True)
        s = generate_settlement_for_merchant(merchant, date.today())
        assert s is None, "COD order under 10d should NOT settle"

        # Delivered 11 days ago — past T+10 for COD
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=11, cod=True)
        s = generate_settlement_for_merchant(merchant, date.today())
        assert s is not None


def test_bundles_multiple_eligible_orders_into_one_settlement(app):
    from services.settlement_service import generate_settlement_for_merchant
    with app.app_context():
        _, merchant = _mk_merchant()
        buyer = _mk_user("b4@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8, gross=Decimal("500.00"))
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=9, gross=Decimal("500.00"))

        s = generate_settlement_for_merchant(merchant, date.today())
        assert s is not None
        assert s.order_lines.count() == 2
        assert s.gross_collected == Decimal("1000.00")


# ---------- idempotence ----------

def test_settlement_is_idempotent_for_same_cycle_date(app):
    from services.settlement_service import generate_settlement_for_merchant
    from models.settlement import Settlement
    with app.app_context():
        _, merchant = _mk_merchant()
        buyer = _mk_user("b5@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8)
        today = date.today()

        s1 = generate_settlement_for_merchant(merchant, today)
        s2 = generate_settlement_for_merchant(merchant, today)

        assert s1.settlement_id == s2.settlement_id
        assert Settlement.query.filter_by(merchant_id=merchant.id).count() == 1


def test_order_cannot_be_settled_twice(app):
    """Even across cycles, each (order, merchant) can only be in ONE settlement."""
    from services.settlement_service import generate_settlement_for_merchant
    from models.settlement import SettlementOrder
    with app.app_context():
        _, merchant = _mk_merchant()
        buyer = _mk_user("b6@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8)

        s1 = generate_settlement_for_merchant(merchant, date.today())
        assert s1 is not None
        # Next day's run — order shouldn't re-roll
        s2 = generate_settlement_for_merchant(merchant, date.today() + timedelta(days=1))
        assert s2 is None  # nothing new, no carry-forward

        count = SettlementOrder.query.filter_by(merchant_id=merchant.id).count()
        assert count == 1


# ---------- carry-forward ----------

def test_negative_carry_forward_rolls_into_next_cycle(app):
    """If a cycle somehow ended negative (not our math but conceivable with
    manual edits), the NEXT cycle must pick that negative up."""
    from services.settlement_service import generate_settlement_for_merchant
    from models.settlement import Settlement
    with app.app_context():
        _, merchant = _mk_merchant()

        # Seed a manually negative prior settlement
        prior = Settlement(
            merchant_id=merchant.id,
            cycle_date=date.today() - timedelta(days=1),
            gross_collected=Decimal("0"),
            commission=Decimal("0"),
            gst_on_fee=Decimal("0"),
            tcs=Decimal("0"),
            tds=Decimal("0"),
            shipping_deducted=Decimal("0"),
            carry_forward_prev=Decimal("0"),
            net_payable=Decimal("-200.00"),
            status="released",
        )
        db.session.add(prior); db.session.commit()

        # New order eligible today
        buyer = _mk_user("b7@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8, gross=Decimal("1000.00"))

        s = generate_settlement_for_merchant(merchant, date.today())
        assert s is not None
        assert s.carry_forward_prev == Decimal("-200.00")
        # Net = 953.60 - 200 = 753.60
        assert s.net_payable == Decimal("753.60")


def test_no_eligible_orders_and_no_carry_forward_returns_none(app):
    from services.settlement_service import generate_settlement_for_merchant
    with app.app_context():
        _, merchant = _mk_merchant()
        s = generate_settlement_for_merchant(merchant, date.today())
        assert s is None


# ---------- commission override ----------

def test_merchant_override_is_applied_in_settlement(app):
    from services.settlement_service import generate_settlement_for_merchant
    with app.app_context():
        # 2% override instead of default 3%
        _, merchant = _mk_merchant(override_pct=Decimal("2.00"))
        buyer = _mk_user("b8@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8, gross=Decimal("1000.00"))

        s = generate_settlement_for_merchant(merchant, date.today())
        assert s.commission == Decimal("20.00")           # 2% of 1000
        assert s.gst_on_fee == Decimal("3.60")            # 18% of 20


# ---------- release / hold flow ----------

def test_release_requires_bank_reference(app):
    from services.settlement_service import generate_settlement_for_merchant, mark_released
    with app.app_context():
        _, merchant = _mk_merchant()
        buyer = _mk_user("b9@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8)
        s = generate_settlement_for_merchant(merchant, date.today())

        with pytest.raises(ValueError, match="bank_reference"):
            mark_released(s.settlement_id, user_id=1, bank_reference="")


def test_release_marks_released_and_sets_utr(app):
    from services.settlement_service import generate_settlement_for_merchant, mark_released
    with app.app_context():
        _, merchant = _mk_merchant()
        buyer = _mk_user("b10@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8)
        s = generate_settlement_for_merchant(merchant, date.today())

        released = mark_released(s.settlement_id, user_id=1, bank_reference="UTR123456")
        assert released.status == "released"
        assert released.bank_reference == "UTR123456"
        assert released.released_at is not None


def test_held_cannot_be_released_without_unhold(app):
    from services.settlement_service import (
        generate_settlement_for_merchant, mark_held, mark_released, unhold,
    )
    with app.app_context():
        _, merchant = _mk_merchant()
        buyer = _mk_user("b11@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8)
        s = generate_settlement_for_merchant(merchant, date.today())

        mark_held(s.settlement_id, user_id=1, notes="suspicious")
        with pytest.raises(ValueError, match="hold"):
            mark_released(s.settlement_id, user_id=1, bank_reference="UTR999")

        unhold(s.settlement_id, user_id=1)
        released = mark_released(s.settlement_id, user_id=1, bank_reference="UTR999")
        assert released.status == "released"


# ---------- preview ----------

def test_preview_shows_estimated_net_without_persisting(app):
    from services.settlement_service import preview_next_cycle
    from models.settlement import Settlement
    with app.app_context():
        _, merchant = _mk_merchant()
        buyer = _mk_user("b12@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8, gross=Decimal("1000.00"))

        preview = preview_next_cycle(merchant.id)
        assert preview["order_count"] == 1
        assert preview["gross_collected"] == "1000.00"
        assert preview["estimated_net_payable"] == "953.60"
        assert Settlement.query.count() == 0, "preview should not persist"


# ---------- negative-carry-forward alert ----------

def test_large_negative_carry_forward_raises_admin_alert(app):
    from services.admin_alert_service import ALERT_TYPE_SETTLEMENT_NEGATIVE
    from services.settlement_service import generate_settlement_for_merchant
    from models.admin_alert import AdminAlert
    from models.settlement import Settlement
    with app.app_context():
        _, merchant = _mk_merchant()

        # Plant a huge negative prior (Rs -10,000)
        prior = Settlement(
            merchant_id=merchant.id,
            cycle_date=date.today() - timedelta(days=1),
            gross_collected=Decimal("0"), commission=Decimal("0"),
            gst_on_fee=Decimal("0"), tcs=Decimal("0"), tds=Decimal("0"),
            shipping_deducted=Decimal("0"), carry_forward_prev=Decimal("0"),
            net_payable=Decimal("-10000.00"), status="released",
        )
        db.session.add(prior); db.session.commit()

        buyer = _mk_user("b13@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8, gross=Decimal("100.00"))

        s = generate_settlement_for_merchant(merchant, date.today())
        assert s is not None
        assert s.net_payable < Decimal("-5000")

        alerts = AdminAlert.query.filter_by(
            alert_type=ALERT_TYPE_SETTLEMENT_NEGATIVE, resolved=False,
        ).all()
        assert len(alerts) == 1
        assert "Acme Store" in alerts[0].subject


# ---------- full cycle ----------

def test_run_cycle_iterates_all_merchants(app):
    from services.settlement_service import run_settlement_cycle
    with app.app_context():
        _, m1 = _mk_merchant(email="m1@ex.com")
        _, m2 = _mk_merchant(email="m2@ex.com")
        buyer = _mk_user("b14@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, m1, addr, days_since_delivered=8)
        # m2 has no eligible orders

        summary = run_settlement_cycle(cycle_date=date.today())
        assert summary["merchants_scanned"] == 2
        assert summary["settlements_created"] == 1
        assert summary["settlements_skipped_empty"] == 1
        assert summary["errors"] == 0
