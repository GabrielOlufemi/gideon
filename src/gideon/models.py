# src/models.py -> src/gideon/models.py

import questionary

from gideon.openrouter import fetch_models
from gideon.picker import select_choice
from gideon.config import get_context_length, set_context_length

# Size lookups run at startup, so don't hang for long when offline
LOOKUP_TIMEOUT = 5.0

RECOMMENDED_MODELS = [
    {"id": "anthropic/claude-opus-4.8",  "label": "Claude Opus 4.8",  "provider": "Anthropic", "context_length": 1_000_000},
    {"id": "anthropic/claude-sonnet-5",  "label": "Claude Sonnet 5",  "provider": "Anthropic", "context_length": 1_000_000},
    {"id": "anthropic/claude-haiku-4.5", "label": "Claude Haiku 4.5", "provider": "Anthropic", "context_length": 200_000},

    {"id": "deepseek/deepseek-v4-pro",       "label": "DeepSeek V4 Pro",        "provider": "DeepSeek", "context_length": 1_048_576},
    {"id": "deepseek/deepseek-v4-flash",     "label": "DeepSeek V4 Flash",      "provider": "DeepSeek", "context_length": 1_048_576},
    {"id": "deepseek/deepseek-v3.2",         "label": "DeepSeek V3.2",          "provider": "DeepSeek", "context_length": 163_840},

    {"id": "google/gemini-3.1-pro-preview", "label": "Gemini 3.1 Pro",   "provider": "Google", "context_length": 1_048_576},
    {"id": "google/gemini-3.5-flash",       "label": "Gemini 3.5 Flash", "provider": "Google", "context_length": 1_048_576},

    {"id": "openai/gpt-5.6-sol", "label": "GPT-5.6 Sol", "provider": "OpenAI", "context_length": 1_050_000},
    {"id": "openai/gpt-5.5",     "label": "GPT-5.5",     "provider": "OpenAI", "context_length": 1_050_000},
]

_RECOMMENDED_LOOKUP = {m["id"]: m for m in RECOMMENDED_MODELS}


def fetch_all_models() -> list[dict]:
    raw_models = fetch_models()
    recommended_ids = set(_RECOMMENDED_LOOKUP)

    usable = [
        m for m in raw_models
        if "text" in m.get("architecture", {}).get("input_modalities", [])
        and "text" in m.get("architecture", {}).get("output_modalities", [])
        and m.get("id") not in recommended_ids
    ]

    return usable


def _lookup_context_length(model_id: str, all_models: list[dict] | None = None) -> int | None:
    """Look up context_length for a model. Checks OpenRouter first, falls back to static map."""
    # Try live API first — always the most accurate
    if all_models is None:
        try:
            all_models = fetch_models(timeout=LOOKUP_TIMEOUT)
        except Exception:
            all_models = None

    if all_models:
        for m in all_models:
            if m.get("id") == model_id:
                ctx_len = m.get("context_length")
                if ctx_len:
                    return ctx_len

    # Fall back to static map
    recommended = _RECOMMENDED_LOOKUP.get(model_id)
    if recommended and recommended.get("context_length"):
        return recommended["context_length"]

    return None


def refresh_context_length(model_id: str) -> int | None:
    """Re-check the size of an already-selected model.

    The size used to be stored once, when the model was picked, so a wrong or
    outdated value stuck forever. Keeps the saved value only if the model can't
    be found anywhere (e.g. offline with a model outside our list).
    """
    ctx_len = _lookup_context_length(model_id)
    if ctx_len and ctx_len != get_context_length():
        set_context_length(ctx_len)
    return ctx_len or get_context_length()


def pick_model() -> str:
    choices = []
    seen_providers = []
    grouped = {}
    for m in RECOMMENDED_MODELS:
        if m["provider"] not in grouped:
            grouped[m["provider"]] = []
            seen_providers.append(m["provider"])
        grouped[m["provider"]].append(m)

    for provider in seen_providers:
        choices.append(questionary.Separator(f"\n{provider.upper()}"))
        for m in grouped[provider]:
            choices.append(questionary.Choice(title=f"  {m['label']}", value=m["id"]))

    choices.append(questionary.Separator())
    choices.append(questionary.Choice(title="Show all models", value="SHOW ALL"))

    result = select_choice("Choose a model", choices)

    if result != "SHOW ALL":
        # Always store the result, even None: keeping the previous model's
        # limit would be wrong for this one.
        set_context_length(_lookup_context_length(result))
        return result

    # "Show all models" — fetch the full list
    raw_models = fetch_models()

    recommended_ids = set(_RECOMMENDED_LOOKUP)
    usable = [
        m for m in raw_models
        if "text" in m.get("architecture", {}).get("input_modalities", [])
        and "text" in m.get("architecture", {}).get("output_modalities", [])
        and m.get("id") not in recommended_ids
    ]

    fallback_choices = [
        questionary.Choice(title=f"{m['name']}", value=m["id"])
        for m in usable
    ]

    picked = select_choice("Choose a model:", fallback_choices)

    set_context_length(_lookup_context_length(picked, raw_models))

    return picked