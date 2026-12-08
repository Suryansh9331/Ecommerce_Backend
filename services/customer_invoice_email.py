"""
Auto-send the tax invoice PDF to the customer on first DELIVERED transition.

Called from the Shiprocket webhook + the status-sync poller — both paths
funnel through here. Idempotent via `orders.invoice_emailed_at`: if the
column is set, we no-op.

Why bytes-in-email: ReportLab builds the PDF in memory anyway (invoice_pdf.py);
we attach the same bytes so the merchant / buyer / platform see identical
docs.
"""
import logging
from datetime import datetime, timezone
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import smtplib

from flask import current_app
from jinja2 import Template

from common.database import db
from models.order import Order


logger = logging.getLogger(__name__)


_BODY_TEMPLATE = Template("""
<p>Hi {{ customer_name or 'there' }},</p>
<p>Your order <strong>{{ order_id }}</strong> has been delivered.
Attached is your GST tax invoice — please keep it for your records.</p>
<p><strong>Order total:</strong> {{ currency }} {{ "%.2f"|format(total) }}</p>
<p>If anything isn't right, you can request a return directly from your order page within the return window.</p>
<p>Thanks for shopping with us.</p>
""")


def _send_email_with_pdf(to_email: str, subject: str, html_body: str,
                        pdf_bytes: bytes, pdf_filename: str) -> bool:
    """Minimal SMTP send with a single PDF attachment.

    Separate from auth/email_utils.send_email because that one assumes
    all-HTML (no attachments). Shares the same MAIL_* config.
    """
    try:
        cfg = current_app.config
        sender = cfg.get('MAIL_DEFAULT_SENDER')
        if isinstance(sender, tuple):
            sender_name, sender_email = sender
            from_header = f"{sender_name} <{sender_email}>"
        else:
            from_header = sender or 'no-reply@example.com'
            sender_email = sender or 'no-reply@example.com'

        msg = MIMEMultipart('mixed')
        msg['Subject'] = subject
        msg['From'] = from_header
        msg['To'] = to_email

        msg.attach(MIMEText(html_body, 'html', 'utf-8'))

        pdf_part = MIMEApplication(pdf_bytes, _subtype='pdf')
        pdf_part.add_header('Content-Disposition', 'attachment', filename=pdf_filename)
        msg.attach(pdf_part)

        with smtplib.SMTP(cfg['MAIL_SERVER'], cfg['MAIL_PORT'], timeout=15) as server:
            if cfg.get('MAIL_USE_TLS'):
                server.starttls()
            if cfg.get('MAIL_USERNAME') and cfg.get('MAIL_PASSWORD'):
                server.login(cfg['MAIL_USERNAME'], cfg['MAIL_PASSWORD'])
            server.sendmail(sender_email, to_email, msg.as_string())
        return True
    except Exception as e:
        logger.error(
            "customer_invoice_email send failed for %s: %s", to_email, e,
            exc_info=True,
        )
        return False


def send_customer_invoice_if_due(order_id: str) -> dict:
    """If the order is DELIVERED and we haven't yet emailed the invoice,
    build the PDF and send it. Returns a short status dict.

    Safe to call multiple times — the DB row's `invoice_emailed_at` gates us.
    Email failures do NOT set `invoice_emailed_at`, so the next sync run
    will retry.
    """
    from models.enums import OrderStatusEnum
    from services.invoice_service import build_invoice_data, InvoiceError
    from services.invoice_pdf import render_invoice_pdf

    order = Order.query.filter_by(order_id=order_id).first()
    if not order:
        return {"sent": False, "reason": "order_not_found"}
    if order.order_status != OrderStatusEnum.DELIVERED:
        return {"sent": False, "reason": "not_delivered"}
    if order.invoice_emailed_at is not None:
        return {"sent": False, "reason": "already_sent"}
    if not order.user or not order.user.email:
        return {"sent": False, "reason": "no_customer_email"}

    try:
        data = build_invoice_data(order.order_id, order.user_id, require_paid=False)
    except InvoiceError as e:
        return {"sent": False, "reason": f"invoice_build_failed:{e.status}:{e.message}"}

    try:
        pdf_bytes = render_invoice_pdf(data)
    except Exception as e:
        logger.warning("Invoice PDF render failed for %s: %s", order_id, e)
        return {"sent": False, "reason": "pdf_render_failed"}

    full_name = f"{(order.user.first_name or '').strip()} {(order.user.last_name or '').strip()}".strip()
    html = _BODY_TEMPLATE.render(
        customer_name=full_name,
        order_id=order.order_id,
        currency=order.currency or "INR",
        total=float(order.total_amount or 0),
    )
    ok = _send_email_with_pdf(
        to_email=order.user.email,
        subject=f"Your invoice for order {order.order_id}",
        html_body=html,
        pdf_bytes=pdf_bytes,
        pdf_filename=f"invoice-{order.order_id}.pdf",
    )
    if not ok:
        return {"sent": False, "reason": "smtp_failed"}

    order.invoice_emailed_at = datetime.now(timezone.utc)
    db.session.commit()
    return {"sent": True, "to": order.user.email}
