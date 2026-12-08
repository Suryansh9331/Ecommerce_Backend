"""
Merchant return approval workflow.

State machine (defined in order_status_transitions.py):
    RETURN_REQUESTED -> RETURN_APPROVED | RETURN_REJECTED
    RETURN_APPROVED  -> RETURN_RECEIVED | RETURN_REJECTED  (QC-fail)
    RETURN_RECEIVED  -> RETURN_COMPLETED | REFUND_PROCESSING

This controller provides the merchant-facing actions on that graph. The
buyer-facing "request return" is in a separate route (customer-side).

Side effects:
  * APPROVE triggers Shiprocket reverse pickup (Sprint 0 endpoint).
  * COMPLETE (or REFUND_PROCESSING) raises an AdminAlert so ops knows a
    refund is pending — we don't auto-trigger Razorpay refunds (deferred).
"""
import logging
from datetime import datetime, timezone
from typing import Optional

from auth.models.models import MerchantProfile
from common.database import db
from models.enums import OrderStatusEnum
from models.order import Order, OrderItem, OrderStatusHistory
from services.order_status_transitions import (
    IllegalStatusTransition,
    validate_transition,
)

logger = logging.getLogger(__name__)


class MerchantReturnController:
    # ---------- helpers (mirror MerchantOrderController) ----------
    @staticmethod
    def _resolve_merchant(user_id: int) -> MerchantProfile:
        merchant = MerchantProfile.query.filter_by(user_id=user_id).first()
        if not merchant:
            raise ValueError(f"No merchant profile for user {user_id}")
        return merchant

    @staticmethod
    def _load_order(order_id: str, merchant_id: int) -> Order:
        order = (
            Order.query.join(OrderItem)
            .filter(Order.order_id == order_id, OrderItem.merchant_id == merchant_id)
            .first()
        )
        if not order:
            raise ValueError(f"Order {order_id} not found for this merchant")
        return order

    @staticmethod
    def _append_history(order: Order, new_status: OrderStatusEnum, user_id: int, note: str):
        db.session.add(OrderStatusHistory(
            order_id=order.order_id,
            status=new_status,
            changed_by_user_id=user_id,
            notes=note,
        ))

    @staticmethod
    def _transition(order: Order, to_status: OrderStatusEnum, user_id: int, note: str):
        try:
            validate_transition(order.order_status, to_status)
        except IllegalStatusTransition as e:
            raise ValueError(str(e))
        previous = order.order_status
        order.order_status = to_status
        MerchantReturnController._append_history(
            order, to_status, user_id, f"{note} (was {previous.value})"
        )

    # ---------- buyer action ----------

    @staticmethod
    def request_return(user_id: int, order_id: str, reason: str) -> dict:
        """Buyer-side: request a return. The order status flips to
        RETURN_REQUESTED; merchant approves/rejects next."""
        if not reason or not reason.strip():
            raise ValueError("Return reason is required")
        order = Order.query.filter_by(order_id=order_id).first()
        if not order:
            raise ValueError(f"Order {order_id} not found")
        # Ownership — the requesting user must own the order.
        if order.user_id is None or int(order.user_id) != int(user_id):
            raise ValueError("Not allowed")
        try:
            validate_transition(order.order_status, OrderStatusEnum.RETURN_REQUESTED)
        except IllegalStatusTransition as e:
            raise ValueError(str(e))

        previous = order.order_status
        order.order_status = OrderStatusEnum.RETURN_REQUESTED
        db.session.add(OrderStatusHistory(
            order_id=order.order_id,
            status=OrderStatusEnum.RETURN_REQUESTED,
            changed_by_user_id=user_id,
            notes=f"Buyer requested return: {reason.strip()[:255]} (was {previous.value})",
        ))
        db.session.commit()
        return {
            "order_id": order.order_id,
            "order_status": order.order_status.value,
            "reason": reason.strip(),
        }

    # ---------- merchant actions ----------

    @staticmethod
    def approve_return(user_id: int, order_id: str, *, trigger_pickup: bool = True) -> dict:
        """Merchant approves the return request.

        If `trigger_pickup=True`, we also call Shiprocket's reverse-pickup
        endpoint via the existing Sprint 0 controller. Pickup failure is
        logged but doesn't roll back the approval — admin can retry.
        """
        merchant = MerchantReturnController._resolve_merchant(user_id)
        order = MerchantReturnController._load_order(order_id, merchant.id)

        MerchantReturnController._transition(
            order, OrderStatusEnum.RETURN_APPROVED, user_id,
            "Merchant approved return"
        )
        db.session.commit()

        pickup_result = None
        if trigger_pickup:
            try:
                from controllers.shiprocket_controller import ShipRocketController
                from models.shipment import Shipment

                orig = (
                    Shipment.query.filter_by(order_id=order.order_id, merchant_id=merchant.id)
                    .order_by(Shipment.shipment_id.desc()).first()
                )
                if orig and orig.shiprocket_shipment_id:
                    sr = ShipRocketController()
                    pickup_result = sr.create_return_order({
                        "order_id": f"RET-{order.order_id}",
                        "order_date": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
                        "channel_id": "",
                        "pickup_customer_name": (
                            order.shipping_address_obj.contact_name
                            if order.shipping_address_obj else ""
                        ),
                        "pickup_address": (
                            order.shipping_address_obj.address_line1
                            if order.shipping_address_obj else ""
                        ),
                        "pickup_city": (
                            order.shipping_address_obj.city
                            if order.shipping_address_obj else ""
                        ),
                        "pickup_state": (
                            order.shipping_address_obj.state_province
                            if order.shipping_address_obj else ""
                        ),
                        "pickup_country": "India",
                        "pickup_pincode": (
                            order.shipping_address_obj.postal_code
                            if order.shipping_address_obj else ""
                        ),
                        "pickup_email": "",
                        "pickup_phone": (
                            order.shipping_address_obj.contact_phone
                            if order.shipping_address_obj else ""
                        ),
                        "shipping_customer_name": merchant.business_name,
                        "shipping_address": merchant.business_address,
                        "shipping_city": merchant.city,
                        "shipping_state": merchant.state_province,
                        "shipping_country": "India",
                        "shipping_pincode": merchant.postal_code,
                        "shipping_phone": merchant.business_phone,
                        "order_items": [],
                        "payment_method": "Prepaid",
                        "sub_total": float(order.total_amount or 0),
                        "length": 10, "breadth": 10, "height": 10, "weight": 0.5,
                    })
                    if isinstance(pickup_result, dict):
                        awb = pickup_result.get("awb_code") or pickup_result.get("awb")
                        if awb:
                            orig.reverse_awb_code = str(awb)
                            db.session.commit()
            except Exception as e:
                logger.warning(
                    "Reverse pickup failed for order %s: %s", order_id, e
                )
                pickup_result = {"success": False, "error": str(e)}

        return {
            "order_id": order.order_id,
            "order_status": order.order_status.value,
            "reverse_pickup": pickup_result,
        }

    @staticmethod
    def reject_return(user_id: int, order_id: str, reason: str) -> dict:
        if not reason or not reason.strip():
            raise ValueError("Rejection reason is required")
        merchant = MerchantReturnController._resolve_merchant(user_id)
        order = MerchantReturnController._load_order(order_id, merchant.id)

        MerchantReturnController._transition(
            order, OrderStatusEnum.RETURN_REJECTED, user_id,
            f"Merchant rejected return: {reason.strip()[:255]}"
        )
        db.session.commit()
        return {
            "order_id": order.order_id,
            "order_status": order.order_status.value,
            "reason": reason.strip(),
        }

    @staticmethod
    def mark_received(user_id: int, order_id: str, notes: Optional[str] = None) -> dict:
        """Merchant confirms physical receipt of the returned item."""
        merchant = MerchantReturnController._resolve_merchant(user_id)
        order = MerchantReturnController._load_order(order_id, merchant.id)
        MerchantReturnController._transition(
            order, OrderStatusEnum.RETURN_RECEIVED, user_id,
            f"Return received at warehouse{' — ' + notes.strip() if notes else ''}"
        )
        db.session.commit()
        return {
            "order_id": order.order_id,
            "order_status": order.order_status.value,
        }

    @staticmethod
    def complete_return(user_id: int, order_id: str, *, refund_initiated: bool = True) -> dict:
        """Close out the return.

        If `refund_initiated=True`, we flip the order to REFUND_PROCESSING
        (admin runs the Razorpay refund manually) and raise an AdminAlert.
        Else, we flip to RETURN_COMPLETED (e.g. product replacement, no
        money movement).
        """
        merchant = MerchantReturnController._resolve_merchant(user_id)
        order = MerchantReturnController._load_order(order_id, merchant.id)

        target = (
            OrderStatusEnum.REFUND_PROCESSING if refund_initiated
            else OrderStatusEnum.RETURN_COMPLETED
        )
        MerchantReturnController._transition(
            order, target, user_id,
            "Return completed — refund queued" if refund_initiated else "Return completed (no refund)"
        )
        db.session.commit()

        if refund_initiated:
            # Nudge ops: we don't auto-dispatch Razorpay refunds in this phase.
            try:
                from services.admin_alert_service import raise_alert
                raise_alert(
                    alert_type="refund_pending",
                    severity="warning",
                    subject=f"Refund pending for order {order.order_id}",
                    message=(
                        f"Order {order.order_id} returned by buyer; merchant "
                        f"completed the return. Issue the Razorpay refund of "
                        f"Rs {order.total_amount} and mark order REFUNDED."
                    ),
                    related_entity_type="order",
                    related_entity_id=order.order_id,
                )
            except Exception as e:
                logger.warning("raise_alert failed for refund_pending: %s", e)

        return {
            "order_id": order.order_id,
            "order_status": order.order_status.value,
            "refund_queued": refund_initiated,
        }

    @staticmethod
    def list_returns(user_id: int, page: int = 1, per_page: int = 50) -> dict:
        """All orders in a return-adjacent state for this merchant."""
        merchant = MerchantReturnController._resolve_merchant(user_id)
        return_statuses = [
            OrderStatusEnum.RETURN_REQUESTED,
            OrderStatusEnum.RETURN_APPROVED,
            OrderStatusEnum.RETURN_RECEIVED,
            OrderStatusEnum.RETURN_COMPLETED,
            OrderStatusEnum.RETURN_REJECTED,
            OrderStatusEnum.REFUND_REQUESTED,
            OrderStatusEnum.REFUND_PROCESSING,
            OrderStatusEnum.REFUNDED,
            OrderStatusEnum.PARTIALLY_REFUNDED,
        ]
        q = (
            Order.query.join(OrderItem)
            .filter(OrderItem.merchant_id == merchant.id)
            .filter(Order.order_status.in_(return_statuses))
            .distinct()
            .order_by(Order.updated_at.desc())
        )
        total = q.count()
        rows = q.offset((page - 1) * per_page).limit(per_page).all()
        return {
            "returns": [
                {
                    **o.serialize(include_items=False, include_history=True),
                    "items": [i.serialize() for i in o.items if i.merchant_id == merchant.id],
                }
                for o in rows
            ],
            "pagination": {
                "page": page, "per_page": per_page, "total": total,
                "total_pages": (total + per_page - 1) // per_page,
            },
        }
