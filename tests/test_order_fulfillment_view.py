"""Tests for the per-merchant fulfillment read-model."""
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


def _mk_buyer():
    from auth.models.models import User, UserRole
    u = User(email="b@ex.com", first_name="B", last_name="B",
             role=UserRole.USER, is_email_verified=True)
    u.set_password("StrongPass123"); db.session.add(u); db.session.flush()
    return u


def _mk_merchant(name):
    from auth.models.models import User, UserRole, MerchantProfile
    u = User(email=f"m_{name}@ex.com", first_name="M", last_name="M",
             role=UserRole.MERCHANT, is_email_verified=True)
    u.set_password("StrongPass123"); db.session.add(u); db.session.flush()
    m = MerchantProfile(
        user_id=u.id, business_name=name,
        business_email=f"biz_{name}@ex.com", business_phone="+919999999999",
        business_address="r", country_code="IN", state_province="MH",
        city="P", postal_code="400001", gstin=f"27{name[-5:].upper().ljust(5, 'X')}1234F1Z5",
    )
    db.session.add(m); db.session.flush()
    return m


def _mk_address(buyer):
    from models.user_address import UserAddress
    from models.enums import AddressTypeEnum
    a = UserAddress(
        user_id=buyer.id, contact_name="B", contact_phone="+9199",
        address_line1="r", city="P", state_province="MH",
        postal_code="400001", country_code="IN",
        address_type=AddressTypeEnum.SHIPPING,
    )
    db.session.add(a); db.session.flush()
    return a


def _mk_order_with_items(buyer, merchants_qty):
    """merchants_qty: list of (merchant, qty) tuples. Creates one order
    carrying items from each merchant."""
    from models.order import Order, OrderItem
    from models.enums import OrderStatusEnum, PaymentStatusEnum, PaymentMethodEnum
    addr = _mk_address(buyer)
    o = Order(
        user_id=buyer.id, order_status=OrderStatusEnum.PROCESSING,
        subtotal_amount=Decimal("100.00"), discount_amount=Decimal("0.00"),
        tax_amount=Decimal("18.00"), shipping_amount=Decimal("0.00"),
        total_amount=Decimal("118.00"), currency="INR",
        payment_method=PaymentMethodEnum.CREDIT_CARD,
        payment_status=PaymentStatusEnum.SUCCESSFUL,
        shipping_address_id=addr.address_id, billing_address_id=addr.address_id,
    )
    db.session.add(o); db.session.flush()
    for m, qty in merchants_qty:
        item = OrderItem(
            order_id=o.order_id, product_id=None, merchant_id=m.id,
            product_name_at_purchase=f"Prod-{m.business_name}",
            sku_at_purchase="X", quantity=qty,
            final_base_price_for_gst_calc=Decimal("100.00"),
            gst_rate_applied_at_purchase=Decimal("18.00"),
            gst_amount_per_unit=Decimal("18.00"),
            unit_price_inclusive_gst=Decimal("118.00"),
            line_item_total_inclusive_gst=Decimal("118.00"),
        )
        db.session.add(item)
    db.session.commit()
    return o


def test_single_merchant_order_returns_one_merchants_block(app):
    from services.order_fulfillment_view import per_merchant_view
    with app.app_context():
        buyer = _mk_buyer()
        m = _mk_merchant("solo")
        o = _mk_order_with_items(buyer, [(m, 2)])
        view = per_merchant_view(o.order_id)
        assert view["is_multi_merchant"] is False
        assert len(view["merchants"]) == 1
        assert view["merchants"][0]["business_name"] == "solo"
        assert view["merchants"][0]["item_count"] == 1


def test_multi_merchant_flag_true_when_two_merchants(app):
    from services.order_fulfillment_view import per_merchant_view
    with app.app_context():
        buyer = _mk_buyer()
        m1 = _mk_merchant("alpha")
        m2 = _mk_merchant("beta")
        o = _mk_order_with_items(buyer, [(m1, 1), (m2, 1)])
        view = per_merchant_view(o.order_id)
        assert view["is_multi_merchant"] is True
        assert len(view["merchants"]) == 2


def test_lifecycle_falls_back_to_awaiting_accept_with_no_shipment(app):
    from services.order_fulfillment_view import per_merchant_view
    with app.app_context():
        buyer = _mk_buyer()
        m = _mk_merchant("x")
        o = _mk_order_with_items(buyer, [(m, 1)])
        from models.enums import OrderStatusEnum
        o.order_status = OrderStatusEnum.AWAITING_FULFILLMENT
        db.session.commit()

        view = per_merchant_view(o.order_id)
        assert view["merchants"][0]["lifecycle"]["state"] == "awaiting_accept"


def test_lifecycle_uses_shipment_status_when_present(app):
    from services.order_fulfillment_view import per_merchant_view
    from models.shipment import Shipment
    from models.enums import ShipmentStatusEnum
    with app.app_context():
        buyer = _mk_buyer()
        m = _mk_merchant("shp")
        o = _mk_order_with_items(buyer, [(m, 1)])
        s = Shipment(
            order_id=o.order_id, merchant_id=m.id, carrier_name="X",
            shipment_status=ShipmentStatusEnum.OUT_FOR_DELIVERY,
            shiprocket_shipment_id=1234, awb_code="AWB999",
        )
        db.session.add(s); db.session.commit()

        view = per_merchant_view(o.order_id)
        lifecycle = view["merchants"][0]["lifecycle"]
        assert lifecycle["state"] == "out_for_delivery"
        assert lifecycle["awb_code"] == "AWB999"
        assert lifecycle["carrier_name"] == "X"


def test_returns_none_for_missing_order(app):
    from services.order_fulfillment_view import per_merchant_view
    with app.app_context():
        assert per_merchant_view("ORD-DOES-NOT-EXIST") is None


def test_accepted_without_shipment_shows_accepted_state(app):
    from datetime import datetime, timezone
    from services.order_fulfillment_view import per_merchant_view
    with app.app_context():
        buyer = _mk_buyer()
        m = _mk_merchant("acc")
        o = _mk_order_with_items(buyer, [(m, 1)])
        o.accepted_at = datetime.now(timezone.utc)
        db.session.commit()

        view = per_merchant_view(o.order_id)
        assert view["merchants"][0]["lifecycle"]["state"] == "accepted"
