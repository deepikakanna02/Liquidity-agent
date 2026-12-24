import json
import sqlite3
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from liquidity_agent import agent as agent_module
from liquidity_agent import gate
from liquidity_agent.agent import Agent, Run
from liquidity_agent.db import Database
from liquidity_agent.engine import Action, forecast
from liquidity_agent.ledger import Conflict, Ledger, NotFound
from liquidity_agent.models import DueDateIn, SettlementIn
from liquidity_agent.sim import DayIn, Reply, Script

from .conftest import bill

RUPEE = 100


def nov(day: int) -> date:
    return date(2026, 11, day)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 2, 9, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def agent(shop: Ledger, clock: Clock) -> Agent:
    assert isinstance(shop.db, Database)
    return Agent(shop.db, clock=clock)


def ids(agent: Agent) -> dict[str, int]:
    return {invoice.reference: invoice.id for invoice in agent.ledger.invoices()}


def plan(run: Run, *kinds: str, reference: str | None = None) -> str:
    """The id of the offered plan made of these kinds of action."""
    for offer in run.offers:
        actions = offer.plan.actions
        if [a.kind for a in actions] == list(kinds) and reference in (None, actions[0].reference):
            return offer.plan.id
    raise AssertionError(f"{kinds} not offered: {[o.plan.actions for o in run.offers]}")


def delay_customers(agent: Agent) -> None:
    for reference, day in (("INV-301", 13), ("INV-302", 14)):
        agent.ledger.move_due_date(reference, ids(agent)[reference], DueDateIn(due_on=nov(day)))


def kinds(run: Run) -> list[str]:
    return [event.kind for event in run.events]


# --- the proposal's story, start to finish ---


