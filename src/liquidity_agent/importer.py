"""Load a business from JSON, with its invoices inline or in a CSV file.

uv run liquidity-import data/lakshmi.json --invoices data/lakshmi_invoices.csv
"""

import argparse
import csv
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .db import Database
from .ledger import Ledger, LedgerError
from .models import BooksIn

_RUPEES = re.compile(r"([0-9]+)(?:\.([0-9]{1,2}))?")


def rupees_to_paise(text: str) -> int:
    """Convert '26000' or '26000.50' exactly. Anything ambiguous is refused, never rounded."""
    match = _RUPEES.fullmatch(text.strip())
    if match is None:
        raise ValueError(f"{text!r} is not an amount in rupees with at most 2 decimals")
    return int(match[1]) * 100 + int((match[2] or "").ljust(2, "0"))


def load_books(books: Path, invoices: Path | None = None) -> BooksIn:
    raw: dict[str, Any] = json.loads(books.read_text("utf-8"))
    rows = [dict(row) for row in raw.pop("invoices", [])]
    if invoices is not None:
        with invoices.open(encoding="utf-8", newline="") as file:
            rows += list(csv.DictReader(file))
    for row in rows:
        row["amount_paise"] = rupees_to_paise(str(row.pop("amount_rupees", "")))
    if "settings" in raw:
        raw["settings"] = {
            (f"{name.removesuffix('_rupees')}_paise" if name.endswith("_rupees") else name): (
                rupees_to_paise(str(value)) if name.endswith("_rupees") else value
            )
            for name, value in raw["settings"].items()
        }
    opening = rupees_to_paise(str(raw.pop("opening_cash_rupees", "")))
    return BooksIn.model_validate({**raw, "opening_cash_paise": opening, "invoices": rows})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Import a business into an empty ledger.")
    parser.add_argument("books", type=Path)
    parser.add_argument("--invoices", type=Path, help="CSV of invoices")
    parser.add_argument("--db", default=os.environ.get("DATABASE_PATH", "liquidity.db"))
    args = parser.parse_args(argv)
    try:
        books = load_books(args.books, args.invoices)
        # The key comes from the content, so running the same import twice changes nothing.
        key = "import:" + hashlib.sha256(books.model_dump_json().encode()).hexdigest()
        written = Ledger(Database(args.db)).import_books(key, books)
    except (OSError, ValueError, ValidationError, LedgerError) as error:
        print(f"import failed, nothing was written: {error}", file=sys.stderr)
        return 1
    verb = "already imported" if written.replayed else "imported"
    print(f"{verb}: {books.business}, {len(written.value.invoice_ids)} invoices")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
