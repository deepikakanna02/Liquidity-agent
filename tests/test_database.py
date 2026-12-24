"""The database refuses bad writes on its own, even from SQL that skips the Python code."""

import sqlite3
from pathlib import Path

import pytest

from liquidity_agent.db import Database
from liquidity_agent.ledger import Ledger
from liquidity_agent.models import SettlementIn

from .conftest import DAY, bill, journal

INSERT_TXN = (
    "INSERT INTO transactions (id, occurred_on, description, created_at)"
    " VALUES (50, '2026-11-02', 'raw', 'now')"
)
INSERT_ENTRY = "INSERT INTO entries (transaction_id, account_id, amount_paise) VALUES (50, ?, ?)"
SEAL = "UPDATE transactions SET sealed = 1 WHERE id = 50"


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        ([], "at least two entries"),
        ([(1, 5)], "at least two entries"),
        ([(1, 5), (5, -4)], "do not balance"),
        ([(6, 100_001), (1, -100_001)], "insufficient funds"),
    ],
)
def test_bad_transaction_cannot_be_sealed(
    ledger: Ledger, entries: list[tuple[int, int]], message: str
) -> None:
    with ledger.db.write() as conn:
        conn.execute(INSERT_TXN)
        conn.executemany(INSERT_ENTRY, entries)
        with pytest.raises(sqlite3.IntegrityError, match=message):
            conn.execute(SEAL)
    assert len(ledger.transactions()) == 1


def test_unsealed_transaction_never_counts(ledger: Ledger) -> None:
    with ledger.db.write() as conn:
        conn.execute(INSERT_TXN)
        conn.execute(INSERT_ENTRY, (1, 5))
    assert ledger.balance("1000").balance_paise == 100_000
    assert ledger.trial_balance().balanced
    assert len(ledger.transactions()) == 1


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE entries SET amount_paise = 1",
        "DELETE FROM entries",
        "INSERT INTO entries (transaction_id, account_id, amount_paise) VALUES (1, 1, 5)",
        "INSERT OR REPLACE INTO entries SELECT * FROM entries",
        "UPDATE transactions SET description = 'x'",
        "UPDATE transactions SET sealed = 0",
        "DELETE FROM transactions",
        "INSERT INTO transactions (occurred_on, description, created_at, sealed)"
        " VALUES ('2026-11-02', 'x', 'now', 1)",
        "INSERT OR REPLACE INTO transactions (id, occurred_on, description, created_at)"
        " VALUES (1, '2026-11-02', 'x', 'now')",
        "UPDATE accounts SET type = 'income'",
        "DELETE FROM accounts",
        "UPDATE invoices SET amount_paise = 1",
        "UPDATE invoices SET settlement_txn_id = NULL",
        "DELETE FROM invoices",
        "UPDATE idempotency_keys SET request_hash = 'x'",
        "DELETE FROM idempotency_keys",
        "INSERT OR REPLACE INTO idempotency_keys SELECT * FROM idempotency_keys",
    ],
)
def test_history_cannot_be_rewritten(ledger: Ledger, sql: str) -> None:
    invoice = ledger.create_invoice("bill", bill(paise=100)).value
    ledger.settle_invoice("pay", invoice.id, SettlementIn(occurred_on=DAY))
    before = ledger.trial_balance()
    with pytest.raises(sqlite3.IntegrityError), ledger.db.write() as conn:
        conn.execute(sql)
    assert ledger.trial_balance() == before


def test_memory_and_unknown_versions_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="use a file"):
        Database(":memory:")
    path = tmp_path / "future.db"
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA user_version = 99")
    conn.close()
    with pytest.raises(RuntimeError, match="99"):
        Database(path)


def test_a_read_sees_one_snapshot(ledger: Ledger) -> None:
    with ledger.db.read() as conn:
        count = "SELECT COUNT(*) FROM transactions"
        before = conn.execute(count).fetchone()[0]
        ledger.post("during", journal("1000", "4000", 1))
        assert conn.execute(count).fetchone()[0] == before
    assert len(ledger.transactions()) == before + 1