def test_the_whole_demo_story(agent: Agent) -> None:
    agent.world.set_script(Script(replies={"split_payment:VW-118": ["rejected"]}))
    run = agent.start()
    assert run.state == "awaiting_approval"
    assert [o.plan.after_paise // RUPEE for o in run.offers] == [34_000, 31_000, 36_000]
    assert run.offers[0].recommended
    assert "₹8,000" in run.offers[0].explanation
    assert "₹34,000" in run.offers[0].explanation
    assert agent.ledger.position().cash_paise == 88_000 * RUPEE

    run = agent.approve(run.id, plan(run, "delay_payment", reference="PO-221"))
    assert run.state == "resolved"
    assert agent.ledger.invoice(ids(agent)["PO-221"]).due_on == nov(13)

    # Two customers say they will pay late: the same run reopens.
    delay_customers(agent)
    run = agent.refresh(run.id)
    assert (run.state, run.replans) == ("awaiting_approval", 1)

    # The supplier rejects the split. It has no effect and is not offered again.
    before = agent.ledger.position().version
    run = agent.approve(run.id, plan(run, "split_payment"))
    assert agent.ledger.position().version == before
    assert (run.state, run.replans) == ("awaiting_approval", 2)
    assert [a.reference for o in run.offers for a in o.plan.actions] == ["INV-287"]

    # A promise is not a resolution.
    run = agent.approve(run.id, plan(run, "chase_receivable"))
    assert run.state == "awaiting_receipt"
    assert forecast(agent.ledger.position()).lowest_paise == 20_000 * RUPEE
    assert agent.refresh(run.id).state == "awaiting_receipt"

    receipt = SettlementIn(occurred_on=nov(6))
    agent.ledger.settle_invoice("receipt", ids(agent)["INV-287"], receipt)
    run = agent.refresh(run.id)
    assert (run.state, run.replans) == ("resolved", 2)
    assert forecast(agent.ledger.position()).lowest_paise == 35_000 * RUPEE
    assert agent.ledger.trial_balance().balanced


def test_the_same_story_day_by_day(agent: Agent) -> None:
    """Letting the days pass must land exactly where the forecast said."""
    run = agent.start()
    agent.approve(run.id, plan(run, "delay_payment", reference="PO-221"))
    expected = [day.balance_paise for day in forecast(agent.ledger.position()).days]
    actual = []
    for n in range(14):
        agent.world.end_day(f"d{n}", DayIn())
        actual.append(agent.ledger.position().cash_paise)
    assert actual == expected
    assert [i.reference for i in agent.ledger.invoices(status="open")] == ["INV-287"]


# --- endings ---


def test_no_shortfall_means_no_action(agent: Agent) -> None:
    settings = agent.ledger.position().settings
    agent.ledger.save_settings("s", settings.model_copy(update={"reserve_paise": 0}))
    run = agent.start()
    assert (run.state, run.offers, run.actions) == ("no_action", [], [])


def test_no_safe_plan_is_escalated(agent: Agent) -> None:
    settings = agent.ledger.position().settings
    agent.ledger.save_settings("s", settings.model_copy(update={"reserve_paise": 9_000_000}))
    run = agent.start()
    assert (run.state, run.offers) == ("escalated", [])


def test_declining_hands_over_to_the_owner(agent: Agent) -> None:
    run = agent.decline(agent.start().id)
    assert (run.state, run.actions) == ("escalated", [])
    with pytest.raises(Conflict):
        agent.approve(run.id, run.offers[0].plan.id)
    with pytest.raises(Conflict):
        agent.decline(run.id)


def test_failed_actions_are_never_repeated_and_stop_after_three_replans(agent: Agent) -> None:
    refuse: list[Reply] = ["rejected"]
    script = {
        f"{kind}:{ref}": refuse
        for kind in ("delay_payment", "split_payment")
        for ref in ("PO-221", "VW-118", "EXTRA-1", "EXTRA-2", "EXTRA-3")
    }
    agent.world.set_script(Script(replies=script))
    for n in (1, 2, 3):
        extra = bill(f"EXTRA-{n}", 2_000_000).model_copy(update={"due_on": nov(7)})
        agent.ledger.create_invoice(f"x{n}", extra)
    settings = agent.ledger.position().settings
    more_sales = settings.model_copy(update={"daily_sales_paise": 1_700_000})
    agent.ledger.save_settings("s", more_sales)

    run = agent.start()
    rounds = 0
    while run.state == "awaiting_approval":
        rounds += 1
        run = agent.approve(run.id, run.offers[0].plan.id)
    assert run.state == "escalated"
    assert (rounds, run.replans, run.reason) == (4, 3, "still short after 3 replans")
    # A pair's second action is left pending when its first is refused, so it was never tried.
    tried = [record for record in run.actions if record.status != "pending"]
    assert [record.status for record in tried] == ["rejected"] * 4
    assert set(Counter(record.action.invoice_id for record in tried).values()) == {1}


def test_a_broken_promise_reopens_planning_without_asking_again(agent: Agent) -> None:
    agent.world.set_script(
        Script(replies={"split_payment:VW-118": ["rejected"]}, breaks_promise=["INV-287"])
    )
    run = agent.start()
    run = agent.approve(run.id, plan(run, "delay_payment", reference="PO-221"))
    delay_customers(agent)
    run = agent.refresh(run.id)
    run = agent.approve(run.id, plan(run, "chase_receivable"))
    assert run.state == "awaiting_receipt"
    for n in range(5):
        agent.world.end_day(f"d{n}", DayIn())
    run = agent.refresh(run.id)
    assert run.state == "awaiting_approval"
    assert {a.reference for o in run.offers for a in o.plan.actions} == {"VW-118"}


@pytest.mark.parametrize(
    ("replies", "status", "asked"),
    [
        (["error", "accepted"], "done", 2),
        (["error"], "failed", 3),
        (["no_reply"], "failed", 1),
    ],
)
def test_tool_failures_are_retried_then_reported(
    agent: Agent, replies: list[Reply], status: str, asked: int
) -> None:
    agent.world.set_script(Script(replies={"delay_payment:PO-221": replies}))
    run = agent.start()
    run = agent.approve(run.id, plan(run, "delay_payment", reference="PO-221"))
    assert run.actions[0].status == status
    with agent.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM sim_replies").fetchone()[0] == asked


def test_a_second_action_is_skipped_when_the_first_is_refused(agent: Agent) -> None:
    agent.world.set_script(Script(replies={"split_payment:PO-221": ["rejected"]}))
    run = agent.start()
    run = agent.approve(run.id, plan(run, "split_payment", "split_payment"))
    assert [record.status for record in run.actions] == ["rejected", "pending"]


def test_both_actions_of_a_plan_run(agent: Agent) -> None:
    run = agent.start()
    run = agent.approve(run.id, plan(run, "split_payment", "split_payment"))
    assert [record.status for record in run.actions] == ["done", "done"]
    assert run.state == "resolved"
    assert forecast(agent.ledger.position()).lowest_paise == 36_000 * RUPEE


# --- the gate ---


def asked(agent: Agent) -> int:
    with agent.db.read() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM sim_replies").fetchone()[0])


def test_nothing_runs_before_approval(agent: Agent) -> None:
    before = agent.ledger.position()
    run = agent.start()
    agent.refresh(run.id)
    assert agent.start().id == run.id
    assert asked(agent) == 0
    assert agent.ledger.position() == before
    with pytest.raises(NotFound, match="not on offer"):
        agent.approve(run.id, "made-up")
    with pytest.raises(NotFound):
        agent.approve(99, "made-up")


def test_approval_is_void_once_the_numbers_change(agent: Agent) -> None:
    run = agent.start()
    delay_customers(agent)
    stale = run.offers[0].plan.id
    run = agent.approve(run.id, stale)
    assert asked(agent) == 0
    assert "gate_refused" in kinds(run)
    assert (run.state, run.replans) == ("awaiting_approval", 0)
    assert stale not in [offer.plan.id for offer in run.offers]


def test_refresh_replaces_plans_when_the_numbers_change(agent: Agent) -> None:
    run = agent.start()
    same = agent.refresh(run.id)
    assert same.round == run.round
    delay_customers(agent)
    changed = agent.refresh(run.id)
    assert changed.round == run.round + 1
    assert "plans_expired" in kinds(changed)


def acting(agent: Agent, change: Callable[[sqlite3.Connection, int], None]) -> Run:
    """Approve, but alter the database just before the action would run."""
    run = agent.start()
    chosen = run.offers[0].plan.id
    real = agent._advance

    def tampered(run_id: int) -> Run:
        with agent.db.write() as conn:
            change(conn, run_id)
        agent._advance = real  # type: ignore[method-assign]
        return real(run_id)

    agent._advance = tampered  # type: ignore[method-assign]
    return agent.approve(run.id, chosen)


def _sql(*statements: str) -> Callable[[sqlite3.Connection, int], None]:
    def change(conn: sqlite3.Connection, _: int) -> None:
        for statement in statements:
            conn.execute(statement)

    return change


def _swap_plan(conn: sqlite3.Connection, _: int) -> None:
    """Point the approved plan and its action at a bill that must never be delayed."""
    conn.execute("DROP TRIGGER plans_no_update")
    conn.execute("DROP TRIGGER actions_only_progress")
    row = conn.execute("SELECT rowid, body FROM plans WHERE rank = 0").fetchone()
    body: dict[str, Any] = json.loads(row["body"])
    body["actions"][0]["invoice_id"] = 1
    conn.execute("UPDATE plans SET body = ? WHERE rowid = ?", (json.dumps(body), row["rowid"]))
    conn.execute("UPDATE actions SET body = ?", (json.dumps(body["actions"][0]),))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (_sql("DROP TRIGGER approvals_no_delete", "PRAGMA defer_foreign_keys = ON",
              "DROP TRIGGER actions_no_delete", "DELETE FROM actions", "DELETE FROM approvals"),
         None),
        (_swap_plan, "not the one that was approved"),
        (_sql("DROP TRIGGER actions_only_progress",
              "UPDATE actions SET body = json_set(body, '$.amount_paise', 1)"),
         "not the ones that were approved"),
        (_sql("UPDATE invoices SET due_on = '2026-11-08' WHERE reference = 'INV-301'"),
         "numbers changed"),
        (_sql("DROP TRIGGER approvals_no_update",
              "UPDATE approvals SET expires_at = '2026-11-02T08:00:00+00:00'"),
         "expired"),
    ],
)  # fmt: skip
def test_the_gate_refuses(
    agent: Agent, change: Callable[[sqlite3.Connection, int], None], reason: str | None
) -> None:
    run = acting(agent, change)
    assert asked(agent) == 0
    assert all(record.status != "done" for record in run.actions)
    denied = [call for call in agent.tool_calls(run.id) if call.status == "denied"]
    if reason:
        assert reason in denied[0].result


