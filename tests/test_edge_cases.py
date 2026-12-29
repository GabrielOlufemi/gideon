import subprocess

from conftest import calls, reply, tool_call
from gideon import file_history, system_prompt
from gideon.file_history import FileHistory
from gideon.tools import git_context


def test_closed_input_ends_session(chat):
    def closed():
        raise EOFError
    chat.run([closed, "never sent"], [reply("x")])
    assert not chat.requests


def test_broken_tool_arguments_do_not_poison_later_requests(chat):
    broken = tool_call("write_file")
    broken["function"]["arguments"] = '{"path": "a.txt", "content": "cut o'
    chat.run(["go"], [calls(broken), reply("ok")])
    sent = chat.requests[1]
    assert sent[2]["tool_calls"][0]["function"]["arguments"] == "{}"
    assert "malformed" in sent[3]["content"]


def test_empty_and_non_object_arguments(chat):
    empty, listy = tool_call("get_git_context", "1"), tool_call("read_file", "2")
    empty["function"]["arguments"], listy["function"]["arguments"] = "", "[1]"
    chat.run(["go"], [calls(empty, listy), reply("ok")])
    results = [m["content"] for m in chat.saved["messages"] if m["role"] == "tool"]
    assert "git" in results[0] and "malformed" not in results[0]
    assert "must be a JSON object" in results[1]


def test_git_context_works_in_a_subfolder(project, monkeypatch):
    assert "Not a git repository" in git_context.get_git_context()
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    (project / "sub").mkdir()
    monkeypatch.setattr(git_context, "BASE_PATH", project / "sub")
    assert "Not a git repository" not in git_context.get_git_context()


def test_memory_cap_counts_bytes(project, monkeypatch):
    memory = project / "memory.md"
    memory.write_text("\u00e9\n" * 2000, encoding="utf-8")
    monkeypatch.setattr(system_prompt, "MEMORY_FILE", memory)
    assert len(system_prompt.read_memory().encode()) <= system_prompt.MEMORY_MAX_BYTES


def test_huge_folder_move_is_noted_not_copied(project, monkeypatch):
    monkeypatch.setattr(file_history, "MAX_FOLDER_FILES", 2)
    (project / "d").mkdir()
    for i in range(3):
        (project / "d" / str(i)).write_text("x")
    history = FileHistory()
    history.capture_move("d", "e")
    assert history.notes_since(0) == ["moved folder d to e (too large to snapshot)"]
    assert len(history.entries) == 1
