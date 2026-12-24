"""Tool registry: which tools exist in each state, and a log row for every call."""

import json
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from .db import Database
from .engine import Plan, causes, forecast
from .models import Position

ACTION_TOOLS = ("delay_payment", "split_payment", "defer_expense", "chase_receivable")
ALLOWED: dict[str, tuple[str, ...]] = {
    "planning": ("get_forecast", "get_causes", "list_plans", "propose_plan"),
    "acting": ACTION_TOOLS,
    "verifying": ("verify_outcome",),
}


class ToolError(Exception):
    """The call was understood but cannot be done. The message is safe to show the model."""


class Denied(ToolError):
    """The call is not allowed."""


def rupees(paise: int) -> str:
    """Format with Indian digit grouping: 13600000 -> ₹1,36,000."""
    whole, part = divmod(abs(paise), 100)
    text = str(whole)
    head, tail = text[:-3], text[-3:]
    head = re.sub(r"(?<=\d)(?=(\d\d)+$)", ",", head)
    sign = "-" if paise < 0 else ""
    return f"{sign}₹{head + ',' if head else ''}{tail}{f'.{part:02}' if part else ''}"


class Registry:
    """Runs tools for one run in one state and records each call, whatever its outcome."""

    def __init__(self, db: Database, run_id: int, state: str, policy: str) -> None:
        self._db, self._run_id, self._state, self._policy = db, run_id, state, policy

    def call(self, tool: str, arguments: dict[str, Any], work: Callable[[], Any]) -> Any:
        started = time.monotonic()
        status, result = "error", "crashed"
        try:
            if tool not in ALLOWED.get(self._state, ()):
                raise Denied(f"{tool} is not allowed while {self._state}")
            value = work()
            status, result = "ok", _dump(value)
            return value
        except ToolError as error:
            status, result = "denied" if isinstance(error, Denied) else "error", str(error)
            raise
        except Exception as error:
            result = type(error).__name__
            raise
        finally:
            with self._db.write() as conn:
                conn.execute(
                    "INSERT INTO tool_calls (run_id, state, tool, arguments, status, result,"
                    " policy, latency_ms, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        self._run_id,
                        self._state,
                        tool,
                        _dump(arguments),
                        status,
                        result,
                        self._policy,
                        round((time.monotonic() - started) * 1000),
                        datetime.now(UTC).isoformat(),
                    ),
                )


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


# What the policies see. Amounts are already formatted, so the model has no sums to do.


def describe_forecast(position: Position) -> dict[str, Any]:
    result = forecast(position)
    return {
        "today": position.settings.today,
        "cash_now": rupees(position.cash_paise),
        "reserve": rupees(position.settings.reserve_paise),
        "lowest_cash": rupees(result.lowest_paise),
        "lowest_on": result.lowest_on,
        "first_day_below_reserve": result.first_breach_on,
        "shortfall": rupees(result.shortfall_paise),
    }


def describe_causes(position: Position) -> list[dict[str, Any]]:
    return [
        {
            "reference": cause.reference,
            "counterparty": cause.counterparty,
            "kind": cause.kind,
            "amount": rupees(cause.amount_paise),
            "lowest_cash_would_rise_by": rupees(cause.improvement_paise),
        }
        for cause in causes(position)
    ]


def describe_plans(plans: list[Plan]) -> list[dict[str, Any]]:
    return [
        {
            "plan_id": plan.id[:12],
            "lowest_cash_before": rupees(plan.before_paise),
            "lowest_cash_after": rupees(plan.after_paise),
            "actions": [
                {
                    "action": action.kind,
                    "reference": action.reference,
                    "counterparty": action.counterparty,
                    "amount": rupees(action.amount_paise),
                    "new_date": action.new_date,
                }
                for action in plan.actions
            ],
        }
        for plan in plans
    ]
