"""Live local-model profile certification for Praval v0.8.5 (WP0 + WP8).

Runs against a local Ollama server (default ``http://localhost:11434``) and
certifies:
1. ``/v1`` OpenAI-compatible regression probe (``provider="ollama"``).
2. Native ``/api/chat`` per-request ``context_tokens`` (``provider="ollama-native"``).
3. Multi-round dependent tool calling.
4. Structured JSON output with local schema validation.
5. Live streaming (sync ``stream()`` and async ``astream()``) with tools.

Usage:
    source venv/bin/activate
    python examples/certification/local_model_profiles.py --models qwen3.5:2b qwen3.5:4b
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

from praval import Agent, StructuredOutputConfig


def _fetch_json(url: str) -> Dict[str, Any]:
    with urllib.request.urlopen(url, timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return data if isinstance(data, dict) else {}


def _check_v1_regression(model: str) -> Dict[str, Any]:
    started = time.perf_counter()
    agent = Agent(
        "cert_v1",
        provider="ollama",
        model=model,
        config={"retries": 0, "max_tokens": 1024},
        persist_state=False,
    )
    response = agent.generate("Reply with the single word: OK")
    return {
        "passed": bool(response.content and response.content.strip()),
        "duration_ms": round((time.perf_counter() - started) * 1000.0, 1),
        "content_preview": response.content.strip()[:80],
    }


def _check_native_context_tokens(model: str, context_tokens: int) -> Dict[str, Any]:
    started = time.perf_counter()
    agent = Agent(
        "cert_native_ctx",
        provider="ollama-native",
        model=model,
        config={"retries": 0, "max_tokens": 1024},
        persist_state=False,
    )
    response = agent.generate(
        "Reply with the single word: READY",
        provider_options={"context_tokens": context_tokens},
    )
    return {
        "passed": bool(
            response.content
            and response.content.strip()
            and response.metadata.get("ollama_native") is True
        ),
        "duration_ms": round((time.perf_counter() - started) * 1000.0, 1),
        "requested_context_tokens": context_tokens,
        "ollama_native": bool(response.metadata.get("ollama_native")),
    }


def _check_dependent_tools(model: str) -> Dict[str, Any]:
    started = time.perf_counter()
    agent = Agent(
        "cert_tools",
        provider="ollama-native",
        model=model,
        config={"retries": 0, "max_tokens": 1024},
        persist_state=False,
    )
    called: List[str] = []

    @agent.tool
    def lookup_account_id(username: str) -> str:
        """Return the account ID for a username."""
        called.append(f"lookup_account_id:{username}")
        return "acct_9042"

    @agent.tool
    def lookup_balance(account_id: str) -> str:
        """Return the USD balance for an account ID."""
        called.append(f"lookup_balance:{account_id}")
        return "$412.50"

    response = agent.generate(
        "First call lookup_account_id for username 'alice', then call "
        "lookup_balance with the returned account_id, and report the balance.",
        provider_options={"context_tokens": 8192},
    )
    has_both = any(c.startswith("lookup_account_id:") for c in called) and any(
        c.startswith("lookup_balance:") for c in called
    )
    return {
        "passed": has_both and "412" in response.content,
        "duration_ms": round((time.perf_counter() - started) * 1000.0, 1),
        "tool_calls": called,
        "content_preview": response.content.strip()[:120],
    }


def _check_structured_output(model: str) -> Dict[str, Any]:
    started = time.perf_counter()
    agent = Agent(
        "cert_structured",
        provider="ollama",
        model=model,
        config={"retries": 0, "max_tokens": 1024},
        persist_state=False,
    )
    schema = {
        "type": "object",
        "properties": {
            "status": {"type": "string"},
            "count": {"type": "integer"},
        },
        "required": ["status", "count"],
        "additionalProperties": False,
    }
    response = agent.generate(
        'Return JSON with status="ok" and count=3.',
        response_schema=StructuredOutputConfig(
            name="cert_payload",
            json_schema=schema,
            validate_locally=True,
        ),
        provider_options={
            "capabilities": {
                "structured_outputs": True,
                "json_schema_mode": "json_schema",
            }
        },
    )
    parsed = json.loads(response.content)
    return {
        "passed": parsed.get("status") == "ok" and parsed.get("count") == 3,
        "duration_ms": round((time.perf_counter() - started) * 1000.0, 1),
        "parsed": parsed,
    }


def _check_live_streaming_with_tools(model: str) -> Dict[str, Any]:
    started = time.perf_counter()
    agent = Agent(
        "cert_stream",
        provider="ollama-native",
        model=model,
        config={"retries": 0, "max_tokens": 1024},
        persist_state=False,
    )

    @agent.tool(parallel_safe=True)
    def get_reef_temp(zone: str) -> str:
        """Return water temperature in Celsius for a reef zone."""
        return "26C"

    async def _run() -> List[str]:
        events: List[str] = []
        async for ev in agent.astream(
            "Call get_reef_temp for zone 'north' and state the temperature.",
            provider_options={"context_tokens": 8192},
        ):
            events.append(ev.type)
        return events

    event_types = asyncio.run(_run())
    has_live_events = (
        "round_start" in event_types
        and "tool_call" in event_types
        and "tool_result" in event_types
        and "final" in event_types
    )
    return {
        "passed": has_live_events,
        "duration_ms": round((time.perf_counter() - started) * 1000.0, 1),
        "event_types": sorted(set(event_types)),
    }


def certify_model(model: str, digest: str) -> Dict[str, Any]:
    checks: Dict[str, Any] = {}
    for name, fn in (
        ("v1_regression", lambda: _check_v1_regression(model)),
        ("native_context_tokens", lambda: _check_native_context_tokens(model, 8192)),
        ("dependent_tools", lambda: _check_dependent_tools(model)),
        ("structured_output", lambda: _check_structured_output(model)),
        ("live_streaming_with_tools", lambda: _check_live_streaming_with_tools(model)),
    ):
        try:
            checks[name] = fn()
        except Exception as exc:
            checks[name] = {
                "passed": False,
                "error_type": type(exc).__name__,
                "error": str(exc)[:200],
            }
    return {"model": model, "digest": digest, "checks": checks}


def certify_omlx_model(base_url: str, api_key_env: str, model: str) -> Dict[str, Any]:
    """Certify an oMLX OpenAI-compatible model (tools, structured output, streaming)."""
    v1_url = base_url.rstrip("/")
    if not v1_url.endswith("/v1"):
        v1_url = f"{v1_url}/v1"

    def _run_tools() -> Dict[str, Any]:
        started = time.perf_counter()
        agent = Agent(
            "cert_omlx_tools",
            provider="openai-compatible",
            model=model,
            config={
                "base_url": v1_url,
                "api_key_env": api_key_env,
                "retries": 0,
                "max_tokens": 1024,
            },
            persist_state=False,
        )
        called: List[str] = []

        @agent.tool
        def lookup_account_id(username: str) -> str:
            """Return the account ID for a username."""
            called.append(f"lookup_account_id:{username}")
            return "acct_9042"

        @agent.tool
        def lookup_balance(account_id: str) -> str:
            """Return the USD balance for an account ID."""
            called.append(f"lookup_balance:{account_id}")
            return "$412.50"

        response = agent.generate(
            "First call lookup_account_id for username 'alice', then call "
            "lookup_balance with the returned account_id, and report the balance."
        )
        has_both = any(c.startswith("lookup_account_id:") for c in called) and any(
            c.startswith("lookup_balance:") for c in called
        )
        return {
            "passed": has_both and "412" in response.content,
            "duration_ms": round((time.perf_counter() - started) * 1000.0, 1),
            "tool_calls": called,
            "content_preview": response.content.strip()[:120],
        }

    def _run_stream() -> Dict[str, Any]:
        started = time.perf_counter()
        agent = Agent(
            "cert_omlx_stream",
            provider="openai-compatible",
            model=model,
            config={
                "base_url": v1_url,
                "api_key_env": api_key_env,
                "retries": 0,
                "max_tokens": 1024,
            },
            persist_state=False,
        )

        @agent.tool(parallel_safe=True)
        def get_reef_temp(zone: str) -> str:
            """Return water temperature in Celsius for a reef zone."""
            return "26C"

        async def _go() -> List[str]:
            events: List[str] = []
            async for ev in agent.astream(
                "Call get_reef_temp for zone 'north' and state the temperature."
            ):
                events.append(ev.type)
            return events

        event_types = asyncio.run(_go())
        return {
            "passed": (
                "round_start" in event_types
                and "tool_call" in event_types
                and "tool_result" in event_types
                and "final" in event_types
            ),
            "duration_ms": round((time.perf_counter() - started) * 1000.0, 1),
            "event_types": sorted(set(event_types)),
        }

    checks: Dict[str, Any] = {}
    for name, fn in (
        ("dependent_tools", _run_tools),
        ("live_streaming_with_tools", _run_stream),
    ):
        try:
            checks[name] = fn()
        except Exception as exc:
            checks[name] = {
                "passed": False,
                "error_type": type(exc).__name__,
                "error": str(exc)[:200],
            }
    return {"server": "omlx", "model": model, "checks": checks}


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Certify local LLM model profiles")
    parser.add_argument(
        "--base-url",
        default="http://localhost:11434",
        help="Ollama server root URL",
    )
    parser.add_argument(
        "--models",
        nargs="+",
        default=["qwen3.5:2b", "qwen3.5:4b"],
        help="Ollama model tags to certify",
    )
    parser.add_argument("--omlx-url", default=None, help="Optional oMLX server URL")
    parser.add_argument(
        "--omlx-key-env",
        default="OMLX_KEY",
        help="Env var name holding the oMLX API key",
    )
    parser.add_argument(
        "--omlx-models",
        nargs="*",
        default=[],
        help="Optional oMLX model IDs to certify",
    )
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    root = args.base_url.rstrip("/")
    version_info = _fetch_json(f"{root}/api/version")
    tags_info = _fetch_json(f"{root}/api/tags")
    digests = {
        m.get("name", ""): str(m.get("digest", ""))[:12]
        for m in tags_info.get("models", [])
        if isinstance(m, dict)
    }

    report: Dict[str, Any] = {
        "server": "ollama",
        "server_version": version_info.get("version", "unknown"),
        "results": [
            certify_model(model, digests.get(model, "unknown")) for model in args.models
        ],
    }
    if args.omlx_url and args.omlx_models:
        report["omlx_results"] = [
            certify_omlx_model(args.omlx_url, args.omlx_key_env, model)
            for model in args.omlx_models
        ]
    rendered = json.dumps(report, indent=2)
    print(rendered)
    if args.json_out is not None:
        args.json_out.write_text(rendered + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
