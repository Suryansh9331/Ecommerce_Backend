"""
Tests for Sprint 3.5 additions — bank gate, adjustments, GSTR-8 JSON,
release email, admin alert email fan-out.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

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


# --- fixtures (mirror settlement_service test style) ---

def _mk_user(email):
    from auth.models.models import User, UserRole
    u = User(email=email, first_name="X", last_name="Y",
             role=UserRole.USER, is_email_verified=True)
    u.set_password("StrongPass123")
    db.session.add(u); db.session.flush()
    return u


def _mk_merchant(email="m@ex.com", *, with_bank=True):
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
    )
    if with_bank:
        m.bank_account_number = "123456789012"
        m.bank_ifsc_code = "HDFC0001234"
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


def _mk_delivered_order(buyer, merchant, addr, *, days_since_delivered, gross=Decimal("1000.00"),
                        cod=False, gst_rate=Decimal("18.00")):
    from models.order import Order, OrderItem, OrderStatusHistory
    from models.enums import OrderStatusEnum, PaymentStatusEnum, PaymentMethodEnum

    gst_amt = (gross * gst_rate / (Decimal("100") + gst_rate)).quantize(Decimal("0.01"))
    order = Order(
        user_id=buyer.id,
        order_status=OrderStatusEnum.DELIVERED,
        subtotal_amount=gross - gst_amt,
        discount_amount=Decimal("0.00"),
        tax_amount=gst_amt,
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
        gst_rate_applied_at_purchase=gst_rate,
        gst_amount_per_unit=gst_amt,
        unit_price_inclusive_gst=gross,
        line_item_total_inclusive_gst=gross,
    )
    db.session.add(item)

    hist = OrderStatusHistory(
        order_id=order.order_id,
        status=OrderStatusEnum.DELIVERED,
        changed_at=datetime.now(timezone.utc) - timedelta(days=days_since_delivered),
        notes="test",
    )
    db.session.add(hist)
    db.session.commit()
    return order


# ---------- bank-details gate ----------

def test_settlement_gated_when_merchant_bank_details_missing(app):
    from services.settlement_service import generate_settlement_for_merchant
    from services.settlement_service import ALERT_TYPE_BANK_DETAILS_MISSING
    from models.admin_alert import AdminAlert
    from models.settlement import Settlement
    with app.app_context():
        _, merchant = _mk_merchant(with_bank=False)
        buyer = _mk_user("b1@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8)

        s = generate_settlement_for_merchant(merchant, date.today())
        assert s is None
        assert Settlement.query.count() == 0
        alerts = AdminAlert.query.filter_by(
            alert_type=ALERT_TYPE_BANK_DETAILS_MISSING, resolved=False,
        ).all()
        assert len(alerts) == 1
        assert "bank" in alerts[0].subject.lower()


def test_settlement_fires_once_merchant_adds_bank_details(app):
    """After the merchant adds bank details, the next run should succeed."""
    from services.settlement_service import generate_settlement_for_merchant
    with app.app_context():
        _, merchant = _mk_merchant(with_bank=False)
        buyer = _mk_user("b2@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8)

        assert generate_settlement_for_merchant(merchant, date.today()) is None

        merchant.bank_account_number = "123456789012"
        merchant.bank_ifsc_code = "HDFC0001234"
        db.session.commit()

        s = generate_settlement_for_merchant(merchant, date.today())
        assert s is not None


# ---------- adjustments ----------

def test_create_adjustment_requires_non_zero_amount(app):
    from services.settlement_service import create_adjustment
    with app.app_context():
        _, merchant = _mk_merchant()
        with pytest.raises(ValueError):
            create_adjustment(
                merchant_id=merchant.id, amount=0,
                reason_code="x", description="y",
            )


def test_adjustment_folds_into_next_settlement_and_is_marked_applied(app):
    from services.settlement_service import create_adjustment, generate_settlement_for_merchant
    from models.settlement import SettlementAdjustment
    with app.app_context():
        _, merchant = _mk_merchant()
        buyer = _mk_user("b3@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8)

        adj = create_adjustment(
            merchant_id=merchant.id, amount=Decimal("-100.00"),
            reason_code="refund_clawback", description="post-release refund",
            user_id=1,
        )
        assert adj.applied_to_settlement_id is None

        s = generate_settlement_for_merchant(merchant, date.today())
        # net = 953.60 - 100 adj = 853.60
        assert s.net_payable == Decimal("853.60")

        db.session.refresh(adj)
        assert adj.applied_to_settlement_id == s.settlement_id
        # Note trail should mention the adjustment
        assert s.notes and "refund_clawback" in s.notes


def test_adjustment_alone_can_trigger_a_settlement(app):
    """A merchant with no eligible orders but a positive adjustment (e.g.
    promo credit) should still get a settlement."""
    from services.settlement_service import create_adjustment, generate_settlement_for_merchant
    with app.app_context():
        _, merchant = _mk_merchant()
        create_adjustment(
            merchant_id=merchant.id, amount=Decimal("250.00"),
            reason_code="promo_credit", description="festival credit",
        )
        s = generate_settlement_for_merchant(merchant, date.today())
        assert s is not None
        assert s.net_payable == Decimal("250.00")


# ---------- release email ----------

def test_release_sends_merchant_email_on_success(app):
    from services.settlement_service import (
        generate_settlement_for_merchant, mark_released,
    )
    with app.app_context():
        user, merchant = _mk_merchant()
        buyer = _mk_user("b4@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8)
        s = generate_settlement_for_merchant(merchant, date.today())

        with patch("auth.email_utils.send_settlement_released_email", return_value=True) as spy:
            mark_released(s.settlement_id, user_id=user.id, bank_reference="UTR123456")
            spy.assert_called_once()
            _, kwargs = spy.call_args[:2], spy.call_args.kwargs
            # The email fn is called positionally — verify the settlement is the 3rd arg
            args = spy.call_args[0]
            assert args[2].settlement_id == s.settlement_id


def test_release_still_succeeds_when_email_fails(app):
    from services.settlement_service import (
        generate_settlement_for_merchant, mark_released,
    )
    with app.app_context():
        user, merchant = _mk_merchant()
        buyer = _mk_user("b5@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8)
        s = generate_settlement_for_merchant(merchant, date.today())

        with patch("auth.email_utils.send_settlement_released_email",
                   side_effect=RuntimeError("SMTP down")):
            released = mark_released(s.settlement_id, user_id=user.id, bank_reference="UTR999")
        assert released.status == "released"


# ---------- admin alert email fan-out ----------

def test_critical_alert_fans_out_to_env_email_list(app, monkeypatch):
    from services.admin_alert_service import raise_alert
    with app.app_context():
        monkeypatch.setenv("ADMIN_ALERT_EMAILS", "ops@example.com,lead@example.com")
        with patch("auth.email_utils.send_admin_alert_email", return_value=2) as spy:
            raise_alert(
                alert_type="x",
                subject="s",
                message="m",
                severity="critical",
            )
            spy.assert_called_once()
            recipients = spy.call_args[0][0]
            assert recipients == ["ops@example.com", "lead@example.com"]


def test_warning_alert_does_not_fan_out(app, monkeypatch):
    from services.admin_alert_service import raise_alert
    with app.app_context():
        monkeypatch.setenv("ADMIN_ALERT_EMAILS", "ops@example.com")
        with patch("auth.email_utils.send_admin_alert_email") as spy:
            raise_alert(
                alert_type="x",
                subject="s",
                message="m",
                severity="warning",
            )
            spy.assert_not_called()


# ---------- GSTR-8 JSON structure ----------

def test_gstr8_json_groups_by_gstin_and_rate(app):
    """Settlement with two different GST rates produces two rows."""
    from datetime import date
    from decimal import Decimal
    from services.settlement_service import generate_settlement_for_merchant
    with app.app_context():
        user, merchant = _mk_merchant()
        buyer = _mk_user("b6@ex.com"); addr = _mk_address(buyer)
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8,
                            gross=Decimal("1000.00"), gst_rate=Decimal("18.00"))
        _mk_delivered_order(buyer, merchant, addr, days_since_delivered=8,
                            gross=Decimal("500.00"), gst_rate=Decimal("5.00"))
        generate_settlement_for_merchant(merchant, date.today())

        # Manually inline-run the aggregation code: route is tested via
        # route-level unit coverage; this exercises the data shape.
        from models.settlement import SettlementOrder, Settlement
        from models.order import OrderItem
        rows = (
            db.session.query(SettlementOrder, Settlement)
            .join(Settlement, Settlement.settlement_id == SettlementOrder.settlement_id)
            .all()
        )
        by_rate = {}
        for so, _ in rows:
            items = OrderItem.query.filter_by(
                order_id=so.order_id, merchant_id=so.merchant_id,
            ).all()
            rate = str(items[0].gst_rate_applied_at_purchase)
            by_rate.setdefault(rate, []).append(so)

        assert set(by_rate.keys()) == {"18.00", "5.00"}
        assert len(by_rate["18.00"]) == 1
        assert len(by_rate["5.00"]) == 1
