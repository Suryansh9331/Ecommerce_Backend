"""Tests for the auto customer invoice email on DELIVERED transition."""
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


def _mk_delivered_order(email="buyer@ex.com"):
    from auth.models.models import User, UserRole, MerchantProfile
    from models.order import Order, OrderItem
    from models.user_address import UserAddress
    from models.enums import (
        AddressTypeEnum, OrderStatusEnum, PaymentMethodEnum, PaymentStatusEnum,
    )
    buyer = User(email=email, first_name="Bob", last_name="B",
                 role=UserRole.USER, is_email_verified=True)
    buyer.set_password("StrongPass123"); db.session.add(buyer); db.session.flush()

    merchant_user = User(email=f"m_{email}", first_name="M", last_name="M",
                         role=UserRole.MERCHANT, is_email_verified=True)
    merchant_user.set_password("StrongPass123"); db.session.add(merchant_user); db.session.flush()
    m = MerchantProfile(
        user_id=merchant_user.id, business_name="S",
        business_email=f"biz_{email}", business_phone="+9199",
        business_address="r", country_code="IN", state_province="MH",
        city="P", postal_code="411001", gstin="27ABCDE1234F1Z5",
    )
    db.session.add(m); db.session.flush()

    a = UserAddress(
        user_id=buyer.id, contact_name="B", contact_phone="+9199",
        address_line1="r", city="P", state_province="MH",
        postal_code="411001", country_code="IN",
        address_type=AddressTypeEnum.SHIPPING,
    )
    db.session.add(a); db.session.flush()

    o = Order(
        user_id=buyer.id, order_status=OrderStatusEnum.DELIVERED,
        subtotal_amount=Decimal("100.00"), discount_amount=Decimal("0.00"),
        tax_amount=Decimal("18.00"), shipping_amount=Decimal("0.00"),
        total_amount=Decimal("118.00"), currency="INR",
        payment_method=PaymentMethodEnum.CREDIT_CARD,
        payment_status=PaymentStatusEnum.SUCCESSFUL,
        shipping_address_id=a.address_id, billing_address_id=a.address_id,
    )
    db.session.add(o); db.session.flush()
    item = OrderItem(
        order_id=o.order_id, product_id=None, merchant_id=m.id,
        product_name_at_purchase="X", sku_at_purchase="S", quantity=1,
        final_base_price_for_gst_calc=Decimal("100.00"),
        gst_rate_applied_at_purchase=Decimal("18.00"),
        gst_amount_per_unit=Decimal("18.00"),
        unit_price_inclusive_gst=Decimal("118.00"),
        line_item_total_inclusive_gst=Decimal("118.00"),
    )
    db.session.add(item); db.session.commit()
    return o


def test_sends_email_on_first_call_and_sets_flag(app):
    from services.customer_invoice_email import send_customer_invoice_if_due
    with app.app_context():
        o = _mk_delivered_order()
        with patch(
            "services.customer_invoice_email._send_email_with_pdf",
            return_value=True,
        ) as spy:
            r = send_customer_invoice_if_due(o.order_id)
        assert r["sent"] is True
        spy.assert_called_once()
        db.session.refresh(o)
        assert o.invoice_emailed_at is not None


def test_second_call_is_noop(app):
    from services.customer_invoice_email import send_customer_invoice_if_due
    with app.app_context():
        o = _mk_delivered_order()
        with patch(
            "services.customer_invoice_email._send_email_with_pdf",
            return_value=True,
        ):
            send_customer_invoice_if_due(o.order_id)
        with patch(
            "services.customer_invoice_email._send_email_with_pdf",
            return_value=True,
        ) as spy2:
            r = send_customer_invoice_if_due(o.order_id)
        assert r["sent"] is False
        assert r["reason"] == "already_sent"
        spy2.assert_not_called()


def test_skips_when_order_not_delivered(app):
    from models.enums import OrderStatusEnum
    from services.customer_invoice_email import send_customer_invoice_if_due
    with app.app_context():
        o = _mk_delivered_order()
        o.order_status = OrderStatusEnum.SHIPPED
        db.session.commit()
        r = send_customer_invoice_if_due(o.order_id)
        assert r["sent"] is False
        assert r["reason"] == "not_delivered"


def test_smtp_failure_does_not_mark_sent(app):
    """So the next webhook/sync retries instead of silently skipping."""
    from services.customer_invoice_email import send_customer_invoice_if_due
    with app.app_context():
        o = _mk_delivered_order()
        with patch(
            "services.customer_invoice_email._send_email_with_pdf",
            return_value=False,
        ):
            r = send_customer_invoice_if_due(o.order_id)
        assert r["sent"] is False
        db.session.refresh(o)
        assert o.invoice_emailed_at is None


def test_returns_order_not_found_for_bad_id(app):
    from services.customer_invoice_email import send_customer_invoice_if_due
    with app.app_context():
        r = send_customer_invoice_if_due("NOPE-123")
        assert r["sent"] is False
        assert r["reason"] == "order_not_found"