def test_the_gate_refuses_when_called_directly(agent: Agent, clock: Clock) -> None:
    """The orchestrator never does these; the gate must not rely on that."""
    run = agent.start()

    def claim(round_: int, seq: int) -> None:
        with agent.db.write() as conn:
            gate.claim(conn, run.id, round_, seq, clock())

    with pytest.raises(gate.Refused, match="not in the acting state"):
        claim(1, 0)
    with agent.db.write() as conn:
        conn.execute("UPDATE runs SET state = 'acting'")
    with pytest.raises(gate.Refused, match="no owner approval"):
        claim(1, 0)
    with agent.db.write() as conn:
        conn.execute("UPDATE runs SET state = 'awaiting_approval'")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(agent, "_advance", agent.run)
        agent.approve(run.id, plan(run, "split_payment", "split_payment"))
    for seq in (-1, 2):
        with pytest.raises(gate.Refused, match="not part of the approved plan"):
            claim(1, seq)
    with pytest.raises(gate.Refused, match="earlier action has not succeeded"):
        claim(1, 1)
    with pytest.raises(gate.Refused, match="acting state"):
        claim(2, 0)
    claim(1, 0)


def test_the_gate_rechecks_owner_rules(agent: Agent, monkeypatch: pytest.MonkeyPatch) -> None:
    """Even if planning were wrong, a rent delay the owner clicked on would not run."""

    def bad_plans(position: Any, exclude: Any = ()) -> list[Any]:
        from liquidity_agent.engine import Plan, plan_id

        (rent,) = [i for i in position.invoices if i.reference == "RENT-NOV"]
        action = Action(
            kind="delay_payment",
            invoice_id=rent.id,
            reference="RENT-NOV",
            counterparty=rent.counterparty,
            amount_paise=rent.amount_paise,
            new_date=nov(12),
        )
        return [
            Plan(
                id=plan_id(position.version, [action]),
                data_version=position.version,
                actions=[action],
                before_paise=0,
                after_paise=1,
                lowest_on=nov(7),
            )
        ]

    monkeypatch.setattr(agent_module, "plans", bad_plans)
    run = agent.start()
    run = agent.approve(run.id, run.offers[0].plan.id)
    assert asked(agent) == 0
    denied = [c for c in agent.tool_calls(run.id) if c.status == "denied"]
    assert "rent is never delayed" in denied[0].result


