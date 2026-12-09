from decimal import Decimal, ROUND_HALF_UP


def subtotal(prices):
    value = sum(prices, Decimal("0"))
    return value.quantize(Decimal("0.01"))


def label(amount):
    return f"{amount} US$"
