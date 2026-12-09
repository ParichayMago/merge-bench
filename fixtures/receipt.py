from decimal import Decimal

from pricing import total


class Summary:
    def __init__(self, count, total):
        self.count = count
        self.total = total


def tally(prices):
    total = Decimal("0")
    for price in prices:
        total += price
    return Summary(len(prices), total)


def require_charge(count, total):
    if count == 0 or total <= 0:
        raise ValueError("nothing to charge")


def receipt():
    prices = [Decimal("1.005"), Decimal("2.10"), Decimal("0.40")]
    summary = tally(prices)
    require_charge(summary.count, total=summary.total)
    return total(prices)


if __name__ == "__main__":
    print(receipt())
