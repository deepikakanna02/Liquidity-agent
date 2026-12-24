"""Deterministic cash engine: forecast, causes, plans and owner rules.

Pure functions over a Position. Nothing here writes, calls a model, or guesses.
"""

import hashlib
import json
from collections.abc import Collection, Sequence
from datetime import date, timedelta
from itertools import combinations
from typing import Literal

import pandas as pd

from .models import Invoice, Model, Position

ActionKind = Literal["delay_payment", "split_payment", "defer_expense", "chase_receivable"]
KIND_ORDER: tuple[ActionKind, ...] = (
    "delay_payment",
    "split_payment",
    "defer_expense",
    "chase_receivable",
)
MAX_ACTIONS = 2


class Day(Model):
    day: date
    balance_paise: int


class Forecast(Model):
    days: list[Day]
    lowest_paise: int
    lowest_on: date
    first_breach_on: date | None
    shortfall_paise: int
    """How far the lowest day is below the reserve; 0 if it never is."""


class Cause(Model):
    invoice_id: int
    reference: str
    counterparty: str
    kind: Literal["payment_due", "customer_overdue"]
    amount_paise: int
    improvement_paise: int
    """How much the lowest balance rises without this item."""


class Action(Model):
    kind: ActionKind
    invoice_id: int
    reference: str
    counterparty: str
    amount_paise: int
    """The amount that moves: the whole bill, or the later part of a split."""
    new_date: date


class Plan(Model):
    id: str
    """Hash of the actions and the data they were computed from."""
    data_version: str
    actions: list[Action]
    before_paise: int
    after_paise: int
    lowest_on: date


def forecast(
    position: Position,
    actions: Sequence[Action] = (),
    *,
    count_promises: bool = False,
    without: int | None = None,
) -> Forecast:
    """Daily closing cash from today: B(t) = B(t-1) + inflows - outflows.

    An unpaid bill whose date has passed is due today. A customer invoice whose date has passed is
    left out: until the money arrives it is not cash.
    """
    settings = position.settings
    changes = {action.invoice_id: action for action in actions}
    if len(changes) != len(actions):
        raise ValueError("a plan may change each invoice only once")
    flows: list[tuple[date, int]] = []
    for invoice in position.invoices:
        if invoice.id == without:
            continue
        action = changes.pop(invoice.id, None)
        flows += _flows(invoice, action, settings.today, count_promises)
    if changes:
        raise ValueError("a plan names an invoice that is not open")

    # Look past the horizon when a plan pushes something there, so it cannot hide a shortfall.
    end = max(
        [settings.today + timedelta(days=settings.horizon_days - 1)]
        + [action.new_date for action in actions]
    )
    calendar = [settings.today + timedelta(days=n) for n in range((end - settings.today).days + 1)]
    net = dict.fromkeys(calendar, settings.daily_sales_paise - settings.daily_costs_paise)
    for day, amount in flows:
        if day in net:
            net[day] += amount
    balances = position.cash_paise + pd.Series(net, dtype="int64").cumsum()
    days = [
        Day(day=day, balance_paise=int(balance))
        for day, balance in zip(calendar, balances, strict=True)
    ]
    lowest = min(days, key=lambda d: d.balance_paise)
    return Forecast(
        days=days,
        lowest_paise=lowest.balance_paise,
        lowest_on=lowest.day,
        first_breach_on=next(
            (d.day for d in days if d.balance_paise < settings.reserve_paise), None
        ),
        shortfall_paise=max(0, settings.reserve_paise - lowest.balance_paise),
    )


def _flows(
    invoice: Invoice, action: Action | None, today: date, count_promises: bool
) -> list[tuple[date, int]]:
    if invoice.kind == "payable":
        due = max(invoice.due_on, today)
        if action is None:
            return [(due, -invoice.amount_paise)]
        now = invoice.amount_paise - action.amount_paise
        return [(due, -now), (action.new_date, -action.amount_paise)]
    if action is not None:
        return [(action.new_date, invoice.amount_paise)]
    if invoice.due_on >= today:
        return [(invoice.due_on, invoice.amount_paise)]
    if count_promises and invoice.promised_on and invoice.promised_on >= today:
        return [(invoice.promised_on, invoice.amount_paise)]
    return []


def causes(position: Position) -> list[Cause]:
    """Rank what drives a shortfall by removing one item at a time. Empty if there is none."""
    base = forecast(position)
    if base.first_breach_on is None:
        return []
    found = []
    for invoice in position.invoices:
        if invoice.kind == "payable":
            better = forecast(position, without=invoice.id).lowest_paise
        elif invoice.due_on < position.settings.today:
            # The counterfactual for a late customer is that the money is already here.
            paid = position.model_copy(
                update={
                    "cash_paise": position.cash_paise + invoice.amount_paise,
                    "invoices": [i for i in position.invoices if i.id != invoice.id],
                }
            )
            better = forecast(paid).lowest_paise
        else:
            continue
        if better > base.lowest_paise:
            found.append(
                Cause(
                    invoice_id=invoice.id,
                    reference=invoice.reference,
                    counterparty=invoice.counterparty,
                    kind="payment_due" if invoice.kind == "payable" else "customer_overdue",
                    amount_paise=invoice.amount_paise,
                    improvement_paise=better - base.lowest_paise,
                )
            )
    return sorted(found, key=lambda c: (-c.improvement_paise, c.invoice_id))


