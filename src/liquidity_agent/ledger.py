"""Double-entry ledger with idempotent writes.

Every public write takes an idempotency key. The key, the money movement and the stored response
commit together or not at all.
"""

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime

from pydantic import BaseModel

from .db import Database, Joined
from .models import (
    Account,
    AccountIn,
    Balance,
    BooksIn,
    DueDateIn,
    ImportResult,
    Invoice,
    InvoiceIn,
    InvoiceKind,
    InvoiceStatus,
    Line,
    Position,
    PromiseIn,
    ReversalIn,
    Settings,
    SettlementIn,
    SplitIn,
    SplitResult,
    Transaction,
    TransactionIn,
    TrialBalance,
)

CASH, RECEIVABLES, PAYABLES, EQUITY = "1000", "1100", "2000", "3000"
CATEGORY_ACCOUNT = {
    "sales": "4000",
    "supplier": "5000",
    "rent": "5100",
    "salary": "5200",
    "utilities": "5300",
    "other": "5900",
}


class LedgerError(Exception):
    """A request the ledger refuses. Nothing was written."""


class NotFound(LedgerError):
    pass


class Invalid(LedgerError):
    pass


class Conflict(LedgerError):
    pass


class KeyReused(LedgerError):
    """The idempotency key already belongs to a different request."""


@dataclass(frozen=True)
class Written[T]:
    value: T
    replayed: bool


