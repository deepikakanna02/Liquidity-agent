from datetime import date, timedelta
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from liquidity_agent.db import Database
from liquidity_agent.ledger import Conflict, Invalid, KeyReused, Ledger, NotFound
from liquidity_agent.models import (
    AccountIn,
    InvoiceIn,
    Line,
    ReversalIn,
    SettlementIn,
    TransactionIn,
)

from .conftest import DAY, bill, journal

PAY = SettlementIn(occurred_on=DAY)
UNDO = ReversalIn(occurred_on=DAY, reason="mistake")


def cash(ledger: Ledger) -> int:
    return ledger.balance("1000").balance_paise


def test_balances_are_positive_on_each_accounts_normal_side(ledger: Ledger) -> None:
    ledger.post("sale", journal("1000", "4000", 500))
    ledger.post("rent", journal("5100", "1000", 200))
    got = {b.account: b.balance_paise for b in ledger.trial_balance().accounts if b.balance_paise}
    assert got == {"1000": 100_300, "3000": 100_000, "4000": 500, "5100": 200}


def test_balance_as_of_a_date_ignores_later_transactions(ledger: Ledger) -> None:
    ledger.post("later", journal("1000", "4000", 500, DAY + timedelta(days=1)))
    assert ledger.balance("1000", DAY).balance_paise == 100_000
    assert ledger.balance("1000", DAY - timedelta(days=1)).balance_paise == 0
    assert cash(ledger) == 100_500


def test_unbalanced_transaction_is_refused(ledger: Ledger) -> None:
    lines = [
        Line(account="1000", side="debit", amount_paise=100),
        Line(account="4000", side="credit", amount_paise=99),
    ]
    with pytest.raises(Invalid, match="differ by 1 paise"):
        ledger.post("k", TransactionIn(occurred_on=DAY, description="x", lines=lines))
    assert len(ledger.transactions()) == 1


def test_unknown_account_is_refused(ledger: Ledger) -> None:
    with pytest.raises(NotFound, match="9999"):
        ledger.post("k", journal("1000", "9999", 1))
    with pytest.raises(NotFound):
        ledger.balance("9999")
    with pytest.raises(NotFound):
        ledger.transaction(999)


def test_cash_can_reach_zero_but_not_go_below(ledger: Ledger) -> None:
    ledger.post("all", journal("5000", "1000", 100_000))
    with pytest.raises(Conflict, match="insufficient funds"):
        ledger.post("more", journal("5000", "1000", 1))
    assert cash(ledger) == 0


def test_manual_journals_cannot_touch_control_accounts(ledger: Ledger) -> None:
    for debit, credit in (("1100", "4000"), ("5000", "2000")):
        with pytest.raises(Invalid, match="only be changed through invoices"):
            ledger.post("k", journal(debit, credit, 1))


# --- idempotency ---


def test_retry_returns_the_first_response_and_moves_money_once(ledger: Ledger) -> None:
    request = journal("5100", "1000", 300)
    first = ledger.post("k", request)
    again = [ledger.post("k", request) for _ in range(5)]
    assert not first.replayed
    assert all(w.replayed and w.value == first.value for w in again)
    assert cash(ledger) == 99_700


def test_same_key_for_a_different_request_is_refused(ledger: Ledger) -> None:
    ledger.post("k", journal("5100", "1000", 300))
    with pytest.raises(KeyReused):
        ledger.post("k", journal("5100", "1000", 301))
    with pytest.raises(KeyReused):
        ledger.create_invoice("k", bill())
    assert cash(ledger) == 99_700


def test_same_key_cannot_settle_a_different_invoice(ledger: Ledger) -> None:
    one = ledger.create_invoice("a", bill("A", 100)).value
    two = ledger.create_invoice("b", bill("B", 100)).value
    ledger.settle_invoice("pay", one.id, PAY)
    with pytest.raises(KeyReused):
        ledger.settle_invoice("pay", two.id, PAY)
    assert ledger.invoice(two.id).status == "open"


def test_a_failed_write_does_not_use_up_its_key(ledger: Ledger) -> None:
    request = journal("5000", "1000", 150_000)
    with pytest.raises(Conflict, match="insufficient funds"):
        ledger.post("k", request)
    ledger.post("top-up", journal("1000", "3000", 100_000))
    assert not ledger.post("k", request).replayed
    assert cash(ledger) == 50_000


