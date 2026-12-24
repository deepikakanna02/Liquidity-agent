"""Choosing one of the plans the engine validated. The rule-based way; llm.py has the other."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from .engine import Action, Plan
from .models import Position
from .tools import (
    Registry,
    describe_causes,
    describe_forecast,
    describe_plans,
    rupees,
)


@dataclass(frozen=True)
class Choice:
    plan_id: str
    explanation: str
    messages: dict[str, str]
    """Draft message per invoice reference, shown to the owner before approval."""
    policy: str


class PolicyFailed(Exception):
    """This policy could not produce a usable choice."""


LogRequest = Callable[[str, str, int, int, int], None]


class Policy(Protocol):
    name: str

    def choose(
        self, position: Position, plans: list[Plan], tools: Registry, log: LogRequest
    ) -> Choice: ...


class RulePolicy:
    """Takes the engine's top-ranked plan and explains it from a template."""

    name = "rules"

    def choose(
        self, position: Position, plans: list[Plan], tools: Registry, log: LogRequest
    ) -> Choice:
        tools.call("get_forecast", {}, lambda: describe_forecast(position))
        tools.call("get_causes", {}, lambda: describe_causes(position))
        tools.call("list_plans", {}, lambda: describe_plans(plans))
        best = plans[0]
        choice = Choice(
            plan_id=best.id,
            explanation=(
                f"Lowest cash rises from {rupees(best.before_paise)} to"
                f" {rupees(best.after_paise)}, above the {rupees(position.settings.reserve_paise)}"
                f" reserve, with {len(best.actions)} action{'s' * (len(best.actions) > 1)}."
            ),
            messages={action.reference: template(action) for action in best.actions},
            policy=self.name,
        )
        tools.call("propose_plan", {"plan_id": best.id[:12]}, lambda: "recorded")
        return choice


def template(action: Action) -> str:
    amount, day = rupees(action.amount_paise), f"{action.new_date.day} {action.new_date:%B %Y}"
    who, ref = action.counterparty, action.reference
    if action.kind == "chase_receivable":
        return f"Hello {who}, invoice {ref} for {amount} is overdue. Could you pay it by {day}?"
    if action.kind == "split_payment":
        return f"Hello {who}, could we pay {amount} of {ref} on {day} and the rest on time?"
    return f"Hello {who}, could we pay {amount} for {ref} on {day} instead?"
