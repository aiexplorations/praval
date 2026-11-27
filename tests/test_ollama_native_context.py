"""Tests for Ollama native provider context control feature."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from praval.core.exceptions import ProviderError
from praval.models import ModelMessage, ModelRequest
from praval.providers.ollama_native import OllamaNativeProvider, _fetch_ollama_native


class TestOllamaNativeContextTokens:
    """Tests for context_tokens handling in OllamaNativeProvider."""

    def test_get_context_tokens_from_request(self):
        """Extract context_tokens from request provider_options."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
            provider_options={"context_tokens": 32768},
        )
        result = provider._get_context_tokens(request)
        assert result == 32768

    def test_get_context_tokens_none_when_not_set(self):
        """Return None when context_tokens is not in request."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
        )
        result = provider._get_context_tokens(request)
        assert result is None

    def test_get_context_tokens_none_when_empty_options(self):
        """Return None when provider_options is empty."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
            provider_options={},
        )
        result = provider._get_context_tokens(request)
        assert result is None

    def test_get_context_tokens_rejects_zero(self):
        """Raise error when context_tokens is zero."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
            provider_options={"context_tokens": 0},
        )
        with pytest.raises(
            ProviderError, match="context_tokens must be a positive integer"
        ):
            provider._get_context_tokens(request)

    def test_get_context_tokens_rejects_negative(self):
        """Raise error when context_tokens is negative."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
            provider_options={"context_tokens": -1024},
        )
        with pytest.raises(
            ProviderError, match="context_tokens must be a positive integer"
        ):
            provider._get_context_tokens(request)

    def test_get_context_tokens_rejects_string(self):
        """Raise error when context_tokens is a string."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
            provider_options={"context_tokens": "32768"},
        )
        with pytest.raises(
            ProviderError, match="context_tokens must be a positive integer"
        ):
            provider._get_context_tokens(request)

    def test_get_context_tokens_rejects_float(self):
        """Raise error when context_tokens is a float."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
            provider_options={"context_tokens": 32768.0},
        )
        with pytest.raises(
            ProviderError, match="context_tokens must be a positive integer"
        ):
            provider._get_context_tokens(request)

    def test_get_context_tokens_rejects_bool(self):
        """Raise error when context_tokens is a boolean."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
            provider_options={"context_tokens": True},
        )
        with pytest.raises(
            ProviderError, match="context_tokens must be a positive integer"
        ):
            provider._get_context_tokens(request)

    def test_get_max_output_tokens_from_request(self):
        """Extract max_output_tokens from request."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
            max_output_tokens=2048,
        )
        result = provider._get_max_output_tokens(request)
        assert result == 2048

    def test_get_max_output_tokens_from_config(self):
        """Fall back to config max_output_tokens."""
        config = SimpleNamespace(
            base_url="http://localhost:11434",
            max_output_tokens=1500,
        )
        provider = OllamaNativeProvider(config)
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
            max_output_tokens=None,
        )
        result = provider._get_max_output_tokens(request)
        assert result == 1500

    def test_get_max_output_tokens_default(self):
        """Return default 1000 when nothing is set."""
        config = SimpleNamespace(
            base_url="http://localhost:11434",
            max_output_tokens=None,
        )
        provider = OllamaNativeProvider(config)
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
            max_output_tokens=None,
        )
        result = provider._get_max_output_tokens(request)
        assert result == 1000

    def test_use_responses_api_explicit_false(self):
        """Return False for chat.completions endpoint."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
            provider_options={"endpoint": "chat.completions"},
        )
        result = provider._use_responses_api(request)
        assert result is False

    def test_use_responses_api_explicit_true(self):
        """Return True for responses endpoint."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
            provider_options={"endpoint": "responses"},
        )
        result = provider._use_responses_api(request)
        assert result is True

    def test_use_responses_api_default(self):
        """Return False for default endpoint."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
        )
        result = provider._use_responses_api(request)
        assert result is False


class TestOllamaNativeInvocation:
    """Tests for native chat invocation with context control."""

    @patch("praval.providers.ollama_native._fetch_ollama_native")
    def test_invoke_native_chat_sends_num_ctx(self, mock_fetch):
        """Invoke native chat sends num_ctx in options."""
        mock_fetch.return_value = {
            "model": "qwen3.5:9b",
            "message": {"role": "assistant", "content": "response"},
            "done": True,
            "stats": {
                "prompt_eval_count": 10,
                "eval_count": 5,
            },
        }
        config = SimpleNamespace(
            base_url="http://localhost:11434",
            model="qwen3.5:9b",
            timeout=60,
        )
        provider = OllamaNativeProvider(config)
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
            provider_options={"context_tokens": 32768},
        )
        response = provider._invoke_native_chat(request, context_tokens=32768)
        mock_fetch.assert_called_once()
        call_args = mock_fetch.call_args
        payload = call_args.kwargs.get("payload")
        assert payload is not None
        assert payload["stream"] is False
        assert payload["options"]["num_ctx"] == 32768
        assert response.content == "response"

    @patch("praval.providers.ollama_native._fetch_ollama_native")
    def test_invoke_native_chat_with_tools(self, mock_fetch):
        """Invoke native chat sends tools in payload."""
        mock_fetch.return_value = {
            "model": "qwen3.5:9b",
            "message": {"role": "assistant", "content": ""},
            "done": True,
        }
        config = SimpleNamespace(
            base_url="http://localhost:11434",
            model="qwen3.5:9b",
            timeout=60,
        )
        provider = OllamaNativeProvider(config)
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="calculate")],
            provider_options={"context_tokens": 32768},
        )
        tools = [
            {
                "type": "function",
                "description": "A calculator tool",
                "function": {
                    "name": "calculator",
                    "description": "A calculator",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ]
        provider._invoke_native_chat(request, tools=tools, context_tokens=32768)
        mock_fetch.assert_called_once()
        call_args = mock_fetch.call_args
        payload = call_args.kwargs.get("payload")
        assert payload is not None
        assert "tools" in payload
        assert len(payload["tools"]) == 1
        assert payload["tools"][0]["function"]["name"] == "calculator"
        assert payload["tools"][0]["function"]["description"] == "A calculator"

    @patch("praval.providers.ollama_native._fetch_ollama_native")
    def test_invoke_native_chat_with_callable_praval_tool(self, mock_fetch):
        """Legacy Praval tool dicts with Python callables format cleanly."""
        mock_fetch.return_value = {
            "model": "qwen3.5:4b",
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"function": {"name": "add", "arguments": {"x": 2, "y": 3}}}
                ],
            },
            "done": True,
        }
        config = SimpleNamespace(
            base_url="http://localhost:11434",
            model="qwen3.5:4b",
            timeout=60,
        )
        provider = OllamaNativeProvider(config)

        def add(x: int, y: int) -> int:
            return x + y

        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:4b",
            messages=[ModelMessage(role="user", content="add 2 and 3")],
            provider_options={"context_tokens": 8192},
        )
        tools = [
            {
                "name": "add",
                "description": "Add two numbers",
                "function": add,
                "parameters": {
                    "x": {"type": "int", "required": True},
                    "y": {"type": "int", "required": True},
                },
            }
        ]
        response = provider._invoke_native_chat(
            request, tools=tools, context_tokens=8192
        )
        payload = mock_fetch.call_args.kwargs["payload"]
        assert payload["stream"] is False
        assert payload["tools"][0]["function"]["name"] == "add"
        assert response.tool_calls[0].id == "call_0"
        assert response.tool_calls[0].name == "add"

    @patch("praval.providers.ollama_native._fetch_ollama_native")
    def test_invoke_native_chat_num_predict(self, mock_fetch):
        """Invoke native chat sends num_predict for output tokens."""
        mock_fetch.return_value = {
            "model": "qwen3.5:9b",
            "message": {"role": "assistant", "content": "response"},
            "done": True,
        }
        config = SimpleNamespace(
            base_url="http://localhost:11434",
            model="qwen3.5:9b",
            timeout=60,
            max_output_tokens=1024,
        )
        provider = OllamaNativeProvider(config)
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
            provider_options={"context_tokens": 32768},
            max_output_tokens=1024,
        )
        provider._invoke_native_chat(request, context_tokens=32768)
        mock_fetch.assert_called_once()
        call_args = mock_fetch.call_args
        payload = call_args.kwargs.get("payload")
        assert payload is not None
        assert payload["options"]["num_predict"] == 1024


class TestOllamaNativeResponseParsing:
    """Tests for parsing Ollama native API responses."""

    def test_ollama_native_response_with_content(self):
        """Parse response with content."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        response_dict = {
            "model": "qwen3.5:9b",
            "message": {"role": "assistant", "content": "hello world"},
            "done": True,
            "done_reason": "stop",
        }
        call_params = {"model": "qwen3.5:9b", "context_tokens": 32768}
        result = provider._ollama_native_response(response_dict, call_params)
        assert result.content == "hello world"
        assert result.provider == "ollama-native"
        assert result.model == "qwen3.5:9b"
        assert result.finish_reason == "stop"

    def test_ollama_native_response_with_tool_calls(self):
        """Parse response with tool calls."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        response_dict = {
            "model": "qwen3.5:9b",
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "tool-1",
                        "type": "function",
                        "function": {
                            "name": "calculator",
                            "arguments": {"x": 5, "y": 3},
                        },
                    }
                ],
            },
            "done": True,
        }
        call_params = {"model": "qwen3.5:9b"}
        result = provider._ollama_native_response(response_dict, call_params)
        assert len(result.tool_calls) == 1
        tc = result.tool_calls[0]
        assert tc.id == "tool-1"
        assert tc.name == "calculator"
        assert tc.arguments == {"x": 5, "y": 3}

    def test_ollama_native_response_with_usage(self):
        """Parse response with usage stats."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        response_dict = {
            "model": "qwen3.5:9b",
            "message": {"role": "assistant", "content": "response"},
            "done": True,
            "stats": {
                "prompt_eval_count": 100,
                "eval_count": 25,
            },
        }
        call_params = {"model": "qwen3.5:9b"}
        result = provider._ollama_native_response(response_dict, call_params)
        assert result.usage is not None
        assert result.usage.input_tokens == 100
        assert result.usage.output_tokens == 25
        assert result.usage.total_tokens == 125

    def test_ollama_native_response_no_usage(self):
        """Handle response without usage stats."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        response_dict = {
            "model": "qwen3.5:9b",
            "message": {"role": "assistant", "content": "response"},
            "done": True,
        }
        call_params = {"model": "qwen3.5:9b"}
        result = provider._ollama_native_response(response_dict, call_params)
        assert result.usage is None

    def test_ollama_native_response_metadata(self):
        """Response includes proper metadata."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        response_dict = {
            "model": "qwen3.5:9b",
            "message": {"role": "assistant", "content": "response"},
            "done": True,
        }
        call_params = {"model": "qwen3.5:9b"}
        result = provider._ollama_native_response(response_dict, call_params)
        assert result.metadata["ollama_native"] is True
        assert result.metadata["openai_endpoint"] == "chat.completions"


