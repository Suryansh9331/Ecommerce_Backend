"""Tests for Sprint 6 — buyer GSTIN at checkout + merchant cancel-with-reason."""
from decimal import Decimal
from datetime import datetime, timezone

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
    u = User(email=email, first_name="X", last_name="Y",
             role=UserRole.USER, is_email_verified=True)
    u.set_password("StrongPass123"); db.session.add(u); db.session.flush()
    return u


def _mk_merchant(email="m@ex.com"):
    from auth.models.models import User, UserRole, MerchantProfile
    u = User(email=email, first_name="M", last_name="M",
             role=UserRole.MERCHANT, is_email_verified=True)
    u.set_password("StrongPass123"); db.session.add(u); db.session.flush()
    m = MerchantProfile(
        user_id=u.id, business_name="Acme",
        business_email=f"b_{u.id}@ex.com", business_phone="+919999999999",
        business_address="r", country_code="IN", state_province="Maharashtra",
        city="P", postal_code="411001", gstin="27ABCDE1234F1Z5",
        bank_account_number="123456789012", bank_ifsc_code="HDFC0001234",
    )
    db.session.add(m); db.session.flush()
    return u, m


def _mk_address(user):
    from models.user_address import UserAddress
    from models.enums import AddressTypeEnum
    a = UserAddress(
        user_id=user.id, contact_name="B", contact_phone="+9199",
        address_line1="r", city="P", state_province="Maharashtra",
        postal_code="411001", country_code="IN",
        address_type=AddressTypeEnum.SHIPPING,
    )
    db.session.add(a); db.session.flush()
    return a


def _mk_order_with_stock(buyer, merchant, addr, *, status=None, qty=3, stock_qty=10):
    """Create an order PLUS a Product + ProductStock row so cancel can restore."""
    from models.order import Order, OrderItem
    from models.product import Product
    from models.product_stock import ProductStock
    from models.category import Category
    from models.brand import Brand
    from models.enums import OrderStatusEnum, PaymentStatusEnum, PaymentMethodEnum

    # Minimal Category + Brand so Product's FKs are satisfied.
    cat = Category(name="C" + str(len(db.session.new)), slug="c" + str(len(db.session.new)))
    brand = Brand(name="B" + str(len(db.session.new)), slug="b" + str(len(db.session.new)))
    db.session.add_all([cat, brand]); db.session.flush()

    product = Product(
        merchant_id=merchant.id,
        product_name="Widget",
        sku=f"SKU-{len(db.session.new)}",
        selling_price=Decimal("100.00"),
        cost_price=Decimal("50.00"),
        category_id=cat.category_id,
        brand_id=brand.brand_id,
        product_description="X",
        active_flag=True,
        approval_status="approved",
    )
    db.session.add(product); db.session.flush()

    stock = ProductStock(product_id=product.product_id, stock_qty=stock_qty)
    db.session.add(stock); db.session.flush()

    o = Order(
        user_id=buyer.id,
        order_status=status or OrderStatusEnum.PROCESSING,
        subtotal_amount=Decimal("100.00"), discount_amount=Decimal("0.00"),
        tax_amount=Decimal("18.00"), shipping_amount=Decimal("0.00"),
        total_amount=Decimal("118.00"), currency="INR",
        payment_method=PaymentMethodEnum.CREDIT_CARD,
        payment_status=PaymentStatusEnum.SUCCESSFUL,
        shipping_address_id=addr.address_id, billing_address_id=addr.address_id,
    )
    db.session.add(o); db.session.flush()
    item = OrderItem(
        order_id=o.order_id, product_id=product.product_id, merchant_id=merchant.id,
        product_name_at_purchase="Widget", sku_at_purchase="S", quantity=qty,
        final_base_price_for_gst_calc=Decimal("100.00"),
        gst_rate_applied_at_purchase=Decimal("18.00"),
        gst_amount_per_unit=Decimal("18.00"),
        unit_price_inclusive_gst=Decimal("118.00"),
        line_item_total_inclusive_gst=Decimal("118.00"),
    )
    db.session.add(item); db.session.commit()
    return o, product, stock


# ---------- buyer GSTIN ----------

def _login_user(app, user):
    """Return auth headers for a user via flask-jwt-extended create_access_token."""
    from flask_jwt_extended import create_access_token
    with app.app_context():
        token = create_access_token(identity=str(user.id))
    return {"Authorization": f"Bearer {token}"}


