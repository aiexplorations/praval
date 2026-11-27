"""Offline example of Praval v0.8.5 experimental pursue() objective loop."""

from __future__ import annotations

from unittest.mock import patch

from praval import Agent
from praval.models import ModelRequest, ModelResponse, ProviderCapabilities, Usage
from praval.pursue import function_check


class _StubProvider:
    capabilities = ProviderCapabilities(chat=True)

    def __init__(self) -> None:
        self._replies = [
            "Here is a draft without the required tag.",
            "ANSWER: coral-reef-42",
        ]
        self._idx = 0

    def invoke(self, request: ModelRequest) -> ModelResponse:
        content = self._replies[min(self._idx, len(self._replies) - 1)]
        self._idx += 1
        return ModelResponse(
            content=content,
            provider="openai",
            model="stub-model",
            usage=Usage(input_tokens=20, output_tokens=10, total_tokens=30),
            finish_reason="stop",
        )


def main() -> None:
    with patch(
        "praval.core.agent.ProviderFactory.create_provider",
        return_value=_StubProvider(),
    ):
        agent = Agent(
            "pursue_demo",
            provider="openai",
            model="stub-model",
            config={"retries": 0},
            persist_state=False,
        )

    result = agent.pursue(
        "Produce a tagged identifier.",
        check=function_check(
            lambda reply: (
                None
                if reply.startswith("ANSWER:")
                else "Reply must start with 'ANSWER:'."
            )
        ),
        max_attempts=3,
    )
    print(
        f"passed={result.passed} stopped_by={result.stopped_by} "
        f"attempts={len(result.attempts)} tokens={result.usage.total_tokens} "
        f"answer={result.answer}"
    )


if __name__ == "__main__":
    main()
