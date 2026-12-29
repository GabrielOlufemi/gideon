import json

import httpx
import pytest

from conftest import calls, reply, tool_call
from gideon import loop, openrouter
from gideon.exceptions import NoCreditsError


REAL_CLIENT = httpx.Client


def error(monkeypatch, body, headers=None, status=402):
    sent = []

    def handle(request):
        sent.append(json.loads(request.content))
        return httpx.Response(status, text=body, headers=headers)

    monkeypatch.setattr(openrouter.httpx, "Client", lambda **k: REAL_CLIENT(transport=httpx.MockTransport(handle)))
    with pytest.raises(NoCreditsError) as caught:
        list(openrouter.chat_stream([], "m", "k", max_tokens=5))
    assert sent[0]["max_tokens"] == 5
    return caught.value


def body(source=None, reason=None, message="msg", **extra):
    return json.dumps({"error": {"message": message, "metadata": {"limit_source": source, "reason": reason}, **extra}})


@pytest.mark.parametrize("header,wait", [({"Retry-After": "12"}, 12), ({}, 5), ({"Retry-After": "soon"}, 5)])
def test_temporary_hold(monkeypatch, header, wait):
    e = error(monkeypatch, body("openrouter_in_flight_budget", "in_flight_budget_exhausted"), header)
    assert e.retry_after == wait and "temporary" in str(e)


def test_too_expensive_is_not_waited_on(monkeypatch):
    e = error(monkeypatch, body("openrouter_credits", "weight_exceeds_budget"))
    assert e.too_expensive and e.retry_after is None


def test_key_limit_and_empty_balance(monkeypatch):
    key = error(monkeypatch, body("openrouter_key_limit"))
    empty = error(monkeypatch, body("openrouter_credits", message="Add more credits"))
    assert "key has reached its own spending limit" in str(key)
    assert "insufficient credits. Add more credits" in str(empty)
    assert not any((key.retry_after, key.too_expensive, empty.retry_after, empty.too_expensive))


def test_unreadable_body(monkeypatch):
    assert "insufficient credits" in str(error(monkeypatch, "<html>"))


def test_error_sent_inside_the_stream(monkeypatch):
    chunk = body("openrouter_in_flight_budget", code=402)
    assert error(monkeypatch, f"data: {chunk}\n\n", status=200).retry_after == 5


@pytest.fixture
def sleeps(monkeypatch):
    slept = []
    monkeypatch.setattr(loop.time, "sleep", slept.append)
    return slept


HOLD = NoCreditsError("temporary", retry_after=7)


def test_waits_then_continues_mid_task(chat, sleeps):
    chat.run(["go"], [calls(tool_call("list_directories", dir_path=".")), HOLD, HOLD, reply("done")])
    assert sleeps == [7, 7]
    assert [m["role"] for m in chat.saved["messages"]] == ["user", "assistant", "tool", "assistant"]
    assert chat.saved["messages"][-1]["content"] == "done"


def test_waiting_is_limited(chat, sleeps):
    chat.run(["go"], [NoCreditsError("temporary", retry_after=9999)] * 10)
    assert sleeps == [loop.MAX_CREDIT_WAIT_SECONDS] * loop.MAX_CREDIT_WAITS
    assert chat.drafts[-1] == "go"


def test_ctrl_c_while_waiting(chat, monkeypatch):
    def interrupt(_):
        raise KeyboardInterrupt
    monkeypatch.setattr(loop.time, "sleep", interrupt)
    chat.run(["go"], [HOLD, reply("never")])
    assert len(chat.requests) == 1 and chat.drafts[-1] == "go"


def test_too_expensive_retries_once_with_shorter_reply(chat, sleeps):
    costly = NoCreditsError("costly", too_expensive=True)
    chat.run(["go"], [costly, reply("ok")])
    assert chat.max_tokens == [None, loop.REDUCED_MAX_TOKENS] and not sleeps
    chat.max_tokens.clear()
    chat.run(["go"], [costly, costly, reply("never")])
    assert len(chat.max_tokens) == 2


def test_really_out_of_credits_is_not_retried(chat, sleeps, capsys):
    chat.run(["go"], [NoCreditsError("OpenRouter reports insufficient credits."), reply("never")])
    assert len(chat.requests) == 1 and not sleeps
    assert "insufficient credits" in capsys.readouterr().out
