"""Provider-neutral model runtime.

The runtime is the stable execution boundary between agents and providers. It
keeps the legacy string API working while exposing neutral request/response
objects for newer provider features.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import random
import time
import uuid
from contextvars import copy_context
from functools import partial
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    Iterator,
    List,
    Literal,
    Optional,
    Tuple,
    TypeVar,
    Union,
    cast,
)

from opentelemetry import trace
from referencing.exceptions import Unresolvable

from ._metering_runtime import (
    ProviderCallScope,
    capture_calls,
    complete_metered_response,
    get_active_run_capture,
    metered_run,
)
from ._stream_helpers import (
    ThinkTagSplitter,
    ToolCallDeltaAssembler,
    sum_usage,
    summarize_tool_result,
)
from .core.exceptions import (
    BudgetExceededError,
    HITLConfigurationError,
    InterventionRequired,
    ProviderError,
    ProviderInvalidRequestError,
    ProviderInvalidResponseError,
    ToolRoundLimitError,
)
from .hitl.policy import requires_approval
from .hitl.runtime import HITLRuntime
from .hitl.store import get_hitl_store
from .metering import BudgetConfig, UsageMeter, _tracked_budgets
from .models import (
    ContentPart,
    ModelEvent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    ReasoningConfig,
    StructuredOutputConfig,
    ToolCall,
    ToolResult,
    ToolSpec,
    Usage,
)
from .models.observation import RetryObservation
from .providers.errors import fill_provider_error_fields, map_provider_exception
from .runtime_observation import (
    ToolCallScope,
    operation_span,
    record_model_facts,
    record_retry,
)
from .tool_execution import (
    arun_tool,
    cached_schema_validator,
    error_result,
    json_schema_errors,
    run_tool,
    tool_result,
)

UNSAFE_PROVIDER_OPTION_KEYS = {
    "api_key",
    "api-key",
    "authorization",
    "default_headers",
    "headers",
    "organization",
    "x-api-key",
    "x-goog-api-key",
}
EXPERIMENTAL_TOOL_PROVIDERS = {"openai", "anthropic"}
MAX_SCHEMA_BYTES = 65536
RETRY_BASE_SECONDS = 0.5
RETRY_CAP_SECONDS = 30.0
RETRY_AFTER_CAP_SECONDS = 60.0
# Suspended-state key holding the round results a resume already executed.
RESUME_RESULTS_KEY = "resume_results"

logger = logging.getLogger(__name__)
_T = TypeVar("_T")


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


async def _async_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _jitter(upper: float) -> float:
    return random.uniform(0.0, upper)


def _retry_backoff_seconds(attempt: int, error: ProviderError) -> float:
    """Delay before retry ``attempt``: provider hint, else full-jitter backoff."""
    if error.retry_after_seconds is not None:
        return min(max(0.0, float(error.retry_after_seconds)), RETRY_AFTER_CAP_SECONDS)
    exponent = min(max(attempt - 1, 0), 16)
    return _jitter(min(RETRY_CAP_SECONDS, RETRY_BASE_SECONDS * (2**exponent)))


def max_provider_retries(config: Any) -> int:
    """Retries Praval allows for one provider request (``config.retries``)."""
    return max(0, int(getattr(config, "retries", 0) or 0))


def record_provider_retry(
    attempt: int,
    error: BaseException,
    *,
    operation: str = "invoke",
    backoff_seconds: float = 0.0,
) -> None:
    """Log a provider retry and record it as a fact and a span event.

    Only the error type is recorded, never its message.
    """
    backoff_ms = max(0.0, backoff_seconds * 1000.0)
    logger.info(
        "Retrying provider %s request (retry %d) after %s; waiting %.0f ms",
        operation,
        attempt,
        type(error).__name__,
        backoff_ms,
    )
    fact = RetryObservation(
        attempt=attempt,
        operation=f"model.{operation}",
        reason_type=type(error).__name__,
        backoff_ms=backoff_ms,
    )
    record_retry(fact)
    span = trace.get_current_span()
    if span.is_recording():
        span.add_event(
            "praval.retry",
            {
                "praval.retry.attempt": attempt,
                "praval.retry.operation": operation,
                "praval.retry.reason_type": type(error).__name__,
                "praval.retry.backoff_ms": backoff_ms,
            },
        )


def call_with_retries(
    operation: str,
    fn: Callable[[], _T],
    *,
    retries: int,
    map_error: Callable[[Exception], ProviderError],
    on_retry: Optional[Callable[..., None]] = None,
) -> _T:
    """Call ``fn`` (one provider request), retrying it while it is retryable.

    ``map_error`` turns any exception from ``fn`` into a typed
    ``ProviderError``. A retryable error is retried up to ``retries`` times
    after ``_retry_backoff_seconds``; anything else is raised at once, with
    the original exception as its cause when it was mapped. HITL signals pass
    through unchanged. ``fn`` must be safe to repeat: it should send one
    request and must not run tools.
    """
    attempt = 1
    while True:
        try:
            return fn()
        except (InterventionRequired, HITLConfigurationError, BudgetExceededError):
            raise
        except Exception as exc:
            error = map_error(exc)
            if not error.retryable or attempt > retries:
                if error is exc:
                    raise
                raise error from exc
            delay = _retry_backoff_seconds(attempt, error)
            (on_retry or record_provider_retry)(
                attempt, error, operation=operation, backoff_seconds=delay
            )
            _sleep(delay)
        attempt += 1


async def acall_with_retries(
    operation: str,
    fn: Callable[[], Awaitable[_T]],
    *,
    retries: int,
    map_error: Callable[[Exception], ProviderError],
    on_retry: Optional[Callable[..., None]] = None,
) -> _T:
    """Async ``call_with_retries``: ``fn`` is awaited afresh for each attempt."""
    attempt = 1
    while True:
        try:
            return await fn()
        except (InterventionRequired, HITLConfigurationError, BudgetExceededError):
            raise
        except Exception as exc:
            error = map_error(exc)
            if not error.retryable or attempt > retries:
                if error is exc:
                    raise
                raise error from exc
            delay = _retry_backoff_seconds(attempt, error)
            (on_retry or record_provider_retry)(
                attempt, error, operation=operation, backoff_seconds=delay
            )
            await _async_sleep(delay)
        attempt += 1


def _tool_parameter_schema(parameters: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize legacy tool parameters to JSON Schema shape."""
    if parameters.get("type") == "object":
        return parameters

    properties: Dict[str, Any] = {}
    required: List[str] = []
    for name, param in (parameters or {}).items():
        if not isinstance(param, dict):
            properties[name] = {"type": "string"}
            continue
        json_type = _python_type_to_json_schema(str(param.get("type", "str")))
        properties[name] = {"type": json_type}
        if param.get("required", False):
            required.append(name)

    return {"type": "object", "properties": properties, "required": required}


def _python_type_to_json_schema(python_type: str) -> str:
    mapping = {
        "str": "string",
        "int": "integer",
        "float": "number",
        "bool": "boolean",
        "list": "array",
        "dict": "object",
        "List": "array",
        "Dict": "object",
    }
    return mapping.get(python_type, "string")


def normalize_structured_output_config(
    value: Any,
) -> Optional[StructuredOutputConfig]:
    """Normalize public structured-output config values."""
    if value is None:
        return None
    if isinstance(value, StructuredOutputConfig):
        return value
    if isinstance(value, dict):
        if "schema" in value or "json_schema" in value:
            return StructuredOutputConfig(**value)
        return StructuredOutputConfig(schema=value)
    raise TypeError("response_schema must be a dict or StructuredOutputConfig")


def normalize_reasoning_config(value: Any) -> Optional[ReasoningConfig]:
    """Normalize public reasoning config values."""
    if value is None:
        return None
    if isinstance(value, ReasoningConfig):
        return value
    if isinstance(value, str):
        if value not in {"none", "low", "medium", "high"}:
            raise TypeError("reasoning level must be none, low, medium or high")
        return ReasoningConfig.model_validate({"level": value})
    if isinstance(value, dict):
        return ReasoningConfig(**value)
    raise TypeError("reasoning must be a level string, dict or ReasoningConfig")


def normalize_content_parts(value: Any) -> Any:
    """Normalize public multimodal content input to `ContentPart` instances."""
    if isinstance(value, ContentPart):
        return [value]
    if isinstance(value, list):
        parts: List[ContentPart] = []
        for item in value:
            if isinstance(item, ContentPart):
                parts.append(item)
            elif isinstance(item, str):
                parts.append(ContentPart.text_part(item))
            elif isinstance(item, dict):
                parts.append(ContentPart(**item))
            else:
                raise TypeError("message content parts must be strings or ContentPart")
        return parts
    return value


def _safe_model_dump(value: Any) -> Dict[str, Any]:
    if hasattr(value, "model_dump"):
        dumped = value.model_dump(exclude_none=True)
        return dict(dumped) if isinstance(dumped, dict) else {}
    if isinstance(value, dict):
        return value
    return {}


def _json_safe(value: Any) -> Any:
    """Return a JSON-compatible representation without retaining SDK objects."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if hasattr(value, "model_dump"):
        return _json_safe(value.model_dump(exclude_none=True))
    return None


def _nested_unsafe_option_keys(value: Any) -> List[str]:
    """Return unsafe credential-bearing keys found in a nested option value."""
    found: List[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = str(key).lower()
            if normalized in UNSAFE_PROVIDER_OPTION_KEYS:
                found.append(str(key))
            found.extend(_nested_unsafe_option_keys(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(_nested_unsafe_option_keys(item))
    return found


def legacy_tool_to_spec(
    tool: Dict[str, Any],
    *,
    strict: bool = False,
) -> Optional[ToolSpec]:
    """Convert a legacy Praval tool dict to a neutral `ToolSpec`."""
    func = tool.get("function")
    if not callable(func):
        return None
    name = str(tool.get("name") or getattr(func, "__name__", ""))
    if not name:
        return None
    return ToolSpec(
        name=name,
        description=str(tool.get("description", "") or ""),
        parameters=_tool_parameter_schema(dict(tool.get("parameters") or {})),
        strict=strict or bool(tool.get("strict", False)),
        parallel_safe=bool(tool.get("parallel_safe", False)),
        requires_approval=bool(tool.get("requires_approval", False)),
        risk_level=str(tool.get("risk_level", "low") or "low"),
        approval_reason=str(tool.get("approval_reason", "") or ""),
        metadata={"legacy_tool": tool},
    )


def execute_legacy_tool_call(
    *,
    hitl_context: Optional[Dict[str, Any]],
    tool_call_id: str,
    function_name: str,
    raw_args: Any,
    available_tools: List[Dict[str, Any]],
    continuation_state: Optional[Dict[str, Any]] = None,
    resume_intervention: Optional[Dict[str, Any]] = None,
) -> str:
    """Execute a legacy provider tool call and return the result content.

    Provider adapters place the returned text directly in their tool messages.
    The runtime tool loop uses the typed ``ToolResult`` instead.
    """
    return _execute_legacy_tool_call_result(
        hitl_context=hitl_context,
        tool_call_id=tool_call_id,
        function_name=function_name,
        raw_args=raw_args,
        available_tools=available_tools,
        continuation_state=continuation_state,
        resume_intervention=resume_intervention,
    ).content


def _execute_legacy_tool_call_result(
    *,
    hitl_context: Optional[Dict[str, Any]],
    tool_call_id: str,
    function_name: str,
    raw_args: Any,
    available_tools: List[Dict[str, Any]],
    continuation_state: Optional[Dict[str, Any]] = None,
    resume_intervention: Optional[Dict[str, Any]] = None,
) -> ToolResult:
    """Execute a tool call with optional HITL gating and return a `ToolResult`."""
    with ToolCallScope(
        tool_call_id=tool_call_id,
        name=function_name,
        arguments=raw_args,
    ) as observed:
        try:
            outcome = _execute_legacy_tool_call_impl(
                hitl_context=hitl_context,
                tool_call_id=tool_call_id,
                function_name=function_name,
                raw_args=raw_args,
                available_tools=available_tools,
                continuation_state=continuation_state,
                resume_intervention=resume_intervention,
            )
        except InterventionRequired:
            observed.skip_fact()
            raise
        result = tool_result(outcome, tool_call_id=tool_call_id, name=function_name)
        observed.set_result(result.content, is_error=result.is_error)
        return result


def _execute_legacy_tool_call_impl(
    *,
    hitl_context: Optional[Dict[str, Any]],
    tool_call_id: str,
    function_name: str,
    raw_args: Any,
    available_tools: List[Dict[str, Any]],
    continuation_state: Optional[Dict[str, Any]] = None,
    resume_intervention: Optional[Dict[str, Any]] = None,
) -> ToolResult:
    """Execute a synchronous tool after observation setup."""
    tool_def = _tool_map(available_tools or []).get(function_name)
    if tool_def is not None and tool_def.get("async_only"):
        raise ProviderError(
            "This tool is async-only; use Agent.agenerate() or Agent.astream()."
        )
    runtime = _build_hitl_runtime(
        hitl_context, for_resume=resume_intervention is not None
    )
    if resume_intervention is not None and runtime is not None:
        return runtime.execute_with_decision_result(
            intervention=resume_intervention,
            available_tools=available_tools or [],
        )
    if runtime is not None and continuation_state is not None:
        return runtime.execute_or_interrupt_result(
            tool_call_id=tool_call_id,
            function_name=function_name,
            raw_args=raw_args,
            available_tools=available_tools or [],
            continuation_state=continuation_state,
        )

    if tool_def is None:
        return error_result(f"Unknown function: {function_name}")
    if continuation_state is not None:
        _require_hitl_for_gated_tool(hitl_context, function_name, tool_def)
    return _execute_tool_direct(tool_def, HITLRuntime._parse_args(raw_args))


async def execute_legacy_tool_call_async(
    *,
    hitl_context: Optional[Dict[str, Any]],
    tool_call_id: str,
    function_name: str,
    raw_args: Any,
    available_tools: List[Dict[str, Any]],
    continuation_state: Optional[Dict[str, Any]] = None,
    resume_intervention: Optional[Dict[str, Any]] = None,
) -> ToolResult:
    """Execute a tool on the caller's event loop with optional HITL gating."""
    with ToolCallScope(
        tool_call_id=tool_call_id,
        name=function_name,
        arguments=raw_args,
    ) as observed:
        try:
            outcome = await _execute_legacy_tool_call_async_impl(
                hitl_context=hitl_context,
                tool_call_id=tool_call_id,
                function_name=function_name,
                raw_args=raw_args,
                available_tools=available_tools,
                continuation_state=continuation_state,
                resume_intervention=resume_intervention,
            )
        except InterventionRequired:
            observed.skip_fact()
            raise
        result = tool_result(outcome, tool_call_id=tool_call_id, name=function_name)
        observed.set_result(result.content, is_error=result.is_error)
        return result


async def _execute_legacy_tool_call_async_impl(
    *,
    hitl_context: Optional[Dict[str, Any]],
    tool_call_id: str,
    function_name: str,
    raw_args: Any,
    available_tools: List[Dict[str, Any]],
    continuation_state: Optional[Dict[str, Any]] = None,
    resume_intervention: Optional[Dict[str, Any]] = None,
) -> ToolResult:
    """Execute an asynchronous tool after observation setup."""
    runtime = _build_hitl_runtime(
        hitl_context, for_resume=resume_intervention is not None
    )
    if resume_intervention is not None and runtime is not None:
        return await runtime.execute_with_decision_async(
            intervention=resume_intervention,
            available_tools=available_tools or [],
        )
    if runtime is not None and continuation_state is not None:
        return await runtime.execute_or_interrupt_async(
            tool_call_id=tool_call_id,
            function_name=function_name,
            raw_args=raw_args,
            available_tools=available_tools or [],
            continuation_state=continuation_state,
        )

    tool_def = _tool_map(available_tools or []).get(function_name)
    if tool_def is None:
        return error_result(f"Unknown function: {function_name}")
    if continuation_state is not None:
        _require_hitl_for_gated_tool(hitl_context, function_name, tool_def)
    return await _execute_tool_direct_async(tool_def, HITLRuntime._parse_args(raw_args))


def _hitl_identity(
    hitl_context: Optional[Dict[str, Any]],
) -> Optional[Tuple[str, str, str]]:
    """Return ``(run_id, agent_name, provider_name)`` when all are present."""
    if not hitl_context:
        return None
    run_id = hitl_context.get("run_id")
    agent_name = hitl_context.get("agent_name")
    provider_name = hitl_context.get("provider_name")
    if not run_id or not agent_name or not provider_name:
        return None
    return str(run_id), str(agent_name), str(provider_name)


def _build_hitl_runtime(
    hitl_context: Optional[Dict[str, Any]],
    *,
    for_resume: bool = False,
) -> Optional[HITLRuntime]:
    """Build the HITL runtime for a tool call, or ``None`` without HITL.

    A runtime (and with it the HITL store) is only built when HITL is enabled,
    or to apply a recorded decision during a resume, so agents without HITL
    never open the HITL database.
    """
    identity = _hitl_identity(hitl_context)
    if identity is None or hitl_context is None:
        return None
    enabled = bool(hitl_context.get("enabled", False))
    if not enabled and not for_resume:
        return None
    run_id, agent_name, provider_name = identity
    return HITLRuntime(
        run_id=run_id,
        agent_name=agent_name,
        provider_name=provider_name,
        hitl_enabled=enabled,
        db_path=hitl_context.get("db_path"),
        trace_id=hitl_context.get("trace_id"),
    )


def _require_hitl_for_gated_tool(
    hitl_context: Optional[Dict[str, Any]],
    function_name: str,
    tool_def: Dict[str, Any],
) -> None:
    """Refuse an approval-gated tool on a run that has HITL disabled.

    Raises:
        HITLConfigurationError: If the tool requires approval and the run's
            HITL context identifies an agent with HITL disabled.
    """
    identity = _hitl_identity(hitl_context)
    if identity is None or not requires_approval(tool_def):
        return
    raise HITLConfigurationError(
        f"Tool '{function_name}' requires approval but agent "
        f"'{identity[1]}' has hitl=False"
    )


