"""Keeps requests inside the model's context window.

The saved conversation is never modified. Only the copy sent to the model is
trimmed, so history, sessions and /rewind stay complete.
"""

import json

MAX_TOOL_OUTPUT_CHARS = 60_000
TRIM_THRESHOLD = 0.85          # leave room for the reply and estimation error
DEFAULT_CHARS_PER_TOKEN = 3.0  # deliberately cautious until we have real usage numbers
REMOVED_OUTPUT = "[Older tool output removed to fit the context window. Run the tool again if you need it.]"


def cap_tool_output(text: str, limit: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    """Shorten huge tool output, keeping the start and the end."""
    if len(text) <= limit:
        return text
    head = int(limit * 0.7)
    tail = limit - head
    omitted = len(text) - limit
    return (
        f"{text[:head]}\n\n[... {omitted:,} characters omitted. Use read_file_range "
        f"or a narrower command to see them ...]\n\n{text[-tail:]}"
    )


def _size(messages: list[dict]) -> int:
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)


def _valid_call(call: dict) -> dict:
    """Providers reject history containing broken JSON arguments (e.g. from a
    reply that was cut off), which would make every later request fail."""
    try:
        if isinstance(json.loads(call["function"]["arguments"]), dict):
            return call
    except (json.JSONDecodeError, TypeError):
        pass
    return {**call, "function": {**call["function"], "arguments": "{}"}}


def _clean(messages: list[dict]) -> list[dict]:
    """Drop our bookkeeping fields and make sure every tool call has a result."""
    cleaned: list[dict] = []
    pending: list[str] = []

    def close_pending():
        for call_id in pending:
            cleaned.append({"role": "tool", "tool_call_id": call_id, "content": "[No result: interrupted]"})
        pending.clear()

    for msg in messages:
        if msg.get("role") == "tool":
            if msg.get("tool_call_id") in pending:
                pending.remove(msg["tool_call_id"])
                cleaned.append(dict(msg))
            continue
        close_pending()
        msg = {k: v for k, v in msg.items() if k not in ("usage", "finish_reason")}
        if msg.get("tool_calls"):
            msg["tool_calls"] = [_valid_call(c) for c in msg["tool_calls"]]
        cleaned.append(msg)
        pending.extend(c["id"] for c in msg.get("tool_calls") or [])
    close_pending()
    return cleaned


class ContextWindow:
    """Estimates request size and trims it, learning from real token counts."""

    def __init__(self, tools: list[dict]):
        self._tools_size = len(json.dumps(tools))
        self._chars_per_token = DEFAULT_CHARS_PER_TOKEN
        self._last_request_chars = 0

    def estimate_tokens(self, messages: list[dict]) -> int:
        return int((_size(messages) + self._tools_size) / self._chars_per_token)

    def record_usage(self, prompt_tokens: int) -> None:
        """Calibrate the estimate with what the provider actually counted."""
        if prompt_tokens > 0 and self._last_request_chars:
            ratio = self._last_request_chars / prompt_tokens
            self._chars_per_token = min(6.0, max(1.0, ratio))

    def prepare(self, system: dict, context: list[dict], limit: int | None,
                shrink: bool = False) -> tuple[list[dict], bool]:
        """Return (messages to send, whether anything was trimmed).

        shrink=True halves the budget, for when the provider rejected the
        request as too long despite our estimate.
        """
        messages = [system] + _clean(context)
        total = _size(messages) + self._tools_size

        budget = None
        if limit:
            budget = limit * TRIM_THRESHOLD * self._chars_per_token
        if shrink:
            budget = min(budget or total, total) / 2

        trimmed = False
        if budget is not None and total > budget:
            messages, trimmed = self._trim(messages, budget - self._tools_size)

        self._last_request_chars = _size(messages) + self._tools_size
        return messages, trimmed

    @staticmethod
    def _trim(messages: list[dict], budget: float) -> tuple[list[dict], bool]:
        size = _size(messages)
        trimmed = False

        # 1. Blank out old tool results, oldest first, sparing the current round
        last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=0)
        last_call = max((i for i, m in enumerate(messages) if m.get("tool_calls") and i > last_user),
                        default=len(messages))
        for i, msg in enumerate(messages[:last_call]):
            if size <= budget:
                return messages, trimmed
            if msg.get("role") == "tool" and len(msg.get("content") or "") > len(REMOVED_OUTPUT):
                replacement = {**msg, "content": REMOVED_OUTPUT}
                size -= _size([msg]) - _size([replacement])
                messages[i] = replacement
                trimmed = True

        # 2. Drop whole turns, oldest first, always keeping the latest one
        turns = [i for i, m in enumerate(messages) if m.get("role") == "user"]
        cut = None
        for start, end in zip(turns, turns[1:]):
            if size <= budget:
                break
            size -= _size(messages[start:end])
            cut = end
        if cut is not None:
            messages = messages[:1] + messages[cut:]
            trimmed = True

        # 3. Still too big: shorten tool results in the latest turn
        results = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
        if size > budget and results:
            other = size - sum(len(messages[i].get("content") or "") for i in results)
            share = max(500, int((budget - other) / len(results)))
            for i in results:
                content = messages[i].get("content") or ""
                if len(content) > share:
                    messages[i] = {**messages[i], "content": cap_tool_output(content, share)}
                    trimmed = True

        return messages, trimmed


def is_context_overflow(error: Exception) -> bool:
    """Whether a provider error means the request was too long."""
    text = str(error).lower()
    return any(s in text for s in (
        "context length", "context_length", "context window", "maximum context",
        "prompt is too long", "too many tokens", "input is too long",
        "exceeds the maximum number of tokens",
    ))
