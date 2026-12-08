"""
Settlement + admin alert HTTP routes (Phase 2 Sprint 3).

Two blueprints:
  * `merchant_settlement_bp` mounted at /api/merchant-dashboard — merchant
    sees their own payouts and the preview of the next cycle.
  * `admin_settlement_bp` mounted at /api/superadmin — admin reviews
    pending settlements, downloads the bulk-NEFT CSV, marks releases.
"""
import csv
import io
from datetime import date

from flask import Blueprint, request, jsonify, current_app, send_file, Response
from flask_jwt_extended import get_jwt_identity

from auth.models.models import MerchantProfile, User
from auth.utils import merchant_role_required, super_admin_role_required
from common.database import db
from models.settlement import Settlement, SettlementOrder
from services.admin_alert_service import (
    list_unresolved,
    resolve_alert,
)
from services.settlement_service import (
    mark_held,
    mark_released,
    preview_next_cycle,
    run_settlement_cycle,
    unhold,
)
from services.settlement_pdf import render_settlement_pdf


# ================ merchant blueprint ================

merchant_settlement_bp = Blueprint('merchant_settlement_bp', __name__)


def _merchant_from_token():
    user_id = get_jwt_identity()
    merchant = MerchantProfile.query.filter_by(user_id=user_id).first()
    if not merchant:
        raise ValueError(f"No merchant profile for user {user_id}")
    return merchant


@merchant_settlement_bp.route('/settlements', methods=['GET'])
@merchant_role_required
def list_my_settlements():
    """Paginated list of settlements for the logged-in merchant.

    Query: ?page=1&per_page=20&status=pending|released|held
    """
    try:
        merchant = _merchant_from_token()
        page = request.args.get('page', 1, type=int)
        per_page = min(request.args.get('per_page', 20, type=int), 100)
        status = request.args.get('status')

        q = Settlement.query.filter_by(merchant_id=merchant.id)
        if status:
            q = q.filter_by(status=status)
        q = q.order_by(Settlement.cycle_date.desc())
        total = q.count()
        rows = q.offset((page - 1) * per_page).limit(per_page).all()

        return jsonify({
            "settlements": [s.serialize() for s in rows],
            "pagination": {
                "page": page,
                "per_page": per_page,
                "total": total,
                "total_pages": (total + per_page - 1) // per_page,
            },
        }), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"list_my_settlements error: {e}")
        return jsonify({"error": "Internal server error"}), 500


@merchant_settlement_bp.route('/settlements/<int:settlement_id>', methods=['GET'])
@merchant_role_required
def get_my_settlement(settlement_id):
    """Full settlement detail including per-order lines."""
    try:
        merchant = _merchant_from_token()
        s = Settlement.query.filter_by(
            settlement_id=settlement_id, merchant_id=merchant.id
        ).first()
        if not s:
            return jsonify({"error": "Settlement not found"}), 404
        return jsonify(s.serialize(include_lines=True)), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"get_my_settlement error: {e}")
        return jsonify({"error": "Internal server error"}), 500


@merchant_settlement_bp.route('/settlements/<int:settlement_id>/statement.pdf', methods=['GET'])
@merchant_role_required
def download_my_settlement_pdf(settlement_id):
    try:
        merchant = _merchant_from_token()
        s = Settlement.query.filter_by(
            settlement_id=settlement_id, merchant_id=merchant.id
        ).first()
        if not s:
            return jsonify({"error": "Settlement not found"}), 404
        lines = s.order_lines.all()
        pdf = render_settlement_pdf(s, merchant, lines)
        return send_file(
            io.BytesIO(pdf),
            mimetype="application/pdf",
            as_attachment=True,
            download_name=f"settlement_{s.settlement_id}.pdf",
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"download_my_settlement_pdf error: {e}")
        return jsonify({"error": "Internal server error"}), 500


@merchant_settlement_bp.route('/settlements/preview', methods=['GET'])
@merchant_role_required
def preview_my_next_cycle():
    """What would my next settlement look like if cron ran right now."""
    try:
        merchant = _merchant_from_token()
        return jsonify(preview_next_cycle(merchant.id)), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"preview_my_next_cycle error: {e}")
        return jsonify({"error": "Internal server error"}), 500


# ================ admin blueprint ================

admin_settlement_bp = Blueprint('admin_settlement_bp', __name__)


