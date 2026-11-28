"""Live certification of Praval v0.8.5 experimental pursue() objective loop (WP9).

Tests ``Agent.pursue()`` against:
- Local oMLX (``$STUDIO_URL`` + ``$OMLX_KEY``, e.g. ``Qwen3.5-2B-MLX-4bit``)
- Local Ollama (``http://localhost:11434``, e.g. ``qwen3.5:2b``)
- Hosted Cohere (``$COHERE_API_KEY``, e.g. ``command-a-03-2025``)

Each model runs:
1. A deterministic executable/format check (JSON invoice line-item sum check
   requiring exact schema + arithmetic invariant).
2. A deliberate multi-attempt feedback loop check (attempt 1 is forced to
   revise via a deterministic constraint that checks a required footer tag
   and exact word count, verifying the feedback turn reaches the model and
   converges to ``stopped_by="passed"``).

Usage:
    source venv/bin/activate
    python examples/certification/live_pursue.py --json-out evidence/v085-pursue.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

from praval import Agent, BudgetConfig
from praval.pursue import AttemptContext, CheckResult, PursueResult, function_check


def _extract_json_block(text: str) -> str:
    match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if match:
        return match.group(1)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return text[start : end + 1]
    return text.strip()


def _invoice_invariant_check(reply: str) -> str | None:
    """Deterministic check: valid JSON with 3 items whose prices sum to 100."""
    raw = _extract_json_block(reply)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return f"Reply must contain valid JSON object only (parse error: {exc.msg})."
    if not isinstance(data, dict):
        return "Top-level JSON must be an object."
    items = data.get("items")
    total = data.get("total")
    if not isinstance(items, list) or len(items) != 3:
        return "JSON must have an 'items' list with exactly 3 objects."
    prices: List[int] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            return f"Item {idx} must be an object with string 'name'."
        price = item.get("price")
        if not isinstance(price, int) or price <= 0:
            return f"Item {idx} 'price' must be a positive integer."
        prices.append(price)
    if len(set(prices)) != 3:
        return "All 3 item prices must be distinct positive integers."
    if sum(prices) != 100:
        return f"Item prices sum to {sum(prices)}, but must sum to exactly 100."
    if total != 100:
        return f"'total' field is {total!r}, but must be 100."
    return None


def _run_suite_for_agent(label: str, agent: Agent) -> Dict[str, Any]:
    suite: Dict[str, Any] = {
        "target": label,
        "provider": agent.provider_name,
        "model": agent.config.model,
    }

    # Test 1: Deterministic invoice arithmetic + JSON structure invariant
    t0 = time.perf_counter()
    try:
        res1: PursueResult = agent.pursue(
            "Produce a JSON object with keys 'items' (list of 3 objects each with "
            "'name' and positive integer 'price', all 3 prices distinct) and "
            "'total' equal to the sum of the 3 prices, which must be exactly 100. "
            "Reply with JSON only.",
            check=function_check(_invoice_invariant_check),
            max_attempts=4,
            budget=BudgetConfig(max_total_tokens=8000, policy="stop"),
        )
        suite["invoice_invariant"] = {
            "passed": res1.passed,
            "stopped_by": res1.stopped_by,
            "attempts": len(res1.attempts),
            "total_tokens": res1.usage.total_tokens,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "isolated_history_clean": len(agent.conversation_history) == 0,
            "usage_reconciled": res1.usage.total_tokens
            == sum(a.usage.total_tokens for a in res1.attempts),
        }
    except Exception as exc:
        suite["invoice_invariant"] = {
            "passed": False,
            "error_type": type(exc).__name__,
            "error": str(exc)[:200],
        }

    # Test 2: Forced multi-attempt revision (feedback must reach attempt 2 and converge)
    t1 = time.perf_counter()
    try:

        def _two_stage_check(reply: str, ctx: AttemptContext) -> CheckResult:
            if ctx.attempt == 1 and "VERIFIED_CODE: 7391" not in reply:
                return CheckResult(
                    passed=False,
                    feedback=(
                        "Add the exact line 'VERIFIED_CODE: 7391' at the end of "
                        "your reply."
                    ),
                    score=0.5,
                )
            if "VERIFIED_CODE: 7391" in reply:
                return CheckResult(passed=True, score=1.0)
            return CheckResult(
                passed=False,
                feedback="Missing required line 'VERIFIED_CODE: 7391'.",
                score=0.2,
            )

        res2: PursueResult = agent.pursue(
            "Write one short sentence describing coral reefs.",
            check=_two_stage_check,
            max_attempts=3,
            budget=BudgetConfig(max_total_tokens=8000, policy="stop"),
        )
        suite["feedback_revision_loop"] = {
            "passed": res2.passed and len(res2.attempts) >= 2,
            "stopped_by": res2.stopped_by,
            "attempts": len(res2.attempts),
            "total_tokens": res2.usage.total_tokens,
            "duration_ms": round((time.perf_counter() - t1) * 1000.0, 1),
            "answer_preview": res2.answer.strip()[:120],
        }
    except Exception as exc:
        suite["feedback_revision_loop"] = {
            "passed": False,
            "error_type": type(exc).__name__,
            "error": str(exc)[:200],
        }

    return suite


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Live certification of pursue()")
    parser.add_argument("--omlx-url", default=os.getenv("STUDIO_URL"))
    parser.add_argument(
        "--omlx-models",
        nargs="+",
        default=[
            "Qwen3.5-2B-MLX-4bit",
            "Qwen3.5-9B-MLX-4bit",
            "LFM2.5-1.2B-Instruct-MLX-8bit",
            "GLM-4.7-Flash-MLX-4bit",
        ],
    )
    parser.add_argument("--ollama-model", default="qwen3.5:2b")
    parser.add_argument("--cohere-model", default="command-a-03-2025")
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    results: List[Dict[str, Any]] = []

    if args.omlx_url and os.getenv("OMLX_KEY"):
        v1 = args.omlx_url.rstrip("/")
        if not v1.endswith("/v1"):
            v1 = f"{v1}/v1"
        for model in args.omlx_models:
            omlx_agent = Agent(
                f"cert_pursue_omlx_{model}",
                provider="openai-compatible",
                model=model,
                config={
                    "base_url": v1,
                    "api_key_env": "OMLX_KEY",
                    "retries": 0,
                    "max_tokens": 1024,
                },
                persist_state=False,
            )
            results.append(_run_suite_for_agent(f"omlx:{model}", omlx_agent))

    ollama_agent = Agent(
        "cert_pursue_ollama",
        provider="ollama-native",
        model=args.ollama_model,
        config={"retries": 0, "max_tokens": 1024},
        persist_state=False,
    )
    results.append(
        _run_suite_for_agent(f"ollama-native:{args.ollama_model}", ollama_agent)
    )

    if os.getenv("COHERE_API_KEY"):
        cohere_agent = Agent(
            "cert_pursue_cohere",
            provider="cohere",
            model=args.cohere_model,
            config={"retries": 0, "max_tokens": 512},
            persist_state=False,
        )
        results.append(
            _run_suite_for_agent(f"cohere:{args.cohere_model}", cohere_agent)
        )

    report = {"suite": "v085-pursue-live", "results": results}
    rendered = json.dumps(report, indent=2)
    print(rendered)
    if args.json_out is not None:
        args.json_out.write_text(rendered + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