def _saved_resume_results(
    suspended_state: Dict[str, Any], intervention_id: str
) -> Optional[List[ToolResult]]:
    """Return the round results an earlier resume of this decision stored.

    ``None`` means the approved tool has not run yet for this intervention.
    """
    saved = suspended_state.get(RESUME_RESULTS_KEY)
    if (
        not intervention_id
        or not isinstance(saved, dict)
        or saved.get("intervention_id") != intervention_id
        or not isinstance(saved.get("round_results"), list)
    ):
        return None
    return [ToolResult.model_validate(result) for result in saved["round_results"]]


def _save_resume_results(
    suspended_state: Dict[str, Any],
    hitl_context: Optional[Dict[str, Any]],
    intervention_id: str,
    round_results: List[ToolResult],
) -> None:
    """Store the round results executed by a resume with its suspended run.

    A resume whose continuation then fails returns the run to ``pending``;
    the next resume reuses these results instead of running the tools again.
    The write only applies while the run is claimed (``resuming``).
    """
    context = hitl_context or {}
    run_id = context.get("run_id")
    if not run_id or not intervention_id:
        return
    store = get_hitl_store(context.get("db_path"))
    claimed = store.get_suspended_run(str(run_id))
    if claimed is None or claimed.status != "resuming":
        logger.debug(
            "Suspended run %s is not claimed; resume results were not stored", run_id
        )
        return
    if claimed.state.get("intervention_id") != intervention_id:
        raise ProviderError("Runtime resume results require the claimed decision")
    # A tool can run another agent or update the ledger while it executes.
    # Preserve those changes, rather than overwriting them with the old snapshot.
    state = dict(claimed.state)
    state[RESUME_RESULTS_KEY] = {
        "intervention_id": intervention_id,
        "round_results": [
            _json_safe(result.model_dump(exclude_none=True)) for result in round_results
        ],
    }
    stored = store.update_suspended_run_state(
        str(run_id), state, expected_status="resuming"
    )
    if not stored:
        logger.debug(
            "Suspended run %s is not claimed; resume results were not stored",
            run_id,
        )