@pytest.mark.parametrize("key", ["", "  ", "x" * 201])
def test_bad_keys_are_refused(ledger: Ledger, key: str) -> None:
    with pytest.raises(Invalid):
        ledger.post(key, journal("1000", "4000", 1))


# --- invoices ---


def test_paying_a_bill_moves_cash_once_even_under_a_new_key(ledger: Ledger) -> None:
    invoice = ledger.create_invoice("bill", bill(paise=40_000)).value
    assert cash(ledger) == 100_000
    assert ledger.balance("2000").balance_paise == 40_000

    paid = ledger.settle_invoice("pay-1", invoice.id, PAY).value
    assert paid.status == "settled"
    with pytest.raises(Conflict, match="already settled"):
        ledger.settle_invoice("pay-2", invoice.id, PAY)
    assert cash(ledger) == 60_000
    assert ledger.balance("2000").balance_paise == 0


def test_receivable_becomes_cash_only_when_settled(ledger: Ledger) -> None:
    due = InvoiceIn(
        kind="receivable",
        counterparty="Reddy",
        reference="INV-1",
        category="sales",
        amount_paise=700,
        issued_on=DAY,
        due_on=DAY,
    )
    invoice = ledger.create_invoice("inv", due).value
    assert (cash(ledger), ledger.balance("1100").balance_paise) == (100_000, 700)
    ledger.settle_invoice("receipt", invoice.id, PAY)
    assert (cash(ledger), ledger.balance("1100").balance_paise) == (100_700, 0)
    assert ledger.balance("4000").balance_paise == 700


def test_the_same_bill_cannot_be_entered_twice(ledger: Ledger) -> None:
    ledger.create_invoice("a", bill("PO-221"))
    with pytest.raises(Conflict, match="already exists"):
        ledger.create_invoice("b", bill("PO-221", paise=999))
    assert ledger.balance("2000").balance_paise == 2_600_000


@pytest.mark.parametrize(
    ("reference", "duplicate"),
    [
        ("po 221", True),
        ("PO221", True),
        ("PO_221", True),
        ("PO--221", True),
        ("PO-222", False),
        ("PO-2-21", False),
        ("PO-221/1", False),
    ],
)
def test_a_retyped_bill_is_still_the_same_bill(
    ledger: Ledger, reference: str, duplicate: bool
) -> None:
    ledger.create_invoice("a", bill("PO-221", 100))
    if duplicate:
        with pytest.raises(Conflict, match="already exists"):
            ledger.create_invoice("b", bill(reference, 100))
    else:
        ledger.create_invoice("b", bill(reference, 100))
    other = bill(reference, 100).model_copy(update={"counterparty": "Someone else"})
    ledger.create_invoice("c", other)


def test_unaffordable_bill_stays_open(ledger: Ledger) -> None:
    invoice = ledger.create_invoice("bill", bill(paise=100_001)).value
    with pytest.raises(Conflict, match="insufficient funds"):
        ledger.settle_invoice("pay", invoice.id, PAY)
    assert ledger.invoice(invoice.id).status == "open"
    assert cash(ledger) == 100_000


def test_invoice_dates_and_ids_are_checked(ledger: Ledger) -> None:
    invoice = ledger.create_invoice("bill", bill(paise=1)).value
    with pytest.raises(Invalid):
        ledger.settle_invoice("p", invoice.id, SettlementIn(occurred_on=DAY - timedelta(days=1)))
    with pytest.raises(NotFound):
        ledger.settle_invoice("p", 999, PAY)


def test_invoice_filters(ledger: Ledger) -> None:
    paid = ledger.create_invoice("a", bill("A", 1)).value
    ledger.create_invoice("b", bill("B", 1))
    ledger.settle_invoice("p", paid.id, PAY)
    assert [i.reference for i in ledger.invoices("payable", "open")] == ["B"]
    assert [i.reference for i in ledger.invoices(status="settled")] == ["A"]
    assert ledger.invoices("receivable") == []


# --- reversals and accounts ---


