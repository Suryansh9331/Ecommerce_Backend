# models/order.py
import uuid
from datetime import datetime, timezone
from common.database import db, BaseModel
from models.enums import OrderStatusEnum, PaymentMethodEnum, PaymentStatusEnum, OrderItemStatusEnum # Your enums
from decimal import Decimal, ROUND_HALF_UP
import json


def generate_order_id_string():
    now = datetime.now(timezone.utc)
    return f"ORD-{now.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"

class Order(BaseModel):
    __tablename__ = 'orders'

    order_id = db.Column(db.String(50), primary_key=True, default=generate_order_id_string)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    
    order_status = db.Column(db.Enum(OrderStatusEnum), nullable=False, default=OrderStatusEnum.PENDING_PAYMENT, index=True)
    order_date = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    
    subtotal_amount = db.Column(db.Numeric(12, 2), nullable=False)
    discount_amount = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0.00'), server_default='0.00')
    tax_amount = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0.00'), server_default='0.00')
    shipping_amount = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0.00'), server_default='0.00')
    total_amount = db.Column(db.Numeric(12, 2), nullable=False)
    # Which promotion produced discount_amount. Nothing recorded this before, so
    # "what did that campaign actually cost us" was unanswerable from the orders
    # table. promo_code is a snapshot, so a deleted promotion still reports.
    promotion_id = db.Column(db.Integer, nullable=True, index=True)
    promo_code = db.Column(db.String(50), nullable=True)
    # INR is the base/book currency. This defaulted to "USD" while every stored amount
    # was rupees, so historical rows carry a meaningless label (see the backfill script).
    currency = db.Column(db.String(3), nullable=False, default="INR")

    # --- Presentment (Phase 7) snapshot. Frozen at payment for orders charged in a
    # non-book currency (e.g. USD). The amounts above stay INR (I1); these record what
    # the customer was actually charged and at which frozen FX rate (I2/I3/I4). All
    # nullable with NO default — INR orders and every historical row leave them empty
    # (docs Landmine #1). ---
    presentment_currency = db.Column(db.String(3), nullable=True)
    presentment_subtotal_amount = db.Column(db.Numeric(12, 2), nullable=True)
    presentment_discount_amount = db.Column(db.Numeric(12, 2), nullable=True)
    presentment_tax_amount = db.Column(db.Numeric(12, 2), nullable=True)
    presentment_shipping_amount = db.Column(db.Numeric(12, 2), nullable=True)
    presentment_total_amount = db.Column(db.Numeric(12, 2), nullable=True)
    presentment_total_minor = db.Column(db.BigInteger, nullable=True)
    # References fx_rates.fx_rate_id (append-only). Plain id, not a DB FK — see quote.
    fx_rate_id = db.Column(db.Integer, nullable=True)

    payment_method = db.Column(db.Enum(PaymentMethodEnum), nullable=True)
    payment_status = db.Column(db.Enum(PaymentStatusEnum), nullable=False, default=PaymentStatusEnum.PENDING, index=True)
    payment_gateway_transaction_id = db.Column(db.String(255), nullable=True, index=True, unique=True)
    payment_gateway_name = db.Column(db.String(50), nullable=True)
    # Razorpay specific references to reconcile external and internal orders
    razorpay_order_id = db.Column(db.String(100), nullable=True, index=True)
    razorpay_payment_id = db.Column(db.String(100), nullable=True, index=True)

    shipping_address_id = db.Column(db.Integer, db.ForeignKey('user_addresses.address_id', ondelete='SET NULL'), nullable=True)
    billing_address_id = db.Column(db.Integer, db.ForeignKey('user_addresses.address_id', ondelete='SET NULL'), nullable=True)
    
    shipping_method_name = db.Column(db.String(100), nullable=True)
    customer_notes = db.Column(db.Text, nullable=True)
    internal_notes = db.Column(db.Text, nullable=True)

    # Phase 2 Sprint 2 — merchant fulfillment lifecycle milestones.
    # `accepted_at` is set when the merchant clicks "Accept Order" (starts SLA timer).
    # `rts_marked_at` is set when "Mark Ready to Ship" is clicked (stops SLA timer,
    # triggers Shiprocket label + invoice-number allocation).
    # `sla_breached` is flipped to True by a daily scheduler when accepted_at
    # was more than 48h ago and rts_marked_at is still NULL.
    accepted_at = db.Column(db.DateTime, nullable=True)
    rts_marked_at = db.Column(db.DateTime, nullable=True)
    sla_breached = db.Column(db.Boolean, nullable=False, default=False, server_default='0')

    # E-way bill number — mandatory for inter-state shipments > Rs 50,000.
    # Merchants generate it manually on ewaybillgst.gov.in (Phase 2 defers paid
    # EWB API). We just store the number and print it on the invoice.
    eway_bill_number = db.Column(db.String(32), nullable=True)

    # Set by the shipment-status hook on first DELIVERED transition after we
    # successfully email the customer their tax invoice PDF. Idempotent —
    # prevents duplicate emails on sync retries. Phase 2 Sprint 4.
    invoice_emailed_at = db.Column(db.DateTime, nullable=True)

    # Buyer GSTIN for B2B orders (Phase 2 Sprint 6). When set, the invoice
    # for this order is reported as B2B in GSTR-1 instead of B2C, which
    # lets the buyer claim input tax credit. Validated at capture time
    # via common.gstin_validator — same regex our merchant onboarding uses.
    buyer_gstin = db.Column(db.String(15), nullable=True, index=True)


    user = db.relationship('User',back_populates='orders')
    
    items = db.relationship('OrderItem', back_populates='order', cascade='all, delete-orphan', lazy='joined', order_by='OrderItem.order_item_id')
    status_history = db.relationship('OrderStatusHistory', back_populates='order', cascade='all, delete-orphan', lazy='dynamic', order_by='OrderStatusHistory.changed_at.desc()')
    shipments = db.relationship('Shipment', back_populates='order', cascade='all, delete-orphan', lazy='dynamic')
    
    shipping_address_obj = db.relationship('UserAddress', foreign_keys=[shipping_address_id], lazy='joined')
    billing_address_obj = db.relationship('UserAddress', foreign_keys=[billing_address_id], lazy='joined')

    def __repr__(self):
        return f"<Order id={self.order_id} user_id={self.user_id} status='{self.order_status.value}'>"

    def serialize(self, include_items=True, include_history=False, include_shipments=False):
        data = {
            "order_id": self.order_id,
            "user_id": self.user_id,
            "order_status": self.order_status.value,
            "order_date": self.order_date.isoformat() if self.order_date else None,
            "subtotal_amount": str(self.subtotal_amount),
            "discount_amount": str(self.discount_amount),
            "tax_amount": str(self.tax_amount),
            "shipping_amount": str(self.shipping_amount),
            "total_amount": str(self.total_amount),
            "currency": self.currency,
            # Presentment snapshot — null for INR orders. What the customer was charged.
            "presentment_currency": self.presentment_currency,
            "presentment_total_amount": str(self.presentment_total_amount) if self.presentment_total_amount is not None else None,
            "presentment_subtotal_amount": str(self.presentment_subtotal_amount) if self.presentment_subtotal_amount is not None else None,
            "presentment_discount_amount": str(self.presentment_discount_amount) if self.presentment_discount_amount is not None else None,
            "presentment_tax_amount": str(self.presentment_tax_amount) if self.presentment_tax_amount is not None else None,
            "presentment_shipping_amount": str(self.presentment_shipping_amount) if self.presentment_shipping_amount is not None else None,
            "fx_rate_id": self.fx_rate_id,
            "payment_method": self.payment_method.value if self.payment_method else None,
            "payment_status": self.payment_status.value if self.payment_status else None,
            "payment_gateway_transaction_id": self.payment_gateway_transaction_id,
            "razorpay_order_id": self.razorpay_order_id,
            "razorpay_payment_id": self.razorpay_payment_id,
            "shipping_address_id": self.shipping_address_id,
            "billing_address_id": self.billing_address_id,
            "shipping_method_name": self.shipping_method_name,
            "customer_notes": self.customer_notes,
            "accepted_at": self.accepted_at.isoformat() if self.accepted_at else None,
            "rts_marked_at": self.rts_marked_at.isoformat() if self.rts_marked_at else None,
            "sla_breached": bool(self.sla_breached),
            "eway_bill_number": self.eway_bill_number,
            "invoice_emailed_at": self.invoice_emailed_at.isoformat() if self.invoice_emailed_at else None,
            "buyer_gstin": self.buyer_gstin,
            "created_at": self.created_at.isoformat() if hasattr(self, 'created_at') and self.created_at else None,
            "updated_at": self.updated_at.isoformat() if hasattr(self, 'updated_at') and self.updated_at else None,
            "shipping_address_details": self.shipping_address_obj.serialize() if self.shipping_address_obj else None,
            "billing_address_details": self.billing_address_obj.serialize() if self.billing_address_obj else None,
        }
        
        if include_items: data["items"] = [item.serialize() for item in (self.items if self.items is not None else [])]
        if include_history: data["status_history"] = [hist.serialize() for hist in self.status_history.all()] 
        if include_shipments: data["shipments"] = [ship.serialize() for ship in self.shipments.all()] 
        return data

