"""HTTP API over the ledger and the agent."""

import os
import secrets
from datetime import date
from typing import Annotated

import anthropic
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse

from . import engine, gemini
from .agent import Agent, Run, ToolCall
from .db import Database
from .engine import Cause, Forecast, Plan
from .ledger import Conflict, Invalid, KeyReused, Ledger, LedgerError, NotFound, Written
from .llm import LLMPolicy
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
    Model,
    ReversalIn,
    Settings,
    SettlementIn,
    Transaction,
    TransactionIn,
    TrialBalance,
)
from .policy import Policy, RulePolicy
from .sim import DayIn, Script

STATUS: dict[type[LedgerError], int] = {NotFound: 404, Conflict: 409, Invalid: 422, KeyReused: 422}

Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]
# Row ids are 64-bit in SQLite; a larger number would crash the driver instead of returning 422.
RowId = Annotated[int, Query(ge=0, le=2**63 - 1)]


def _ledger(request: Request) -> Ledger:
    ledger: Ledger = request.app.state.ledger
    return ledger


def _agent(request: Request) -> Agent:
    agent: Agent = request.app.state.agent
    return agent


def _owner_only(request: Request, authorization: Annotated[str, Header()] = "") -> None:
    expected = f"Bearer {request.app.state.owner_token}"
    if not secrets.compare_digest(authorization.encode(), expected.encode()):
        raise HTTPException(401, "a valid owner token is required", {"WWW-Authenticate": "Bearer"})


Books = Annotated[Ledger, Depends(_ledger)]
Agents = Annotated[Agent, Depends(_agent)]


class ApprovalIn(Model):
    plan_id: str


class CustomerDelayIn(Model):
    invoice_id: int
    due_on: date


def _reply[T](written: Written[T], response: Response) -> T:
    """201 for a new write, 200 for a replay of an earlier one."""
    response.status_code = 200 if written.replayed else 201
    response.headers["Idempotency-Replayed"] = str(written.replayed).lower()
    return written.value


def policy_from_env() -> Policy:
    """Rules unless AGENT_POLICY says otherwise, so that a stray API key never causes spending."""
    name = os.environ.get("AGENT_POLICY", "rules")
    if name == "rules":
        return RulePolicy()
    if name == "gemini":
        http = gemini.client(os.environ["GEMINI_API_KEY"])
        return gemini.GeminiPolicy(http, os.environ["GEMINI_MODEL"])
    if name != "llm":
        raise RuntimeError("AGENT_POLICY must be 'rules', 'llm' or 'gemini'")
    return LLMPolicy(anthropic.Anthropic(), os.environ.get("LLM_MODEL", "claude-opus-5-6"))


