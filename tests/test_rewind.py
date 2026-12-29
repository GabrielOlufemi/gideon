import pytest

from conftest import calls, reply, tool_call
from gideon.exceptions import PickerCancelled
from gideon.file_history import FileHistory


def write(path, content):
    return calls(tool_call("write_file", path=path, content=content))


def message(n):
    """Menu picker: the nth user message (the menu lists newest first)."""
    return lambda choices: choices[::-1][n].value


TWO_EDITS = [write("a.txt", "v1"), reply("r1"), write("a.txt", "v2"), reply("r2")]


@pytest.mark.parametrize("turn,expected", [(0, "v0"), (1, "v1")])
def test_restores_state_before_the_chosen_message(chat, project, turn, expected):
    (project / "a.txt").write_text("v0")
    chat.run(["one", "two", "/rewind"], TWO_EDITS, [message(turn)])
    assert (project / "a.txt").read_text() == expected
    assert chat.drafts[-1] == ["one", "two"][turn]
    assert len(chat.saved["messages"]) == turn * 4


def test_several_rounds_in_one_turn(chat, project):
    (project / "a.txt").write_text("v0")
    chat.run(["one", "/rewind"], [write("a.txt", "v1"), write("./a.txt", "v2"), write("new/b.txt", "b"), reply("ok")],
             [message(0)])
    assert (project / "a.txt").read_text() == "v0"
    assert not (project / "new").exists()


def test_no_consecutive_user_messages_after_rewind(chat):
    chat.run(["one", "two", "/rewind", "three"], [reply("1"), reply("2"), reply("3")], [message(1)])
    assert [m["content"] for m in chat.requests[-1][1:]] == ["one", "1", "three"]


def test_binary_file_survives(chat, project):
    data = b"\xff\xfe\x00DATA"
    (project / "b.bin").write_bytes(data)
    chat.run(["one", "/rewind"], [write("b.bin", "x"), reply("ok")], [message(0)])
    assert (project / "b.bin").read_bytes() == data


def test_file_and_directory_moves_are_undone(chat, project):
    (project / "a.sh").write_text("a")
    (project / "a.sh").chmod(0o755)
    (project / "d/sub").mkdir(parents=True)
    (project / "d/sub/f.txt").write_text("f")
    chat.run(["one", "/rewind"], [
        calls(tool_call("move_file", "1", source="a.sh", destination="z.sh"),
              tool_call("move_file", "2", source="d", destination="e/d2")),
        reply("ok")], [message(0)])
    assert (project / "a.sh").read_text() == "a" and (project / "a.sh").stat().st_mode & 0o777 == 0o755
    assert (project / "d/sub/f.txt").read_text() == "f"
    assert not (project / "z.sh").exists() and not (project / "e").exists()


def test_cancel_changes_nothing(chat, project):
    (project / "a.txt").write_text("v0")
    chat.run(["one", "two", "/rewind"], TWO_EDITS, [PickerCancelled()])
    assert (project / "a.txt").read_text() == "v2" and len(chat.saved["messages"]) == 8


@pytest.mark.parametrize("overwrite,expected", [(False, "mine"), (True, "v0")])
def test_asks_before_discarding_users_own_edits(chat, project, overwrite, expected):
    (project / "a.txt").write_text("v0")

    def edit_by_hand():
        (project / "a.txt").write_text("mine")
        return "/rewind"

    chat.run(["one", edit_by_hand], [write("a.txt", "v1"), reply("ok")], [message(0), overwrite])
    assert (project / "a.txt").read_text() == expected


def test_failed_edit_is_not_recorded(chat, project):
    (project / "a.txt").write_text("v0")
    chat.run(["one"], [calls(tool_call("edit_file", path="a.txt", old_string="nope", new_string="x")), reply("ok")])
    assert "file_snapshots" not in chat.saved


def test_shell_commands_are_reported(chat, capsys):
    chat.run(["one", "/rewind"], [calls(tool_call("run_bash", command="echo hi", description="d")), reply("ok")],
             [message(0)])
    assert "shell command: echo hi" in capsys.readouterr().out


def test_rewind_works_after_resuming(chat, project):
    (project / "a.txt").write_text("v0")
    chat.run(["one"], [write("a.txt", "v1"), reply("ok")])
    chat.run(["/rewind"], [], [message(0)], context=chat.saved["messages"])
    assert (project / "a.txt").read_text() == "v0"


def test_never_restores_outside_project_or_from_bad_entries(project):
    outside = project.parent / "outside.txt"
    outside.write_text("mine")
    history = FileHistory([
        {"turn_index": 0, "path": "../outside.txt", "data": None, "mode": None, "after": None},
        {"turn_index": 0, "path": "a.txt", "content": None},
    ])
    history.rewind(0)
    assert outside.read_text() == "mine"
