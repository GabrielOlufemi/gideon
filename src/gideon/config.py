import json
import os
import tempfile
from pathlib import Path


CONFIG_DIR = Path.home() / ".gideon"
CONFIG_PATH = CONFIG_DIR / "config.json"

DEFAULTS = {
    "agent_name": "Gideon",
    "model": None,
    "openrouter_api_key": None,
    "context_length": None,
    "total_tokens_used": 0,
}

_config_cache: dict | None = None


def write_private_json(path: Path, data) -> None:
    """Atomically write JSON that only the current user can read.

    Used for the config (API key) and sessions (file contents). Writing to a
    temp file first means a crash mid-write can't corrupt the existing file.
    """
    path = Path(path).resolve()  # keep symlinked configs as symlinks
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")  # created 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_config() -> dict:
    global _config_cache
    if _config_cache is not None:
        return _config_cache

    if not CONFIG_PATH.exists():
        _config_cache = dict(DEFAULTS)
        return _config_cache

    with open(CONFIG_PATH, "r") as f:
        _config_cache = json.load(f)

    for key, value in DEFAULTS.items():
        _config_cache.setdefault(key, value)

    return _config_cache


def save_config(config: dict) -> None:
    global _config_cache
    _config_cache = config
    write_private_json(CONFIG_PATH, config)

# retrieves agent name -> incase I decide to change agent name
def get_agent_name() -> str:
    return load_config()["agent_name"]

# exists on startup to know if setup has occurred before
def is_configured() -> bool:
    config = load_config()
    return config.get("openrouter_api_key") is not None

def get_context_length() -> int | None:
    return load_config().get("context_length")

def set_context_length(value: int | None) -> None:
    config = load_config()
    config["context_length"] = value
    save_config(config)

def get_total_tokens_used() -> int:
    return load_config().get("total_tokens_used", 0)

def set_total_tokens_used(value: int) -> None:
    config = load_config()
    config["total_tokens_used"] = value
    save_config(config)