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


def receipt():
    prices = [Decimal("1.005"), Decimal("2.10")]
    summary = tally(prices)
    if summary.total <= 0:
        raise ValueError("nothing to charge")
    return total(prices)


if __name__ == "__main__":
    print(receipt())