@admin_settlement_bp.route('/settlements', methods=['GET'])
@super_admin_role_required
def admin_list_settlements():
    """All settlements across all merchants.

    Query: ?page=1&per_page=50&status=pending&merchant_id=42
    """
    try:
        page = request.args.get('page', 1, type=int)
        per_page = min(request.args.get('per_page', 50, type=int), 200)
        status = request.args.get('status')
        merchant_id = request.args.get('merchant_id', type=int)

        q = Settlement.query
        if status:
            q = q.filter_by(status=status)
        if merchant_id:
            q = q.filter_by(merchant_id=merchant_id)
        q = q.order_by(Settlement.cycle_date.desc(), Settlement.settlement_id.desc())
        total = q.count()
        rows = q.offset((page - 1) * per_page).limit(per_page).all()

        # Enrich each with the merchant business_name for the UI.
        enriched = []
        for s in rows:
            data = s.serialize()
            data["merchant_business_name"] = (
                s.merchant.business_name if s.merchant else None
            )
            enriched.append(data)

        return jsonify({
            "settlements": enriched,
            "pagination": {
                "page": page,
                "per_page": per_page,
                "total": total,
                "total_pages": (total + per_page - 1) // per_page,
            },
        }), 200
    except Exception as e:
        current_app.logger.error(f"admin_list_settlements error: {e}")
        return jsonify({"error": "Internal server error"}), 500


@admin_settlement_bp.route('/settlements/<int:settlement_id>', methods=['GET'])
@super_admin_role_required
def admin_get_settlement(settlement_id):
    try:
        s = Settlement.query.get(settlement_id)
        if not s:
            return jsonify({"error": "Settlement not found"}), 404
        data = s.serialize(include_lines=True)
        data["merchant_business_name"] = s.merchant.business_name if s.merchant else None
        data["merchant_gstin"] = getattr(s.merchant, "gstin", None) if s.merchant else None
        return jsonify(data), 200
    except Exception as e:
        current_app.logger.error(f"admin_get_settlement error: {e}")
        return jsonify({"error": "Internal server error"}), 500


@admin_settlement_bp.route('/settlements/<int:settlement_id>/release', methods=['POST'])
@super_admin_role_required
def admin_release_settlement(settlement_id):
    """Admin marks a pending settlement as paid. Body: {bank_reference, notes}"""
    try:
        user_id = get_jwt_identity()
        payload = request.get_json(silent=True) or {}
        s = mark_released(
            settlement_id,
            user_id=user_id,
            bank_reference=payload.get('bank_reference', ''),
            notes=payload.get('notes'),
        )
        return jsonify(s.serialize()), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"admin_release_settlement error: {e}")
        return jsonify({"error": "Internal server error"}), 500


@admin_settlement_bp.route('/settlements/<int:settlement_id>/hold', methods=['POST'])
@super_admin_role_required
def admin_hold_settlement(settlement_id):
    try:
        user_id = get_jwt_identity()
        payload = request.get_json(silent=True) or {}
        s = mark_held(settlement_id, user_id=user_id, notes=payload.get('notes', ''))
        return jsonify(s.serialize()), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"admin_hold_settlement error: {e}")
        return jsonify({"error": "Internal server error"}), 500


@admin_settlement_bp.route('/settlements/<int:settlement_id>/unhold', methods=['POST'])
@super_admin_role_required
def admin_unhold_settlement(settlement_id):
    try:
        user_id = get_jwt_identity()
        s = unhold(settlement_id, user_id=user_id)
        return jsonify(s.serialize()), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"admin_unhold_settlement error: {e}")
        return jsonify({"error": "Internal server error"}), 500


@admin_settlement_bp.route('/settlements/run-now', methods=['POST'])
@super_admin_role_required
def admin_run_cycle_now():
    """Manual trigger for the daily settlement run — useful for first-time
    seeding and ad-hoc re-runs. Body: {cycle_date: 'YYYY-MM-DD' | optional}."""
    try:
        payload = request.get_json(silent=True) or {}
        cycle_date = None
        if payload.get('cycle_date'):
            cycle_date = date.fromisoformat(payload['cycle_date'])
        summary = run_settlement_cycle(cycle_date=cycle_date, logger_=current_app.logger)
        return jsonify(summary), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"admin_run_cycle_now error: {e}")
        return jsonify({"error": "Internal server error"}), 500


