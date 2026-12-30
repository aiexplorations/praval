"""Gemini provider implementation."""

from __future__ import annotations

import asyncio
import copy
import io
import json
import os
import urllib.error
import urllib.request
from typing import Any, AsyncIterator, Dict, Iterator, List, Optional, Set

import aiohttp

from ..core.exceptions import ProviderError
from ..model_runtime import (
    call_with_retries,
    execute_legacy_tool_call,
    max_provider_retries,
)
from ..models import (
    ContentPart,
    ModelEvent,
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    ToolCall,
    ToolResult,
    Usage,
)
from .errors import map_gemini_http_error, map_provider_exception
from .registry import reasoning_parameters
from .usage import gemini_usage


def _redact_secret(message: str, secret: Optional[str]) -> str:
    if message and secret:
        return message.replace(secret, "***")
    return message


class GeminiProvider:
    """Google Gemini provider using the public REST API."""

    provider_name = "gemini"
    capabilities = ProviderCapabilities(
        tools=True,
        streaming=True,
        native_streaming=True,
        tool_streaming=True,
        structured_outputs=True,
        json_schema_mode="json_schema",
        multimodal=True,
        image_input=True,
        file_input=True,
        audio_input=True,
        video_input=True,
        reasoning=True,
        embeddings=True,
    )

    def __init__(self, config: Any):
        self.config = config
        api_key_env = getattr(config, "api_key_env", None) or "GEMINI_API_KEY"
        # Strip whitespace from keys read from env files: http.client rejects
        # a header value ending in a newline and quotes it in the error.
        self.api_key = (
            os.getenv(api_key_env) or os.getenv("GOOGLE_API_KEY") or ""
        ).strip() or None
        if not self.api_key and not getattr(config, "base_url", None):
            raise ProviderError(
                f"{api_key_env} or GOOGLE_API_KEY environment variable not set"
            )
        self.base_url = (
            getattr(config, "base_url", None)
            or "https://generativelanguage.googleapis.com/v1beta"
        )
        self._async_session: Optional[Any] = None

    def generate(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        hitl_context: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Generate a response from Gemini."""
        payload = self._build_payload(messages, tools)
        try:
            data = self._post_json("generateContent", payload)
        except Exception as e:
            raise self._provider_error(e, "Gemini API error") from e

        function_calls = self._extract_function_calls(data)
        if function_calls:
            return self._handle_function_calls(
                function_calls=function_calls,
                available_tools=tools or [],
                messages=messages,
                request=None,
                hitl_context=hitl_context,
            ).content

        return self._extract_text(data)

    def invoke(
        self,
        request: ModelRequest,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> ModelResponse:
        """Invoke Gemini through the provider-neutral adapter surface."""
        payload = self._build_payload(
            [message.model_dump(exclude_none=True) for message in request.messages],
            tools,
            request=request,
        )
        try:
            data = self._post_json("generateContent", payload, timeout=request.timeout)
        except Exception as e:
            raise self._provider_error(e, "Gemini API error") from e

        function_calls = self._extract_function_calls(data)
        if function_calls:
            return self._runtime_tool_call_response(data, payload, function_calls)

        return self._model_response_from_gemini(data, self._model_name())

    def continue_with_tool_results(
        self,
        request: ModelRequest,
        response: ModelResponse,
        tool_results: List[ToolResult],
    ) -> ModelResponse:
        """Submit runtime-executed function results to Gemini."""
        template = response.metadata.get("gemini_payload")
        contents = response.metadata.get("gemini_contents")
        if not isinstance(template, dict) or not isinstance(contents, list):
            raise ProviderError("Gemini tool continuation state is missing")

        payload = dict(template)
        payload["contents"] = list(contents)
        native_ids = self._native_function_call_ids(contents)
        payload["contents"].append(
            {
                "role": "user",
                "parts": [
                    self._function_response_part(
                        result,
                        call_id=(
                            result.tool_call_id
                            if result.tool_call_id in native_ids
                            else None
                        ),
                    )
                    for result in tool_results
                ],
            }
        )
        try:
            data = self._post_json(
                "generateContent",
                payload,
                timeout=request.timeout,
            )
        except Exception as e:
            raise self._provider_error(e, "Gemini API error") from e

        function_calls = self._extract_function_calls(
            data, id_offset=self._content_function_call_count(payload["contents"])
        )
        if function_calls:
            return self._runtime_tool_call_response(data, payload, function_calls)
        return self._model_response_from_gemini(data, self._model_name())

    def _extract_reasoning(self, data: Dict[str, Any]) -> Optional[str]:
        """Extract thought=True text parts from a Gemini response."""
        parts: List[str] = []
        for candidate in data.get("candidates", []) or []:
            content = candidate.get("content") or {}
            for part in content.get("parts", []) or []:
                if isinstance(part, dict) and part.get("thought") is True:
                    text = part.get("text")
                    if isinstance(text, str) and text:
                        parts.append(text)
        return "\n\n".join(parts) if parts else None

    def _extract_finish_reason(self, data: Dict[str, Any]) -> Optional[str]:
        candidates = data.get("candidates", []) or []
        if candidates and isinstance(candidates[0], dict):
            reason = candidates[0].get("finishReason")
            if isinstance(reason, str):
                return reason
        return None

    def _model_response_from_gemini(
        self, data: Dict[str, Any], model: str
    ) -> ModelResponse:
        reasoning = self._extract_reasoning(data)
        metadata: Dict[str, Any] = {}
        if reasoning is not None:
            metadata["reasoning_kind"] = "summary"
        return ModelResponse(
            content=self._extract_text(data),
            reasoning=reasoning,
            provider=self.provider_name,
            model=model,
            raw=data,
            usage=gemini_usage(data),
            finish_reason=self._extract_finish_reason(data),
            metadata=metadata,
        )

    def _build_continuation_payload(
        self,
        request: ModelRequest,
        response: ModelResponse,
        tool_results: List[ToolResult],
    ) -> Dict[str, Any]:
        template = response.metadata.get("gemini_payload")
        contents = response.metadata.get("gemini_contents")
        if not isinstance(template, dict) or not isinstance(contents, list):
            raise ProviderError("Gemini tool continuation state is missing")
        payload = dict(template)
        payload["contents"] = copy.deepcopy(list(contents))
        native_ids = self._native_function_call_ids(contents)
        payload["contents"].append(
            {
                "role": "user",
                "parts": [
                    self._function_response_part(
                        result,
                        call_id=(
                            result.tool_call_id
                            if result.tool_call_id in native_ids
                            else None
                        ),
                    )
                    for result in tool_results
                ],
            }
        )
        return payload

    def _finalize_stream_response(
        self,
        payload: Dict[str, Any],
        *,
        content_parts: List[str],
        reasoning_parts: List[str],
        model_parts: List[Dict[str, Any]],
        function_calls: List[Dict[str, Any]],
        usage: Optional[Usage],
        finish_reason: Optional[str],
    ) -> ModelResponse:
        content = "".join(content_parts)
        reasoning_text = "".join(reasoning_parts) or None
        metadata: Dict[str, Any] = {}
        if reasoning_text is not None:
            metadata["reasoning_kind"] = "summary"
        tool_calls: List[ToolCall] = []
        if function_calls:
            tool_calls = [
                ToolCall(
                    id=str(call["id"]),
                    name=str(call["name"]),
                    arguments=(
                        call.get("args") if isinstance(call.get("args"), dict) else {}
                    ),
                    raw=call.get("raw"),
                )
                for call in function_calls
            ]
            template = {k: v for k, v in payload.items() if k != "contents"}
            contents = list(payload.get("contents") or [])
            contents.append({"role": "model", "parts": copy.deepcopy(model_parts)})
            metadata["gemini_payload"] = template
            metadata["gemini_contents"] = contents
        return ModelResponse(
            content=content,
            reasoning=reasoning_text,
            provider=self.provider_name,
            model=self._model_name(),
            tool_calls=tool_calls,
            usage=usage,
            finish_reason=finish_reason,
            metadata=metadata,
        )

    def _stream_payload(
        self,
        request: ModelRequest,
        payload: Dict[str, Any],
    ) -> Iterator[ModelEvent]:
        emit_reasoning = bool(request.stream_options.get("reasoning", True))
        content_parts: List[str] = []
        reasoning_parts: List[str] = []
        model_parts: List[Dict[str, Any]] = []
        function_calls: List[Dict[str, Any]] = []
        id_offset = self._content_function_call_count(payload.get("contents") or [])
        usage: Optional[Usage] = None
        finish_reason: Optional[str] = None
        try:
            for data in self._post_stream(
                "streamGenerateContent",
                payload,
                timeout=request.timeout,
            ):
                usage = gemini_usage(data) or usage
                fr = self._extract_finish_reason(data)
                if fr is not None:
                    finish_reason = fr
                candidate_parts = self._candidate_content(data).get("parts") or []
                for part in candidate_parts:
                    if isinstance(part, dict):
                        model_parts.append(copy.deepcopy(part))
                r_text = self._extract_reasoning(data)
                if r_text:
                    reasoning_parts.append(r_text)
                    if emit_reasoning:
                        yield ModelEvent(type="reasoning_delta", delta=r_text)
                text = self._extract_text(data)
                if text:
                    content_parts.append(text)
                    yield ModelEvent(type="delta", delta=text)
                chunk_calls = self._extract_function_calls(
                    data, id_offset=id_offset + len(function_calls)
                )
                if chunk_calls:
                    function_calls.extend(chunk_calls)
        except Exception as e:
            error = self._provider_error(e, "Gemini streaming error")
            yield ModelEvent(type="error", metadata={"message": error.message})
            raise error from e
        response = self._finalize_stream_response(
            payload,
            content_parts=content_parts,
            reasoning_parts=reasoning_parts,
            model_parts=model_parts,
            function_calls=function_calls,
            usage=usage,
            finish_reason=finish_reason,
        )
        if usage is not None:
            yield ModelEvent(type="usage", usage=usage)
        yield ModelEvent(type="final", response=response, usage=usage)

    def stream(
        self,
        request: ModelRequest,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> Iterator[ModelEvent]:
        """Stream Gemini responses as provider-neutral events."""
        payload = self._build_payload(
            [message.model_dump(exclude_none=True) for message in request.messages],
            tools,
            request=request,
        )
        yield from self._stream_payload(request, payload)

    def stream_continue_with_tool_results(
        self,
        request: ModelRequest,
        response: ModelResponse,
        tool_results: List[ToolResult],
    ) -> Iterator[ModelEvent]:
        """Stream a Gemini continuation round after executing tools."""
        payload = self._build_continuation_payload(request, response, tool_results)
        yield from self._stream_payload(request, payload)

    def close(self) -> None:
        """Gemini REST provider does not hold persistent resources."""

    def _provider_error(self, exc: BaseException, prefix: str) -> ProviderError:
        """Map a REST failure, reading and redacting an HTTP error body."""
        if isinstance(exc, urllib.error.HTTPError):
            return map_gemini_http_error(
                exc,
                prefix=prefix,
                model=self._model_name(),
                redact=lambda text: _redact_secret(text, self.api_key),
            )
        return map_provider_exception(
            exc,
            provider=self.provider_name,
            model=self._model_name(),
            message=f"{prefix}: {_redact_secret(str(exc), self.api_key)}",
        )

    def _model_name(self) -> str:
        return str(getattr(self.config, "model", None) or "gemini-3.5-flash")

    def _max_output_tokens(self) -> int:
        return int(
            getattr(self.config, "max_output_tokens", None)
            or getattr(self.config, "max_tokens", 1000)
        )

    def _build_payload(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        request: Optional[ModelRequest] = None,
    ) -> Dict[str, Any]:
        contents = []
        system_parts: List[str] = []
        for message in messages:
            role = message.get("role", "user")
            content = message.get("content", "")
            if role == "system":
                system_parts.append(self._content_to_text(content))
                continue
            gemini_role = "model" if role == "assistant" else "user"
            contents.append(
                {"role": gemini_role, "parts": self._content_to_parts(content)}
            )

        payload: Dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": (
                    request.temperature
                    if request is not None and request.temperature is not None
                    else getattr(self.config, "temperature", 0.7)
                ),
                "maxOutputTokens": self._max_output_tokens(),
            },
        }
        if request is not None and request.max_output_tokens is not None:
            payload["generationConfig"]["maxOutputTokens"] = request.max_output_tokens
        if payload["generationConfig"].get("temperature") is None:
            payload["generationConfig"].pop("temperature", None)
        if request is not None and request.response_schema is not None:
            payload["generationConfig"]["responseMimeType"] = "application/json"
            payload["generationConfig"]["responseSchema"] = (
                request.response_schema.json_schema or {}
            )
        if request is not None and request.reasoning is not None:
            thinking = dict(reasoning_parameters(request))
            if request.reasoning.budget_tokens is not None:
                thinking.pop("thinkingLevel", None)
                thinking["thinkingBudget"] = request.reasoning.budget_tokens
            if thinking:
                payload["generationConfig"]["thinkingConfig"] = thinking
        if request is not None:
            generation_config = request.provider_options.get("generation_config")
            if isinstance(generation_config, dict):
                payload["generationConfig"].update(generation_config)
        if system_parts:
            payload["systemInstruction"] = {
                "parts": [{"text": "\n\n".join(system_parts)}]
            }
        formatted_tools = self._format_tools(tools or [])
        if not formatted_tools and request is not None and request.tools:
            formatted_tools = [
                {
                    "name": spec.name,
                    "description": spec.description,
                    "parametersJsonSchema": copy.deepcopy(spec.parameters),
                }
                for spec in request.tools
            ]
        if formatted_tools:
            payload["tools"] = [{"functionDeclarations": formatted_tools}]
        return payload

    def _post_json(
        self,
        method: str,
        payload: Dict[str, Any],
        *,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        request = urllib.request.Request(
            self._method_url(method),
            data=json.dumps(payload).encode("utf-8"),
            headers=self._request_headers(),
            method="POST",
        )
        with urllib.request.urlopen(
            request,
            timeout=timeout or getattr(self.config, "timeout", None) or 60,
        ) as response:
            return json.loads(response.read().decode("utf-8"))

    def _post_stream(
        self,
        method: str,
        payload: Dict[str, Any],
        *,
        timeout: Optional[float] = None,
    ) -> Iterator[Dict[str, Any]]:
        request = urllib.request.Request(
            self._method_url(method, stream=True),
            data=json.dumps(payload).encode("utf-8"),
            headers=self._request_headers(),
            method="POST",
        )
        with urllib.request.urlopen(
            request,
            timeout=timeout or getattr(self.config, "timeout", None) or 60,
        ) as response:
            for raw_line in response:
                line = raw_line.decode("utf-8").strip()
                if not line:
                    continue
                if line.startswith("data:"):
                    line = line[len("data:") :].strip()
                if line in {"[DONE]", "DONE"}:
                    break
                yield json.loads(line)

    def _method_url(self, method: str, *, stream: bool = False) -> str:
        """Build the endpoint URL; the API key travels in a header, never here."""
        url = f"{self.base_url}/models/{self._model_name()}:{method}"
        if stream:
            separator = "&" if "?" in url else "?"
            url = f"{url}{separator}alt=sse"
        return url

    def _request_headers(self) -> Dict[str, str]:
        """JSON headers plus ``x-goog-api-key`` when a key is configured.

        Sending the key as a header keeps it out of the URL, so exceptions,
        logs and proxies that quote the URL never carry it.
        """
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["x-goog-api-key"] = self.api_key
        return headers

    def _content_to_parts(self, content: Any) -> List[Dict[str, Any]]:
        if not isinstance(content, list):
            return [{"text": str(content)}]
        parts: List[Dict[str, Any]] = []
        for item in content:
            part = item if isinstance(item, ContentPart) else ContentPart(**item)
            if part.type == "text":
                parts.append({"text": part.text or ""})
            elif part.type in {"image_url", "file_url", "audio_url", "video_url"}:
                parts.append(
                    {
                        "fileData": {
                            "mimeType": self._default_mime_type(part),
                            "fileUri": part.url or "",
                        }
                    }
                )
            elif part.type in {
                "image_base64",
                "file",
                "audio_base64",
                "video_base64",
            }:
                parts.append(
                    {
                        "inlineData": {
                            "mimeType": self._default_mime_type(part),
                            "data": part.data or "",
                        }
                    }
                )
            else:
                raise ProviderError(
                    f"Gemini provider cannot serialize content part type: {part.type}"
                )
        return parts

    def _default_mime_type(self, part: ContentPart) -> str:
        if part.mime_type:
            return part.mime_type
        if part.type.startswith("image"):
            return "image/png"
        if part.type.startswith("audio"):
            return "audio/wav"
        if part.type.startswith("video"):
            return "video/mp4"
        return "application/octet-stream"

    def _content_to_text(self, content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            text_parts = []
            for item in content:
                part = item if isinstance(item, ContentPart) else ContentPart(**item)
                if part.type == "text":
                    text_parts.append(part.text or "")
            return "".join(text_parts)
        return str(content)

    def _format_tools(self, tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        declarations = []
        for tool in tools:
            func = tool.get("function")
            if not callable(func):
                continue
            parameters = tool.get("parameters") or {}
            if parameters.get("type") == "object":
                # The REST API accepts JSON Schema directly. Using its dedicated
                # field preserves nested types/constraints without a lossy
                # conversion to the older Google Schema representation.
                declarations.append(
                    {
                        "name": getattr(func, "__name__", ""),
                        "description": tool.get("description", ""),
                        "parametersJsonSchema": copy.deepcopy(parameters),
                    }
                )
                continue
            declarations.append(
                {
                    "name": getattr(func, "__name__", ""),
                    "description": tool.get("description", ""),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            name: self._gemini_parameter_schema(param_info)
                            for name, param_info in (
                                tool.get("parameters") or {}
                            ).items()
                        },
                        "required": [
                            name
                            for name, param_info in (
                                tool.get("parameters") or {}
                            ).items()
                            if isinstance(param_info, dict)
                            and param_info.get("required", False)
                        ],
                    },
                }
            )
        return declarations

    def _gemini_parameter_schema(self, param_info: Any) -> Dict[str, Any]:
        if not isinstance(param_info, dict):
            return {"type": "STRING"}
        json_type = self._python_type_to_gemini_schema_type(
            str(param_info.get("type", "str"))
        )
        schema: Dict[str, Any] = {"type": json_type}
        if param_info.get("description"):
            schema["description"] = str(param_info["description"])
        if param_info.get("enum"):
            schema["enum"] = list(param_info["enum"])
        return schema

    def _python_type_to_gemini_schema_type(self, python_type: str) -> str:
        mapping = {
            "string": "STRING",
            "integer": "INTEGER",
            "number": "NUMBER",
            "boolean": "BOOLEAN",
            "array": "ARRAY",
            "object": "OBJECT",
            "str": "STRING",
            "int": "INTEGER",
            "float": "NUMBER",
            "bool": "BOOLEAN",
            "list": "ARRAY",
            "dict": "OBJECT",
            "List": "ARRAY",
            "Dict": "OBJECT",
        }
        return mapping.get(python_type, "STRING")

    def _extract_text(self, data: Dict[str, Any]) -> str:
        candidates = data.get("candidates") or []
        if not candidates:
            return ""
        content = candidates[0].get("content") or {}
        parts = content.get("parts") or []
        return "".join(
            str(part.get("text", ""))
            for part in parts
            if isinstance(part, dict) and not part.get("thought")
        )

    def _extract_function_calls(
        self,
        data: Dict[str, Any],
        *,
        id_offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """Return the first candidate's function calls with run-unique ids.

        The API's ``functionCall.id`` is used when present; otherwise ids are
        numbered from ``id_offset``, the count of earlier calls in the run.
        """
        calls: List[Dict[str, Any]] = []
        for part in self._candidate_content(data).get("parts") or []:
            function_call = self._part_function_call(part)
            if function_call is None:
                continue
            name = str(function_call.get("name") or "")
            if not name:
                continue
            native_id = function_call.get("id")
            calls.append(
                {
                    "id": (
                        str(native_id)
                        if native_id
                        else f"gemini-call-{id_offset + len(calls)}"
                    ),
                    "name": name,
                    "args": function_call.get("args") or {},
                    "raw": function_call,
                }
            )
        return calls

    def _candidate_content(self, data: Dict[str, Any]) -> Dict[str, Any]:
        candidates = data.get("candidates") or []
        if not candidates or not isinstance(candidates[0], dict):
            return {}
        content = candidates[0].get("content")
        return content if isinstance(content, dict) else {}

    def _part_function_call(self, part: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(part, dict):
            return None
        function_call = part.get("functionCall") or part.get("function_call")
        return function_call if isinstance(function_call, dict) else None

    def _content_function_call_count(self, contents: List[Dict[str, Any]]) -> int:
        return sum(
            1
            for content in contents
            if isinstance(content, dict) and content.get("role") == "model"
            for part in content.get("parts") or []
            if self._part_function_call(part) is not None
        )

    def _native_function_call_ids(self, contents: List[Dict[str, Any]]) -> Set[str]:
        """Return API-issued call ids from the latest model turn."""
        for content in reversed(contents):
            if isinstance(content, dict) and content.get("role") == "model":
                return {
                    str(function_call["id"])
                    for function_call in (
                        self._part_function_call(part)
                        for part in content.get("parts") or []
                    )
                    if function_call is not None and function_call.get("id")
                }
        return set()

    def _runtime_tool_call_response(
        self,
        data: Dict[str, Any],
        payload: Dict[str, Any],
        function_calls: List[Dict[str, Any]],
    ) -> ModelResponse:
        tool_calls = [
            ToolCall(
                id=str(call["id"]),
                name=str(call["name"]),
                arguments=(
                    call.get("args") if isinstance(call.get("args"), dict) else {}
                ),
                raw=call.get("raw"),
            )
            for call in function_calls
        ]
        template = {key: value for key, value in payload.items() if key != "contents"}
        contents = list(payload.get("contents") or [])
        # Return the model turn exactly as received: Gemini 3 rejects a
        # continuation whose functionCall parts lost their thoughtSignature,
        # and text or thought parts belong to the same turn.
        model_content = copy.deepcopy(self._candidate_content(data))
        model_content["role"] = model_content.get("role") or "model"
        contents.append(model_content)
        return ModelResponse(
            provider=self.provider_name,
            model=self._model_name(),
            tool_calls=tool_calls,
            raw=data,
            usage=gemini_usage(data),
            metadata={
                "gemini_payload": template,
                "gemini_contents": contents,
            },
        )

    def _function_response_part(
        self,
        result: ToolResult,
        *,
        call_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        response: Dict[str, Any] = {"result": result.content}
        if result.is_error:
            response["is_error"] = True
        function_response: Dict[str, Any] = {
            "name": result.name,
            "response": response,
        }
        if call_id:
            # Echo only ids the API issued; generated ids are Praval-local.
            function_response["id"] = call_id
        return {"functionResponse": function_response}

    def _handle_function_calls(
        self,
        *,
        function_calls: List[Dict[str, Any]],
        available_tools: List[Dict[str, Any]],
        messages: List[Dict[str, Any]],
        request: Optional[ModelRequest],
        hitl_context: Optional[Dict[str, Any]],
    ) -> ModelResponse:
        function_response_parts: List[Dict[str, Any]] = []
        tool_calls: List[ToolCall] = []
        tool_results: List[Dict[str, Any]] = []

        for idx, function_call in enumerate(function_calls):
            name = function_call["name"]
            raw_args = function_call.get("args") or {}
            tool_call_id = function_call["id"]
            continuation_state = {
                "schema": "gemini_tool_v1",
                "messages": messages,
                "function_calls": function_calls,
                "current_index": idx,
                "tool_results": list(tool_results),
            }
            result_content = execute_legacy_tool_call(
                hitl_context=hitl_context,
                tool_call_id=tool_call_id,
                function_name=name,
                raw_args=raw_args,
                available_tools=available_tools or [],
                continuation_state=continuation_state,
            )
            tool_calls.append(
                ToolCall(
                    id=tool_call_id,
                    name=name,
                    arguments=raw_args if isinstance(raw_args, dict) else {},
                    raw=function_call.get("raw"),
                )
            )
            tool_results.append(
                {
                    "tool_call_id": tool_call_id,
                    "name": name,
                    "content": result_content,
                }
            )
            function_response_parts.append(
                {
                    "functionResponse": {
                        "name": name,
                        "response": {"result": result_content},
                    }
                }
            )

        followup_payload = self._build_followup_payload(
            messages=messages,
            function_calls=function_calls,
            function_response_parts=function_response_parts,
            available_tools=available_tools,
            request=request,
        )
        try:
            # The tools have already run: retry only this request.
            data = call_with_retries(
                "follow_up",
                lambda: self._post_json(
                    "generateContent",
                    followup_payload,
                    timeout=request.timeout if request is not None else None,
                ),
                retries=max_provider_retries(self.config),
                map_error=lambda exc: self._provider_error(exc, "Gemini API error"),
            )
            content = self._extract_text(data)
        except Exception:
            data = None
            content = "\n".join(result["content"] for result in tool_results)

        return ModelResponse(
            content=content,
            provider=self.provider_name,
            model=self._model_name(),
            tool_calls=tool_calls,
            raw=data,
            usage=gemini_usage(data),
            metadata={"tool_results": tool_results},
        )

    def _build_followup_payload(
        self,
        *,
        messages: List[Dict[str, Any]],
        function_calls: List[Dict[str, Any]],
        function_response_parts: List[Dict[str, Any]],
        available_tools: List[Dict[str, Any]],
        request: Optional[ModelRequest],
    ) -> Dict[str, Any]:
        payload = self._build_payload(messages, available_tools, request=request)
        payload["contents"].append(
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "name": call["name"],
                            "args": call.get("args") or {},
                        }
                    }
                    for call in function_calls
                ],
            }
        )
        payload["contents"].append({"role": "user", "parts": function_response_parts})
        return payload

    def _use_native_async(self) -> bool:
        """Return True when aiohttp should handle async Gemini calls natively."""
        if type(self).invoke is not GeminiProvider.invoke:
            return False
        if getattr(self, "_async_session", None) is not None:
            return True
        if "_post_json" in self.__dict__ or "_post_stream" in self.__dict__:
            return False
        urlopen_mod = getattr(urllib.request.urlopen, "__module__", "")
        if urlopen_mod != "urllib.request":
            return False
        return True

    def _get_async_session(self) -> Any:
        if self._async_session is None or getattr(self._async_session, "closed", False):
            self._async_session = aiohttp.ClientSession()
        return self._async_session

    async def _apost_json(
        self,
        method: str,
        payload: Dict[str, Any],
        *,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        session = self._get_async_session()
        req_timeout = aiohttp.ClientTimeout(
            total=float(timeout or getattr(self.config, "timeout", None) or 60)
        )
        async with session.post(
            self._method_url(method),
            json=payload,
            headers=self._request_headers(),
            timeout=req_timeout,
        ) as response:
            body_text = await response.text()
            if response.status >= 400:
                raise urllib.error.HTTPError(
                    url=self._method_url(method),
                    code=response.status,
                    msg=str(getattr(response, "reason", "") or ""),
                    hdrs=getattr(response, "headers", None),  # type: ignore[arg-type]
                    fp=io.BytesIO(body_text.encode("utf-8")),
                )
            return dict(json.loads(body_text))

    async def _apost_stream(
        self,
        method: str,
        payload: Dict[str, Any],
        *,
        timeout: Optional[float] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        session = self._get_async_session()
        req_timeout = aiohttp.ClientTimeout(
            total=float(timeout or getattr(self.config, "timeout", None) or 60)
        )
        async with session.post(
            self._method_url(method, stream=True),
            json=payload,
            headers=self._request_headers(),
            timeout=req_timeout,
        ) as response:
            if response.status >= 400:
                body_text = await response.text()
                raise urllib.error.HTTPError(
                    url=self._method_url(method, stream=True),
                    code=response.status,
                    msg=str(getattr(response, "reason", "") or ""),
                    hdrs=getattr(response, "headers", None),  # type: ignore[arg-type]
                    fp=io.BytesIO(body_text.encode("utf-8")),
                )
            async for raw_line in response.content:
                line = raw_line.decode("utf-8").strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                yield json.loads(data_str)

    async def ainvoke(
        self,
        request: ModelRequest,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> ModelResponse:
        """Invoke Gemini natively via aiohttp."""
        if not self._use_native_async():

            def _sync_invoke() -> ModelResponse:
                try:
                    return self.invoke(request, tools)
                except TypeError:
                    return self.invoke(request)

            return await asyncio.to_thread(_sync_invoke)
        payload = self._build_payload(
            [message.model_dump(exclude_none=True) for message in request.messages],
            tools,
            request=request,
        )
        try:
            data = await self._apost_json(
                "generateContent",
                payload,
                timeout=request.timeout,
            )
        except Exception as e:
            raise self._provider_error(e, "Gemini API error") from e

        function_calls = self._extract_function_calls(
            data, id_offset=self._content_function_call_count(payload["contents"])
        )
        if function_calls:
            return self._runtime_tool_call_response(data, payload, function_calls)
        return self._model_response_from_gemini(data, self._model_name())

    async def acontinue_with_tool_results(
        self,
        request: ModelRequest,
        response: ModelResponse,
        tool_results: List[ToolResult],
    ) -> ModelResponse:
        """Continue a Gemini tool round natively via aiohttp."""
        if not self._use_native_async():
            return await asyncio.to_thread(
                self.continue_with_tool_results, request, response, tool_results
            )
        payload = self._build_payload(
            [message.model_dump(exclude_none=True) for message in request.messages],
            None,
            request=request,
        )
        prior_contents = response.metadata.get("gemini_contents")
        if isinstance(prior_contents, list) and prior_contents:
            payload["contents"] = copy.deepcopy(prior_contents)
        payload["contents"].append(
            {
                "role": "user",
                "parts": [
                    self._function_response_part(result) for result in tool_results
                ],
            }
        )
        try:
            data = await self._apost_json(
                "generateContent",
                payload,
                timeout=request.timeout,
            )
        except Exception as e:
            raise self._provider_error(e, "Gemini API error") from e

        function_calls = self._extract_function_calls(
            data, id_offset=self._content_function_call_count(payload["contents"])
        )
        if function_calls:
            return self._runtime_tool_call_response(data, payload, function_calls)
        return self._model_response_from_gemini(data, self._model_name())

    async def _astream_payload(
        self,
        request: ModelRequest,
        payload: Dict[str, Any],
    ) -> AsyncIterator[ModelEvent]:
        emit_reasoning = bool(request.stream_options.get("reasoning", True))
        content_parts: List[str] = []
        reasoning_parts: List[str] = []
        model_parts: List[Dict[str, Any]] = []
        function_calls: List[Dict[str, Any]] = []
        id_offset = self._content_function_call_count(payload.get("contents") or [])
        usage: Optional[Usage] = None
        finish_reason: Optional[str] = None
        try:
            async for data in self._apost_stream(
                "streamGenerateContent",
                payload,
                timeout=request.timeout,
            ):
                usage = gemini_usage(data) or usage
                fr = self._extract_finish_reason(data)
                if fr is not None:
                    finish_reason = fr
                candidate_parts = self._candidate_content(data).get("parts") or []
                for part in candidate_parts:
                    if isinstance(part, dict):
                        model_parts.append(copy.deepcopy(part))
                r_text = self._extract_reasoning(data)
                if r_text:
                    reasoning_parts.append(r_text)
                    if emit_reasoning:
                        yield ModelEvent(type="reasoning_delta", delta=r_text)
                text = self._extract_text(data)
                if text:
                    content_parts.append(text)
                    yield ModelEvent(type="delta", delta=text)
                chunk_calls = self._extract_function_calls(
                    data, id_offset=id_offset + len(function_calls)
                )
                if chunk_calls:
                    function_calls.extend(chunk_calls)
        except Exception as e:
            error = self._provider_error(e, "Gemini streaming error")
            yield ModelEvent(type="error", metadata={"message": error.message})
            raise error from e
        response = self._finalize_stream_response(
            payload,
            content_parts=content_parts,
            reasoning_parts=reasoning_parts,
            model_parts=model_parts,
            function_calls=function_calls,
            usage=usage,
            finish_reason=finish_reason,
        )
        if usage is not None:
            yield ModelEvent(type="usage", usage=usage)
        yield ModelEvent(type="final", response=response, usage=usage)

    async def astream(
        self,
        request: ModelRequest,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> AsyncIterator[ModelEvent]:
        """Stream Gemini responses natively via aiohttp."""
        if not self._use_native_async():
            events = await asyncio.to_thread(
                lambda: list(self.stream(request, tools=tools))
            )
            for event in events:
                yield event
            return
        payload = self._build_payload(
            [message.model_dump(exclude_none=True) for message in request.messages],
            tools,
            request=request,
        )
        async for event in self._astream_payload(request, payload):
            yield event

    async def astream_continue_with_tool_results(
        self,
        request: ModelRequest,
        response: ModelResponse,
        tool_results: List[ToolResult],
    ) -> AsyncIterator[ModelEvent]:
        """Asynchronously stream a Gemini tool continuation round."""
        if not self._use_native_async():
            events = await asyncio.to_thread(
                lambda: list(
                    self.stream_continue_with_tool_results(
                        request, response, tool_results
                    )
                )
            )
            for event in events:
                yield event
            return
        payload = self._build_continuation_payload(request, response, tool_results)
        async for event in self._astream_payload(request, payload):
            yield event

    async def aclose(self) -> None:
        """Close the cached ``aiohttp.ClientSession`` if open."""
        session = self._async_session
        self._async_session = None
        if session is not None and not getattr(session, "closed", False):
            await session.close()