def create_app(
    database_path: str | None = None,
    owner_token: str | None = None,
    policy: Policy | None = None,
) -> FastAPI:
    token = owner_token or os.environ.get("OWNER_TOKEN", "")
    if len(token) < 16:
        raise RuntimeError("set OWNER_TOKEN to a secret of at least 16 characters")
    app = FastAPI(title="Liquidity Agent", version="0.1.0")
    path = database_path or os.environ.get("DATABASE_PATH", "liquidity.db")
    app.state.agent = Agent(Database(path), policy or policy_from_env())
    app.state.ledger = app.state.agent.ledger
    app.state.owner_token = token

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

    # Everything below needs the owner token.
    api = APIRouter(dependencies=[Depends(_owner_only)])

    @api.get("/accounts")
    def accounts(ledger: Books) -> list[Account]:
        return ledger.accounts()

    @api.post("/accounts", status_code=201)
    def create_account(ledger: Books, key: Key, body: AccountIn, response: Response) -> Account:
        return _reply(ledger.create_account(key, body), response)

    @api.get("/accounts/{code}/balance")
    def balance(ledger: Books, code: str, as_of: date | None = None) -> Balance:
        return ledger.balance(code, as_of)

    @api.get("/trial-balance")
    def trial_balance(ledger: Books, as_of: date | None = None) -> TrialBalance:
        return ledger.trial_balance(as_of)

    @api.get("/transactions")
    def transactions(
        ledger: Books,
        after_id: RowId = 0,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> list[Transaction]:
        return ledger.transactions(after_id, limit)

    @api.post("/transactions", status_code=201)
    def post(ledger: Books, key: Key, body: TransactionIn, response: Response) -> Transaction:
        return _reply(ledger.post(key, body), response)

    @api.get("/transactions/{txn_id}")
    def transaction(ledger: Books, txn_id: int) -> Transaction:
        return ledger.transaction(_known(txn_id, "transaction"))

    @api.post("/transactions/{txn_id}/reversal", status_code=201)
    def reverse(
        ledger: Books, key: Key, txn_id: int, body: ReversalIn, response: Response
    ) -> Transaction:
        return _reply(ledger.reverse(key, _known(txn_id, "transaction"), body), response)

    @api.get("/invoices")
    def invoices(
        ledger: Books,
        kind: InvoiceKind | None = None,
        status: InvoiceStatus | None = None,
    ) -> list[Invoice]:
        return ledger.invoices(kind, status)

    @api.post("/invoices", status_code=201)
    def create_invoice(ledger: Books, key: Key, body: InvoiceIn, response: Response) -> Invoice:
        return _reply(ledger.create_invoice(key, body), response)

    @api.get("/invoices/{invoice_id}")
    def invoice(ledger: Books, invoice_id: int) -> Invoice:
        return ledger.invoice(_known(invoice_id, "invoice"))

    @api.post("/invoices/{invoice_id}/settlement", status_code=201)
    def settle(
        ledger: Books, key: Key, invoice_id: int, body: SettlementIn, response: Response
    ) -> Invoice:
        return _reply(ledger.settle_invoice(key, _known(invoice_id, "invoice"), body), response)

    @api.post("/imports", status_code=201)
    def import_books(ledger: Books, key: Key, body: BooksIn, response: Response) -> ImportResult:
        return _reply(ledger.import_books(key, body), response)

    @api.post("/settings", status_code=201)
    def save_settings(ledger: Books, key: Key, body: Settings, response: Response) -> Settings:
        return _reply(ledger.save_settings(key, body), response)

    # Read-only. The operations that change an invoice's terms are deliberately not exposed:
    # they run only through the approval gate.

    @api.get("/forecast")
    def forecast(ledger: Books, count_promises: bool = False) -> Forecast:
        return engine.forecast(ledger.position(), count_promises=count_promises)

    @api.get("/causes")
    def causes(ledger: Books) -> list[Cause]:
        return engine.causes(ledger.position())

    @api.get("/plans")
    def plans(ledger: Books) -> list[Plan]:
        return engine.plans(ledger.position())

    # Starting, approving and declining need no idempotency key: each is tied to one run and one
    # plan, so repeating it changes nothing.

    @api.get("/runs")
    def runs(agent: Agents) -> list[Run]:
        return agent.runs()

    @api.post("/runs")
    def start_run(agent: Agents) -> Run:
        return agent.start()

    @api.get("/runs/{run_id}")
    def run(agent: Agents, run_id: int) -> Run:
        return agent.run(_known(run_id, "run"))

    @api.get("/runs/{run_id}/tool-calls")
    def tool_calls(agent: Agents, run_id: int) -> list[ToolCall]:
        return agent.tool_calls(_known(run_id, "run"))

    @api.post("/runs/{run_id}/approval")
    def approve(agent: Agents, run_id: int, body: ApprovalIn) -> Run:
        return agent.approve(_known(run_id, "run"), body.plan_id)

    @api.post("/runs/{run_id}/decline")
    def decline(agent: Agents, run_id: int) -> Run:
        return agent.decline(_known(run_id, "run"))

    @api.post("/runs/{run_id}/refresh")
    def refresh(agent: Agents, run_id: int) -> Run:
        return agent.refresh(_known(run_id, "run"))

    # The simulated outside world.

    @api.put("/simulation/script")
    def set_script(agent: Agents, body: Script) -> Script:
        agent.world.set_script(body)
        return body

    @api.post("/simulation/days", status_code=201)
    def end_day(agent: Agents, key: Key, body: DayIn, response: Response) -> Settings:
        return _reply(agent.world.end_day(key, body), response)

    @api.post("/simulation/customer-delays", status_code=201)
    def customer_delay(
        ledger: Books, key: Key, body: CustomerDelayIn, response: Response
    ) -> Invoice:
        """A customer says they will pay later. Bills cannot be moved here, only via approval."""
        invoice_id = _known(body.invoice_id, "invoice")
        if ledger.invoice(invoice_id).kind != "receivable":
            raise Invalid("only a customer invoice can be delayed here")
        return _reply(
            ledger.move_due_date(key, invoice_id, DueDateIn(due_on=body.due_on)), response
        )

    app.include_router(api)
    return app


def _known(row_id: int, what: str) -> int:
    if not 0 < row_id < 2**63:
        raise NotFound(f"{what} {row_id} does not exist")
    return row_id
