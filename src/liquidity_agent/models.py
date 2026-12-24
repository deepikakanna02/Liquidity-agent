"""Request and response shapes shared by the ledger, the importer and the API."""

import hashlib
from datetime import date
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

# Far below SQLite's 64-bit limit, so sums over many entries cannot overflow.
MAX_PAISE = 10**13

Paise = Annotated[int, Field(strict=True, gt=0, le=MAX_PAISE)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
AccountCode = Annotated[str, StringConstraints(pattern=r"^[0-9]{4}$")]
AccountType = Literal["asset", "liability", "equity", "income", "expense"]
InvoiceKind = Literal["payable", "receivable"]
Category = Literal["sales", "supplier", "rent", "salary", "utilities", "other"]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AccountIn(Model):
    code: AccountCode
    name: Text
    type: AccountType


class Account(AccountIn):
    is_control: bool = False
    no_overdraft: bool = False


class Line(Model):
    account: AccountCode
    side: Literal["debit", "credit"]
    amount_paise: Paise


class TransactionIn(Model):
    occurred_on: date
    description: Text
    lines: Annotated[list[Line], Field(min_length=2, max_length=100)]


class ReversalIn(Model):
    occurred_on: date
    reason: Text


class Transaction(TransactionIn):
    id: int
    reverses_id: int | None


class Balance(Model):
    account: AccountCode
    name: str
    type: AccountType
    balance_paise: int


class TrialBalance(Model):
    accounts: list[Balance]
    total_debits_paise: int
    total_credits_paise: int
    balanced: bool


class InvoiceIn(Model):
    kind: InvoiceKind
    counterparty: Text
    reference: Text
    category: Category
    amount_paise: Paise
    issued_on: date
    due_on: date

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if (self.kind == "receivable") != (self.category == "sales"):
            raise ValueError("receivables use category 'sales'; payables use any other category")
        if self.due_on < self.issued_on:
            raise ValueError("due_on is before issued_on")
        return self


InvoiceStatus = Literal["open", "settled", "void"]


class Invoice(InvoiceIn):
    id: int
    status: InvoiceStatus
    accrual_txn_id: int
    settlement_txn_id: int | None
    original_due_on: date | None
    promised_on: date | None
    void_txn_id: int | None


class SettlementIn(Model):
    occurred_on: date


class DueDateIn(Model):
    due_on: date


class PromiseIn(Model):
    promised_on: date


class SplitIn(Model):
    """Replace a bill with two: `first_paise` on the current due date, the rest later."""

    occurred_on: date
    first_paise: Paise
    rest_due_on: date


class SplitResult(Model):
    first: Invoice
    rest: Invoice


class Settings(Model):
    """What the forecast assumes, and the owner's rules."""

    today: date
    reserve_paise: Annotated[int, Field(strict=True, ge=0, le=MAX_PAISE)]
    daily_sales_paise: Annotated[int, Field(strict=True, ge=0, le=MAX_PAISE)]
    daily_costs_paise: Annotated[int, Field(strict=True, ge=0, le=MAX_PAISE)]
    never_delay: list[Category] = ["rent", "salary"]
    horizon_days: Annotated[int, Field(ge=1, le=90)] = 14
    max_delay_days: Annotated[int, Field(ge=1, le=30)] = 7


class Position(Model):
    """Everything a forecast depends on, read in one snapshot."""

    settings: Settings
    cash_paise: int
    invoices: list[Invoice]

    @property
    def version(self) -> str:
        """Changes whenever any number behind the forecast changes."""
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


class BooksIn(Model):
    """A business's starting position."""

    business: Text
    as_of: date
    opening_cash_paise: Paise
    invoices: Annotated[list[InvoiceIn], Field(max_length=1000)]
    settings: Settings | None = None


class ImportResult(Model):
    business: str
    opening_txn_id: int
    invoice_ids: list[int]
