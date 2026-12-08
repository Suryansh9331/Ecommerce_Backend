"""
Return workflow routes — merchant + buyer surfaces.

Merchant actions mount at /api/merchant-dashboard; buyer actions at /api/orders.
"""
from flask import Blueprint, request, jsonify, current_app
from flask_jwt_extended import get_jwt_identity, jwt_required

from auth.utils import merchant_role_required
from controllers.merchant.return_controller import MerchantReturnController


merchant_return_bp = Blueprint('merchant_return_bp', __name__)
buyer_return_bp = Blueprint('buyer_return_bp', __name__)


# ---------- merchant ----------

@merchant_return_bp.route('/returns', methods=['GET'])
@merchant_role_required
def list_merchant_returns():
    """All orders in a return / refund state for the logged-in merchant.

    Query: ?page=1&per_page=50
    """
    try:
        user_id = get_jwt_identity()
        page = request.args.get('page', 1, type=int)
        per_page = min(request.args.get('per_page', 50, type=int), 200)
        result = MerchantReturnController.list_returns(
            user_id=user_id, page=page, per_page=per_page,
        )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"list_merchant_returns error: {e}")
        return jsonify({"error": "Internal server error"}), 500


@merchant_return_bp.route('/orders/<order_id>/return/approve', methods=['POST'])
@merchant_role_required
def approve_return(order_id):
    """Approve the buyer's return + trigger Shiprocket reverse pickup."""
    try:
        user_id = get_jwt_identity()
        payload = request.get_json(silent=True) or {}
        trigger = payload.get('trigger_pickup', True)
        result = MerchantReturnController.approve_return(
            user_id=user_id, order_id=order_id, trigger_pickup=bool(trigger),
        )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"approve_return error: {e}")
        return jsonify({"error": "Internal server error"}), 500


@merchant_return_bp.route('/orders/<order_id>/return/reject', methods=['POST'])
@merchant_role_required
def reject_return(order_id):
    """Reject the buyer's return. Body: {reason}"""
    try:
        user_id = get_jwt_identity()
        payload = request.get_json(silent=True) or {}
        result = MerchantReturnController.reject_return(
            user_id=user_id, order_id=order_id, reason=payload.get('reason', ''),
        )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"reject_return error: {e}")
        return jsonify({"error": "Internal server error"}), 500


@merchant_return_bp.route('/orders/<order_id>/return/receive', methods=['POST'])
@merchant_role_required
def mark_return_received(order_id):
    """Merchant confirms receipt of the returned item."""
    try:
        user_id = get_jwt_identity()
        payload = request.get_json(silent=True) or {}
        result = MerchantReturnController.mark_received(
            user_id=user_id, order_id=order_id, notes=payload.get('notes'),
        )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"mark_return_received error: {e}")
        return jsonify({"error": "Internal server error"}), 500


@merchant_return_bp.route('/orders/<order_id>/return/complete', methods=['POST'])
@merchant_role_required
def complete_return(order_id):
    """Close out the return. Body: {refund_initiated: bool}"""
    try:
        user_id = get_jwt_identity()
        payload = request.get_json(silent=True) or {}
        refund = payload.get('refund_initiated', True)
        result = MerchantReturnController.complete_return(
            user_id=user_id, order_id=order_id, refund_initiated=bool(refund),
        )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"complete_return error: {e}")
        return jsonify({"error": "Internal server error"}), 500


# ---------- buyer ----------

@buyer_return_bp.route('/<order_id>/return/request', methods=['POST'])
@jwt_required()
def buyer_request_return(order_id):
    """Buyer-side: request a return on a delivered order.

    Body: {reason}
    """
    try:
        user_id = get_jwt_identity()
        payload = request.get_json(silent=True) or {}
        result = MerchantReturnController.request_return(
            user_id=user_id, order_id=order_id, reason=payload.get('reason', ''),
        )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"buyer_request_return error: {e}")
        return jsonify({"error": "Internal server error"}), 500
