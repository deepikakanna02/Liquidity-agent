"""The orchestrator: a state machine that detects, proposes, acts after approval, and verifies.

verifying -> planning -> awaiting_approval -> acting -> verifying -> ...
It ends in resolved, escalated or no_action, or waits in awaiting_receipt for a promised payment.
Every step is saved before the next begins, so a run that was cut off continues where it stopped.
"""

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, Literal

from . import gate
from .db import Database, Joined
from .engine import Action, Forecast, Plan, forecast, plans
from .ledger import Conflict, Ledger, LedgerError, NotFound
from .models import DueDateIn, Model, PromiseIn, SplitIn
from .policy import Choice, Policy, PolicyFailed, RulePolicy
from .sim import Reply, World
from .tools import Denied, Registry, ToolError, rupees

State = Literal[
    "verifying",
    "planning",
    "awaiting_approval",
    "acting",
    "awaiting_receipt",
    "resolved",
    "escalated",
    "no_action",
]
MAX_REPLANS = 3
ATTEMPTS = 3
OUTCOME: dict[Reply, str] = {
    "accepted": "done",
    "promised": "done",
    "rejected": "rejected",
    "no_reply": "failed",
    "error": "failed",
}


class Offer(Model):
    plan: Plan
    recommended: bool
    explanation: str
    messages: dict[str, str]
    policy: str


class ActionRecord(Model):
    round: int
    action: Action
    status: Literal["pending", "running", "done", "rejected", "failed"]
    reply: Reply | None


class Event(Model):
    kind: str
    detail: dict[str, Any]
    at: datetime


class Run(Model):
    id: int
    state: State
    round: int
    replans: int
    reason: str
    offers: list[Offer]
    """Plans offered in the current round, best first."""
    actions: list[ActionRecord]
    events: list[Event]


class ToolCall(Model):
    id: int
    state: str
    tool: str
    arguments: Any
    status: Literal["ok", "error", "denied"]
    result: str
    policy: str
    latency_ms: int
    at: datetime


