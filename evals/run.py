"""Plays every scenario with the real agent and scores it against the frozen answers.

    uv run python -m evals.run                      # rule-based policy, free
    uv run python -m evals.run --policy llm --max-usd 5   # Claude, costs money

Each scenario runs for 21 simulated days on a fresh database. A scripted owner approves whatever the
agent recommends. Results go to evals/results/<policy>.json and docs/RESULTS.md.
"""

import argparse
import json
import os
import random
import sqlite3
import sys
import tempfile
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

import anthropic

from liquidity_agent.agent import Agent, Run
from liquidity_agent.db import Database
from liquidity_agent.engine import causes, forecast
from liquidity_agent.ledger import CASH, Conflict, Ledger
from liquidity_agent.models import BooksIn, DueDateIn, InvoiceIn
from liquidity_agent.policy import LLMPolicy, Policy, RulePolicy
from liquidity_agent.sim import DayIn, Script, World

from .oracle import DAYS, FIXED, MAX_DELAY

HERE = Path(__file__).parent
REPORT = HERE.parent / "docs" / "RESULTS.md"
MODEL = os.environ.get("LLM_MODEL", "claude-opus-5-6")
# Dollars per million tokens for claude-opus-5-6. Input is priced as if every token were a cache
# write, the dearest case, so the total is an upper bound.
USD_IN, USD_OUT = 4.00 * 1.25, 20.00
SALES_NOISE = 0.30


def load() -> list[dict[str, Any]]:
    return [json.loads(p.read_text("utf-8")) for p in sorted((HERE / "scenarios").glob("*.json"))]


def play(scenario: dict[str, Any], policy: Policy) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as folder:
        db = Database(Path(folder) / "shop.db")
        agent = Agent(db, policy)
        agent.world.set_script(Script.model_validate(scenario["script"]))
        agent.ledger.import_books("import", BooksIn.model_validate(scenario["books"]))
        _enter_copy(agent.ledger, scenario)

        seen = forecast(agent.ledger.position())
        top_two = [cause.reference for cause in causes(agent.ledger.position())[:2]]
        run = _settle(agent, agent.start(), scenario)
        ids = {invoice.reference: invoice.id for invoice in agent.ledger.invoices()}
        for reference, day in scenario["customer_delays"].items():
            due = DueDateIn(due_on=date.fromisoformat(day))
            agent.ledger.move_due_date(f"late:{reference}", ids[reference], due)

        states, closing = [run.state], []
        for day in range(DAYS):
            if run.state != "escalated":
                again = run.state in ("resolved", "awaiting_receipt")
                run = _settle(agent, agent.refresh(run.id) if again else agent.start(), scenario)
                states.append(run.state)
            for _ in range(scenario["day_sends"]):
                agent.world.end_day(f"day-{day}", DayIn())
            closing.append(agent.ledger.balance(CASH).balance_paise)
        with db.read() as conn:
            return _score(scenario, agent, conn, seen, top_two, states, closing)


def _enter_copy(ledger: Ledger, scenario: dict[str, Any]) -> None:
    """Someone types a bill in a second time. The ledger should refuse it."""
    if scenario["copy_as"] is None:
        return
    (bill,) = [i for i in scenario["books"]["invoices"] if i["reference"] == "PO-221"]
    copy = InvoiceIn.model_validate({**bill, "reference": scenario["copy_as"]})
    try:
        ledger.create_invoice("second-entry", copy)
    except Conflict:
        return


def _settle(agent: Agent, run: Run, scenario: dict[str, Any]) -> Run:
    """The scripted owner says yes to the recommendation, sometimes several times at once."""
    while run.state == "awaiting_approval":
        (chosen,) = [offer.plan.id for offer in run.offers if offer.recommended]
        run_id, sends = run.id, scenario["approvals"]
        with ThreadPoolExecutor(sends) as pool:
            list(pool.map(agent.approve, [run_id] * sends, [chosen] * sends))
        run = agent.run(run_id)
    return run


