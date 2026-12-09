from decimal import Decimal, ROUND_HALF_UP


def total(prices):
    total = sum(prices, Decimal("0"))
    return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def label(amount):
    return f"USD {amount}"
