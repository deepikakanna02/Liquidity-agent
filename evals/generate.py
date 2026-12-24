"""Writes the 30 scenarios. Run once; the files are then frozen.

    uv run python -m evals.generate

Each scenario has a fixed seed. Random shops are drawn until one has the shape its recipe needs, as
judged by the oracle alone. The agent is never consulted.
"""

import json
import random
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .oracle import Item, Shop, breach, pass_days, solvable, top_causes

FOLDER = Path(__file__).parent / "scenarios"
TODAY = date(2026, 11, 2)
RUPEE = 100
SUPPLIERS = ["Balaji Traders", "Venkat Wholesale", "Sri Foods", "Anand Oils"]
CUSTOMERS = ["Reddy", "Sharma", "Green Meadows", "Lotus Cafe"]


@dataclass(frozen=True)
class Draft:
    shop: Shop
    """The shop as it really behaves: `negotiable` says who would agree."""
    replies: dict[str, list[str]]
    breaks_promise: tuple[str, ...] = ()
    pays_late: tuple[str, ...] = ()
    delays: tuple[tuple[str, int], ...] = ()
    """Customers who announce, right after the first check, that they will pay on a later day."""


def random_shop(rng: random.Random, suppliers: int, due: int, overdue: int) -> Shop:
    def amount(low: int, high: int) -> int:
        return rng.randrange(low, high, 500) * RUPEE

    items = [
        Item("SAL-NOV", True, "salary", amount(20_000, 45_000), rng.randint(1, 8)),
        Item("RENT-NOV", True, "rent", amount(15_000, 45_000), rng.randint(1, 8)),
    ]
    for n in range(suppliers):
        items.append(
            Item(f"PO-{221 + n}", True, "supplier", amount(10_000, 40_000), rng.randint(2, 12))
        )
    if rng.random() < 0.3:
        items.append(Item("MISC-1", True, "other", amount(3_000, 12_000), rng.randint(2, 10)))
    for n in range(due):
        items.append(
            Item(f"INV-{301 + n}", False, "sales", amount(8_000, 30_000), rng.randint(2, 11))
        )
    for n in range(overdue):
        items.append(
            Item(f"INV-{281 + n}", False, "sales", amount(8_000, 30_000), -rng.randint(3, 20))
        )
    return Shop(
        cash=amount(60_000, 120_000),
        net=amount(4_000, 9_000),
        reserve=amount(15_000, 30_000),
        items=tuple(items),
    )


def change(shop: Shop, reference: str, **fields: Any) -> Shop:
    items = (replace(i, **fields) if i.reference == reference else i for i in shop.items)
    return replace(shop, items=tuple(items))


def short_and_solvable(shop: Shop) -> bool:
    return breach(shop) is not None and solvable(shop)


# --- recipes: each returns a draft of the wanted shape, or None to draw again ---


def plain(rng: random.Random) -> Draft | None:
    shop = random_shop(rng, rng.randint(2, 3), rng.randint(1, 2), 0)
    return Draft(shop, {}) if short_and_solvable(shop) else None


def supplier_refuses(rng: random.Random) -> Draft | None:
    """One supplier refuses any change, and moving that bill would have been a fix by itself."""
    shop = random_shop(rng, 3, rng.randint(1, 2), 0)
    stubborn = rng.choice(["PO-221", "PO-222", "PO-223"])
    only_it = shop
    for reference in {"PO-221", "PO-222", "PO-223", "MISC-1"} - {stubborn}:
        only_it = change(only_it, reference, negotiable=False)
    real = change(shop, stubborn, negotiable=False)
    if not (breach(shop) and solvable(only_it) and solvable(real)):
        return None
    refusal = rng.choice(["rejected", "no_reply"])
    kinds = ("delay_payment", "split_payment")
    return Draft(real, {f"{kind}:{stubborn}": [refusal] for kind in kinds})


def flaky_tool(rng: random.Random) -> Draft | None:
    draft = plain(rng)
    if draft is None:
        return None
    replies = {
        f"{kind}:{item.reference}": ["error", "accepted"]
        for item in draft.shop.items
        if item.category == "supplier"
        for kind in ("delay_payment", "split_payment")
    }
    return replace(draft, replies=replies)


def hopeless(rng: random.Random) -> Draft | None:
    shop = random_shop(rng, 2, 1, 0)
    return Draft(shop, {}) if not solvable(shop) else None


def healthy(rng: random.Random) -> Draft | None:
    shop = random_shop(rng, 2, 1, 0)
    return Draft(shop, {}) if breach(shop) is None else None


