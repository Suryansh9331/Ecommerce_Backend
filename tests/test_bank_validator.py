"""
Unit tests for Indian bank account + IFSC format validation.

Pure logic — no DB. These are the gatekeepers for the payout flow, so
if the regex drifts, merchants either (a) get no payout CSV rows or
(b) get rows with un-NEFT-able garbage. Guard carefully.
"""
import pytest

from common.bank_validator import (
    is_valid_account_number,
    is_valid_ifsc,
    normalize_account_number,
    normalize_ifsc,
    validate_bank_details,
)


# ---------- IFSC ----------

@pytest.mark.parametrize("value", [
    "HDFC0001234",
    "SBIN0005678",
    "ICIC0000ABC",
    "YESB0000001",
    "AUBL000ABCD",
])
def test_valid_ifsc_codes(value):
    assert is_valid_ifsc(value) is True


@pytest.mark.parametrize("value", [
    "",
    None,
    "HDFC1001234",       # 5th char must be 0
    "HDFC00012345",      # too long
    "HDFC000123",        # too short
    "1234HDFC567",       # letters in wrong position
    "HDFC-0001234",      # separator not allowed
])
def test_invalid_ifsc_codes(value):
    assert is_valid_ifsc(value) is False


def test_ifsc_normalization_accepts_whitespace_and_lowercase():
    """We INTENTIONALLY forgive spaces + lowercase so a merchant typing
    'hdfc 0001 234' doesn't bounce off the form."""
    assert is_valid_ifsc("hdfc0001234") is True          # lowercase
    assert is_valid_ifsc("HDFC 0001 234") is True        # spaces
    assert is_valid_ifsc(" hdfc 0001 234 ") is True      # leading/trailing + spaces


def test_ifsc_normalization_uppercases_and_strips():
    assert normalize_ifsc("  hdfc0001234  ") == "HDFC0001234"
    assert normalize_ifsc("hd fc0 001 234") == "HDFC0001234"
    assert normalize_ifsc(None) is None
    assert normalize_ifsc("") is None


# ---------- account number ----------

@pytest.mark.parametrize("value", [
    "123456789",          # 9 digits — min
    "123456789012",       # 12
    "123456789012345",    # 15
    "123456789012345678", # 18 — max
    "00000012345678",     # leading zeros preserved
])
def test_valid_account_numbers(value):
    assert is_valid_account_number(value) is True


@pytest.mark.parametrize("value", [
    "",
    None,
    "12345678",             # 8 digits — too short
    "1234567890123456789",  # 19 — too long
    "12345678a",            # non-digit
    "abc",
])
def test_invalid_account_numbers(value):
    assert is_valid_account_number(value) is False


def test_account_normalization_strips_spaces_and_hyphens():
    assert normalize_account_number("1234-5678-9012") == "123456789012"
    assert normalize_account_number(" 1234 5678 ") == "12345678"


# ---------- bundle ----------

def test_validate_bank_details_happy_path():
    r = validate_bank_details("123456789012", "HDFC0001234")
    assert r["ok"] is True
    assert r["errors"] == {}
    assert r["normalized"]["bank_account_number"] == "123456789012"
    assert r["normalized"]["bank_ifsc_code"] == "HDFC0001234"


def test_validate_bank_details_collects_both_errors():
    r = validate_bank_details("abc", "oops")
    assert r["ok"] is False
    assert "bank_account_number" in r["errors"]
    assert "bank_ifsc_code" in r["errors"]
