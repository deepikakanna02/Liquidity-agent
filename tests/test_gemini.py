"""The Gemini policy against a fake server. No network, no key."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from evals import baseline, free_tier, run
from evals.free_tier import Patient, QuotaUsedUp
from evals.report import report

from liquidity_agent.agent import Agent, Run
from liquidity_agent.api import policy_from_env
from liquidity_agent.db import Database
from liquidity_agent.gemini import GeminiPolicy, client
from liquidity_agent.ledger import Ledger

MODEL = "gemini-test"
Turn = Callable[[dict[str, Any]], httpx2.Response]


def reply(parts: list[dict[str, Any]], finish: str = "STOP") -> httpx2.Response:
    body = {
        "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": finish}],
        "usageMetadata": {
            "promptTokenCount": 100,
            "candidatesTokenCount": 20,
            "thoughtsTokenCount": 5,
        },
    }
    return httpx2.Response(200, json=body)


def use(name: str, arguments: dict[str, Any] | None = None, finish: str = "STOP") -> Turn:
    call = {"name": name, "args": arguments or {}, "id": f"id-{name}"}
    return lambda _: reply([{"functionCall": call, "thoughtSignature": "c2ln"}], finish)


def propose(**change: Any) -> Turn:
    def turn(request: dict[str, Any]) -> httpx2.Response:
        listed = next(
            part["functionResponse"]["response"]["output"]
            for content in request["contents"]
            for part in content["parts"]
            if part.get("functionResponse", {}).get("name") == "list_plans"
        )
        arguments = {
            "plan_id": json.loads(listed)[0]["plan_id"],
            "explanation": "Cash would drop to ₹8,000. Paying Balaji later keeps ₹34,000.",
            "messages": [{"reference": "PO-221", "text": "Could we pay ₹26,000 a week later?"}],
            **change,
        }
        return use("propose_plan", arguments)(request)

    return turn


class Server:
    def __init__(self, *turns: Turn) -> None:
        self.turns, self.requests = list(turns), list[httpx2.Request]()

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.turns.pop(0)(json.loads(request.content))

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]


def start(shop: Ledger, server: Server) -> tuple[Agent, Run]:
    assert isinstance(shop.db, Database)
    policy = GeminiPolicy(client("key", httpx2.MockTransport(server)), MODEL)
    agent = Agent(shop.db, policy)
    return agent, agent.start()


def test_gemini_reads_then_proposes_and_the_owner_still_decides(shop: Ledger) -> None:
    server = Server(use("get_forecast"), use("list_plans"), propose())
    agent, run_ = start(shop, server)
    assert (run_.state, run_.actions) == ("awaiting_approval", [])
    assert {offer.policy for offer in run_.offers} == {f"llm:{MODEL}"}
    first = server.requests[0]
    assert str(first.url).endswith(f"/v1beta/models/{MODEL}:generateContent")
    assert first.headers["x-goog-api-key"] == "key"
    assert "key" not in str(first.url)
    with agent.db.read() as conn:
        rows = conn.execute("SELECT outcome, input_tokens, output_tokens FROM llm_requests")
        assert [tuple(row) for row in rows] == [("STOP", 100, 25)] * 3


def test_history_is_kept_whole_and_no_tool_can_act(shop: Ledger) -> None:
    server = Server(use("list_plans"), propose())
    start(shop, server)
    first, second = server.bodies()
    names = {tool["name"] for tool in first["tools"][0]["functionDeclarations"]}
    assert names == {"get_forecast", "get_causes", "list_plans", "propose_plan"}
    assert second["contents"][0] == first["contents"][0]
    assert second["contents"][1]["parts"][0]["thoughtSignature"] == "c2ln"
    assert second["contents"][2]["parts"][0]["functionResponse"]["id"] == "id-list_plans"


def test_an_invented_amount_is_refused_and_can_be_corrected(shop: Ledger) -> None:
    server = Server(use("list_plans"), propose(explanation="You keep ₹99,999."), propose())
    _, run_ = start(shop, server)
    answer = server.bodies()[-1]["contents"][-1]["parts"][0]["functionResponse"]["response"]
    assert "₹99,999" in answer["error"]
    assert run_.offers[0].policy == f"llm:{MODEL}"


def disconnect(_: dict[str, Any]) -> httpx2.Response:
    raise httpx2.ConnectError("down")


@pytest.mark.parametrize(
    "failure",
    [
        lambda _: httpx2.Response(429, json={}),
        lambda _: httpx2.Response(403, json={}),
        lambda _: httpx2.Response(200, text="<html>"),
        lambda _: httpx2.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}}),
        lambda _: reply([{"text": "I suggest plan A."}]),
        use("get_forecast", finish="MALFORMED_FUNCTION_CALL"),
        disconnect,
    ],
)
def test_two_failures_fall_back_to_the_rules(shop: Ledger, failure: Turn) -> None:
    agent, run_ = start(shop, Server(failure, failure))
    assert {offer.policy for offer in run_.offers} == {"rules"}
    with agent.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM llm_requests").fetchone()[0] == 2


def test_gemini_is_used_only_when_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "key")
    monkeypatch.setenv("GEMINI_MODEL", MODEL)
    monkeypatch.delenv("AGENT_POLICY", raising=False)
    assert policy_from_env().name == "rules"
    monkeypatch.setenv("AGENT_POLICY", "gemini")
    assert policy_from_env().name == f"llm:{MODEL}"


# --- staying inside the free limits while scoring ---


def patient(*responses: httpx2.Response) -> tuple[httpx2.Client, list[float]]:
    waits: list[float] = []
    queue = list(responses)
    inner = httpx2.MockTransport(lambda _: queue.pop(0))
    return client("key", Patient(inner, waits.append)), waits


def test_a_busy_api_is_waited_for() -> None:
    busy = httpx2.Response(429, text='{"details": [{"retryDelay": "17s"}]}')
    http, waits = patient(busy, httpx2.Response(503, text=""), httpx2.Response(200, json={}))
    assert http.post("x").status_code == 200
    assert 18.0 in waits
    assert 10.0 in waits


def test_a_used_up_day_stops_at_once() -> None:
    http, _ = patient(httpx2.Response(429, text='"quotaId": "RequestsPerDayPerProject"'))
    with pytest.raises(QuotaUsedUp, match="today"):
        http.post("x")


def test_an_api_that_never_recovers_stops_the_run() -> None:
    http, _ = patient(*[httpx2.Response(503, text="")] * free_tier.TRIES)
    with pytest.raises(QuotaUsedUp, match="503"):
        http.post("x")


def test_a_stopped_run_is_saved_and_carries_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running out mid-way must not score the unplayed scenarios, or replay the played ones."""
    played: list[str] = []
    real, scenarios = run.play, run.load()[:3]

    def play(scenario: dict[str, Any], policy: Any) -> dict[str, Any]:
        if len(played) == 2:
            played.append("stop")
            raise QuotaUsedUp("used up")
        played.append(scenario["id"])
        from liquidity_agent.policy import RulePolicy

        return real(scenario, RulePolicy())

    monkeypatch.setattr(run, "play", play)
    monkeypatch.setattr(run, "load", lambda: scenarios)
    arguments = ["--policy", "gemini", "--model", MODEL, "--out", str(tmp_path)]
    assert run.main(arguments) == 1
    assert not (tmp_path / "gemini.json").exists()
    assert run.main(arguments) == 0
    assert played == [scenarios[0]["id"], scenarios[1]["id"], "stop", scenarios[2]["id"]]
    assert not (tmp_path / "gemini-partial.json").exists()
    # These were decided by rules, and the report must say so.
    assert "made 0 of" in report(tmp_path)


def test_the_random_baseline_is_reported(tmp_path: Path) -> None:
    baseline.main(tmp_path, seeds=1)
    (tmp_path / "rules.json").write_bytes((run.HERE / "results" / "rules.json").read_bytes())
    assert "Picking plans at random passes" in report(tmp_path)
