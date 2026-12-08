"""
Return workflow unit tests.

Covers buyer request + merchant approve/reject/receive/complete across the
RETURN_REQUESTED -> RETURN_APPROVED -> RETURN_RECEIVED -> REFUND_PROCESSING
graph. Shiprocket reverse-pickup is mocked out so we exercise state
transitions + alert fan-out, not the network.
"""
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


def _mk_user(email):
    from auth.models.models import User, UserRole
    u = User(email=email, first_name="Buy", last_name="Er",
             role=UserRole.USER, is_email_verified=True)
    u.set_password("StrongPass123")
    db.session.add(u); db.session.flush()
    return u


def _mk_merchant(email="m@ex.com"):
    from auth.models.models import User, UserRole, MerchantProfile
    u = User(email=email, first_name="Mer", last_name="Chant",
             role=UserRole.MERCHANT, is_email_verified=True)
    u.set_password("StrongPass123")
    db.session.add(u); db.session.flush()
    m = MerchantProfile(
        user_id=u.id, business_name="Acme", business_email=f"b{u.id}@ex.com",
        business_phone="+919876543210", business_address="1 Rd",
        country_code="IN", state_province="Maharashtra", city="Pune",
        postal_code="411001", gstin="27ABCDE1234F1Z5",
        bank_account_number="123456789012", bank_ifsc_code="HDFC0001234",
    )
    db.session.add(m); db.session.flush()
    return u, m


def _mk_delivered_order(buyer, merchant):
    from models.order import Order, OrderItem
    from models.user_address import UserAddress
    from models.enums import (
        AddressTypeEnum, OrderStatusEnum, PaymentMethodEnum, PaymentStatusEnum,
    )
    a = UserAddress(
        user_id=buyer.id, contact_name="Buyer", contact_phone="+919811111111",
        address_line1="42 Rd", city="Pune", state_province="Maharashtra",
        postal_code="411001", country_code="IN",
        address_type=AddressTypeEnum.SHIPPING,
    )
    db.session.add(a); db.session.flush()
    o = Order(
        user_id=buyer.id,
        order_status=OrderStatusEnum.DELIVERED,
        subtotal_amount=Decimal("100.00"), discount_amount=Decimal("0.00"),
        tax_amount=Decimal("18.00"), shipping_amount=Decimal("0.00"),
        total_amount=Decimal("118.00"), currency="INR",
        payment_method=PaymentMethodEnum.CREDIT_CARD,
        payment_status=PaymentStatusEnum.SUCCESSFUL,
        shipping_address_id=a.address_id, billing_address_id=a.address_id,
    )
    db.session.add(o); db.session.flush()
    item = OrderItem(
        order_id=o.order_id, product_id=None, merchant_id=merchant.id,
        product_name_at_purchase="X", sku_at_purchase="X-1", quantity=1,
        final_base_price_for_gst_calc=Decimal("100.00"),
        gst_rate_applied_at_purchase=Decimal("18.00"),
        gst_amount_per_unit=Decimal("18.00"),
        unit_price_inclusive_gst=Decimal("118.00"),
        line_item_total_inclusive_gst=Decimal("118.00"),
    )
    db.session.add(item); db.session.commit()
    return o


# ---------- buyer path ----------

def test_buyer_request_return_moves_order_to_return_requested(app):
    from controllers.merchant.return_controller import MerchantReturnController
    from models.enums import OrderStatusEnum
    with app.app_context():
        buyer = _mk_user("b1@ex.com")
        _, merchant = _mk_merchant()
        order = _mk_delivered_order(buyer, merchant)

        r = MerchantReturnController.request_return(
            user_id=buyer.id, order_id=order.order_id,
            reason="Item damaged",
        )
        assert r["order_status"] == OrderStatusEnum.RETURN_REQUESTED.value


def test_buyer_return_requires_reason(app):
    from controllers.merchant.return_controller import MerchantReturnController
    with app.app_context():
        buyer = _mk_user("b2@ex.com")
        _, merchant = _mk_merchant()
        order = _mk_delivered_order(buyer, merchant)
        with pytest.raises(ValueError, match="reason"):
            MerchantReturnController.request_return(
                user_id=buyer.id, order_id=order.order_id, reason="",
            )


def test_buyer_cannot_return_other_users_order(app):
    from controllers.merchant.return_controller import MerchantReturnController
    with app.app_context():
        buyer = _mk_user("b3@ex.com")
        thief = _mk_user("thief@ex.com")
        _, merchant = _mk_merchant()
        order = _mk_delivered_order(buyer, merchant)
        with pytest.raises(ValueError, match="Not allowed"):
            MerchantReturnController.request_return(
                user_id=thief.id, order_id=order.order_id, reason="x",
            )


def test_buyer_cannot_return_undelivered_order(app):
    from controllers.merchant.return_controller import MerchantReturnController
    from models.enums import OrderStatusEnum
    with app.app_context():
        buyer = _mk_user("b4@ex.com")
        _, merchant = _mk_merchant()
        order = _mk_delivered_order(buyer, merchant)
        order.order_status = OrderStatusEnum.PROCESSING
        db.session.commit()

        with pytest.raises(ValueError):
            MerchantReturnController.request_return(
                user_id=buyer.id, order_id=order.order_id, reason="x",
            )