class Agent:
    def __init__(
        self,
        db: Database,
        policy: Policy | None = None,
        *,
        approval_minutes: int = 30,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.db = db
        self.ledger = Ledger(db)
        self.world = World(db)
        self.policy: Policy = policy or RulePolicy()
        self._approval = timedelta(minutes=approval_minutes)
        self._clock = clock

    # --- what the owner can do ---

    def start(self) -> Run:
        """Check the books. An unfinished run is continued rather than started twice."""
        self.ledger.position()  # Fails now, with a clear message, if there are no settings.
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT id FROM runs WHERE state NOT IN ('resolved', 'escalated', 'no_action')"
            ).fetchone()
            if row:
                run_id = int(row["id"])
            else:
                run_id = (
                    conn.execute(
                        "INSERT INTO runs (state, created_at) VALUES ('verifying', ?)",
                        (self._now(),),
                    ).lastrowid
                    or 0
                )
                self._event(conn, run_id, "started", {"policy": self.policy.name})
        return self.refresh(run_id)

    def approve(self, run_id: int, plan_id: str, owner: str = "owner") -> Run:
        """Approve one offered plan and carry it out. Approving it again repeats nothing."""
        with self.db.write() as conn:
            run = self._row(conn, run_id)
            earlier = conn.execute(
                "SELECT 1 FROM approvals WHERE run_id = ? AND plan_id = ?", (run_id, plan_id)
            ).fetchone()
            if not earlier:
                if run["state"] != "awaiting_approval":
                    raise Conflict(f"run {run_id} is {run['state']}, not awaiting approval")
                offered = conn.execute(
                    "SELECT body FROM plans WHERE run_id = ? AND round = ? AND plan_id = ?",
                    (run_id, run["round"], plan_id),
                ).fetchone()
                if offered is None:
                    raise NotFound("that plan is not on offer; it may have been replaced")
                plan = Plan.model_validate_json(offered["body"])
                now = self._clock()
                conn.execute(
                    "INSERT INTO approvals VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        run["round"],
                        plan_id,
                        owner,
                        now.isoformat(),
                        (now + self._approval).isoformat(),
                    ),
                )
                conn.executemany(
                    "INSERT INTO actions (run_id, round, seq, body) VALUES (?, ?, ?, ?)",
                    [
                        (run_id, run["round"], seq, action.model_dump_json())
                        for seq, action in enumerate(plan.actions)
                    ],
                )
                conn.execute(
                    "UPDATE runs SET expected_version = ? WHERE id = ?",
                    (plan.data_version, run_id),
                )
                self._event(conn, run_id, "approved", {"plan_id": plan_id, "owner": owner})
                self._move(conn, run_id, "acting")
        return self._advance(run_id)

    def decline(self, run_id: int, owner: str = "owner") -> Run:
        """Turn down every offered plan. The run ends and the owner takes over."""
        with self.db.write() as conn:
            run = self._row(conn, run_id)
            if run["state"] != "awaiting_approval":
                raise Conflict(f"run {run_id} is {run['state']}, not awaiting approval")
            self._event(conn, run_id, "declined", {"owner": owner})
            self._move(conn, run_id, "escalated", "the owner declined the plans")
        return self.run(run_id)

    def refresh(self, run_id: int) -> Run:
        """Look again after something changed: a payment arrived, a customer is late, a new day."""
        with self.db.write() as conn:
            run = self._row(conn, run_id)
            stale = False
            if run["state"] == "awaiting_approval":
                row = conn.execute(
                    "SELECT body FROM plans WHERE run_id = ? AND round = ? LIMIT 1",
                    (run_id, run["round"]),
                ).fetchone()
                offered = Plan.model_validate_json(row["body"]).data_version
                stale = offered != Ledger(Joined(conn)).position().version
                if stale:
                    self._event(conn, run_id, "plans_expired", {"why": "the numbers changed"})
            newer = conn.execute("SELECT 1 FROM runs WHERE id > ?", (run_id,)).fetchone()
            reopen = run["state"] == "resolved" and not newer
            if stale or reopen or run["state"] == "awaiting_receipt":
                self._move(conn, run_id, "verifying")
        return self._advance(run_id)

    # --- reads ---

    def run(self, run_id: int) -> Run:
        with self.db.read() as conn:
            run = self._row(conn, run_id)
            offers = conn.execute(
                "SELECT * FROM plans WHERE run_id = ? AND round = ? ORDER BY rank",
                (run_id, run["round"]),
            ).fetchall()
            actions = conn.execute(
                "SELECT * FROM actions WHERE run_id = ? ORDER BY round, seq", (run_id,)
            ).fetchall()
            events = conn.execute(
                "SELECT * FROM events WHERE run_id = ? ORDER BY id", (run_id,)
            ).fetchall()
        return Run(
            id=run["id"],
            state=run["state"],
            round=run["round"],
            replans=run["replans"],
            reason=run["reason"],
            offers=[
                Offer(
                    plan=Plan.model_validate_json(row["body"]),
                    recommended=bool(row["recommended"]),
                    explanation=row["explanation"],
                    messages=json.loads(row["messages"]),
                    policy=row["policy"],
                )
                for row in offers
            ],
            actions=[
                ActionRecord(
                    round=row["round"],
                    action=Action.model_validate_json(row["body"]),
                    status=row["status"],
                    reply=row["reply"],
                )
                for row in actions
            ],
            events=[
                Event(kind=row["kind"], detail=json.loads(row["detail"]), at=row["at"])
                for row in events
            ],
        )

    def runs(self) -> list[Run]:
        with self.db.read() as conn:
            ids = [row["id"] for row in conn.execute("SELECT id FROM runs ORDER BY id DESC")]
        return [self.run(run_id) for run_id in ids]

    def tool_calls(self, run_id: int) -> list[ToolCall]:
        with self.db.read() as conn:
            self._row(conn, run_id)
            rows = conn.execute(
                "SELECT * FROM tool_calls WHERE run_id = ? ORDER BY id", (run_id,)
            ).fetchall()
        return [
            ToolCall.model_validate(
                {
                    **{k: row[k] for k in ToolCall.model_fields},
                    "arguments": json.loads(row["arguments"]),
                }
            )
            for row in rows
        ]

    # --- the loop ---

    def _advance(self, run_id: int) -> Run:
        while True:
            with self.db.read() as conn:
                state = self._row(conn, run_id)["state"]
            if state == "verifying":
                self._verify(run_id)
            elif state == "planning":
                self._plan(run_id)
            elif state == "acting":
                self._act(run_id)
            else:
                return self.run(run_id)

    def _verify(self, run_id: int) -> None:
        with self.db.write() as conn:
            run = self._row(conn, run_id)
            if run["state"] != "verifying":
                return  # Another request got here first.
            position = Ledger(Joined(conn)).position()
            certain = forecast(position)
            hoped = forecast(position, count_promises=True)
            attempted = conn.execute(
                "SELECT 1 FROM actions WHERE run_id = ? AND round = ? AND status <> 'pending'",
                (run_id, run["round"]),
            ).fetchone()
            facts = _outcome(certain, hoped, position.settings.reserve_paise)
            if certain.first_breach_on is None:
                acted = conn.execute(
                    "SELECT 1 FROM actions WHERE run_id = ? AND status = 'done'", (run_id,)
                ).fetchone()
                if acted:
                    self._move(conn, run_id, "resolved", "cash stays above the reserve")
                else:
                    self._move(conn, run_id, "no_action", "cash already stays above the reserve")
            elif hoped.first_breach_on is None:
                self._move(conn, run_id, "awaiting_receipt", "waiting for a promised payment")
            elif attempted and run["replans"] >= MAX_REPLANS:
                self._move(conn, run_id, "escalated", f"still short after {MAX_REPLANS} replans")
            else:
                if attempted:
                    conn.execute("UPDATE runs SET replans = replans + 1 WHERE id = ?", (run_id,))
                self._move(conn, run_id, "planning")
        Registry(self.db, run_id, "verifying", "engine").call("verify_outcome", {}, lambda: facts)

    def _plan(self, run_id: int) -> None:
        position = self.ledger.position()
        with self.db.read() as conn:
            round_ = self._row(conn, run_id)["round"]
            tried = {
                Action.model_validate_json(row["body"]).invoice_id
                for row in conn.execute(
                    "SELECT body FROM actions WHERE run_id = ?"
                    " AND (status IN ('rejected', 'failed')"
                    " OR (status = 'done' AND reply = 'promised'))",
                    (run_id,),
                )
            }
        found = plans(position, exclude=tried)
        choice = self._choose(run_id, position, found) if found else None
        with self.db.write() as conn:
            run = self._row(conn, run_id)
            if run["state"] != "planning" or run["round"] != round_:
                return  # Another request planned this round while we were thinking.
            if choice is None:
                breach = forecast(position).first_breach_on
                if breach is None:
                    self._move(conn, run_id, "verifying")
                else:
                    self._move(conn, run_id, "escalated", "no plan satisfies the owner's rules")
                return
            conn.execute("UPDATE runs SET round = round + 1 WHERE id = ?", (run_id,))
            for rank, plan in enumerate(found):
                chosen = plan.id == choice.plan_id
                conn.execute(
                    "INSERT INTO plans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        round_ + 1,
                        rank,
                        plan.id,
                        plan.model_dump_json(),
                        chosen,
                        choice.explanation if chosen else "",
                        json.dumps(choice.messages if chosen else {}, ensure_ascii=False),
                        choice.policy,
                    ),
                )
            self._event(
                conn,
                run_id,
                "plans_offered",
                {"round": round_ + 1, "plans": len(found), "recommended": choice.plan_id},
            )
            self._move(conn, run_id, "awaiting_approval")

    def _choose(self, run_id: int, position: Any, found: list[Plan]) -> Choice:
        """Ask the configured policy, and fall back to the rules if it fails twice."""
        for attempt in range(2):
            try:
                tools = Registry(self.db, run_id, "planning", self.policy.name)
                return self.policy.choose(position, found, tools, self._request_logger(run_id))
            except PolicyFailed as error:
                with self.db.write() as conn:
                    detail = {"policy": self.policy.name, "why": str(error), "attempt": attempt + 1}
                    self._event(conn, run_id, "policy_failed", detail)
        rules = RulePolicy()
        tools = Registry(self.db, run_id, "planning", rules.name)
        return rules.choose(position, found, tools, self._request_logger(run_id))

    def _act(self, run_id: int) -> None:
        with self.db.read() as conn:
            run = self._row(conn, run_id)
            round_ = run["round"]
            rows = conn.execute(
                "SELECT body FROM actions WHERE run_id = ? AND round = ? ORDER BY seq",
                (run_id, round_),
            ).fetchall()
        tools = Registry(self.db, run_id, "acting", "owner_approved")
        for seq, row in enumerate(rows):
            action = Action.model_validate_json(row["body"])
            try:
                status = tools.call(
                    action.kind,
                    action.model_dump(mode="json"),
                    partial(self._perform, run_id, round_, seq),
                )
            except ToolError as refusal:
                with self.db.write() as conn:
                    conn.execute(
                        "UPDATE actions SET status = 'failed' WHERE run_id = ? AND round = ?"
                        " AND seq = ? AND status = 'running'",
                        (run_id, round_, seq),
                    )
                    self._event(conn, run_id, "gate_refused", {"seq": seq, "why": str(refusal)})
                break
            if status != "done":
                break
        with self.db.write() as conn:
            run = self._row(conn, run_id)
            if run["state"] == "acting" and run["round"] == round_:
                self._move(conn, run_id, "verifying")

    def _perform(self, run_id: int, round_: int, seq: int) -> str:
        """Pass the gate, ask the counterparty, record the answer. Safe to repeat after a crash."""
        where = (run_id, round_, seq)
        select = "SELECT * FROM actions WHERE run_id = ? AND round = ? AND seq = ?"
        key = f"run:{run_id}:{round_}:{seq}"
        with self.db.read() as conn:
            row = conn.execute(select, where).fetchone()
        # If a crash hid the answer to a request that did pass the gate, record that answer. The
        # counterparty has already agreed or refused, whatever has happened to the approval since.
        reply = self.world.answer(key) if row["status"] == "running" else None
        if reply is None:
            try:
                with self.db.write() as conn:
                    claimed = gate.claim(conn, run_id, round_, seq, self._clock())
            except gate.Refused as refusal:
                raise Denied(str(refusal)) from refusal
            if claimed is None:
                with self.db.read() as conn:
                    return str(conn.execute(select, where).fetchone()["status"])
            for _ in range(ATTEMPTS):
                reply = self.world.ask(key, claimed)
                if reply != "error":
                    break
        action = Action.model_validate_json(row["body"])
        status = OUTCOME[reply or "error"]
        with self.db.write() as conn:
            now = conn.execute(select, where).fetchone()["status"]
            if now != "running":
                return str(now)  # A parallel request already recorded it.
            ledger = Ledger(Joined(conn))
            detail = {"action": action.kind, "reference": action.reference, "reply": reply}
            if status == "done":
                try:
                    _apply(ledger, key, action)
                except LedgerError as error:
                    status, detail["problem"] = "failed", str(error)
            conn.execute(
                "UPDATE actions SET status = ?, reply = ?"
                " WHERE run_id = ? AND round = ? AND seq = ?",
                (status, reply, *where),
            )
            conn.execute(
                "UPDATE runs SET expected_version = ? WHERE id = ?",
                (ledger.position().version, run_id),
            )
            self._event(conn, run_id, "action_result", detail)
        return status

    # --- storage ---

    def _row(self, conn: sqlite3.Connection, run_id: int) -> sqlite3.Row:
        row: sqlite3.Row | None = conn.execute(
            "SELECT * FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"run {run_id} does not exist")
        return row

    def _move(self, conn: sqlite3.Connection, run_id: int, state: State, reason: str = "") -> None:
        conn.execute("UPDATE runs SET state = ?, reason = ? WHERE id = ?", (state, reason, run_id))
        self._event(conn, run_id, "state", {"to": state, "reason": reason})

    def _event(
        self, conn: sqlite3.Connection, run_id: int, kind: str, detail: dict[str, Any]
    ) -> None:
        conn.execute(
            "INSERT INTO events (run_id, kind, detail, at) VALUES (?, ?, ?, ?)",
            (run_id, kind, json.dumps(detail, ensure_ascii=False), self._now()),
        )

    def _request_logger(self, run_id: int) -> Callable[[str, str, int, int, int], None]:
        def log(model: str, outcome: str, tokens_in: int, tokens_out: int, latency: int) -> None:
            with self.db.write() as conn:
                conn.execute(
                    "INSERT INTO llm_requests (run_id, model, outcome, input_tokens,"
                    " output_tokens, latency_ms, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (run_id, model, outcome, tokens_in, tokens_out, latency, self._now()),
                )

        return log

    def _now(self) -> str:
        return self._clock().isoformat()


def _apply(ledger: Ledger, key: str, action: Action) -> None:
    """Record what the counterparty agreed to. No cash moves here; a promise is only a note."""
    if action.kind == "chase_receivable":
        ledger.record_promise(key, action.invoice_id, PromiseIn(promised_on=action.new_date))
    elif action.kind == "split_payment":
        whole = ledger.invoice(action.invoice_id).amount_paise
        ledger.split_invoice(
            key,
            action.invoice_id,
            SplitIn(
                occurred_on=ledger.position().settings.today,
                first_paise=whole - action.amount_paise,
                rest_due_on=action.new_date,
            ),
        )
    else:
        ledger.move_due_date(key, action.invoice_id, DueDateIn(due_on=action.new_date))


def _outcome(certain: Forecast, hoped: Forecast, reserve: int) -> dict[str, Any]:
    return {
        "reserve": rupees(reserve),
        "lowest_cash": rupees(certain.lowest_paise),
        "lowest_cash_if_promises_are_kept": rupees(hoped.lowest_paise),
        "reserve_held": certain.first_breach_on is None,
    }