class Ledger:
    def __init__(self, db: Database | Joined) -> None:
        self.db = db

    # --- writes ---

    def create_account(self, key: str, request: AccountIn) -> Written[Account]:
        def work(conn: sqlite3.Connection) -> Account:
            if conn.execute("SELECT 1 FROM accounts WHERE code = ?", (request.code,)).fetchone():
                raise Conflict(f"account {request.code} already exists")
            conn.execute(
                "INSERT INTO accounts (code, name, type) VALUES (?, ?, ?)",
                (request.code, request.name, request.type),
            )
            return Account(**request.model_dump())

        return self.once(key, "create_account", request, Account, work)

    def post(self, key: str, request: TransactionIn) -> Written[Transaction]:
        def work(conn: sqlite3.Connection) -> Transaction:
            _refuse_control_accounts(conn, request.lines)
            return _post(conn, request)

        return self.once(key, "post", request, Transaction, work)

    def reverse(self, key: str, txn_id: int, request: ReversalIn) -> Written[Transaction]:
        def work(conn: sqlite3.Connection) -> Transaction:
            original = _load_transaction(conn, txn_id)
            if original.reverses_id is not None:
                raise Conflict("a reversal cannot be reversed; post a new transaction")
            if conn.execute(
                "SELECT 1 FROM transactions WHERE reverses_id = ?", (txn_id,)
            ).fetchone():
                raise Conflict(f"transaction {txn_id} is already reversed")
            if request.occurred_on < original.occurred_on:
                raise Invalid("a reversal cannot be dated before the original")
            _refuse_control_accounts(conn, original.lines)
            entry = TransactionIn(
                occurred_on=request.occurred_on,
                description=request.reason,
                lines=_mirror(original.lines),
            )
            return _post(conn, entry, reverses_id=txn_id)

        return self.once(key, f"reverse:{txn_id}", request, Transaction, work)

    def create_invoice(self, key: str, request: InvoiceIn) -> Written[Invoice]:
        return self.once(
            key, "create_invoice", request, Invoice, lambda conn: _create_invoice(conn, request)
        )

    def settle_invoice(self, key: str, invoice_id: int, request: SettlementIn) -> Written[Invoice]:
        """Record a bill as paid, or a customer's payment as received, in full."""

        def work(conn: sqlite3.Connection) -> Invoice:
            invoice = _load_open_invoice(conn, invoice_id)
            if request.occurred_on < invoice.issued_on:
                raise Invalid("an invoice cannot be settled before it was issued")
            debit, credit = (PAYABLES, CASH) if invoice.kind == "payable" else (CASH, RECEIVABLES)
            txn = _post(
                conn,
                _two_line(
                    request.occurred_on,
                    f"Settle {invoice.reference} ({invoice.counterparty})"[:200],
                    debit,
                    credit,
                    invoice.amount_paise,
                ),
            )
            conn.execute(
                "UPDATE invoices SET settlement_txn_id = ? WHERE id = ?", (txn.id, invoice_id)
            )
            return _load_invoice(conn, invoice_id)

        return self.once(key, f"settle_invoice:{invoice_id}", request, Invoice, work)

    def move_due_date(self, key: str, invoice_id: int, request: DueDateIn) -> Written[Invoice]:
        """Record an agreed new due date. Any earlier promise is dropped."""

        def work(conn: sqlite3.Connection) -> Invoice:
            invoice = _load_open_invoice(conn, invoice_id)
            if request.due_on < invoice.issued_on:
                raise Invalid("an invoice cannot be due before it was issued")
            conn.execute(
                "UPDATE invoices SET original_due_on = COALESCE(original_due_on, due_on),"
                " due_on = ?, promised_on = NULL WHERE id = ?",
                (request.due_on.isoformat(), invoice_id),
            )
            return _load_invoice(conn, invoice_id)

        return self.once(key, f"move_due_date:{invoice_id}", request, Invoice, work)

    def record_promise(self, key: str, invoice_id: int, request: PromiseIn) -> Written[Invoice]:
        """Note when a customer says they will pay. This moves no money."""

        def work(conn: sqlite3.Connection) -> Invoice:
            if _load_open_invoice(conn, invoice_id).kind != "receivable":
                raise Invalid("only a customer invoice can have a payment promise")
            conn.execute(
                "UPDATE invoices SET promised_on = ? WHERE id = ?",
                (request.promised_on.isoformat(), invoice_id),
            )
            return _load_invoice(conn, invoice_id)

        return self.once(key, f"record_promise:{invoice_id}", request, Invoice, work)

    def split_invoice(self, key: str, invoice_id: int, request: SplitIn) -> Written[SplitResult]:
        """Void a bill and replace it with two that add up to it."""

        def work(conn: sqlite3.Connection) -> SplitResult:
            invoice = _load_open_invoice(conn, invoice_id)
            if invoice.kind != "payable":
                raise Invalid("only a bill can be split")
            if request.first_paise >= invoice.amount_paise:
                raise Invalid("the first part must be smaller than the bill")
            if request.rest_due_on <= invoice.due_on:
                raise Invalid("the second part must be due after the first")
            if request.occurred_on < invoice.issued_on:
                raise Invalid("a bill cannot be split before it was issued")
            accrual = _load_transaction(conn, invoice.accrual_txn_id)
            reversal = _post(
                conn,
                TransactionIn(
                    occurred_on=request.occurred_on,
                    description=f"Split {invoice.reference}",
                    lines=_mirror(accrual.lines),
                ),
                reverses_id=accrual.id,
            )
            conn.execute(
                "UPDATE invoices SET void_txn_id = ? WHERE id = ?", (reversal.id, invoice_id)
            )
            # Accrue the parts on the split date, matching the reversal, so past balances hold.
            parts = []
            for suffix, amount, due_on in (
                ("1", request.first_paise, invoice.due_on),
                ("2", invoice.amount_paise - request.first_paise, request.rest_due_on),
            ):
                part = InvoiceIn(
                    kind="payable",
                    counterparty=invoice.counterparty,
                    reference=f"{invoice.reference}/{suffix}",
                    category=invoice.category,
                    amount_paise=amount,
                    issued_on=invoice.issued_on,
                    due_on=due_on,
                )
                new = _create_invoice(conn, part, accrued_on=request.occurred_on)
                conn.execute(
                    "UPDATE invoices SET original_due_on = ? WHERE id = ?",
                    ((invoice.original_due_on or invoice.due_on).isoformat(), new.id),
                )
                parts.append(_load_invoice(conn, new.id))
            return SplitResult(first=parts[0], rest=parts[1])

        return self.once(key, f"split_invoice:{invoice_id}", request, SplitResult, work)

    def save_settings(self, key: str, request: Settings) -> Written[Settings]:
        def work(conn: sqlite3.Connection) -> Settings:
            _save_settings(conn, request)
            return request

        return self.once(key, "save_settings", request, Settings, work)

    def import_books(self, key: str, request: BooksIn) -> Written[ImportResult]:
        """Load opening cash and invoices into an empty ledger, all or nothing."""

        def work(conn: sqlite3.Connection) -> ImportResult:
            if conn.execute("SELECT 1 FROM transactions LIMIT 1").fetchone():
                raise Conflict("books can only be imported into an empty ledger")
            opening = _post(
                conn,
                _two_line(request.as_of, "Opening cash", CASH, EQUITY, request.opening_cash_paise),
            )
            ids = [_create_invoice(conn, invoice).id for invoice in request.invoices]
            if request.settings:
                _save_settings(conn, request.settings)
            return ImportResult(
                business=request.business, opening_txn_id=opening.id, invoice_ids=ids
            )

        return self.once(key, "import_books", request, ImportResult, work)

    def once[T: BaseModel](
        self,
        key: str,
        operation: str,
        request: BaseModel,
        result_type: type[T],
        work: Callable[[sqlite3.Connection], T],
    ) -> Written[T]:
        """Run `work` at most once for this key; a retry gets the first response back."""
        if not key.strip() or len(key) > 200:
            raise Invalid("the idempotency key must be 1 to 200 characters")
        canonical = json.dumps([operation, request.model_dump(mode="json")], sort_keys=True)
        request_hash = hashlib.sha256(canonical.encode()).hexdigest()
        with self.db.write() as conn:
            seen = conn.execute(
                "SELECT request_hash, response FROM idempotency_keys WHERE key = ?", (key,)
            ).fetchone()
            if seen:
                if seen["request_hash"] != request_hash:
                    raise KeyReused("this idempotency key was used for a different request")
                return Written(result_type.model_validate_json(seen["response"]), replayed=True)
            result = work(conn)
            conn.execute(
                "INSERT INTO idempotency_keys (key, operation, request_hash, response, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (key, operation, request_hash, result.model_dump_json(), _now()),
            )
        return Written(result, replayed=False)

    # --- reads ---

    def position(self) -> Position:
        with self.db.read() as conn:
            row = conn.execute("SELECT body FROM settings").fetchone()
            if row is None:
                raise Conflict("forecast settings have not been saved yet")
            invoices = conn.execute(
                "SELECT * FROM invoices WHERE settlement_txn_id IS NULL AND void_txn_id IS NULL"
                " ORDER BY id"
            )
            return Position(
                settings=Settings.model_validate_json(row["body"]),
                cash_paise=_balances(conn, None, CASH)[0].balance_paise,
                invoices=[_to_invoice(invoice) for invoice in invoices],
            )

    def accounts(self) -> list[Account]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT code, name, type, is_control, no_overdraft FROM accounts ORDER BY code"
            )
            return [Account(**dict(row)) for row in rows]

    def balance(self, code: str, as_of: date | None = None) -> Balance:
        with self.db.read() as conn:
            found = _balances(conn, as_of, code)
        if not found:
            raise NotFound(f"account {code} does not exist")
        return found[0]

    def trial_balance(self, as_of: date | None = None) -> TrialBalance:
        with self.db.read() as conn:
            balances = _balances(conn, as_of)
            debits, credits = conn.execute(
                "SELECT COALESCE(SUM(MAX(e.amount_paise, 0)), 0),"
                " COALESCE(SUM(MAX(-e.amount_paise, 0)), 0)"
                " FROM entries e JOIN transactions t ON t.id = e.transaction_id"
                " WHERE t.sealed = 1 AND t.occurred_on <= ?",
                (_until(as_of),),
            ).fetchone()
        return TrialBalance(
            accounts=balances,
            total_debits_paise=debits,
            total_credits_paise=credits,
            balanced=debits == credits,
        )

    def transaction(self, txn_id: int) -> Transaction:
        with self.db.read() as conn:
            return _load_transaction(conn, txn_id)

    def transactions(self, after_id: int = 0, limit: int = 100) -> list[Transaction]:
        with self.db.read() as conn:
            ids = conn.execute(
                "SELECT id FROM transactions WHERE sealed = 1 AND id > ? ORDER BY id LIMIT ?",
                (after_id, limit),
            ).fetchall()
            return [_load_transaction(conn, row["id"]) for row in ids]

    def invoice(self, invoice_id: int) -> Invoice:
        with self.db.read() as conn:
            return _load_invoice(conn, invoice_id)

    def invoices(
        self,
        kind: InvoiceKind | None = None,
        status: InvoiceStatus | None = None,
    ) -> list[Invoice]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM invoices ORDER BY due_on, id").fetchall()
        found = [_to_invoice(row) for row in rows]
        return [
            invoice
            for invoice in found
            if kind in (None, invoice.kind) and status in (None, invoice.status)
        ]


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _until(as_of: date | None) -> str:
    return (as_of or date.max).isoformat()


