"""Provider-neutral embedding runtime for Praval memory and RAG paths."""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
import urllib.request
from typing import Any, Dict, Iterable, List, Optional

from ._metering_runtime import record_non_chat_call
from .core.exceptions import ProviderError
from .metering import UsageMeter
from .models import ContentPart, EmbeddingRequest, EmbeddingResponse, Usage
from .models.observation import ContentKind
from .runtime_observation import (
    operation_span,
    record_content_reference,
    record_model_facts,
)

DEFAULT_EMBEDDING_MODELS = {
    "sentence-transformers": "all-MiniLM-L6-v2",
    "local": "all-MiniLM-L6-v2",
    "openai": "text-embedding-3-small",
    "openai-compatible": "text-embedding-3-small",
    "gemini": "gemini-embedding-2",
}

DEFAULT_EMBEDDING_DIMENSIONS = {
    "sentence-transformers": 384,
    "local": 384,
    "openai": 1536,
    "openai-compatible": 1536,
    "gemini": 768,
}


class EmbeddingRuntime:
    """Execute embedding requests through a configured provider."""

    def __init__(
        self,
        *,
        provider: str = "sentence-transformers",
        model: Optional[str] = None,
        dimensions: Optional[int] = None,
        provider_options: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.provider = self._normalize_provider(provider)
        self.model = model or DEFAULT_EMBEDDING_MODELS.get(self.provider)
        self.dimensions = dimensions or DEFAULT_EMBEDDING_DIMENSIONS.get(
            self.provider, 384
        )
        self.provider_options = dict(provider_options or {})
        self.usage = UsageMeter()
        self._sentence_model: Any = None
        self._sentence_model_loaded = False

    def embed(self, inputs: Any) -> EmbeddingResponse:
        """Embed one input or a list of inputs."""
        request = self._build_request(inputs)
        provider = self._normalize_provider(request.provider or self.provider)
        started = time.perf_counter()
        with operation_span(
            "embedding.invoke",
            attributes={
                "gen_ai.provider.name": provider,
                "gen_ai.request.model": request.model,
                "gen_ai.request.input_count": len(request.inputs),
            },
        ) as span:
            for item in request.inputs:
                record_content_reference(ContentKind.CONTEXT, item)
            try:
                if provider in {"sentence-transformers", "local"}:
                    embeddings = self._embed_sentence_transformers(request.inputs)
                    raw = None
                elif provider in {"openai", "openai-compatible"}:
                    embeddings, raw = self._embed_openai_compatible(request, provider)
                elif provider == "gemini":
                    embeddings, raw = self._embed_gemini(request)
                else:
                    raise ProviderError(f"Unsupported embedding provider: {provider}")
            except Exception:
                record_non_chat_call(
                    provider=provider,
                    model=request.model or "",
                    operation="embed",
                    modality="embedding",
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    status="error",
                    units={"input_count": len(request.inputs)},
                    meter=self.usage,
                )
                raise

            dimensions = len(embeddings[0]) if embeddings else request.dimensions
            if dimensions is not None:
                span.set_attribute("gen_ai.response.embedding_dimensions", dimensions)
            record_model_facts(provider=provider, model=request.model)
            usage = self._extract_usage(raw)
            record_non_chat_call(
                provider=provider,
                model=request.model or "",
                operation="embed",
                modality="embedding",
                duration_ms=(time.perf_counter() - started) * 1000.0,
                status="ok",
                usage=usage,
                units={
                    "input_count": len(request.inputs),
                    **({"dimensions": dimensions} if dimensions is not None else {}),
                },
                meter=self.usage,
            )
            return EmbeddingResponse(
                embeddings=embeddings,
                provider=provider,
                model=request.model,
                dimensions=dimensions,
                raw=raw,
            )

    @staticmethod
    def _extract_usage(raw: Any) -> Optional[Usage]:
        """Extract token usage from provider embedding responses when available."""
        usage_obj = getattr(raw, "usage", None)
        if usage_obj is None and isinstance(raw, dict):
            usage_obj = raw.get("usage")
        if usage_obj is None:
            return None
        if isinstance(usage_obj, dict):
            prompt_tokens = usage_obj.get("prompt_tokens") or usage_obj.get(
                "input_tokens"
            )
            total_tokens = usage_obj.get("total_tokens")
        else:
            prompt_tokens = getattr(usage_obj, "prompt_tokens", None) or getattr(
                usage_obj, "input_tokens", None
            )
            total_tokens = getattr(usage_obj, "total_tokens", None)
        if prompt_tokens is None and total_tokens is None:
            return None
        in_tok = int(prompt_tokens or 0)
        tot_tok = int(total_tokens if total_tokens is not None else in_tok)
        return Usage(input_tokens=in_tok, output_tokens=0, total_tokens=tot_tok)

    def embed_text(self, text: str) -> List[float]:
        """Embed a single text input and return the vector."""
        response = self.embed(text)
        return response.embeddings[0] if response.embeddings else []

    @classmethod
    def default_dimensions(cls, provider: str, model: Optional[str] = None) -> int:
        """Return the default dimensionality for an embedding provider."""
        normalized = cls._normalize_provider(provider)
        if normalized in {"sentence-transformers", "local"} and model:
            return DEFAULT_EMBEDDING_DIMENSIONS["sentence-transformers"]
        return DEFAULT_EMBEDDING_DIMENSIONS.get(normalized, 384)

    def _build_request(self, inputs: Any) -> EmbeddingRequest:
        values = list(inputs) if self._is_sequence(inputs) else [inputs]
        return EmbeddingRequest(
            inputs=values,
            provider=self.provider,
            model=self.model,
            dimensions=self.dimensions,
            provider_options=dict(self.provider_options),
        )

    @staticmethod
    def _normalize_provider(provider: str) -> str:
        return provider.strip().lower().replace("_", "-")

    @staticmethod
    def _is_sequence(value: Any) -> bool:
        return isinstance(value, (list, tuple)) and not isinstance(value, ContentPart)

    def _embed_sentence_transformers(self, inputs: List[Any]) -> List[List[float]]:
        model = self._load_sentence_model()
        if model is None:
            texts = [self._input_to_text(item) for item in inputs]
            return [self._fallback_embedding(text) for text in texts]
        embeddings = model.encode(
            [self._input_to_text(item) for item in inputs],
            convert_to_tensor=False,
        )
        return [
            embedding.tolist() if hasattr(embedding, "tolist") else list(embedding)
            for embedding in embeddings
        ]

    def _load_sentence_model(self) -> Any:
        if self._sentence_model_loaded:
            return self._sentence_model
        self._sentence_model_loaded = True
        try:
            from sentence_transformers import SentenceTransformer

            self._sentence_model = SentenceTransformer(self.model)
            if hasattr(self._sentence_model, "get_sentence_embedding_dimension"):
                self.dimensions = int(
                    self._sentence_model.get_sentence_embedding_dimension()
                )
        except Exception:
            self._sentence_model = None
        return self._sentence_model

    def _embed_openai_compatible(
        self,
        request: EmbeddingRequest,
        provider: str,
    ) -> tuple[List[List[float]], Any]:
        try:
            import openai
        except ImportError as exc:
            raise ProviderError("openai is required for OpenAI embeddings") from exc

        client_kwargs: Dict[str, Any] = {}
        if request.provider_options.get("api_key"):
            client_kwargs["api_key"] = request.provider_options["api_key"]
        if provider == "openai-compatible":
            client_kwargs["base_url"] = request.provider_options.get("base_url")
            client_kwargs["api_key"] = client_kwargs.get(
                "api_key", request.provider_options.get("api_key", "local")
            )
        client = openai.OpenAI(**{k: v for k, v in client_kwargs.items() if v})
        call_kwargs: Dict[str, Any] = {
            "model": request.model,
            "input": [self._input_to_text(item) for item in request.inputs],
        }
        if request.dimensions and request.provider_options.get("send_dimensions", True):
            call_kwargs["dimensions"] = request.dimensions
        response = client.embeddings.create(**call_kwargs)
        embeddings = [list(item.embedding) for item in response.data]
        return embeddings, response

    def _embed_gemini(
        self, request: EmbeddingRequest
    ) -> tuple[List[List[float]], List[Dict[str, Any]]]:
        api_key = str(
            request.provider_options.get("api_key")
            or os.getenv("GEMINI_API_KEY")
            or os.getenv("GOOGLE_API_KEY")
            or ""
        ).strip()
        if not api_key:
            raise ProviderError("GEMINI_API_KEY or GOOGLE_API_KEY is required")
        base_url = request.provider_options.get(
            "base_url", "https://generativelanguage.googleapis.com/v1beta"
        ).rstrip("/")
        model = request.model or DEFAULT_EMBEDDING_MODELS["gemini"]
        raw_responses: List[Dict[str, Any]] = []
        embeddings: List[List[float]] = []
        for item in request.inputs:
            payload: Dict[str, Any] = {"content": {"parts": [self._gemini_part(item)]}}
            if request.dimensions:
                payload["output_dimensionality"] = request.dimensions
            # The key goes in a header so it never appears in the URL, which
            # exceptions and tracebacks may quote.
            http_request = urllib.request.Request(
                f"{base_url}/models/{model}:embedContent",
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": api_key,
                },
            )
            with urllib.request.urlopen(http_request) as response:
                data = json.loads(response.read().decode("utf-8"))
            raw_responses.append(data)
            embeddings.append(
                list(
                    data.get("embedding", {}).get("values")
                    or data.get("embeddings", [{}])[0].get("values")
                    or []
                )
            )
        return embeddings, raw_responses

    def _gemini_part(self, item: Any) -> Dict[str, Any]:
        if isinstance(item, ContentPart):
            if item.type == "text":
                return {"text": item.text or ""}
            if item.type in {"image_base64", "audio_base64", "video_base64", "file"}:
                return {
                    "inlineData": {
                        "mimeType": item.mime_type or "application/octet-stream",
                        "data": item.data or "",
                    }
                }
            if item.type in {"image_url", "audio_url", "video_url", "file_url"}:
                return {
                    "fileData": {
                        "mimeType": item.mime_type or "application/octet-stream",
                        "fileUri": item.url or "",
                    }
                }
        return {"text": self._input_to_text(item)}

    @staticmethod
    def _input_to_text(item: Any) -> str:
        if isinstance(item, ContentPart):
            if item.text is not None:
                return item.text
            if item.url is not None:
                return item.url
            return item.data or ""
        return str(item)

    def _fallback_embedding(self, text: str) -> List[float]:
        dimensions = int(self.dimensions or 384)
        vector = [0.0] * dimensions
        tokens = self._fallback_tokens(text)
        if not tokens:
            return vector
        for token in tokens:
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            index = int.from_bytes(digest[:4], "big") % dimensions
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vector[index] += sign
        norm = math.sqrt(sum(value * value for value in vector))
        if norm == 0:
            return vector
        return [value / norm for value in vector]

    @staticmethod
    def _fallback_tokens(text: str) -> Iterable[str]:
        cleaned = "".join(ch.lower() if ch.isalnum() else " " for ch in text)
        return [token for token in cleaned.split() if token]


__all__ = [
    "DEFAULT_EMBEDDING_DIMENSIONS",
    "DEFAULT_EMBEDDING_MODELS",
    "EmbeddingRuntime",
]
