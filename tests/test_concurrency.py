"""Retries and races, across threads and across separate processes."""

import multiprocessing
import os
import sqlite3
import subprocess
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from liquidity_agent.db import Database
from liquidity_agent.ledger import Conflict, Ledger
from liquidity_agent.models import SettlementIn

from .conftest import DAY, bill, journal

PAY = SettlementIn(occurred_on=DAY)


def test_200_concurrent_retries_move_money_once(ledger: Ledger) -> None:
    request = journal("5100", "1000", 300)
    with ThreadPoolExecutor(20) as pool:
        results = list(pool.map(lambda _: ledger.post("same", request), range(200)))
    assert Counter(r.replayed for r in results) == {True: 199, False: 1}
    assert len({r.value.id for r in results}) == 1
    assert ledger.balance("1000").balance_paise == 99_700


def test_one_bill_paid_under_50_different_keys_is_paid_once(ledger: Ledger) -> None:
    invoice = ledger.create_invoice("bill", bill(paise=1_000)).value

    def pay(n: int) -> bool:
        try:
            ledger.settle_invoice(f"pay-{n}", invoice.id, PAY)
        except Conflict:
            return False
        return True

    with ThreadPoolExecutor(20) as pool:
        assert sum(pool.map(pay, range(50))) == 1
    assert ledger.balance("1000").balance_paise == 99_000


def test_racing_payments_cannot_overdraw_cash(ledger: Ledger) -> None:
    def spend(n: int) -> bool:
        try:
            ledger.post(f"s{n}", journal("5000", "1000", 30_000))
        except Conflict:
            return False
        return True

    with ThreadPoolExecutor(20) as pool:
        assert sum(pool.map(spend, range(40))) == 3
    assert ledger.balance("1000").balance_paise == 10_000


def test_no_distinct_write_is_lost(ledger: Ledger) -> None:
    with ThreadPoolExecutor(20) as pool:
        list(pool.map(lambda n: ledger.post(f"n{n}", journal("1000", "4000", n + 1)), range(200)))
    assert ledger.balance("4000").balance_paise == sum(range(1, 201))
    assert ledger.trial_balance().balanced


def _path(ledger: Ledger) -> str:
    assert isinstance(ledger.db, Database)
    return ledger.db.path


def _pay_from_new_process(args: tuple[str, int]) -> bool:
    path, invoice_id = args
    return Ledger(Database(path)).settle_invoice("same", invoice_id, PAY).replayed


def test_retries_from_separate_processes_pay_once(ledger: Ledger) -> None:
    invoice = ledger.create_invoice("bill", bill(paise=1_000)).value
    spawn = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(4, mp_context=spawn) as pool:
        replayed = list(pool.map(_pay_from_new_process, [(_path(ledger), invoice.id)] * 24))
    assert Counter(replayed) == {True: 23, False: 1}
    assert ledger.balance("1000").balance_paise == 99_000


def _create(path: str) -> int:
    return len(Ledger(Database(path)).accounts())


def test_processes_can_create_the_same_database_at_once(tmp_path: Path) -> None:
    spawn = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(4, mp_context=spawn) as pool:
        paths = [str(tmp_path / f"{n}.db") for n in range(40) for _ in range(4)]
        assert set(pool.map(_create, paths)) == {10}


CRASH = """
import os, sys
from datetime import date
from liquidity_agent import ledger as module
from liquidity_agent.db import Database
from liquidity_agent.models import SettlementIn

real = module._post
def post_then_die(*args, **kwargs):
    real(*args, **kwargs)
    os._exit(9)
module._post = post_then_die
module.Ledger(Database(sys.argv[1])).settle_invoice(
    "pay", int(sys.argv[2]), SettlementIn(occurred_on=date(2026, 11, 2)))
"""


def test_crash_after_posting_but_before_commit_is_safe_to_retry(ledger: Ledger) -> None:
    invoice = ledger.create_invoice("bill", bill(paise=1_000)).value
    died = subprocess.run(
        [sys.executable, "-c", CRASH, _path(ledger), str(invoice.id)], env=os.environ, check=False
    )
    assert died.returncode == 9
    assert ledger.balance("1000").balance_paise == 100_000

    assert not ledger.settle_invoice("pay", invoice.id, PAY).replayed
    assert ledger.balance("1000").balance_paise == 99_000


def test_failure_while_storing_the_key_undoes_the_money(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    invoice = ledger.create_invoice("bill", bill(paise=1_000)).value
    with ledger.db.write() as conn:
        conn.execute(
            "CREATE TRIGGER broken BEFORE INSERT ON idempotency_keys"
            " BEGIN SELECT RAISE(ABORT, 'disk trouble'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="disk trouble"):
        ledger.settle_invoice("pay", invoice.id, PAY)
    assert ledger.balance("1000").balance_paise == 100_000
    assert ledger.invoice(invoice.id).status == "open"


def test_concurrent_http_retries_pay_once(client: TestClient) -> None:
    def send(path: str, key: str, body: object) -> int:
        response = client.post(path, headers={"Idempotency-Key": key}, json=body)
        return int(response.status_code)

    opening = journal("1000", "3000", 100_000).model_dump(mode="json")
    assert send("/transactions", "open", opening) == 201
    assert send("/invoices", "bill", bill(paise=1_000).model_dump(mode="json")) == 201
    body = {"occurred_on": "2026-11-02"}
    with ThreadPoolExecutor(10) as pool:
        codes = list(pool.map(lambda _: send("/invoices/1/settlement", "pay", body), range(50)))
    assert Counter(codes) == {200: 49, 201: 1}
    assert client.get("/accounts/1000/balance").json()["balance_paise"] == 99_000
