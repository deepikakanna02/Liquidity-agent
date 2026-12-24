"""Simulated customers, suppliers, bank and calendar. Nothing here contacts anyone."""

import json
import sqlite3
from datetime import timedelta
from typing import Annotated, Literal

from pydantic import Field

from .db import Database, Joined
from .engine import Action
from .ledger import CASH, Ledger, Written
from .models import Line, Model, Settings, SettlementIn, TransactionIn

Reply = Literal["accepted", "promised", "rejected", "no_reply", "error"]


class Script(Model):
    """How the outside world behaves.

    `replies` maps "kind:reference" to the replies given in order; the last one repeats. Without an
    entry, suppliers accept and customers promise to pay on the requested date.
    """

    replies: dict[str, Annotated[list[Reply], Field(min_length=1)]] = Field(default_factory=dict)
    breaks_promise: list[str] = Field(default_factory=list)
    """References of customers who promise and then do not pay."""
    pays_late: list[str] = Field(default_factory=list)
    """References of customers who do not pay on their due date."""


class DayIn(Model):
    """What actually happened today. Left out, the day goes as forecast."""

    sales_paise: Annotated[int, Field(strict=True, ge=0)] | None = None
    costs_paise: Annotated[int, Field(strict=True, ge=0)] | None = None


class World:
    def __init__(self, db: Database) -> None:
        self.db = db

    def set_script(self, script: Script) -> None:
        with self.db.write() as conn:
            conn.execute(
                "INSERT INTO sim_script (id, body) VALUES (1, ?)"
                " ON CONFLICT (id) DO UPDATE SET body = excluded.body",
                (script.model_dump_json(),),
            )

    def answer(self, key: str) -> Reply | None:
        """The final answer already given to this request, if it was ever sent."""
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT reply FROM sim_replies WHERE key = ? AND reply <> 'error'", (key,)
            ).fetchone()
        return row["reply"] if row else None

    def ask(self, key: str, action: Action) -> Reply:
        """Send a request. The same key always gets the same final answer."""
        target = f"{action.kind}:{action.reference}"
        final = self.answer(key)
        if final:
            return final
        with self.db.write() as conn:
            earlier = conn.execute(
                "SELECT reply FROM sim_replies WHERE key = ? ORDER BY attempt", (key,)
            ).fetchall()
            if earlier and earlier[-1]["reply"] != "error":
                raced: Reply = earlier[-1]["reply"]
                return raced
            asked = conn.execute(
                "SELECT COUNT(*) FROM sim_replies WHERE target = ?", (target,)
            ).fetchone()[0]
            usual: Reply = "promised" if action.kind == "chase_receivable" else "accepted"
            replies = _script(conn).replies.get(target, [usual])
            reply = replies[min(asked, len(replies) - 1)]
            conn.execute(
                "INSERT INTO sim_replies (key, attempt, target, reply) VALUES (?, ?, ?, ?)",
                (key, len(earlier), target, reply),
            )
            return reply

    def end_day(self, key: str, day: DayIn) -> Written[Settings]:
        """Post today's trading, pay the bills due, bank what customers pay, move to tomorrow."""

        def work(conn: sqlite3.Connection) -> Settings:
            ledger = Ledger(Joined(conn))
            position = ledger.position()
            script, settings = _script(conn), position.settings
            today = settings.today
            sales = settings.daily_sales_paise if day.sales_paise is None else day.sales_paise
            costs = settings.daily_costs_paise if day.costs_paise is None else day.costs_paise
            for name, debit, credit, paise in (
                ("sales", CASH, "4000", sales),
                ("costs", "5900", CASH, costs),
            ):
                if paise:
                    lines = [
                        Line(account=debit, side="debit", amount_paise=paise),
                        Line(account=credit, side="credit", amount_paise=paise),
                    ]
                    ledger.post(
                        f"day:{today}:{name}",
                        TransactionIn(occurred_on=today, description=f"Daily {name}", lines=lines),
                    )
            settlement = SettlementIn(occurred_on=today)
            for invoice in sorted(position.invoices, key=lambda i: i.kind == "payable"):
                if invoice.kind == "receivable":
                    on_time = invoice.due_on == today and invoice.reference not in script.pays_late
                    kept = (
                        invoice.promised_on == today
                        and invoice.reference not in script.breaks_promise
                    )
                    if not (on_time or kept):
                        continue
                elif invoice.due_on > today:
                    continue
                elif ledger.balance(CASH).balance_paise < invoice.amount_paise:
                    continue  # Cannot be paid: it stays open and is due again tomorrow.
                ledger.settle_invoice(f"day:{today}:invoice:{invoice.id}", invoice.id, settlement)
            tomorrow = settings.model_copy(update={"today": today + timedelta(days=1)})
            return ledger.save_settings(f"day:{today}:end", tomorrow).value

        return Ledger(self.db).once(key, "end_day", day, Settings, work)


def _script(conn: sqlite3.Connection) -> Script:
    row = conn.execute("SELECT body FROM sim_script").fetchone()
    return Script.model_validate(json.loads(row["body"])) if row else Script()
