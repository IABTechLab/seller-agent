"""ISO 4217 currency handling for seller pricing.

The seller prices in exactly one currency, ``Settings.default_currency``.
Every price it publishes carries that code, and any amount supplied in a
different currency is rejected rather than converted.
"""

import re
from typing import Optional

_ISO_4217_ALPHA3 = re.compile(r"^[A-Z]{3}$")

# ISO 4217 currencies whose minor unit is 0: amounts carry no decimals.
_ZERO_DECIMAL_CURRENCIES = frozenset(
    {
        "BIF",
        "CLP",
        "DJF",
        "GNF",
        "ISK",
        "JPY",
        "KMF",
        "KRW",
        "PYG",
        "RWF",
        "UGX",
        "UYI",
        "VND",
        "VUV",
        "XAF",
        "XOF",
        "XPF",
    }
)


class CurrencyMismatchError(ValueError):
    """An amount was supplied in a currency other than the seller's."""

    def __init__(self, supplied: str, expected: str) -> None:
        self.supplied = supplied
        self.expected = expected
        super().__init__(f"Currency {supplied} does not match the seller currency {expected}.")


def normalize_currency_code(value: object) -> str:
    """Return ``value`` as an upper-case ISO 4217 alpha-3 code.

    Raises:
        ValueError: if ``value`` is not a three-letter alphabetic string.
    """
    if not isinstance(value, str):
        raise ValueError(f"Currency must be an ISO 4217 alpha-3 code, got {value!r}.")
    code = value.strip().upper()
    if not _ISO_4217_ALPHA3.match(code):
        raise ValueError(f"Currency must be an ISO 4217 alpha-3 code, got {value!r}.")
    return code


def seller_currency() -> str:
    """The seller's configured pricing currency."""
    from ..config import get_settings

    return get_settings().default_currency


def ensure_seller_currency(value: object) -> str:
    """Normalize ``value`` and require it to match the seller currency.

    Raises:
        ValueError: if ``value`` is not a valid ISO 4217 code.
        CurrencyMismatchError: if it is valid but differs from the seller's.
    """
    code = normalize_currency_code(value)
    expected = seller_currency()
    if code != expected:
        raise CurrencyMismatchError(code, expected)
    return code


def _display_decimals(decimals: int, currency: str) -> int:
    """``decimals``, capped at 0 for a currency with no minor unit."""
    return 0 if currency in _ZERO_DECIMAL_CURRENCIES else decimals


def format_price(amount: float, currency: str, decimals: Optional[int] = 2) -> str:
    """Human-readable price: ``$12.50`` for USD, ``12.50 GBP`` otherwise.

    A currency with no minor unit (``JPY``, ``KRW``, ...) prints without
    decimals. ``decimals=None`` renders the amount with ``str()``.
    """
    if decimals is None:
        number = str(amount)
    else:
        number = f"{amount:.{_display_decimals(decimals, currency)}f}"
    if currency == "USD":
        return f"${number}"
    return f"{number} {currency}"


def format_price_range(low: float, high: float, currency: str, decimals: int = 0) -> str:
    """Human-readable range: ``$10-$14`` for USD, ``10-14 GBP`` otherwise."""
    decimals = _display_decimals(decimals, currency)
    if currency == "USD":
        return f"${low:.{decimals}f}-${high:.{decimals}f}"
    return f"{low:.{decimals}f}-{high:.{decimals}f} {currency}"
