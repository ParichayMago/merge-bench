from decimal import Decimal, ROUND_HALF_UP


def total(prices):
    total = sum(prices, Decimal("0"))
    return total.quantize(Decimal("0.01"))


def label(amount):
    return f"{amount} USD"
