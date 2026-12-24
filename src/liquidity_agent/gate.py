"""The approval gate: the only way to an action.

`claim` runs inside the write transaction that marks the action as running, so nothing it checks
can change between the check and the claim.
"""

import json
import sqlite3
from datetime import datetime

from .db import Joined
from .engine import Action, Plan, plan_id, rule_violations
from .ledger import Ledger


class Refused(Exception):
    """The gate said no. Nothing ran."""


def claim(
    conn: sqlite3.Connection, run_id: int, round_: int, seq: int, now: datetime
) -> Action | None:
    """Check everything, mark the action as running and return it. None if it already finished."""
    run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    if run is None or run["state"] != "acting" or run["round"] != round_:
        raise Refused("the run is not in the acting state")
    approval = conn.execute(
        "SELECT * FROM approvals WHERE run_id = ? AND round = ?", (run_id, run["round"])
    ).fetchone()
    if approval is None:
        raise Refused("no owner approval")
    offered = conn.execute(
        "SELECT body FROM plans WHERE run_id = ? AND round = ? AND plan_id = ?",
        (run_id, run["round"], approval["plan_id"]),
    ).fetchone()
    plan = Plan.model_validate_json(offered["body"])
    if plan_id(plan.data_version, plan.actions) != approval["plan_id"]:
        raise Refused("the plan is not the one that was approved")

    rows = conn.execute(
        "SELECT * FROM actions WHERE run_id = ? AND round = ? ORDER BY seq", (run_id, run["round"])
    ).fetchall()
    if [Action.model_validate(json.loads(row["body"])) for row in rows] != plan.actions:
        raise Refused("the actions are not the ones that were approved")
    if not 0 <= seq < len(rows):
        raise Refused("the action is not part of the approved plan")
    if rows[seq]["status"] in ("done", "rejected", "failed"):
        return None
    if any(row["status"] != "done" for row in rows[:seq]):
        raise Refused("an earlier action has not succeeded")

    if now >= datetime.fromisoformat(approval["expires_at"]):
        raise Refused("the approval has expired")
    position = Ledger(Joined(conn)).position()
    if position.version != run["expected_version"]:
        raise Refused("the numbers changed after approval")
    problems = rule_violations(position, plan.actions[seq:], count_promises=seq > 0)
    if problems:
        raise Refused("owner rules: " + "; ".join(problems))

    conn.execute(
        "UPDATE actions SET status = 'running' WHERE run_id = ? AND round = ? AND seq = ?",
        (run_id, run["round"], seq),
    )
    return plan.actions[seq]
