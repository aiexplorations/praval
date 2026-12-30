"""Ollama native provider with context control via /api/chat endpoint."""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.error
import urllib.request
from collections import OrderedDict
from typing import Any, AsyncIterator, Dict, Iterator, List, Optional

import aiohttp

from .._stream_helpers import ThinkTagSplitter
from ..core.exceptions import ProviderError
from ..models import (
    ModelEvent,
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    ToolCall,
    Usage,
)
from .openai_compatible import OpenAICompatibleProvider


def _fetch_ollama_native(
    base_url: str,
    endpoint: str,
    *,
    headers: Dict[str, str],
    timeout: float,
    payload: Any,
) -> Dict[str, Any]:
    """Fetch from Ollama's native /api endpoints."""
    url = f"{base_url.rstrip('/')}{endpoint}"
    request = urllib.request.Request(
        url,
        headers={"Content-Type": "application/json", **headers},
        data=json.dumps(payload).encode() if payload is not None else None,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        raise ProviderError(f"Ollama native API HTTP {exc.code}: {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise ProviderError("Ollama native API could not be reached") from exc
    try:
        result = json.loads(body)
        return result if isinstance(result, dict) else {}
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ProviderError("Ollama native API returned invalid JSON") from exc


def _fetch_ollama_native_stream(
    base_url: str,
    endpoint: str,
    *,
    headers: Dict[str, str],
    timeout: float,
    payload: Any,
) -> Iterator[Dict[str, Any]]:
    """Fetch streaming response from Ollama's native /api/chat endpoint."""
    url = f"{base_url.rstrip('/')}{endpoint}"
    request = urllib.request.Request(
        url,
        headers={"Content-Type": "application/json", **headers},
        data=json.dumps(payload).encode() if payload is not None else None,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            for line in response:
                line = line.strip()
                if line:
                    yield json.loads(line.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ProviderError(f"Ollama native API HTTP {exc.code}: {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise ProviderError("Ollama native API could not be reached") from exc


async def _afetch_ollama_native(
    base_url: str,
    endpoint: str,
    payload: Any,
    timeout: float = 30.0,
) -> Dict[str, Any]:
    """Fetch asynchronously from Ollama's native /api endpoints via aiohttp."""
    url = f"{base_url.rstrip('/')}{endpoint}"
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    try:
        async with aiohttp.ClientSession(timeout=client_timeout) as session:
            async with session.post(
                url,
                json=payload,
                headers={"Content-Type": "application/json"},
            ) as response:
                if response.status >= 400:
                    text = await response.text()
                    raise ProviderError(
                        f"Ollama native API HTTP {response.status}: {text[:500]}"
                    )
                return dict(await response.json())
    except aiohttp.ClientError as exc:
        raise ProviderError("Ollama native API could not be reached") from exc


async def _afetch_ollama_native_stream(
    base_url: str,
    endpoint: str,
    payload: Any,
    timeout: float = 30.0,
) -> AsyncIterator[Dict[str, Any]]:
    """Stream NDJSON lines asynchronously from Ollama's native /api/chat."""
    url = f"{base_url.rstrip('/')}{endpoint}"
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    try:
        async with aiohttp.ClientSession(timeout=client_timeout) as session:
            async with session.post(
                url,
                json=payload,
                headers={"Content-Type": "application/json"},
            ) as response:
                if response.status >= 400:
                    text = await response.text()
                    raise ProviderError(
                        f"Ollama native API HTTP {response.status}: {text[:500]}"
                    )
                async for raw_line in response.content:
                    line = raw_line.decode("utf-8").strip()
                    if not line:
                        continue
                    yield json.loads(line)
    except aiohttp.ClientError as exc:
        raise ProviderError("Ollama native API could not be reached") from exc


class OllamaNativeProvider(OpenAICompatibleProvider):
    """Ollama provider using native /api/chat endpoint with context control.

    When provider_options contains 'context_tokens', this provider uses Ollama's
    native API with options.num_ctx on every request, preserving the context
    allocation through tool continuations, retries, streams, and HITL resume.

    Without context_tokens, falls back to OpenAI-compatible /v1 endpoint.
    """

    provider_name = "ollama-native"
    capabilities = ProviderCapabilities(
        chat_completions=True,
        streaming=True,
        native_streaming=True,
        tool_streaming=True,
        local=True,
        tools=True,
        structured_outputs=True,
        image_input=True,
        multimodal=True,
        reasoning=True,
        reasoning_effort=True,
    )

    def __init__(self, config: Any):
        raw_base = getattr(config, "base_url", None) or "http://localhost:11434"
        native_root = str(raw_base).rstrip("/")
        if native_root.endswith("/v1"):
            native_root = native_root[:-3]
        self._base_url = native_root
        if not getattr(config, "base_url", None):
            try:
                setattr(config, "base_url", f"{native_root}/v1")
            except Exception:
                pass
        super().__init__(config)

        self._parameter_lock = threading.RLock()
        self._parameter_policies = OrderedDict()
        self._context_tokens: Optional[int] = None
        self._num_predict: Optional[int] = None

    def _get_context_tokens(self, request: ModelRequest) -> Optional[int]:
        """Get context tokens from request provider_options."""
        options = getattr(request, "provider_options", None) or {}
        value = options.get("context_tokens")
        if value is None:
            return None
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ProviderError(
                f"context_tokens must be a positive integer, got {value!r}"
            )
        return value

    def _get_max_output_tokens(self, request: ModelRequest) -> int:
        """Get max output tokens from request."""
        max_output = request.max_output_tokens or getattr(
            self.config, "max_output_tokens", 1000
        )
        return int(max_output) if max_output is not None else 1000

    def _use_responses_api(self, request: ModelRequest) -> bool:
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

    def _model_name(self) -> str:
        return str(getattr(self.config, "model", None) or "local-model")

    def _client_default_headers(self) -> Dict[str, str]:
        return {}

    @staticmethod
    def _validate_base_url(base_url: str) -> None:
        """Validate Ollama base URL."""
        from urllib.parse import urlparse

        parsed = urlparse(base_url)
        if parsed.scheme not in {"http", "https"}:
            raise ProviderError("Ollama base_url must use http or https")
        if not parsed.netloc or not parsed.hostname:
            raise ProviderError("Ollama base_url must include a host")
        if parsed.username or parsed.password:
            raise ProviderError("Ollama base_url must not include credentials")

    def _apply_chat_completion_model_constraints(
        self, call_params: Dict[str, Any]
    ) -> None:
        pass

    def _invoke_chat_completions(
        self,
        request: ModelRequest,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> ModelResponse:
        context_tokens = self._get_context_tokens(request)
        if context_tokens is not None:
            return self._invoke_native_chat(
                request, tools=tools, context_tokens=context_tokens
            )
        return super()._invoke_chat_completions(request, tools=tools)

    def _invoke_native_chat(
        self,
        request: ModelRequest,
        tools: Optional[List[Dict[str, Any]]] = None,
        context_tokens: int = 4096,
    ) -> ModelResponse:
        timeout = float(getattr(self.config, "timeout", None) or 60)

        messages = [
            self._format_message_for_ollama_native(message)
            for message in request.messages
        ]

        payload: Dict[str, Any] = {
            "model": request.model or self._model_name(),
            "messages": messages,
            "stream": False,
            "options": {
                "num_ctx": context_tokens,
            },
        }

        if request.temperature is not None:
            payload["options"]["temperature"] = request.temperature

        max_output = self._get_max_output_tokens(request)
        if max_output:
            payload["options"]["num_predict"] = max_output

        if tools:
            payload["tools"] = self._format_tools_for_ollama_native(tools)
        elif request.tools:
            payload["tools"] = self._format_tool_specs_for_ollama_native(request.tools)

        if request.response_schema is not None:
            payload["format"] = self._format_ollama_response_schema(
                request.response_schema
            )
        if "think" in request.provider_options:
            payload["think"] = bool(request.provider_options["think"])

        response = _fetch_ollama_native(
            self._base_url,
            "/api/chat",
            headers={},
            timeout=timeout,
            payload=payload,
        )
        if request.provider_options.get(
            "empty_reply_retry", True
        ) is not False and self._should_retry_empty_thinking(response, payload):
            retry_payload = {**payload, "think": False}
            response = _fetch_ollama_native(
                self._base_url,
                "/api/chat",
                headers={},
                timeout=timeout,
                payload=retry_payload,
            )
            payload = retry_payload
        return self._ollama_native_response(response, payload)

    @staticmethod
    def _should_retry_empty_thinking(
        response: Dict[str, Any], payload: Dict[str, Any]
    ) -> bool:
        """Return True when Ollama hit length during thinking with empty content."""
        if payload.get("think") is True or payload.get("think") is False:
            return False
        if response.get("done_reason") != "length":
            return False
        message = response.get("message") or {}
        if message.get("tool_calls"):
            return False
        if str(message.get("content") or "").strip():
            return False
        return bool(message.get("thinking"))

    def _ollama_native_response(
        self, response: Dict[str, Any], call_params: Dict[str, Any]
    ) -> ModelResponse:
        message = response.get("message", {})
        content = message.get("content", "")
        raw_thinking = message.get("thinking")
        reasoning = (
            raw_thinking if isinstance(raw_thinking, str) and raw_thinking else None
        )

        tool_calls: List[ToolCall] = []
        raw_tool_calls: List[Dict[str, Any]] = []
        tool_calls_list = message.get("tool_calls", [])
        if tool_calls_list:
            for idx, tc in enumerate(tool_calls_list):
                raw_tool_calls.append(tc)
                func = tc.get("function", {})
                tool_calls.append(
                    ToolCall(
                        id=tc.get("id") or f"call_{idx}",
                        name=func.get("name", ""),
                        arguments=func.get("arguments", {}),
                        raw=tc,
                    )
                )

        usage: Optional[Usage] = None
        if "done" in response:
            stats = response.get("stats", {})
            if stats:
                prompt_tokens = stats.get("prompt_eval_count")
                completion_tokens = stats.get("eval_count")
                if prompt_tokens is not None or completion_tokens is not None:
                    usage = Usage(
                        input_tokens=prompt_tokens or 0,
                        output_tokens=completion_tokens or 0,
                        total_tokens=((prompt_tokens or 0) + (completion_tokens or 0)),
                    )

        meta: Dict[str, Any] = {
            "openai_endpoint": "chat.completions",
            "assistant_tool_calls": raw_tool_calls,
            "ollama_native": True,
            "ollama_context_tokens": call_params.get("options", {}).get("num_ctx"),
            "ollama_native_messages": list(call_params.get("messages") or []),
        }
        if reasoning is not None:
            meta["reasoning_kind"] = "full"
        return ModelResponse(
            content=content,
            reasoning=reasoning,
            provider="ollama-native",
            model=call_params.get("model", "local-model"),
            tool_calls=tool_calls if tool_calls else [],
            raw=response,
            usage=usage,
            finish_reason=response.get("done_reason"),
            metadata=meta,
        )

    def _format_message_for_ollama_native(self, message: Any) -> Dict[str, Any]:
        """Format a message for Ollama native API."""
        formatted: Dict[str, Any] = {"role": message.role}

        if hasattr(message, "content"):
            content = message.content
            if isinstance(content, list):
                parts = []
                for part in content:
                    if isinstance(part, dict):
                        if part.get("type") == "text":
                            parts.append(part.get("text", ""))
                    elif hasattr(part, "type") and hasattr(part, "text"):
                        if part.type == "text":
                            parts.append(part.text)
                formatted["content"] = "\n".join(parts)
            elif content:
                formatted["content"] = str(content)

        if hasattr(message, "tool_call_id") and message.tool_call_id:
            formatted["tool_call_id"] = message.tool_call_id

        return formatted

    def _format_tools_for_ollama_native(
        self, tools: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Format OpenAI-style or legacy Praval tool dicts for Ollama native API."""
        from ..model_runtime import legacy_tool_to_spec

        formatted_tools = []
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            func = tool.get("function")
            if isinstance(func, dict):
                formatted_tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": func.get("name"),
                            "description": func.get("description", ""),
                            "parameters": func.get("parameters", {}),
                        },
                    }
                )
            elif callable(func):
                spec = legacy_tool_to_spec(tool)
                if spec is not None:
                    formatted_tools.append(
                        {
                            "type": "function",
                            "function": {
                                "name": spec.name,
                                "description": spec.description,
                                "parameters": spec.parameters,
                            },
                        }
                    )
        return formatted_tools

    def _format_tool_specs_for_ollama_native(
        self, tool_specs: List[Any]
    ) -> List[Dict[str, Any]]:
        """Format ToolSpec objects for Ollama native API."""
        formatted_tools = []
        for spec in tool_specs:
            params = getattr(spec, "parameters", {}) or {}
            formatted_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": getattr(spec, "name", ""),
                        "description": getattr(spec, "description", ""),
                        "parameters": params,
                    },
                }
            )
        return formatted_tools

    def _format_ollama_response_schema(self, schema: Any) -> str:
        """Format a response schema for Ollama's 'format' parameter."""
        return json.dumps(
            {
                "name": getattr(schema, "name", "response"),
                "schema": getattr(schema, "json_schema", {}),
                "strict": getattr(schema, "strict", False),
            }
        )

    def stream(
        self,
        request: ModelRequest,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> Iterator[ModelEvent]:
        """Stream Ollama responses as provider-neutral events."""
        context_tokens = self._get_context_tokens(request)
        if context_tokens is not None:
            yield from self._stream_native_chat(
                request, tools=tools, context_tokens=context_tokens
            )
        else:
            yield from super().stream(request, tools=tools)

    def _stream_native_chat(
        self,
        request: ModelRequest,
        tools: Optional[List[Dict[str, Any]]] = None,
        context_tokens: int = 4096,
        messages_override: Optional[List[Dict[str, Any]]] = None,
    ) -> Iterator[ModelEvent]:
        """Stream from Ollama native /api/chat endpoint."""
        timeout = float(getattr(self.config, "timeout", None) or 60)

        messages = (
            list(messages_override)
            if messages_override is not None
            else [
                self._format_message_for_ollama_native(message)
                for message in request.messages
            ]
        )

        payload: Dict[str, Any] = {
            "model": request.model or self._model_name(),
            "messages": messages,
            "options": {
                "num_ctx": context_tokens,
            },
            "stream": True,
        }

        if request.temperature is not None:
            payload["options"]["temperature"] = request.temperature

        max_output = self._get_max_output_tokens(request)
        if max_output:
            payload["options"]["num_predict"] = max_output

        if tools:
            payload["tools"] = self._format_tools_for_ollama_native(tools)
        elif request.tools:
            payload["tools"] = self._format_tool_specs_for_ollama_native(request.tools)

        if request.response_schema is not None:
            payload["format"] = self._format_ollama_response_schema(
                request.response_schema
            )

        emit_reasoning = bool(request.stream_options.get("reasoning", True))
        content_parts: List[str] = []
        reasoning_parts: List[str] = []
        saw_native_thinking = False
        think_splitter = ThinkTagSplitter()
        tool_calls: List[Dict[str, Any]] = []
        usage: Optional[Usage] = None
        finish_reason: Optional[str] = None
        last_chunk: Dict[str, Any] = {}

        for chunk in _fetch_ollama_native_stream(
            self._base_url,
            "/api/chat",
            headers={},
            timeout=timeout,
            payload=payload,
        ):
            last_chunk = chunk

            if "error" in chunk:
                yield ModelEvent(
                    type="error",
                    metadata={"message": str(chunk.get("error"))},
                )
                continue

            message = chunk.get("message", {})
            thinking_delta = message.get("thinking")
            if isinstance(thinking_delta, str) and thinking_delta:
                saw_native_thinking = True
                reasoning_parts.append(thinking_delta)
                if emit_reasoning:
                    yield ModelEvent(type="reasoning_delta", delta=thinking_delta)
            delta_content = message.get("content", "")
            if delta_content:
                if not saw_native_thinking:
                    for kind, fragment in think_splitter.feed(str(delta_content)):
                        if kind == "reasoning":
                            reasoning_parts.append(fragment)
                            if emit_reasoning:
                                yield ModelEvent(type="reasoning_delta", delta=fragment)
                        else:
                            content_parts.append(fragment)
                            yield ModelEvent(type="delta", delta=fragment)
                else:
                    content_parts.append(str(delta_content))
                    yield ModelEvent(type="delta", delta=str(delta_content))

            if chunk.get("done"):
                finish_reason = chunk.get("done_reason")
                stats = chunk.get("stats", {})
                prompt_tokens = (
                    stats.get("prompt_eval_count")
                    if stats
                    else chunk.get("prompt_eval_count")
                )
                completion_tokens = (
                    stats.get("eval_count") if stats else chunk.get("eval_count")
                )
                if prompt_tokens is not None or completion_tokens is not None:
                    usage = Usage(
                        input_tokens=prompt_tokens or 0,
                        output_tokens=completion_tokens or 0,
                        total_tokens=((prompt_tokens or 0) + (completion_tokens or 0)),
                    )

            raw_tool_calls = message.get("tool_calls", [])
            if raw_tool_calls:
                for tc in raw_tool_calls:
                    tool_calls.append(tc)

        for kind, fragment in think_splitter.flush():
            if kind == "reasoning":
                reasoning_parts.append(fragment)
                if emit_reasoning:
                    yield ModelEvent(type="reasoning_delta", delta=fragment)
            else:
                content_parts.append(fragment)
                yield ModelEvent(type="delta", delta=fragment)

        final_tool_calls: List[ToolCall] = []
        for idx, tc in enumerate(tool_calls):
            func = tc.get("function", {})
            final_tool_calls.append(
                ToolCall(
                    id=tc.get("id") or f"ollama-call-{idx}",
                    name=func.get("name", ""),
                    arguments=func.get("arguments", {}),
                    raw=tc,
                )
            )

        reasoning_text = "".join(reasoning_parts) or None
        meta: Dict[str, Any] = {
            "openai_endpoint": "chat.completions",
            "assistant_tool_calls": tool_calls,
            "ollama_native": True,
            "ollama_context_tokens": payload.get("options", {}).get("num_ctx"),
            "ollama_native_messages": list(payload.get("messages") or []),
        }
        if reasoning_text is not None:
            meta["reasoning_kind"] = "full"
        final_response = ModelResponse(
            content="".join(content_parts),
            reasoning=reasoning_text,
            provider="ollama-native",
            model=payload.get("model", "local-model"),
            tool_calls=final_tool_calls if final_tool_calls else [],
            raw=last_chunk,
            usage=usage,
            finish_reason=finish_reason,
            metadata=meta,
        )

        if usage:
            yield ModelEvent(type="usage", usage=usage)
        yield ModelEvent(type="final", response=final_response, usage=usage)

    def _build_native_continuation_messages(
        self,
        request: ModelRequest,
        response: ModelResponse,
        results: List[Any],
    ) -> List[Dict[str, Any]]:
        prior_messages = response.metadata.get("ollama_native_messages")
        if isinstance(prior_messages, list) and prior_messages:
            messages = list(prior_messages)
        else:
            messages = [
                self._format_message_for_ollama_native(message)
                for message in request.messages
            ]
        assistant_msg: Dict[str, Any] = {
            "role": "assistant",
            "content": response.content or "",
        }
        if response.tool_calls:
            assistant_msg["tool_calls"] = [
                {
                    "function": {
                        "name": tc.name,
                        "arguments": (
                            tc.arguments if isinstance(tc.arguments, dict) else {}
                        ),
                    }
                }
                for tc in response.tool_calls
            ]
        messages.append(assistant_msg)
        for result in results:
            messages.append(
                {
                    "role": "tool",
                    "content": str(getattr(result, "content", result)),
                    "tool_name": str(getattr(result, "name", "")),
                }
            )
        return messages

    def stream_continue_with_tool_results(
        self,
        request: ModelRequest,
        response: ModelResponse,
        results: List[Any],
    ) -> Iterator[ModelEvent]:
        """Stream an Ollama native continuation round retaining ``num_ctx``."""
        context_tokens = self._get_context_tokens(request) or response.metadata.get(
            "ollama_context_tokens"
        )
        if context_tokens is None:
            yield from super().stream_continue_with_tool_results(
                request, response, results
            )
            return
        messages = self._build_native_continuation_messages(request, response, results)
        yield from self._stream_native_chat(
            request,
            context_tokens=int(context_tokens),
            messages_override=messages,
        )

    def _build_native_chat_payload(
        self,
        request: ModelRequest,
        *,
        tools: Optional[List[Dict[str, Any]]] = None,
        context_tokens: int = 4096,
        stream: bool = False,
    ) -> Dict[str, Any]:
        messages = [
            self._format_message_for_ollama_native(message)
            for message in request.messages
        ]
        payload: Dict[str, Any] = {
            "model": request.model or self._model_name(),
            "messages": messages,
            "stream": bool(stream),
            "options": {"num_ctx": context_tokens},
        }
        if request.temperature is not None:
            payload["options"]["temperature"] = request.temperature
        max_output = self._get_max_output_tokens(request)
        if max_output:
            payload["options"]["num_predict"] = max_output
        if tools:
            payload["tools"] = self._format_tools_for_ollama_native(tools)
        elif request.tools:
            payload["tools"] = self._format_tool_specs_for_ollama_native(request.tools)
        if request.response_schema is not None:
            payload["format"] = self._format_ollama_response_schema(
                request.response_schema
            )
        return payload

    async def ainvoke(
        self,
        request: ModelRequest,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> ModelResponse:
        """Invoke Ollama native /api/chat asynchronously with ``num_ctx``."""
        context_tokens = self._get_context_tokens(request)
        if context_tokens is None:
            return await super().ainvoke(request, tools=tools)
        payload = self._build_native_chat_payload(
            request, tools=tools, context_tokens=context_tokens, stream=False
        )
        timeout = float(request.timeout or getattr(self.config, "timeout", None) or 60)
        data = await _afetch_ollama_native(
            self._base_url,
            "/api/chat",
            payload=payload,
            timeout=timeout,
        )
        if self._should_retry_empty_thinking(data, payload):
            retry_payload = {**payload, "think": False}
            data = await _afetch_ollama_native(
                self._base_url,
                "/api/chat",
                payload=retry_payload,
                timeout=timeout,
            )
            payload = retry_payload
        return self._ollama_native_response(data, payload)

    def continue_with_tool_results(
        self,
        request: ModelRequest,
        response: ModelResponse,
        results: List[Any],
    ) -> ModelResponse:
        """Continue an Ollama native tool round while retaining ``num_ctx``."""
        context_tokens = self._get_context_tokens(request) or response.metadata.get(
            "ollama_context_tokens"
        )
        if context_tokens is None:
            return super().continue_with_tool_results(request, response, results)

        prior_messages = response.metadata.get("ollama_native_messages")
        if isinstance(prior_messages, list) and prior_messages:
            messages = list(prior_messages)
        else:
            messages = [
                self._format_message_for_ollama_native(message)
                for message in request.messages
            ]

        assistant_msg: Dict[str, Any] = {
            "role": "assistant",
            "content": response.content or "",
        }
        if response.tool_calls:
            assistant_msg["tool_calls"] = [
                {
                    "function": {
                        "name": tc.name,
                        "arguments": (
                            tc.arguments if isinstance(tc.arguments, dict) else {}
                        ),
                    }
                }
                for tc in response.tool_calls
            ]
        messages.append(assistant_msg)

        for result in results:
            messages.append(
                {
                    "role": "tool",
                    "content": str(getattr(result, "content", result)),
                    "tool_name": str(getattr(result, "name", "")),
                }
            )

        payload: Dict[str, Any] = {
            "model": request.model or self._model_name(),
            "messages": messages,
            "stream": False,
            "options": {"num_ctx": int(context_tokens)},
        }
        if request.temperature is not None:
            payload["options"]["temperature"] = request.temperature
        max_output = self._get_max_output_tokens(request)
        if max_output:
            payload["options"]["num_predict"] = max_output
        if request.tools:
            payload["tools"] = self._format_tool_specs_for_ollama_native(request.tools)
        if request.response_schema is not None:
            payload["format"] = self._format_ollama_response_schema(
                request.response_schema
            )
        timeout = float(request.timeout or getattr(self.config, "timeout", None) or 60)
        data = _fetch_ollama_native(
            self._base_url,
            "/api/chat",
            headers={},
            timeout=timeout,
            payload=payload,
        )
        return self._ollama_native_response(data, payload)

    async def acontinue_with_tool_results(
        self,
        request: ModelRequest,
        response: ModelResponse,
        results: List[Any],
    ) -> ModelResponse:
        """Continue Ollama native tool round asynchronously, retaining ``num_ctx``."""
        context_tokens = self._get_context_tokens(request) or response.metadata.get(
            "ollama_context_tokens"
        )
        if context_tokens is None:
            return await super().acontinue_with_tool_results(request, response, results)
        return await asyncio.to_thread(
            self.continue_with_tool_results, request, response, results
        )

    async def _astream_native_chat(
        self,
        request: ModelRequest,
        *,
        tools: Optional[List[Dict[str, Any]]] = None,
        context_tokens: int = 4096,
        messages_override: Optional[List[Dict[str, Any]]] = None,
    ) -> AsyncIterator[ModelEvent]:
        payload = self._build_native_chat_payload(
            request, tools=tools, context_tokens=context_tokens, stream=True
        )
        if messages_override is not None:
            payload["messages"] = list(messages_override)
        timeout = float(request.timeout or getattr(self.config, "timeout", None) or 60)
        emit_reasoning = bool(request.stream_options.get("reasoning", True))
        content_parts: List[str] = []
        reasoning_parts: List[str] = []
        saw_native_thinking = False
        think_splitter = ThinkTagSplitter()
        tool_calls: List[Dict[str, Any]] = []
        usage: Optional[Usage] = None
        finish_reason: Optional[str] = None
        last_chunk: Dict[str, Any] = {}
        async for chunk in _afetch_ollama_native_stream(
            self._base_url,
            "/api/chat",
            payload=payload,
            timeout=timeout,
        ):
            last_chunk = chunk
            message = chunk.get("message", {})
            thinking_delta = message.get("thinking")
            if isinstance(thinking_delta, str) and thinking_delta:
                saw_native_thinking = True
                reasoning_parts.append(thinking_delta)
                if emit_reasoning:
                    yield ModelEvent(type="reasoning_delta", delta=thinking_delta)
            delta = message.get("content", "")
            if delta:
                if not saw_native_thinking:
                    for kind, fragment in think_splitter.feed(str(delta)):
                        if kind == "reasoning":
                            reasoning_parts.append(fragment)
                            if emit_reasoning:
                                yield ModelEvent(type="reasoning_delta", delta=fragment)
                        else:
                            content_parts.append(fragment)
                            yield ModelEvent(type="delta", delta=fragment)
                else:
                    content_parts.append(str(delta))
                    yield ModelEvent(type="delta", delta=str(delta))
            if chunk.get("done"):
                finish_reason = chunk.get("done_reason") or "stop"
                prompt_tokens = chunk.get("prompt_eval_count")
                eval_tokens = chunk.get("eval_count")
                if prompt_tokens is not None or eval_tokens is not None:
                    usage = Usage(
                        input_tokens=prompt_tokens or 0,
                        output_tokens=eval_tokens or 0,
                        total_tokens=(prompt_tokens or 0) + (eval_tokens or 0),
                    )
            raw_tool_calls = message.get("tool_calls", [])
            if raw_tool_calls:
                tool_calls.extend(raw_tool_calls)
        for kind, fragment in think_splitter.flush():
            if kind == "reasoning":
                reasoning_parts.append(fragment)
                if emit_reasoning:
                    yield ModelEvent(type="reasoning_delta", delta=fragment)
            else:
                content_parts.append(fragment)
                yield ModelEvent(type="delta", delta=fragment)
        final_tool_calls = [
            ToolCall(
                id=tc.get("id") or f"ollama-call-{idx}",
                name=tc.get("function", {}).get("name", ""),
                arguments=tc.get("function", {}).get("arguments", {}),
                raw=tc,
            )
            for idx, tc in enumerate(tool_calls)
        ]
        reasoning_text = "".join(reasoning_parts) or None
        meta: Dict[str, Any] = {
            "openai_endpoint": "chat.completions",
            "assistant_tool_calls": tool_calls,
            "ollama_native": True,
            "ollama_context_tokens": context_tokens,
            "ollama_native_messages": list(payload.get("messages") or []),
        }
        if reasoning_text is not None:
            meta["reasoning_kind"] = "full"
        final_response = ModelResponse(
            content="".join(content_parts),
            reasoning=reasoning_text,
            provider="ollama-native",
            model=payload.get("model", "local-model"),
            tool_calls=final_tool_calls,
            raw=last_chunk,
            usage=usage,
            finish_reason=finish_reason,
            metadata=meta,
        )
        if usage:
            yield ModelEvent(type="usage", usage=usage)
        yield ModelEvent(type="final", response=final_response, usage=usage)

    async def astream(
        self,
        request: ModelRequest,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> AsyncIterator[ModelEvent]:
        """Stream Ollama native /api/chat asynchronously with ``num_ctx``."""
        context_tokens = self._get_context_tokens(request)
        if context_tokens is None:
            async for event in super().astream(request, tools=tools):
                yield event
            return
        async for event in self._astream_native_chat(
            request, tools=tools, context_tokens=context_tokens
        ):
            yield event

    async def astream_continue_with_tool_results(
        self,
        request: ModelRequest,
        response: ModelResponse,
        results: List[Any],
    ) -> AsyncIterator[ModelEvent]:
        """Asynchronously stream an Ollama native tool continuation round."""
        context_tokens = self._get_context_tokens(request) or response.metadata.get(
            "ollama_context_tokens"
        )
        if context_tokens is None:
            async for event in super().astream_continue_with_tool_results(
                request, response, results
            ):
                yield event
            return
        messages = self._build_native_continuation_messages(request, response, results)
        async for event in self._astream_native_chat(
            request,
            context_tokens=int(context_tokens),
            messages_override=messages,
        ):
            yield event