# --- repeats, races and crashes ---


def test_approving_twice_acts_once(agent: Agent) -> None:
    run = agent.start()
    chosen = run.offers[0].plan.id
    first = agent.approve(run.id, chosen)
    assert agent.approve(run.id, chosen) == first
    assert asked(agent) == 1


def test_parallel_approvals_act_once(agent: Agent) -> None:
    run = agent.start()
    chosen = run.offers[0].plan.id
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: agent.approve(run.id, chosen), range(24)))
    assert asked(agent) == 1
    final = agent.run(run.id)
    assert (final.state, len(final.actions), final.actions[0].status) == ("resolved", 1, "done")
    assert kinds(final).count("action_result") == 1
    assert {result.id for result in results} == {run.id}


def test_parallel_starts_share_one_run(agent: Agent) -> None:
    with ThreadPoolExecutor(8) as pool:
        assert len({run.id for run in pool.map(lambda _: agent.start(), range(16))}) == 1
    assert agent.runs()[0].round == 1


class Crash(BaseException):
    """Not an Exception, so no handler can swallow it, like a killed process."""


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("point", ["before_asking", "after_asking", "while_recording"])
def test_a_crash_never_loses_or_repeats_an_action(
    agent: Agent, clock: Clock, monkeypatch: pytest.MonkeyPatch, point: str, late: bool
) -> None:
    run = agent.start()
    chosen = run.offers[0].plan.id
    with monkeypatch.context() as patch:
        real = agent.world.ask

        def ask(key: str, action: Action) -> Reply:
            if point == "after_asking":
                real(key, action)
            raise Crash

        def apply(*_: object) -> None:
            raise Crash

        if point == "while_recording":
            patch.setattr(agent_module, "_apply", apply)
        else:
            patch.setattr(agent.world, "ask", ask)
        with pytest.raises(Crash):
            agent.approve(run.id, chosen)
    assert agent.run(run.id).state == "acting"

    if late:
        clock.now += timedelta(hours=1)
    run = agent.start()  # What a restarted process does: it picks the unfinished run up.
    if late and point == "before_asking":
        # Nobody was asked, and the approval has run out: the owner must decide again.
        assert (run.state, asked(agent)) == ("awaiting_approval", 0)
        assert run.actions[0].status == "failed"
    else:
        assert (run.state, asked(agent)) == ("resolved", 1)
        assert agent.ledger.invoice(ids(agent)["PO-221"]).due_on == nov(13)


# --- the log ---


def test_every_step_is_logged_and_cannot_be_edited(agent: Agent) -> None:
    run = agent.start()
    run = agent.approve(run.id, run.offers[0].plan.id)
    calls = [(call.state, call.tool, call.status) for call in agent.tool_calls(run.id)]
    assert calls == [
        ("verifying", "verify_outcome", "ok"),
        ("planning", "get_forecast", "ok"),
        ("planning", "get_causes", "ok"),
        ("planning", "list_plans", "ok"),
        ("planning", "propose_plan", "ok"),
        ("acting", "delay_payment", "ok"),
        ("verifying", "verify_outcome", "ok"),
    ]
    wanted = ["started", "plans_offered", "approved", "action_result"]
    assert [kind for kind in kinds(run) if kind != "state"] == wanted
    for table in ("tool_calls", "events", "plans", "approvals", "actions"):
        with agent.db.write() as conn, pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"DELETE FROM {table}")  # noqa: S608


def test_a_day_that_cannot_pay_a_bill_leaves_it_open(agent: Agent) -> None:
    for n in range(4):
        agent.world.end_day(f"d{n}", DayIn(sales_paise=0))
    unpaid = [i.reference for i in agent.ledger.invoices("payable", "open")]
    # 88,000 - 4 days of 2,000 costs - 38,000 salary leaves 42,000: exactly the rent.
    assert unpaid == ["PO-221", "VW-118"]
    assert agent.ledger.position().cash_paise == 0
    first = agent.world.end_day("d0", DayIn(sales_paise=0))
    assert first.replayed