def _mirror(lines: list[Line]) -> list[Line]:
    return [
        line.model_copy(update={"side": "credit" if line.side == "debit" else "debit"})
        for line in lines
    ]


def _save_settings(conn: sqlite3.Connection, settings: Settings) -> None:
    conn.execute(
        "INSERT INTO settings (id, body) VALUES (1, ?)"
        " ON CONFLICT (id) DO UPDATE SET body = excluded.body",
        (settings.model_dump_json(),),
    )


def _two_line(day: date, description: str, debit: str, credit: str, paise: int) -> TransactionIn:
    return TransactionIn(
        occurred_on=day,
        description=description,
        lines=[
            Line(account=debit, side="debit", amount_paise=paise),
            Line(account=credit, side="credit", amount_paise=paise),
        ],
    )


def _refuse_control_accounts(conn: sqlite3.Connection, lines: list[Line]) -> None:
    """Receivables and payables move only with an invoice, so they always match open invoices."""
    control = {row["code"] for row in conn.execute("SELECT code FROM accounts WHERE is_control")}
    used = sorted(control & {line.account for line in lines})
    if used:
        raise Invalid(f"account {', '.join(used)} can only be changed through invoices")


def _post(
    conn: sqlite3.Connection, request: TransactionIn, reverses_id: int | None = None
) -> Transaction:
    signed = [
        (line.account, line.amount_paise if line.side == "debit" else -line.amount_paise)
        for line in request.lines
    ]
    difference = sum(amount for _, amount in signed)
    if difference:
        raise Invalid(f"debits and credits differ by {abs(difference)} paise")
    account_ids = {row["code"]: row["id"] for row in conn.execute("SELECT code, id FROM accounts")}
    unknown = sorted({code for code, _ in signed} - account_ids.keys())
    if unknown:
        raise NotFound(f"account {', '.join(unknown)} does not exist")

    txn_id = conn.execute(
        "INSERT INTO transactions (occurred_on, description, reverses_id, created_at)"
        " VALUES (?, ?, ?, ?)",
        (request.occurred_on.isoformat(), request.description, reverses_id, _now()),
    ).lastrowid
    conn.executemany(
        "INSERT INTO entries (transaction_id, account_id, amount_paise) VALUES (?, ?, ?)",
        [(txn_id, account_ids[code], amount) for code, amount in signed],
    )
    try:
        conn.execute("UPDATE transactions SET sealed = 1 WHERE id = ?", (txn_id,))
    except sqlite3.IntegrityError as error:
        if str(error) == "insufficient funds":
            raise Conflict("insufficient funds") from error
        raise
    if txn_id is None:  # pragma: no cover - sqlite always sets it after an INSERT
        raise RuntimeError("no transaction id")
    return Transaction(**request.model_dump(), id=txn_id, reverses_id=reverses_id)


