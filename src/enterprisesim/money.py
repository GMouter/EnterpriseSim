"""Portable exact GBP amounts stored as signed 64-bit integer pence."""

from decimal import Decimal

from sqlalchemy import BigInteger
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator

MAX_MINOR_UNITS = 2**63 - 1


def to_minor_units(value: Decimal) -> int:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("money must be a finite Decimal")
    sign, digits, exponent = value.as_tuple()
    coefficient = int("".join(map(str, digits)))
    if coefficient == 0:
        return 0
    exponent += 2
    if exponent >= 0:
        if len(digits) + exponent > 19:
            raise ValueError("money exceeds 64-bit minor units")
        minor = coefficient * 10**exponent
    else:
        places = -exponent
        if places > len(digits) or coefficient % 10**places:
            raise ValueError("money must have at most two decimal places")
        minor = coefficient // 10**places
    if minor > MAX_MINOR_UNITS:
        raise ValueError("money exceeds 64-bit minor units")
    return -minor if sign else minor


def from_minor_units(value: int) -> Decimal:
    digits = tuple(int(digit) for digit in str(abs(value)))
    return Decimal((int(value < 0), digits, -2))


class MoneyType(TypeDecorator[Decimal]):
    impl = BigInteger
    cache_ok = True

    def process_bind_param(self, value: Decimal | None, dialect: Dialect) -> int | None:
        return None if value is None else to_minor_units(value)

    def process_result_value(self, value: int | None, dialect: Dialect) -> Decimal | None:
        return None if value is None else from_minor_units(value)
