"""Internal helpers for incremental streaming assembly and normalization."""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .models import ToolCall, Usage

_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"


class ThinkTagSplitter:
    """Incrementally split inline ``<think>...</think>`` blocks from text deltas.

    Handles tags split arbitrarily across chunk boundaries while never stalling
    on ordinary ``<`` characters that cannot complete a ``<think>`` or
    ``</think>`` tag.
    """

    def __init__(self) -> None:
        self._in_think = False
        self._buffer = ""
        self.saw_think = False

    def feed(self, text: str) -> List[Tuple[str, str]]:
        """Consume a text chunk and return ``[(kind, fragment), ...]``.

        ``kind`` is either ``"text"`` or ``"reasoning"``.
        """
        if not text:
            return []
        self._buffer += text
        emitted: List[Tuple[str, str]] = []

        while self._buffer:
            tag = _THINK_CLOSE if self._in_think else _THINK_OPEN
            kind = "reasoning" if self._in_think else "text"
            idx = self._buffer.find(tag)
            if idx != -1:
                if idx > 0:
                    emitted.append((kind, self._buffer[:idx]))
                self._buffer = self._buffer[idx + len(tag) :]
                if not self._in_think:
                    self.saw_think = True
                self._in_think = not self._in_think
                continue

            # Keep only the longest suffix that could be a prefix of ``tag``.
            keep = _trailing_prefix_len(self._buffer, tag)
            safe_len = len(self._buffer) - keep
            if safe_len > 0:
                emitted.append((kind, self._buffer[:safe_len]))
                self._buffer = self._buffer[safe_len:]
            break

        return _coalesce_fragments(emitted)

    def flush(self) -> List[Tuple[str, str]]:
        """Flush any buffered trailing characters at end-of-stream."""
        if not self._buffer:
            return []
        kind = "reasoning" if self._in_think else "text"
        remainder = self._buffer
        self._buffer = ""
        return [(kind, remainder)]


def _trailing_prefix_len(text: str, tag: str) -> int:
    """Return length of longest non-empty suffix of ``text`` that prefixes ``tag``."""
    max_len = min(len(text), len(tag) - 1)
    for length in range(max_len, 0, -1):
        if text.endswith(tag[:length]):
            return length
    return 0


def _coalesce_fragments(
    items: List[Tuple[str, str]],
) -> List[Tuple[str, str]]:
    merged: List[Tuple[str, str]] = []
    for kind, fragment in items:
        if not fragment:
            continue
        if merged and merged[-1][0] == kind:
            merged[-1] = (kind, merged[-1][1] + fragment)
        else:
            merged.append((kind, fragment))
    return merged


def _field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


class ToolCallDeltaAssembler:
    """Assemble streamed ``tool_call_delta`` chunks by index into complete calls.

    Takes ``id`` and ``function.name`` from the first non-empty chunk per
    index, and concatenates ``function.arguments`` fragments in arrival order.
    """

    def __init__(self) -> None:
        self._entries: Dict[int, Dict[str, Any]] = {}

    def feed(self, raw_delta: Any) -> None:
        """Merge one ``tool_call_delta`` payload (list or single mapping/object)."""
        if raw_delta is None:
            return
        if isinstance(raw_delta, (list, tuple)):
            items = list(raw_delta)
        elif isinstance(raw_delta, dict) or hasattr(raw_delta, "function"):
            items = [raw_delta]
        else:
            return

        for fallback_index, item in enumerate(items):
            if item is None:
                continue
            raw_index = _field(item, "index", None)
            index = int(raw_index) if isinstance(raw_index, int) else fallback_index
            entry = self._entries.setdefault(
                index,
                {
                    "id": "",
                    "type": "function",
                    "name": "",
                    "arguments_parts": [],
                },
            )
            call_id = _field(item, "id", None)
            if call_id and not entry["id"]:
                entry["id"] = str(call_id)
            call_type = _field(item, "type", None)
            if call_type:
                entry["type"] = str(call_type)

            function = _field(item, "function", None)
            if function is not None:
                name = _field(function, "name", None)
                if name and not entry["name"]:
                    entry["name"] = str(name)
                arguments = _field(function, "arguments", None)
                if isinstance(arguments, str) and arguments:
                    entry["arguments_parts"].append(arguments)
                elif isinstance(arguments, dict) and arguments:
                    entry["arguments_parts"].append(json.dumps(arguments))
            else:
                name = _field(item, "name", None)
                if name and not entry["name"]:
                    entry["name"] = str(name)
                arguments = _field(item, "arguments", None)
                if isinstance(arguments, str) and arguments:
                    entry["arguments_parts"].append(arguments)
                elif isinstance(arguments, dict) and arguments:
                    entry["arguments_parts"].append(json.dumps(arguments))

    def has_calls(self) -> bool:
        """Return True if at least one tool call delta was accumulated."""
        return bool(self._entries)

    def to_openai_tool_calls(self) -> List[Dict[str, Any]]:
        """Return OpenAI Chat Completions wire-format assistant ``tool_calls``."""
        serialized: List[Dict[str, Any]] = []
        for index in sorted(self._entries):
            entry = self._entries[index]
            call_id = entry["id"] or f"call_{index}"
            raw_arguments = "".join(entry["arguments_parts"])
            serialized.append(
                {
                    "id": call_id,
                    "type": entry["type"] or "function",
                    "function": {
                        "name": entry["name"],
                        "arguments": raw_arguments,
                    },
                }
            )
        return serialized

    def to_tool_calls(self) -> List[ToolCall]:
        """Return provider-neutral ``ToolCall`` instances ordered by index."""
        calls: List[ToolCall] = []
        for serialized in self.to_openai_tool_calls():
            function = serialized["function"]
            raw_args = function["arguments"] or "{}"
            try:
                parsed = json.loads(raw_args)
            except (TypeError, json.JSONDecodeError, RecursionError):
                parsed = {"raw": raw_args}
            arguments = parsed if isinstance(parsed, dict) else {"raw": parsed}
            calls.append(
                ToolCall(
                    id=str(serialized["id"]),
                    name=str(function["name"]),
                    arguments=arguments,
                    raw=serialized,
                )
            )
        return calls


def sum_usage(usages: Iterable[Optional[Usage]]) -> Optional[Usage]:
    """Sum token usage across multiple rounds, returning ``None`` if none reported."""
    reported = [u for u in usages if u is not None]
    if not reported:
        return None
    input_tokens = sum(u.input_tokens for u in reported)
    output_tokens = sum(u.output_tokens for u in reported)
    total_tokens = sum(
        u.total_tokens or (u.input_tokens + u.output_tokens) for u in reported
    )
    reasoning_tokens = sum(u.reasoning_tokens for u in reported)
    cache_read_tokens = sum(u.cache_read_tokens for u in reported)
    cache_write_tokens = sum(u.cache_write_tokens for u in reported)
    return Usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        reasoning_tokens=reasoning_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
    )


def summarize_tool_result(content: str, max_chars: int = 200) -> str:
    """Return a compact, single-line summary of a tool result string."""
    collapsed = " ".join(str(content or "").split())
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 3].rstrip() + "..."