class TestOllamaNativeStream:
    """Tests for native streaming with context control."""

    @patch("praval.providers.ollama_native._fetch_ollama_native_stream")
    def test_stream_native_chat_sends_num_ctx(self, mock_stream):
        """Stream native chat sends num_ctx in options."""
        chunks = [
            {
                "model": "qwen3.5:9b",
                "message": {"role": "assistant", "content": "hello"},
                "done": False,
            },
            {
                "model": "qwen3.5:9b",
                "message": {"role": "assistant", "content": " world"},
                "done": True,
            },
        ]
        mock_stream.return_value = iter(chunks)
        config = SimpleNamespace(
            base_url="http://localhost:11434",
            model="qwen3.5:9b",
            timeout=60,
        )
        provider = OllamaNativeProvider(config)
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
            provider_options={"context_tokens": 32768},
        )
        list(provider._stream_native_chat(request, context_tokens=32768))
        mock_stream.assert_called_once()
        call_args = mock_stream.call_args
        payload = call_args.kwargs.get("payload")
        assert payload is not None
        assert payload["options"]["num_ctx"] == 32768
        assert payload["stream"] is True

    @patch("praval.providers.ollama_native._fetch_ollama_native_stream")
    def test_stream_native_chat_events(self, mock_stream):
        """Stream produces correct events."""
        chunks = [
            {
                "model": "qwen3.5:9b",
                "message": {"role": "assistant", "content": "hello"},
                "done": False,
            },
            {
                "model": "qwen3.5:9b",
                "message": {"role": "assistant", "content": ""},
                "done": True,
                "stats": {"prompt_eval_count": 10, "eval_count": 5},
            },
        ]
        mock_stream.return_value = iter(chunks)
        config = SimpleNamespace(
            base_url="http://localhost:11434",
            model="qwen3.5:9b",
            timeout=60,
        )
        provider = OllamaNativeProvider(config)
        request = ModelRequest(
            provider="ollama-native",
            model="qwen3.5:9b",
            messages=[ModelMessage(role="user", content="hello")],
            provider_options={"context_tokens": 32768},
        )
        events = list(provider._stream_native_chat(request, context_tokens=32768))
        delta_events = [e for e in events if getattr(e, "type", None) == "delta"]
        assert len(delta_events) == 1
        assert delta_events[0].delta == "hello"


