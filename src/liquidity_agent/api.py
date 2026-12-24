"""HTTP API over the ledger."""

import os
from datetime import date
from typing import Annotated

from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.responses import JSONResponse

from . import engine
from .db import Database
from .engine import Cause, Forecast, Plan
from .ledger import Conflict, Invalid, KeyReused, Ledger, LedgerError, NotFound, Written
from .models import (
    Account,
    AccountIn,
    Balance,
    BooksIn,
    ImportResult,
    Invoice,
    InvoiceIn,
    InvoiceKind,
    InvoiceStatus,
    ReversalIn,
    Settings,
    SettlementIn,
    Transaction,
    TransactionIn,
    TrialBalance,
)

STATUS: dict[type[LedgerError], int] = {NotFound: 404, Conflict: 409, Invalid: 422, KeyReused: 422}

Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]
# Row ids are 64-bit in SQLite; a larger number would crash the driver instead of returning 422.
RowId = Annotated[int, Query(ge=0, le=2**63 - 1)]


def _ledger(request: Request) -> Ledger:
    ledger: Ledger = request.app.state.ledger
    return ledger


Books = Annotated[Ledger, Depends(_ledger)]


def _reply[T](written: Written[T], response: Response) -> T:
    """201 for a new write, 200 for a replay of an earlier one."""
    response.status_code = 200 if written.replayed else 201
    response.headers["Idempotency-Replayed"] = str(written.replayed).lower()
    return written.value


def create_app(database_path: str | None = None) -> FastAPI:
    app = FastAPI(title="Liquidity Agent", version="0.1.0")
    path = database_path or os.environ.get("DATABASE_PATH", "liquidity.db")
    app.state.ledger = Ledger(Database(path))

    @app.exception_handler(LedgerError)
    def refused(_: Request, error: LedgerError) -> JSONResponse:
        return JSONResponse(
            {"error": type(error).__name__, "detail": str(error)}, status_code=STATUS[type(error)]
        )

    @app.get("/health")
    def health(ledger: Books) -> dict[str, str]:
        with ledger.db.read() as conn:
            conn.execute("SELECT 1 FROM accounts LIMIT 1")
        return {"status": "ok"}

    @app.get("/accounts")
    def accounts(ledger: Books) -> list[Account]:
        return ledger.accounts()

    @app.post("/accounts", status_code=201)
    def create_account(ledger: Books, key: Key, body: AccountIn, response: Response) -> Account:
        return _reply(ledger.create_account(key, body), response)

    @app.get("/accounts/{code}/balance")
    def balance(ledger: Books, code: str, as_of: date | None = None) -> Balance:
        return ledger.balance(code, as_of)

    @app.get("/trial-balance")
    def trial_balance(ledger: Books, as_of: date | None = None) -> TrialBalance:
        return ledger.trial_balance(as_of)

    @app.get("/transactions")
    def transactions(
        ledger: Books,
        after_id: RowId = 0,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> list[Transaction]:
        return ledger.transactions(after_id, limit)

    @app.post("/transactions", status_code=201)
    def post(ledger: Books, key: Key, body: TransactionIn, response: Response) -> Transaction:
        return _reply(ledger.post(key, body), response)

    @app.get("/transactions/{txn_id}")
    def transaction(ledger: Books, txn_id: int) -> Transaction:
        return ledger.transaction(_known(txn_id, "transaction"))

    @app.post("/transactions/{txn_id}/reversal", status_code=201)
    def reverse(
        ledger: Books, key: Key, txn_id: int, body: ReversalIn, response: Response
    ) -> Transaction:
        return _reply(ledger.reverse(key, _known(txn_id, "transaction"), body), response)

    @app.get("/invoices")
    def invoices(
        ledger: Books,
        kind: InvoiceKind | None = None,
        status: InvoiceStatus | None = None,
    ) -> list[Invoice]:
        return ledger.invoices(kind, status)

    @app.post("/invoices", status_code=201)
    def create_invoice(ledger: Books, key: Key, body: InvoiceIn, response: Response) -> Invoice:
        return _reply(ledger.create_invoice(key, body), response)

    @app.get("/invoices/{invoice_id}")
    def invoice(ledger: Books, invoice_id: int) -> Invoice:
        return ledger.invoice(_known(invoice_id, "invoice"))

    @app.post("/invoices/{invoice_id}/settlement", status_code=201)
    def settle(
        ledger: Books, key: Key, invoice_id: int, body: SettlementIn, response: Response
    ) -> Invoice:
        return _reply(ledger.settle_invoice(key, _known(invoice_id, "invoice"), body), response)

    @app.post("/imports", status_code=201)
    def import_books(ledger: Books, key: Key, body: BooksIn, response: Response) -> ImportResult:
        return _reply(ledger.import_books(key, body), response)

    @app.post("/settings", status_code=201)
    def save_settings(ledger: Books, key: Key, body: Settings, response: Response) -> Settings:
        return _reply(ledger.save_settings(key, body), response)

    # Read-only. The operations that change an invoice's terms are deliberately not exposed:
    # they run only through the approval gate.

    @app.get("/forecast")
    def forecast(ledger: Books, count_promises: bool = False) -> Forecast:
        return engine.forecast(ledger.position(), count_promises=count_promises)

    @app.get("/causes")
    def causes(ledger: Books) -> list[Cause]:
        return engine.causes(ledger.position())

    @app.get("/plans")
    def plans(ledger: Books) -> list[Plan]:
        return engine.plans(ledger.position())

    return app


def _known(row_id: int, what: str) -> int:
    if not 0 < row_id < 2**63:
        raise NotFound(f"{what} {row_id} does not exist")
    return row_id
