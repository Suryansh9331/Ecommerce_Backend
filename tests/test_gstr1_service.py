"""Tests for the GSTR-1 export shape.

These focus on the structural correctness: B2B vs B2C routing, rate-wise
splits, intra-vs-inter-state CGST/SGST vs IGST, B2CL threshold. The CA
will reject a malformed JSON at upload time; these tests are the guard.
"""
from datetime import date, datetime, timezone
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

def _mk_user(email, state="Maharashtra", gstin=None):
    from auth.models.models import User, UserRole
    u = User(email=email, first_name="X", last_name="Y",
             role=UserRole.USER, is_email_verified=True)
    u.set_password("StrongPass123")
    db.session.add(u); db.session.flush()
    return u


def _mk_merchant(gstin="27ABCDE1234F1Z5", state="Maharashtra"):
    from auth.models.models import User, UserRole, MerchantProfile
    u = User(email=f"m_{gstin}@ex.com", first_name="M", last_name="M",
             role=UserRole.MERCHANT, is_email_verified=True)
    u.set_password("StrongPass123")
    db.session.add(u); db.session.flush()
    m = MerchantProfile(
        user_id=u.id, business_name=f"Store-{gstin[-2:]}",
        business_email=f"biz_{gstin}@ex.com", business_phone="+919999999999",
        business_address="1 Rd", country_code="IN", state_province=state,
        city="X", postal_code="400001", gstin=gstin,
    )
    db.session.add(m); db.session.flush()
    return m


def _mk_address(user, state="Maharashtra"):
    from models.user_address import UserAddress
    from models.enums import AddressTypeEnum
    a = UserAddress(
        user_id=user.id, contact_name="C", contact_phone="+9199",
        address_line1="r", city="C", state_province=state,
        postal_code="400001", country_code="IN",
        address_type=AddressTypeEnum.SHIPPING,
    )
    db.session.add(a); db.session.flush()
    return a


_SERIAL_COUNTER = [1000]  # mutable so the closure increments it

def _next_serial():
    _SERIAL_COUNTER[0] += 1
    return _SERIAL_COUNTER[0]


def _mk_order_with_invoice(buyer, merchant, addr, *, gross=Decimal("1180.00"),
                           gst_rate=Decimal("18.00"), issued=None):
    """Make a DELIVERED order + corresponding Invoice row."""
    from models.order import Order, OrderItem
    from models.enums import OrderStatusEnum, PaymentStatusEnum, PaymentMethodEnum
    from models.invoice import Invoice
    gst_amt = (gross * gst_rate / (Decimal("100") + gst_rate)).quantize(Decimal("0.01"))
    o = Order(
        user_id=buyer.id,
        order_status=OrderStatusEnum.DELIVERED,
        subtotal_amount=gross - gst_amt, discount_amount=Decimal("0.00"),
        tax_amount=gst_amt, shipping_amount=Decimal("0.00"),
        total_amount=gross, currency="INR",
        payment_method=PaymentMethodEnum.CREDIT_CARD,
        payment_status=PaymentStatusEnum.SUCCESSFUL,
        shipping_address_id=addr.address_id,
        billing_address_id=addr.address_id,
    )
    db.session.add(o); db.session.flush()
    item = OrderItem(
        order_id=o.order_id, product_id=None, merchant_id=merchant.id,
        product_name_at_purchase="Widget", sku_at_purchase="W",
        quantity=1,
        final_base_price_for_gst_calc=o.subtotal_amount,
        gst_rate_applied_at_purchase=gst_rate,
        gst_amount_per_unit=gst_amt,
        unit_price_inclusive_gst=gross,
        line_item_total_inclusive_gst=gross,
    )
    db.session.add(item)
    serial = _next_serial()
    inv = Invoice(
        invoice_number=f"INV/2026-27/{serial:06d}",
        financial_year="2026-27", serial=serial,
        order_id=o.order_id, merchant_id=merchant.id,
        taxable_value=o.subtotal_amount, total_gst=o.tax_amount,
        total_amount=o.total_amount,
        issued_at=issued or datetime(2026, 11, 15, tzinfo=timezone.utc),
    )
    db.session.add(inv)
    db.session.commit()
    return o, inv


# ---------- tests ----------

def test_requires_merchant_with_gstin(app):
    from services.gstr1_service import build_gstr1_for_merchant
    with app.app_context():
        m = _mk_merchant()
        m.gstin = None
        db.session.commit()
        with pytest.raises(ValueError, match="GSTIN"):
            build_gstr1_for_merchant(m.id, "2026-11")