def test_reversal_restores_the_balance_and_happens_once(ledger: Ledger) -> None:
    txn = ledger.post("rent", journal("5100", "1000", 300)).value
    reversal = ledger.reverse("undo", txn.id, UNDO).value
    assert cash(ledger) == 100_000
    assert ledger.reverse("undo", txn.id, UNDO).replayed
    with pytest.raises(Conflict, match="already reversed"):
        ledger.reverse("undo-2", txn.id, UNDO)
    with pytest.raises(Conflict, match="cannot be reversed"):
        ledger.reverse("undo-3", reversal.id, UNDO)
    assert cash(ledger) == 100_000


def test_reversal_cannot_predate_the_original_or_bypass_an_invoice(ledger: Ledger) -> None:
    txn = ledger.post("rent", journal("5100", "1000", 300)).value
    early = ReversalIn(occurred_on=DAY - timedelta(days=1), reason="x")
    with pytest.raises(Invalid):
        ledger.reverse("u", txn.id, early)
    invoice = ledger.create_invoice("bill", bill()).value
    with pytest.raises(Invalid, match="through invoices"):
        ledger.reverse("u", invoice.accrual_txn_id, UNDO)


def test_new_account_can_be_used_and_not_duplicated(ledger: Ledger) -> None:
    ledger.create_account("a", AccountIn(code="5400", name="Transport", type="expense"))
    ledger.post("k", journal("5400", "1000", 10))
    assert ledger.balance("5400").balance_paise == 10
    with pytest.raises(Conflict):
        ledger.create_account("b", AccountIn(code="5400", name="Again", type="asset"))


# --- any sequence of operations ---

STEP = st.tuples(
    st.sampled_from(["sale", "expense", "bill", "invoice", "settle", "reverse", "retry"]),
    st.integers(min_value=1, max_value=60_000),
)


@settings(max_examples=60, deadline=None)
@given(steps=st.lists(STEP, max_size=15))
def test_books_always_balance(
    tmp_path_factory: pytest.TempPathFactory, steps: list[tuple[str, int]]
) -> None:
    ledger = Ledger(Database(tmp_path_factory.mktemp("h") / "l.db"))
    expected_cash = 0
    last: tuple[str, TransactionIn] | None = None
    for n, (action, amount) in enumerate(steps):
        key = f"k{n}"
        try:
            if action in ("sale", "expense"):
                pair = ("1000", "4000") if action == "sale" else ("5900", "1000")
                ledger.post(key, journal(*pair, amount))
                expected_cash += amount if action == "sale" else -amount
                last = (key, journal(*pair, amount))
            elif action == "retry" and last:
                assert ledger.post(*last).replayed
            elif action in ("bill", "invoice"):
                kind, category = (
                    ("payable", "supplier") if action == "bill" else ("receivable", "sales")
                )
                request = bill(key, amount).model_copy(update={"kind": kind, "category": category})
                ledger.create_invoice(key, request)
            elif action == "settle":
                target = ledger.invoices()[amount % max(len(ledger.invoices()), 1) :][:1]
                for invoice in target:
                    ledger.settle_invoice(key, invoice.id, PAY)
                    sign = -1 if invoice.kind == "payable" else 1
                    expected_cash += sign * invoice.amount_paise
            elif action == "reverse":
                txns = ledger.transactions()
                for txn in txns[amount % max(len(txns), 1) :][:1]:
                    ledger.reverse(key, txn.id, UNDO)
                    for line in txn.lines:
                        if line.account == "1000":
                            sign = -1 if line.side == "debit" else 1
                            expected_cash += sign * line.amount_paise
        except (Conflict, Invalid):
            pass  # A refused step must leave no trace, which the checks below would show.

        assert ledger.trial_balance().balanced
        assert cash(ledger) == expected_cash >= 0
        for kind, control in (("payable", "2000"), ("receivable", "1100")):
            still_open = [i for i in ledger.invoices(status="open") if i.kind == kind]
            assert ledger.balance(control).balance_paise == sum(i.amount_paise for i in still_open)


def test_reopening_the_file_keeps_the_books(tmp_path: Path) -> None:
    path = tmp_path / "l.db"
    Ledger(Database(path)).post("k", journal("1000", "3000", 5, date(2026, 1, 1)))
    reopened = Ledger(Database(path))
    assert cash(reopened) == 5
    assert reopened.post("k", journal("1000", "3000", 5, date(2026, 1, 1))).replayed
