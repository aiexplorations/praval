"""OpenAI-compatible provider for local and third-party runtimes."""

from __future__ import annotations

import ipaddress
import os
import threading
from collections import OrderedDict
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import openai

from ..core.exceptions import ProviderError
from ..models import ModelRequest, ModelResponse, ProviderCapabilities
from .errors import sdk_max_retries
from .openai import OpenAIProvider, _redact_secrets

LOCAL_BASE_URLS = {
    "ollama": "http://localhost:11434/v1",
    "vllm": "http://localhost:8000/v1",
    "lmstudio": "http://localhost:1234/v1",
    "llama-cpp": "http://localhost:8080/v1",
    "local": "http://localhost:11434/v1",
}


class OpenAICompatibleProvider(OpenAIProvider):
    """Provider for OpenAI-compatible HTTP servers."""

    provider_name = "openai-compatible"
    capabilities = ProviderCapabilities(
        chat_completions=True,
        tools=True,
        streaming=True,
        native_streaming=True,
        tool_streaming=True,
        local=True,
    )

    def __init__(self, config: Any):
        self.config = config
        self._parameter_lock = threading.RLock()
        self._parameter_policies = OrderedDict()
        provider_name = str(getattr(config, "provider", "") or "").lower()
        base_url = getattr(config, "base_url", None) or LOCAL_BASE_URLS.get(
            provider_name
        )
        if not base_url:
            raise ProviderError(
                "OpenAI-compatible providers require base_url or a known local "
                "preset such as ollama, vllm, lmstudio, or llama-cpp"
            )
        self._validate_base_url(str(base_url))

        api_key_env = getattr(config, "api_key_env", None)
        api_key = os.getenv(api_key_env) if api_key_env else "local"
        try:
            client_kwargs: Dict[str, Any] = {"api_key": api_key, "base_url": base_url}
            headers = self._client_default_headers()
            if headers:
                client_kwargs["default_headers"] = headers
            if getattr(config, "timeout", None):
                client_kwargs["timeout"] = config.timeout
            client_kwargs["max_retries"] = sdk_max_retries(config)
            self.client = openai.OpenAI(**client_kwargs)
            self._initial_client: Any = self.client
            async_cls = getattr(openai, "AsyncOpenAI", None)
            self.async_client: Any = (
                async_cls(**client_kwargs) if callable(async_cls) else None
            )
            self._initial_async_client: Any = self.async_client
            self.base_url = base_url
        except Exception as e:
            redacted_message = _redact_secrets(str(e))
            if api_key:
                redacted_message = redacted_message.replace(api_key, "***")
            raise ProviderError(
                "Failed to initialize OpenAI-compatible client: " f"{redacted_message}"
            ) from e

    def _use_responses_api(self, request: ModelRequest) -> bool:
        # Local reasoning uses Chat Completions unless Responses is explicit.
        endpoint = str(
            request.provider_options.get("endpoint")
            or request.provider_options.get("api")
            or ""
        ).lower()
        if endpoint in {"chat.completions", "chat", "chat_completions"}:
            return False
        return endpoint == "responses" or bool(
            request.provider_options.get("use_responses")
        )

    def _model_name(self) -> str:
        return str(getattr(self.config, "model", None) or "local-model")

    def _client_default_headers(self) -> Dict[str, str]:
        return {}

    def _empty_text_retry_params(
        self,
        call_params: Dict[str, Any],
        response: Any,
    ) -> Optional[Dict[str, Any]]:
        """Recover when a local thinking model exhausts max_tokens with empty text."""
        if call_params.get("_praval_empty_reply_retry", True) is False:
            return None
        finish_reason = self._chat_choice_finish_reason(response)
        if finish_reason != "length":
            return super()._empty_text_retry_params(call_params, response)

        choice = self._first_chat_choice(response)
        message = self._chat_choice_message(choice)
        if message is None:
            return None
        if self._event_value(message, "tool_calls", None):
            return None
        if self._extract_chat_message_text(message).strip():
            return None

        has_reasoning = any(
            bool(self._event_value(message, field, None))
            for field in ("reasoning_content", "reasoning", "reasoning_details")
        )
        if not has_reasoning:
            usage = self._event_value(response, "usage", None)
            details = self._event_value(usage, "completion_tokens_details", None)
            reasoning_tokens = self._event_value(details, "reasoning_tokens", 0)
            has_reasoning = bool(reasoning_tokens)
        if not has_reasoning:
            return None

        extra_body = dict(call_params.get("extra_body") or {})
        ctk = dict(extra_body.get("chat_template_kwargs") or {})
        if ctk.get("enable_thinking") is False:
            # Already retried with thinking disabled; avoid infinite loop.
            return None

        retry_params = dict(call_params)
        current_tokens = self._chat_completion_token_budget(call_params)
        retry_params["max_tokens"] = max(current_tokens * 2, 4096)
        retry_params.pop("max_completion_tokens", None)
        if (
            ctk.get("enable_thinking") is not True
            and "reasoning_effort" not in call_params
        ):
            ctk["enable_thinking"] = False
            extra_body["chat_template_kwargs"] = ctk
            retry_params["extra_body"] = extra_body
        return retry_params

    def _enrich_stream_assistant_message(
        self,
        assistant_message: Dict[str, Any],
        reasoning_field: Optional[str],
        reasoning_text: Optional[str],
    ) -> None:
        if reasoning_field and reasoning_text:
            assistant_message[reasoning_field] = reasoning_text

    def _chat_model_response(
        self, response: Any, call_params: Dict[str, Any]
    ) -> ModelResponse:
        result = super()._chat_model_response(response, call_params)
        transcript = result.metadata.get("openai_chat_messages")
        message = self._chat_choice_message(self._first_chat_choice(response))
        if transcript:
            for field in ("reasoning_content", "reasoning", "reasoning_details"):
                value = self._event_value(message, field, None)
                if isinstance(value, (str, list)):
                    transcript[-1][field] = value
        return result

    @staticmethod
    def _validate_base_url(base_url: str) -> None:
        parsed = urlparse(base_url)
        if parsed.scheme not in {"http", "https"}:
            raise ProviderError("OpenAI-compatible base_url must use http or https")
        if not parsed.netloc or not parsed.hostname:
            raise ProviderError("OpenAI-compatible base_url must include a host")
        if parsed.username or parsed.password:
            raise ProviderError(
                "OpenAI-compatible base_url must not include credentials"
            )
        hostname = parsed.hostname.lower()
        if hostname in {"metadata.google.internal"}:
            raise ProviderError("OpenAI-compatible base_url targets a metadata host")
        try:
            ip = ipaddress.ip_address(hostname)
        except ValueError:
            return
        if ip.is_link_local:
            raise ProviderError("OpenAI-compatible base_url targets a link-local host")