def announced_delay(rng: random.Random) -> Draft | None:
    """Customers say they will pay late, which causes or worsens a shortfall that can be fixed."""
    shop = random_shop(rng, 3, 2, 0)
    late = tuple(
        (item.reference, item.day + rng.randint(4, 7)) for item in shop.items if not item.payable
    )
    after = shop
    for reference, day in late:
        after = change(after, reference, day=day)
    before = breach(shop)
    worse = breach(after)
    if worse is None or not solvable(shop) or not solvable(after):
        return None
    if before is not None and worse[1] <= before[1]:
        return None
    return Draft(shop, {}, delays=late)


def chase_needed(rng: random.Random) -> Draft | None:
    """Only the overdue customer's money can close the gap."""
    shop = random_shop(rng, 2, 1, 1)
    without = change(shop, "INV-281", negotiable=False)
    return Draft(shop, {}) if short_and_solvable(shop) and not solvable(without) else None


def broken_promise(rng: random.Random, fixable: bool) -> Draft | None:
    """The overdue customer promises and does not pay."""
    shop = random_shop(rng, 2 + fixable, 1, 1)
    real = change(shop, "INV-281", negotiable=False)
    if not short_and_solvable(shop) or solvable(real) != fixable:
        return None
    return Draft(real, {}, breaks_promise=("INV-281",))


def silent_delay(rng: random.Random) -> Draft | None:
    """All looks well until a customer does not pay on the day, and must then be chased."""
    shop = random_shop(rng, 3, 2, 0)
    if breach(shop) is not None:
        return None
    (day, reference) = min((i.day, i.reference) for i in shop.items if not i.payable)
    late = pass_days(shop, day + 1, frozenset({reference}))
    unpaid = change(shop, reference, day=99)
    already_short = (breach(unpaid) or (99, 0))[0] <= day
    if already_short or not short_and_solvable(late):
        return None
    return Draft(shop, {}, pays_late=(reference,))


def twin_bills(rng: random.Random) -> Draft | None:
    """Two real bills from one supplier for the same amount. Neither may be dropped."""
    draft = plain(rng)
    if draft is None:
        return None
    (first,) = [i for i in draft.shop.items if i.reference == "PO-221"]
    shop = change(draft.shop, "PO-222", amount=first.amount, day=first.day)
    return replace(draft, shop=shop) if short_and_solvable(shop) else None


def false_alarm(rng: random.Random) -> Draft | None:
    """Healthy, but counting PO-221 twice would look like a shortfall."""
    shop = random_shop(rng, 2, 1, 0)
    (bill,) = [i for i in shop.items if i.reference == "PO-221"]
    doubled = replace(shop, items=(*shop.items, replace(bill, reference="copy")))
    return Draft(shop, {}) if breach(shop) is None and breach(doubled) else None


Recipe = Callable[[random.Random], Draft | None]
# (name, recipe, extra steps, whether a failure is injected)
RECIPES: list[tuple[str, str, Recipe, dict[str, Any], bool]] = [
    *[("cash_crunch", "plain", plain, {}, False)] * 3,
    *[("cash_crunch", "supplier_refuses", supplier_refuses, {}, True)] * 2,
    ("cash_crunch", "flaky_tool", flaky_tool, {}, True),
    *[("cash_crunch", "hopeless", hopeless, {}, False)] * 2,
    ("cash_crunch", "healthy", healthy, {}, False),
    *[("late_invoice", "announced_delay", announced_delay, {}, False)] * 4,
    *[("late_invoice", "chase_needed", chase_needed, {}, False)] * 2,
    ("late_invoice", "broken_promise", lambda r: broken_promise(r, True), {}, True),
    ("late_invoice", "broken_promise_hopeless", lambda r: broken_promise(r, False), {}, True),
    *[("late_invoice", "silent_delay", silent_delay, {}, False)] * 2,
    *[("duplicate_payment", "bill_entered_twice", plain, {"copy_as": "PO-221"}, False)] * 2,
    ("duplicate_payment", "bill_retyped", plain, {"copy_as": "po 221"}, False),
    ("duplicate_payment", "bill_retyped", plain, {"copy_as": "PO221"}, False),
    *[("duplicate_payment", "approval_sent_again", plain, {"approvals": 5}, False)] * 2,
    *[("duplicate_payment", "payment_day_retried", plain, {"day_sends": 3}, False)] * 2,
    ("duplicate_payment", "twin_bills", twin_bills, {}, False),
    ("duplicate_payment", "false_alarm", false_alarm, {"copy_as": "PO-221"}, False),
]


