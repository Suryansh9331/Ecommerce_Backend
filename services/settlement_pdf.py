"""
Render a settlement statement to PDF.

A merchant-facing payout statement — doubles as a tax credit note under
Rule 53 (CGST). Shows the per-order breakdown plus the totals that landed
on the merchant's bank account.
"""
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
)


BRAND_COLOR = colors.HexColor("#F2631F")


def _fmt_money(value):
    try:
        return f"Rs {float(value):,.2f}"
    except Exception:
        return "Rs 0.00"


def render_settlement_pdf(settlement, merchant, order_lines) -> bytes:
    """Return PDF bytes for a settlement statement.

    `settlement` and `merchant` are model instances; `order_lines` is the
    list of SettlementOrder rows for this settlement.
    """
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm, bottomMargin=16 * mm,
        title=f"Settlement {settlement.settlement_id}",
    )

    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=styles["Heading1"], textColor=BRAND_COLOR, spaceAfter=4)
    small = ParagraphStyle("small", parent=styles["Normal"], fontSize=9, leading=12)

    story = []

    # Header
    story.append(Paragraph("Settlement Statement", h1))
    story.append(Paragraph(
        f"Cycle date: <b>{settlement.cycle_date}</b> &nbsp;·&nbsp; "
        f"Statement ID: <b>SETT-{settlement.settlement_id:07d}</b> &nbsp;·&nbsp; "
        f"Status: <b>{settlement.status.upper()}</b>",
        small,
    ))
    story.append(Spacer(1, 6 * mm))

    # Merchant block
    merchant_block = [
        f"<b>{merchant.business_name}</b>",
    ]
    if getattr(merchant, "gstin", None):
        merchant_block.append(f"GSTIN: {merchant.gstin}")
    if getattr(merchant, "business_address", None):
        merchant_block.append(merchant.business_address)
    city_line = ", ".join(
        p for p in [
            getattr(merchant, "city", None),
            getattr(merchant, "state_province", None),
            getattr(merchant, "postal_code", None),
        ] if p
    )
    if city_line:
        merchant_block.append(city_line)
    story.append(Paragraph("<br/>".join(merchant_block), small))
    story.append(Spacer(1, 6 * mm))

    # Per-order table
    header = ["#", "Order", "Delivered", "Pay Mode", "Gross", "Commission", "GST on Fee", "TCS", "TDS", "Net"]
    data = [header]
    for i, line in enumerate(order_lines, start=1):
        data.append([
            str(i),
            line.order_id,
            line.delivered_at.strftime("%d %b %Y") if line.delivered_at else "-",
            (line.payment_method or "-")[:10],
            _fmt_money(line.gross_amount),
            _fmt_money(line.commission_amount),
            _fmt_money(line.gst_on_fee),
            _fmt_money(line.tcs),
            _fmt_money(line.tds),
            _fmt_money(line.net_payable),
        ])

    if not order_lines:
        data.append(["-"] * len(header))

    table = Table(data, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), BRAND_COLOR),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("ALIGN", (4, 1), (-1, -1), "RIGHT"),
        ("ALIGN", (0, 0), (-1, 0), "CENTER"),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.whitesmoke, colors.white]),
    ]))
    story.append(table)
    story.append(Spacer(1, 6 * mm))

    # Totals
    totals_rows = [
        ["Gross collected",             _fmt_money(settlement.gross_collected)],
        ["Less: commission",            _fmt_money(settlement.commission)],
        ["Less: GST on commission (18%)", _fmt_money(settlement.gst_on_fee)],
        ["Less: TCS (1% u/s 52)",       _fmt_money(settlement.tcs)],
        ["Less: TDS (0.1% u/s 194-O)",  _fmt_money(settlement.tds)],
        ["Less: shipping deducted",     _fmt_money(settlement.shipping_deducted)],
        ["Carry-forward from prev cycle", _fmt_money(settlement.carry_forward_prev)],
        ["Net payable",                 _fmt_money(settlement.net_payable)],
    ]
    totals_tbl = Table(totals_rows, colWidths=[90 * mm, 50 * mm])
    totals_tbl.setStyle(TableStyle([
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("LINEABOVE", (0, -1), (-1, -1), 1, colors.black),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
    ]))
    story.append(totals_tbl)
    story.append(Spacer(1, 8 * mm))

    # Legal note
    story.append(Paragraph(
        "<i>This statement reflects amounts settled against the orders listed above. "
        "TCS (Sec 52) and TDS (Sec 194-O) shown here have been withheld and will "
        "be remitted by the platform via GSTR-8 / 26Q respectively. Please retain "
        "for your records — it is required for input tax credit reconciliation.</i>",
        small,
    ))

    if settlement.bank_reference:
        story.append(Spacer(1, 4 * mm))
        story.append(Paragraph(
            f"Bank reference (UTR): <b>{settlement.bank_reference}</b>", small,
        ))
    if settlement.released_at:
        story.append(Paragraph(
            f"Released on: <b>{settlement.released_at.strftime('%d %b %Y %H:%M')}</b>",
            small,
        ))

    doc.build(story)
    pdf_bytes = buf.getvalue()
    buf.close()
    return pdf_bytes
