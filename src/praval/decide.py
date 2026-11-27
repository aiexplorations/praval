"""Experimental typed decision primitives and DecisionRuntime (v0.8.5).

.. warning::
   ``praval.decide`` is **experimental** in v0.8.5. Returned probabilities are
   provider-reported estimates and are **not** claimed to be calibrated prior to
   evaluation on representative tasks with :mod:`praval.eval`.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Dict,
    Literal,
    Optional,
    Protocol,
    Tuple,
    Union,
    runtime_checkable,
)

from ._metering_runtime import record_non_chat_call
from .core.exceptions import (
    ProviderAuthenticationError,
    ProviderError,
    ProviderRateLimitError,
    ProviderUnavailableError,
)
from .metering import UsageMeter
from .models import Usage
from .runtime_observation import operation_span, record_model_facts

DecisionPrimitiveKind = Literal["noul", "choice", "score"]


@dataclass(frozen=True)
class Noul:
    """Binary/boolean decision primitive."""

    prompt: str
    context: Optional[str] = None
    threshold: float = 0.5
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.prompt or not self.prompt.strip():
            raise ValueError("Noul.prompt must not be empty")
        if not math.isfinite(self.threshold) or not (0.0 <= self.threshold <= 1.0):
            raise ValueError("Noul.threshold must be within [0.0, 1.0]")


@dataclass(frozen=True)
class Choice:
    """Discrete multi-option decision primitive."""

    prompt: str
    options: Tuple[str, ...]
    context: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.prompt or not self.prompt.strip():
            raise ValueError("Choice.prompt must not be empty")
        if len(self.options) < 2:
            raise ValueError("Choice.options must contain at least 2 options")
        if len(set(self.options)) != len(self.options):
            raise ValueError("Choice.options must be unique")


@dataclass(frozen=True)
class Score:
    """Numeric/ordinal rubric decision primitive."""

    prompt: str
    min_value: float = 0.0
    max_value: float = 1.0
    rubric: Optional[str] = None
    context: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.prompt or not self.prompt.strip():
            raise ValueError("Score.prompt must not be empty")
        if not (math.isfinite(self.min_value) and math.isfinite(self.max_value)):
            raise ValueError("Score bounds must be finite numbers")
        if self.min_value >= self.max_value:
            raise ValueError("Score.min_value must be strictly less than max_value")


DecisionSpec = Union[Noul, Choice, Score]


@dataclass(frozen=True)
class DecisionResult:
    """Structured result returned by a decision provider."""

    primitive: DecisionPrimitiveKind
    value: Any
    probability: Optional[float] = None
    probabilities: Optional[Dict[str, float]] = None
    provider: str = ""
    model: str = ""
    rationale: Optional[str] = None
    provenance: Dict[str, Any] = field(default_factory=dict)
    usage: Optional[Usage] = None
    calibrated: bool = False


@runtime_checkable
class DecisionProvider(Protocol):
    """Protocol implemented by decision model adapters."""

    name: str

    def decide(
        self,
        spec: DecisionSpec,
        *,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> DecisionResult: ...

    async def adecide(
        self,
        spec: DecisionSpec,
        *,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> DecisionResult: ...


JevTransport = Callable[[str, Dict[str, str], Dict[str, Any], float], Dict[str, Any]]


def _default_jev_transport(
    url: str,
    headers: Dict[str, str],
    payload: Dict[str, Any],
    timeout: float,
) -> Dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
    except urllib.error.HTTPError as exc:
        status = getattr(exc, "code", None)
        if status in (401, 403):
            raise ProviderAuthenticationError(
                f"Jev authentication failed (HTTP {status})",
                provider="jev",
                status_code=status,
            ) from exc
        if status == 429:
            raise ProviderRateLimitError(
                "Jev rate limit exceeded", provider="jev", status_code=429
            ) from exc
        if status is not None and status >= 500:
            raise ProviderUnavailableError(
                f"Jev service unavailable (HTTP {status})",
                provider="jev",
                status_code=status,
            ) from exc
        raise ProviderError(
            f"Jev request failed (HTTP {status})",
            provider="jev",
            status_code=status,
        ) from exc


class JevDecisionAdapter:
    """Decision provider adapter for TypeSafe's Jev HTTP API (experimental)."""

    name = "jev"

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        model: str = "jev-v1",
        timeout: float = 30.0,
        transport: Optional[JevTransport] = None,
    ) -> None:
        self.base_url = (
            base_url or os.environ.get("JEV_BASE_URL") or "https://api.typesafe.ai/jev"
        ).rstrip("/")
        self.api_key = api_key if api_key is not None else os.environ.get("JEV_API_KEY")
        self.model = model
        self.timeout = float(timeout)
        self._transport = transport or _default_jev_transport

    def _build_payload(
        self, spec: DecisionSpec, *, model: Optional[str]
    ) -> Tuple[DecisionPrimitiveKind, Dict[str, Any]]:
        target_model = model or self.model
        if isinstance(spec, Noul):
            return "noul", {
                "primitive": "noul",
                "model": target_model,
                "prompt": spec.prompt,
                "context": spec.context,
                "threshold": spec.threshold,
                "metadata": dict(spec.metadata),
            }
        if isinstance(spec, Choice):
            return "choice", {
                "primitive": "choice",
                "model": target_model,
                "prompt": spec.prompt,
                "options": list(spec.options),
                "context": spec.context,
                "metadata": dict(spec.metadata),
            }
        return "score", {
            "primitive": "score",
            "model": target_model,
            "prompt": spec.prompt,
            "min_value": spec.min_value,
            "max_value": spec.max_value,
            "rubric": spec.rubric,
            "context": spec.context,
            "metadata": dict(spec.metadata),
        }

    def decide(
        self,
        spec: DecisionSpec,
        *,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> DecisionResult:
        primitive, payload = self._build_payload(spec, model=model)
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        url = f"{self.base_url}/v1/decide"
        raw = self._transport(url, headers, payload, float(timeout or self.timeout))
        usage_raw = raw.get("usage")
        usage = Usage.model_validate(usage_raw) if isinstance(usage_raw, dict) else None
        prob = raw.get("probability")
        probs = raw.get("probabilities")
        return DecisionResult(
            primitive=primitive,
            value=raw.get("value"),
            probability=float(prob) if prob is not None else None,
            probabilities=(
                {str(k): float(v) for k, v in probs.items()}
                if isinstance(probs, dict)
                else None
            ),
            provider=self.name,
            model=str(raw.get("model") or model or self.model),
            rationale=(
                str(raw["rationale"]) if raw.get("rationale") is not None else None
            ),
            provenance={"endpoint": url, "primitive": primitive},
            usage=usage,
            calibrated=bool(raw.get("calibrated", False)),
        )

    async def adecide(
        self,
        spec: DecisionSpec,
        *,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> DecisionResult:
        return await asyncio.to_thread(self.decide, spec, model=model, timeout=timeout)


class DecisionRuntime:
    """Metered, traced runtime for experimental decision primitives."""

    def __init__(
        self,
        provider: DecisionProvider,
        *,
        model: Optional[str] = None,
        usage: Optional[UsageMeter] = None,
        agent_name: Optional[str] = None,
    ) -> None:
        self.provider = provider
        self.model = model
        self.usage = usage if usage is not None else UsageMeter()
        self.agent_name = agent_name

    def decide(
        self, spec: DecisionSpec, *, timeout: Optional[float] = None
    ) -> DecisionResult:
        """Execute a decision primitive synchronously with tracing and metering."""
        primitive = (
            "noul"
            if isinstance(spec, Noul)
            else ("choice" if isinstance(spec, Choice) else "score")
        )
        started = time.perf_counter()
        with operation_span(
            "decision.invoke",
            attributes={
                "gen_ai.provider.name": self.provider.name,
                "gen_ai.request.model": self.model or "",
                "praval.decision.primitive": primitive,
            },
        ):
            try:
                result = self.provider.decide(spec, model=self.model, timeout=timeout)
            except Exception:
                record_non_chat_call(
                    provider=self.provider.name,
                    model=self.model or "",
                    operation="decide",
                    modality="decision",
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    status="error",
                    units={"primitive": primitive},
                    agent_name=self.agent_name,
                    meter=self.usage,
                )
                raise
            record_model_facts(
                provider=result.provider or self.provider.name,
                model=result.model or self.model,
                usage=result.usage,
                request_mode="decision",
            )
            record_non_chat_call(
                provider=result.provider or self.provider.name,
                model=result.model or self.model or "",
                operation="decide",
                modality="decision",
                duration_ms=(time.perf_counter() - started) * 1000.0,
                status="ok",
                usage=result.usage,
                units={"primitive": result.primitive},
                agent_name=self.agent_name,
                meter=self.usage,
            )
            return result

    async def adecide(
        self, spec: DecisionSpec, *, timeout: Optional[float] = None
    ) -> DecisionResult:
        """Execute a decision primitive asynchronously with tracing and metering."""
        primitive = (
            "noul"
            if isinstance(spec, Noul)
            else ("choice" if isinstance(spec, Choice) else "score")
        )
        started = time.perf_counter()
        with operation_span(
            "decision.invoke",
            attributes={
                "gen_ai.provider.name": self.provider.name,
                "gen_ai.request.model": self.model or "",
                "praval.decision.primitive": primitive,
            },
        ):
            try:
                result = await self.provider.adecide(
                    spec, model=self.model, timeout=timeout
                )
            except Exception:
                record_non_chat_call(
                    provider=self.provider.name,
                    model=self.model or "",
                    operation="decide",
                    modality="decision",
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    status="error",
                    units={"primitive": primitive},
                    agent_name=self.agent_name,
                    meter=self.usage,
                )
                raise
            record_model_facts(
                provider=result.provider or self.provider.name,
                model=result.model or self.model,
                usage=result.usage,
                request_mode="decision",
            )
            record_non_chat_call(
                provider=result.provider or self.provider.name,
                model=result.model or self.model or "",
                operation="decide",
                modality="decision",
                duration_ms=(time.perf_counter() - started) * 1000.0,
                status="ok",
                usage=result.usage,
                units={"primitive": result.primitive},
                agent_name=self.agent_name,
                meter=self.usage,
            )
            return result


__all__ = [
    "Noul",
    "Choice",
    "Score",
    "DecisionResult",
    "DecisionProvider",
    "JevDecisionAdapter",
    "DecisionRuntime",
]
