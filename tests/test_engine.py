from datetime import date, timedelta
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from liquidity_agent.db import Database
from liquidity_agent.engine import Action, causes, forecast, plan_id, plans, rule_violations
from liquidity_agent.importer import load_books
from liquidity_agent.ledger import Ledger
from liquidity_agent.models import (
    DueDateIn,
    Invoice,
    Position,
    PromiseIn,
    Settings,
    SettlementIn,
)

DATA = Path(__file__).parent.parent / "data"
RUPEE = 100


def nov(day: int) -> date:
    return date(2026, 11, day)


@pytest.fixture
def shop(tmp_path: Path) -> Ledger:
    ledger = Ledger(Database(tmp_path / "shop.db"))
    ledger.import_books("i", load_books(DATA / "lakshmi.json", DATA / "lakshmi_invoices.csv"))
    return ledger


def ids(ledger: Ledger) -> dict[str, int]:
    return {invoice.reference: invoice.id for invoice in ledger.invoices()}


def lowest(position: Position, count_promises: bool = False) -> tuple[int, date]:
    result = forecast(position, count_promises=count_promises)
    return result.lowest_paise // RUPEE, result.lowest_on


# --- the worked example from the proposal ---


def test_baseline_matches_the_proposal(shop: Ledger) -> None:
    result = forecast(shop.position())
    rupees = [day.balance_paise // RUPEE for day in result.days]
    assert rupees[:8] == [95_000, 102_000, 71_000, 36_000, 31_000, 8_000, 15_000, 47_000]
    assert len(rupees) == 14
    assert (result.lowest_on, result.first_breach_on) == (nov(7), nov(7))
    assert result.shortfall_paise == 17_000 * RUPEE


def test_plans_a_and_b_match_the_proposal(shop: Ledger) -> None:
    found = plans(shop.position())
    summary = [
        [(a.kind, a.reference, a.new_date) for a in plan.actions] + [plan.after_paise // RUPEE]
        for plan in found
    ]
    assert summary == [
        [("delay_payment", "PO-221", nov(13)), 34_000],
        [("delay_payment", "VW-118", nov(14)), 31_000],
        # Not in the proposal: paying half of each supplier bill now also works.
        [("split_payment", "PO-221", nov(13)), ("split_payment", "VW-118", nov(14)), 36_000],
    ]


def test_the_whole_story_matches_the_proposal(shop: Ledger) -> None:
    invoice = ids(shop)
    shop.move_due_date("a", invoice["PO-221"], DueDateIn(due_on=nov(13)))
    assert lowest(shop.position()) == (34_000, nov(7))
    assert plans(shop.position()) == []

    shop.move_due_date("reddy", invoice["INV-301"], DueDateIn(due_on=nov(13)))
    shop.move_due_date("sharma", invoice["INV-302"], DueDateIn(due_on=nov(14)))
    assert lowest(shop.position()) == (20_000, nov(7))

    offered = {plan.actions[0].kind: plan for plan in plans(shop.position())}
    assert offered["split_payment"].after_paise == 35_000 * RUPEE

    # The supplier rejects the split, so that bill is off the table.
    (chase,) = plans(shop.position(), exclude={invoice["VW-118"]})
    assert [(a.kind, a.reference, a.new_date) for a in chase.actions] == [
        ("chase_receivable", "INV-287", nov(6))
    ]

    shop.record_promise("promise", invoice["INV-287"], PromiseIn(promised_on=nov(6)))
    assert lowest(shop.position()) == (20_000, nov(7))
    assert lowest(shop.position(), count_promises=True) == (35_000, nov(7))

    shop.settle_invoice("receipt", invoice["INV-287"], SettlementIn(occurred_on=nov(6)))
    assert forecast(shop.position()).lowest_paise == 35_000 * RUPEE


def test_causes_are_ranked_by_how_much_they_matter(shop: Ledger) -> None:
    found = [(c.reference, c.improvement_paise // RUPEE) for c in causes(shop.position())]
    assert found == [
        ("RENT-NOV", 42_000),
        ("SAL-NOV", 38_000),
        ("PO-221", 26_000),
        ("VW-118", 23_000),
        ("INV-287", 15_000),
    ]
    shop.move_due_date("a", ids(shop)["PO-221"], DueDateIn(due_on=nov(13)))
    assert causes(shop.position()) == []


# --- owner rules ---


def action(position: Position, reference: str, **change: object) -> Action:
    (invoice,) = [i for i in position.invoices if i.reference == reference]
    base: dict[str, object] = {
        "kind": "delay_payment",
        "invoice_id": invoice.id,
        "reference": reference,
        "counterparty": invoice.counterparty,
        "amount_paise": invoice.amount_paise,
        "new_date": invoice.due_on + timedelta(days=7),
    }
    return Action.model_validate({**base, **change})


@pytest.mark.parametrize(
    ("reference", "change", "problem"),
    [
        ("RENT-NOV", {}, "rent is never delayed"),
        ("SAL-NOV", {}, "salary is never delayed"),
        ("PO-221", {"new_date": nov(14)}, "more than 7 days"),
        ("PO-221", {"new_date": nov(6)}, "not later"),
        ("PO-221", {"new_date": nov(1)}, "in the past"),
        ("PO-221", {"amount_paise": 1}, "does not match"),
        ("PO-221", {"kind": "split_payment"}, "does not match"),
        ("PO-221", {"kind": "defer_expense"}, "wrong action"),
        ("INV-301", {}, "only a bill"),
        ("INV-301", {"kind": "chase_receivable"}, "only an overdue"),
        ("INV-287", {"kind": "chase_receivable", "new_date": nov(6)}, "below the reserve"),
        ("INV-287", {"kind": "chase_receivable", "amount_paise": 9**9}, "does not match"),
        ("PO-221", {"invoice_id": 99}, "not open"),
    ],
)
def test_rule_breaking_actions_are_named(
    shop: Ledger, reference: str, change: dict[str, object], problem: str
) -> None:
    position = shop.position()
    assert any(
        problem in v for v in rule_violations(position, [action(position, reference, **change)])
    )


def test_action_counts_are_limited(shop: Ledger) -> None:
    position = shop.position()
    good = action(position, "PO-221")
    assert rule_violations(position, [good]) == []
    assert rule_violations(position, []) == ["a plan has 1 to 2 actions"]
    assert "a plan may change each invoice only once" in rule_violations(position, [good, good])
    with pytest.raises(ValueError, match="only once"):
        forecast(position, [good, good])
    with pytest.raises(ValueError, match="not open"):
        forecast(position, [action(position, "PO-221", invoice_id=99)])


def test_repeated_delays_cannot_creep_past_the_limit(shop: Ledger) -> None:
    po221 = ids(shop)["PO-221"]
    shop.move_due_date("a", po221, DueDateIn(due_on=nov(10)))
    position = shop.position()
    late = action(position, "PO-221", new_date=nov(14))
    assert any("more than 7 days" in v for v in rule_violations(position, [late]))


def test_version_and_plan_id_follow_the_numbers(shop: Ledger) -> None:
    before = shop.position()
    assert before.version == shop.position().version
    shop.move_due_date("a", ids(shop)["INV-301"], DueDateIn(due_on=nov(8)))
    after = shop.position()
    assert after.version != before.version
    moves = [action(before, "PO-221")]
    assert plan_id(before.version, moves) != plan_id(after.version, moves)


# --- against an independent calculation ---

START = date(2026, 11, 2)


@st.composite
def positions(draw: st.DrawFn) -> Position:
    invoices = []
    for number in range(1, draw(st.integers(0, 6)) + 1):
        category = draw(st.sampled_from(["supplier", "supplier", "rent", "other", "sales"]))
        due = START + timedelta(days=draw(st.integers(-5, 16)))
        invoices.append(
            Invoice.model_validate(
                {
                    "id": number,
                    "kind": "receivable" if category == "sales" else "payable",
                    "counterparty": "C",
                    "reference": f"R{number}",
                    "category": category,
                    "amount_paise": draw(st.integers(1, 5_000)),
                    "issued_on": START - timedelta(days=30),
                    "due_on": due,
                    "status": "open",
                    "accrual_txn_id": number,
                    "settlement_txn_id": None,
                    "original_due_on": None,
                    "promised_on": None,
                    "void_txn_id": None,
                }
            )
        )
    return Position(
        settings=Settings(
            today=START,
            reserve_paise=draw(st.integers(0, 3_000)),
            daily_sales_paise=draw(st.integers(0, 600)),
            daily_costs_paise=draw(st.integers(0, 600)),
        ),
        cash_paise=draw(st.integers(0, 10_000)),
        invoices=invoices,
    )


def oracle(position: Position, moves: dict[int, tuple[int, int]], days: int) -> list[int]:
    """Plain day-by-day arithmetic. `moves` maps invoice id to (day number, amount moved)."""
    balances, cash = [], position.cash_paise
    for n in range(days):
        cash += position.settings.daily_sales_paise - position.settings.daily_costs_paise
        for invoice in position.invoices:
            due = (invoice.due_on - START).days
            moved_to, moved = moves.get(invoice.id, (None, 0))
            if invoice.kind == "payable":
                if n == max(due, 0):
                    cash -= invoice.amount_paise - moved
                if n == moved_to:
                    cash -= moved
            elif n == (due if moved_to is None else moved_to):
                cash += invoice.amount_paise
        balances.append(cash)
    return balances


@settings(max_examples=300, deadline=None)
@given(position=positions())
def test_engine_agrees_with_an_independent_oracle(position: Position) -> None:
    expected = oracle(position, {}, 14)
    result = forecast(position)
    assert [day.balance_paise for day in result.days] == expected
    reserve = position.settings.reserve_paise
    assert (result.first_breach_on is not None) == (min(expected) < reserve)

    invoices = {invoice.id: invoice for invoice in position.invoices}
    found = plans(position, limit=None)
    assert not (found and min(expected) >= reserve)
    for plan in found:
        moves = {a.invoice_id: ((a.new_date - START).days, a.amount_paise) for a in plan.actions}
        after = oracle(position, moves, max([14] + [day + 1 for day, _ in moves.values()]))
        assert min(after) == plan.after_paise >= reserve
        assert not {invoices[i].category for i in moves} & {"rent", "salary"}
        for a in plan.actions:
            if invoices[a.invoice_id].kind == "payable":
                assert a.new_date <= invoices[a.invoice_id].due_on + timedelta(days=7)
