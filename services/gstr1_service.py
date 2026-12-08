"""
GSTR-1 (outward supplies) export.

GSTR-1 is the monthly return every GST-registered seller files. It reports
every invoice issued in the month, split rate-wise. Shape (abbreviated):

    {
      "gstin": "<seller GSTIN>",
      "fp": "MMYYYY",                       # filing period
      "b2b": [
        {
          "ctin": "<buyer GSTIN>",
          "inv": [
            {
              "inum": "INV/2026-27/000042",
              "idt":  "DD-MM-YYYY",
              "val":  118.00,
              "pos":  "27",                 # place-of-supply state code
              "rchrg":"N",
              "inv_typ":"R",
              "itms": [
                {"num": 1, "itm_det": {"txval": 100, "rt": 18, ...}}
              ]
            }
          ]
        }
      ],
      "b2cs": [                             # B2C small — summary per state+rate
        {"sply_ty":"INTRA", "pos":"27", "rt":18, "txval": 500, "iamt": 0,
         "camt": 45, "samt": 45, "typ": "OE"}
      ]
    }

We produce one JSON per seller (merchant GSTIN) per month. The CA imports
each JSON into their offline tool and pushes it to the GST portal — zero
vendor spend.

Place-of-supply (POS) is the buyer's state code (first two digits of their
GSTIN if B2B, else the shipping address state). We map Indian state names
to GST state codes using a hardcoded table below.
"""
import logging
from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from auth.models.models import MerchantProfile
from common.database import db
from models.invoice import Invoice
from models.order import Order, OrderItem

logger = logging.getLogger(__name__)


# GST state codes per the government master. Not exhaustive — the Union
# Territories added after our launch will fall through to "00" so the CA
# notices and fixes manually.
_STATE_CODES = {
    "jammu and kashmir": "01", "himachal pradesh": "02", "punjab": "03",
    "chandigarh": "04", "uttarakhand": "05", "haryana": "06", "delhi": "07",
    "rajasthan": "08", "uttar pradesh": "09", "bihar": "10", "sikkim": "11",
    "arunachal pradesh": "12", "nagaland": "13", "manipur": "14",
    "mizoram": "15", "tripura": "16", "meghalaya": "17", "assam": "18",
    "west bengal": "19", "jharkhand": "20", "odisha": "21", "chhattisgarh": "22",
    "madhya pradesh": "23", "gujarat": "24", "daman and diu": "25",
    "dadra and nagar haveli": "26", "maharashtra": "27", "andhra pradesh": "28",
    "karnataka": "29", "goa": "30", "lakshadweep": "31", "kerala": "32",
    "tamil nadu": "33", "puducherry": "34", "andaman and nicobar": "35",
    "telangana": "36", "ladakh": "38",
}

# B2C small-value threshold — invoices below this are reported in B2CS
# summary; invoices at or above go into B2CL with full invoice detail.
# Per GST rules: Rs 2,50,000.
B2CL_THRESHOLD = Decimal("250000.00")


def _state_code(state_name: Optional[str], gstin: Optional[str]) -> str:
    """GSTIN's first 2 digits are authoritative; fall back to state name map."""
    if gstin and len(gstin) >= 2 and gstin[:2].isdigit():
        return gstin[:2]
    if state_name:
        key = state_name.strip().lower()
        if key in _STATE_CODES:
            return _STATE_CODES[key]
    return "00"  # unknown — CA will flag


def _q(v) -> Decimal:
    if v is None:
        return Decimal("0.00")
    if not isinstance(v, Decimal):
        v = Decimal(str(v))
    return v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _month_bounds(month: str) -> tuple[date, date]:
    yr, mo = map(int, month.split("-"))
    first = date(yr, mo, 1)
    last = date(yr, mo, monthrange(yr, mo)[1])
    return first, last


def _invoice_rate_split(order: Order, merchant_id: int):
    """For a given order + merchant, return a list of per-rate dicts:
       {rate, txval, tax_amount}. One row per unique GST rate on that
       merchant's items."""
    buckets = defaultdict(lambda: {"txval": Decimal("0.00"), "tax": Decimal("0.00")})
    for item in order.items:
        if item.merchant_id != merchant_id:
            continue
        qty = Decimal(item.quantity or 0)
        rate = _q(item.gst_rate_applied_at_purchase or 0)
        gst_per_unit = _q(item.gst_amount_per_unit or 0)
        line_total = _q(item.line_item_total_inclusive_gst or 0)
        line_tax = _q(gst_per_unit * qty)
        taxable = _q(line_total - line_tax)
        if taxable < 0:
            taxable = Decimal("0.00")
        buckets[str(rate)]["txval"] += taxable
        buckets[str(rate)]["tax"] += line_tax
    return [
        {"rate": Decimal(rate), "txval": _q(b["txval"]), "tax": _q(b["tax"])}
        for rate, b in buckets.items()
    ]


def _is_intra_state(seller_state_code: str, buyer_state_code: str) -> bool:
    return seller_state_code == buyer_state_code and seller_state_code != "00"


def _split_tax(is_intra: bool, rate: Decimal, tax: Decimal) -> dict:
    """Return the CGST+SGST (intra) or IGST (inter) split."""
    if is_intra:
        half = _q(tax / Decimal("2"))
        return {"camt": float(half), "samt": float(tax - half), "iamt": 0.0, "csamt": 0.0}
    return {"camt": 0.0, "samt": 0.0, "iamt": float(tax), "csamt": 0.0}


