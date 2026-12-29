import re
import sys
import time
from pathlib import Path

import pytest

from gideon.display import VERSION
from gideon.tools import run_bash as bash
from gideon.tools.edit_file import edit_file
from gideon.tools.grep_search import _python_grep, grep_search
from gideon.tools.write_file import write_file


def test_grep(project):
    (project / "g.py").write_text("foo\nbar\nfoo 12\n-dash\n")
    (project / "b.bin").write_bytes(b"foo\0\xff")
    assert grep_search("foo|bar").splitlines() == ["g.py:1:foo", "g.py:2:bar", "g.py:3:foo 12"]
    assert len(grep_search("fo+").splitlines()) == 2
    assert grep_search(r"foo \d+") == "g.py:3:foo 12"
    assert grep_search("-dash") == "g.py:4:-dash"
    assert grep_search("FOO", case_sensitive=False).count("\n") == 1
    assert _python_grep("foo|bar", project, True).count("\n") == 2


def test_grep_limits_results(project):
    (project / "many.txt").write_text("hit\n" * 5000)
    assert len(grep_search("hit").splitlines()) == 201


def test_line_endings_are_preserved(project):
    f = project / "c.txt"
    f.write_bytes(b"a\r\nb\r\nc\r\n")
    edit_file("c.txt", "a\nb", "x\ny")
    assert f.read_bytes() == b"x\r\ny\r\nc\r\n"
    write_file("c.txt", "1\n2\n")
    assert f.read_bytes() == b"1\r\n2\r\n"
    f.write_bytes(b"a\r\nb\n")
    edit_file("c.txt", "b", "z")
    assert f.read_bytes() == b"a\r\nz\n"


posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")


@posix
def test_bash_output(project):
    assert "ok\n\ufffd\nmore" in bash.run_bash(r"printf 'ok\n\377\nmore\n'")
    out = bash.run_bash("echo START; yes | head -c 3000000; echo END; exit 3")
    assert len(out) < 60_000 and "START" in out and "END" in out and "exit code: 3" in out


@posix
def test_bash_timeout_kills_children(project, monkeypatch):
    monkeypatch.setattr(bash, "BASH_TIMEOUT_SECONDS", 0.3)
    assert "timed out" in bash.run_bash("sh -c 'sleep 1.5; touch survived'; true")
    time.sleep(1.7)
    assert not (project / "survived").exists()


def test_versions_match():
    text = (Path(__file__).parent.parent / "pyproject.toml").read_text()
    assert re.search(r'^version = "(.+)"', text, re.M).group(1) == VERSION
