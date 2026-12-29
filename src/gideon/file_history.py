"""Records file states so /rewind can restore them.

Every entry belongs to the turn (index of its user message) that changed it.
Within a turn only a file's first state is kept, since that's what rewinding
to before the turn needs.
"""

import base64
import hashlib
import os
from pathlib import Path

from gideon.tools.pathsafe import BASE_PATH, is_safe_path

MAX_SNAPSHOT_BYTES = 10 * 1024 * 1024
# Snapshots live in the session file, so don't copy something like node_modules into it
MAX_FOLDER_BYTES = 20 * 1024 * 1024
MAX_FOLDER_FILES = 1000


def _hash(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


def _read(target: Path) -> bytes | None:
    return target.read_bytes() if target.is_file() else None


class FileHistory:
    def __init__(self, entries: list[dict] | None = None):
        # Ignore entries in an unknown shape instead of guessing: restoring
        # from a bad snapshot could destroy a file.
        self.entries = [
            e for e in entries or []
            if isinstance(e, dict) and isinstance(e.get("turn_index"), int)
            and ("note" in e or ("path" in e and "data" in e))
        ]
        self.turn_index = 0
        self._touched: set[str] = set()  # paths captured for the running tool

    def begin_turn(self, turn_index: int) -> None:
        self.turn_index = turn_index

    def note(self, text: str) -> None:
        """Record a change that can't be undone, so /rewind can say so."""
        entry = {"turn_index": self.turn_index, "note": text}
        if entry not in self.entries:
            self.entries.append(entry)

    def capture(self, path: str) -> None:
        """Save a file (or every file in a directory) before it changes."""
        if not is_safe_path(path):
            return
        target = (BASE_PATH / path).resolve()
        if target.is_dir():
            for root, _, names in os.walk(target):
                for name in names:
                    self._capture_file(Path(root) / name)
        else:
            self._capture_file(target)

    def capture_move(self, source: str, destination: str) -> None:
        if not (is_safe_path(source) and is_safe_path(destination)):
            return
        src = (BASE_PATH / source).resolve()
        dst = (BASE_PATH / destination).resolve()
        if not src.exists() or dst.exists():
            return  # the move will be refused
        if src.is_dir() and self._too_large(src):
            self.note(f"moved folder {source} to {destination} (too large to snapshot)")
            return
        self.capture(source)
        if src.is_dir():
            for root, _, names in os.walk(src):
                for name in names:
                    self._capture_file(dst / (Path(root) / name).relative_to(src))
        else:
            self._capture_file(dst)

    @staticmethod
    def _too_large(folder: Path) -> bool:
        count = size = 0
        for root, _, names in os.walk(folder):
            for name in names:
                count += 1
                try:
                    size += (Path(root) / name).lstat().st_size
                except OSError:
                    pass
                if count > MAX_FOLDER_FILES or size > MAX_FOLDER_BYTES:
                    return True
        return False

    def _capture_file(self, target: Path) -> None:
        rel = target.relative_to(BASE_PATH).as_posix()
        self._touched.add(rel)
        if any(e.get("path") == rel and e["turn_index"] == self.turn_index for e in self.entries):
            return
        if target.is_symlink():
            self.note(f"{rel} (symlink)")
            return
        try:
            if target.is_file() and target.stat().st_size > MAX_SNAPSHOT_BYTES:
                self.note(f"{rel} (too large to snapshot)")
                return
            data = _read(target)
            mode = target.stat().st_mode & 0o777 if data is not None else None
        except OSError as e:
            self.note(f"{rel} (could not be read: {e.strerror})")
            return
        self.entries.append({
            "turn_index": self.turn_index,
            "path": rel,
            "data": None if data is None else base64.b64encode(data).decode("ascii"),
            "mode": mode,
            "after": _hash(data),
        })

    def settle(self) -> None:
        """After a tool ran: record resulting states, drop files it left alone."""
        kept = []
        for e in self.entries:
            if e.get("path") in self._touched and e["turn_index"] == self.turn_index:
                try:
                    now = _hash(_read(BASE_PATH / e["path"]))
                except OSError:
                    now = e["after"]
                before = None if e["data"] is None else _hash(base64.b64decode(e["data"]))
                if now == before and e["after"] == before:
                    continue
                e["after"] = now
            kept.append(e)
        self.entries = kept
        self._touched.clear()

    def _plan(self, turn_index: int) -> dict[str, dict]:
        """Earliest saved state per file, from the given turn onwards."""
        plan: dict[str, dict] = {}
        for e in self.entries:
            if "path" in e and e["turn_index"] >= turn_index and is_safe_path(e["path"]):
                plan.setdefault(e["path"], e)
        return plan

    def notes_since(self, turn_index: int) -> list[str]:
        return [e["note"] for e in self.entries if "note" in e and e["turn_index"] >= turn_index]

    def changed_since(self, turn_index: int) -> list[str]:
        """Files edited by someone else after Gideon last touched them."""
        latest = {e["path"]: e["after"] for e in self.entries if "path" in e}
        changed = []
        for path in self._plan(turn_index):
            try:
                if _hash(_read(BASE_PATH / path)) != latest[path]:
                    changed.append(path)
            except OSError:
                changed.append(path)
        return changed

    def rewind(self, turn_index: int, skip: list[str] | None = None) -> tuple[list[str], list[str]]:
        """Restore files to before the given turn. Returns (restored, errors)."""
        restored, errors = [], []
        for path, e in self._plan(turn_index).items():
            if path in (skip or []):
                continue
            target = BASE_PATH / path
            try:
                if e["data"] is None:
                    if target.is_file():
                        target.unlink()
                        self._remove_empty_parents(target)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(base64.b64decode(e["data"]))
                    if e.get("mode") is not None:
                        target.chmod(e["mode"])
                restored.append(path)
            except (OSError, ValueError) as err:
                errors.append(f"{path}: {err}")
        self.entries = [e for e in self.entries if e["turn_index"] < turn_index]
        return restored, errors

    @staticmethod
    def _remove_empty_parents(target: Path) -> None:
        for parent in target.parents:
            if parent == BASE_PATH:
                break
            try:
                parent.rmdir()  # only succeeds when empty
            except OSError:
                break
