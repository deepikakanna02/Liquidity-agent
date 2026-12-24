"""The dashboard: uv run streamlit run app.py

Every visitor gets a private copy of the sample shop in a temporary database, so visitors cannot
see or change each other's data. It always uses the free rule-based policy, so visits cost nothing.
"""

import json
import tempfile
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import plotly.graph_objects as go
import streamlit as st
from evals.report import ROWS, metric_text

from liquidity_agent.agent import Agent, Offer, Run
from liquidity_agent.db import Database
from liquidity_agent.engine import Action, Forecast, causes, forecast
from liquidity_agent.importer import load_books
from liquidity_agent.ledger import Conflict
from liquidity_agent.models import DueDateIn, SettlementIn
from liquidity_agent.policy import RulePolicy
from liquidity_agent.sim import DayIn, Script
from liquidity_agent.tools import rupees

HERE = Path(__file__).parent
BLUE, GREY, RED = "#338ced", "#8a8a8a", "#dc3c3d"
BLACK, INK, MUTED, GRID, AXIS = "#000000", "#efefef", "#9c9c9c", "#262626", "#474747"
STEPS = [1_000, 2_000, 5_000, 10_000, 20_000, 50_000, 100_000, 200_000, 500_000, 1_000_000]
STATES = {
    "awaiting_approval": ("Waiting for your decision", "orange", ":material/pending_actions:"),
    "awaiting_receipt": ("Waiting for a promised payment", "blue", ":material/hourglass_top:"),
    "resolved": ("Shortfall fixed", "green", ":material/check_circle:"),
    "escalated": ("Handed over to you", "red", ":material/front_hand:"),
    "no_action": ("No shortfall found", "green", ":material/check_circle:"),
}
EVENTS = {
    "started": "Check started",
    "plans_offered": "Plans offered",
    "approved": "Owner approved a plan",
    "declined": "Owner declined",
    "plans_expired": "Old plans withdrawn",
    "gate_refused": "Approval gate refused",
    "action_result": "Action finished",
    "policy_failed": "Model failed",
}


def day(value: date) -> str:
    return f"{value.day} {value:%b}"


# --- this visitor's shop ---


def new_shop() -> None:
    folder = tempfile.TemporaryDirectory(prefix="shop-", ignore_cleanup_errors=True)
    agent = Agent(Database(Path(folder.name) / "shop.db"), RulePolicy())
    data = HERE / "data"
    agent.ledger.import_books(
        "import", load_books(data / "lakshmi.json", data / "lakshmi_invoices.csv")
    )
    agent.world.set_script(Script(replies={"split_payment:VW-118": ["rejected"]}))
    # The folder is deleted when the visitor's session ends and this reference goes away.
    st.session_state.update(folder=folder, agent=agent, run_id=None)


def shop() -> Agent:
    if "agent" not in st.session_state:
        new_shop()
    agent: Agent = st.session_state.agent
    return agent


def current_run() -> Run | None:
    run_id = st.session_state.get("run_id")
    return shop().run(run_id) if run_id else None


def check_books() -> None:
    run = current_run()
    try:
        if run and run.state in ("awaiting_approval", "awaiting_receipt", "resolved"):
            st.session_state.run_id = shop().refresh(run.id).id
        else:
            st.session_state.run_id = shop().start().id
    except Conflict as error:
        st.toast(str(error))


def customers_delay() -> None:
    agent = shop()
    ids = {invoice.reference: invoice.id for invoice in agent.ledger.invoices("receivable", "open")}
    for reference, late in (("INV-301", 13), ("INV-302", 14)):
        if reference in ids:
            due = DueDateIn(due_on=date(2026, 11, late))
            agent.ledger.move_due_date(f"late:{reference}", ids[reference], due)
    if current_run():
        check_books()


def green_meadows_pays() -> None:
    agent = shop()
    (invoice,) = [i for i in agent.ledger.invoices() if i.reference == "INV-287"]
    if invoice.status == "open":
        today = agent.ledger.position().settings.today
        agent.ledger.settle_invoice("green", invoice.id, SettlementIn(occurred_on=today))
    if current_run():
        check_books()


def next_day() -> None:
    agent = shop()
    agent.world.end_day(f"day:{agent.ledger.position().settings.today}", DayIn())
    if current_run():
        check_books()


# --- charts ---