def build_gstr1_for_merchant(merchant_id: int, month: str) -> dict:
    """Build the GSTR-1 JSON for one merchant + one month.

    `month` is YYYY-MM.
    """
    merchant = MerchantProfile.query.get(merchant_id)
    if not merchant:
        raise ValueError(f"Merchant {merchant_id} not found")
    if not merchant.gstin:
        raise ValueError(f"Merchant {merchant_id} has no GSTIN — cannot file")

    first, last = _month_bounds(month)
    seller_state_code = _state_code(merchant.state_province, merchant.gstin)

    invoices = (
        Invoice.query
        .filter_by(merchant_id=merchant_id)
        .filter(Invoice.issued_at >= datetime.combine(first, datetime.min.time()))
        .filter(Invoice.issued_at <= datetime.combine(last, datetime.max.time()))
        .order_by(Invoice.issued_at.asc())
        .all()
    )

    b2b_by_ctin: dict[str, list] = defaultdict(list)
    b2cl: list = []
    b2cs_buckets: dict[tuple, dict] = {}  # (pos, rate, intra) -> aggregated row

    for inv in invoices:
        order = Order.query.filter_by(order_id=inv.order_id).first()
        if not order:
            continue

        billing = order.billing_address_obj or order.shipping_address_obj
        # Sprint 6: buyer_gstin captured at checkout/order detail. When
        # present, invoice flows into B2B; else B2C.
        buyer_gstin = getattr(order, "buyer_gstin", None)
        pos = _state_code(
            billing.state_province if billing else None,
            buyer_gstin,
        )
        is_intra = _is_intra_state(seller_state_code, pos)

        rate_split = _invoice_rate_split(order, merchant_id)

        # Decide B2B / B2CL / B2CS.
        # B2B requires buyer_gstin — we don't capture it today, so everything
        # is B2C until we add a "buyer GSTIN" field at checkout. Still build
        # the b2b skeleton so adding the field later is a one-liner.
        if buyer_gstin:
            itms = []
            for i, rate in enumerate(rate_split, start=1):
                tax_split = _split_tax(is_intra, rate["rate"], rate["tax"])
                itms.append({
                    "num": i,
                    "itm_det": {
                        "txval": float(rate["txval"]),
                        "rt": float(rate["rate"]),
                        **tax_split,
                    },
                })
            b2b_by_ctin[buyer_gstin].append({
                "inum": inv.invoice_number,
                "idt": inv.issued_at.strftime("%d-%m-%Y") if inv.issued_at else "",
                "val": float(inv.total_amount or 0),
                "pos": pos,
                "rchrg": "N",
                "inv_typ": "R",
                "itms": itms,
            })
            continue

        # B2C — split by threshold.
        total_amt = Decimal(inv.total_amount or 0)
        if total_amt >= B2CL_THRESHOLD and not is_intra:
            itms = []
            for i, rate in enumerate(rate_split, start=1):
                tax_split = _split_tax(False, rate["rate"], rate["tax"])
                itms.append({
                    "num": i,
                    "itm_det": {
                        "txval": float(rate["txval"]),
                        "rt": float(rate["rate"]),
                        **tax_split,
                    },
                })
            b2cl.append({
                "inum": inv.invoice_number,
                "idt": inv.issued_at.strftime("%d-%m-%Y") if inv.issued_at else "",
                "val": float(total_amt),
                "pos": pos,
                "itms": itms,
            })
        else:
            for rate in rate_split:
                key = (pos, str(rate["rate"]), is_intra)
                if key not in b2cs_buckets:
                    tax_split = _split_tax(is_intra, rate["rate"], rate["tax"])
                    b2cs_buckets[key] = {
                        "sply_ty": "INTRA" if is_intra else "INTER",
                        "pos": pos,
                        "rt": float(rate["rate"]),
                        "txval": _q(rate["txval"]),
                        "iamt": Decimal(str(tax_split["iamt"])),
                        "camt": Decimal(str(tax_split["camt"])),
                        "samt": Decimal(str(tax_split["samt"])),
                        "csamt": Decimal("0.00"),
                        "typ": "OE",
                    }
                else:
                    row = b2cs_buckets[key]
                    tax_split = _split_tax(is_intra, rate["rate"], rate["tax"])
                    row["txval"] += _q(rate["txval"])
                    row["iamt"] += Decimal(str(tax_split["iamt"]))
                    row["camt"] += Decimal(str(tax_split["camt"]))
                    row["samt"] += Decimal(str(tax_split["samt"]))

    b2cs = [
        {
            **row,
            "txval": float(row["txval"]),
            "iamt": float(row["iamt"]),
            "camt": float(row["camt"]),
            "samt": float(row["samt"]),
            "csamt": float(row["csamt"]),
        }
        for row in b2cs_buckets.values()
    ]

    return {
        "gstin": merchant.gstin,
        "fp": first.strftime("%m%Y"),
        "b2b": [
            {"ctin": ctin, "inv": invs}
            for ctin, invs in b2b_by_ctin.items()
        ],
        "b2cl": [
            {"pos": inv["pos"], "inv": [inv]}
            for inv in b2cl
        ],
        "b2cs": b2cs,
        "_meta": {
            "merchant_id": merchant_id,
            "business_name": merchant.business_name,
            "invoice_count": len(invoices),
            "generated_at": datetime.utcnow().isoformat() + "Z",
        },
    }