def _tool_map(available_tools: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    mapping: Dict[str, Dict[str, Any]] = {}
    for tool in available_tools or []:
        func = tool.get("function")
        if callable(func):
            mapping[str(tool.get("name") or func.__name__)] = tool
    return mapping


def _execute_tool_direct(tool_def: Dict[str, Any], args: Dict[str, Any]) -> ToolResult:
    """Validate arguments and run a tool synchronously without HITL gating."""
    if tool_def.get("async_only"):
        raise ProviderError(
            "This tool is async-only; use Agent.agenerate() or Agent.astream()."
        )
    return run_tool(tool_def, args)


async def _execute_tool_direct_async(
    tool_def: Dict[str, Any], args: Dict[str, Any]
) -> ToolResult:
    """Validate arguments and run a tool on the caller's event loop."""
    return await arun_tool(tool_def, args)


def _validate_structured_content(
    content: str,
    config: StructuredOutputConfig,
    *,
    provider: Optional[str],
    model: Optional[str],
) -> None:
    """Check final content against the requested schema.

    Raises:
        ProviderInvalidResponseError: If the content is not JSON or does not
            match the schema.
    """
    source = f"provider '{provider or 'unknown'}' model '{model or 'unknown'}'"
    try:
        payload = json.loads(content)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ProviderInvalidResponseError(
            f"Response from {source} is not valid JSON: {exc}"
        ) from exc
    validator = cached_schema_validator(config.json_schema or {})
    if validator is None:
        raise ProviderInvalidResponseError(
            f"response_schema for {source} is not a valid JSON Schema"
        )
    try:
        errors = json_schema_errors(validator, payload)
    except Unresolvable as exc:
        raise ProviderInvalidResponseError(
            f"response_schema for {source} has an unresolvable $ref: {exc}"
        ) from exc
    except RecursionError as exc:
        raise ProviderInvalidResponseError(
            f"Response from {source} is nested too deeply to validate"
        ) from exc
    if errors:
        raise ProviderInvalidResponseError(
            f"Response from {source} does not match response_schema: "
            + "; ".join(errors)
        )


class ModelRuntime:
    """Runtime wrapper for provider-neutral model execution."""

    def __init__(
        self,
        *,
        provider: Any,
        provider_name: str,
        config: Any,
        usage: Optional[UsageMeter] = None,
        agent_name: Optional[str] = None,
        budget: Optional[BudgetConfig] = None,
    ) -> None:
        self.usage = usage if usage is not None else UsageMeter()
        self.agent_name = agent_name
        self.provider = provider
        self.provider_name = provider_name
        self.config = config
        self.budget = budget

    @property
    def capabilities(self) -> ProviderCapabilities:
        """Return provider capabilities if exposed."""
        capabilities = getattr(self.provider, "capabilities", None)
        if isinstance(capabilities, ProviderCapabilities):
            return capabilities
        return ProviderCapabilities()

    @metered_run
    def invoke(
        self,
        *,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        hitl_context: Optional[Dict[str, Any]] = None,
        response_schema: Optional[StructuredOutputConfig] = None,
        reasoning: Optional[Union[str, Dict[str, Any], ReasoningConfig]] = None,
        provider_options: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        metadata: Optional[Dict[str, Any]] = None,
        stream_options: Optional[Dict[str, Any]] = None,
        stream: bool = False,
        max_tool_rounds: Optional[int] = None,
        checkpoint_hook: Optional[Any] = None,
        run_id: Optional[str] = None,
        budget: Optional[BudgetConfig] = None,
    ) -> ModelResponse:
        """Execute a model request and return a neutral response."""
        self._set_run_budget(budget)
        request = self._build_request(
            messages=messages,
            tools=tools,
            hitl_context=hitl_context,
            response_schema=response_schema,
            reasoning=reasoning,
            provider_options=provider_options,
            timeout=timeout,
            metadata=metadata,
            stream_options=stream_options,
            stream=stream,
            max_tool_rounds=max_tool_rounds,
        )
        with self._span(request):
            self.validate_request(request)
            response = self._invoke_with_retries(
                request,
                tools=tools,
                checkpoint_hook=checkpoint_hook,
                run_id=run_id,
            )
            if not response.provider:
                response.provider = self.provider_name
            if not response.model:
                response.model = request.model
            self._record_response_facts(response)
            self._validate_final_response(request, response)
            return response

    def generate_text(
        self,
        *,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        hitl_context: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> str:
        """Execute a request and return text for legacy callers."""
        return self.invoke(
            messages=messages,
            tools=tools,
            hitl_context=hitl_context,
            **kwargs,
        ).content

    @metered_run
    async def ainvoke(
        self,
        *,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        hitl_context: Optional[Dict[str, Any]] = None,
        response_schema: Optional[StructuredOutputConfig] = None,
        reasoning: Optional[Union[str, Dict[str, Any], ReasoningConfig]] = None,
        provider_options: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        metadata: Optional[Dict[str, Any]] = None,
        stream_options: Optional[Dict[str, Any]] = None,
        max_tool_rounds: Optional[int] = None,
        checkpoint_hook: Optional[Any] = None,
        run_id: Optional[str] = None,
        budget: Optional[BudgetConfig] = None,
    ) -> ModelResponse:
        """Execute providers and tools without moving async tools across loops."""
        self._set_run_budget(budget)
        request = self._build_request(
            messages=messages,
            tools=tools,
            hitl_context=hitl_context,
            response_schema=response_schema,
            reasoning=reasoning,
            provider_options=provider_options,
            timeout=timeout,
            metadata=metadata,
            stream_options=stream_options,
            max_tool_rounds=max_tool_rounds,
        )
        with self._span(request):
            self.validate_request(request)
            response = await self._ainvoke_with_retries(
                request,
                tools=tools,
                checkpoint_hook=checkpoint_hook,
                run_id=run_id,
            )
            self._record_response_facts(response)
            self._validate_final_response(request, response)
            return response

    @metered_run
    def stream(
        self,
        *,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        hitl_context: Optional[Dict[str, Any]] = None,
        response_schema: Optional[StructuredOutputConfig] = None,
        reasoning: Optional[Union[str, Dict[str, Any], ReasoningConfig]] = None,
        provider_options: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        metadata: Optional[Dict[str, Any]] = None,
        stream_options: Optional[Dict[str, Any]] = None,
        max_tool_rounds: Optional[int] = None,
        checkpoint_hook: Optional[Any] = None,
        run_id: Optional[str] = None,
        budget: Optional[BudgetConfig] = None,
    ) -> Iterator[ModelEvent]:
        """Stream normalized model events."""
        self._set_run_budget(budget)
        request = self._build_request(
            messages=messages,
            tools=tools,
            hitl_context=hitl_context,
            response_schema=response_schema,
            reasoning=reasoning,
            provider_options=provider_options,
            timeout=timeout,
            metadata=metadata,
            stream_options=stream_options,
            stream=True,
            max_tool_rounds=max_tool_rounds,
        )
        self.validate_request(request)
        record_model_facts(provider=self.provider_name, model=request.model)
        started = time.perf_counter()
        provider_stream = self._get_concrete_provider_method("stream")
        uses_native = bool(
            self._supports_native_tool_streaming(request)
            and provider_stream is not None
        )
        yield ModelEvent(
            type="start",
            metadata={
                "provider": self.provider_name,
                "model": request.model,
                "native_streaming": (
                    uses_native
                    if tools
                    else self.resolve_capabilities(request).native_streaming
                ),
            },
        )
        if tools:
            with self._span(request) as span:
                stream_state = self._new_stream_state()
                for event in self._stream_with_tools(
                    request,
                    tools=tools,
                    checkpoint_hook=checkpoint_hook,
                    run_id=run_id,
                ):
                    if event.type == "final" and event.response is not None:
                        self._validate_final_response(request, event.response)
                    self._record_stream_event(event, span, started, stream_state)
                    yield event
                self._finish_stream_facts(stream_state)
            return
        if provider_stream is not None:
            with self._span(request) as span:
                stream_state = self._new_stream_state()
                for event in self._stream_provider_events(
                    request, provider_stream, tools
                ):
                    if event.type == "final" and event.response is not None:
                        self._validate_final_response(request, event.response)
                    self._record_stream_event(event, span, started, stream_state)
                    yield event
                self._finish_stream_facts(stream_state)
            return

        with self._span(request) as span:
            response = self._invoke_with_retries(request, tools=tools)
            self._validate_final_response(request, response)
            stream_state = self._new_stream_state()
            for event in self._response_events(response):
                self._record_stream_event(event, span, started, stream_state)
                yield event
            self._finish_stream_facts(stream_state)

    @metered_run
    async def astream(
        self,
        *,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        hitl_context: Optional[Dict[str, Any]] = None,
        response_schema: Optional[StructuredOutputConfig] = None,
        reasoning: Optional[Union[str, Dict[str, Any], ReasoningConfig]] = None,
        provider_options: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        metadata: Optional[Dict[str, Any]] = None,
        stream_options: Optional[Dict[str, Any]] = None,
        max_tool_rounds: Optional[int] = None,
        checkpoint_hook: Optional[Any] = None,
        run_id: Optional[str] = None,
        budget: Optional[BudgetConfig] = None,
    ) -> AsyncIterator[ModelEvent]:
        """Asynchronously stream normalized model events."""
        self._set_run_budget(budget)
        request = self._build_request(
            messages=messages,
            tools=tools,
            hitl_context=hitl_context,
            response_schema=response_schema,
            reasoning=reasoning,
            provider_options=provider_options,
            timeout=timeout,
            metadata=metadata,
            stream_options=stream_options,
            stream=True,
            max_tool_rounds=max_tool_rounds,
        )
        self.validate_request(request)
        record_model_facts(provider=self.provider_name, model=request.model)
        started = time.perf_counter()
        concrete_astream = self._get_concrete_provider_method("astream")
        if tools:
            uses_native = bool(
                self._supports_native_tool_streaming(request)
                and concrete_astream is not None
            )
            yield ModelEvent(
                type="start",
                metadata={
                    "provider": self.provider_name,
                    "model": request.model,
                    "native_streaming": uses_native,
                },
            )
            with self._span(request) as span:
                stream_state = self._new_stream_state()
                async for event in self._astream_with_tools(
                    request,
                    tools=tools,
                    checkpoint_hook=checkpoint_hook,
                    run_id=run_id,
                ):
                    if event.type == "final" and event.response is not None:
                        self._validate_final_response(request, event.response)
                    self._record_stream_event(event, span, started, stream_state)
                    yield event
                self._finish_stream_facts(stream_state)
            return
        if concrete_astream is not None:
            yield ModelEvent(
                type="start",
                metadata={
                    "provider": self.provider_name,
                    "model": request.model,
                    "native_streaming": self.resolve_capabilities(
                        request
                    ).native_streaming,
                },
            )
            with self._span(request) as span:
                stream_state = self._new_stream_state()
                async for event in self._astream_provider_events(
                    request, concrete_astream, tools
                ):
                    if event.type == "final" and event.response is not None:
                        self._validate_final_response(request, event.response)
                    self._record_stream_event(event, span, started, stream_state)
                    yield event
                self._finish_stream_facts(stream_state)
            return

        yield ModelEvent(
            type="start",
            metadata={
                "provider": self.provider_name,
                "model": request.model,
                "native_streaming": False,
            },
        )
        with self._span(request) as span:
            response = await self._ainvoke_with_retries(request, tools=tools)
            self._validate_final_response(request, response)
            stream_state = self._new_stream_state()
            for event in self._response_events(response):
                self._record_stream_event(event, span, started, stream_state)
                yield event
            self._finish_stream_facts(stream_state)

    def _new_stream_state(self) -> Dict[str, Any]:
        return {"first_token": False, "usage": None, "final": False}

    def _record_stream_event(
        self,
        event: ModelEvent,
        span: Any,
        started: float,
        stream_state: Dict[str, Any],
    ) -> None:
        """Aggregate streaming usage/final facts and record time to first token."""
        if event.type == "delta" and span.is_recording():
            if not stream_state["first_token"]:
                span.set_attribute(
                    "gen_ai.server.time_to_first_token",
                    max(0.0, time.perf_counter() - started),
                )
                stream_state["first_token"] = True
        if event.type == "usage" and event.usage is not None:
            stream_state["usage"] = event.usage
        if event.type == "final" and event.response is not None:
            self._record_response_facts(event.response)
            stream_state["final"] = True
            return

    def _finish_stream_facts(self, stream_state: Dict[str, Any]) -> None:
        if not stream_state["final"]:
            record_model_facts(
                provider=self.provider_name,
                model=getattr(self.config, "model", None),
            )

    def _record_response_facts(self, response: ModelResponse) -> None:
        """Map a neutral model response to observation-safe aggregate facts."""
        metadata = response.metadata or {}
        response_id = metadata.get("response_id") or metadata.get("id")
        if response_id is not None:
            response_id = str(response_id)
        record_model_facts(
            provider=response.provider or self.provider_name,
            model=response.model or getattr(self.config, "model", None),
            response_id=response_id,
            terminal_outcome=response.finish_reason,
        )
        try:
            span = trace.get_current_span()
            if not span.is_recording():
                return
            if response_id:
                span.set_attribute("gen_ai.response.id", response_id)
            if response.finish_reason:
                span.set_attribute(
                    "gen_ai.response.finish_reasons", (response.finish_reason,)
                )
            if response.usage:
                span.set_attribute(
                    "gen_ai.usage.input_tokens", response.usage.input_tokens
                )
                span.set_attribute(
                    "gen_ai.usage.output_tokens", response.usage.output_tokens
                )
                span.set_attribute(
                    "praval.usage.total_tokens", response.usage.total_tokens
                )
        except Exception:
            # Telemetry enrichment must not affect provider results.
            return

    def _response_events(self, response: ModelResponse) -> Iterator[ModelEvent]:
        raw_results = response.metadata.get("tool_results") or []
        tool_results = [
            (
                result
                if isinstance(result, ToolResult)
                else ToolResult.model_validate(result)
            )
            for result in raw_results
        ]
        for index, tool_call in enumerate(response.tool_calls):
            yield ModelEvent(type="tool_call", tool_call=tool_call)
            if index < len(tool_results):
                yield ModelEvent(
                    type="tool_result",
                    tool_result=tool_results[index],
                )
        if response.content:
            yield ModelEvent(type="delta", delta=response.content)
        if response.usage:
            yield ModelEvent(type="usage", usage=response.usage)
        yield ModelEvent(type="final", response=response, usage=response.usage)

    def _build_request(
        self,
        *,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        hitl_context: Optional[Dict[str, Any]],
        response_schema: Optional[StructuredOutputConfig] = None,
        reasoning: Optional[Union[str, Dict[str, Any], ReasoningConfig]] = None,
        provider_options: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        metadata: Optional[Dict[str, Any]] = None,
        stream_options: Optional[Dict[str, Any]] = None,
        stream: bool = False,
        max_tool_rounds: Optional[int] = None,
    ) -> ModelRequest:
        model = getattr(self.config, "model", None)
        provider_options_with_profile = self._merge_dicts(
            self._profile_provider_options(self.provider_name, model),
            getattr(self.config, "provider_options", None),
        )
        provider_options_with_profile = self._merge_dicts(
            provider_options_with_profile,
            provider_options,
        )
        tool_specs = [
            spec
            for spec in (
                legacy_tool_to_spec(
                    tool,
                    strict=bool(getattr(self.config, "strict_tools", False)),
                )
                for tool in tools or []
            )
            if spec is not None
        ]
        return ModelRequest(
            messages=[
                ModelMessage(
                    role=str(message.get("role", "")),
                    content=normalize_content_parts(message.get("content")),
                )
                for message in messages
            ],
            provider=self.provider_name,
            model=model,
            tools=tool_specs,
            temperature=getattr(self.config, "temperature", None),
            max_output_tokens=getattr(self.config, "max_output_tokens", None),
            max_tool_rounds=(
                max_tool_rounds
                if max_tool_rounds is not None
                else getattr(self.config, "max_tool_rounds", 8)
            ),
            stream=stream,
            response_schema=normalize_structured_output_config(response_schema)
            or normalize_structured_output_config(
                getattr(self.config, "response_schema", None)
            ),
            reasoning=normalize_reasoning_config(reasoning)
            or normalize_reasoning_config(getattr(self.config, "reasoning", None)),
            provider_options=provider_options_with_profile,
            stream_options=self._merge_dicts(
                getattr(self.config, "stream_options", None),
                stream_options,
            ),
            timeout=timeout or getattr(self.config, "timeout", None),
            metadata=dict(metadata or {}),
            hitl_context=hitl_context,
        )

    def _profile_provider_options(
        self, provider: str, model: Optional[str]
    ) -> Dict[str, Any]:
        """Return provider options implied by a registered provider profile."""
        try:
            from .providers.registry import get_provider_registry

            profile = get_provider_registry().resolve_profile(provider, model)
        except ProviderError:
            return {}
        if profile is None:
            return {}
        options = dict(profile.default_parameters or {})
        if profile.endpoint and "endpoint" not in options and "api" not in options:
            options["endpoint"] = profile.endpoint
        if profile.local_preset and "local_preset" not in options:
            options["local_preset"] = profile.local_preset
        return options

    def resolve_capabilities(self, request: ModelRequest) -> ProviderCapabilities:
        """Resolve effective capabilities for a request."""
        overrides = request.provider_options.get("capabilities")
        if overrides is not None and not isinstance(overrides, dict):
            raise ProviderError("provider_options.capabilities must be a dict")
        try:
            from .providers.registry import get_provider_registry

            return get_provider_registry().resolve_capabilities(
                request.provider or self.provider_name,
                request.model,
                overrides=overrides,
            )
        except ProviderError:
            if self._provider_declares_capabilities():
                capabilities = self.capabilities.model_copy(deep=True)
                for key, value in (overrides or {}).items():
                    if hasattr(capabilities, key):
                        setattr(capabilities, key, value)
                return capabilities
            return ProviderCapabilities()

    def validate_request(self, request: ModelRequest) -> None:
        """Validate a model request before provider execution."""
        capabilities = self.resolve_capabilities(request)
        from .providers.registry import get_provider_registry

        profile = get_provider_registry().resolve_profile(
            request.provider or self.provider_name, request.model
        )
        if profile is not None and request.max_output_tokens is not None:
            ceiling = profile.max_output_tokens or profile.context_window
            if ceiling is not None and request.max_output_tokens > ceiling:
                raise ProviderInvalidRequestError(
                    f"Model '{request.model}' output budget "
                    f"{request.max_output_tokens} exceeds its discovered limit "
                    f"{ceiling}; lower max_output_tokens or, for Ollama, "
                    "configure a larger num_ctx and rediscover the model."
                )
        # Case-insensitive and at any depth: options such as ``extra_headers``
        # and ``extra_query`` are forwarded to the SDK call as given.
        # ``experimental_tools`` is checked, with its own message, below.
        unsafe = _nested_unsafe_option_keys(
            {
                key: value
                for key, value in request.provider_options.items()
                if key != "experimental_tools"
            }
        )
        if unsafe:
            blocked = ", ".join(sorted(set(unsafe)))
            raise ProviderError(f"Unsafe provider option(s): {blocked}")
        self._validate_experimental_tools(request)
        if request.reasoning is not None and request.reasoning.level is not None:
            from .providers.registry import reasoning_parameters

            reasoning_request = request
            if self.provider_name == "anthropic" and request.max_output_tokens is None:
                reasoning_request = request.model_copy(
                    update={
                        "max_output_tokens": getattr(
                            self.config, "max_output_tokens", None
                        )
                        or getattr(self.config, "max_tokens", 1000)
                    }
                )
            reasoning_parameters(reasoning_request)
        if request.reasoning is not None and not capabilities.reasoning:
            raise ProviderError(
                f"Provider '{self.provider_name}' does not support reasoning config"
            )
        if (
            request.reasoning is not None
            and request.reasoning.effort
            and not capabilities.reasoning_effort
        ):
            raise ProviderError(
                f"Provider '{self.provider_name}' does not support reasoning effort"
            )
        if (
            request.reasoning is not None
            and request.reasoning.budget_tokens is not None
            and not capabilities.reasoning_budget
        ):
            raise ProviderError(
                f"Provider '{self.provider_name}' does not support reasoning budgets"
            )
        if request.response_schema is not None and not capabilities.structured_outputs:
            raise ProviderError(
                f"Provider '{self.provider_name}' does not support structured outputs"
            )
        if request.response_schema is not None:
            schema_size = len(
                json.dumps(request.response_schema.json_schema or {}).encode("utf-8")
            )
            if schema_size > MAX_SCHEMA_BYTES:
                raise ProviderError("response_schema exceeds maximum supported size")
        if request.tools and not capabilities.tools:
            raise ProviderError(
                f"Provider '{self.provider_name}' does not support tools"
            )
        if self._requests_responses_api(request) and not capabilities.responses_api:
            raise ProviderError(
                f"Provider '{self.provider_name}' does not support the Responses API"
            )
        if request.stream and not capabilities.streaming:
            raise ProviderError(
                f"Provider '{self.provider_name}' does not support streaming"
            )
        if request.stream and capabilities.native_streaming:
            if (
                self._get_concrete_provider_method("stream") is None
                and self._get_concrete_provider_method("astream") is None
            ):
                raise ProviderError(
                    f"Provider '{self.provider_name}' advertises native streaming "
                    "but does not implement a streaming adapter"
                )
        self._validate_multimodal_content(request, capabilities)

    def _validate_experimental_tools(self, request: ModelRequest) -> None:
        experimental_tools = request.provider_options.get("experimental_tools")
        if experimental_tools is None:
            return
        if request.provider_options.get("allow_experimental_tools") is not True:
            raise ProviderError(
                "experimental_tools requires allow_experimental_tools=True"
            )
        if not isinstance(experimental_tools, list) or not all(
            isinstance(tool, dict) for tool in experimental_tools
        ):
            raise ProviderError("experimental_tools must be a list of tool mappings")
        provider_name = request.provider or self.provider_name
        if provider_name not in EXPERIMENTAL_TOOL_PROVIDERS:
            raise ProviderError(
                f"Provider '{provider_name}' does not support experimental tools"
            )
        if provider_name == "openai" and not self._requests_responses_api(request):
            raise ProviderError(
                "OpenAI experimental tools require the Responses API endpoint"
            )
        unsafe = sorted(set(_nested_unsafe_option_keys(experimental_tools)))
        if unsafe:
            blocked = ", ".join(unsafe)
            raise ProviderError(
                f"Unsafe experimental tool option(s): {blocked}. "
                "Configure credentials outside request payloads."
            )

    def _provider_declares_capabilities(self) -> bool:
        return isinstance(
            getattr(self.provider, "capabilities", None), ProviderCapabilities
        )

    def _requests_responses_api(self, request: ModelRequest) -> bool:
        endpoint = str(
            request.provider_options.get("endpoint")
            or request.provider_options.get("api")
            or ""
        ).lower()
        if endpoint in {"chat.completions", "chat", "chat_completions"}:
            return False
        return endpoint == "responses" or bool(
            request.provider_options.get("use_responses", False)
        )

    def _validate_multimodal_content(
        self,
        request: ModelRequest,
        capabilities: ProviderCapabilities,
    ) -> None:
        for part in self._content_parts(request):
            if part.type == "text":
                continue
            if part.type in {"image_url", "image_base64", "image"}:
                if not (capabilities.multimodal and capabilities.image_input):
                    raise ProviderError(
                        f"Provider '{self.provider_name}' does not support image input"
                    )
                continue
            if part.type in {"file", "file_url"}:
                if not capabilities.file_input:
                    raise ProviderError(
                        f"Provider '{self.provider_name}' does not support file input"
                    )
                continue
            if part.type in {"audio", "audio_url", "audio_base64"}:
                if not capabilities.audio_input:
                    raise ProviderError(
                        f"Provider '{self.provider_name}' does not support audio input"
                    )
                continue
            if part.type in {"video", "video_url", "video_base64"}:
                if not capabilities.video_input:
                    raise ProviderError(
                        f"Provider '{self.provider_name}' does not support video input"
                    )
                continue
            raise ProviderError(
                f"Unsupported content part type for provider '{self.provider_name}': "
                f"{part.type}"
            )

    def _content_parts(self, request: ModelRequest) -> Iterator[ContentPart]:
        for message in request.messages:
            content = message.content
            if isinstance(content, ContentPart):
                yield content
            elif isinstance(content, list):
                for item in content:
                    if isinstance(item, ContentPart):
                        yield item
                    elif isinstance(item, dict):
                        yield ContentPart(**item)
                    elif isinstance(item, str):
                        yield ContentPart.text_part(item)
                    else:
                        raise ProviderError(
                            "message content parts must be strings, dicts, "
                            "or ContentPart instances"
                        )
            elif isinstance(content, (str, type(None))):
                continue
            else:
                raise ProviderError(
                    "message content must be a string or a list of content parts"
                )

    def _merge_dicts(
        self,
        base: Optional[Dict[str, Any]],
        overlay: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        merged: Dict[str, Any] = {}
        if base:
            merged.update(base)
        if overlay:
            merged.update(overlay)
        return merged

    def _invoke_with_retries(
        self,
        request: ModelRequest,
        *,
        tools: Optional[List[Dict[str, Any]]],
        checkpoint_hook: Optional[Any] = None,
        run_id: Optional[str] = None,
    ) -> ModelResponse:
        """Send the initial request, then run the tool loop.

        Retries happen per provider request inside ``_call_provider``, so a
        failed continuation never re-runs tools from earlier rounds.
        """
        try:
            response = self._call_provider(
                "invoke", request, self._invoke_provider, request, tools=tools
            )
            return self._orchestrate_tool_calls(
                request,
                self._complete_response(response, request),
                tools=tools or [],
                checkpoint_hook=checkpoint_hook,
                run_id=run_id,
            )
        except (
            ProviderError,
            InterventionRequired,
            HITLConfigurationError,
            BudgetExceededError,
        ):
            raise
        except Exception as exc:
            raise ProviderError(str(exc)) from exc

    async def _ainvoke_with_retries(
        self,
        request: ModelRequest,
        *,
        tools: Optional[List[Dict[str, Any]]],
        checkpoint_hook: Optional[Any] = None,
        run_id: Optional[str] = None,
    ) -> ModelResponse:
        """Async initial request and tool loop with per-request retries."""
        try:
            raw_response = await self._acall_provider(
                "invoke", request, self._invoke_provider_async, request, tools=tools
            )
            if not isinstance(raw_response, ModelResponse):
                raw_response = ModelResponse(
                    content=str(raw_response or ""), raw=raw_response
                )
            response = self._complete_response(raw_response, request)
            return await self._orchestrate_tool_calls_async(
                request,
                response,
                tools=tools or [],
                checkpoint_hook=checkpoint_hook,
                run_id=run_id,
            )
        except (
            ProviderError,
            InterventionRequired,
            HITLConfigurationError,
            BudgetExceededError,
        ):
            raise
        except Exception as exc:
            raise ProviderError(str(exc)) from exc

    @staticmethod
    def _set_run_budget(budget: Optional[BudgetConfig]) -> None:
        if budget is None:
            return
        capture = get_active_run_capture()
        if capture is not None:
            capture.budget = budget

    @staticmethod
    def _downgrade_reasoning_level(
        request: ModelRequest,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Step down request.reasoning one level (xhigh -> ... -> none)."""
        ladder = ("xhigh", "high", "medium", "low", "none")
        current = request.reasoning
        if current is None:
            return None, None
        if isinstance(current, ReasoningConfig):
            effort = current.effort
            if effort in ladder:
                idx = ladder.index(effort)
                next_level = ladder[min(idx + 1, len(ladder) - 1)]
                if next_level != effort:
                    request.reasoning = current.model_copy(
                        update={"effort": next_level}
                    )
                    return effort, next_level
            return effort, effort
        if isinstance(current, str):
            lowered = current.strip().lower()
            if lowered in ladder:
                idx = ladder.index(lowered)
                next_level = ladder[min(idx + 1, len(ladder) - 1)]
                if next_level != lowered:
                    request.reasoning = next_level
                    return lowered, next_level
            return lowered, lowered
        return None, None

    def _enforce_budgets(self, request: ModelRequest) -> None:
        """Evaluate run, agent, and tracked-scope budgets before a provider call."""
        capture = get_active_run_capture()
        checks: List[Tuple[UsageMeter, BudgetConfig, str]] = []
        if capture is not None and isinstance(capture.budget, BudgetConfig):
            checks.append((capture.meter, capture.budget, "run"))
        if isinstance(self.budget, BudgetConfig):
            checks.append((self.usage, self.budget, "agent"))
        for meter, tracked_budget in _tracked_budgets.get():
            checks.append((meter, tracked_budget, "track"))

        for meter, budget_cfg, scope in checks:
            violation = budget_cfg.evaluate(meter, scope=scope)
            if violation is None:
                continue
            if violation.policy == "stop":
                raise BudgetExceededError(
                    metric=violation.metric,
                    limit=violation.limit,
                    actual=violation.actual,
                    scope=violation.scope,
                    policy=violation.policy,
                )
            if violation.policy == "warn":
                logger.warning(
                    "Budget threshold reached (%s scope): %s=%s >= %s",
                    violation.scope,
                    violation.metric,
                    violation.actual,
                    violation.limit,
                )
                if capture is not None:
                    capture.budget_events.append(
                        {
                            "action": "warn",
                            "scope": violation.scope,
                            "metric": violation.metric,
                            "limit": violation.limit,
                            "actual": violation.actual,
                        }
                    )
            elif violation.policy == "downgrade_reasoning":
                before, after = self._downgrade_reasoning_level(request)
                logger.warning(
                    "Budget threshold reached (%s scope): %s=%s >= %s; "
                    "downgrading reasoning %s -> %s",
                    violation.scope,
                    violation.metric,
                    violation.actual,
                    violation.limit,
                    before,
                    after,
                )
                if capture is not None:
                    capture.budget_events.append(
                        {
                            "action": "downgrade_reasoning",
                            "scope": violation.scope,
                            "metric": violation.metric,
                            "limit": violation.limit,
                            "actual": violation.actual,
                            "from_reasoning": before,
                            "to_reasoning": after,
                        }
                    )

    def _call_provider(
        self,
        operation: str,
        request: ModelRequest,
        fn: Callable[..., _T],
        *args: Any,
        _round_index: Optional[int] = None,
        **kwargs: Any,
    ) -> _T:
        """Send one provider request, retrying only that request.

        Every provider request passes through here (or ``_acall_provider``):
        the initial invoke, each tool-round continuation, the HITL resume
        continuation and the start of a native stream. A failure that maps to
        a retryable ``ProviderError`` is retried up to ``config.retries``
        times; anything else is raised at once.
        """
        self._enforce_budgets(request)

        attempt_number = 0

        def attempt() -> _T:
            nonlocal attempt_number
            attempt_number += 1
            call_scope = ProviderCallScope(
                self, operation, request, attempt_number, _round_index
            )
            with (
                call_scope.activate(),
                self._provider_span(request, operation, round_index=_round_index),
            ):
                try:
                    result = fn(*args, **kwargs)
                    call_scope.finish(result)
                    return result
                except (
                    InterventionRequired,
                    HITLConfigurationError,
                    BudgetExceededError,
                ):
                    raise
                except Exception as exc:
                    # Map inside the span, so the span records the typed,
                    # redacted error rather than raw SDK text.
                    error = self._provider_error(exc, operation, request)
                    if error is exc:
                        raise
                    raise error from exc

        return call_with_retries(
            operation,
            attempt,
            retries=self._max_provider_retries(),
            map_error=lambda exc: self._provider_error(exc, operation, request),
            on_retry=self._record_retry,
        )

    async def _acall_provider(
        self,
        operation: str,
        request: ModelRequest,
        fn: Callable[..., Awaitable[_T]],
        *args: Any,
        _round_index: Optional[int] = None,
        **kwargs: Any,
    ) -> _T:
        """Async ``_call_provider``: ``fn`` is called afresh for each attempt."""
        self._enforce_budgets(request)

        attempt_number = 0

        async def attempt() -> _T:
            nonlocal attempt_number
            attempt_number += 1
            call_scope = ProviderCallScope(
                self, operation, request, attempt_number, _round_index
            )
            with (
                call_scope.activate(),
                self._provider_span(request, operation, round_index=_round_index),
            ):
                try:
                    result = await fn(*args, **kwargs)
                    call_scope.finish(result)
                    return result
                except asyncio.CancelledError:
                    call_scope.finish(status="cancelled")
                    raise
                except (
                    InterventionRequired,
                    HITLConfigurationError,
                    BudgetExceededError,
                ):
                    raise
                except Exception as exc:
                    # Map inside the span, so the span records the typed,
                    # redacted error rather than raw SDK text.
                    error = self._provider_error(exc, operation, request)
                    if error is exc:
                        raise
                    raise error from exc

        return await acall_with_retries(
            operation,
            attempt,
            retries=self._max_provider_retries(),
            map_error=lambda exc: self._provider_error(exc, operation, request),
            on_retry=self._record_retry,
        )

    def _stream_provider_events(
        self,
        request: ModelRequest,
        provider_stream: Callable[..., Iterator[ModelEvent]],
        tools: Optional[List[Dict[str, Any]]],
    ) -> Iterator[ModelEvent]:
        """Run a native provider stream, retrying only before its first event.

        Adapters yield an ``error`` event before raising, so a leading error
        event is held back until the outcome is known: it is dropped when the
        stream is retried and yielded before the exception otherwise.
        """
        retries = self._max_provider_retries()
        emit_reasoning = bool(request.stream_options.get("reasoning", True))
        attempt = 1
        while True:
            emitted = False
            held_error: Optional[ModelEvent] = None
            saw_native_reasoning = False
            think_splitter = ThinkTagSplitter()
            content_parts: List[str] = []
            reasoning_parts: List[str] = []
            call_scope = ProviderCallScope(self, "stream", request, attempt)
            try:
                with self._provider_span(request, "stream"):
                    try:
                        events = provider_stream(request, tools=tools)
                    except TypeError:
                        events = provider_stream(request)
                    for event in self._scoped_stream_events(events, call_scope):
                        if not emitted and held_error is None and event.type == "error":
                            held_error = event
                            continue
                        if event.usage is not None:
                            call_scope.usage = event.usage
                        if event.type == "reasoning_delta":
                            saw_native_reasoning = True
                            if event.delta:
                                reasoning_parts.append(event.delta)
                            if not emit_reasoning:
                                continue
                            if held_error is not None:
                                yield held_error
                                held_error = None
                            emitted = True
                            yield event
                            continue
                        if (
                            event.type == "delta"
                            and event.delta
                            and not saw_native_reasoning
                        ):
                            for kind, frag in think_splitter.feed(event.delta):
                                if kind == "reasoning":
                                    reasoning_parts.append(frag)
                                    if emit_reasoning:
                                        if held_error is not None:
                                            yield held_error
                                            held_error = None
                                        emitted = True
                                        yield ModelEvent(
                                            type="reasoning_delta",
                                            delta=frag,
                                            metadata=dict(event.metadata),
                                        )
                                else:
                                    content_parts.append(frag)
                                    if held_error is not None:
                                        yield held_error
                                        held_error = None
                                    emitted = True
                                    yield ModelEvent(
                                        type="delta",
                                        delta=frag,
                                        metadata=dict(event.metadata),
                                    )
                            continue
                        if event.type == "final":
                            for kind, frag in think_splitter.flush():
                                if kind == "reasoning":
                                    reasoning_parts.append(frag)
                                    if emit_reasoning:
                                        if held_error is not None:
                                            yield held_error
                                            held_error = None
                                        emitted = True
                                        yield ModelEvent(
                                            type="reasoning_delta", delta=frag
                                        )
                                else:
                                    content_parts.append(frag)
                                    if held_error is not None:
                                        yield held_error
                                        held_error = None
                                    emitted = True
                                    yield ModelEvent(type="delta", delta=frag)
                            if event.response is not None:
                                if think_splitter.saw_think:
                                    event.response = event.response.model_copy(
                                        update={
                                            "content": "".join(content_parts),
                                            "reasoning": event.response.reasoning
                                            or "".join(reasoning_parts)
                                            or None,
                                        }
                                    )
                                if event.response.usage is None:
                                    event.response.usage = call_scope.usage
                                call_scope.finish(event.response)
                        if held_error is not None:
                            yield held_error
                            held_error = None
                        emitted = True
                        yield event
                    for kind, frag in think_splitter.flush():
                        if kind == "reasoning":
                            if emit_reasoning:
                                emitted = True
                                yield ModelEvent(type="reasoning_delta", delta=frag)
                        else:
                            emitted = True
                            yield ModelEvent(type="delta", delta=frag)
                if held_error is not None:
                    yield held_error
                call_scope.finish()
                return
            except (GeneratorExit, asyncio.CancelledError):
                call_scope.finish(status="cancelled")
                raise
            except (InterventionRequired, HITLConfigurationError, BudgetExceededError):
                raise
            except Exception as exc:
                call_scope.finish(status="error")
                error = self._provider_error(exc, "stream", request)
                if emitted or not error.retryable or attempt > retries:
                    if held_error is not None:
                        yield held_error
                    if error is exc:
                        raise
                    raise error from exc
                delay = _retry_backoff_seconds(attempt, error)
                self._record_retry(
                    attempt, error, operation="stream", backoff_seconds=delay
                )
                _sleep(delay)
            finally:
                if not call_scope.finished:
                    call_scope.finish(status="error")
            attempt += 1

    async def _astream_provider_events(
        self,
        request: ModelRequest,
        provider_astream: Callable[..., AsyncIterator[ModelEvent]],
        tools: Optional[List[Dict[str, Any]]],
    ) -> AsyncIterator[ModelEvent]:
        """Async ``_stream_provider_events``."""
        retries = self._max_provider_retries()
        emit_reasoning = bool(request.stream_options.get("reasoning", True))
        attempt = 1
        while True:
            emitted = False
            held_error: Optional[ModelEvent] = None
            saw_native_reasoning = False
            think_splitter = ThinkTagSplitter()
            content_parts: List[str] = []
            reasoning_parts: List[str] = []
            call_scope = ProviderCallScope(self, "stream", request, attempt)
            try:
                with self._provider_span(request, "stream"):
                    try:
                        events = provider_astream(request, tools=tools)
                    except TypeError:
                        events = provider_astream(request)
                    async for event in self._scoped_astream_events(events, call_scope):
                        if not emitted and held_error is None and event.type == "error":
                            held_error = event
                            continue
                        if event.usage is not None:
                            call_scope.usage = event.usage
                        if event.type == "reasoning_delta":
                            saw_native_reasoning = True
                            if event.delta:
                                reasoning_parts.append(event.delta)
                            if not emit_reasoning:
                                continue
                            if held_error is not None:
                                yield held_error
                                held_error = None
                            emitted = True
                            yield event
                            continue
                        if (
                            event.type == "delta"
                            and event.delta
                            and not saw_native_reasoning
                        ):
                            for kind, frag in think_splitter.feed(event.delta):
                                if kind == "reasoning":
                                    reasoning_parts.append(frag)
                                    if emit_reasoning:
                                        if held_error is not None:
                                            yield held_error
                                            held_error = None
                                        emitted = True
                                        yield ModelEvent(
                                            type="reasoning_delta",
                                            delta=frag,
                                            metadata=dict(event.metadata),
                                        )
                                else:
                                    content_parts.append(frag)
                                    if held_error is not None:
                                        yield held_error
                                        held_error = None
                                    emitted = True
                                    yield ModelEvent(
                                        type="delta",
                                        delta=frag,
                                        metadata=dict(event.metadata),
                                    )
                            continue
                        if event.type == "final":
                            for kind, frag in think_splitter.flush():
                                if kind == "reasoning":
                                    reasoning_parts.append(frag)
                                    if emit_reasoning:
                                        if held_error is not None:
                                            yield held_error
                                            held_error = None
                                        emitted = True
                                        yield ModelEvent(
                                            type="reasoning_delta", delta=frag
                                        )
                                else:
                                    content_parts.append(frag)
                                    if held_error is not None:
                                        yield held_error
                                        held_error = None
                                    emitted = True
                                    yield ModelEvent(type="delta", delta=frag)
                            if event.response is not None:
                                if think_splitter.saw_think:
                                    event.response = event.response.model_copy(
                                        update={
                                            "content": "".join(content_parts),
                                            "reasoning": event.response.reasoning
                                            or "".join(reasoning_parts)
                                            or None,
                                        }
                                    )
                                if event.response.usage is None:
                                    event.response.usage = call_scope.usage
                                call_scope.finish(event.response)
                        if held_error is not None:
                            yield held_error
                            held_error = None
                        emitted = True
                        yield event
                    for kind, frag in think_splitter.flush():
                        if kind == "reasoning":
                            if emit_reasoning:
                                emitted = True
                                yield ModelEvent(type="reasoning_delta", delta=frag)
                        else:
                            emitted = True
                            yield ModelEvent(type="delta", delta=frag)
                if held_error is not None:
                    yield held_error
                call_scope.finish()
                return
            except (GeneratorExit, asyncio.CancelledError):
                call_scope.finish(status="cancelled")
                raise
            except (InterventionRequired, HITLConfigurationError, BudgetExceededError):
                raise
            except Exception as exc:
                call_scope.finish(status="error")
                error = self._provider_error(exc, "stream", request)
                if emitted or not error.retryable or attempt > retries:
                    if held_error is not None:
                        yield held_error
                    if error is exc:
                        raise
                    raise error from exc
                delay = _retry_backoff_seconds(attempt, error)
                self._record_retry(
                    attempt, error, operation="stream", backoff_seconds=delay
                )
                await _async_sleep(delay)
            finally:
                if not call_scope.finished:
                    call_scope.finish(status="error")
            attempt += 1

    def _max_provider_retries(self) -> int:
        return max_provider_retries(self.config)

    @staticmethod
    def _scoped_stream_events(
        events: Iterator[ModelEvent], scope: ProviderCallScope
    ) -> Iterator[ModelEvent]:
        """Activate request metering for each pull without leaking caller context."""
        try:
            while True:
                with scope.activate():
                    try:
                        event = next(events)
                    except StopIteration:
                        return
                yield event
        finally:
            close = getattr(events, "close", None)
            if callable(close):
                with scope.activate():
                    close()

    @staticmethod
    async def _scoped_astream_events(
        events: AsyncIterator[ModelEvent], scope: ProviderCallScope
    ) -> AsyncIterator[ModelEvent]:
        """Async equivalent of per-pull request metering."""
        try:
            while True:
                with scope.activate():
                    try:
                        event = await events.__anext__()
                    except StopAsyncIteration:
                        return
                yield event
        finally:
            close = getattr(events, "aclose", None)
            if callable(close):
                with scope.activate():
                    await close()

    def _provider_error(
        self,
        exc: Exception,
        operation: str,
        request: ModelRequest,
    ) -> ProviderError:
        """Return the typed ``ProviderError`` for an exception from a provider.

        Adapters may expose ``map_provider_error(exc)`` to translate their SDK
        exceptions; anything still unmapped is classified generically, and an
        unrecognised exception becomes a non-retryable ``ProviderError``.
        """
        error: Optional[ProviderError] = exc if isinstance(exc, ProviderError) else None
        mapper = self._get_concrete_provider_method("map_provider_error")
        if error is None and mapper is not None:
            try:
                mapped = mapper(exc)
            except Exception as mapping_error:
                logger.warning("Provider error mapping failed: %s", mapping_error)
                mapped = None
            if isinstance(mapped, ProviderError):
                error = mapped
        if error is None:
            error = map_provider_exception(exc)
        return fill_provider_error_fields(
            error,
            provider=self.provider_name,
            model=request.model,
            operation=operation,
        )

    async def _invoke_provider_async(
        self,
        request: ModelRequest,
        *,
        tools: Optional[List[Dict[str, Any]]],
    ) -> Any:
        concrete_ainvoke = self._get_concrete_provider_method("ainvoke")
        if concrete_ainvoke is not None:
            try:
                response = concrete_ainvoke(request, tools=tools)
            except TypeError:
                response = concrete_ainvoke(request)
            if inspect.isawaitable(response):
                response = await response
            return response

        loop = asyncio.get_running_loop()
        context = copy_context()
        provider_call = partial(self._invoke_provider, request, tools=tools)
        return await loop.run_in_executor(None, context.run, provider_call)

    def _can_run_tools_in_parallel(
        self,
        round_calls: List[ToolCall],
        tools: List[Dict[str, Any]],
    ) -> bool:
        """Return True iff every call in ``round_calls`` is concurrency-safe."""
        if len(round_calls) <= 1:
            return False
        tool_map: Dict[str, Dict[str, Any]] = {}
        for tool_def in tools:
            func = tool_def.get("function")
            name = str(
                tool_def.get("name")
                or (getattr(func, "__name__", "") if callable(func) else "")
            )
            if name:
                tool_map[name] = tool_def
        for call in round_calls:
            defn = tool_map.get(call.name)
            if not defn:
                return False
            if not defn.get("parallel_safe", False):
                return False
            if defn.get("requires_approval", False):
                return False
        return True

    def _execute_round_tools_sync(
        self,
        request: ModelRequest,
        current: ModelResponse,
        round_calls: List[ToolCall],
        *,
        tools: List[Dict[str, Any]],
        round_index: int,
        all_calls: List[ToolCall],
        all_results: List[ToolResult],
    ) -> List[ToolResult]:
        if self._can_run_tools_in_parallel(round_calls, tools):
            from concurrent.futures import ThreadPoolExecutor

            def _run_one(index: int, call: ToolCall) -> ToolResult:
                return self._execute_runtime_tool_call(
                    request,
                    call,
                    tools=tools,
                    round_index=round_index,
                    previous_results=all_results,
                    continuation_state=self._runtime_continuation_state(
                        request,
                        current,
                        round_index=round_index,
                        round_calls=round_calls,
                        current_index=index,
                        round_results=[],
                        all_calls=all_calls,
                        all_results=all_results,
                    ),
                )

            with ThreadPoolExecutor(max_workers=min(len(round_calls), 8)) as pool:
                futures = [
                    pool.submit(copy_context().run, _run_one, idx, tc)
                    for idx, tc in enumerate(round_calls)
                ]
                return [fut.result() for fut in futures]

        round_results: List[ToolResult] = []
        for current_index, tool_call in enumerate(round_calls):
            continuation_state = self._runtime_continuation_state(
                request,
                current,
                round_index=round_index,
                round_calls=round_calls,
                current_index=current_index,
                round_results=round_results,
                all_calls=all_calls,
                all_results=all_results,
            )
            round_results.append(
                self._execute_runtime_tool_call(
                    request,
                    tool_call,
                    tools=tools,
                    round_index=round_index,
                    previous_results=all_results + round_results,
                    continuation_state=continuation_state,
                )
            )
        return round_results

    async def _execute_round_tools_async(
        self,
        request: ModelRequest,
        current: ModelResponse,
        round_calls: List[ToolCall],
        *,
        tools: List[Dict[str, Any]],
        round_index: int,
        all_calls: List[ToolCall],
        all_results: List[ToolResult],
    ) -> List[ToolResult]:
        if self._can_run_tools_in_parallel(round_calls, tools):
            coros = [
                self._execute_runtime_tool_call_async(
                    request,
                    tc,
                    tools=tools,
                    round_index=round_index,
                    previous_results=all_results,
                    continuation_state=self._runtime_continuation_state(
                        request,
                        current,
                        round_index=round_index,
                        round_calls=round_calls,
                        current_index=idx,
                        round_results=[],
                        all_calls=all_calls,
                        all_results=all_results,
                    ),
                )
                for idx, tc in enumerate(round_calls)
            ]
            return list(await asyncio.gather(*coros))

        round_results: List[ToolResult] = []
        for current_index, tool_call in enumerate(round_calls):
            continuation_state = self._runtime_continuation_state(
                request,
                current,
                round_index=round_index,
                round_calls=round_calls,
                current_index=current_index,
                round_results=round_results,
                all_calls=all_calls,
                all_results=all_results,
            )
            round_results.append(
                await self._execute_runtime_tool_call_async(
                    request,
                    tool_call,
                    tools=tools,
                    round_index=round_index,
                    previous_results=all_results + round_results,
                    continuation_state=continuation_state,
                )
            )
        return round_results

    def _supports_native_tool_streaming(self, request: ModelRequest) -> bool:
        """Return True when this provider supports native per-round streaming."""
        if (
            self._provider_declares_capabilities()
            and not self.capabilities.native_streaming
        ):
            return False
        return bool(self.resolve_capabilities(request).native_streaming)

    @staticmethod
    def _round_end_event(
        round_index: int,
        round_calls: List[ToolCall],
        finish_reason: Optional[str],
    ) -> ModelEvent:
        metadata: Dict[str, Any] = {
            "round_index": round_index,
            "has_tool_calls": bool(round_calls),
            "tool_call_count": len(round_calls),
        }
        if finish_reason is not None:
            metadata["finish_reason"] = finish_reason
        return ModelEvent(type="round_end", metadata=metadata)

    @staticmethod
    def _tool_result_event(
        result: ToolResult,
        *,
        round_index: int,
        duration_ms: float,
    ) -> ModelEvent:
        return ModelEvent(
            type="tool_result",
            tool_result=result,
            metadata={
                "round_index": round_index,
                "tool_call_id": result.tool_call_id,
                "name": result.name,
                "ok": not result.is_error,
                "is_error": result.is_error,
                "duration_ms": round(max(0.0, duration_ms), 3),
                "summary": summarize_tool_result(result.content),
            },
        )

    @staticmethod
    def _append_tool_round_messages(
        round_request: ModelRequest,
        current: ModelResponse,
        round_calls: List[ToolCall],
        round_results: List[ToolResult],
    ) -> ModelRequest:
        """Append assistant tool_calls and tool result messages for next round."""
        assistant_tool_calls = [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.name,
                    "arguments": json.dumps(tc.arguments),
                },
            }
            for tc in round_calls
        ]
        next_messages = list(round_request.messages)
        next_messages.append(
            ModelMessage.model_validate(
                {
                    "role": "assistant",
                    "content": current.content or None,
                    "tool_calls": assistant_tool_calls,
                }
            )
        )
        for tr in round_results:
            next_messages.append(
                ModelMessage(
                    role="tool",
                    tool_call_id=tr.tool_call_id,
                    name=tr.name,
                    content=tr.content,
                )
            )
        return round_request.model_copy(update={"messages": next_messages})

    def _execute_round_tools_sync_timed(
        self,
        request: ModelRequest,
        current: ModelResponse,
        round_calls: List[ToolCall],
        *,
        tools: List[Dict[str, Any]],
        round_index: int,
        all_calls: List[ToolCall],
        all_results: List[ToolResult],
    ) -> List[Tuple[ToolResult, float]]:
        from concurrent.futures import ThreadPoolExecutor

        def _run_one(index: int, call: ToolCall) -> Tuple[ToolResult, float]:
            t0 = time.perf_counter()
            res = self._execute_runtime_tool_call(
                request,
                call,
                tools=tools,
                round_index=round_index,
                previous_results=all_results,
                continuation_state=self._runtime_continuation_state(
                    request,
                    current,
                    round_index=round_index,
                    round_calls=round_calls,
                    current_index=index,
                    round_results=[],
                    all_calls=all_calls,
                    all_results=all_results,
                ),
            )
            return res, (time.perf_counter() - t0) * 1000.0

        with ThreadPoolExecutor(max_workers=min(len(round_calls), 8)) as pool:
            futures = [
                pool.submit(copy_context().run, _run_one, idx, tc)
                for idx, tc in enumerate(round_calls)
            ]
            return [fut.result() for fut in futures]

    async def _execute_round_tools_async_timed(
        self,
        request: ModelRequest,
        current: ModelResponse,
        round_calls: List[ToolCall],
        *,
        tools: List[Dict[str, Any]],
        round_index: int,
        all_calls: List[ToolCall],
        all_results: List[ToolResult],
    ) -> List[Tuple[ToolResult, float]]:
        async def _run_one(index: int, call: ToolCall) -> Tuple[ToolResult, float]:
            t0 = time.perf_counter()
            res = await self._execute_runtime_tool_call_async(
                request,
                call,
                tools=tools,
                round_index=round_index,
                previous_results=all_results,
                continuation_state=self._runtime_continuation_state(
                    request,
                    current,
                    round_index=round_index,
                    round_calls=round_calls,
                    current_index=index,
                    round_results=[],
                    all_calls=all_calls,
                    all_results=all_results,
                ),
            )
            return res, (time.perf_counter() - t0) * 1000.0

        return list(
            await asyncio.gather(
                *(_run_one(idx, tc) for idx, tc in enumerate(round_calls))
            )
        )

    def _stream_tool_round(
        self,
        round_request: ModelRequest,
        *,
        operation: str,
        round_index: int,
        open_stream: Callable[[], Iterator[ModelEvent]],
        outcome: Dict[str, Any],
    ) -> Iterator[ModelEvent]:
        """Stream one tool-loop round, retrying only before any delta is yielded."""
        self._enforce_budgets(round_request)
        retries = self._max_provider_retries()
        emit_reasoning = bool(round_request.stream_options.get("reasoning", True))
        attempt = 1
        while True:
            emitted_delta = False
            held_error: Optional[ModelEvent] = None
            content_parts: List[str] = []
            reasoning_parts: List[str] = []
            saw_native_reasoning = False
            think_splitter = ThinkTagSplitter()
            assembler = ToolCallDeltaAssembler()
            emitted_tool_calls: List[ToolCall] = []
            round_usage: Optional[Usage] = None
            round_response: Optional[ModelResponse] = None
            scope_round_index = None if round_index == 0 else round_index - 1
            call_scope = ProviderCallScope(
                self, operation, round_request, attempt, scope_round_index
            )
            try:
                with self._provider_span(
                    round_request, operation, round_index=round_index
                ):
                    events = open_stream()
                    for event in self._scoped_stream_events(events, call_scope):
                        if (
                            not emitted_delta
                            and held_error is None
                            and event.type == "error"
                        ):
                            held_error = event
                            continue
                        if event.usage is not None:
                            round_usage = event.usage
                            call_scope.usage = event.usage
                        if event.type == "reasoning_delta":
                            if event.delta:
                                saw_native_reasoning = True
                                reasoning_parts.append(event.delta)
                                if emit_reasoning:
                                    if held_error is not None:
                                        yield held_error
                                        held_error = None
                                    emitted_delta = True
                                    yield ModelEvent(
                                        type="reasoning_delta",
                                        delta=event.delta,
                                        metadata={
                                            **event.metadata,
                                            "round_index": round_index,
                                        },
                                    )
                        elif event.type == "delta":
                            if event.delta:
                                if not saw_native_reasoning:
                                    for kind, frag in think_splitter.feed(event.delta):
                                        if kind == "reasoning":
                                            reasoning_parts.append(frag)
                                            if emit_reasoning:
                                                if held_error is not None:
                                                    yield held_error
                                                    held_error = None
                                                emitted_delta = True
                                                yield ModelEvent(
                                                    type="reasoning_delta",
                                                    delta=frag,
                                                    metadata={
                                                        **event.metadata,
                                                        "round_index": round_index,
                                                    },
                                                )
                                        else:
                                            content_parts.append(frag)
                                            if held_error is not None:
                                                yield held_error
                                                held_error = None
                                            emitted_delta = True
                                            yield ModelEvent(
                                                type="delta",
                                                delta=frag,
                                                metadata={
                                                    **event.metadata,
                                                    "round_index": round_index,
                                                },
                                            )
                                else:
                                    content_parts.append(event.delta)
                                    if held_error is not None:
                                        yield held_error
                                        held_error = None
                                    emitted_delta = True
                                    yield ModelEvent(
                                        type="delta",
                                        delta=event.delta,
                                        metadata={
                                            **event.metadata,
                                            "round_index": round_index,
                                        },
                                    )
                        elif event.type == "tool_call_delta":
                            assembler.feed(event.metadata.get("delta"))
                        elif event.type == "tool_call" and event.tool_call is not None:
                            emitted_tool_calls.append(event.tool_call)
                        elif event.type == "usage":
                            continue
                        elif event.type == "final":
                            round_response = event.response
                        elif event.type == "error":
                            yield event

                    for kind, frag in think_splitter.flush():
                        if kind == "reasoning":
                            reasoning_parts.append(frag)
                            if emit_reasoning:
                                if held_error is not None:
                                    yield held_error
                                    held_error = None
                                emitted_delta = True
                                yield ModelEvent(
                                    type="reasoning_delta",
                                    delta=frag,
                                    metadata={"round_index": round_index},
                                )
                        else:
                            content_parts.append(frag)
                            if held_error is not None:
                                yield held_error
                                held_error = None
                            emitted_delta = True
                            yield ModelEvent(
                                type="delta",
                                delta=frag,
                                metadata={"round_index": round_index},
                            )

                    if held_error is not None:
                        yield held_error
                        held_error = None

                    content_text = "".join(content_parts)
                    reasoning_text = "".join(reasoning_parts) or None
                    if round_response is None:
                        round_response = ModelResponse(
                            content=content_text,
                            reasoning=reasoning_text,
                            provider=self.provider_name,
                            model=round_request.model,
                            usage=round_usage,
                        )
                    else:
                        round_response = round_response.model_copy()
                        if think_splitter.saw_think:
                            round_response.content = content_text
                        elif not round_response.content and content_text:
                            round_response.content = content_text
                        if reasoning_text is not None and not round_response.reasoning:
                            round_response.reasoning = reasoning_text
                        if round_response.usage is None and round_usage is not None:
                            round_response.usage = round_usage
                    if not round_response.tool_calls:
                        if assembler.has_calls():
                            round_response.tool_calls = assembler.to_tool_calls()
                        elif emitted_tool_calls:
                            round_response.tool_calls = list(emitted_tool_calls)
                    if not round_response.provider:
                        round_response.provider = self.provider_name
                    if not round_response.model:
                        round_response.model = round_request.model
                    call_scope.finish(round_response)
                outcome["response"] = round_response
                outcome["usage"] = round_response.usage or round_usage
                return
            except (GeneratorExit, asyncio.CancelledError):
                call_scope.finish(status="cancelled")
                raise
            except (InterventionRequired, HITLConfigurationError, BudgetExceededError):
                raise
            except Exception as exc:
                call_scope.finish(status="error")
                error = self._provider_error(exc, operation, round_request)
                if emitted_delta or not error.retryable or attempt > retries:
                    if held_error is not None:
                        yield held_error
                    if error is exc:
                        raise
                    raise error from exc
                delay = _retry_backoff_seconds(attempt, error)
                self._record_retry(
                    attempt, error, operation=operation, backoff_seconds=delay
                )
                _sleep(delay)
            finally:
                if not call_scope.finished:
                    call_scope.finish(status="error")
            attempt += 1

    async def _astream_tool_round(
        self,
        round_request: ModelRequest,
        *,
        operation: str,
        round_index: int,
        open_stream: Callable[[], AsyncIterator[ModelEvent]],
        outcome: Dict[str, Any],
    ) -> AsyncIterator[ModelEvent]:
        """Async ``_stream_tool_round``."""
        self._enforce_budgets(round_request)
        retries = self._max_provider_retries()
        emit_reasoning = bool(round_request.stream_options.get("reasoning", True))
        attempt = 1
        while True:
            emitted_delta = False
            held_error: Optional[ModelEvent] = None
            content_parts: List[str] = []
            reasoning_parts: List[str] = []
            saw_native_reasoning = False
            think_splitter = ThinkTagSplitter()
            assembler = ToolCallDeltaAssembler()
            emitted_tool_calls: List[ToolCall] = []
            round_usage: Optional[Usage] = None
            round_response: Optional[ModelResponse] = None
            scope_round_index = None if round_index == 0 else round_index - 1
            call_scope = ProviderCallScope(
                self, operation, round_request, attempt, scope_round_index
            )
            try:
                with self._provider_span(
                    round_request, operation, round_index=round_index
                ):
                    events = open_stream()
                    async for event in self._scoped_astream_events(events, call_scope):
                        if (
                            not emitted_delta
                            and held_error is None
                            and event.type == "error"
                        ):
                            held_error = event
                            continue
                        if event.usage is not None:
                            round_usage = event.usage
                            call_scope.usage = event.usage
                        if event.type == "reasoning_delta":
                            if event.delta:
                                saw_native_reasoning = True
                                reasoning_parts.append(event.delta)
                                if emit_reasoning:
                                    if held_error is not None:
                                        yield held_error
                                        held_error = None
                                    emitted_delta = True
                                    yield ModelEvent(
                                        type="reasoning_delta",
                                        delta=event.delta,
                                        metadata={
                                            **event.metadata,
                                            "round_index": round_index,
                                        },
                                    )
                        elif event.type == "delta":
                            if event.delta:
                                if not saw_native_reasoning:
                                    for kind, frag in think_splitter.feed(event.delta):
                                        if kind == "reasoning":
                                            reasoning_parts.append(frag)
                                            if emit_reasoning:
                                                if held_error is not None:
                                                    yield held_error
                                                    held_error = None
                                                emitted_delta = True
                                                yield ModelEvent(
                                                    type="reasoning_delta",
                                                    delta=frag,
                                                    metadata={
                                                        **event.metadata,
                                                        "round_index": round_index,
                                                    },
                                                )
                                        else:
                                            content_parts.append(frag)
                                            if held_error is not None:
                                                yield held_error
                                                held_error = None
                                            emitted_delta = True
                                            yield ModelEvent(
                                                type="delta",
                                                delta=frag,
                                                metadata={
                                                    **event.metadata,
                                                    "round_index": round_index,
                                                },
                                            )
                                else:
                                    content_parts.append(event.delta)
                                    if held_error is not None:
                                        yield held_error
                                        held_error = None
                                    emitted_delta = True
                                    yield ModelEvent(
                                        type="delta",
                                        delta=event.delta,
                                        metadata={
                                            **event.metadata,
                                            "round_index": round_index,
                                        },
                                    )
                        elif event.type == "tool_call_delta":
                            assembler.feed(event.metadata.get("delta"))
                        elif event.type == "tool_call" and event.tool_call is not None:
                            emitted_tool_calls.append(event.tool_call)
                        elif event.type == "usage":
                            continue
                        elif event.type == "final":
                            round_response = event.response
                        elif event.type == "error":
                            yield event

                    for kind, frag in think_splitter.flush():
                        if kind == "reasoning":
                            reasoning_parts.append(frag)
                            if emit_reasoning:
                                if held_error is not None:
                                    yield held_error
                                    held_error = None
                                emitted_delta = True
                                yield ModelEvent(
                                    type="reasoning_delta",
                                    delta=frag,
                                    metadata={"round_index": round_index},
                                )
                        else:
                            content_parts.append(frag)
                            if held_error is not None:
                                yield held_error
                                held_error = None
                            emitted_delta = True
                            yield ModelEvent(
                                type="delta",
                                delta=frag,
                                metadata={"round_index": round_index},
                            )

                    if held_error is not None:
                        yield held_error
                        held_error = None

                    content_text = "".join(content_parts)
                    reasoning_text = "".join(reasoning_parts) or None
                    if round_response is None:
                        round_response = ModelResponse(
                            content=content_text,
                            reasoning=reasoning_text,
                            provider=self.provider_name,
                            model=round_request.model,
                            usage=round_usage,
                        )
                    else:
                        round_response = round_response.model_copy()
                        if think_splitter.saw_think:
                            round_response.content = content_text
                        elif not round_response.content and content_text:
                            round_response.content = content_text
                        if reasoning_text is not None and not round_response.reasoning:
                            round_response.reasoning = reasoning_text
                        if round_response.usage is None and round_usage is not None:
                            round_response.usage = round_usage
                    if not round_response.tool_calls:
                        if assembler.has_calls():
                            round_response.tool_calls = assembler.to_tool_calls()
                        elif emitted_tool_calls:
                            round_response.tool_calls = list(emitted_tool_calls)
                    if not round_response.provider:
                        round_response.provider = self.provider_name
                    if not round_response.model:
                        round_response.model = round_request.model
                    call_scope.finish(round_response)
                outcome["response"] = round_response
                outcome["usage"] = round_response.usage or round_usage
                return
            except (GeneratorExit, asyncio.CancelledError):
                call_scope.finish(status="cancelled")
                raise
            except (InterventionRequired, HITLConfigurationError, BudgetExceededError):
                raise
            except Exception as exc:
                call_scope.finish(status="error")
                error = self._provider_error(exc, operation, round_request)
                if emitted_delta or not error.retryable or attempt > retries:
                    if held_error is not None:
                        yield held_error
                    if error is exc:
                        raise
                    raise error from exc
                delay = _retry_backoff_seconds(attempt, error)
                self._record_retry(
                    attempt, error, operation=operation, backoff_seconds=delay
                )
                await _async_sleep(delay)
            finally:
                if not call_scope.finished:
                    call_scope.finish(status="error")
            attempt += 1

    def _stream_with_tools(
        self,
        request: ModelRequest,
        *,
        tools: List[Dict[str, Any]],
        checkpoint_hook: Optional[Any] = None,
        run_id: Optional[str] = None,
    ) -> Iterator[ModelEvent]:
        """Run a sync tool loop emitting live events as each round and tool runs."""
        provider_stream = self._get_concrete_provider_method("stream")
        if (
            self._supports_native_tool_streaming(request)
            and provider_stream is not None
        ):
            yield from self._stream_with_tools_native(
                request,
                provider_stream=provider_stream,
                tools=tools,
                checkpoint_hook=checkpoint_hook,
                run_id=run_id,
            )
            return
        yield from self._stream_with_tools_fallback(
            request,
            tools=tools,
            checkpoint_hook=checkpoint_hook,
            run_id=run_id,
        )

    def _stream_with_tools_native(
        self,
        request: ModelRequest,
        *,
        provider_stream: Callable[..., Iterator[ModelEvent]],
        tools: List[Dict[str, Any]],
        checkpoint_hook: Optional[Any] = None,
        run_id: Optional[str] = None,
    ) -> Iterator[ModelEvent]:
        """Stream each tool-loop round natively from the provider."""
        stream_cont = self._get_concrete_provider_method(
            "stream_continue_with_tool_results"
        )
        effective_run_id = (
            run_id
            or str((request.hitl_context or {}).get("run_id") or "")
            or str(uuid.uuid4())
        )
        round_limit = self._tool_round_limit(request)
        all_calls: List[ToolCall] = []
        all_results: List[ToolResult] = []
        round_usages: List[Optional[Usage]] = []
        round_request = request

        def _open_initial() -> Iterator[ModelEvent]:
            try:
                return provider_stream(round_request, tools=tools)
            except TypeError:
                return provider_stream(round_request)

        open_stream: Callable[[], Iterator[ModelEvent]] = _open_initial

        for round_index in range(0, round_limit + 1):
            yield ModelEvent(type="round_start", metadata={"round_index": round_index})
            operation = "stream" if round_index == 0 else "continue"
            outcome: Dict[str, Any] = {}
            yield from self._stream_tool_round(
                round_request,
                operation=operation,
                round_index=round_index,
                open_stream=open_stream,
                outcome=outcome,
            )
            current: ModelResponse = outcome["response"]
            round_usage: Optional[Usage] = outcome.get("usage")
            if round_usage is not None:
                round_usages.append(round_usage)
                yield ModelEvent(
                    type="usage",
                    usage=round_usage,
                    metadata={"round_index": round_index},
                )
            round_calls = list(current.tool_calls)
            yield self._round_end_event(round_index, round_calls, current.finish_reason)

            if not round_calls:
                if all_calls:
                    current.tool_calls = all_calls
                    current.metadata = dict(current.metadata)
                    current.metadata["tool_results"] = [
                        result.model_dump(exclude_none=True) for result in all_results
                    ]
                total_usage = sum_usage(round_usages)
                if total_usage is not None:
                    current.usage = total_usage
                current = self._complete_response(current, request)
                self._emit_run_checkpoint(
                    checkpoint_hook,
                    run_id=effective_run_id,
                    stage="completed",
                    request=request,
                    current=current,
                    round_index=round_index,
                    round_calls=[],
                    round_results=[],
                    all_calls=all_calls,
                    all_results=all_results,
                )
                yield ModelEvent(type="final", response=current, usage=current.usage)
                return

            if round_index >= round_limit:
                self._record_limit_reached("tool_rounds", round_limit)
                raise ToolRoundLimitError(
                    f"Provider exceeded maximum tool rounds ({round_limit})",
                    limit=round_limit,
                    provider=self.provider_name,
                    model=request.model,
                )

            all_calls.extend(round_calls)
            if self._can_run_tools_in_parallel(round_calls, tools):
                for tc in round_calls:
                    yield ModelEvent(
                        type="tool_call",
                        tool_call=tc,
                        metadata={"round_index": round_index},
                    )
                timed_results = self._execute_round_tools_sync_timed(
                    request,
                    current,
                    round_calls,
                    tools=tools,
                    round_index=round_index,
                    all_calls=all_calls,
                    all_results=all_results,
                )
                round_results = [tr for tr, _ in timed_results]
                for tr, duration_ms in timed_results:
                    yield self._tool_result_event(
                        tr, round_index=round_index, duration_ms=duration_ms
                    )
            else:
                round_results = []
                for current_index, tool_call in enumerate(round_calls):
                    yield ModelEvent(
                        type="tool_call",
                        tool_call=tool_call,
                        metadata={"round_index": round_index},
                    )
                    continuation_state = self._runtime_continuation_state(
                        request,
                        current,
                        round_index=round_index,
                        round_calls=round_calls,
                        current_index=current_index,
                        round_results=round_results,
                        all_calls=all_calls,
                        all_results=all_results,
                    )
                    t0 = time.perf_counter()
                    tr = self._execute_runtime_tool_call(
                        request,
                        tool_call,
                        tools=tools,
                        round_index=round_index,
                        previous_results=all_results + round_results,
                        continuation_state=continuation_state,
                    )
                    duration_ms = (time.perf_counter() - t0) * 1000.0
                    round_results.append(tr)
                    yield self._tool_result_event(
                        tr, round_index=round_index, duration_ms=duration_ms
                    )
            all_results.extend(round_results)
            self._emit_run_checkpoint(
                checkpoint_hook,
                run_id=effective_run_id,
                stage="after_tools",
                request=request,
                current=current,
                round_index=round_index,
                round_calls=round_calls,
                round_results=round_results,
                all_calls=all_calls,
                all_results=all_results,
            )

            if stream_cont is not None:
                prev_response = current
                prev_results = list(round_results)

                def _open_continued(
                    _cont: Any = stream_cont,
                    _resp: ModelResponse = prev_response,
                    _res: List[ToolResult] = prev_results,
                ) -> Iterator[ModelEvent]:
                    return cast(Iterator[ModelEvent], _cont(request, _resp, _res))

                open_stream = _open_continued
            else:
                round_request = self._append_tool_round_messages(
                    round_request, current, round_calls, round_results
                )
                next_req = round_request

                def _open_next_request(
                    _req: ModelRequest = next_req,
                ) -> Iterator[ModelEvent]:
                    try:
                        return provider_stream(_req, tools=tools)
                    except TypeError:
                        return provider_stream(_req)

                open_stream = _open_next_request

    def _stream_with_tools_fallback(
        self,
        request: ModelRequest,
        *,
        tools: List[Dict[str, Any]],
        checkpoint_hook: Optional[Any] = None,
        run_id: Optional[str] = None,
    ) -> Iterator[ModelEvent]:
        """Fallback per-round sync tool loop for non-native streaming providers."""
        emit_reasoning = bool(request.stream_options.get("reasoning", True))
        effective_run_id = (
            run_id
            or str((request.hitl_context or {}).get("run_id") or "")
            or str(uuid.uuid4())
        )
        round_usages: List[Optional[Usage]] = []
        yield ModelEvent(type="round_start", metadata={"round_index": 0})
        raw_response = self._call_provider(
            "invoke",
            request,
            self._invoke_provider,
            request,
            tools=tools,
        )
        current = (
            self._complete_response(raw_response, request)
            if isinstance(raw_response, ModelResponse)
            else self._complete_response(
                ModelResponse(content=str(raw_response or ""), raw=raw_response),
                request,
            )
        )
        if current.reasoning and emit_reasoning:
            yield ModelEvent(
                type="reasoning_delta",
                delta=current.reasoning,
                metadata={"round_index": 0},
            )
        if current.content:
            yield ModelEvent(
                type="delta", delta=current.content, metadata={"round_index": 0}
            )
        if current.usage is not None:
            round_usages.append(current.usage)
            yield ModelEvent(
                type="usage", usage=current.usage, metadata={"round_index": 0}
            )
        yield self._round_end_event(0, list(current.tool_calls), current.finish_reason)

        continuation = self._get_concrete_provider_method("continue_with_tool_results")
        all_calls: List[ToolCall] = []
        all_results: List[ToolResult] = []
        last_round = 0
        if continuation is not None and current.tool_calls:
            round_limit = self._tool_round_limit(request)
            for round_index in range(0, round_limit):
                if not current.tool_calls:
                    break
                round_calls = list(current.tool_calls)
                all_calls.extend(round_calls)
                if self._can_run_tools_in_parallel(round_calls, tools):
                    for tc in round_calls:
                        yield ModelEvent(
                            type="tool_call",
                            tool_call=tc,
                            metadata={"round_index": round_index},
                        )
                    timed_results = self._execute_round_tools_sync_timed(
                        request,
                        current,
                        round_calls,
                        tools=tools,
                        round_index=round_index,
                        all_calls=all_calls,
                        all_results=all_results,
                    )
                    round_results = [tr for tr, _ in timed_results]
                    for tr, duration_ms in timed_results:
                        yield self._tool_result_event(
                            tr, round_index=round_index, duration_ms=duration_ms
                        )
                else:
                    round_results = []
                    for current_index, tool_call in enumerate(round_calls):
                        yield ModelEvent(
                            type="tool_call",
                            tool_call=tool_call,
                            metadata={"round_index": round_index},
                        )
                        continuation_state = self._runtime_continuation_state(
                            request,
                            current,
                            round_index=round_index,
                            round_calls=round_calls,
                            current_index=current_index,
                            round_results=round_results,
                            all_calls=all_calls,
                            all_results=all_results,
                        )
                        t0 = time.perf_counter()
                        tr = self._execute_runtime_tool_call(
                            request,
                            tool_call,
                            tools=tools,
                            round_index=round_index,
                            previous_results=all_results + round_results,
                            continuation_state=continuation_state,
                        )
                        duration_ms = (time.perf_counter() - t0) * 1000.0
                        round_results.append(tr)
                        yield self._tool_result_event(
                            tr, round_index=round_index, duration_ms=duration_ms
                        )
                all_results.extend(round_results)
                self._emit_run_checkpoint(
                    checkpoint_hook,
                    run_id=effective_run_id,
                    stage="after_tools",
                    request=request,
                    current=current,
                    round_index=round_index,
                    round_calls=round_calls,
                    round_results=round_results,
                    all_calls=all_calls,
                    all_results=all_results,
                )
                last_round = round_index + 1
                yield ModelEvent(
                    type="round_start", metadata={"round_index": last_round}
                )
                continued = self._call_provider(
                    "continue",
                    request,
                    continuation,
                    request,
                    current,
                    round_results,
                    _round_index=round_index,
                )
                current = (
                    self._complete_response(continued, request)
                    if isinstance(continued, ModelResponse)
                    else self._complete_response(
                        ModelResponse(content=str(continued or ""), raw=continued),
                        request,
                    )
                )
                if current.reasoning and emit_reasoning:
                    yield ModelEvent(
                        type="reasoning_delta",
                        delta=current.reasoning,
                        metadata={"round_index": last_round},
                    )
                if current.content:
                    yield ModelEvent(
                        type="delta",
                        delta=current.content,
                        metadata={"round_index": last_round},
                    )
                if current.usage is not None:
                    round_usages.append(current.usage)
                    yield ModelEvent(
                        type="usage",
                        usage=current.usage,
                        metadata={"round_index": last_round},
                    )
                yield self._round_end_event(
                    last_round, list(current.tool_calls), current.finish_reason
                )
            else:
                if current.tool_calls:
                    self._record_limit_reached("tool_rounds", round_limit)
                    raise ToolRoundLimitError(
                        f"Provider exceeded maximum tool rounds ({round_limit})",
                        limit=round_limit,
                        provider=self.provider_name,
                        model=request.model,
                    )

        if all_calls:
            current.tool_calls = all_calls
            current.metadata = dict(current.metadata)
            current.metadata["tool_results"] = [
                result.model_dump(exclude_none=True) for result in all_results
            ]
        total_usage = sum_usage(round_usages)
        if total_usage is not None:
            current.usage = total_usage
        self._emit_run_checkpoint(
            checkpoint_hook,
            run_id=effective_run_id,
            stage="completed",
            request=request,
            current=current,
            round_index=last_round,
            round_calls=[],
            round_results=[],
            all_calls=all_calls,
            all_results=all_results,
        )
        yield ModelEvent(type="final", response=current, usage=current.usage)

    async def _astream_with_tools(
        self,
        request: ModelRequest,
        *,
        tools: List[Dict[str, Any]],
        checkpoint_hook: Optional[Any] = None,
        run_id: Optional[str] = None,
    ) -> AsyncIterator[ModelEvent]:
        """Run an async tool loop emitting live events as each round and tool runs."""
        provider_astream = self._get_concrete_provider_method("astream")
        if (
            self._supports_native_tool_streaming(request)
            and provider_astream is not None
        ):
            async for event in self._astream_with_tools_native(
                request,
                provider_astream=provider_astream,
                tools=tools,
                checkpoint_hook=checkpoint_hook,
                run_id=run_id,
            ):
                yield event
            return
        async for event in self._astream_with_tools_fallback(
            request,
            tools=tools,
            checkpoint_hook=checkpoint_hook,
            run_id=run_id,
        ):
            yield event

    async def _astream_with_tools_native(
        self,
        request: ModelRequest,
        *,
        provider_astream: Callable[..., AsyncIterator[ModelEvent]],
        tools: List[Dict[str, Any]],
        checkpoint_hook: Optional[Any] = None,
        run_id: Optional[str] = None,
    ) -> AsyncIterator[ModelEvent]:
        """Stream each async tool-loop round natively from the provider."""
        astream_cont = self._get_concrete_provider_method(
            "astream_continue_with_tool_results"
        )
        effective_run_id = (
            run_id
            or str((request.hitl_context or {}).get("run_id") or "")
            or str(uuid.uuid4())
        )
        round_limit = self._tool_round_limit(request)
        all_calls: List[ToolCall] = []
        all_results: List[ToolResult] = []
        round_usages: List[Optional[Usage]] = []
        round_request = request

        def _open_initial() -> AsyncIterator[ModelEvent]:
            try:
                return provider_astream(round_request, tools=tools)
            except TypeError:
                return provider_astream(round_request)

        open_stream: Callable[[], AsyncIterator[ModelEvent]] = _open_initial

        for round_index in range(0, round_limit + 1):
            yield ModelEvent(type="round_start", metadata={"round_index": round_index})
            operation = "stream" if round_index == 0 else "continue"
            outcome: Dict[str, Any] = {}
            async for event in self._astream_tool_round(
                round_request,
                operation=operation,
                round_index=round_index,
                open_stream=open_stream,
                outcome=outcome,
            ):
                yield event
            current: ModelResponse = outcome["response"]
            round_usage: Optional[Usage] = outcome.get("usage")
            if round_usage is not None:
                round_usages.append(round_usage)
                yield ModelEvent(
                    type="usage",
                    usage=round_usage,
                    metadata={"round_index": round_index},
                )
            round_calls = list(current.tool_calls)
            yield self._round_end_event(round_index, round_calls, current.finish_reason)

            if not round_calls:
                if all_calls:
                    current.tool_calls = all_calls
                    current.metadata = dict(current.metadata)
                    current.metadata["tool_results"] = [
                        result.model_dump(exclude_none=True) for result in all_results
                    ]
                total_usage = sum_usage(round_usages)
                if total_usage is not None:
                    current.usage = total_usage
                current = self._complete_response(current, request)
                self._emit_run_checkpoint(
                    checkpoint_hook,
                    run_id=effective_run_id,
                    stage="completed",
                    request=request,
                    current=current,
                    round_index=round_index,
                    round_calls=[],
                    round_results=[],
                    all_calls=all_calls,
                    all_results=all_results,
                )
                yield ModelEvent(type="final", response=current, usage=current.usage)
                return

            if round_index >= round_limit:
                self._record_limit_reached("tool_rounds", round_limit)
                raise ToolRoundLimitError(
                    f"Provider exceeded maximum tool rounds ({round_limit})",
                    limit=round_limit,
                    provider=self.provider_name,
                    model=request.model,
                )

            all_calls.extend(round_calls)
            if self._can_run_tools_in_parallel(round_calls, tools):
                for tc in round_calls:
                    yield ModelEvent(
                        type="tool_call",
                        tool_call=tc,
                        metadata={"round_index": round_index},
                    )
                timed_results = await self._execute_round_tools_async_timed(
                    request,
                    current,
                    round_calls,
                    tools=tools,
                    round_index=round_index,
                    all_calls=all_calls,
                    all_results=all_results,
                )
                round_results = [tr for tr, _ in timed_results]
                for tr, duration_ms in timed_results:
                    yield self._tool_result_event(
                        tr, round_index=round_index, duration_ms=duration_ms
                    )
            else:
                round_results = []
                for current_index, tool_call in enumerate(round_calls):
                    yield ModelEvent(
                        type="tool_call",
                        tool_call=tool_call,
                        metadata={"round_index": round_index},
                    )
                    continuation_state = self._runtime_continuation_state(
                        request,
                        current,
                        round_index=round_index,
                        round_calls=round_calls,
                        current_index=current_index,
                        round_results=round_results,
                        all_calls=all_calls,
                        all_results=all_results,
                    )
                    t0 = time.perf_counter()
                    tr = await self._execute_runtime_tool_call_async(
                        request,
                        tool_call,
                        tools=tools,
                        round_index=round_index,
                        previous_results=all_results + round_results,
                        continuation_state=continuation_state,
                    )
                    duration_ms = (time.perf_counter() - t0) * 1000.0
                    round_results.append(tr)
                    yield self._tool_result_event(
                        tr, round_index=round_index, duration_ms=duration_ms
                    )
            all_results.extend(round_results)
            self._emit_run_checkpoint(
                checkpoint_hook,
                run_id=effective_run_id,
                stage="after_tools",
                request=request,
                current=current,
                round_index=round_index,
                round_calls=round_calls,
                round_results=round_results,
                all_calls=all_calls,
                all_results=all_results,
            )

            if astream_cont is not None:
                prev_response = current
                prev_results = list(round_results)

                def _open_continued(
                    _cont: Any = astream_cont,
                    _resp: ModelResponse = prev_response,
                    _res: List[ToolResult] = prev_results,
                ) -> AsyncIterator[ModelEvent]:
                    return cast(AsyncIterator[ModelEvent], _cont(request, _resp, _res))

                open_stream = _open_continued
            else:
                round_request = self._append_tool_round_messages(
                    round_request, current, round_calls, round_results
                )
                next_req = round_request

                def _open_next_request(
                    _req: ModelRequest = next_req,
                ) -> AsyncIterator[ModelEvent]:
                    try:
                        return provider_astream(_req, tools=tools)
                    except TypeError:
                        return provider_astream(_req)

                open_stream = _open_next_request

    async def _astream_with_tools_fallback(
        self,
        request: ModelRequest,
        *,
        tools: List[Dict[str, Any]],
        checkpoint_hook: Optional[Any] = None,
        run_id: Optional[str] = None,
    ) -> AsyncIterator[ModelEvent]:
        """Fallback per-round async tool loop for non-native streaming providers."""
        emit_reasoning = bool(request.stream_options.get("reasoning", True))
        effective_run_id = (
            run_id
            or str((request.hitl_context or {}).get("run_id") or "")
            or str(uuid.uuid4())
        )
        round_usages: List[Optional[Usage]] = []
        yield ModelEvent(type="round_start", metadata={"round_index": 0})
        raw_response = await self._acall_provider(
            "invoke",
            request,
            self._invoke_provider_async,
            request,
            tools=tools,
        )
        current = (
            self._complete_response(raw_response, request)
            if isinstance(raw_response, ModelResponse)
            else self._complete_response(
                ModelResponse(content=str(raw_response or ""), raw=raw_response),
                request,
            )
        )
        if current.reasoning and emit_reasoning:
            yield ModelEvent(
                type="reasoning_delta",
                delta=current.reasoning,
                metadata={"round_index": 0},
            )
        if current.content:
            yield ModelEvent(
                type="delta", delta=current.content, metadata={"round_index": 0}
            )
        if current.usage is not None:
            round_usages.append(current.usage)
            yield ModelEvent(
                type="usage", usage=current.usage, metadata={"round_index": 0}
            )
        yield self._round_end_event(0, list(current.tool_calls), current.finish_reason)

        continuation = self._get_concrete_provider_method(
            "acontinue_with_tool_results"
        ) or self._get_concrete_provider_method("continue_with_tool_results")
        all_calls: List[ToolCall] = []
        all_results: List[ToolResult] = []
        last_round = 0
        if continuation is not None and current.tool_calls:
            round_limit = self._tool_round_limit(request)
            for round_index in range(0, round_limit):
                if not current.tool_calls:
                    break
                round_calls = list(current.tool_calls)
                all_calls.extend(round_calls)
                if self._can_run_tools_in_parallel(round_calls, tools):
                    for tc in round_calls:
                        yield ModelEvent(
                            type="tool_call",
                            tool_call=tc,
                            metadata={"round_index": round_index},
                        )
                    timed_results = await self._execute_round_tools_async_timed(
                        request,
                        current,
                        round_calls,
                        tools=tools,
                        round_index=round_index,
                        all_calls=all_calls,
                        all_results=all_results,
                    )
                    round_results = [tr for tr, _ in timed_results]
                    for tr, duration_ms in timed_results:
                        yield self._tool_result_event(
                            tr, round_index=round_index, duration_ms=duration_ms
                        )
                else:
                    round_results = []
                    for current_index, tool_call in enumerate(round_calls):
                        yield ModelEvent(
                            type="tool_call",
                            tool_call=tool_call,
                            metadata={"round_index": round_index},
                        )
                        continuation_state = self._runtime_continuation_state(
                            request,
                            current,
                            round_index=round_index,
                            round_calls=round_calls,
                            current_index=current_index,
                            round_results=round_results,
                            all_calls=all_calls,
                            all_results=all_results,
                        )
                        t0 = time.perf_counter()
                        tr = await self._execute_runtime_tool_call_async(
                            request,
                            tool_call,
                            tools=tools,
                            round_index=round_index,
                            previous_results=all_results + round_results,
                            continuation_state=continuation_state,
                        )
                        duration_ms = (time.perf_counter() - t0) * 1000.0
                        round_results.append(tr)
                        yield self._tool_result_event(
                            tr, round_index=round_index, duration_ms=duration_ms
                        )
                all_results.extend(round_results)
                self._emit_run_checkpoint(
                    checkpoint_hook,
                    run_id=effective_run_id,
                    stage="after_tools",
                    request=request,
                    current=current,
                    round_index=round_index,
                    round_calls=round_calls,
                    round_results=round_results,
                    all_calls=all_calls,
                    all_results=all_results,
                )
                last_round = round_index + 1
                yield ModelEvent(
                    type="round_start", metadata={"round_index": last_round}
                )
                continued = await self._acall_provider(
                    "continue",
                    request,
                    self._continue_with_tool_results_async,
                    continuation,
                    request,
                    current,
                    round_results,
                    _round_index=round_index,
                )
                current = (
                    self._complete_response(continued, request)
                    if isinstance(continued, ModelResponse)
                    else self._complete_response(
                        ModelResponse(content=str(continued or ""), raw=continued),
                        request,
                    )
                )
                if current.reasoning and emit_reasoning:
                    yield ModelEvent(
                        type="reasoning_delta",
                        delta=current.reasoning,
                        metadata={"round_index": last_round},
                    )
                if current.content:
                    yield ModelEvent(
                        type="delta",
                        delta=current.content,
                        metadata={"round_index": last_round},
                    )
                if current.usage is not None:
                    round_usages.append(current.usage)
                    yield ModelEvent(
                        type="usage",
                        usage=current.usage,
                        metadata={"round_index": last_round},
                    )
                yield self._round_end_event(
                    last_round, list(current.tool_calls), current.finish_reason
                )
            else:
                if current.tool_calls:
                    self._record_limit_reached("tool_rounds", round_limit)
                    raise ToolRoundLimitError(
                        f"Provider exceeded maximum tool rounds ({round_limit})",
                        limit=round_limit,
                        provider=self.provider_name,
                        model=request.model,
                    )

        if all_calls:
            current.tool_calls = all_calls
            current.metadata = dict(current.metadata)
            current.metadata["tool_results"] = [
                result.model_dump(exclude_none=True) for result in all_results
            ]
        total_usage = sum_usage(round_usages)
        if total_usage is not None:
            current.usage = total_usage
        self._emit_run_checkpoint(
            checkpoint_hook,
            run_id=effective_run_id,
            stage="completed",
            request=request,
            current=current,
            round_index=last_round,
            round_calls=[],
            round_results=[],
            all_calls=all_calls,
            all_results=all_results,
        )
        yield ModelEvent(type="final", response=current, usage=current.usage)

    def _emit_run_checkpoint(
        self,
        checkpoint_hook: Optional[Any],
        *,
        run_id: str,
        stage: Literal["after_tools", "after_round", "completed"],
        request: ModelRequest,
        current: ModelResponse,
        round_index: int,
        round_calls: List[ToolCall],
        round_results: List[ToolResult],
        all_calls: List[ToolCall],
        all_results: List[ToolResult],
    ) -> None:
        if checkpoint_hook is None:
            return
        from .checkpoints import RunCheckpoint, emit_checkpoint

        state = self._runtime_continuation_state(
            request,
            current,
            round_index=round_index,
            round_calls=round_calls,
            current_index=len(round_calls),
            round_results=round_results,
            all_calls=all_calls,
            all_results=all_results,
        )
        emit_checkpoint(
            checkpoint_hook,
            RunCheckpoint(
                run_id=run_id,
                agent_name=self.agent_name,
                provider=self.provider_name,
                model=request.model or "",
                round_index=round_index,
                stage=stage,
                state=state,
            ),
        )

    def _orchestrate_tool_calls(
        self,
        request: ModelRequest,
        response: ModelResponse,
        *,
        tools: List[Dict[str, Any]],
        initial_calls: Optional[List[ToolCall]] = None,
        initial_results: Optional[List[ToolResult]] = None,
        start_round: int = 0,
        checkpoint_hook: Optional[Any] = None,
        run_id: Optional[str] = None,
    ) -> ModelResponse:
        continuation = self._get_concrete_provider_method("continue_with_tool_results")
        if continuation is None:
            return response

        effective_run_id = (
            run_id
            or str((request.hitl_context or {}).get("run_id") or "")
            or str(uuid.uuid4())
        )
        all_calls = list(initial_calls or [])
        all_results = list(initial_results or [])
        current = response
        round_limit = self._tool_round_limit(request)
        last_round = start_round
        for round_index in range(start_round, round_limit):
            if not current.tool_calls:
                break
            last_round = round_index
            round_calls = list(current.tool_calls)
            all_calls.extend(round_calls)
            round_results = self._execute_round_tools_sync(
                request,
                current,
                round_calls,
                tools=tools,
                round_index=round_index,
                all_calls=all_calls,
                all_results=all_results,
            )
            all_results.extend(round_results)
            self._emit_run_checkpoint(
                checkpoint_hook,
                run_id=effective_run_id,
                stage="after_tools",
                request=request,
                current=current,
                round_index=round_index,
                round_calls=round_calls,
                round_results=round_results,
                all_calls=all_calls,
                all_results=all_results,
            )
            continued = self._call_provider(
                "continue",
                request,
                continuation,
                request,
                current,
                round_results,
                _round_index=round_index,
            )
            if isinstance(continued, ModelResponse):
                current = self._complete_response(continued, request)
            else:
                current = self._complete_response(
                    ModelResponse(content=str(continued or ""), raw=continued),
                    request,
                )
            if current.tool_calls:
                self._emit_run_checkpoint(
                    checkpoint_hook,
                    run_id=effective_run_id,
                    stage="after_round",
                    request=request,
                    current=current,
                    round_index=round_index,
                    round_calls=list(current.tool_calls),
                    round_results=[],
                    all_calls=all_calls,
                    all_results=all_results,
                )
        else:
            if current.tool_calls:
                self._record_limit_reached("tool_rounds", round_limit)
                raise ToolRoundLimitError(
                    f"Provider exceeded maximum tool rounds ({round_limit})",
                    limit=round_limit,
                    provider=self.provider_name,
                    model=request.model,
                )

        current.tool_calls = all_calls
        current.metadata = dict(current.metadata)
        current.metadata["tool_results"] = [
            result.model_dump(exclude_none=True) for result in all_results
        ]
        self._emit_run_checkpoint(
            checkpoint_hook,
            run_id=effective_run_id,
            stage="completed",
            request=request,
            current=current,
            round_index=last_round,
            round_calls=[],
            round_results=[],
            all_calls=all_calls,
            all_results=all_results,
        )
        return current

    async def _orchestrate_tool_calls_async(
        self,
        request: ModelRequest,
        response: ModelResponse,
        *,
        tools: List[Dict[str, Any]],
        initial_calls: Optional[List[ToolCall]] = None,
        initial_results: Optional[List[ToolResult]] = None,
        start_round: int = 0,
        checkpoint_hook: Optional[Any] = None,
        run_id: Optional[str] = None,
    ) -> ModelResponse:
        continuation = self._get_concrete_provider_method(
            "acontinue_with_tool_results"
        ) or self._get_concrete_provider_method("continue_with_tool_results")
        if continuation is None:
            return response

        effective_run_id = (
            run_id
            or str((request.hitl_context or {}).get("run_id") or "")
            or str(uuid.uuid4())
        )
        all_calls = list(initial_calls or [])
        all_results = list(initial_results or [])
        current = response
        round_limit = self._tool_round_limit(request)
        last_round = start_round
        for round_index in range(start_round, round_limit):
            if not current.tool_calls:
                break
            last_round = round_index
            round_calls = list(current.tool_calls)
            all_calls.extend(round_calls)
            round_results = await self._execute_round_tools_async(
                request,
                current,
                round_calls,
                tools=tools,
                round_index=round_index,
                all_calls=all_calls,
                all_results=all_results,
            )
            all_results.extend(round_results)
            self._emit_run_checkpoint(
                checkpoint_hook,
                run_id=effective_run_id,
                stage="after_tools",
                request=request,
                current=current,
                round_index=round_index,
                round_calls=round_calls,
                round_results=round_results,
                all_calls=all_calls,
                all_results=all_results,
            )
            continued = await self._acall_provider(
                "continue",
                request,
                self._continue_with_tool_results_async,
                continuation,
                request,
                current,
                round_results,
                _round_index=round_index,
            )
            if isinstance(continued, ModelResponse):
                current = self._complete_response(continued, request)
            else:
                current = self._complete_response(
                    ModelResponse(content=str(continued or ""), raw=continued),
                    request,
                )
            if current.tool_calls:
                self._emit_run_checkpoint(
                    checkpoint_hook,
                    run_id=effective_run_id,
                    stage="after_round",
                    request=request,
                    current=current,
                    round_index=round_index,
                    round_calls=list(current.tool_calls),
                    round_results=[],
                    all_calls=all_calls,
                    all_results=all_results,
                )
        else:
            if current.tool_calls:
                self._record_limit_reached("tool_rounds", round_limit)
                raise ToolRoundLimitError(
                    f"Provider exceeded maximum tool rounds ({round_limit})",
                    limit=round_limit,
                    provider=self.provider_name,
                    model=request.model,
                )

        current.tool_calls = all_calls
        current.metadata = dict(current.metadata)
        current.metadata["tool_results"] = [
            result.model_dump(exclude_none=True) for result in all_results
        ]
        self._emit_run_checkpoint(
            checkpoint_hook,
            run_id=effective_run_id,
            stage="completed",
            request=request,
            current=current,
            round_index=last_round,
            round_calls=[],
            round_results=[],
            all_calls=all_calls,
            all_results=all_results,
        )
        return current

    @metered_run
    def resume_from_checkpoint(
        self,
        checkpoint: Any,
        *,
        tools: Optional[List[Dict[str, Any]]] = None,
        checkpoint_hook: Optional[Any] = None,
    ) -> ModelResponse:
        """Resume a checkpointed tool run without repeating completed tools."""
        state = checkpoint.state
        available_tools = tools or []
        request = self._restore_runtime_request(
            state.get("request"), tools=available_tools, hitl_context=None
        )
        current = self._restore_runtime_response(state.get("response"))
        if checkpoint.stage == "completed":
            return current

        all_calls = [
            ToolCall.model_validate(item) for item in state.get("all_calls", [])
        ]
        all_results = [
            ToolResult.model_validate(item) for item in state.get("all_results", [])
        ]
        round_results = [
            ToolResult.model_validate(item) for item in state.get("round_results", [])
        ]
        round_index = int(state.get("round", checkpoint.round_index))

        with self._span(request):
            if checkpoint.stage == "after_tools":
                continuation = self._get_concrete_provider_method(
                    "continue_with_tool_results"
                )
                if continuation is None:
                    raise ProviderError(
                        f"Provider '{self.provider_name}' does not support tool "
                        "continuation"
                    )
                continued = self._call_provider(
                    "continue",
                    request,
                    continuation,
                    request,
                    current,
                    round_results,
                    _round_index=round_index,
                )
                current = (
                    self._complete_response(continued, request)
                    if isinstance(continued, ModelResponse)
                    else self._complete_response(
                        ModelResponse(content=str(continued or ""), raw=continued),
                        request,
                    )
                )

            final = self._orchestrate_tool_calls(
                request,
                current,
                tools=available_tools,
                initial_calls=all_calls,
                initial_results=all_results,
                start_round=round_index + 1,
                checkpoint_hook=checkpoint_hook,
                run_id=checkpoint.run_id,
            )
            self._record_response_facts(final)
            self._validate_final_response(request, final)
            return final

    @metered_run
    async def aresume_from_checkpoint(
        self,
        checkpoint: Any,
        *,
        tools: Optional[List[Dict[str, Any]]] = None,
        checkpoint_hook: Optional[Any] = None,
    ) -> ModelResponse:
        """Asynchronously resume a checkpointed tool run."""
        state = checkpoint.state
        available_tools = tools or []
        request = self._restore_runtime_request(
            state.get("request"), tools=available_tools, hitl_context=None
        )
        current = self._restore_runtime_response(state.get("response"))
        if checkpoint.stage == "completed":
            return current

        all_calls = [
            ToolCall.model_validate(item) for item in state.get("all_calls", [])
        ]
        all_results = [
            ToolResult.model_validate(item) for item in state.get("all_results", [])
        ]
        round_results = [
            ToolResult.model_validate(item) for item in state.get("round_results", [])
        ]
        round_index = int(state.get("round", checkpoint.round_index))

        with self._span(request):
            if checkpoint.stage == "after_tools":
                continuation = self._get_concrete_provider_method(
                    "acontinue_with_tool_results"
                ) or self._get_concrete_provider_method("continue_with_tool_results")
                if continuation is None:
                    raise ProviderError(
                        f"Provider '{self.provider_name}' does not support tool "
                        "continuation"
                    )
                continued = await self._acall_provider(
                    "continue",
                    request,
                    self._continue_with_tool_results_async,
                    continuation,
                    request,
                    current,
                    round_results,
                    _round_index=round_index,
                )
                current = (
                    self._complete_response(continued, request)
                    if isinstance(continued, ModelResponse)
                    else self._complete_response(
                        ModelResponse(content=str(continued or ""), raw=continued),
                        request,
                    )
                )

            final = await self._orchestrate_tool_calls_async(
                request,
                current,
                tools=available_tools,
                initial_calls=all_calls,
                initial_results=all_results,
                start_round=round_index + 1,
                checkpoint_hook=checkpoint_hook,
                run_id=checkpoint.run_id,
            )
            self._record_response_facts(final)
            self._validate_final_response(request, final)
            return final

    async def _continue_with_tool_results_async(
        self,
        continuation: Any,
        request: ModelRequest,
        response: ModelResponse,
        results: List[ToolResult],
    ) -> Any:
        if inspect.iscoroutinefunction(continuation):
            return await continuation(request, response, results)
        loop = asyncio.get_running_loop()
        context = copy_context()
        provider_call = partial(continuation, request, response, results)
        continued = await loop.run_in_executor(
            None,
            context.run,
            provider_call,
        )
        if inspect.isawaitable(continued):
            return await continued
        return continued

    @metered_run
    def resume_tool_flow(
        self,
        suspended_state: Dict[str, Any],
        tools: Optional[List[Dict[str, Any]]],
        hitl_context: Optional[Dict[str, Any]] = None,
    ) -> ModelResponse:
        """Resume a runtime-owned tool loop after a HITL decision."""
        if suspended_state.get("schema") != "model_runtime_tool_v1":
            raise ProviderError("Unsupported model runtime continuation state")
        resume_intervention = (hitl_context or {}).get("resume_intervention")
        if not isinstance(resume_intervention, dict):
            raise ProviderError("Runtime tool resume requires an intervention decision")

        intervention_id = str(resume_intervention.get("id") or "")
        suspended_state, checkpoint_loaded = self._restore_resume_checkpoint(
            suspended_state, intervention_id
        )
        available_tools = list(tools or [])
        request = self._restore_runtime_request(
            suspended_state.get("request"),
            tools=available_tools,
            hitl_context=hitl_context,
        )
        current = self._restore_runtime_response(suspended_state.get("response"))
        round_calls = [
            ToolCall.model_validate(call)
            for call in suspended_state.get("round_calls", [])
        ]
        current_index = int(suspended_state.get("current_index", 0))
        maximum_index = len(round_calls) if checkpoint_loaded else len(round_calls) - 1
        if current_index < 0 or current_index > maximum_index:
            raise ProviderError("Runtime tool continuation index is invalid")

        round_index = int(suspended_state.get("round", 0))
        round_results = [
            ToolResult.model_validate(result)
            for result in suspended_state.get("round_results", [])
        ]
        all_calls = [
            ToolCall.model_validate(call)
            for call in suspended_state.get("all_calls", [])
        ]
        all_results = [
            ToolResult.model_validate(result)
            for result in suspended_state.get("all_results", [])
        ]

        saved = _saved_resume_results(suspended_state, intervention_id)
        if checkpoint_loaded:
            next_start = current_index
        elif saved is None:
            blocked_call = round_calls[current_index]
            blocked_result = _execute_legacy_tool_call_result(
                hitl_context=hitl_context,
                tool_call_id=blocked_call.id,
                function_name=blocked_call.name,
                raw_args=blocked_call.arguments,
                available_tools=available_tools,
                resume_intervention=resume_intervention,
            )
            round_results.append(self._tool_result(blocked_call, blocked_result))
            _save_resume_results(
                suspended_state, hitl_context, intervention_id, round_results
            )
            checkpoint_state = self._runtime_continuation_state(
                request,
                current,
                round_index=round_index,
                round_calls=round_calls,
                current_index=current_index,
                round_results=round_results[:-1],
                all_calls=all_calls,
                all_results=all_results,
            )
            self._checkpoint_resume_result(request, checkpoint_state, round_results[-1])
            next_start = current_index + 1
        else:
            next_start = current_index + len(saved) - len(round_results)
            round_results = saved

        for next_index in range(next_start, len(round_calls)):
            tool_call = round_calls[next_index]
            continuation_state = self._runtime_continuation_state(
                request,
                current,
                round_index=round_index,
                round_calls=round_calls,
                current_index=next_index,
                round_results=round_results,
                all_calls=all_calls,
                all_results=all_results,
            )
            round_results.append(
                self._execute_runtime_tool_call(
                    request,
                    tool_call,
                    tools=available_tools,
                    round_index=round_index,
                    previous_results=all_results + round_results,
                    continuation_state=continuation_state,
                )
            )

        continuation = self._get_concrete_provider_method("continue_with_tool_results")
        if continuation is None:
            raise ProviderError(
                f"Provider '{self.provider_name}' does not support tool continuation"
            )
        continued = self._call_provider(
            "resume",
            request,
            continuation,
            request,
            current,
            round_results,
            _round_index=round_index,
        )
        if isinstance(continued, ModelResponse):
            next_response = self._complete_response(continued, request)
        else:
            next_response = self._complete_response(
                ModelResponse(content=str(continued or ""), raw=continued),
                request,
            )
        resumed = self._orchestrate_tool_calls(
            request,
            next_response,
            tools=available_tools,
            initial_calls=all_calls,
            initial_results=all_results + round_results,
            start_round=round_index + 1,
        )
        self._validate_final_response(request, resumed)
        return resumed

    @metered_run
    async def resume_tool_flow_async(
        self,
        suspended_state: Dict[str, Any],
        tools: Optional[List[Dict[str, Any]]],
        hitl_context: Optional[Dict[str, Any]] = None,
    ) -> ModelResponse:
        """Resume a runtime-owned tool loop while preserving the event loop."""
        if suspended_state.get("schema") != "model_runtime_tool_v1":
            raise ProviderError("Unsupported model runtime continuation state")
        resume_intervention = (hitl_context or {}).get("resume_intervention")
        if not isinstance(resume_intervention, dict):
            raise ProviderError("Runtime tool resume requires an intervention decision")

        intervention_id = str(resume_intervention.get("id") or "")
        suspended_state, checkpoint_loaded = self._restore_resume_checkpoint(
            suspended_state, intervention_id
        )
        available_tools = list(tools or [])
        request = self._restore_runtime_request(
            suspended_state.get("request"),
            tools=available_tools,
            hitl_context=hitl_context,
        )
        current = self._restore_runtime_response(suspended_state.get("response"))
        round_calls = [
            ToolCall.model_validate(call)
            for call in suspended_state.get("round_calls", [])
        ]
        current_index = int(suspended_state.get("current_index", 0))
        maximum_index = len(round_calls) if checkpoint_loaded else len(round_calls) - 1
        if current_index < 0 or current_index > maximum_index:
            raise ProviderError("Runtime tool continuation index is invalid")

        round_index = int(suspended_state.get("round", 0))
        round_results = [
            ToolResult.model_validate(result)
            for result in suspended_state.get("round_results", [])
        ]
        all_calls = [
            ToolCall.model_validate(call)
            for call in suspended_state.get("all_calls", [])
        ]
        all_results = [
            ToolResult.model_validate(result)
            for result in suspended_state.get("all_results", [])
        ]

        saved = _saved_resume_results(suspended_state, intervention_id)
        if checkpoint_loaded:
            next_start = current_index
        elif saved is None:
            blocked_call = round_calls[current_index]
            blocked_result = await execute_legacy_tool_call_async(
                hitl_context=hitl_context,
                tool_call_id=blocked_call.id,
                function_name=blocked_call.name,
                raw_args=blocked_call.arguments,
                available_tools=available_tools,
                resume_intervention=resume_intervention,
            )
            round_results.append(self._tool_result(blocked_call, blocked_result))
            _save_resume_results(
                suspended_state, hitl_context, intervention_id, round_results
            )
            checkpoint_state = self._runtime_continuation_state(
                request,
                current,
                round_index=round_index,
                round_calls=round_calls,
                current_index=current_index,
                round_results=round_results[:-1],
                all_calls=all_calls,
                all_results=all_results,
            )
            self._checkpoint_resume_result(request, checkpoint_state, round_results[-1])
            next_start = current_index + 1
        else:
            next_start = current_index + len(saved) - len(round_results)
            round_results = saved

        for next_index in range(next_start, len(round_calls)):
            tool_call = round_calls[next_index]
            continuation_state = self._runtime_continuation_state(
                request,
                current,
                round_index=round_index,
                round_calls=round_calls,
                current_index=next_index,
                round_results=round_results,
                all_calls=all_calls,
                all_results=all_results,
            )
            round_results.append(
                await self._execute_runtime_tool_call_async(
                    request,
                    tool_call,
                    tools=available_tools,
                    round_index=round_index,
                    previous_results=all_results + round_results,
                    continuation_state=continuation_state,
                )
            )

        continuation = self._get_concrete_provider_method(
            "acontinue_with_tool_results"
        ) or self._get_concrete_provider_method("continue_with_tool_results")
        if continuation is None:
            raise ProviderError(
                f"Provider '{self.provider_name}' does not support tool continuation"
            )
        continued = await self._acall_provider(
            "resume",
            request,
            self._continue_with_tool_results_async,
            continuation,
            request,
            current,
            round_results,
            _round_index=round_index,
        )
        if isinstance(continued, ModelResponse):
            next_response = self._complete_response(continued, request)
        else:
            next_response = self._complete_response(
                ModelResponse(content=str(continued or ""), raw=continued),
                request,
            )
        resumed = await self._orchestrate_tool_calls_async(
            request,
            next_response,
            tools=available_tools,
            initial_calls=all_calls,
            initial_results=all_results + round_results,
            start_round=round_index + 1,
        )
        self._validate_final_response(request, resumed)
        return resumed

    def _execute_runtime_tool_call(
        self,
        request: ModelRequest,
        tool_call: ToolCall,
        *,
        tools: List[Dict[str, Any]],
        round_index: int,
        previous_results: List[ToolResult],
        continuation_state: Optional[Dict[str, Any]] = None,
    ) -> ToolResult:
        state = continuation_state or {
            "schema": "model_runtime_tool_v1",
            "model_calls": capture_calls(),
            "provider": self.provider_name,
            "model": request.model,
            "round": round_index,
            "tool_call": tool_call.model_dump(exclude_none=True),
            "tool_results": [
                result.model_dump(exclude_none=True) for result in previous_results
            ],
        }
        result = _execute_legacy_tool_call_result(
            hitl_context=request.hitl_context,
            tool_call_id=tool_call.id,
            function_name=tool_call.name,
            raw_args=tool_call.arguments,
            available_tools=tools,
            continuation_state=state,
        )
        bound_result = self._tool_result(tool_call, result)
        self._checkpoint_resume_result(request, state, bound_result)
        return bound_result

    async def _execute_runtime_tool_call_async(
        self,
        request: ModelRequest,
        tool_call: ToolCall,
        *,
        tools: List[Dict[str, Any]],
        round_index: int,
        previous_results: List[ToolResult],
        continuation_state: Optional[Dict[str, Any]] = None,
    ) -> ToolResult:
        state = continuation_state or {
            "schema": "model_runtime_tool_v1",
            "provider": self.provider_name,
            "model": request.model,
            "round": round_index,
            "tool_call": tool_call.model_dump(exclude_none=True),
            "tool_results": [
                result.model_dump(exclude_none=True) for result in previous_results
            ],
        }
        result = await execute_legacy_tool_call_async(
            hitl_context=request.hitl_context,
            tool_call_id=tool_call.id,
            function_name=tool_call.name,
            raw_args=tool_call.arguments,
            available_tools=tools,
            continuation_state=state,
        )
        bound_result = self._tool_result(tool_call, result)
        self._checkpoint_resume_result(request, state, bound_result)
        return bound_result

    @staticmethod
    def _restore_resume_checkpoint(
        state: Dict[str, Any], intervention_id: str
    ) -> Tuple[Dict[str, Any], bool]:
        """Restore a newer round, preserving old states and additive fields."""
        saved = state.get(RESUME_RESULTS_KEY)
        if not isinstance(saved, dict) or "checkpoint" not in saved:
            return state, False
        if not intervention_id or saved.get("intervention_id") != intervention_id:
            # Results belonging to a different decision cannot suppress this
            # decision's execution, matching old per-round cache behavior.
            return state, False
        checkpoint = saved["checkpoint"]
        if (
            not isinstance(checkpoint, dict)
            or checkpoint.get("schema") != "model_runtime_tool_v1"
        ):
            raise ProviderError("Runtime resume checkpoint state is invalid")
        calls = checkpoint.get("round_calls")
        results = checkpoint.get("round_results")
        index = checkpoint.get("current_index")
        if (
            not isinstance(calls, list)
            or not isinstance(results, list)
            or type(index) is not int
            or index < 0
            or index > len(calls)
            or len(results) != index
        ):
            raise ProviderError("Runtime resume checkpoint results are inconsistent")
        for call, result in zip(calls[:index], results):
            if (
                not isinstance(call, dict)
                or not isinstance(result, dict)
                or result.get("tool_call_id") != call.get("id")
                or result.get("name") != call.get("name")
            ):
                raise ProviderError(
                    "Runtime resume checkpoint tool identity is invalid"
                )
        restored = dict(state)
        restored.update(checkpoint)
        return restored, True

    def _checkpoint_resume_result(
        self, request: ModelRequest, state: Dict[str, Any], result: ToolResult
    ) -> None:
        """Persist each completed resume tool before its provider continuation.

        Saving a tool result cannot make an external effect and SQLite commit
        atomic. It prevents replay after subsequent provider failures once this
        commit succeeds, including failures in later tool rounds.
        """
        context = request.hitl_context or {}
        decision = context.get("resume_intervention")
        if not isinstance(decision, dict) or "round_calls" not in state:
            return
        run_id = str(context.get("run_id") or "")
        intervention_id = str(decision.get("id") or "")
        if not run_id or not intervention_id:
            return
        store = get_hitl_store(context.get("db_path"))
        stored = store.get_suspended_run(run_id)
        if stored is None or stored.status != "resuming":
            # Standalone runtime callers historically need not claim a run.
            # Durable replay protection belongs to the claimed Agent path.
            return
        if stored.state.get("intervention_id") != intervention_id:
            raise ProviderError(
                "Runtime resume checkpoint requires the claimed decision"
            )
        checkpoint = dict(state)
        checkpoint["current_index"] = int(state["current_index"]) + 1
        checkpoint["round_results"] = list(state.get("round_results") or []) + [
            _json_safe(result.model_dump(exclude_none=True))
        ]
        # Re-read and copy the current state: preserve fields added by other
        # runtime concerns, including metering, instead of a stale resume copy.
        updated = dict(stored.state)
        updated[RESUME_RESULTS_KEY] = {
            "intervention_id": intervention_id,
            "round_results": checkpoint["round_results"],
            "checkpoint": checkpoint,
        }
        if not store.update_suspended_run_state(
            run_id, updated, expected_status="resuming"
        ):
            raise ProviderError("Runtime resume checkpoint claim was lost")

    def _tool_result(
        self, tool_call: ToolCall, outcome: Union[ToolResult, str]
    ) -> ToolResult:
        """Bind a tool outcome to the model's call id and tool name."""
        return tool_result(outcome, tool_call_id=tool_call.id, name=tool_call.name)

    def _validate_final_response(
        self, request: ModelRequest, response: ModelResponse
    ) -> None:
        """Validate final content locally when the request asks for it."""
        config = request.response_schema
        if config is None or not config.validate_locally:
            return
        _validate_structured_content(
            response.content,
            config,
            provider=response.provider or self.provider_name,
            model=response.model or request.model,
        )

    def _runtime_continuation_state(
        self,
        request: ModelRequest,
        response: ModelResponse,
        *,
        round_index: int,
        round_calls: List[ToolCall],
        current_index: int,
        round_results: List[ToolResult],
        all_calls: List[ToolCall],
        all_results: List[ToolResult],
    ) -> Dict[str, Any]:
        return {
            "schema": "model_runtime_tool_v1",
            "model_calls": capture_calls(),
            "provider": self.provider_name,
            "model": request.model,
            "round": round_index,
            "current_index": current_index,
            "request": self._serialize_runtime_request(request),
            "response": self._serialize_runtime_response(response),
            "round_calls": [
                self._serialize_tool_call(tool_call) for tool_call in round_calls
            ],
            "round_results": [
                result.model_dump(exclude_none=True) for result in round_results
            ],
            "all_calls": [
                self._serialize_tool_call(tool_call) for tool_call in all_calls
            ],
            "all_results": [
                result.model_dump(exclude_none=True) for result in all_results
            ],
        }

    def _serialize_runtime_request(self, request: ModelRequest) -> Dict[str, Any]:
        dumped = request.model_dump(exclude={"tools"}, exclude_none=True)
        serialized = _json_safe(dumped)
        return serialized if isinstance(serialized, dict) else {}

    def _restore_runtime_request(
        self,
        value: Any,
        *,
        tools: List[Dict[str, Any]],
        hitl_context: Optional[Dict[str, Any]],
    ) -> ModelRequest:
        if not isinstance(value, dict):
            raise ProviderError("Runtime tool request state is missing")
        request_data = dict(value)
        request_data["tools"] = [
            spec
            for spec in (
                legacy_tool_to_spec(
                    tool,
                    strict=bool(getattr(self.config, "strict_tools", False)),
                )
                for tool in tools
            )
            if spec is not None
        ]
        request_data["hitl_context"] = hitl_context
        return ModelRequest.model_validate(request_data)

    def _serialize_runtime_response(self, response: ModelResponse) -> Dict[str, Any]:
        return {
            "content": response.content,
            "provider": response.provider,
            "model": response.model,
            "messages": [
                _json_safe(message.model_dump(exclude_none=True))
                for message in response.messages
            ],
            "tool_calls": [
                self._serialize_tool_call(tool_call)
                for tool_call in response.tool_calls
            ],
            "usage": (
                _json_safe(response.usage.model_dump(exclude_none=True))
                if response.usage is not None
                else None
            ),
            "finish_reason": response.finish_reason,
            # Request accounting is stored once in the outer continuation
            # state; copying it into the response duplicates every record.
            "metadata": _json_safe(
                {
                    key: value
                    for key, value in response.metadata.items()
                    if key not in {"model_calls", "usage_complete"}
                }
            ),
        }

    def _restore_runtime_response(self, value: Any) -> ModelResponse:
        if not isinstance(value, dict):
            raise ProviderError("Runtime tool response state is missing")
        return ModelResponse.model_validate(value)

    def _serialize_tool_call(self, tool_call: ToolCall) -> Dict[str, Any]:
        return {
            "id": tool_call.id,
            "name": tool_call.name,
            "arguments": _json_safe(tool_call.arguments),
        }

    def _complete_response(
        self,
        response: ModelResponse,
        request: ModelRequest,
    ) -> ModelResponse:
        if not response.provider:
            response.provider = self.provider_name
        if not response.model:
            response.model = request.model
        return complete_metered_response(response)

    def _tool_round_limit(self, request: ModelRequest) -> int:
        """Resolve the validated request override or typed agent default."""
        value: Any = request.max_tool_rounds
        if value is None:
            value = getattr(self.config, "max_tool_rounds", 8)
        if value is None:
            value = 8
        return int(value)

    def _record_retry(
        self,
        attempt: int,
        error: BaseException,
        *,
        operation: str = "invoke",
        backoff_seconds: float = 0.0,
    ) -> None:
        record_provider_retry(
            attempt, error, operation=operation, backoff_seconds=backoff_seconds
        )

    def _record_limit_reached(self, limit_name: str, limit: int) -> None:
        span = trace.get_current_span()
        if span.is_recording():
            span.add_event(
                "praval.limit.reached",
                {
                    "praval.limit.name": limit_name,
                    "praval.limit.value": limit,
                },
            )

    def _invoke_provider(
        self,
        request: ModelRequest,
        *,
        tools: Optional[List[Dict[str, Any]]],
    ) -> ModelResponse:
        concrete_invoke = self._get_concrete_provider_method("invoke")
        if concrete_invoke is not None:
            try:
                response = concrete_invoke(request, tools=tools)
            except TypeError:
                response = concrete_invoke(request)
            if isinstance(response, ModelResponse):
                return response
            return ModelResponse(content=str(response or ""), raw=response)

        response_text = self.provider.generate(
            messages=[_safe_model_dump(message) for message in request.messages],
            tools=tools,
            hitl_context=request.hitl_context,
        )
        return ModelResponse(
            content=str(response_text or ""),
            provider=self.provider_name,
            model=request.model,
            raw=response_text,
        )

    def _get_concrete_provider_method(self, name: str) -> Optional[Any]:
        method = getattr(type(self.provider), name, None)
        if callable(method):
            return getattr(self.provider, name)
        return None

    def _span(self, request: ModelRequest) -> Any:
        return operation_span(
            "model.invoke",
            kind=trace.SpanKind.CLIENT,
            attributes={
                "gen_ai.provider.name": self.provider_name,
                "gen_ai.request.model": request.model or "",
                "gen_ai.request.streaming": request.stream,
                "praval.tool.count": len(request.tools),
                "praval.max_tool_rounds": self._tool_round_limit(request),
            },
        )

    def _provider_span(
        self,
        request: ModelRequest,
        operation: str,
        *,
        round_index: Optional[int] = None,
    ) -> Any:
        attributes: Dict[str, Any] = {
            "gen_ai.provider.name": self.provider_name,
            "gen_ai.request.model": request.model or "",
            "gen_ai.operation.name": operation,
        }
        if round_index is not None:
            attributes["praval.round_index"] = round_index
        return operation_span(
            f"provider.{operation}",
            kind=trace.SpanKind.CLIENT,
            attributes=attributes,
        )