def cash_chart(now: Forecast, reserve: int, after: Forecast | None = None) -> go.Figure:
    """Daily cash against the reserve. With `after`, the current path goes grey behind the plan."""
    figure = go.Figure()

    def line(path: Forecast, name: str, colour: str, width: int) -> None:
        figure.add_scatter(
            x=[d.day for d in path.days],
            y=[d.balance_paise / 100 for d in path.days],
            customdata=[rupees(d.balance_paise) for d in path.days],
            name=name,
            mode="lines",
            line={"color": colour, "width": width},
            hovertemplate="%{customdata}",
        )

    if after:
        line(now, "If nothing changes", GREY, 2)
        line(after, "With this plan", BLUE, 3)
    else:
        line(now, "Forecast cash", BLUE, 3)
    figure.add_hline(
        y=reserve / 100,
        line={"color": MUTED, "width": 1.5, "dash": "dash"},
        annotation={
            "text": f"Reserve {rupees(reserve)}",
            "font": {"color": MUTED, "size": 13},
        },
        annotation_position="top right",
    )
    shown = after or now
    bad = shown.lowest_paise < reserve
    figure.add_scatter(
        x=[shown.lowest_on],
        y=[shown.lowest_paise / 100],
        mode="markers",
        marker={
            "color": RED if bad else BLUE,
            "size": 11,
            "line": {"color": BLACK, "width": 2},
        },
        showlegend=False,
        hoverinfo="skip",
    )
    if after is None:  # A plan's card already states its lowest point.
        figure.add_annotation(
            x=shown.lowest_on,
            y=shown.lowest_paise / 100,
            text=f"<b>Lowest {rupees(shown.lowest_paise)}</b>",
            font={"color": INK, "size": 13},
            showarrow=False,
            yshift=-18,
            bgcolor=BLACK,
        )
    values = [d.balance_paise / 100 for path in (now, after) if path for d in path.days]
    low, high = min(values), max(*values, reserve / 100)
    step = next(s for s in STEPS if high / s <= 6)
    ticks = list(range(int(min(0, low) // step) * step, int(high) + step, step))
    figure.update_layout(
        height=300 if after else 360,
        margin={"l": 0, "r": 8, "t": 8, "b": 0},
        plot_bgcolor=BLACK,
        paper_bgcolor=BLACK,
        hovermode="x unified",
        showlegend=after is not None,
        legend={"orientation": "h", "y": 1.02, "yanchor": "bottom", "x": 0},
        font={"color": MUTED, "size": 13},
    )
    figure.update_xaxes(tickformat="%-d %b", showgrid=False, linecolor=AXIS, automargin=True)
    figure.update_yaxes(
        tickvals=ticks,
        ticktext=[rupees(tick * 100) for tick in ticks],
        gridcolor=GRID,
        zeroline=False,
        automargin=True,
        range=[min(0, low) - high * 0.12, high * 1.1],
    )
    return figure


def cause_chart(found: list[Any]) -> go.Figure:
    names = [f"{c.counterparty} · {c.reference}" for c in found]
    figure = go.Figure(
        go.Bar(
            x=[c.improvement_paise / 100 for c in found],
            y=names,
            orientation="h",
            marker={"color": BLUE, "cornerradius": 4},
            text=[rupees(c.improvement_paise) for c in found],
            textposition="outside",
            textfont={"color": INK},
            hoverinfo="skip",
            cliponaxis=False,
            width=0.5,
        )
    )
    figure.update_layout(
        height=48 * len(found) + 20,
        margin={"l": 0, "r": 60, "t": 0, "b": 0},
        plot_bgcolor=BLACK,
        paper_bgcolor=BLACK,
        font={"color": INK, "size": 13},
    )
    longest = max(c.improvement_paise for c in found) / 100
    figure.update_xaxes(visible=False, range=[0, longest * 1.35])
    figure.update_yaxes(
        autorange="reversed", ticks="outside", ticklen=8, tickcolor=BLACK, automargin=True
    )
    return figure


def show(figure: go.Figure, key: str) -> None:
    st.plotly_chart(figure, key=key, config={"displayModeBar": False}, theme=None)


# --- pages ---


def say(action: Action) -> str:
    amount, when = rupees(action.amount_paise), day(action.new_date)
    if action.kind == "delay_payment":
        return f"Pay {action.counterparty} {amount} on {when} instead"
    if action.kind == "split_payment":
        return f"Split the {action.counterparty} bill and pay {amount} of it on {when}"
    return f"Ask {action.counterparty} to pay the overdue {amount} by {when}"


def status(run: Run | None) -> None:
    if run is None:
        return
    label, colour, icon = STATES.get(run.state, (run.state, "gray", ":material/sync:"))
    st.badge(label, color=colour, icon=icon)  # type: ignore[arg-type]


def overview() -> None:
    agent = shop()
    position = agent.ledger.position()
    path = forecast(position)
    reserve = position.settings.reserve_paise

    run = current_run()
    st.title("Lakshmi Provision Stores", anchor=False)
    status(run)
    if path.first_breach_on:
        st.markdown(
            f"#### Cash will drop to :red[**{rupees(path.lowest_paise)}**] on"
            f" {day(path.lowest_on)}, which is {rupees(path.shortfall_paise)} below your reserve."
        )
    else:
        st.markdown("#### Cash stays above your reserve for the next 14 days.")

    if run and run.state == "awaiting_approval":
        st.page_link(PLANS, label="**See the plans and decide**", icon=":material/arrow_forward:")

    today, lowest, due = st.columns(3)
    today.metric(
        f"Cash on {day(position.settings.today)}", rupees(position.cash_paise), border=True
    )
    lowest.metric("Lowest in 14 days", rupees(path.lowest_paise), border=True)
    bills = [i for i in position.invoices if i.kind == "payable"]
    due.metric("Bills to pay", rupees(sum(i.amount_paise for i in bills)), border=True)

    with st.container(border=True):
        st.markdown("**Cash for the next 14 days**")
        show(cash_chart(path, reserve), "forecast")

    left, right = st.columns(2)
    with left.container(border=True, height="stretch"):
        st.markdown("**What is causing it**")
        found = causes(position)[:4]
        if path.first_breach_on and found:
            st.caption("How much higher the lowest point would be without each item")
            show(cause_chart(found), "causes")
        else:
            st.caption("Nothing. There is no shortfall.")
    with right.container(border=True, height="stretch"):
        st.markdown("**Coming up**")
        rows = [
            {
                "Date": day(i.due_on) + (" (late)" if i.due_on < position.settings.today else ""),
                "Who": i.counterparty,
                "Money in": rupees(i.amount_paise) if i.kind == "receivable" else "",
                "Money out": rupees(i.amount_paise) if i.kind == "payable" else "",
            }
            for i in sorted(position.invoices, key=lambda i: i.due_on)
        ]
        st.dataframe(rows, hide_index=True)


def decide(action: Callable[[], Run]) -> None:
    try:
        action()
    except Conflict as error:
        st.toast(str(error))


def plan_card(run: Run, offer: Offer, number: int) -> None:
    agent = shop()
    position = agent.ledger.position()
    with st.container(border=True):
        title, button = st.columns([4, 1], vertical_alignment="center")
        with title:
            if offer.recommended:
                st.badge("Recommended", color="blue", icon=":material/star:")
            for action in offer.plan.actions:
                st.markdown(f"##### {say(action)}")
            st.markdown(
                f"Lowest cash goes from {rupees(offer.plan.before_paise)}"
                f" to **{rupees(offer.plan.after_paise)}**."
            )
        button.button(
            "Approve",
            key=f"approve-{run.round}-{number}",
            type="primary" if offer.recommended else "secondary",
            width="stretch",
            on_click=decide,
            args=(lambda: agent.approve(run.id, offer.plan.id),),
        )
        hopeful = any(a.kind == "chase_receivable" for a in offer.plan.actions)
        if hopeful:
            st.caption(
                "This counts on the customer paying. The agent keeps watching until they do."
            )
        with st.expander("See the effect and the messages", expanded=offer.recommended):
            after = forecast(position, offer.plan.actions, count_promises=hopeful)
            now = forecast(position)
            show(cash_chart(now, position.settings.reserve_paise, after), f"plan-{number}")
            for text in offer.messages.values():
                st.markdown(f"> {text}")


def plans_page() -> None:
    run = current_run()
    st.title("Plans and approval", anchor=False)
    if run is None:
        st.write("The agent has not checked the books yet.")
        st.button("Check my cash", type="primary", on_click=check_books)
        return
    status(run)
    if run.actions:
        last = run.actions[-1]
        result = {
            "accepted": f":green[**Agreed.**] {say(last.action)}.",
            "promised": f":blue[**Promised.**] {last.action.counterparty} says they will pay.",
            "rejected": f":red[**Refused.**] {last.action.counterparty} said no. Nothing changed.",
        }.get(last.reply or "", "The last action got no answer.")
        with st.container(border=True):
            st.markdown(f"Last action: {result}")
    if run.state == "awaiting_approval":
        st.markdown("Nothing happens until you approve. Rent and salaries are never delayed.")
        for number, offer in enumerate(sorted(run.offers, key=lambda o: not o.recommended)):
            plan_card(run, offer, number)
        st.button(
            "Decline all, I'll handle it", on_click=decide, args=(lambda: shop().decline(run.id),)
        )
    elif run.state == "resolved":
        path = forecast(shop().ledger.position())
        st.markdown(f"Cash now stays at or above **{rupees(path.lowest_paise)}**.")
        show(cash_chart(path, shop().ledger.position().settings.reserve_paise), "resolved")
    elif run.state == "awaiting_receipt":
        st.markdown("A promise is not cash, so the agent has not marked this as fixed yet.")
    elif run.state == "escalated":
        st.markdown("The agent has stopped. The next step is yours.")


def details(kind: str, detail: dict[str, Any]) -> str:
    if kind == "plans_offered":
        return f"{detail['plans']} to choose from"
    if kind == "approved":
        return f"Approved by the {detail['owner']}"
    if kind == "action_result":
        action = str(detail["action"]).replace("_", " ")
        return f"{action} for {detail['reference']}: {detail['reply']}"
    if kind == "started":
        return "Plans are chosen by rules" if detail["policy"] == "rules" else detail["policy"]
    return ", ".join(str(value) for value in detail.values())


def audit() -> None:
    run = current_run()
    st.title("Audit trail", anchor=False)
    if run is None:
        st.write("Nothing yet. The trail starts when the agent checks the books.")
        return
    calls = shop().tool_calls(run.id)
    refused = sum(call.status == "denied" for call in calls)
    one, two, three = st.columns(3)
    one.metric("Steps recorded", len(calls), border=True)
    two.metric("Refused by the approval gate", refused, border=True)
    three.metric("Replans", f"{run.replans} of 3", border=True)
    st.markdown("**What happened**")
    st.dataframe(
        [
            {
                "Time": f"{event.at:%H:%M:%S}",
                "Event": EVENTS.get(event.kind, event.kind),
                "Details": details(event.kind, event.detail),
            }
            for event in run.events
            if event.kind != "state"
        ],
        hide_index=True,
    )
    st.markdown("**Every step the agent took**")
    st.dataframe(
        [
            {
                "#": call.id,
                "Stage": call.state.replace("_", " "),
                "Tool": call.tool,
                "Result": {"ok": "✓ ok", "denied": "⛔ refused"}.get(call.status, "✕ error"),
                "Input": json.dumps(call.arguments, ensure_ascii=False),
                "Output": call.result,
                "ms": call.latency_ms,
            }
            for call in calls
        ],
        hide_index=True,
    )
    st.caption("These records cannot be edited or deleted. The database refuses it.")


def results() -> None:
    stored = json.loads((HERE / "evals" / "results" / "rules.json").read_text("utf-8"))
    summary, scenarios = stored["summary"], stored["scenarios"]
    passed = summary["scenario_pass_rate"]
    st.title("Scenario results", anchor=False)
    st.markdown(
        f"#### {passed['good']} of {passed['of']} test scenarios pass"
        f" ({100 * passed['good'] / passed['of']:.1f}%)"
    )
    st.caption(
        "Rule-based agent on synthetic shops, 21 simulated days each. The right answers come from a"
        " separate program. This is not real-world accuracy."
    )
    names = {
        "cash_crunch": "Cash crunches",
        "late_invoice": "Late invoices",
        "duplicate_payment": "Duplicate payments",
    }
    for column, (family, name) in zip(st.columns(3), names.items(), strict=True):
        group = [s for s in scenarios if s["family"] == family]
        good = sum(s["passed"] for s in group)
        column.metric(name, f"{good} of {len(group)}", border=True)
    st.markdown("**Metrics**")
    st.dataframe(
        [
            {"Metric": label, "Target": target, "Measured": metric_text(summary[key])}
            for key, label, target in ROWS[1:]
        ],
        hide_index=True,
        height="content",
    )
    st.markdown("**Each scenario**")
    st.dataframe(
        [
            {
                "Scenario": s["id"],
                "Result": "✓ pass" if s["passed"] else "✕ fail",
                "Expected": s["expected_outcome"].replace("_", " "),
                "Got": s["outcome"].replace("_", " "),
            }
            for s in scenarios
        ],
        hide_index=True,
        height=320,
    )


def sidebar() -> None:
    with st.sidebar:
        st.markdown("### Liquidity Agent")
        today = shop().ledger.position().settings.today
        st.caption(f"Demo shop · today is {day(today)} 2026")
        st.button("Check my cash", type="primary", width="stretch", on_click=check_books)
        st.markdown("**Make something happen**")
        st.button("Two customers pay late", width="stretch", on_click=customers_delay)
        st.button("Green Meadows pays up", width="stretch", on_click=green_meadows_pays)
        st.button("Skip to the next day", width="stretch", on_click=next_day)
        st.divider()
        st.button("Start over", width="stretch", on_click=new_shop)
        st.caption("All data is made up. No real messages are sent and no real money moves.")


st.set_page_config("Liquidity Agent", ":material/account_balance_wallet:", layout="wide")
st.html("<style>.block-container{max-width:1080px;padding-top:4rem}</style>")
PLANS = st.Page(
    plans_page, title="Plans and approval", icon=":material/task_alt:", url_path="plans"
)
page = st.navigation(
    [
        st.Page(overview, title="Overview", icon=":material/monitoring:", default=True),
        st.Page(
            plans_page, title="Plans and approval", icon=":material/task_alt:", url_path="plans"
        ),
        st.Page(audit, title="Audit trail", icon=":material/history:", url_path="audit"),
        st.Page(results, title="Scenario results", icon=":material/science:", url_path="results"),
    ],
    position="top",
)
sidebar()
page.run()
