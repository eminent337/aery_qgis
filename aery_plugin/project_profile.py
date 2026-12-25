"""Per-project profile: a tiny, curated, user-editable fact sheet the agent
reads every turn. Capped at 500 tokens so context never bloats.

Stored at <project_dir>/.aery/profile.json
"""
import json
import os
from typing import Optional

MAX_PROFILE_TOKENS = 500
_APPROX_CHARS_PER_TOKEN = 4
MAX_PROFILE_CHARS = MAX_PROFILE_TOKENS * _APPROX_CHARS_PER_TOKEN


def _profile_path(project_dir: str) -> str:
    d = os.path.join(project_dir, ".aery")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "profile.json")


def load_profile(project_dir: Optional[str]) -> str:
    """Return profile text (empty string if none)."""
    if not project_dir:
        return ""
    path = _profile_path(project_dir)
    if not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        text = data.get("text", "")
        return text[:MAX_PROFILE_CHARS]
    except Exception:
        return ""


def save_profile(project_dir: str, text: str) -> bool:
    """Save profile text, truncating to the token cap. Returns True on success."""
    if not project_dir:
        return False
    text = (text or "").strip()[:MAX_PROFILE_CHARS]
    path = _profile_path(project_dir)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"text": text}, f, indent=2)
        return True
    except Exception:
        return False


def clear_profile(project_dir: str) -> bool:
    path = _profile_path(project_dir) if project_dir else ""
    try:
        if path and os.path.exists(path):
            os.remove(path)
        return True
    except Exception:
        return False


def profile_exists(project_dir: Optional[str]) -> bool:
    if not project_dir:
        return False
    return os.path.exists(_profile_path(project_dir))