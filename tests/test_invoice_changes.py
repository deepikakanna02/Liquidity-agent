import sqlite3
from pathlib import Path

import pytest

from liquidity_agent import db as db_module
from liquidity_agent.db import Database
from liquidity_agent.ledger import Conflict, Invalid, Ledger
from liquidity_agent.models import DueDateIn, PromiseIn, SettlementIn, SplitIn

from .conftest import DAY, bill, journal
from .test_engine import nov

PAY = SettlementIn(occurred_on=DAY)
SPLIT = SplitIn(occurred_on=DAY, first_paise=300, rest_due_on=nov(9))


def test_split_replaces_a_bill_without_changing_what_is_owed(ledger: Ledger) -> None:
    whole = ledger.create_invoice("b", bill("PO-1", 1_000)).value
    parts = ledger.split_invoice("s", whole.id, SPLIT).value
    assert [(p.reference, p.amount_paise, p.due_on) for p in (parts.first, parts.rest)] == [
        ("PO-1/1", 300, DAY),
        ("PO-1/2", 700, nov(9)),
    ]
    assert ledger.invoice(whole.id).status == "void"
    assert ledger.balance("2000").balance_paise == 1_000
    assert ledger.balance("5000").balance_paise == 1_000
    assert ledger.balance("1000").balance_paise == 100_000

    assert ledger.split_invoice("s", whole.id, SPLIT).replayed
    for key, attempt in (("s2", ledger.split_invoice), ("p", ledger.settle_invoice)):
        with pytest.raises(Conflict, match="already void"):
            attempt(key, whole.id, SPLIT if key == "s2" else PAY)  # type: ignore[arg-type]
    ledger.settle_invoice("p1", parts.first.id, PAY)
    ledger.settle_invoice("p2", parts.rest.id, PAY)
    assert ledger.balance("1000").balance_paise == 99_000
    assert ledger.balance("2000").balance_paise == 0


@pytest.mark.parametrize(
    "change", [{"first_paise": 1_000}, {"rest_due_on": DAY}, {"occurred_on": nov(1)}]
)
def test_bad_splits_change_nothing(ledger: Ledger, change: dict[str, object]) -> None:
    whole = ledger.create_invoice("b", bill("PO-1", 1_000)).value
    with pytest.raises(Invalid):
        ledger.split_invoice("s", whole.id, SPLIT.model_copy(update=change))
    assert ledger.invoices() == [whole]


def test_moving_a_date_keeps_the_original_and_drops_the_promise(ledger: Ledger) -> None:
    request = bill("INV", 50).model_copy(update={"kind": "receivable", "category": "sales"})
    invoice = ledger.create_invoice("i", request).value
    promised = ledger.record_promise("p", invoice.id, PromiseIn(promised_on=nov(5))).value
    assert (promised.promised_on, promised.status) == (nov(5), "open")
    ledger.move_due_date("m1", invoice.id, DueDateIn(due_on=nov(8)))
    moved = ledger.move_due_date("m2", invoice.id, DueDateIn(due_on=nov(9))).value
    assert (moved.due_on, moved.original_due_on, moved.promised_on) == (nov(9), DAY, None)
    assert ledger.balance("1000").balance_paise == 100_000


def test_changes_that_make_no_sense_are_refused(ledger: Ledger) -> None:
    payable = ledger.create_invoice("b", bill("PO-1", 100)).value
    with pytest.raises(Invalid):
        ledger.record_promise("p", payable.id, PromiseIn(promised_on=DAY))
    with pytest.raises(Invalid):
        ledger.move_due_date("m", payable.id, DueDateIn(due_on=nov(1)))
    sale = bill("INV", 50).model_copy(update={"kind": "receivable", "category": "sales"})
    receivable = ledger.create_invoice("i", sale).value
    with pytest.raises(Invalid):
        ledger.split_invoice("s", receivable.id, SPLIT)
    ledger.settle_invoice("pay", payable.id, PAY)
    with pytest.raises(Conflict, match="already settled"):
        ledger.move_due_date("m", payable.id, DueDateIn(due_on=nov(9)))
    with ledger.db.write() as conn, pytest.raises(sqlite3.IntegrityError, match="closed"):
        conn.execute("UPDATE invoices SET due_on = '2026-12-01' WHERE id = ?", (payable.id,))


def test_a_version_1_file_is_upgraded_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "old.db"
    monkeypatch.setattr(db_module, "SCHEMA_VERSION", 1)
    Ledger(Database(path)).post("k", journal("1000", "3000", 5))
    monkeypatch.undo()
    upgraded = Ledger(Database(path))
    assert upgraded.balance("1000").balance_paise == 5
    ledger_bill = upgraded.create_invoice("b", bill("A", 1)).value
    assert upgraded.move_due_date(
        "m", ledger_bill.id, DueDateIn(due_on=nov(9))
    ).value.due_on == nov(9)
