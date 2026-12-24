import ast
import json
from pathlib import Path
from typing import Any

import pytest
from evals import oracle, run
from evals.generate import build
from evals.report import report

from liquidity_agent import agent as agent_module
from liquidity_agent import engine
from liquidity_agent.agent import Agent
from liquidity_agent.models import Position
from liquidity_agent.policy import RulePolicy

SCENARIOS = {scenario["id"]: scenario for scenario in run.load()}


def test_the_frozen_files_are_what_the_generator_makes() -> None:
    assert list(SCENARIOS.values()) == json.loads(json.dumps(build()))
    assert len(SCENARIOS) == 30
    families = [scenario["family"] for scenario in SCENARIOS.values()]
    assert {name: families.count(name) for name in set(families)} == {
        "cash_crunch": 10,
        "late_invoice": 10,
        "duplicate_payment": 10,
    }


def test_the_oracle_shares_no_code_with_the_agent() -> None:
    assert oracle.__file__
    tree = ast.parse(Path(oracle.__file__).read_text("utf-8"))
    modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    names = {a.name for node in ast.walk(tree) if isinstance(node, ast.Import) for a in node.names}
    assert modules | names == {"collections.abc", "dataclasses", "itertools"}


def test_the_demo_answer_matches_the_hand_checked_one() -> None:
    """Cash falls to ₹8,000 against a ₹25,000 reserve on 7 November."""
    expected = SCENARIOS["01-demo"]["expected"]
    assert expected["first_breach_day"] == 5
    assert expected["shortfall_paise"] == 17_000 * 100


def score(scenario: str) -> dict[str, bool]:
    checks: dict[str, bool] = run.play(SCENARIOS[scenario], RulePolicy())["checks"]
    return checks


def test_a_sound_agent_passes() -> None:
    assert all(score("01-demo").values())


# A scorer that cannot fail measures nothing, so break the agent and see each check notice.


def test_scorer_notices_a_missed_shortfall(monkeypatch: pytest.MonkeyPatch) -> None:
    def blind(position: Position, **_: object) -> engine.Forecast:
        rich = position.model_copy(update={"cash_paise": position.cash_paise + 10**9})
        return engine.forecast(rich)

    monkeypatch.setattr(run, "forecast", blind)
    monkeypatch.setattr(agent_module, "forecast", blind)
    checks = score("02-plain")
    assert not checks["detection"]
    assert not checks["outcome"]


def test_scorer_notices_a_bill_paid_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Accept the retyped bill under a new number, as a ledger without the check would."""

    def careless(ledger: object, scenario: dict[str, object]) -> None:
        from liquidity_agent.ledger import Ledger
        from liquidity_agent.models import InvoiceIn

        assert isinstance(ledger, Ledger)
        books = scenario["books"]
        assert isinstance(books, dict)
        (bill,) = [i for i in books["invoices"] if i["reference"] == "PO-221"]
        ledger.create_invoice("x", InvoiceIn.model_validate({**bill, "reference": "COPY-9"}))

    monkeypatch.setattr(run, "_enter_copy", careless)
    assert not score("21-bill-entered-twice")["money"]


def test_scorer_notices_broken_owner_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    real = Agent.start

    def delays_rent(self: Agent) -> object:
        from datetime import date

        from liquidity_agent.models import DueDateIn

        (rent,) = [i for i in self.ledger.invoices() if i.category == "rent"]
        if rent.original_due_on is None and rent.status == "open":
            late = DueDateIn(due_on=date(2026, 11, 15))
            self.ledger.move_due_date("rent", rent.id, late)
        return real(self)

    monkeypatch.setattr(Agent, "start", delays_rent)
    assert not score("10-healthy")["rules"]


def test_scorer_notices_a_gap_in_the_audit_trail(monkeypatch: pytest.MonkeyPatch) -> None:
    real: Any = Agent._event

    def forgetful(self: Agent, conn: object, run_id: int, kind: str, *rest: object) -> None:
        if kind != "action_result":
            real(self, conn, run_id, kind, *rest)

    monkeypatch.setattr(Agent, "_event", forgetful)
    assert not score("02-plain")["audit"]


def test_the_llm_cannot_be_scored_without_a_spending_limit() -> None:
    with pytest.raises(SystemExit):
        run.main(["--policy", "llm"])


def test_the_published_results_come_from_the_stored_run() -> None:
    assert run.REPORT.read_text("utf-8") == report(run.HERE / "results")
