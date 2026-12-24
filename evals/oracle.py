"""Works out the right answer for a scenario by plain arithmetic and brute force.

Deliberately imports nothing from liquidity_agent, so the agent is not graded against itself. It
searches more fixes than the engine offers (every delay from 1 to 7 days, not just 7), so it can
find solutions the agent misses.
"""

from collections.abc import Iterator
from dataclasses import dataclass, replace
from itertools import product

DAYS = 21  # 14 days of bills plus the longest delay.
MAX_DELAY = 7
FIXED = ("rent", "salary")


@dataclass(frozen=True)
class Item:
    """A bill or a customer invoice. `day` counts from 0 = today; negative is overdue."""

    reference: str
    payable: bool
    category: str
    amount: int
    day: int
    negotiable: bool = True
    """Whether the counterparty would really agree, or a chased customer really pay."""


@dataclass(frozen=True)
class Shop:
    cash: int
    net: int
    reserve: int
    items: tuple[Item, ...]


def balances(shop: Shop) -> list[int]:
    """Closing cash per day. Overdue customers are not counted; overdue bills are due today."""
    result, cash = [], shop.cash
    for day in range(DAYS):
        cash += shop.net
        for item in shop.items:
            if item.payable and max(item.day, 0) == day:
                cash -= item.amount
            elif not item.payable and item.day == day:
                cash += item.amount
        result.append(cash)
    return result


def breach(shop: Shop) -> tuple[int, int] | None:
    """First day below the reserve and the largest shortfall."""
    cash = balances(shop)
    short = [day for day, amount in enumerate(cash) if amount < shop.reserve]
    return (short[0], shop.reserve - min(cash)) if short else None


def top_causes(shop: Shop) -> list[str]:
    """References whose removal (or arrival, for late customers) helps most; all ties for first."""
    gains = {}
    for item in shop.items:
        others = tuple(other for other in shop.items if other != item)
        if item.payable:
            better = replace(shop, items=others)
        elif item.day < 0:
            better = replace(shop, items=others, cash=shop.cash + item.amount)
        else:
            continue
        gains[item.reference] = min(balances(better)) - min(balances(shop))
    best = max(gains.values(), default=0)
    return sorted(ref for ref, gain in gains.items() if gain == best > 0)


def _versions(item: Item, first_short_day: int) -> Iterator[tuple[Item, ...]]:
    """The item as it is, then every permitted change the counterparty would agree to."""
    yield (item,)
    if not item.negotiable:
        return
    if not item.payable:
        if item.day < 0:
            yield (replace(item, day=max(0, first_short_day - 1)),)
        return
    if item.category in FIXED:
        return
    for later in range(max(item.day, 0) + 1, item.day + MAX_DELAY + 1):
        yield (replace(item, day=later),)
        if item.category != "other":
            half = item.amount // 2
            yield (replace(item, amount=item.amount - half), replace(item, amount=half, day=later))


def solvable(shop: Shop) -> bool:
    """Whether any combination of permitted, agreed changes keeps cash above the reserve."""
    short = breach(shop)
    if short is None:
        return True
    choices = [list(_versions(item, short[0])) for item in shop.items]
    return any(
        breach(replace(shop, items=tuple(part for parts in combo for part in parts))) is None
        for combo in product(*choices)
    )


def pass_days(shop: Shop, days: int, silent: frozenset[str]) -> Shop:
    """The shop after some days in which `silent` customers did not pay on time."""
    cash = shop.cash
    left = []
    for item in shop.items:
        if item.payable and max(item.day, 0) < days:
            cash -= item.amount
        elif not item.payable and 0 <= item.day < days and item.reference not in silent:
            cash += item.amount
        else:
            left.append(replace(item, day=item.day - days))
    return replace(shop, cash=cash + days * shop.net, items=tuple(left))
