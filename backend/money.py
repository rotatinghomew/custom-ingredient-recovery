"""金额与比例运算。

所有金额使用 ``Decimal``，对外统一输出两位小数字符串。数量比例按
``ROUND_HALF_UP`` 取整到分，避免浮点误差。
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

CENT = Decimal("0.01")
ZERO = Decimal("0.00")


def money(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def quantize(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def fmt(value) -> str:
    if value is None:
        return None
    return format(quantize(money(value)), ".2f")


def prorated(amount: Decimal, units: int, basis_units: int) -> Decimal:
    """按数量比例分摊整批成本，保留到分。"""
    if basis_units <= 0:
        return ZERO
    if units >= basis_units:
        return quantize(amount)
    return quantize(amount * Decimal(units) / Decimal(basis_units))


def multiply_rate(rate: Decimal, units: int) -> Decimal:
    return quantize(rate * Decimal(units))
