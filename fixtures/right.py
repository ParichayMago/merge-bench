from decimal import Decimal, ROUND_HALF_UP


def total(prices):
    value = sum(prices, Decimal("0"))
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
