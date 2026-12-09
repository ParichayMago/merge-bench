from decimal import Decimal, ROUND_HALF_UP


def total(prices):
    value = sum(prices, Decimal("0"))
    return value
