"""The LLM policy, driven through the real SDK against a fake server. No network, no cost."""

import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
import pytest

from liquidity_agent.agent import Agent, Run
from liquidity_agent.db import Database
from liquidity_agent.ledger import Ledger
from liquidity_agent.policy import LLMPolicy
from liquidity_agent.tools import rupees

MODEL = "claude-opus-5-6"
Turn = Callable[[dict[str, Any]], httpx2.Response]


def reply(content: list[dict[str, Any]], stop: str = "tool_use") -> httpx2.Response:
    body = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": content,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": 100, "output_tokens": 20},
    }
    return httpx2.Response(200, json=body)


def use(name: str, arguments: dict[str, Any] | None = None, stop: str = "tool_use") -> Turn:
    block = {"type": "tool_use", "id": f"toolu_{name}", "name": name, "input": arguments or {}}
    return lambda _: reply([block], stop)


def propose(**change: Any) -> Turn:
    """Recommend the first plan that list_plans returned earlier in this conversation."""

    def turn(request: dict[str, Any]) -> httpx2.Response:
        results = [
            block["content"]
            for message in request["messages"]
            if message["role"] == "user" and isinstance(message["content"], list)
            for block in message["content"]
            if "plan_id" in block["content"] and not block["is_error"]
        ]
        arguments = {
            "plan_id": json.loads(results[0])[0]["plan_id"],
            "explanation": "Cash would drop to ₹8,000. Paying Balaji later keeps ₹34,000.",
            "messages": [{"reference": "PO-221", "text": "Could we pay ₹26,000 a week later?"}],
            **change,
        }
        return use("propose_plan", arguments)(request)

    return turn


class Server:
    def __init__(self, *turns: Turn) -> None:
        self.turns, self.requests = list(turns), list[dict[str, Any]]()

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        return self.turns.pop(0)(body)


def start(shop: Ledger, server: Server) -> tuple[Agent, Run]:
    client = anthropic.Anthropic(
        api_key="test",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(server)),
    )
    assert isinstance(shop.db, Database)
    agent = Agent(shop.db, LLMPolicy(client, MODEL))
    return agent, agent.start()


def test_the_model_reads_then_proposes_and_the_owner_still_decides(shop: Ledger) -> None:
    server = Server(use("get_forecast"), use("get_causes"), use("list_plans"), propose())
    agent, run = start(shop, server)
    assert run.state == "awaiting_approval"
    assert run.actions == []
    (offer,) = [offer for offer in run.offers if offer.recommended]
    assert offer.policy == f"llm:{MODEL}"
    assert offer.messages == {"PO-221": "Could we pay ₹26,000 a week later?"}
    assert {offer.policy for offer in run.offers} == {f"llm:{MODEL}"}

    with agent.db.read() as conn:
        rows = conn.execute("SELECT outcome, input_tokens, output_tokens FROM llm_requests")
        assert [tuple(row) for row in rows] == [("tool_use", 100, 20)] * 4
    planning = [c.tool for c in agent.tool_calls(run.id) if c.state == "planning"]
    assert planning == ["get_forecast", "get_causes", "list_plans", "propose_plan"]


def test_requests_offer_no_acting_tool_and_keep_history_append_only(shop: Ledger) -> None:
    server = Server(use("get_forecast"), use("list_plans"), propose())
    start(shop, server)
    for request in server.requests:
        assert request["model"] == MODEL
        names = {tool["name"] for tool in request["tools"]}
        assert names == {"get_forecast", "get_causes", "list_plans", "propose_plan"}
        assert all(tool["strict"] for tool in request["tools"])
    for earlier, later in zip(server.requests, server.requests[1:], strict=False):
        assert later["messages"][: len(earlier["messages"])] == earlier["messages"]


@pytest.mark.parametrize(
    ("bad", "complaint"),
    [
        (propose(plan_id="made-up"), "must be one of"),
        (propose(explanation="You will have ₹99,999 left."), "₹99,999"),
        (propose(explanation="You will save Rs. 1,234.50 this week."), "₹1,234.50"),
        (propose(explanation=" "), "empty"),
        (propose(messages=[]), "exactly one message"),
        (propose(messages=[{"reference": "PO-221", "text": ""}]), "exactly one message"),
        (propose(messages="hello"), "schema"),
        (use("delay_payment", {"invoice_id": 1}), "not allowed while planning"),
    ],
)
def test_a_bad_call_is_refused_and_the_model_can_correct_it(
    shop: Ledger, bad: Turn, complaint: str
) -> None:
    server = Server(use("list_plans"), bad, propose())
    agent, run = start(shop, server)
    result = server.requests[-1]["messages"][-1]["content"][0]
    assert result["is_error"]
    assert complaint in result["content"]
    assert run.offers[0].policy == f"llm:{MODEL}"
    refused = [c for c in agent.tool_calls(run.id) if c.status != "ok"]
    assert len(refused) == 1
    assert complaint in refused[0].result


def http_error(status: int) -> Turn:
    body = {"type": "error", "error": {"type": "api_error", "message": "x"}}
    return lambda _: httpx2.Response(status, json=body)


def disconnect(_: dict[str, Any]) -> httpx2.Response:
    raise httpx2.ConnectError("down")


@pytest.mark.parametrize(
    "failure",
    [
        http_error(401),
        http_error(529),
        disconnect,
        lambda _: reply([], "refusal"),
        lambda _: reply([{"type": "text", "text": "I suggest plan A."}], "end_turn"),
        use("propose_plan", {"plan_id": "x"}, stop="max_tokens"),
        use("propose_plan", {"plan_id": "x"}, stop="schema_enforcement_failed"),
    ],
)
def test_two_failures_fall_back_to_the_rules(shop: Ledger, failure: Turn) -> None:
    server = Server(failure, failure)
    agent, run = start(shop, server)
    assert run.state == "awaiting_approval"
    assert {offer.policy for offer in run.offers} == {"rules"}
    assert [event.kind for event in run.events].count("policy_failed") == 2
    with agent.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM llm_requests").fetchone()[0] == 2


def test_one_failure_is_retried(shop: Ledger) -> None:
    server = Server(http_error(529), use("list_plans"), propose())
    _, run = start(shop, server)
    assert run.offers[0].policy == f"llm:{MODEL}"


def test_a_model_that_never_proposes_is_cut_off(shop: Ledger) -> None:
    server = Server(*[use("get_forecast")] * 16)
    _, run = start(shop, server)
    assert run.offers[0].policy == "rules"
    assert len(server.requests) == 16


@pytest.mark.parametrize(
    ("paise", "text"),
    [
        (0, "₹0"),
        (99_900, "₹999"),
        (100_000, "₹1,000"),
        (13_600_000, "₹1,36,000"),
        (1_234_567_850, "₹1,23,45,678.50"),
        (-600_000, "-₹6,000"),
    ],
)
def test_rupees_use_indian_grouping(paise: int, text: str) -> None:
    assert rupees(paise) == text