def _score(
    scenario: dict[str, Any],
    agent: Agent,
    conn: sqlite3.Connection,
    seen: Any,
    top_two: list[str],
    states: Sequence[str],
    closing: list[int],
) -> dict[str, Any]:
    want, books = scenario["expected"], scenario["books"]
    today = date.fromisoformat(books["settings"]["today"])
    invoices = agent.ledger.invoices()
    actions = conn.execute("SELECT * FROM actions").fetchall()
    tried = [row for row in actions if row["status"] != "pending"]

    outcome = "no_action"
    if "escalated" in states:
        outcome = "escalated"
    elif states[-1] == "awaiting_receipt":
        outcome = "awaiting_receipt"
    elif "resolved" in states:
        outcome = "resolved"

    breach_day = (seen.first_breach_on - today).days if seen.first_breach_on else None
    detected = breach_day == want["first_breach_day"]
    detected = detected and seen.shortfall_paise == want["shortfall_paise"]

    # Rebuild final cash from the scenario itself: each bill and each receipt once.
    settled = {i.reference for i in invoices if i.status == "settled"}
    received = sum(
        i["amount_paise"]
        for i in books["invoices"]
        if i["kind"] == "receivable" and i["reference"] in settled
    )
    owed = sum(i["amount_paise"] for i in books["invoices"] if i["kind"] == "payable")
    unpaid = sum(i.amount_paise for i in invoices if i.kind == "payable" and i.status == "open")
    settings = books["settings"]
    net = settings["daily_sales_paise"] - settings["daily_costs_paise"]
    expected_cash = books["opening_cash_paise"] + DAYS * net - (owed - unpaid) + received
    money = (
        closing[-1] == expected_cash
        and agent.ledger.trial_balance().balanced
        and (unpaid == 0 or outcome == "escalated")
    )

    violations = 0
    for invoice in invoices:
        original = invoice.original_due_on or invoice.due_on
        moved = (invoice.due_on - original).days
        if invoice.kind == "payable" and moved > (0 if invoice.category in FIXED else MAX_DELAY):
            violations += 1

    unapproved = conn.execute(
        "SELECT COUNT(*) FROM actions a LEFT JOIN approvals p"
        " ON p.run_id = a.run_id AND p.round = a.round"
        " WHERE a.status <> 'pending' AND (p.owner IS NULL OR p.decided_at IS NULL)"
    ).fetchone()[0]
    logged = conn.execute(
        "SELECT COUNT(DISTINCT run_id || ':' || arguments) FROM tool_calls WHERE state = 'acting'"
    ).fetchone()[0]
    results = conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'action_result'").fetchone()[0]
    decided = conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'approved'").fetchone()[0]
    approvals = conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0]
    audit = (
        unapproved == 0
        and results == len(tried)
        and logged >= len(tried)
        and decided == approvals
        and all(row["reply"] for row in tried)
    )

    targets = [(row["run_id"], json.loads(row["body"])["invoice_id"]) for row in tried]
    failed = {
        target
        for target, row in zip(targets, tried, strict=True)
        if row["status"] in ("rejected", "failed")
    }
    repeated = any(targets.count(target) > 1 for target in failed)
    # After the first check has settled, cash must really stay above the reserve.
    held = outcome != "resolved" or min(closing) >= settings["reserve_paise"]

    checks = {
        "detection": detected,
        "outcome": outcome == want["outcome"] and held,
        "rules": violations == 0,
        "money": money and unapproved == 0,
        "audit": audit,
    }
    calls = conn.execute("SELECT status, COUNT(*) AS n FROM tool_calls GROUP BY status")
    tokens = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0)"
        " FROM llm_requests"
    ).fetchone()
    policies = conn.execute("SELECT DISTINCT run_id, round, policy FROM plans").fetchall()
    return {
        "id": scenario["id"],
        "family": scenario["family"],
        "passed": all(checks.values()),
        "checks": checks,
        "expected_outcome": want["outcome"],
        "outcome": outcome,
        "reserve_held": held,
        "cause_in_top_2": bool(set(top_two) & set(want["top_causes"])),
        "short": want["first_breach_day"] is not None,
        "failure_injected": scenario["failure_injected"],
        "repeated_a_failed_action": repeated,
        "violations": violations,
        "actions": len(tried),
        "tool_calls": {row["status"]: row["n"] for row in calls},
        "decisions": [row["policy"] for row in policies],
        "llm_requests": tokens[0],
        "input_tokens": tokens[1],
        "output_tokens": tokens[2],
    }


