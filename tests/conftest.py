from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from liquidity_agent.api import create_app
from liquidity_agent.db import Database
from liquidity_agent.importer import load_books
from liquidity_agent.ledger import Ledger
from liquidity_agent.models import InvoiceIn, Line, TransactionIn
from liquidity_agent.policy import RulePolicy

DAY = date(2026, 11, 2)
TOKEN = "test-owner-token"  # noqa: S105
DATA = Path(__file__).parent.parent / "data"


def journal(debit: str, credit: str, paise: int, day: date = DAY) -> TransactionIn:
    return TransactionIn(
        occurred_on=day,
        description="test",
        lines=[
            Line(account=debit, side="debit", amount_paise=paise),
            Line(account=credit, side="credit", amount_paise=paise),
        ],
    )


def bill(reference: str = "PO-1", paise: int = 2_600_000) -> InvoiceIn:
    return InvoiceIn(
        kind="payable",
        counterparty="Balaji",
        reference=reference,
        category="supplier",
        amount_paise=paise,
        issued_on=DAY,
        due_on=DAY,
    )


@pytest.fixture
def ledger(tmp_path: Path) -> Ledger:
    """A ledger holding ₹1,000 in cash."""
    ledger = Ledger(Database(tmp_path / "ledger.db"))
    ledger.post("open", journal("1000", "3000", 100_000))
    return ledger


@pytest.fixture
def shop(tmp_path: Path) -> Ledger:
    """The sample shop from the proposal."""
    ledger = Ledger(Database(tmp_path / "shop.db"))
    ledger.import_books("i", load_books(DATA / "lakshmi.json", DATA / "lakshmi_invoices.csv"))
    return ledger


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    app = create_app(str(tmp_path / "api.db"), TOKEN, RulePolicy())
    with TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        yield client
