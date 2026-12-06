"""OpenAI configuration for owner-triggered and bounded automation commentary workflows."""

from __future__ import annotations

from dataclasses import dataclass
import os
import hashlib
import json
from pathlib import Path

DEFAULT_OPENAI_MODEL = "gpt-5.6"
DEFAULT_REASONING_EFFORT = "medium"
REASONING_EFFORTS = ("none", "low", "medium", "high", "xhigh")


def editorial_settings_path() -> Path:
    override = os.getenv("AI_MACRO_EDITORIAL_SETTINGS_PATH")
    if override:
        return Path(override).expanduser()
    checkout = str(Path(__file__).resolve().parents[1])
    key = hashlib.sha256(checkout.encode()).hexdigest()[:16]
    return Path.home() / ".config" / "ai_macro" / key / "editorial.json"


def configured_reasoning_effort() -> str:
    try:
        saved = json.loads(editorial_settings_path().read_text(encoding="utf-8"))
        effort = str(saved.get("reasoning_effort") or "").lower()
        if effort in REASONING_EFFORTS:
            return effort
    except (OSError, ValueError, AttributeError):
        pass
    # A legacy environment setting must not silently override the tested
    # Medium default. The saved Developer Tools preference is authoritative.
    return DEFAULT_REASONING_EFFORT


def save_reasoning_effort(effort: str) -> None:
    from config.deployment import developer_mode
    from helpers.atomic_io import atomic_write_json
    if not developer_mode():
        raise PermissionError("Only Developer Tools may change editorial reasoning effort.")
    if effort not in REASONING_EFFORTS:
        raise ValueError("Unsupported reasoning effort.")
    atomic_write_json({"reasoning_effort": effort}, editorial_settings_path())



def _streamlit_secret(name: str) -> str:
    try:
        import streamlit as st
        value = st.secrets.get(name, "")
    except Exception:
        return ""
    return str(value or "").strip()


@dataclass(frozen=True, slots=True)
class OpenAIConfig:
    api_key: str
    model: str = DEFAULT_OPENAI_MODEL
    reasoning_effort: str = DEFAULT_REASONING_EFFORT

    @property
    def configured(self) -> bool:
        return bool(self.api_key)


def load_openai_config() -> OpenAIConfig:
    key = str(os.getenv("OPENAI_API_KEY", "") or "").strip() or _streamlit_secret("OPENAI_API_KEY")
    model = str(os.getenv("AI_MACRO_OPENAI_MODEL", DEFAULT_OPENAI_MODEL) or DEFAULT_OPENAI_MODEL).strip()
    effort = configured_reasoning_effort()
    return OpenAIConfig(
        api_key=key,
        model=model,
        reasoning_effort=effort,
    )