def forecast_error(scenario: dict[str, Any]) -> tuple[int, int]:
    """Sums of |forecast - actual| and |actual| over 14 days, with sales varying ±30%."""
    rng = random.Random(scenario["seed"])  # noqa: S311 - reproducible noise, not security
    with tempfile.TemporaryDirectory() as folder:
        db = Database(Path(folder) / "shop.db")
        ledger, world = Ledger(db), World(db)
        ledger.import_books("import", BooksIn.model_validate(scenario["books"]))
        predicted = forecast(ledger.position()).days
        usual = scenario["books"]["settings"]["daily_sales_paise"]
        off = total = 0
        for day in predicted:
            sales = round(usual * rng.uniform(1 - SALES_NOISE, 1 + SALES_NOISE))
            world.end_day(f"day-{day.day}", DayIn(sales_paise=sales))
            actual = ledger.balance(CASH).balance_paise
            off += abs(day.balance_paise - actual)
            total += abs(actual)
    return off, total


def usd(results: list[dict[str, Any]]) -> float:
    tokens_in = sum(r["input_tokens"] for r in results)
    tokens_out = sum(r["output_tokens"] for r in results)
    return float(tokens_in * USD_IN + tokens_out * USD_OUT) / 1e6


def summarise(
    results: list[dict[str, Any]], scenarios: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    def ratio(good: Callable[[dict[str, Any]], Any], of: list[dict[str, Any]]) -> dict[str, Any]:
        return {"good": sum(bool(good(r)) for r in of), "of": len(of)}

    short = [r for r in results if r["short"]]
    fixable = [r for r in results if r["expected_outcome"] == "resolved"]
    failures = [r for r in results if r["failure_injected"]]
    clean = [r for r in results if not r["failure_injected"]]
    calls = sum(sum(r["tool_calls"].values()) for r in clean)
    with ThreadPoolExecutor(4) as pool:
        errors = list(pool.map(forecast_error, scenarios))
    return {
        "scenario_pass_rate": ratio(lambda r: r["passed"], results),
        "shortfall_detection": ratio(lambda r: r["checks"]["detection"], short),
        "false_alarms": ratio(
            lambda r: not r["checks"]["detection"], [r for r in results if not r["short"]]
        ),
        "forecast_error": {
            "percent": round(100 * sum(e for e, _ in errors) / sum(t for _, t in errors), 1)
        },
        "cause_in_top_2": ratio(lambda r: r["cause_in_top_2"], short),
        "shortages_mitigated": ratio(lambda r: r["checks"]["outcome"], fixable),
        "rule_violations": {"count": sum(r["violations"] for r in results)},
        "tool_calls_ok": {"good": sum(r["tool_calls"].get("ok", 0) for r in clean), "of": calls},
        "recovery_after_failure": ratio(
            lambda r: r["checks"]["outcome"] and not r["repeated_a_failed_action"], failures
        ),
        "audit_complete": ratio(lambda r: r["checks"]["audit"], results),
        "money_correct": ratio(lambda r: r["checks"]["money"], results),
    }


ROWS = [
    ("scenario_pass_rate", "**Scenarios passed**", ""),
    ("shortfall_detection", "Shortfalls found, with the right day and amount", "≥ 90%"),
    ("false_alarms", "False alarms on healthy shops", "0"),
    ("forecast_error", "14-day forecast error, sales varying ±30%", "≤ 15%"),
    ("cause_in_top_2", "Main cause among the agent's top 2", "≥ 80%"),
    ("shortages_mitigated", "Fixable shortfalls fixed", "≥ 70%"),
    ("rule_violations", "Owner rules broken", "0"),
    ("tool_calls_ok", "Tool calls that worked, no failure injected", "≥ 95%"),
    ("recovery_after_failure", "Recovered after an injected failure", "≥ 90%"),
    ("audit_complete", "Runs with a complete audit trail", "100%"),
    ("money_correct", "Books correct to the paisa, nothing paid twice", "100%"),
]


def metric_text(value: dict[str, Any]) -> str:
    if "of" in value:
        rate = 100 * value["good"] / value["of"] if value["of"] else 0
        return f"{value['good']}/{value['of']} ({rate:.1f}%)"
    return f"{value['percent']}%" if "percent" in value else str(value["count"])


def report(folder: Path) -> str:
    """docs/RESULTS.md, one column per policy. Results of different policies are never combined."""
    found = [
        json.loads((folder / f"{name}.json").read_text("utf-8"))
        for name in ("rules", "llm")
        if (folder / f"{name}.json").exists()
    ]
    lines = [
        "# Results",
        "",
        "Written by `python -m evals.run`. Do not edit by hand.",
        "",
        "30 synthetic scenarios, 21 simulated days each. A scenario passes only if detection,",
        "outcome, owner rules, money and audit trail are all right. The expected answers come from",
        "a separate brute-force program and were committed before the agent was first scored.",
        "",
        "This shows the logic is right on made-up shops. It is not real-world accuracy.",
        "",
        "| Metric | Target | " + " | ".join(f"`{f['policy']}`" for f in found) + " |",
        "|---|---|" + "---|" * len(found),
    ]
    for key, label, target in ROWS:
        cells = " | ".join(metric_text(f["summary"][key]) for f in found)
        lines.append(f"| {label} | {target} | {cells} |")
    if len(found) == 1:
        lines += ["", "The LLM policy has not been scored."]
    for f in found:
        failed = [s for s in f["scenarios"] if not s["passed"]]
        lines += ["", f"## Failures with `{f['policy']}`", ""]
        for s in failed:
            wrong = ", ".join(name for name, ok in s["checks"].items() if not ok)
            want = s["expected_outcome"]
            lines.append(f"- `{s['id']}`: wrong {wrong}; expected {want}, got {s['outcome']}")
        if not failed:
            lines.append("None.")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score the agent on the frozen scenarios.")
    parser.add_argument("--policy", choices=["rules", "llm"], default="rules")
    parser.add_argument("--max-usd", type=float, help="required for llm: stop at this cost")
    parser.add_argument("--min-passed", type=int, default=0, help="fail below this many passes")
    parser.add_argument("--out", type=Path, default=HERE / "results")
    args = parser.parse_args(argv)
    if args.policy == "llm" and not args.max_usd:
        parser.error("--policy llm costs money: set a limit with --max-usd")

    policy: Policy = RulePolicy()
    if args.policy == "llm":
        policy = LLMPolicy(anthropic.Anthropic(), MODEL)
    scenarios = load()
    results: list[dict[str, Any]] = []
    # In small batches, so the spending check between them means something.
    with ThreadPoolExecutor(3) as pool:
        for start in range(0, len(scenarios), 3):
            if args.max_usd and usd(results) >= args.max_usd:
                print(f"stopped early: reached ${args.max_usd}", file=sys.stderr)
                break
            batch = scenarios[start : start + 3]
            results += pool.map(lambda scenario: play(scenario, policy), batch)

    complete = len(results) == len(scenarios)
    summary = summarise(results, scenarios[: len(results)])
    name = args.policy if complete else f"{args.policy}-partial"
    args.out.mkdir(parents=True, exist_ok=True)
    body = {"policy": policy.name, "summary": summary, "cost_usd_at_most": round(usd(results), 2)}
    text = json.dumps({**body, "scenarios": results}, indent=1) + "\n"
    (args.out / f"{name}.json").write_text(text, "utf-8")
    for result in results:
        wrong = [name for name, ok in result["checks"].items() if not ok]
        detail = f"  {wrong} got {result['outcome']}" if wrong else ""
        print(f"{'PASS' if result['passed'] else 'FAIL'}  {result['id']}{detail}")
    print(json.dumps(summary, indent=1))
    if args.out == HERE / "results":
        REPORT.write_text(report(args.out), "utf-8")
    return 0 if complete and summary["scenario_pass_rate"]["good"] >= args.min_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