@admin_settlement_bp.route('/settlements/pending-payouts.csv', methods=['GET'])
@super_admin_role_required
def admin_pending_payouts_csv():
    """CSV of all PENDING settlements with positive net_payable, suitable for
    upload to a bank's bulk-NEFT feature.

    Columns: settlement_id, merchant_business_name, gstin, bank_account,
    ifsc, amount (Rs), cycle_date.

    Rows with missing bank details come out at the end so ops spots them
    without the CSV being unusable.
    """
    try:
        pending = (
            Settlement.query
            .filter_by(status='pending')
            .filter(Settlement.net_payable > 0)
            .order_by(Settlement.cycle_date.asc(), Settlement.settlement_id.asc())
            .all()
        )
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "settlement_id", "merchant_business_name", "gstin",
            "bank_account", "ifsc", "amount_rs", "cycle_date",
        ])
        for s in pending:
            m = s.merchant
            writer.writerow([
                s.settlement_id,
                m.business_name if m else "",
                getattr(m, "gstin", "") if m else "",
                getattr(m, "bank_account_number", "") if m else "",
                getattr(m, "bank_ifsc_code", "") if m else "",
                f"{s.net_payable:.2f}",
                s.cycle_date.isoformat() if s.cycle_date else "",
            ])
        csv_bytes = output.getvalue().encode("utf-8")
        output.close()
        return Response(
            csv_bytes,
            mimetype="text/csv",
            headers={
                "Content-Disposition": "attachment; filename=pending-payouts.csv",
            },
        )
    except Exception as e:
        current_app.logger.error(f"admin_pending_payouts_csv error: {e}")
        return jsonify({"error": "Internal server error"}), 500


@admin_settlement_bp.route('/settlements/gstr-8/<string:month>.csv', methods=['GET'])
@super_admin_role_required
def admin_gstr8_csv(month):
    """Month-wise TCS collection CSV for GSTR-8 filing.

    `month` is YYYY-MM. Aggregates TCS collected across all merchants'
    settlements whose cycle_date falls in that month.
    """
    try:
        try:
            yr, mo = month.split("-")
            yr = int(yr); mo = int(mo)
        except Exception:
            return jsonify({"error": "month must be YYYY-MM"}), 400
        first_day = date(yr, mo, 1)
        next_month = date(yr + (1 if mo == 12 else 0), 1 if mo == 12 else mo + 1, 1)

        rows = (
            db.session.query(
                Settlement.merchant_id,
                MerchantProfile.business_name,
                MerchantProfile.gstin,
                db.func.sum(Settlement.gross_collected).label("gross"),
                db.func.sum(Settlement.tcs).label("tcs"),
            )
            .join(MerchantProfile, MerchantProfile.id == Settlement.merchant_id)
            .filter(Settlement.cycle_date >= first_day)
            .filter(Settlement.cycle_date < next_month)
            .group_by(Settlement.merchant_id, MerchantProfile.business_name, MerchantProfile.gstin)
            .all()
        )

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["gstin", "merchant_business_name", "gross_amount_rs", "tcs_collected_rs"])
        for r in rows:
            writer.writerow([
                r.gstin or "",
                r.business_name or "",
                f"{(r.gross or 0):.2f}",
                f"{(r.tcs or 0):.2f}",
            ])
        csv_bytes = output.getvalue().encode("utf-8")
        output.close()
        return Response(
            csv_bytes,
            mimetype="text/csv",
            headers={
                "Content-Disposition": f"attachment; filename=gstr-8-{month}.csv",
            },
        )
    except Exception as e:
        current_app.logger.error(f"admin_gstr8_csv error: {e}")
        return jsonify({"error": "Internal server error"}), 500


# -------- admin alerts --------

@admin_settlement_bp.route('/alerts', methods=['GET'])
@super_admin_role_required
def admin_list_alerts():
    try:
        alert_type = request.args.get('type')
        rows = list_unresolved(alert_type=alert_type, limit=200)
        return jsonify({"alerts": [a.serialize() for a in rows]}), 200
    except Exception as e:
        current_app.logger.error(f"admin_list_alerts error: {e}")
        return jsonify({"error": "Internal server error"}), 500


@admin_settlement_bp.route('/alerts/<int:alert_id>/resolve', methods=['POST'])
@super_admin_role_required
def admin_resolve_alert(alert_id):
    try:
        user_id = get_jwt_identity()
        payload = request.get_json(silent=True) or {}
        alert = resolve_alert(alert_id, user_id=user_id, notes=payload.get('notes'))
        return jsonify(alert.serialize()), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        current_app.logger.error(f"admin_resolve_alert error: {e}")
        return jsonify({"error": "Internal server error"}), 500
