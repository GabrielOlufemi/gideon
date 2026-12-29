import httpx
import json
import pytest

from conftest import calls, reply, tool_call
from gideon import config, loop, models, openrouter
from gideon.context import REMOVED_OUTPUT, ContextWindow, cap_tool_output
from gideon.exceptions import NetworkError

SYSTEM = {"role": "system", "content": "s"}


def live(*items):
    return lambda timeout=None: [{"id": i, "context_length": n} for i, n in items]


def offline(timeout=None):
    raise NetworkError("offline")


def test_stale_saved_size_is_corrected(cfg, monkeypatch):
    config.set_context_length(128_000)
    monkeypatch.setattr(models, "fetch_models", live(("deepseek/deepseek-v4-pro", 1_048_576)))
    models.refresh_context_length("deepseek/deepseek-v4-pro")
    assert config.get_context_length() == 1_048_576


def test_offline_refresh(cfg, monkeypatch):
    config.set_context_length(128_000)
    monkeypatch.setattr(models, "fetch_models", offline)
    models.refresh_context_length("some/custom-model")
    assert config.get_context_length() == 128_000
    models.refresh_context_length("deepseek/deepseek-v4-pro")
    assert config.get_context_length() == 1_048_576


def test_unknown_size_does_not_keep_previous_models_limit(cfg, monkeypatch):
    monkeypatch.setattr(models, "fetch_models", offline)
    monkeypatch.setattr(models, "select_choice", lambda *a: "some/unknown")
    models.pick_model()
    assert config.get_context_length() is None


def test_requests_stay_inside_the_window(chat, project):
    (project / "big.txt").write_text("x" * 400_000)
    chat.run(["go"], [calls(tool_call("read_file", f"c{i}", path="big.txt")) for i in range(12)] + [reply("ok")])
    window = ContextWindow(loop.TOOLS)
    assert all(window.estimate_tokens(r) <= 100_000 for r in chat.requests)
    assert any(m["content"] == REMOVED_OUTPUT for m in chat.requests[-1])
    # The saved conversation keeps everything
    assert not any(m["content"] == REMOVED_OUTPUT for m in chat.saved["messages"])


def test_trim_drops_old_turns_but_keeps_latest():
    context = []
    for i in range(20):
        context += [{"role": "user", "content": f"{i} " + "x" * 1000}, {"role": "assistant", "content": "y" * 1000}]
    context.append({"role": "user", "content": "latest"})
    messages, trimmed = ContextWindow([]).prepare(SYSTEM, context, 2_000)
    assert trimmed and messages[0] == SYSTEM and messages[-1]["content"] == "latest"
    assert messages[1]["role"] == "user" and len(messages) < len(context)


def test_overflow_error_retries_smaller_once(chat):
    context = [{"role": "user", "content": "a" * 5000}, {"role": "assistant", "content": "b"}]
    chat.run(["go"], [NetworkError("maximum context length is 5"), reply("ok")], context=context)
    assert len(json.dumps(chat.requests[1])) < len(json.dumps(chat.requests[0]))
    assert chat.saved["messages"][-1]["content"] == "ok"


def test_bar_updates_each_round_and_tokens_all_count(chat, monkeypatch):
    bars = []
    monkeypatch.setattr(loop, "print_context_bar", lambda p, c, limit, auto: bars.append((p, limit)))
    chat.run(["go"], [
        calls(tool_call("list_directories", dir_path="."), usage={"prompt_tokens": 100, "completion_tokens": 1}),
        reply("ok", usage={"prompt_tokens": 200, "completion_tokens": 2}),
    ])
    assert bars == [(100, 100_000), (200, 100_000)]
    assert config.get_total_tokens_used() == 303


def test_bar_shows_overflow(capsys):
    from gideon.display import console, print_context_bar
    with console.capture() as out:
        print_context_bar(150, 0, 100)
        print_context_bar(1500, 0, None)
    assert "150%" in out.get() and "1,500 tokens" in out.get()


def test_estimate_calibrates_from_usage():
    window = ContextWindow([])
    messages, _ = window.prepare(SYSTEM, [{"role": "user", "content": "x" * 10_000}], None)
    window.record_usage(5_000)
    assert window.estimate_tokens(messages) == pytest.approx(5_000, rel=0.02)


def test_cap_tool_output_keeps_both_ends():
    out = cap_tool_output("A" + "x" * 100_000 + "Z")
    assert len(out) < 61_000 and out[0] == "A" and out[-1] == "Z" and "omitted" in out


def stream(monkeypatch, status=200, body=""):
    real = httpx.Client
    transport = httpx.MockTransport(lambda r: httpx.Response(status, text=body))
    monkeypatch.setattr(openrouter.httpx, "Client", lambda **k: real(transport=transport))
    return list(openrouter.chat_stream([], "m", "k"))


def sse(*chunks):
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"


@pytest.mark.parametrize("choices", [[], [{"delta": {}}]])
def test_trailing_usage_is_kept(monkeypatch, choices):
    out = stream(monkeypatch, body=sse(
        {"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}], "usage": None},
        {"choices": choices, "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
    ))
    assert out[0] == "hi" and len(out) == 2
    assert out[1]["usage"] == {"prompt_tokens": 10, "completion_tokens": 2}


def test_streamed_tool_calls_are_joined(monkeypatch):
    def part(**tc):
        return {"choices": [{"delta": {"tool_calls": [{"index": 0, **tc}]}}]}
    out = stream(monkeypatch, body=sse(
        part(id="a", function={"name": "read_file", "arguments": '{"pa'}),
        part(function={"arguments": 'th":"x"}'}),
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ))
    assert out[-1]["tool_calls"][0] == tool_call("read_file", "a", path="x") | {
        "function": {"name": "read_file", "arguments": '{"path":"x"}'}}


def test_http_error_includes_provider_reason(monkeypatch):
    body = json.dumps({"error": {"message": "Provider returned error", "metadata": {"raw": "prompt is too long"}}})
    with pytest.raises(NetworkError, match="prompt is too long"):
        stream(monkeypatch, 400, body)