def test_buyer_can_set_valid_gstin_on_their_order(app):
    with app.app_context():
        buyer = _mk_user("b1@ex.com")
        _, merchant = _mk_merchant()
        addr = _mk_address(buyer)
        o, _, _ = _mk_order_with_stock(buyer, merchant, addr)
        buyer_id = buyer.id
        oid = o.order_id

    headers = _login_user(app, type("U", (), {"id": buyer_id})())
    client = app.test_client()
    resp = client.post(
        f"/api/orders/{oid}/buyer-gstin",
        json={"gstin": "27ABCDE1234F1Z5"},
        headers=headers,
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["buyer_gstin"] == "27ABCDE1234F1Z5"
    assert body["locked"] is False


def test_invalid_gstin_is_rejected(app):
    with app.app_context():
        buyer = _mk_user("b2@ex.com")
        _, merchant = _mk_merchant()
        addr = _mk_address(buyer)
        o, _, _ = _mk_order_with_stock(buyer, merchant, addr)
        bid = buyer.id; oid = o.order_id

    headers = _login_user(app, type("U", (), {"id": bid})())
    client = app.test_client()
    resp = client.post(
        f"/api/orders/{oid}/buyer-gstin",
        json={"gstin": "oops"},
        headers=headers,
    )
    assert resp.status_code == 400
    assert "Invalid GSTIN" in resp.get_json()["error"]


def test_buyer_cannot_set_gstin_on_someone_elses_order(app):
    with app.app_context():
        buyer = _mk_user("b3@ex.com")
        thief = _mk_user("thief@ex.com")
        _, merchant = _mk_merchant()
        addr = _mk_address(buyer)
        o, _, _ = _mk_order_with_stock(buyer, merchant, addr)
        tid = thief.id; oid = o.order_id

    headers = _login_user(app, type("U", (), {"id": tid})())
    client = app.test_client()
    resp = client.post(
        f"/api/orders/{oid}/buyer-gstin",
        json={"gstin": "27ABCDE1234F1Z5"},
        headers=headers,
    )
    assert resp.status_code == 403


def test_gstin_locks_after_invoice_issued(app):
    """Changing GSTIN after an invoice exists would retro-amend GSTR-1.
    Endpoint should treat the second call as a no-op."""
    from models.invoice import Invoice
    with app.app_context():
        buyer = _mk_user("b4@ex.com")
        _, merchant = _mk_merchant()
        addr = _mk_address(buyer)
        o, _, _ = _mk_order_with_stock(buyer, merchant, addr)
        o.buyer_gstin = "27AAAAA0000A1Z5"
        inv = Invoice(
            invoice_number="INV/2026-27/999001", financial_year="2026-27", serial=999001,
            order_id=o.order_id, merchant_id=merchant.id,
            taxable_value=Decimal("100"), total_gst=Decimal("18"), total_amount=Decimal("118"),
            issued_at=datetime.now(timezone.utc),
        )
        db.session.add(inv); db.session.commit()
        bid = buyer.id; oid = o.order_id

    headers = _login_user(app, type("U", (), {"id": bid})())
    client = app.test_client()
    resp = client.post(
        f"/api/orders/{oid}/buyer-gstin",
        json={"gstin": "27BBBBB0000B1Z5"},
        headers=headers,
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["locked"] is True
    # Original value unchanged
    assert body["buyer_gstin"] == "27AAAAA0000A1Z5"


# ---------- cancel-with-reason ----------

def test_merchant_cancel_restores_stock_and_marks_cancelled(app):
    from controllers.merchant.order_controller import MerchantOrderController
    from models.enums import OrderStatusEnum
    from models.product_stock import ProductStock
    with app.app_context():
        buyer = _mk_user("b5@ex.com")
        mu, merchant = _mk_merchant()
        addr = _mk_address(buyer)
        o, p, stock = _mk_order_with_stock(buyer, merchant, addr, qty=3, stock_qty=10)
        before_qty = stock.stock_qty
        assert before_qty == 10

        result = MerchantOrderController.cancel_order(
            user_id=mu.id, order_id=o.order_id,
            reason="Supplier delay; OOS",
        )
        assert result["order_status"] == OrderStatusEnum.CANCELLED_BY_MERCHANT.value
        assert result["stock_lines_restored"] == 1

        after = ProductStock.query.filter_by(product_id=p.product_id).first()
        assert after.stock_qty == 13  # 10 + qty=3 restored


def test_merchant_cancel_rejects_empty_reason(app):
    from controllers.merchant.order_controller import MerchantOrderController
    with app.app_context():
        buyer = _mk_user("b6@ex.com")
        mu, merchant = _mk_merchant()
        addr = _mk_address(buyer)
        o, _, _ = _mk_order_with_stock(buyer, merchant, addr)
        with pytest.raises(ValueError, match="reason"):
            MerchantOrderController.cancel_order(mu.id, o.order_id, "")


def test_merchant_cannot_cancel_delivered_order(app):
    from controllers.merchant.order_controller import MerchantOrderController
    from models.enums import OrderStatusEnum
    with app.app_context():
        buyer = _mk_user("b7@ex.com")
        mu, merchant = _mk_merchant()
        addr = _mk_address(buyer)
        o, _, _ = _mk_order_with_stock(
            buyer, merchant, addr, status=OrderStatusEnum.DELIVERED,
        )
        with pytest.raises(ValueError):
            MerchantOrderController.cancel_order(mu.id, o.order_id, "too late")


# ---------- GSTR-1 integration ----------

def test_gstr1_puts_order_with_buyer_gstin_into_b2b(app):
    """When buyer GSTIN is present, the invoice should appear in the b2b
    block of GSTR-1 instead of b2cs/b2cl."""
    from datetime import datetime, timezone
    from models.invoice import Invoice
    from services.gstr1_service import build_gstr1_for_merchant
    with app.app_context():
        buyer = _mk_user("b8@ex.com")
        _, merchant = _mk_merchant()
        addr = _mk_address(buyer)
        o, _, _ = _mk_order_with_stock(buyer, merchant, addr)
        o.buyer_gstin = "27AAAAA0000A1Z5"
        inv = Invoice(
            invoice_number="INV/2026-27/900001", financial_year="2026-27", serial=900001,
            order_id=o.order_id, merchant_id=merchant.id,
            taxable_value=Decimal("100"), total_gst=Decimal("18"), total_amount=Decimal("118"),
            issued_at=datetime(2026, 11, 15, tzinfo=timezone.utc),
        )
        db.session.add(inv); db.session.commit()

        r = build_gstr1_for_merchant(merchant.id, "2026-11")
        assert len(r["b2b"]) == 1
        assert r["b2b"][0]["ctin"] == "27AAAAA0000A1Z5"
        assert len(r["b2b"][0]["inv"]) == 1
        # And NOT in B2CS
        assert len(r["b2cs"]) == 0
