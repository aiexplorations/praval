# Praval v0.8.5 Local-Model Profile Certification (WP0 + WP8)

- **Date:** 2026-11-27
- **Script:** `examples/certification/local_model_profiles.py`
- **Raw JSON:** `evidence/v085-local-model-profiles.json`
- **Servers tested:**
  - Ollama `0.40.16` (`http://localhost:11434`)
  - oMLX (`$STUDIO_URL`, OpenAI-compatible `/v1` with `api_key_env="OMLX_KEY"`)

## Certified Matrix

| Server | Model | Digest / ID | `/v1` Regression | Native `context_tokens` (8192) | Multi-Round Dependent Tools | Structured Output (`json_schema`) | Live Streaming with Tools (`astream`) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Ollama `0.40.16` | `qwen3.5:2b` | `324d162be6ca` | PASS (4.6s) | PASS (4.0s) | PASS (3.6s) | PASS (2.9s) | PASS (4.4s) |
| Ollama `0.40.16` | `qwen3.5:4b` | `2a654d98e6fb` | PASS (4.7s) | PASS (3.5s) | PASS (5.0s) | CAVEAT (see below) | PASS (5.7s) |
| oMLX | `Qwen3.5-9B-MLX-4bit` | `Qwen3.5-9B-MLX-4bit` | n/a (`/v1` default) | n/a | PASS (3.3s) | n/a | PASS (1.6s) |

## Caveats & Fixes Verified Live

1. **Thinking models need sufficient `max_tokens`:** On thinking-capable local models such as `qwen3.5:2b` and `qwen3.5:4b`, low `max_tokens` (e.g. `64`–`128`) can be exhausted by internal thinking before any visible `content` is produced. Even at `max_tokens=1024`, `qwen3.5:4b` on Ollama's `/v1` `json_schema` endpoint intermittently exhausted output tokens during thinking and returned an empty string, which `validate_locally=True` correctly rejected with `ProviderInvalidResponseError`.
2. **Ollama native `/api/chat` bugs fixed during live certification:**
   - Added `"stream": False` to non-streaming `/api/chat` requests (Ollama defaults to NDJSON streaming when omitted).
   - Fixed `_format_tools_for_ollama_native` to accept legacy Praval tool dicts with Python callables (not only pre-formatted OpenAI dicts) and generate fallback tool call IDs (`call_0`, ...) when Ollama omits `id`.
   - Implemented `OllamaNativeProvider.continue_with_tool_results` to keep tool continuations on `/api/chat` with `options.num_ctx` preserved across multi-round tool calls instead of falling through to OpenAI Chat Completions.
3. **oMLX async tool continuation bug fixed during live certification:**
   - Fixed `OpenAIProvider.acontinue_with_tool_results` to read `result.tool_call_id` (instead of nonexistent `result.call_id`).
