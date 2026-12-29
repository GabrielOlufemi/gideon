"""Gideon fixes its project and home folders at import time, so point both at a
temp dir before anything imports it. Tests never touch the real ~/.gideon."""

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

_ROOT = Path(tempfile.mkdtemp(prefix="gideon-tests-")).resolve()
PROJECT = _ROOT / "project"
HOME = _ROOT / "home"
PROJECT.mkdir()
HOME.mkdir()
os.environ["HOME"] = os.environ["USERPROFILE"] = str(HOME)
os.chdir(PROJECT)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from gideon import config, loop  # noqa: E402


def pytest_unconfigure():
    os.chdir(_ROOT.parent)
    shutil.rmtree(_ROOT, ignore_errors=True)


def tool_call(name, call_id="c1", **args):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def calls(*tool_calls, usage=None):
    msg = {"role": "assistant", "content": None, "finish_reason": "tool_calls", "tool_calls": list(tool_calls)}
    return {**msg, "usage": usage} if usage else msg


def reply(text, usage=None):
    msg = {"role": "assistant", "content": text}
    return {**msg, "usage": usage} if usage else msg


@pytest.fixture
def project():
    for entry in PROJECT.iterdir():
        shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
    return PROJECT


@pytest.fixture
def cfg(project):
    shutil.rmtree(HOME / ".gideon", ignore_errors=True)
    data = {**config.DEFAULTS, "openrouter_api_key": "k", "model": "m", "context_length": 100_000}
    config.save_config(data)
    return data


class Chat:
    """Runs the real loop with scripted input, model replies and menu picks."""

    def __init__(self, monkeypatch, session):
        self.mp, self.session = monkeypatch, session
        self.max_tokens = []
        self.requests, self.models, self.drafts, self.menus = [], [], [], []

    def run(self, inputs, replies=(), picks=(), context=None, auto=True):
        inputs, replies, picks = iter(inputs), iter(replies), iter(picks)
        chat = self

        class Prompt:
            def __init__(self, *a, **k):
                pass

            def prompt(self, default=""):
                chat.drafts.append(default)
                value = next(inputs, "quit")
                return value() if callable(value) else value

        def chat_stream(messages, model, api_key, tools, max_tokens=None):
            chat.max_tokens.append(max_tokens)
            chat.requests.append(json.loads(json.dumps(messages)))
            chat.models.append((model, api_key))
            item = next(replies)
            for part in item if isinstance(item, list) else [item]:
                if isinstance(part, BaseException):
                    raise part
                yield part

        def select(message, choices):
            chat.menus.append(message)
            pick = next(picks)
            if isinstance(pick, BaseException):
                raise pick
            return pick(choices) if callable(pick) else pick

        self.mp.setattr(loop, "PromptSession", Prompt)
        self.mp.setattr(loop, "chat_stream", chat_stream)
        self.mp.setattr(loop, "select_choice", select)
        loop.run_loop(context if context is not None else [], self.session, self.session.parent, auto)
        return self

    @property
    def saved(self):
        return json.loads(self.session.read_text())


@pytest.fixture
def chat(monkeypatch, cfg):
    sessions = HOME / ".gideon" / "sessions"
    sessions.mkdir(parents=True)
    return Chat(monkeypatch, sessions / "session_2026-01-01_00-00-00.json")
