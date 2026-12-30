"""Offline wire clients and public-entry helpers for the WP9a matrix."""

from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple
from unittest.mock import Mock, patch

import pytest
from provider_harnesses import (
    HARNESSES,
    AnthropicHarness,
    Entry,
    GeminiHarness,
    Harness,
    OpenAIHarness,
)

from praval.core.agent import Agent, AgentConfig
from praval.providers.openai import OpenAIProvider

ENTRY_POINTS = ["chat", "generate", "agenerate", "stream", "astream"]


class ResponsesHarness(OpenAIHarness):
    """Model the Responses server's previous_response_id continuation chain.

    Responses sends only the latest outputs, unlike Chat Completions. Assert
    each call_id against the actual earlier response and reconstruct the server
    conversation for cross-adapter transcript comparisons.
    """

    name = "openai-responses"
    provider_options = {"endpoint": "responses"}

    def __init__(self) -> None:
        super().__init__()
        self.server: Dict[str, Dict[str, Any]] = {}
        self._response_id = 0

    def build(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
        client = Mock()
        client.responses.create.side_effect = self.respond
        with patch("praval.providers.openai.openai.OpenAI", return_value=client):
            return OpenAIProvider(AgentConfig(provider="openai", model=self.model))

    def tool_turn(self, calls: List[Tuple[str, Dict[str, Any]]]) -> Any:
        return self._response(
            "",
            [
                {
                    "type": "function_call",
                    "call_id": self.call_id(),
                    "name": name,
                    "arguments": json.dumps(args),
                }
                for name, args in calls
            ],
        )

    def final_turn(self, text: str) -> Any:
        return self._response(text, [])

    def _response(self, text: str, output: List[Any]) -> Dict[str, Any]:
        self._response_id += 1
        return {
            "id": f"response-{self._response_id}",
            "output_text": text,
            "output": output
            or [
                {"type": "message", "content": [{"type": "output_text", "text": text}]}
            ],
        }

    def respond(self, **params: Any) -> Any:
        result = super().respond(**params)
        self.server[result["id"]] = {"request": copy.deepcopy(params), "reply": result}
        if params.get("stream"):
            events: List[Dict[str, Any]] = []
            if result.get("output_text"):
                events.append(
                    {
                        "type": "response.output_text.delta",
                        "delta": result["output_text"],
                    }
                )
            for item in result.get("output") or []:
                if isinstance(item, dict) and item.get("type") == "function_call":
                    events.append(
                        {
                            "type": "response.output_item.done",
                            "item": item,
                        }
                    )
            events.append({"type": "response.completed", "response": result})
            return iter(events)
        return result

    def transcript(self, request: Dict[str, Any]) -> List[Entry]:
        previous_id = request.get("previous_response_id")
        if not previous_id:
            return []
        previous = self.server[previous_id]
        entries = self.transcript(previous["request"])
        calls = [
            item
            for item in previous["reply"]["output"]
            if item["type"] == "function_call"
        ]
        entries.extend(
            ("call", call["name"], json.loads(call["arguments"])) for call in calls
        )
        assert [item["call_id"] for item in request["input"]] == [
            call["call_id"] for call in calls
        ]
        assert all(item["type"] == "function_call_output" for item in request["input"])
        entries.extend(("result", item["output"]) for item in request["input"])
        return entries

    def user_texts(self, request: Dict[str, Any]) -> List[str]:
        if request.get("previous_response_id"):
            return self.user_texts(
                self.server[request["previous_response_id"]]["request"]
            )
        return [item["content"] for item in request["input"] if item["role"] == "user"]


MATRIX_HARNESSES = [*HARNESSES, ResponsesHarness]


def build_provider(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Install fake native streams at the SDK/HTTP boundary, never the runtime."""
    provider = harness.build(monkeypatch)
    if isinstance(harness, AnthropicHarness):
        # Force the adapter's SDK create(stream=True) path.
        provider.client.messages.stream = None

        def _anthropic_respond(**params: Any) -> Any:
            response = harness.respond(**params)
            if not params.get("stream"):
                return response
            events: List[Dict[str, Any]] = []
            for idx, block in enumerate(response.content):
                if block.get("type") == "text":
                    events.append(
                        {
                            "type": "content_block_delta",
                            "index": idx,
                            "delta": {"type": "text_delta", "text": block["text"]},
                        }
                    )
                elif block.get("type") == "tool_use":
                    events.append(
                        {
                            "type": "content_block_start",
                            "index": idx,
                            "content_block": {
                                "type": "tool_use",
                                "id": block["id"],
                                "name": block["name"],
                                "input": {},
                            },
                        }
                    )
                    events.append(
                        {
                            "type": "content_block_delta",
                            "index": idx,
                            "delta": {
                                "type": "input_json_delta",
                                "partial_json": json.dumps(block.get("input") or {}),
                            },
                        }
                    )
            resp_usage = getattr(response, "usage", None)
            if resp_usage is not None:
                events.append({"type": "message_delta", "usage": resp_usage})
            return iter(events)

        provider.client.messages.create.side_effect = _anthropic_respond
    elif isinstance(harness, GeminiHarness):
        monkeypatch.setattr(
            provider,
            "_post_stream",
            lambda method, payload, **kwargs: iter([harness.respond(**payload)]),
        )
    elif isinstance(harness, OpenAIHarness) and not isinstance(
        harness, ResponsesHarness
    ):

        def respond(**params: Any) -> Any:
            response = harness.respond(**params)
            if params.get("stream"):
                msg = response.choices[0].message
                delta: Dict[str, Any] = {}
                if getattr(msg, "content", None):
                    delta["content"] = msg.content
                raw_tool_calls = getattr(msg, "tool_calls", None) or []
                if raw_tool_calls:
                    delta["tool_calls"] = [
                        {
                            "index": idx,
                            "id": (tc["id"] if isinstance(tc, dict) else tc.id),
                            "type": "function",
                            "function": {
                                "name": (
                                    tc["function"]["name"]
                                    if isinstance(tc, dict)
                                    else tc.function.name
                                ),
                                "arguments": (
                                    tc["function"]["arguments"]
                                    if isinstance(tc, dict)
                                    else tc.function.arguments
                                ),
                            },
                        }
                        for idx, tc in enumerate(raw_tool_calls)
                    ]
                finish_reason = "tool_calls" if raw_tool_calls else "stop"
                resp_usage = getattr(response, "usage", None)
                return iter(
                    [
                        SimpleNamespace(
                            choices=[
                                SimpleNamespace(
                                    delta=delta,
                                    finish_reason=finish_reason,
                                )
                            ],
                            usage=resp_usage,
                        )
                    ]
                )
            return response

        provider.client.chat.completions.create.side_effect = respond
    return provider


def build_agent(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
    *,
    hitl_db_path: str = "",
) -> Agent:
    provider = build_provider(harness, monkeypatch)
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        return Agent(
            "entry-matrix",
            provider=harness.provider_name,
            model=harness.model,
            system_message="Matrix system instruction.",
            hitl_enabled=bool(hitl_db_path),
            hitl_db_path=hitl_db_path or None,
            config={"provider_options": dict(harness.provider_options)},
        )


def run_entry(
    agent: Agent, entry: str, message: str, **options: Any
) -> Tuple[str, Any]:
    if entry == "chat":
        return agent.chat(message, **options), None
    if entry == "generate":
        response = agent.generate(message, **options)
        return response.content, response
    if entry == "agenerate":
        response = asyncio.run(agent.agenerate(message, **options))
        return response.content, response
    if entry == "stream":
        events = list(agent.stream(message, **options))
    else:

        async def collect() -> List[Any]:
            return [event async for event in agent.astream(message, **options)]

        events = asyncio.run(collect())
    assert events[0].type == "start"
    finals = [event for event in events if event.type == "final"]
    assert len(finals) == 1 and events[-1].type == "final"
    round_starts = [e for e in events if e.type == "round_start"]
    if round_starts:
        last_round = round_starts[-1].metadata.get("round_index")
        final_round_deltas = "".join(
            e.delta
            for e in events
            if e.type == "delta" and e.metadata.get("round_index") == last_round
        )
        assert final_round_deltas == finals[0].response.content
    else:
        assert "".join(event.delta for event in events if event.type == "delta") == (
            finals[0].response.content
        )
    return finals[0].response.content, finals[0].response
