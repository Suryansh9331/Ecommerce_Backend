"""
Indian bank account + IFSC format validators.

IFSC format (RBI spec): 4 alphabetic chars (bank code) + "0" + 6 alphanumeric
chars (branch identifier) = exactly 11 chars. Position 5 is always zero —
reserved. Letters are typically uppercase; we normalise before matching.

Account number: no universal format — banks use 9-18 digits. We only guard
against obviously-wrong input (too short, non-digit, too long). Real
verification requires a penny-drop or UPI VPA check, which we defer.
"""
import re
from typing import Optional


_IFSC_REGEX = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")

# Account numbers: typed as strings (leading zeros matter), 9-18 digits is
# what every major Indian bank uses (SBI = 11, HDFC = 14, ICICI = 12...).
_ACCOUNT_MIN_LEN = 9
_ACCOUNT_MAX_LEN = 18


def normalize_ifsc(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    s = raw.strip().upper().replace(" ", "")
    return s or None


def is_valid_ifsc(raw: Optional[str]) -> bool:
    s = normalize_ifsc(raw)
    if not s:
        return False
    return bool(_IFSC_REGEX.match(s))


def normalize_account_number(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    s = raw.strip().replace(" ", "").replace("-", "")
    return s or None


def is_valid_account_number(raw: Optional[str]) -> bool:
    s = normalize_account_number(raw)
    if not s:
        return False
    if not s.isdigit():
        return False
    return _ACCOUNT_MIN_LEN <= len(s) <= _ACCOUNT_MAX_LEN


def validate_bank_details(account_number: Optional[str], ifsc: Optional[str]) -> dict:
    """Return a structured result the caller can turn into either a 400
    response or a persisted record."""
    acc_norm = normalize_account_number(account_number)
    ifsc_norm = normalize_ifsc(ifsc)
    errors = {}
    if not is_valid_account_number(acc_norm):
        errors["bank_account_number"] = (
            "Must be 9-18 digits — no letters or spaces."
        )
    if not is_valid_ifsc(ifsc_norm):
        errors["bank_ifsc_code"] = (
            "Must be 11 chars: 4 letters + '0' + 6 alphanumeric "
            "(e.g. HDFC0001234)."
        )
    return {
        "ok": not errors,
        "errors": errors,
        "normalized": {
            "bank_account_number": acc_norm,
            "bank_ifsc_code": ifsc_norm,
        },
    }
