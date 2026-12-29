import stat

import pytest

from conftest import calls, reply, tool_call
from gideon import config, loop
from gideon.exceptions import NetworkError, PickerCancelled


def test_ctrl_c_in_tool_ends_turn_and_saves(chat, monkeypatch):
    def interrupted(cmd):
        raise KeyboardInterrupt
    monkeypatch.setattr(loop, "run_bash", interrupted)
    chat.run(["go", "next"], [
        calls(tool_call("run_bash", "1", command="x", description="d"), tool_call("read_file", "2", path="a")),
        reply("ok")])
    assert len(chat.requests) == 2  # one per message: the interrupted turn stopped
    assert [m["role"] for m in chat.requests[1][1:]] == ["user", "assistant", "tool", "tool", "assistant", "user"]


def test_failed_turn_is_saved_once_tools_ran(chat, project):
    chat.run(["go"], [calls(tool_call("write_file", path="a", content="x")), NetworkError("503")])
    assert [m["role"] for m in chat.saved["messages"]] == ["user", "assistant", "tool", "assistant"]
    assert chat.saved["file_snapshots"]


def test_message_returns_to_input_when_request_fails(chat):
    chat.run(["hello", "hello"], [NetworkError("503"), reply("ok")])
    assert chat.drafts[1] == "hello"
    assert [m["role"] for m in chat.requests[1]] == ["system", "user"]


def test_partial_reply_is_kept_on_ctrl_c(chat):
    chat.run(["go"], [["half an ans", KeyboardInterrupt()]])
    assert chat.saved["messages"][-1]["content"].startswith("half an ans")


def test_empty_replies_stop(chat):
    chat.run(["go"], [reply("")] * 50)
    assert len(chat.requests) == loop.MAX_EMPTY_RETRIES + 1


def test_config_changes_apply_immediately(chat, monkeypatch):
    monkeypatch.setattr(loop, "open_config", lambda: config.save_config(
        {**config.load_config(), "model": "new", "openrouter_api_key": "k2"}))
    chat.run(["/config", "hi"], [reply("ok")])
    assert chat.models == [("new", "k2")]


@pytest.mark.parametrize("text,sent", [
    ("leave the tests alone", 1), ("exit codes are wrong", 1), ("quit", 0), (" Exit ", 0), ("/exit", 0)])
def test_only_bare_words_quit(chat, text, sent):
    chat.run([text], [reply("ok")])
    assert len(chat.requests) == sent


def test_approval_shows_everything():
    with loop.console.capture() as out:
        loop.print_permission("run_bash", "rm [a-z]* [red]x [/tmp]\x1b[2K\u202e", "why [bold]")
    text = out.get()
    assert "rm [a-z]* [red]x [/tmp]\\x1b[2K\\u202e" in text and "why [bold]" in text


def test_approval_shows_overwrite_and_replace_all(chat, project, capsys):
    (project / "a.txt").write_text("x1\nx2\n")
    chat.run(["go"], [
        calls(tool_call("edit_file", "1", path="a.txt", old_string="x", new_string="y", replace_all=True),
              tool_call("write_file", "2", path="a.txt", content="brand new")),
        reply("ok")], ["no", PickerCancelled()], auto=False)
    out = capsys.readouterr().out
    assert "+y1" in out and "+y2" in out and "+brand new" in out
    assert (project / "a.txt").read_text() == "x1\nx2\n"


def test_history_with_brackets_can_be_shown(chat):
    chat.run(["see [/x] here"], [calls(tool_call("grep_search", pattern="[/x]")), reply("ok")])
    assert "No matches" in chat.saved["messages"][2]["content"]
    loop.print_history(chat.saved["messages"])


def test_private_files(chat):
    chat.run(["hi"], [reply("ok")])
    for path in (config.CONFIG_PATH, chat.session):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
