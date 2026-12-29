import json
import httpx
from gideon.exceptions import AuthError, NetworkError, NoCreditsError

CONNECT_LIMIT = 10.0
WRITE_LIMIT = 10.0
READ_LIMIT = 300.0
POOL_LIMIT = 10.0

DEFAULT_CREDIT_WAIT = 5.0  # when OpenRouter doesn't say how long to wait

TIMEOUT = httpx.Timeout(connect=CONNECT_LIMIT, read=READ_LIMIT, write=WRITE_LIMIT, pool=POOL_LIMIT)

# currently redundant
def chat(messages: list[dict], model: str, api_key: str, tools: list[dict] = None) -> dict:

    body = {
        "model" : model,
        "messages" : messages
    }

    if tools:
        body["tools"] = tools


    try:

        response = httpx.post(
            url = "https://openrouter.ai/api/v1/chat/completions",

            headers = {
                "Authorization" : f"Bearer {api_key}",
            },

            data=json.dumps(body),
            timeout=TIMEOUT
        )

        if response.status_code == 401:
            raise AuthError("API key rejected")

        if response.status_code == 402:
            raise NoCreditsError("Insufficient credits")

        return json.loads(response.text)
    except httpx.TimeoutException:
        raise NetworkError("Request to Openrouter timed out. Try again in a moment")
    
    except httpx.ConnectError:
        raise NetworkError("Could not reach OpenRouter")


def _error_message(err) -> str:
    """Readable text from an OpenRouter error, including the provider's own reason."""
    if not isinstance(err, dict):
        return str(err or "")
    message = str(err.get("message") or err)
    raw = (err.get("metadata") or {}).get("raw")
    return f"{message} ({str(raw)[:500]})" if raw else message


def _credits_error(err, retry_after: str | None = None) -> NoCreditsError:
    """Work out which kind of 402 this is.

    OpenRouter reserves each request's estimated cost until it settles, so it
    can reject one while the account still has credits. See "Handling 402
    errors" in https://openrouter.ai/docs/api/reference/limits.md
    """
    metadata = (err.get("metadata") or {}) if isinstance(err, dict) else {}
    source = metadata.get("limit_source")
    message = _error_message(err)

    if source == "openrouter_in_flight_budget" or (retry_after and not source):
        try:
            wait = max(1.0, float(retry_after))
        except (TypeError, ValueError):
            wait = DEFAULT_CREDIT_WAIT
        return NoCreditsError(
            "OpenRouter is still settling the cost of earlier requests. This is temporary and "
            "doesn't mean you're out of credits. Try again in a moment.", retry_after=wait)

    if source == "openrouter_key_limit":
        return NoCreditsError(
            "This API key has reached its own spending limit, which is separate from your "
            f"balance. Raise it in your OpenRouter key settings. {message}".strip())

    if metadata.get("reason") == "weight_exceeds_budget" or "fewer max_tokens" in message:
        return NoCreditsError(
            "This request costs more than OpenRouter allows for your current balance. "
            f"Add credits or start a shorter session. {message}".strip(), too_expensive=True)

    return NoCreditsError(f"OpenRouter reports insufficient credits. {message}".strip())