class TestOllamaNativeFormatMessages:
    """Tests for message formatting for Ollama native API."""

    def test_format_message_text_content(self):
        """Format text content message."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        message = ModelMessage(role="user", content="hello")
        result = provider._format_message_for_ollama_native(message)
        assert result["role"] == "user"
        assert result["content"] == "hello"

    def test_format_message_tool_call_id(self):
        """Format message with tool_call_id."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        message = ModelMessage(role="tool", content="", tool_call_id="tool-123")
        result = provider._format_message_for_ollama_native(message)
        assert result["role"] == "tool"
        assert result["tool_call_id"] == "tool-123"


class TestOllamaNativeFormatTools:
    """Tests for tool formatting for Ollama native API."""

    def test_format_tools_for_ollama_native(self):
        """Format tools list correctly."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        tools = [
            {
                "type": "function",
                "description": "A calculator",
                "function": {
                    "name": "calculator",
                    "description": "A calculator",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ]
        result = provider._format_tools_for_ollama_native(tools)
        assert len(result) == 1
        assert result[0]["type"] == "function"
        assert result[0]["function"]["name"] == "calculator"
        assert result[0]["function"]["description"] == "A calculator"

    def test_format_tools_skips_invalid(self):
        """Skip tools without function or description."""
        provider = OllamaNativeProvider(
            SimpleNamespace(base_url="http://localhost:11434")
        )
        tools = [
            {"type": "function"},  # Missing function
            {"description": "no_func"},  # Missing function
            {
                "type": "function",
                "description": "valid",
                "function": {"name": "valid", "description": "valid", "parameters": {}},
            },
        ]
        result = provider._format_tools_for_ollama_native(tools)
        assert len(result) == 1
        assert result[0]["function"]["name"] == "valid"


class TestFetchOllamaNative:
    """Tests for native API fetch functions."""

    @patch("urllib.request.urlopen")
    def test_fetch_ollama_native_success(self, mock_urlopen):
        """Successful fetch returns dict."""
        mock_response = Mock()
        mock_response.read.return_value = b'{"result": "ok"}'
        mock_urlopen.return_value.__enter__.return_value = mock_response
        result = _fetch_ollama_native(
            "http://localhost:11434",
            "/api/chat",
            headers={},
            timeout=60,
            payload={"test": "data"},
        )
        assert result == {"result": "ok"}

    @patch("urllib.request.urlopen")
    def test_fetch_ollama_native_http_error(self, mock_urlopen):
        """HTTP error raises ProviderError."""
        import urllib.error

        mock_urlopen.side_effect = urllib.error.HTTPError(
            "http://localhost:11434/api/chat", 404, "Not Found", {}, None
        )
        with pytest.raises(ProviderError, match="Ollama native API HTTP 404"):
            _fetch_ollama_native(
                "http://localhost:11434",
                "/api/chat",
                headers={},
                timeout=60,
                payload={},
            )

    @patch("urllib.request.urlopen")
    def test_fetch_ollama_native_invalid_json(self, mock_urlopen):
        """Invalid JSON raises ProviderError."""
        mock_response = Mock()
        mock_response.read.return_value = b"not json"
        mock_urlopen.return_value.__enter__.return_value = mock_response
        with pytest.raises(
            ProviderError, match="Ollama native API returned invalid JSON"
        ):
            _fetch_ollama_native(
                "http://localhost:11434",
                "/api/chat",
                headers={},
                timeout=60,
                payload={},
            )

    @patch("urllib.request.urlopen")
    def test_fetch_ollama_native_non_dict_json(self, mock_urlopen):
        """Non-dict JSON returns empty dict."""
        mock_response = Mock()
        mock_response.read.return_value = b'["array", "not", "dict"]'
        mock_urlopen.return_value.__enter__.return_value = mock_response
        result = _fetch_ollama_native(
            "http://localhost:11434", "/api/chat", headers={}, timeout=60, payload={}
        )
        assert result == {}
