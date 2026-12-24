import json
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from liquidity_agent.db import Database
from liquidity_agent.importer import main, rupees_to_paise
from liquidity_agent.ledger import Ledger
from liquidity_agent.models import InvoiceIn

DATA = Path(__file__).parent.parent / "data"


@pytest.mark.parametrize(
    ("text", "paise"), [("0", 0), ("26000", 2_600_000), ("0.1", 10), ("19.99", 1999), (" 5 ", 500)]
)
def test_rupees_convert_exactly(text: str, paise: int) -> None:
    assert rupees_to_paise(text) == paise


@pytest.mark.parametrize("text", ["", "1.999", "-5", "1e3", "1,000", "₹5", "nan", ".5", "५"])
def test_ambiguous_amounts_are_refused(text: str) -> None:
    with pytest.raises(ValueError, match="not an amount"):
        rupees_to_paise(text)


def test_import_command_is_repeatable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = str(tmp_path / "l.db")
    args = [str(DATA / "lakshmi.json"), "--invoices", str(DATA / "lakshmi_invoices.csv")]
    assert main([*args, "--db", db]) == 0
    assert main([*args, "--db", db]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "imported: Lakshmi Provision Stores, 6 invoices",
        "already imported: Lakshmi Provision Stores, 6 invoices",
    ]
    assert Ledger(Database(db)).balance("1000").balance_paise == 8_800_000


def test_one_bad_row_imports_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    row = {
        "kind": "payable",
        "counterparty": "A",
        "reference": "1",
        "category": "supplier",
        "amount_rupees": "5",
        "issued_on": "2026-11-01",
        "due_on": "2026-11-02",
    }
    books = {
        "business": "Shop",
        "as_of": "2026-11-01",
        "opening_cash_rupees": "10",
        "invoices": [row, row],
    }
    path = tmp_path / "books.json"
    path.write_text(json.dumps(books))
    db = str(tmp_path / "l.db")
    assert main([str(path), "--db", db]) == 1
    assert "already exists" in capsys.readouterr().err
    ledger = Ledger(Database(db))
    assert ledger.transactions() == []
    assert ledger.invoices() == []


@pytest.mark.parametrize(
    "change",
    [{"category": "sales"}, {"kind": "receivable"}, {"due_on": date(2026, 10, 1)}, {"extra": 1}],
)
def test_inconsistent_invoices_are_refused(change: dict[str, object]) -> None:
    good: dict[str, object] = {
        "kind": "payable",
        "counterparty": "A",
        "reference": "1",
        "category": "supplier",
        "amount_paise": 5,
        "issued_on": date(2026, 11, 1),
        "due_on": date(2026, 11, 2),
    }
    InvoiceIn.model_validate(good)
    with pytest.raises(ValidationError):
        InvoiceIn.model_validate({**good, **change})
