"""Google Gemini as the model, over its REST API. Its free tier makes scoring cost nothing."""

import json
import time
from collections.abc import Sequence
from typing import Any

import httpx2

from .model_policy import ASK, SYSTEM, TOOLS, Call, ModelPolicy, Result
from .policy import LogRequest, PolicyFailed

URL = "https://generativelanguage.googleapis.com/v1beta/"
GEMINI_TOOLS = [
    {
        "functionDeclarations": [
            {
                "name": tool["name"],
                "description": tool["description"],
                "parametersJsonSchema": tool["schema"],
            }
            for tool in TOOLS
        ]
    }
]


def client(api_key: str, transport: httpx2.BaseTransport | None = None) -> httpx2.Client:
    return httpx2.Client(
        base_url=URL, headers={"x-goog-api-key": api_key}, timeout=120, transport=transport
    )


class GeminiPolicy(ModelPolicy):
    def __init__(self, http: httpx2.Client, model: str) -> None:
        super().__init__(model)
        self._http = http

    def _open(self, log: LogRequest) -> "GeminiChat":
        return GeminiChat(self._http, self._model, log)


class GeminiChat:
    def __init__(self, http: httpx2.Client, model: str, log: LogRequest) -> None:
        self._http, self._model, self._log = http, model, log
        self._contents: list[dict[str, Any]] = [{"role": "user", "parts": [{"text": ASK}]}]

    def send(self, results: Sequence[Result]) -> list[Call]:
        if results:
            self._contents.append({"role": "user", "parts": [_answer(r) for r in results]})
        content = self._request()
        # Sent back whole: the parts carry signatures that Gemini needs on the next turn.
        self._contents.append(content)
        found = [part["functionCall"] for part in content["parts"] if "functionCall" in part]
        if not found:
            raise PolicyFailed("the model answered without calling a tool")
        return [Call(call.get("id", ""), call["name"], call.get("args") or {}) for call in found]

    def _request(self) -> dict[str, Any]:
        """One request. Returns the model's content, or raises PolicyFailed."""
        started = time.monotonic()
        tokens_in = tokens_out = 0
        outcome = "unknown"
        try:
            response = self._http.post(
                f"models/{self._model}:generateContent",
                json={
                    "systemInstruction": {"parts": [{"text": SYSTEM}]},
                    "contents": self._contents,
                    "tools": GEMINI_TOOLS,
                    # Calls must match the schema, but the model may still answer in words.
                    "toolConfig": {"functionCallingConfig": {"mode": "VALIDATED"}},
                },
            )
            if response.status_code != 200:
                outcome = f"http {response.status_code}"
                raise PolicyFailed(f"the API returned {response.status_code}")
            body = response.json()
            usage = body.get("usageMetadata", {})
            tokens_in = usage.get("promptTokenCount", 0)
            tokens_out = usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0)
            candidates = body.get("candidates") or [{}]
            outcome = str(candidates[0].get("finishReason", "blocked"))
            content = candidates[0].get("content") or {}
            if outcome != "STOP" or not content.get("parts"):
                raise PolicyFailed(f"the model stopped with {outcome}")
            return dict(content)
        except httpx2.HTTPError as error:
            outcome = type(error).__name__
            raise PolicyFailed("the API could not be reached") from error
        except json.JSONDecodeError as error:
            outcome = "invalid JSON"
            raise PolicyFailed("the API returned something unreadable") from error
        finally:
            elapsed = round((time.monotonic() - started) * 1000)
            self._log(self._model, outcome, tokens_in, tokens_out, elapsed)


def _answer(result: Result) -> dict[str, Any]:
    key = "error" if result.failed else "output"
    answer: dict[str, Any] = {"name": result.call.name, "response": {key: result.content}}
    if result.call.id:
        answer["id"] = result.call.id
    return {"functionResponse": answer}