# ---------- merchant path ----------

def test_full_return_flow_happy_path(app):
    from controllers.merchant.return_controller import MerchantReturnController
    from models.enums import OrderStatusEnum
    with app.app_context():
        buyer = _mk_user("b5@ex.com")
        mu, merchant = _mk_merchant()
        order = _mk_delivered_order(buyer, merchant)

        # buyer -> requested
        MerchantReturnController.request_return(
            user_id=buyer.id, order_id=order.order_id, reason="r",
        )
        # merchant -> approved (pickup disabled for test speed)
        MerchantReturnController.approve_return(
            user_id=mu.id, order_id=order.order_id, trigger_pickup=False,
        )
        db.session.refresh(order)
        assert order.order_status == OrderStatusEnum.RETURN_APPROVED

        # -> received
        MerchantReturnController.mark_received(mu.id, order.order_id)
        db.session.refresh(order)
        assert order.order_status == OrderStatusEnum.RETURN_RECEIVED

        # -> complete (with refund) -> flips to REFUND_PROCESSING + alert
        MerchantReturnController.complete_return(
            mu.id, order.order_id, refund_initiated=True,
        )
        db.session.refresh(order)
        assert order.order_status == OrderStatusEnum.REFUND_PROCESSING

        from models.admin_alert import AdminAlert
        pending_refunds = AdminAlert.query.filter_by(
            alert_type="refund_pending", resolved=False
        ).all()
        assert len(pending_refunds) == 1


def test_complete_without_refund_lands_on_return_completed(app):
    """Product-replacement case — no money moves."""
    from controllers.merchant.return_controller import MerchantReturnController
    from models.enums import OrderStatusEnum
    with app.app_context():
        buyer = _mk_user("b6@ex.com")
        mu, merchant = _mk_merchant()
        order = _mk_delivered_order(buyer, merchant)
        MerchantReturnController.request_return(buyer.id, order.order_id, "r")
        MerchantReturnController.approve_return(mu.id, order.order_id, trigger_pickup=False)
        MerchantReturnController.mark_received(mu.id, order.order_id)
        MerchantReturnController.complete_return(mu.id, order.order_id, refund_initiated=False)

        db.session.refresh(order)
        assert order.order_status == OrderStatusEnum.RETURN_COMPLETED


def test_reject_return_requires_reason(app):
    from controllers.merchant.return_controller import MerchantReturnController
    with app.app_context():
        buyer = _mk_user("b7@ex.com")
        mu, merchant = _mk_merchant()
        order = _mk_delivered_order(buyer, merchant)
        MerchantReturnController.request_return(buyer.id, order.order_id, "r")
        with pytest.raises(ValueError, match="reason"):
            MerchantReturnController.reject_return(mu.id, order.order_id, "")


def test_reject_sets_return_rejected(app):
    from controllers.merchant.return_controller import MerchantReturnController
    from models.enums import OrderStatusEnum
    with app.app_context():
        buyer = _mk_user("b8@ex.com")
        mu, merchant = _mk_merchant()
        order = _mk_delivered_order(buyer, merchant)
        MerchantReturnController.request_return(buyer.id, order.order_id, "r")
        MerchantReturnController.reject_return(mu.id, order.order_id, "not eligible")
        db.session.refresh(order)
        assert order.order_status == OrderStatusEnum.RETURN_REJECTED


def test_approve_calls_shiprocket_reverse_pickup_when_requested(app):
    from controllers.merchant.return_controller import MerchantReturnController
    with app.app_context():
        buyer = _mk_user("b9@ex.com")
        mu, merchant = _mk_merchant()
        order = _mk_delivered_order(buyer, merchant)
        # Seed an existing shipment so the reverse-pickup branch executes.
        from models.shipment import Shipment
        from models.enums import ShipmentStatusEnum
        sh = Shipment(
            order_id=order.order_id, merchant_id=merchant.id,
            carrier_name="X", shipment_status=ShipmentStatusEnum.DELIVERED,
            shiprocket_shipment_id=9999,
        )
        db.session.add(sh); db.session.commit()
        MerchantReturnController.request_return(buyer.id, order.order_id, "r")

        with patch(
            "controllers.shiprocket_controller.ShipRocketController.create_return_order",
            return_value={"awb_code": "RTS123", "shipment_id": 1}
        ) as spy:
            MerchantReturnController.approve_return(
                mu.id, order.order_id, trigger_pickup=True,
            )
            spy.assert_called_once()

        db.session.refresh(sh)
        assert sh.reverse_awb_code == "RTS123"


def test_return_states_show_up_in_list(app):
    from controllers.merchant.return_controller import MerchantReturnController
    from models.enums import OrderStatusEnum
    with app.app_context():
        buyer = _mk_user("b10@ex.com")
        mu, merchant = _mk_merchant()
        o1 = _mk_delivered_order(buyer, merchant)
        o2 = _mk_delivered_order(buyer, merchant)
        MerchantReturnController.request_return(buyer.id, o1.order_id, "r")
        # o2 stays DELIVERED — should NOT be in list

        result = MerchantReturnController.list_returns(user_id=mu.id)
        ids = [r["order_id"] for r in result["returns"]]
        assert o1.order_id in ids
        assert o2.order_id not in ids
