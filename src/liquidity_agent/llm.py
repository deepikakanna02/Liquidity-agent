"""Claude as the model. Separate so that nothing else loads the SDK."""

import time
from collections.abc import Sequence

import anthropic
from anthropic.types import Message, MessageParam, ToolParam, ToolUseBlock

from .model_policy import ASK, SYSTEM, TOOLS, Call, ModelPolicy, Result
from .policy import LogRequest, PolicyFailed

CLAUDE_TOOLS: list[ToolParam] = [
    {
        "name": tool["name"],
        "description": tool["description"],
        "input_schema": tool["schema"],
        "strict": True,
    }
    for tool in TOOLS
]


class LLMPolicy(ModelPolicy):
    def __init__(self, client: anthropic.Anthropic, model: str) -> None:
        super().__init__(model)
        self._client = client

    def _open(self, log: LogRequest) -> "ClaudeChat":
        return ClaudeChat(self._client, self._model, log)


class ClaudeChat:
    def __init__(self, client: anthropic.Anthropic, model: str, log: LogRequest) -> None:
        self._client, self._model, self._log = client, model, log
        self._messages: list[MessageParam] = [{"role": "user", "content": ASK}]

    def send(self, results: Sequence[Result]) -> list[Call]:
        if results:
            self._messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": result.call.id,
                            "content": result.content,
                            "is_error": result.failed,
                        }
                        for result in results
                    ],
                }
            )
        response = self._request()
        if response.stop_reason != "tool_use":
            # Calls in a response that stopped for any other reason must not run.
            raise PolicyFailed(f"the model stopped with {response.stop_reason}")
        self._messages.append({"role": "assistant", "content": response.content})
        return [
            Call(block.id, block.name, block.input if isinstance(block.input, dict) else {})
            for block in response.content
            if isinstance(block, ToolUseBlock)
        ]

    def _request(self) -> Message:
        started = time.monotonic()

        def elapsed() -> int:
            return round((time.monotonic() - started) * 1000)

        try:
            response = self._client.messages.create(
                model=self._model,
                max_tokens=16_000,
                system=SYSTEM,
                tools=CLAUDE_TOOLS,
                messages=self._messages,
                output_config={"effort": "medium"},
                cache_control={"type": "ephemeral"},
            )
        except anthropic.APIStatusError as error:
            self._log(self._model, f"http {error.status_code}", 0, 0, elapsed())
            raise PolicyFailed(f"the API returned {error.status_code}") from error
        except anthropic.APIError as error:
            self._log(self._model, type(error).__name__, 0, 0, elapsed())
            raise PolicyFailed("the API could not be reached") from error
        usage = response.usage
        read = usage.input_tokens + (usage.cache_read_input_tokens or 0)
        read += usage.cache_creation_input_tokens or 0
        self._log(
            self._model, response.stop_reason or "unknown", read, usage.output_tokens, elapsed()
        )
        return response
