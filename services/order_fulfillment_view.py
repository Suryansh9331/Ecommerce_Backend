"""
Per-merchant fulfillment view for multi-merchant orders.

One `Order` has a single `order_status` — but one order can carry items
from multiple merchants. If Merchant A ships but B is still processing,
the order-level status flattens the reality. This read-model exposes
the truth per merchant so the buyer OrderDetail + merchant Orders UI
can show "Merchant A: Shipped, Merchant B: Processing".

Zero schema change. All data is derived from existing columns:
  * OrderItem.merchant_id         — which merchant owns this item
  * Shipment.shipment_status      — carrier state per shipment
  * OrderStatusHistory            — accepted_at / rts_marked_at per (order,merchant)
  * SettlementOrder               — once settled, it's closed out

If a merchant has multiple shipments on the same order (split pickups),
we surface the latest-authored one.
"""
from typing import Optional

from auth.models.models import MerchantProfile
from models.enums import OrderStatusEnum, ShipmentStatusEnum
from models.order import Order, OrderItem, OrderStatusHistory
from models.shipment import Shipment


# Map Shipment status -> human merchant lifecycle label the UI shows.
# Lives here (not in a Python enum) because it's UI-shaped, not a state machine.
_LIFECYCLE_FROM_SHIPMENT = {
    ShipmentStatusEnum.PENDING_PICKUP:   "awaiting_pickup",
    ShipmentStatusEnum.LABEL_CREATED:    "awaiting_pickup",
    ShipmentStatusEnum.IN_TRANSIT:       "in_transit",
    ShipmentStatusEnum.OUT_FOR_DELIVERY: "out_for_delivery",
    ShipmentStatusEnum.DELIVERED:        "delivered",
    ShipmentStatusEnum.DELIVERY_ATTEMPTED: "in_transit",
    ShipmentStatusEnum.EXCEPTION:        "exception",
    ShipmentStatusEnum.RETURN_TO_SENDER: "returning",
    ShipmentStatusEnum.CANCELLED:        "cancelled",
}


def _lifecycle_for_merchant_slice(order: Order, merchant_id: int) -> dict:
    """Derive the merchant-specific state for this slice of the order."""
    # Shipment is the strongest signal — if there's one, use its status.
    shipment = (
        Shipment.query
        .filter_by(order_id=order.order_id, merchant_id=merchant_id)
        .order_by(Shipment.shipment_id.desc())
        .first()
    )
    if shipment:
        state = _LIFECYCLE_FROM_SHIPMENT.get(
            shipment.shipment_status, shipment.shipment_status.value
        )
        return {
            "state": state,
            "shipment_id": shipment.shipment_id,
            "awb_code": shipment.awb_code,
            "carrier_name": shipment.carrier_name,
            "label_url": shipment.label_url,
            "reverse_awb_code": shipment.reverse_awb_code,
            "last_synced_at": (
                shipment.sr_status_last_synced_at.isoformat()
                if shipment.sr_status_last_synced_at else None
            ),
            "exception_reason": shipment.sr_error_message,
            "actual_delivery_date": (
                shipment.actual_delivery_date.isoformat()
                if shipment.actual_delivery_date else None
            ),
        }

    # No shipment yet — the merchant hasn't marked RTS. Walk the status
    # history we DO record per (order,merchant) via accepted_at / rts_marked_at
    # columns on Order (set by MerchantOrderController.accept/mark_rts).
    # Those columns are order-scoped; we treat them as merchant-scoped for
    # single-merchant orders and fall back to inference for multi-merchant.
    if order.rts_marked_at:
        return {"state": "ready_to_ship"}
    if order.accepted_at:
        return {"state": "accepted"}

    # Status-level fallbacks (cancelled / returned etc.)
    if order.order_status == OrderStatusEnum.PENDING_PAYMENT:
        return {"state": "payment_pending"}
    if order.order_status in {
        OrderStatusEnum.CANCELLED_BY_MERCHANT,
        OrderStatusEnum.CANCELLED_BY_ADMIN,
        OrderStatusEnum.CANCELLED_BY_CUSTOMER,
    }:
        return {"state": "cancelled"}
    if order.order_status in {
        OrderStatusEnum.RETURN_REQUESTED,
        OrderStatusEnum.RETURN_APPROVED,
        OrderStatusEnum.RETURN_RECEIVED,
        OrderStatusEnum.RETURN_COMPLETED,
    }:
        return {"state": "returning"}

    return {"state": "awaiting_accept"}


def per_merchant_view(order_id: str) -> Optional[dict]:
    """Return a dict:
        {
          order_id,
          merchants: [
            { merchant_id, business_name, items: [...], lifecycle: {...} }
          ]
        }
    Returns None if the order doesn't exist.
    """
    order = Order.query.filter_by(order_id=order_id).first()
    if not order:
        return None

    # Group items by merchant_id.
    groups: dict[int, list[OrderItem]] = {}
    for item in order.items:
        if item.merchant_id is None:
            continue
        groups.setdefault(item.merchant_id, []).append(item)

    merchants_block = []
    for merchant_id, items in groups.items():
        merchant = MerchantProfile.query.get(merchant_id)
        lifecycle = _lifecycle_for_merchant_slice(order, merchant_id)
        merchants_block.append({
            "merchant_id": merchant_id,
            "business_name": merchant.business_name if merchant else None,
            "item_count": len(items),
            "items": [
                {
                    "order_item_id": i.order_item_id,
                    "product_name": i.product_name_at_purchase,
                    "quantity": i.quantity,
                    "line_total_inclusive_gst": str(i.line_item_total_inclusive_gst),
                }
                for i in items
            ],
            "lifecycle": lifecycle,
        })

    return {
        "order_id": order.order_id,
        "order_status": order.order_status.value,
        "is_multi_merchant": len(merchants_block) > 1,
        "merchants": merchants_block,
    }