class OrderItem(BaseModel): 
    __tablename__ = 'order_items'

    order_item_id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.String(50), db.ForeignKey('orders.order_id', ondelete='CASCADE'), nullable=False, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey('products.product_id', ondelete='SET NULL'), nullable=True)
    merchant_id = db.Column(db.Integer, db.ForeignKey('merchant_profiles.id', ondelete='SET NULL'), nullable=True, index=True)

    product_name_at_purchase = db.Column(db.String(255), nullable=False)
    sku_at_purchase = db.Column(db.String(100), nullable=True) 

    quantity = db.Column(db.Integer, nullable=False)
    final_base_price_for_gst_calc = db.Column(db.Numeric(10, 2), nullable=False) 
    
    gst_rate_applied_at_purchase = db.Column(db.Numeric(5,2), nullable=True)
    gst_amount_per_unit = db.Column(db.Numeric(12, 2), nullable=True) # GST amount for a single unit


    # Final price for one unit, inclusive of its GST (final_base_price_for_gst_calc + gst_amount_per_unit)
    unit_price_inclusive_gst = db.Column(db.Numeric(10, 2), nullable=False)

    # NEW: Store selected attributes as JSON
    selected_attributes = db.Column(db.Text, nullable=True)  # JSON string of selected attributes

    item_status = db.Column(db.Enum(OrderItemStatusEnum), nullable=False, default=OrderItemStatusEnum.PENDING_FULFILLMENT)
    # created_at, updated_at from BaseModel


    # Total for this line item (quantity * unit_price_inclusive_gst)
    line_item_total_inclusive_gst = db.Column(db.Numeric(12, 2), nullable=False)

    # Original GST-inclusive price listed by merchant for this product (standard or special) before cart discounts. For reference.
    original_listed_inclusive_price_per_unit = db.Column(db.Numeric(10,2), nullable=True)
    # Amount of discount applied to this item from cart-level promotions, calculated on a per-unit pre-GST basis.
    discount_amount_per_unit_applied = db.Column(db.Numeric(10,2), default=Decimal("0.00"))

    
    order = db.relationship('Order', back_populates='items')
    product = db.relationship('Product', lazy='select') # Changed to select for potentially better perf than joined in all OrderItem queries
    merchant = db.relationship('MerchantProfile', lazy='select')

    def get_selected_attributes(self):
        """Get selected attributes as a dictionary"""
        if self.selected_attributes:
            try:
                return json.loads(self.selected_attributes)
            except json.JSONDecodeError:
                return {}
        return {}

    def serialize(self):
        total_gst_for_line_item = (self.gst_amount_per_unit or Decimal(0)) * self.quantity
        
        # Get product image
        product_image = None
        if self.product and hasattr(self.product, 'media') and self.product.media:
            # Find the first image media, ordered by sort_order
            from models.enums import MediaType
            image_media = sorted([m for m in self.product.media if m.type == MediaType.IMAGE], key=lambda m: m.sort_order)
            if image_media:
                product_image = image_media[0].url
        
        return {
            "order_item_id": self.order_item_id,
            "order_id": self.order_id,
            "product_id": self.product_id,
            "merchant_id": self.merchant_id,
            "product_name_at_purchase": self.product_name_at_purchase,
            "sku_at_purchase": self.sku_at_purchase,
            "quantity": self.quantity,

            # Internal GST calculation fields
            "final_base_price_for_gst_calc_unit": str(self.final_base_price_for_gst_calc), # Pre-GST, post-discount unit price
            "gst_rate_applied_at_purchase": str(self.gst_rate_applied_at_purchase) if self.gst_rate_applied_at_purchase is not None else None,
            "gst_amount_per_unit": str(self.gst_amount_per_unit) if self.gst_amount_per_unit is not None else None,
            "total_gst_for_line_item": str(total_gst_for_line_item.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)),

            "unit_price_inclusive_gst": str(self.unit_price_inclusive_gst), # What customer effectively pays per unit after all
            "line_item_total_inclusive_gst": str(self.line_item_total_inclusive_gst), # Total for this line
            
            "original_listed_inclusive_price_per_unit": str(self.original_listed_inclusive_price_per_unit) if self.original_listed_inclusive_price_per_unit is not None else None,
            "discount_amount_per_unit_applied": str(self.discount_amount_per_unit_applied),
            
            # Frontend compatibility field names
            "unit_price_at_purchase": str(self.unit_price_inclusive_gst),
            "item_subtotal_amount": str(self.line_item_total_inclusive_gst),
            "final_price_for_item": str(self.line_item_total_inclusive_gst),
            "selected_attributes": self.get_selected_attributes(),
            "product_image": product_image,  # Add product image

            "item_status": self.item_status.value,
            "created_at": self.created_at.isoformat() if hasattr(self, 'created_at') and self.created_at else None,
            "updated_at": self.updated_at.isoformat() if hasattr(self, 'updated_at') and self.updated_at else None,
        }

class OrderStatusHistory(BaseModel): 
    __tablename__ = 'order_status_history'

    history_id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.String(50), db.ForeignKey('orders.order_id', ondelete='CASCADE'), nullable=False, index=True)
    status = db.Column(db.Enum(OrderStatusEnum), nullable=False)
    changed_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    changed_by_user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    

    order = db.relationship('Order', back_populates='status_history')
    changed_by_user = db.relationship('User', lazy='joined') 

    def __repr__(self):
        return f"<OrderStatusHistory order_id={self.order_id} status='{self.status.value}'>"

    def serialize(self):
        return {
            "history_id": self.history_id,
            "order_id": self.order_id,
            "status": self.status.value,
            "changed_at": self.changed_at.isoformat() if self.changed_at else None,
            "changed_by_user_id": self.changed_by_user_id,
            "user_email": self.changed_by_user.email if self.changed_by_user else None, 
            "notes": self.notes,
        }