def rule_violations(
    position: Position, actions: Sequence[Action], *, count_promises: bool = False
) -> list[str]:
    """Check actions against the owner's rules, independently of how they were generated.

    `count_promises` is for the later steps of a plan whose earlier step obtained a promise.
    """
    settings = position.settings
    invoices = {invoice.id: invoice for invoice in position.invoices}
    problems = []
    if not 1 <= len(actions) <= MAX_ACTIONS:
        problems.append(f"a plan has 1 to {MAX_ACTIONS} actions")
    if len({action.invoice_id for action in actions}) != len(actions):
        problems.append("a plan may change each invoice only once")
        return problems
    for action in actions:
        invoice = invoices.get(action.invoice_id)
        if invoice is None:
            problems.append(f"invoice {action.invoice_id} is not open")
            continue
        if action.new_date < settings.today:
            problems.append(f"{invoice.reference}: the new date is in the past")
        if action.kind == "chase_receivable":
            if invoice.kind != "receivable" or invoice.due_on >= settings.today:
                problems.append(f"{invoice.reference}: only an overdue customer can be chased")
            if action.amount_paise != invoice.amount_paise:
                problems.append(f"{invoice.reference}: the amount does not match the invoice")
            continue
        if invoice.kind != "payable":
            problems.append(f"{invoice.reference}: only a bill can be moved")
            continue
        if invoice.category in settings.never_delay:
            problems.append(f"{invoice.reference}: {invoice.category} is never delayed")
        if (action.kind == "defer_expense") != (invoice.category == "other"):
            problems.append(f"{invoice.reference}: wrong action for {invoice.category}")
        latest = (invoice.original_due_on or invoice.due_on) + timedelta(settings.max_delay_days)
        if action.new_date > latest:
            problems.append(
                f"{invoice.reference}: more than {settings.max_delay_days} days after its due date"
            )
        if action.new_date <= invoice.due_on:
            problems.append(f"{invoice.reference}: the new date is not later")
        whole = action.amount_paise == invoice.amount_paise
        part = 0 < action.amount_paise < invoice.amount_paise
        if not (part if action.kind == "split_payment" else whole):
            problems.append(f"{invoice.reference}: the amount does not match the bill")
    if not problems and forecast(position, actions, count_promises=count_promises).shortfall_paise:
        problems.append("cash would still fall below the reserve")
    return problems


def plans(position: Position, exclude: Collection[int] = (), limit: int | None = 3) -> list[Plan]:
    """The best plans that hold the reserve within the owner's rules.

    Ranked by fewest actions, then highest lowest balance. `exclude` lists invoices already tried
    without success. A pair is left out when one of its actions would be enough alone.
    """
    base = forecast(position)
    if base.first_breach_on is None:
        return []
    options = _options(position, base.first_breach_on, exclude)
    enough = [option for option in options if not rule_violations(position, [option])]
    chosen: list[tuple[Action, ...]] = [(option,) for option in enough]
    if limit is None or len(chosen) < limit:
        rest = [option for option in options if option not in enough]
        chosen += [
            pair
            for pair in combinations(rest, 2)
            if pair[0].invoice_id != pair[1].invoice_id and not rule_violations(position, pair)
        ]
    ranked = []
    for actions in chosen:
        after = forecast(position, actions)
        kinds = [KIND_ORDER.index(action.kind) for action in actions]
        order = (len(actions), -after.lowest_paise, kinds, [a.invoice_id for a in actions])
        plan = Plan(
            id=plan_id(position.version, actions),
            data_version=position.version,
            actions=list(actions),
            before_paise=base.lowest_paise,
            after_paise=after.lowest_paise,
            lowest_on=after.lowest_on,
        )
        ranked.append((order, plan))
    return [plan for _, plan in sorted(ranked, key=lambda pair: pair[0])][:limit]


def plan_id(data_version: str, actions: Sequence[Action]) -> str:
    body = json.dumps([data_version, [a.model_dump(mode="json") for a in actions]], sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def _options(position: Position, breach: date, exclude: Collection[int]) -> list[Action]:
    settings = position.settings
    options = []
    for invoice in position.invoices:
        if invoice.id in exclude:
            continue

        def option(
            kind: ActionKind, new_date: date, paise: int, invoice: Invoice = invoice
        ) -> Action:
            return Action(
                kind=kind,
                invoice_id=invoice.id,
                reference=invoice.reference,
                counterparty=invoice.counterparty,
                amount_paise=paise,
                new_date=new_date,
            )

        if invoice.kind == "receivable":
            # Customers are only asked for money that is already late.
            if invoice.due_on < settings.today:
                by = max(settings.today, breach - timedelta(days=1))
                options.append(option("chase_receivable", by, invoice.amount_paise))
            continue
        if invoice.category in settings.never_delay:
            continue
        latest = (invoice.original_due_on or invoice.due_on) + timedelta(settings.max_delay_days)
        if latest <= max(invoice.due_on, settings.today):
            continue
        if invoice.category == "other":
            options.append(option("defer_expense", latest, invoice.amount_paise))
            continue
        options.append(option("delay_payment", latest, invoice.amount_paise))
        if invoice.amount_paise > 1:
            options.append(option("split_payment", latest, invoice.amount_paise // 2))
    return options