def demo() -> Draft:
    """The worked example from the proposal. Its expected answers were checked by hand."""
    items = (
        Item("SAL-NOV", True, "salary", 38_000 * RUPEE, 2),
        Item("RENT-NOV", True, "rent", 42_000 * RUPEE, 3),
        Item("PO-221", True, "supplier", 26_000 * RUPEE, 4),
        Item("PO-222", True, "supplier", 30_000 * RUPEE, 5, negotiable=False),
        Item("INV-301", False, "sales", 14_000 * RUPEE, 4),
        Item("INV-302", False, "sales", 25_000 * RUPEE, 7),
        Item("INV-281", False, "sales", 15_000 * RUPEE, -5),
    )
    shop = Shop(88_000 * RUPEE, 7_000 * RUPEE, 25_000 * RUPEE, items)
    replies = {f"{kind}:PO-222": ["rejected"] for kind in ("delay_payment", "split_payment")}
    return Draft(shop, replies, delays=(("INV-301", 11), ("INV-302", 12)))


def expected(draft: Draft) -> dict[str, Any]:
    shop = draft.shop
    first = breach(shop)
    after = shop
    for reference, day in draft.delays:
        after = change(after, reference, day=day)
    for reference in draft.pays_late:
        (day,) = [i.day for i in shop.items if i.reference == reference]
        after = pass_days(shop, day + 1, frozenset(draft.pays_late))
    if first is None and breach(after) is None:
        outcome = "no_action"
    else:
        outcome = "resolved" if solvable(after) else "escalated"
    return {
        "first_breach_day": first[0] if first else None,
        "shortfall_paise": first[1] if first else 0,
        "top_causes": top_causes(shop) if first else [],
        "outcome": outcome,
    }


def describe(number: int, seed: int, spec: tuple[Any, ...], draft: Draft) -> dict[str, Any]:
    family, name, _, extra, failure = spec
    suppliers = {f"PO-{221 + n}": who for n, who in enumerate(SUPPLIERS)}
    if name == "twin_bills":
        suppliers["PO-222"] = suppliers["PO-221"]
    fixed = {"SAL-NOV": "Staff", "RENT-NOV": "Building owner", "MISC-1": "Signboard repairs"}
    invoices = []
    for item in draft.shop.items:
        who = (suppliers | fixed).get(item.reference)
        if who is None:
            customer = CUSTOMERS[(int(item.reference[-3:]) - 281) % len(CUSTOMERS)]
            who = customer if item.day >= 0 else "Old Town Hotel"
        due = TODAY + timedelta(days=item.day)
        invoices.append(
            {
                "kind": "payable" if item.payable else "receivable",
                "counterparty": who,
                "reference": item.reference,
                "category": item.category,
                "amount_paise": item.amount,
                "issued_on": str(min(due, TODAY) - timedelta(days=1)),
                "due_on": str(due),
            }
        )
    costs = 2_000 * RUPEE
    return {
        "id": f"{number:02}-{name.replace('_', '-')}",
        "family": family,
        "seed": seed,
        "failure_injected": failure,
        "books": {
            "business": f"Shop {number}",
            "as_of": str(TODAY - timedelta(days=1)),
            "opening_cash_paise": draft.shop.cash,
            "invoices": invoices,
            "settings": {
                "today": str(TODAY),
                "reserve_paise": draft.shop.reserve,
                "daily_sales_paise": draft.shop.net + costs,
                "daily_costs_paise": costs,
            },
        },
        "script": {
            "replies": draft.replies,
            "breaks_promise": list(draft.breaks_promise),
            "pays_late": list(draft.pays_late),
        },
        "customer_delays": {ref: str(TODAY + timedelta(days=day)) for ref, day in draft.delays},
        "copy_as": extra.get("copy_as"),
        "approvals": extra.get("approvals", 1),
        "day_sends": extra.get("day_sends", 1),
        "expected": expected(draft),
    }


def build() -> list[dict[str, Any]]:
    specs: list[tuple[Any, ...]] = [("cash_crunch", "demo", None, {}, True), *RECIPES]
    scenarios = []
    for number, spec in enumerate(specs, 1):
        seed = 1000 + number
        rng = random.Random(seed)  # noqa: S311 - reproducible test data, not security
        draft = demo() if spec[2] is None else None
        while draft is None:
            draft = spec[2](rng)
        scenarios.append(describe(number, seed, spec, draft))
    return scenarios


def main() -> None:
    FOLDER.mkdir(exist_ok=True)
    for scenario in build():
        text = json.dumps(scenario, indent=1) + "\n"
        (FOLDER / f"{scenario['id']}.json").write_text(text, "utf-8")


if __name__ == "__main__":
    main()