def _same_name(name: str) -> str:
    return " ".join(name.casefold().split())


def _same_reference(reference: str) -> str:
    """Treat PO-221, 'po 221' and PO221 as one reference, but keep INV-1-1 and INV-11 apart."""
    text = re.sub(r"[\s_-]+", "-", reference.casefold().strip())
    return re.sub(r"(?<=[^\W\d])-(?=\d)", "", text)


def _create_invoice(
    conn: sqlite3.Connection, request: InvoiceIn, accrued_on: date | None = None
) -> Invoice:
    identity = (request.kind, request.counterparty, request.reference)
    for row in conn.execute(
        "SELECT id, counterparty, reference FROM invoices WHERE kind = ?", (request.kind,)
    ):
        same_party = _same_name(row["counterparty"]) == _same_name(request.counterparty)
        if same_party and _same_reference(row["reference"]) == _same_reference(request.reference):
            raise Conflict(
                f"{request.kind} {request.reference} from {request.counterparty}"
                f" already exists as invoice {row['id']}"
            )
    other = CATEGORY_ACCOUNT[request.category]
    debit, credit = (other, PAYABLES) if request.kind == "payable" else (RECEIVABLES, other)
    accrual = _post(
        conn,
        _two_line(
            accrued_on or request.issued_on,
            f"Record {request.reference} ({request.counterparty})"[:200],
            debit,
            credit,
            request.amount_paise,
        ),
    )
    invoice_id = conn.execute(
        "INSERT INTO invoices (kind, counterparty, reference, category, amount_paise, issued_on,"
        " due_on, accrual_txn_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            *identity,
            request.category,
            request.amount_paise,
            request.issued_on.isoformat(),
            request.due_on.isoformat(),
            accrual.id,
        ),
    ).lastrowid
    return _load_invoice(conn, invoice_id)