def test_empty_month_returns_well_formed_skeleton(app):
    from services.gstr1_service import build_gstr1_for_merchant
    with app.app_context():
        m = _mk_merchant()
        r = build_gstr1_for_merchant(m.id, "2026-11")
        assert r["gstin"] == m.gstin
        assert r["fp"] == "112026"
        assert r["b2b"] == []
        assert r["b2cl"] == []
        assert r["b2cs"] == []
        assert r["_meta"]["invoice_count"] == 0


def test_intra_state_b2c_splits_to_cgst_sgst(app):
    """Seller in MH, buyer in MH -> intra-state -> CGST+SGST, no IGST."""
    from services.gstr1_service import build_gstr1_for_merchant
    with app.app_context():
        m = _mk_merchant(state="Maharashtra")
        buyer = _mk_user("b1@ex.com")
        addr = _mk_address(buyer, state="Maharashtra")
        _mk_order_with_invoice(buyer, m, addr, gross=Decimal("1180.00"))

        r = build_gstr1_for_merchant(m.id, "2026-11")
        assert len(r["b2cs"]) == 1
        row = r["b2cs"][0]
        assert row["sply_ty"] == "INTRA"
        assert row["pos"] == "27"  # MH
        assert row["rt"] == 18.0
        # 180 tax -> 90 + 90
        assert row["camt"] == 90.0
        assert row["samt"] == 90.0
        assert row["iamt"] == 0.0


def test_inter_state_b2c_puts_full_tax_in_igst(app):
    """Seller MH, buyer KA -> inter-state -> IGST only."""
    from services.gstr1_service import build_gstr1_for_merchant
    with app.app_context():
        m = _mk_merchant(state="Maharashtra")
        buyer = _mk_user("b2@ex.com")
        addr = _mk_address(buyer, state="Karnataka")
        _mk_order_with_invoice(buyer, m, addr, gross=Decimal("1180.00"))

        r = build_gstr1_for_merchant(m.id, "2026-11")
        row = r["b2cs"][0]
        assert row["sply_ty"] == "INTER"
        assert row["pos"] == "29"  # KA
        assert row["iamt"] == 180.0
        assert row["camt"] == 0.0
        assert row["samt"] == 0.0


def test_large_inter_state_invoice_lands_in_b2cl(app):
    """Inter-state B2C ≥ Rs 2.5L must go into B2CL with full line detail."""
    from services.gstr1_service import build_gstr1_for_merchant
    with app.app_context():
        m = _mk_merchant(state="Maharashtra")
        buyer = _mk_user("b3@ex.com")
        addr = _mk_address(buyer, state="Karnataka")
        _mk_order_with_invoice(buyer, m, addr, gross=Decimal("300000.00"))

        r = build_gstr1_for_merchant(m.id, "2026-11")
        assert len(r["b2cs"]) == 0
        assert len(r["b2cl"]) == 1
        pos_bucket = r["b2cl"][0]
        assert pos_bucket["pos"] == "29"
        assert len(pos_bucket["inv"]) == 1
        assert pos_bucket["inv"][0]["val"] == 300000.0


def test_different_rates_produce_separate_rows(app):
    """Two invoices at different GST rates on the same intra-state POS
    should surface as two b2cs rows."""
    from services.gstr1_service import build_gstr1_for_merchant
    with app.app_context():
        m = _mk_merchant(state="Maharashtra")
        buyer = _mk_user("b4@ex.com")
        addr = _mk_address(buyer, state="Maharashtra")
        _mk_order_with_invoice(buyer, m, addr, gross=Decimal("118.00"), gst_rate=Decimal("18.00"))
        _mk_order_with_invoice(buyer, m, addr, gross=Decimal("105.00"), gst_rate=Decimal("5.00"))

        r = build_gstr1_for_merchant(m.id, "2026-11")
        rates = sorted(row["rt"] for row in r["b2cs"])
        assert rates == [5.0, 18.0]


def test_invoices_outside_month_are_excluded(app):
    from services.gstr1_service import build_gstr1_for_merchant
    with app.app_context():
        m = _mk_merchant()
        buyer = _mk_user("b5@ex.com")
        addr = _mk_address(buyer)
        _mk_order_with_invoice(
            buyer, m, addr, gross=Decimal("118.00"),
            issued=datetime(2026, 10, 20, tzinfo=timezone.utc),  # October
        )
        _mk_order_with_invoice(
            buyer, m, addr, gross=Decimal("118.00"),
            issued=datetime(2026, 11, 10, tzinfo=timezone.utc),  # November
        )
        r = build_gstr1_for_merchant(m.id, "2026-11")
        assert r["_meta"]["invoice_count"] == 1