def chat_stream(messages: list[dict], model: str, api_key: str, tools: list[dict] = None,
                max_tokens: int | None = None):
    """Stream a chat completion. Yields content tokens as strings, then yields the final message dict."""

    body = {
        "model": model,
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
    }

    if max_tokens:
        body["max_tokens"] = max_tokens

    if tools:
        body["tools"] = tools

    with httpx.Client(timeout=TIMEOUT) as client:
        try:
            with client.stream(
                "POST",
                "https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                },
                data=json.dumps(body),
            ) as response:

                if response.status_code == 401:
                    raise AuthError("API key rejected")
                if response.status_code != 200:
                    response.read()
                    try:
                        err = response.json().get("error")
                    except (ValueError, AttributeError):
                        err = None
                    if response.status_code == 402:
                        raise _credits_error(err, response.headers.get("Retry-After"))
                    detail = _error_message(err)
                    raise NetworkError(
                        f"OpenRouter returned status {response.status_code}"
                        + (f": {detail}" if detail else "")
                    )

                content_so_far = ""
                tool_calls_by_index = {}
                usage = None
                finish_reason = None

                for line in response.iter_lines():
                    if not line.startswith("data: "):
                        continue

                    data_str = line[6:].strip()
                    if data_str == "[DONE]":
                        break

                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue

                    # OpenRouter sends SSE error events when the context is too
                    # long, credits are exhausted, or the model is unavailable.
                    # Surface them instead of silently dropping them.
                    if chunk.get("error"):
                        if isinstance(chunk["error"], dict) and str(chunk["error"].get("code")) == "402":
                            raise _credits_error(chunk["error"])
                        raise NetworkError(f"OpenRouter: {_error_message(chunk['error'])}")

                    # Must come before the choices check: the usage chunk often
                    # arrives last, with an empty choices list.
                    if chunk.get("usage"):
                        usage = chunk["usage"]

                    choices_list = chunk.get("choices")
                    if choices_list:
                        choice = choices_list[0]
                        delta = choice.get("delta") or {}
                        finish_reason = choice.get("finish_reason") or finish_reason

                        content = delta.get("content")
                        if content:
                            content_so_far += content
                            yield content

                        # Tool call deltas — accumulate by index
                        for tc in delta.get("tool_calls") or []:
                            acc = tool_calls_by_index.setdefault(tc.get("index", 0), {
                                "id": "",
                                "type": "function",
                                "function": {"name": "", "arguments": ""},
                            })
                            if tc.get("id"):
                                acc["id"] = tc["id"]
                            if tc.get("type"):
                                acc["type"] = tc["type"]
                            fn = tc.get("function") or {}
                            acc["function"]["name"] += fn.get("name") or ""
                            acc["function"]["arguments"] += fn.get("arguments") or ""

                    # Some providers send usage after finish_reason, so only
                    # stop early once we have both.
                    if finish_reason and usage:
                        break

                message = {"role": "assistant", "content": content_so_far or None}
                if finish_reason:
                    message["finish_reason"] = finish_reason
                if tool_calls_by_index:
                    message["tool_calls"] = [
                        tool_calls_by_index[i] for i in sorted(tool_calls_by_index)
                    ]
                if usage:
                    message["usage"] = {
                        "prompt_tokens": usage.get("prompt_tokens") or 0,
                        "completion_tokens": usage.get("completion_tokens") or 0,
                    }
                yield message

        except httpx.TimeoutException:
            raise NetworkError("Request to OpenRouter timed out. Try again in a moment")
        except httpx.ConnectError:
            raise NetworkError("Could not reach OpenRouter")
        except httpx.TransportError as e:
            raise NetworkError(f"Connection to OpenRouter was lost: {e}")

def validate_key(api_key: str) -> bool:

    try:

        response = httpx.get(
            url = "https://openrouter.ai/api/v1/key",
            headers = {
                "Authorization" : f"Bearer {api_key}"
            },
            timeout=TIMEOUT
        )

        if response.status_code == 401:
            raise AuthError("API key rejected")
        
        if response.status_code == 402:
            raise NoCreditsError("Insufficient credits")
        
        if response.status_code != 200:
            raise NetworkError(f"OpenRouter returned status {response.status_code}")

        data = response.json().get("data")
        if data is None:
            raise NetworkError("Unexpected response from OpenRouter — missing 'data' field")

        if data.get("limit_remaining") is None or data.get("limit_remaining", 0) > 0:
            return True
        else:
            return False
    except httpx.TimeoutException:
        raise NetworkError("Request to OpenRouter timed out. Try again in a moment")

    except httpx.ConnectError:
        raise NetworkError("Could not reach OpenRouter")
    

def fetch_models(timeout=TIMEOUT) -> list[dict]:
    try:
        response = httpx.get(
            url="https://openrouter.ai/api/v1/models",
            timeout=timeout
        )

        if response.status_code != 200:
            raise NetworkError(f"OpenRouter returned status {response.status_code}")

        models = response.json().get("data")
        if models is None:
            raise NetworkError("Unexpected response from OpenRouter — missing 'data' field")

        return models

    except httpx.TimeoutException:
        raise NetworkError("Request to OpenRouter timed out. Try again in a moment")
    except httpx.ConnectError:
        raise NetworkError("Could not reach OpenRouter")
    except httpx.TransportError as e:
        raise NetworkError(f"Connection to OpenRouter was lost: {e}")