def _load_transaction(conn: sqlite3.Connection, txn_id: int) -> Transaction:
    row = conn.execute(
        "SELECT * FROM transactions WHERE id = ? AND sealed = 1", (txn_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"transaction {txn_id} does not exist")
    entries = conn.execute(
        "SELECT a.code, e.amount_paise FROM entries e JOIN accounts a ON a.id = e.account_id"
        " WHERE e.transaction_id = ? ORDER BY e.id",
        (txn_id,),
    )
    return Transaction(
        id=row["id"],
        occurred_on=row["occurred_on"],
        description=row["description"],
        reverses_id=row["reverses_id"],
        lines=[
            Line(
                account=entry["code"],
                side="debit" if entry["amount_paise"] > 0 else "credit",
                amount_paise=abs(entry["amount_paise"]),
            )
            for entry in entries
        ],
    )


def _load_invoice(conn: sqlite3.Connection, invoice_id: int | None) -> Invoice:
    row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if row is None:
        raise NotFound(f"invoice {invoice_id} does not exist")
    return _to_invoice(row)


def _load_open_invoice(conn: sqlite3.Connection, invoice_id: int) -> Invoice:
    invoice = _load_invoice(conn, invoice_id)
    if invoice.status != "open":
        raise Conflict(f"invoice {invoice_id} is already {invoice.status}")
    return invoice


def _to_invoice(row: sqlite3.Row) -> Invoice:
    status: InvoiceStatus = "open"
    if row["settlement_txn_id"]:
        status = "settled"
    elif row["void_txn_id"]:
        status = "void"
    return Invoice(**dict(row), status=status)


def _balances(
    conn: sqlite3.Connection, as_of: date | None, code: str | None = None
) -> list[Balance]:
    """Sum entries per account, signed so that a normal balance is positive."""
    rows = conn.execute(
        "SELECT a.code, a.name, a.type, COALESCE(SUM(posted.amount_paise), 0) AS net"
        " FROM accounts a LEFT JOIN ("
        "   SELECT e.account_id, e.amount_paise FROM entries e"
        "   JOIN transactions t ON t.id = e.transaction_id"
        "   WHERE t.sealed = 1 AND t.occurred_on <= ?"
        " ) posted ON posted.account_id = a.id"
        " WHERE ? IS NULL OR a.code = ? GROUP BY a.id ORDER BY a.code",
        (_until(as_of), code, code),
    )
    return [
        Balance(
            account=row["code"],
            name=row["name"],
            type=row["type"],
            balance_paise=row["net"] if row["type"] in ("asset", "expense") else -row["net"],
        )
        for row in rows
    ]
