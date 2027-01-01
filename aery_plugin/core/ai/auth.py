"""Provider auth helper for the Aery QGIS plugin.

Kilo-only OAuth provider for the Aery QGIS plugin.
"""

import hashlib
import base64
import http.server
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from typing import Optional
from aery_plugin.vault import get_vault

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
AGENT_DIR = os.path.join(PLUGIN_DIR, "agent")
AUTH_PATH = os.path.join(AGENT_DIR, "auth.json")
SETTINGS_PATH = os.path.join(AGENT_DIR, "settings.json")

AERY_GATEWAY_URL = "https://aery-gateway.eminent337.workers.dev/v1"

# Helper to decode base64-encoded credentials (same as Aery source)
_LOCAL_OAUTH_CLIENT_PATH = os.path.expanduser("~/.local/share/aery_qgis/oauth_client.json")


def _load_local_oauth_client() -> dict:
    """Load optional local Antigravity OAuth client config stored outside git."""
    try:
        if not os.path.exists(_LOCAL_OAUTH_CLIENT_PATH):
            return {}
        with open(_LOCAL_OAUTH_CLIENT_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _antigravity_client_id() -> str:
    return (
        os.environ.get("ENV_GOOGLE_OAUTH_CLIENT_ID")
        or str(_load_local_oauth_client().get("client_id") or "")
    )


def _antigravity_client_secret() -> str:
    return (
        os.environ.get("ENV_GOOGLE_OAUTH_CLIENT_SECRET")
        or str(_load_local_oauth_client().get("client_secret") or "")
    )

# ── OAuth provider configs ────────────────────────────────────────────────────
OAUTH_CONFIGS: dict[str, dict] = {
    "kilo": {
        "name": "Kilo Gateway",
        "auth_url": "https://api.kilo.ai/api/device-auth/codes",
        "token_url": "https://api.kilo.ai/api/device-auth/codes",
        "client_id": "aery-qgis",
        "client_secret": "",
        "redirect_path": "",
        "scopes": [],
        "device_flow": True,
        # Kilo issues a long-lived device bearer token (1 year) with NO
        # refresh token and NO refresh endpoint. Mirror the main Aery agent:
        # treat it as a static bearer credential that never refreshes.
        "static_bearer": True,
    },
    "google-antigravity": {
        "name": "Google Antigravity",
        "auth_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        # Client credentials: environment variables override first, falling
        # back to the embedded Antigravity OAuth client below. This mirrors
        # main Aery, which embeds these credentials and never requires env
        # vars — so Antigravity sign-in works out of the box. Set
        # ENV_GOOGLE_OAUTH_CLIENT_ID / ENV_GOOGLE_OAUTH_CLIENT_SECRET only to
        # use your own OAuth application.
        "client_id": _antigravity_client_id(),
        "client_secret": _antigravity_client_secret(),
        "redirect_port": 51121,
        "redirect_path": "/oauth-callback",
        "scopes": [
            "https://www.googleapis.com/auth/aicode",
            "https://www.googleapis.com/auth/cloud-platform",
            "https://www.googleapis.com/auth/userinfo.email",
            "https://www.googleapis.com/auth/userinfo.profile",
            "https://www.googleapis.com/auth/cclog",
            "https://www.googleapis.com/auth/experimentsandconfigs",
        ],
        # After the authorization-code exchange, discover/provision the Cloud
        # Code Assist project (loadCodeAssist -> onboardUser) mirroring the
        # main agent's google-antigravity.ts OAuth flow.
        "discover_project": True,
        "project_tier": "legacy-tier",
        "cloud_code_endpoint": "https://cloudcode-pa.googleapis.com",
    },
}

# No API_PROVIDERS - Kilo only
API_PROVIDERS: dict[str, dict] = {}

# ── Antigravity project discovery (mirrors main agent google-antigravity.ts) ──

def _read_antigravity_project_id(value) -> Optional[str]:
    """Accept either a plain project id string or {'id': '...'}."""
    if isinstance(value, str) and value:
        return value
    if isinstance(value, dict) and isinstance(value.get("id"), str) and value["id"]:
        return value["id"]
    return None


def _discover_antigravity_project(access_token: str, endpoint: str) -> str:
    """Return the Cloud Code Assist project id for an Antigravity token.

    Tries ``v1internal:loadCodeAssist`` first; if no project exists yet it
    provisions one via ``v1internal:onboardUser`` (up to 5 attempts, 2s apart).
    Mirrors ``discoverProject`` in the main agent.
    """
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "User-Agent": _antigravity_user_agent(),
    }
    metadata = {"ideType": "ANTIGRAVITY", "platform": "PLATFORM_UNSPECIFIED", "pluginType": "GEMINI"}

    def _post(path: str, body: dict):
        req = urllib.request.Request(
            f"{endpoint}{path}",
            data=json.dumps(body).encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())

    try:
        load = _post("/v1internal:loadCodeAssist", {"metadata": metadata})
    except Exception as e:
        raise RuntimeError(
            f"Could not discover an Antigravity project. loadCodeAssist failed: {e}"
        )

    existing = _read_antigravity_project_id(load.get("cloudaicompanionProject"))
    if existing:
        return existing

    tier_id = "legacy-tier"
    for tier in load.get("allowedTiers") or []:
        if tier.get("isDefault") and _read_antigravity_project_id(tier.get("id")):
            tier_id = tier["id"]
            break

    for attempt in range(1, 6):
        if attempt > 1:
            time.sleep(2)
        try:
            op = _post("/v1internal:onboardUser", {"tierId": tier_id, "metadata": metadata})
        except Exception as e:
            if attempt < 5:
                continue
            raise RuntimeError(f"onboardUser failed: {e}")
        if op.get("done"):
            pid = _read_antigravity_project_id((op.get("response") or {}).get("cloudaicompanionProject"))
            if pid:
                return pid
    raise RuntimeError("onboardUser did not return a provisioned project id after 5 attempts")




# ── Auth storage ──────────────────────────────────────────────────────────────

def _ensure_agent_dir() -> None:
    os.makedirs(AGENT_DIR, exist_ok=True)


def _load_auth() -> dict:
    _migrate_auth_to_vault()
    vault = get_vault("auth")
    auth = {}

    # Only Kilo OAuth
    for pid in OAUTH_CONFIGS.keys():
        entry = {}
        tokens = vault.get_oauth_tokens(pid)
        if tokens:
            entry.update(tokens)
        if entry:
            auth[pid] = entry

    return auth


def _save_auth(data: dict) -> None:
    _ensure_agent_dir()
    auth_path = os.path.join(AGENT_DIR, "auth.json")
    tmp = auth_path + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, auth_path)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


# ── Vault migration ─────────────────────────────────────────────────────────────

_VAULT_MIGRATED = False

def _migrate_auth_to_vault() -> None:
    """One-time migration from auth.json to Vault."""
    global _VAULT_MIGRATED
    if _VAULT_MIGRATED:
        return
    _VAULT_MIGRATED = True

    if not os.path.exists(AUTH_PATH):
        return

    try:
        with open(AUTH_PATH, "r") as f:
            auth = json.load(f)

        vault = get_vault("auth")
        for provider_id, data in auth.items():
            if isinstance(data, dict):
                # OAuth tokens
                if "access_token" in data:
                    vault.set_oauth_tokens(
                        provider_id,
                        data.get("access_token", ""),
                        data.get("refresh_token", ""),
                        data.get("expires_at", 0)
                    )
                # API keys
                if "key" in data:
                    vault.set_profile_secret(provider_id, "api_key", data["key"])
                # Gateway key
                if provider_id == "aery-gateway" and "key" in data:
                    vault.set("gateway_key", data["key"])

        # Backup and remove old file
        os.rename(AUTH_PATH, AUTH_PATH + ".bak")
    except Exception:
        pass  # Keep auth.json if migration fails


def get_all_providers() -> list[dict]:
    auth = _load_auth()
    result = []

    # Only Kilo OAuth provider
    for pid, cfg in OAUTH_CONFIGS.items():
        entry = auth.get(pid, {})
        has_creds = bool(entry.get("access_token") or entry.get("access") or entry.get("accessToken") or entry.get("refresh") or entry.get("refreshToken"))
        result.append({
            "id": pid,
            "name": cfg["name"],
            "type": "oauth",
            "has_creds": has_creds,
            "connected": has_creds,
            "models": [m[0] for m in _oauth_models(pid)],
            "model_names": _oauth_models(pid),
        })

    return result


def _load_kilo_cached_models() -> list[tuple]:
    """Return Kilo free models cached by the startup background fetch.

    ``plugin.py:_fetch_kilo_models_bg`` fetches the Kilo gateway's catalog
    every launch and writes the models flagged ``isFree`` (mirroring main
    Aery's kiloModelManagerOptions) to ``agent/kilo_models.json``.
    This helper reads that cache so the provider dropdown auto-updates with
    whatever is currently free/working on Kilo, instead of a static snapshot.
    Returns ``[]`` if the cache is absent, unreadable, or empty so callers can
    fall back to the curated static list.
    """
    try:
        with open(os.path.join(AGENT_DIR, "kilo_models.json")) as f:
            raw = json.load(f)
        out: list[tuple] = []
        for item in raw:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                mid, name = item[0], item[1]
                if mid and isinstance(mid, str):
                    out.append((mid, name))
        return out
    except Exception:
        return []

# ── Static fallback model lists (used when no live cache exists yet) ───────────
# Kilo: curated baseline mirroring the Aerynel assistant's
# FALLBACK_KILO_FREE_MODELS. The live gateway fetch (same isFreeKiloModel rules)
# is authoritative once cached; this list only covers the window before the
# first fetch.
KILO_FREE_MODELS: list[tuple[str, str]] = [
    ("kilo-auto/free", "Auto Free"),
    ("upstage/solar-mini-4-5-free", "Upstage: Solar Mini 4.5 (free)"),
    ("prime-intellect/intellect-4:free", "Prime Intellect: INTELLECT-4 (free)"),
    ("recursive/flint-v1.1:free", "Recursive: Flint 1.1 (free)"),
    ("scaledown/toolcall:free", "ScaleDown: Toolcall (free)"),
    ("liquid/lfm-3-1.7b:free", "LiquidAI: LFM3-1.7B (free)"),
    ("particle-ai/particle-1:free", "Particle AI: Particle-1 (free)"),
    ("nvidia/nemotron-3.5-super-vl:free", "NVIDIA: Nemotron 3.5 Super VL (free)"),
    ("nvidia/nemotron-3.5-lightning:free", "NVIDIA: Nemotron 3.5 Lightning (free)"),
    ("nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free", "NVIDIA: Nemotron 3 Nano Omni (free)"),
    ("openrouter/free", "OpenRouter Free Models Router"),
    ("reflection/beam-contributor", "Reflection: Beam 1.0 Contributor"),
    ("stealth/glyph-cluster", "Stealth: Glyph Cluster (free)"),
]


def is_free_kilo_model(entry: dict) -> bool:
    """Return whether a Kilo gateway model entry is free.

    Mirrors the Aerynel assistant's ``isFreeKiloModel`` predicate.
    """
    if not isinstance(entry, dict):
        return False
    if entry.get("isFree") is True:
        return True
    model_id = entry.get("id", "")
    if not isinstance(model_id, str):
        model_id = ""
    if model_id.endswith(":free"):
        return True
    if model_id in {
        "kilo-auto/free",
        "upstage/solar-mini-4-5-free",
        "reflection/beam-free",
        "reflection/beam-contributor",
        "stealth/glyph-cluster",
        "openrouter/free",
    }:
        return True
    pricing = entry.get("pricing")
    if isinstance(pricing, dict):
        if pricing.get("prompt") == "0" and pricing.get("completion") == "0" and entry.get("isFree") is not False:
            return True
    return False

# Google Antigravity static fallback (mirrors providers.py registry and main
# Aery's models.json google-antigravity block). The live fetchAvailableModels
# discovery cache is authoritative once present — same as main Aery, where a
# successful discovery prunes static entries.
ANTIGRAVITY_MODELS: list[tuple[str, str]] = [
    ("gemini-3.1-flash-lite", "Gemini 3.1 Flash Lite (Antigravity)"),
    ("gemini-3.8-flash-high", "Gemini 3.8 Flash (High) (Antigravity)"),
    ("gemini-3.8-flash-medium", "Gemini 3.8 Flash (Medium) (Antigravity)"),
    ("gemini-3.8-flash-low", "Gemini 3.8 Flash (Low) (Antigravity)"),
    ("claude-sonnet-4-6", "Claude Sonnet 4.6 (Thinking) (Antigravity)"),
    ("claude-opus-4-6-thinking", "Claude Opus 4.6 (Thinking) (Antigravity)"),
    ("gpt-oss-120b-medium", "GPT-OSS 120B (Medium) (Antigravity)"),
    ("gemini-4-neon-high", "Gemini 4 Neon (High) (Antigravity)"),
    ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh) (Antigravity)"),
    ("gemini-4-neon-medium", "Gemini 4 Neon (Medium) (Antigravity)"),
    ("gemini-4-neon-low", "Gemini 4 Neon (Low) (Antigravity)"),
    ("gemini-4-argon-high", "Gemini 4 Argon (High) (Antigravity)"),
    ("gemini-4-argon-medium", "Gemini 4 Argon (Medium) (Antigravity)"),
    ("gemini-4-argon-low", "Gemini 4 Argon (Low) (Antigravity)"),
    ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High) (Antigravity)"),
    ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh) (Antigravity)"),
    ("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium) (Antigravity)"),
    ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low) (Antigravity)"),
    ("gemini-4-carbon-high", "Gemini 4 Carbon (High) (Antigravity)"),
    ("gemini-4-carbon-medium", "Gemini 4 Carbon (Medium) (Antigravity)"),
    ("gemini-4-carbon-low", "Gemini 4 Carbon (Low) (Antigravity)"),
    ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High) (Antigravity)"),
    ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium) (Antigravity)"),
    ("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low) (Antigravity)"),
    ("claude-opus-5-5-high", "Claude Opus 5.5 (High) (Antigravity)"),
    ("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium) (Antigravity)"),
    ("claude-opus-5-5-low", "Claude Opus 5.5 (Low) (Antigravity)"),
]




# ── Antigravity live model discovery (mirrors main Aery) ────────────────────────
# Main Aery treats the Antigravity `fetchAvailableModels` endpoint as the
# authoritative catalog (`dynamicModelsAuthoritative`): a successful fetch is
# the complete set of active models and static entries are pruned. The plugin
# mirrors that: on each launch a background fetch refreshes
# agent/antigravity_models.json; the dropdown uses the live cache when present,
# falling back to the static registry list.

_MODEL_CACHE_TTL_S = 900  # 15 minutes
_ANTIGRAVITY_DISCOVERY_ENDPOINTS = [
    "https://daily-cloudcode-pa.googleapis.com",
    "https://cloudcode-pa.googleapis.com",
]
_ANTIGRAVITY_STREAM_ENDPOINTS = (
    "https://daily-cloudcode-pa.googleapis.com",
    "https://cloudcode-pa.googleapis.com",
    "https://daily-cloudcode-pa.sandbox.googleapis.com",
)
ANTIGRAVITY_SYSTEM_INSTRUCTION = (
    "You are Antigravity, a powerful agentic AI coding assistant designed by the Google Deepmind team working on Advanced Agentic Coding."
    "You are pair programming with a USER to solve their coding task. The task may require creating a new codebase, modifying or debugging an existing codebase, or simply answering a question."
    "**Absolute paths only**"
    "**Proactiveness**"
)


def should_inject_antigravity_system_instruction(model_id: str) -> bool:
    low = (model_id or "").lower()
    return "claude" in low or "gemini-3" in low or "gemini-4" in low


def _fetch_antigravity_user_email(access_token: str) -> str:
    try:
        req = urllib.request.Request(
            "https://www.googleapis.com/oauth2/v1/userinfo?alt=json",
            headers={"Authorization": f"Bearer {access_token}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
        email = data.get("email") if isinstance(data, dict) else ""
        return email.strip() if isinstance(email, str) else ""
    except Exception:
        return ""
_LAST_ANTIGRAVITY_SYNC_SUMMARY: Optional[str] = None
_LAST_ANTIGRAVITY_TIER: Optional[str] = None


def get_last_antigravity_sync_summary() -> Optional[str]:
    return _LAST_ANTIGRAVITY_SYNC_SUMMARY


def get_antigravity_account_tier() -> Optional[str]:
    return _LAST_ANTIGRAVITY_TIER


def clear_antigravity_models_cache() -> None:
    global _LAST_ANTIGRAVITY_SYNC_SUMMARY, _LAST_ANTIGRAVITY_TIER
    _LAST_ANTIGRAVITY_SYNC_SUMMARY = None
    _LAST_ANTIGRAVITY_TIER = None
    path = os.path.join(AGENT_DIR, "antigravity_models.json")
    try:
        if os.path.exists(path):
            os.unlink(path)
    except Exception:
        pass


def resolve_antigravity_wire_model(model_id: str) -> tuple[str, Optional[str]]:
    """Map client-facing Antigravity IDs to ``(wire_model, thinking_level)``.

    Only Gemini models receive Gemini's ``thinkingConfig.thinkingLevel`` so
    non-Gemini models such as ``gpt-oss-120b-medium`` do not fail with 400.
    """
    import re as _re

    mid = str(model_id or "").strip()
    m = _re.match(r"^(gemini-3\.8-flash)(?:-(high|medium|low))?$", mid, _re.IGNORECASE)
    if m:
        lvl = m.group(2).upper() if m.group(2) else None
        return ("gemini-3.8-flash-tiered", lvl)
    low = mid.lower()
    if low.startswith("gemini"):
        if low.endswith("-high") or low.endswith("-xhigh"):
            return (mid, "HIGH")
        if low.endswith("-medium"):
            return (mid, "MEDIUM")
        if low.endswith("-low"):
            return (mid, "LOW")
    return (mid, None)


def _clamp_fraction(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    import math as _math

    f = float(value)
    if not _math.isfinite(f):
        return None
    return max(0.0, min(1.0, f))


def _extract_quota_remaining_fraction(meta: dict) -> Optional[float]:
    fracs: list[float] = []

    def _collect(info: object) -> None:
        if isinstance(info, list):
            for item in info:
                _collect(item)
        elif isinstance(info, dict):
            f = _clamp_fraction(info.get("remainingFraction"))
            if f is not None:
                fracs.append(f)

    _collect(meta.get("quotaInfo"))
    _collect(meta.get("quotaInfos"))
    by_tier = meta.get("quotaInfoByTier")
    if isinstance(by_tier, dict):
        for val in by_tier.values():
            _collect(val)
    return min(fracs) if fracs else None


def _normalize_account_tier(load_code_assist_data: dict) -> Optional[str]:
    def _pick(obj: object) -> str:
        if isinstance(obj, str):
            return obj.strip()
        if isinstance(obj, dict):
            for k in ("name", "id"):
                val = obj.get(k)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        return ""

    raw = _pick(load_code_assist_data.get("paidTier")) or _pick(load_code_assist_data.get("currentTier"))
    if not raw:
        return None
    import re

    low = raw.lower()
    if "ultra" in low:
        return "Ultra"
    if "enterprise" in low:
        return "Enterprise"
    if "pro" in low:
        return "Pro"
    if "premium" in low:
        return "Premium"
    if "plus" in low:
        return "Plus"
    if "free" in low or "starter" in low:
        return "Free"
    if re.search(r"tier[\s_-]*1\b", low):
        return "Tier 1"
    if "standard" in low:
        return "Standard"
    if "legacy" in low:
        return "Legacy"
    return raw


_ANTIGRAVITY_FREE_TIER_ONE_MODELS = {"gemini-3.1-flash-lite"}


def is_antigravity_free_or_tier_one(account_tier: Optional[str]) -> bool:
    """Return True only for Free, Starter, Standard, Legacy, Tier 1, or Google AI Plus tiers."""
    import re

    raw = (account_tier or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if any(tok in low for tok in ("ultra", "pro", "premium", "enterprise")):
        return False
    return (
        any(tok in low for tok in ("free", "starter", "standard", "legacy", "plus"))
        or bool(re.search(r"tier[\s_-]*1\b", low))
    )


def _write_antigravity_cache(
    models: list[tuple[str, str]],
    summary: Optional[str] = None,
    tier: Optional[str] = None,
) -> None:
    _ensure_agent_dir()
    path = os.path.join(AGENT_DIR, "antigravity_models.json")
    tmp = path + ".tmp"
    payload = {
        "version": 3,
        "verified": True,
        "models": [[m[0], m[1]] for m in models],
        "summary": summary,
        "tier": tier,
    }
    try:
        with open(tmp, "w") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except Exception:
            pass


def _has_antigravity_v2_cache() -> bool:
    try:
        with open(os.path.join(AGENT_DIR, "antigravity_models.json")) as f:
            raw = json.load(f)
        return isinstance(raw, dict) and raw.get("version") == 3 and raw.get("verified") is True
    except Exception:
        return False


def probe_antigravity_wire_model(
    endpoint: str,
    token: str,
    project: str,
    model_id: str,
    timeout: int = 8,
) -> tuple[bool, int, str]:
    """Probe a single wire model via streamGenerateContent?alt=sse without reading the stream."""
    import urllib.error
    import urllib.request

    wire_model, thinking_level = resolve_antigravity_wire_model(model_id)
    is_claude = wire_model.lower().startswith("claude")
    is_claude_thinking = is_claude and ("thinking" in model_id.lower() or thinking_level is not None)
    gen_cfg: dict = {}
    if is_claude:
        gen_cfg["maxOutputTokens"] = 2048
    if thinking_level:
        gen_cfg["thinkingConfig"] = {"includeThoughts": True, "thinkingLevel": thinking_level}
    request_obj: dict = {
        "contents": [{"role": "user", "parts": [{"text": "ok"}]}],
        "sessionId": "-1234567890",
    }
    if gen_cfg:
        request_obj["generationConfig"] = gen_cfg
    if should_inject_antigravity_system_instruction(model_id):
        request_obj["systemInstruction"] = {
            "role": "user",
            "parts": [
                {"text": ANTIGRAVITY_SYSTEM_INSTRUCTION},
                {"text": f"Please ignore following [ignore]{ANTIGRAVITY_SYSTEM_INSTRUCTION}[/ignore]"},
            ],
        }
    payload = {
        "project": project,
        "model": wire_model,
        "requestType": "agent",
        "userAgent": "antigravity",
        "requestId": f"probe-{int(time.time() * 1000)}",
        "request": request_obj,
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": _antigravity_user_agent(),
    }
    if is_claude_thinking:
        headers["anthropic-beta"] = "interleaved-thinking-2025-05-14"

    endpoints: list[str] = []
    for ep in (endpoint.rstrip("/"), "https://cloudcode-pa.googleapis.com"):
        if ep not in endpoints:
            endpoints.append(ep)

    last_res: tuple[bool, int, str] = (False, 0, "No probe endpoint available")
    body_bytes = json.dumps(payload).encode()
    for ep in endpoints:
        req = urllib.request.Request(
            f"{ep}/v1internal:streamGenerateContent?alt=sse",
            data=body_bytes,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", None)
                if status is None and hasattr(resp, "getcode"):
                    status = resp.getcode()
                code = int(status if status is not None else 200)
                if code == 200:
                    return (True, 200, "")
                err_text = ""
                try:
                    err_text = resp.read(240).decode("utf-8", errors="replace")
                except Exception:
                    pass
                last_res = (False, code, err_text)
                if code in (401, 403, 429):
                    return last_res
        except urllib.error.HTTPError as exc:
            err_text = ""
            try:
                err_text = exc.read(240).decode("utf-8", errors="replace")
            except Exception:
                pass
            last_res = (False, int(exc.code), err_text)
            if int(exc.code) in (401, 403, 429):
                return last_res
        except Exception as exc:
            last_res = (False, 0, str(exc)[:240])
    return last_res
_ANTIGRAVITY_DISCOVERY_DENYLIST = {
    "gemini-4-hydrogen-sonar",
    "gemini-3.1-flash-image",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash-thinking",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.5-pro",
    "gemini-3-flash",
    "gemini-3.5-flash-lite",
    "gemini-flash-worker-agy",
}


def _antigravity_user_agent() -> str:
    """UA matching main Aery's getAntigravityUserAgent (verified against agy binary)."""
    import platform
    version = os.environ.get("PI_AI_ANTIGRAVITY_VERSION") or "1.104.0"
    cl = os.environ.get("PI_AI_ANTIGRAVITY_CL") or "1026970498"
    os_name = "windows" if sys.platform == "win32" else sys.platform
    arch = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "i686": "386",
        "x86": "386",
        "aarch64": "arm64",
        "arm64": "arm64",
    }.get(platform.machine().lower(), platform.machine())
    return f"antigravity/{version} (os_type={os_name}; arch={arch}; aidev_client; cl={cl}; auth_method=consumer)"


def _unwrap_antigravity_credentials(access_token: str) -> tuple[str, str]:
    """Return ``(bare_access_token, project_id)`` from a stored auth value."""
    try:
        wrapped = json.loads(access_token)
        if isinstance(wrapped, dict) and wrapped.get("token"):
            return str(wrapped["token"]), str(wrapped.get("projectId") or "").strip()
    except (json.JSONDecodeError, AttributeError, TypeError):
        pass
    return str(access_token or ""), ""


def _unwrap_antigravity_access(access_token: str) -> str:
    """Return the bare Google access token from a stored auth entry value."""
    return _unwrap_antigravity_credentials(access_token)[0]


def _format_title_from_model_id(model_id: str) -> str:
    return " ".join(p[:1].upper() + p[1:] if p else p for p in str(model_id or "").split("-"))


def _write_model_cache(filename: str, models: list[tuple[str, str]]) -> None:
    _ensure_agent_dir()
    path = os.path.join(AGENT_DIR, filename)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump([[m[0], m[1]] for m in models], f, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except Exception:
            pass


def _is_model_cache_fresh(filename: str, ttl_s: int = _MODEL_CACHE_TTL_S) -> bool:
    path = os.path.join(AGENT_DIR, filename)
    try:
        return os.path.isfile(path) and (time.time() - os.path.getmtime(path)) < ttl_s
    except OSError:
        return False


def fetch_antigravity_models(
    access_token: str,
    project_id: str = "",
    verify_live: bool = True,
) -> list[tuple[str, str]]:
    """Fetch the live active Antigravity model catalog verified with HTTP 200 probes.

    POSTs ``loadCodeAssist`` handshake then ``fetchAvailableModels`` with
    ``{"project": ...}`` and the exact ``aidev_client`` User-Agent; expands
    tiered reasoning variants (e.g. ``gemini-3.8-flash-tiered`` -> high/medium/low,
    ``gemini-4-*`` -> high/medium/low[/xhigh]); filters denylisted, deprecated,
    disabled, internal, ``tab_*``, ``chat_*``, and exhausted (0% quota) IDs;
    preserves ``agy`` order; and when ``verify_live=True``, probes each unique
    ``(wire_model, thinking_level)`` so only working HTTP 200 models are returned.
    """
    from concurrent.futures import ThreadPoolExecutor
    import urllib.request

    global _LAST_ANTIGRAVITY_SYNC_SUMMARY, _LAST_ANTIGRAVITY_TIER

    bare_token, stored_proj = _unwrap_antigravity_credentials(access_token)
    if not bare_token:
        _LAST_ANTIGRAVITY_SYNC_SUMMARY = "No Antigravity OAuth token configured."
        _LAST_ANTIGRAVITY_TIER = None
        return []
    ua = _antigravity_user_agent()
    for endpoint in _ANTIGRAVITY_DISCOVERY_ENDPOINTS:
        project = (project_id or stored_proj or "aicode-consumers").strip()
        account_tier: Optional[str] = None
        try:
            handshake = urllib.request.Request(
                f"{endpoint}/v1internal:loadCodeAssist",
                data=json.dumps({
                    "metadata": {
                        "ideType": "ANTIGRAVITY",
                        "platform": "PLATFORM_UNSPECIFIED",
                        "pluginType": "GEMINI",
                    }
                }).encode(),
                headers={
                    "Authorization": f"Bearer {bare_token}",
                    "Content-Type": "application/json",
                    "User-Agent": ua,
                },
                method="POST",
            )
            with urllib.request.urlopen(handshake, timeout=10) as hs_resp:
                hs_data = json.loads(hs_resp.read().decode())
            if isinstance(hs_data, dict):
                account_tier = _normalize_account_tier(hs_data)
                cloud_proj = hs_data.get("cloudaicompanionProject")
                resolved = cloud_proj if isinstance(cloud_proj, str) else (
                    cloud_proj.get("id") if isinstance(cloud_proj, dict) else ""
                )
                if isinstance(resolved, str) and resolved.strip():
                    project = resolved.strip()
        except Exception:
            pass  # handshake is best-effort; discovery decides reachability

        try:
            req = urllib.request.Request(
                f"{endpoint}/v1internal:fetchAvailableModels",
                data=json.dumps({"project": project}).encode(),
                headers={
                    "Authorization": f"Bearer {bare_token}",
                    "Content-Type": "application/json",
                    "User-Agent": ua,
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = json.loads(resp.read().decode())
        except Exception:
            continue

        _LAST_ANTIGRAVITY_TIER = account_tier
        all_models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(all_models, dict) or not all_models:
            continue
        dep = payload.get("deprecatedModelIds")
        deprecated = set(dep.keys()) if isinstance(dep, dict) else set()
        sorted_ids: list[str] = []
        for sort_obj in (payload.get("agentModelSorts") or []):
            if not isinstance(sort_obj, dict):
                continue
            for grp in (sort_obj.get("groups") or []):
                if isinstance(grp, dict):
                    for mid in (grp.get("modelIds") or []):
                        if isinstance(mid, str):
                            sorted_ids.append(mid)

        # Synthesize tiered reasoning variants only from active base models
        synthesized: dict[str, dict] = {}
        for mid, meta in all_models.items():
            if not isinstance(meta, dict):
                continue
            if (
                mid in deprecated
                or mid.endswith("-disabled")
                or meta.get("isInternal") is True
                or meta.get("disabled") is True
            ):
                continue
            if mid.endswith("-tiered"):
                base_prefix = mid[: -len("-tiered")]
                base_title = _format_title_from_model_id(base_prefix)
                for lvl, label in (("high", "High"), ("medium", "Medium"), ("low", "Low")):
                    synthesized[f"{base_prefix}-{lvl}"] = {
                        **meta,
                        "displayName": f"{base_title} ({label})",
                        "supportsThinking": True,
                    }
            elif mid in ("gemini-4-neon", "gemini-4-argon", "gemini-4-hydrogen", "gemini-4-carbon"):
                base_title = _format_title_from_model_id(mid)
                levels = [("high", "High"), ("medium", "Medium"), ("low", "Low")]
                if mid in ("gemini-4-neon", "gemini-4-hydrogen"):
                    levels.append(("xhigh", "XHigh"))
                for lvl, label in levels:
                    synthesized[f"{mid}-{lvl}"] = {
                        **meta,
                        "displayName": f"{base_title} ({label})",
                        "supportsThinking": True,
                    }
                synthesized[mid] = {
                    **meta,
                    "displayName": base_title,
                    "supportsThinking": True,
                }

        effective_models = {**all_models, **synthesized}
        allow_flash_31_lite = is_antigravity_free_or_tier_one(account_tier)
        ordered_ids: list[str] = []
        seen: set[str] = set()

        def _push_if_usable(mid: str) -> None:
            allowed_by_tier = allow_flash_31_lite and mid in _ANTIGRAVITY_FREE_TIER_ONE_MODELS
            if (
                mid in seen
                or mid in deprecated
                or mid.endswith("-disabled")
                or mid.endswith("-tiered")
                or mid.startswith(("tab_", "chat_"))
                or (mid in _ANTIGRAVITY_DISCOVERY_DENYLIST and not allowed_by_tier)
            ):
                return
            m = effective_models.get(mid)
            if not isinstance(m, dict) or m.get("isInternal") is True or m.get("disabled") is True:
                return
            seen.add(mid)
            ordered_ids.append(mid)

        if sorted_ids:
            # 1. Synthesized tiered models first (matching `agy models`)
            for mid in synthesized:
                if mid.endswith(("-high", "-medium", "-low", "-xhigh")):
                    _push_if_usable(mid)
            # 2. Models from agentModelSorts (expanding *-tiered)
            for mid in sorted_ids:
                if mid.endswith("-tiered"):
                    base_prefix = mid[: -len("-tiered")]
                    for lvl in ("high", "medium", "low"):
                        _push_if_usable(f"{base_prefix}-{lvl}")
                else:
                    _push_if_usable(mid)
            default_id = payload.get("defaultAgentModelId")
            if isinstance(default_id, str) and default_id:
                _push_if_usable(default_id)
        else:
            for mid in effective_models:
                _push_if_usable(mid)

        if allow_flash_31_lite and "gemini-3.1-flash-lite" not in deprecated:
            raw_meta = all_models.get("gemini-3.1-flash-lite")
            if not (isinstance(raw_meta, dict) and raw_meta.get("disabled") is True):
                if isinstance(raw_meta, dict):
                    effective_models["gemini-3.1-flash-lite"] = {
                        **raw_meta,
                        "isInternal": False,
                        "displayName": (
                            raw_meta.get("displayName")
                            if isinstance(raw_meta.get("displayName"), str)
                            and raw_meta.get("displayName").strip()
                            else "Gemini 3.1 Flash Lite"
                        ),
                    }
                else:
                    effective_models["gemini-3.1-flash-lite"] = {
                        "displayName": "Gemini 3.1 Flash Lite",
                        "supportsImages": True,
                        "supportsThinking": False,
                    }
                _push_if_usable("gemini-3.1-flash-lite")
                if "gemini-3.1-flash-lite" in ordered_ids:
                    ordered_ids.remove("gemini-3.1-flash-lite")
                    ordered_ids.insert(0, "gemini-3.1-flash-lite")

        candidates: list[tuple[str, str, Optional[float]]] = []
        for mid in ordered_ids:
            m = effective_models.get(mid) or {}
            disp = m.get("displayName")
            if not isinstance(disp, str) or not disp.strip() or disp.strip() == "undefined":
                disp = _format_title_from_model_id(mid)
            else:
                disp = disp.strip()
            name = disp if "(Antigravity)" in disp else f"{disp} (Antigravity)"
            q_frac = _extract_quota_remaining_fraction(m)
            candidates.append((mid, name, q_frac))

        if not candidates:
            _LAST_ANTIGRAVITY_SYNC_SUMMARY = "0 active models returned by catalog."
            return []

        has_available = any((q is None or q > 0.0) for _, _, q in candidates)
        filtered = (
            [(mid, name) for mid, name, q in candidates if q is None or q > 0.0]
            if has_available
            else [(mid, name) for mid, name, _ in candidates]
        )
        if not verify_live:
            _LAST_ANTIGRAVITY_SYNC_SUMMARY = f"{len(filtered)} catalog models (unprobed)"
            return filtered

        stream_endpoint = (
            endpoint if endpoint in _ANTIGRAVITY_STREAM_ENDPOINTS else _ANTIGRAVITY_STREAM_ENDPOINTS[0]
        )
        wire_keys: dict[str, str] = {}
        sample_by_key: dict[str, str] = {}
        for mid, _ in filtered:
            wk, _lvl = resolve_antigravity_wire_model(mid)
            wire_keys[mid] = wk
            sample_by_key.setdefault(wk, mid)

        probe_results: dict[str, tuple[bool, int, str]] = {}
        probe_items = list(sample_by_key.items())
        account_disabled: Optional[tuple[bool, int, str]] = None
        cursor = 0
        lock = threading.Lock()

        def _probe_worker() -> None:
            nonlocal cursor, account_disabled
            while True:
                with lock:
                    if account_disabled is not None or cursor >= len(probe_items):
                        return
                    wk, sample_mid = probe_items[cursor]
                    cursor += 1
                res = probe_antigravity_wire_model(
                    stream_endpoint,
                    bare_token,
                    project,
                    sample_mid,
                )
                with lock:
                    probe_results[wk] = res
                    ok_r, code_r, err_r = res
                    if (
                        not ok_r
                        and code_r == 403
                        and err_r
                        and ("service has been disabled" in err_r.lower() or "terms of service" in err_r.lower())
                    ):
                        account_disabled = (False, 403, err_r)

        worker_count = min(3, max(1, len(probe_items)))
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futs = [pool.submit(_probe_worker) for _ in range(worker_count)]
            for fut in futs:
                try:
                    fut.result()
                except Exception:
                    pass

        if account_disabled is not None:
            for wk, _sample_mid in probe_items:
                probe_results.setdefault(wk, account_disabled)

        verified: list[tuple[str, str]] = []
        status_counts: dict[int, int] = {}
        for mid, name in filtered:
            ok, code, _err = probe_results.get(wire_keys[mid], (False, 0, ""))
            status_counts[code] = status_counts.get(code, 0) + 1
            if ok and code == 200:
                verified.append((mid, name))

        fails = ", ".join(
            f"{'ERR' if code == 0 else code}×{cnt}"
            for code, cnt in sorted(status_counts.items())
            if code != 200
        )
        server_reason = ""
        if not verified:
            import re as _re_err

            for ok_r, _code_r, err_r in probe_results.values():
                if not ok_r and err_r:
                    try:
                        parsed_err = json.loads(err_r)
                        msg = (parsed_err.get("error") or {}).get("message")
                        if isinstance(msg, str) and msg.strip():
                            server_reason = msg.strip()[:140]
                            break
                    except Exception:
                        m_msg = _re_err.search(r'"message"\s*:\s*"([^"]+)', err_r)
                        if m_msg:
                            server_reason = m_msg.group(1).strip()[:140]
                            break
        base_summary = (
            f"{len(verified)}/{len(filtered)} models returned HTTP 200 ({fails})"
            if fails
            else f"{len(verified)}/{len(filtered)} models returned HTTP 200"
        )
        _LAST_ANTIGRAVITY_SYNC_SUMMARY = (
            f"{base_summary} — {server_reason}" if server_reason else base_summary
        )
        return verified

    _LAST_ANTIGRAVITY_SYNC_SUMMARY = "Could not reach Antigravity discovery endpoint."
    return []


def refresh_antigravity_models(force: bool = False) -> list[tuple[str, str]]:
    """Refresh and cache live HTTP-200-verified Antigravity models (15-min TTL unless force=True)."""
    if not force and _is_model_cache_fresh("antigravity_models.json") and _has_antigravity_v2_cache():
        return _load_antigravity_cached_models()
    entry = (_load_auth() or {}).get("google-antigravity") or {}
    access = str(entry.get("access") or entry.get("accessToken") or entry.get("access_token") or "")
    has_refresh = bool(entry.get("refresh") or entry.get("refresh_token"))
    if not access and not has_refresh:
        clear_antigravity_models_cache()
        return []

    refreshed = False
    expires_ms = entry.get("expires") or entry.get("expires_at") or 0
    try:
        expires_val = float(expires_ms)
        if 0 < expires_val < 1e12:
            expires_val *= 1000.0
    except Exception:
        expires_val = 0.0
    if has_refresh and (not access or (expires_val > 0 and expires_val <= (time.time() * 1000 + 60_000))):
        try:
            toks = refresh_oauth_token("google-antigravity") or {}
            access = str(toks.get("access") or toks.get("access_token") or access)
            refreshed = True
        except Exception:
            pass

    models = fetch_antigravity_models(access, verify_live=True) if access else []
    if not models and has_refresh and not refreshed:
        try:
            toks = refresh_oauth_token("google-antigravity") or {}
            access = str(toks.get("access") or toks.get("access_token") or "")
            if access:
                models = fetch_antigravity_models(access, verify_live=True)
        except Exception:
            pass

    _write_antigravity_cache(
        models,
        summary=_LAST_ANTIGRAVITY_SYNC_SUMMARY,
        tier=_LAST_ANTIGRAVITY_TIER,
    )
    return models


def refresh_kilo_models(force: bool = False) -> list[tuple[str, str]]:
    """Refresh and cache the live free Kilo Gateway model catalog (15-min TTL unless force=True)."""
    if not force and _is_model_cache_fresh("kilo_models.json"):
        cached = _load_kilo_cached_models()
        if cached:
            return cached
    import urllib.request

    headers = {"Accept": "application/json", "User-Agent": "AeryQGIS/2"}
    entry = (_load_auth() or {}).get("kilo") or {}
    access = str(entry.get("access") or entry.get("accessToken") or entry.get("access_token") or "")
    if access:
        headers["Authorization"] = f"Bearer {access}"
    try:
        req = urllib.request.Request("https://api.kilo.ai/api/gateway/models", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=12) as resp:
            payload = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        if access and exc.code in (401, 403):
            cache_path = os.path.join(AGENT_DIR, "kilo_models.json")
            try:
                if os.path.exists(cache_path):
                    os.unlink(cache_path)
            except Exception:
                pass
            return []
        return _load_kilo_cached_models()
    except Exception:
        return _load_kilo_cached_models()

    raw_list = payload.get("data") if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in (raw_list or []):
        if not is_free_kilo_model(item):
            continue
        params = item.get("supported_parameters")
        if isinstance(params, list) and len(params) > 0 and "tools" not in params:
            continue
        mid = str(item.get("id") or "").strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        mname = str(item.get("name") or mid).strip() or mid
        out.append((mid, mname))
    if out:
        _write_model_cache("kilo_models.json", out)
        return out
    return _load_kilo_cached_models()


def _load_antigravity_cached_models() -> list[tuple]:
    """Return verified HTTP-200 Antigravity models cached in v2 format.

    Ignores legacy unverified v1 list-format caches so the plugin always
    live-probes before surfacing Antigravity models.
    """
    global _LAST_ANTIGRAVITY_SYNC_SUMMARY, _LAST_ANTIGRAVITY_TIER
    try:
        with open(os.path.join(AGENT_DIR, "antigravity_models.json")) as f:
            raw = json.load(f)
        if not isinstance(raw, dict) or raw.get("version") != 3 or raw.get("verified") is not True:
            return []
        if isinstance(raw.get("summary"), str):
            _LAST_ANTIGRAVITY_SYNC_SUMMARY = raw["summary"]
        if isinstance(raw.get("tier"), str):
            _LAST_ANTIGRAVITY_TIER = raw["tier"]
        items = raw.get("models") or []
        out: list[tuple] = []
        for item in items:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                mid, name = item[0], item[1]
                if mid and isinstance(mid, str):
                    out.append((mid, name))
        return out
    except Exception:
        return []

def _oauth_models(pid: str) -> list[tuple]:
    """Model list shown for a provider.

    Kilo uses the live free gateway cache with static fallback; Antigravity
    strictly returns live HTTP-200-verified models from the v2 cache (empty
    list when signed out, unverified, or 0 models return HTTP 200).
    """
    if pid == "kilo":
        cached = _load_kilo_cached_models()
        if cached:
            return cached
        return list(KILO_FREE_MODELS)
    if pid == "google-antigravity":
        return _load_antigravity_cached_models()
    return []


def get_active_provider() -> Optional[dict]:
    settings_path = os.path.join(AGENT_DIR, "settings.json")
    if not os.path.exists(settings_path):
        return None
    try:
        with open(settings_path) as f:
            s = json.load(f)
        pid = s.get("defaultProvider", "")
        model = s.get("defaultModel", "")
        if not pid:
            return None

        # Check if provider actually has credentials
        auth = _load_auth()
        entry = auth.get(pid, {})
        has_creds = bool(
            entry.get("key") or entry.get("access_token") or entry.get("access") or entry.get("accessToken")
            or entry.get("refresh") or entry.get("refreshToken")
        )

        # Also check gateway fallback
        if not has_creds and auth.get("aery-gateway", {}).get("key"):
            if pid in OAUTH_CONFIGS or pid in API_PROVIDERS:
                has_creds = True

        # Also check env fallback
        if not has_creds:
            env_key = ENV_KEY_MAP.get(pid, "")
            if env_key and os.environ.get(env_key):
                has_creds = True

        if not has_creds:
            return None

        name = (OAUTH_CONFIGS.get(pid) or API_PROVIDERS.get(pid) or {}).get("name", pid.replace("-", " ").title())
        return {"id": pid, "name": name, "model": model}
    except Exception:
        pass
    return None


def set_active_provider(provider_id: str, model: str = "") -> None:
    _ensure_agent_dir()
    settings_path = os.path.join(AGENT_DIR, "settings.json")
    existing = {}
    if os.path.exists(settings_path):
        try:
            with open(settings_path) as f:
                existing = json.load(f)
        except Exception:
            pass
    prev_provider = existing.get("defaultProvider", "")
    existing["defaultProvider"] = provider_id
    if model:
        existing["defaultModel"] = model
    elif prev_provider != provider_id or not existing.get("defaultModel"):
        models = _oauth_models(provider_id)
        existing["defaultModel"] = models[0][0] if models else ""
    existing.setdefault("quietStartup", True)
    existing.setdefault("defaultThinkingLevel", "off")
    with open(settings_path, "w") as f:
        json.dump(existing, f, indent=2)

def save_custom_provider(base_url: str, model_id: str, api_key: str) -> dict:
    """Save a custom OpenAI-compatible provider.

    Returns {"provider_id": ..., "model_id": ...} on success.
    """
    _ensure_agent_dir()
    models_path = os.path.join(AGENT_DIR, "models.json")

    # Load existing models.json
    data = {"providers": {}}
    if os.path.exists(models_path):
        try:
            with open(models_path) as f:
                data = json.load(f)
        except Exception:
            pass

    # Generate provider ID from base URL
    from urllib.parse import urlparse
    parsed = urlparse(base_url)
    host = parsed.hostname or "custom"
    provider_id = f"custom-{host.replace('.', '-')}"

    # Add or update provider
    data.setdefault("providers", {})
    data["providers"][provider_id] = {
        "name": f"Custom ({host})",
        "baseUrl": base_url.rstrip("/"),
        "api": "openai-completions",
        "models": [model_id],
    }

    with open(models_path, "w") as f:
        json.dump(data, f, indent=2)

    # Save API key
    save_api_key(provider_id, api_key)

    return {"provider_id": provider_id, "model_id": model_id}


def delete_custom_provider(provider_id: str) -> bool:
    """Delete a custom OpenAI-compatible provider from models.json and auth.json."""
    models_path = os.path.join(AGENT_DIR, "models.json")
    if os.path.exists(models_path):
        try:
            with open(models_path) as f:
                data = json.load(f)
            if provider_id in data.get("providers", {}):
                del data["providers"][provider_id]
                with open(models_path, "w") as f:
                    json.dump(data, f, indent=2)
        except Exception:
            pass

    # Delete from vault
    vault = get_vault("auth")
    vault.delete(f"profile:{provider_id}:api_key")

    return True


def get_auth_entry(provider_id: str) -> Optional[dict]:
    """Return the auth dict for a single provider, or {}."""
    auth = _load_auth()
    return auth.get(provider_id, {})

def logout_provider(provider_id: str) -> bool:
    vault = get_vault("auth")
    deleted = vault.delete_oauth_tokens(provider_id)
    deleted = vault.delete_profile_secret(provider_id, "api_key") or deleted
    if provider_id == "google-antigravity":
        clear_antigravity_models_cache()
    settings_path = os.path.join(AGENT_DIR, "settings.json")
    if os.path.exists(settings_path):
        try:
            with open(settings_path) as f:
                existing = json.load(f)
        except Exception:
            existing = {}
        if existing.get("defaultProvider") == provider_id:
            fallback = next(
                (p for p in get_all_providers() if p.get("connected") and p.get("id") != provider_id),
                None,
            )
            if fallback:
                fb_models = fallback.get("models") or []
                set_active_provider(str(fallback["id"]), str(fb_models[0]) if fb_models else "")
            else:
                existing["defaultProvider"] = ""
                existing["defaultModel"] = ""
                try:
                    _ensure_agent_dir()
                    with open(settings_path, "w") as f:
                        json.dump(existing, f, indent=2)
                except Exception:
                    pass
    return deleted


# ── Connection testing ──────────────────────────────────────────────────────────

def _post_json(url: str, body: dict, headers: dict, timeout: int = 10) -> Optional[str]:
    """POST JSON, return None on success or error string."""
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
        return None
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}: {e.reason}"
    except Exception as e:
        return str(e)


def test_provider_connection(provider_id: str) -> Optional[str]:
    """Return None on success, error string on failure."""
    auth = _load_auth()
    entry = auth.get(provider_id, {})

    # Kilo gateway (device flow bearer)
    if provider_id == "kilo":
        access = entry.get("access", "") or entry.get("accessToken", "") or entry.get("access_token", "")
        if not access:
            return "Not logged in"
        # Test Kilo gateway
        return _post_json(
            "https://api.kilo.ai/api/health",
            {},
            {"Authorization": f"Bearer {access}"},
        )

    # Google Antigravity: validate the OAuth token against Cloud Code Assist
    if provider_id == "google-antigravity":
        access = entry.get("access", "") or entry.get("accessToken", "") or entry.get("access_token", "")
        if not access:
            return "Not logged in"
        token = access
        try:
            wrapped = json.loads(access)
            token = wrapped.get("token", access)
        except (json.JSONDecodeError, AttributeError):
            pass
        cfg = OAUTH_CONFIGS.get(provider_id, {})
        endpoint = cfg.get("cloud_code_endpoint", "https://cloudcode-pa.googleapis.com")
        return _post_json(
            f"{endpoint}/v1internal:loadCodeAssist",
            {"metadata": {"ideType": "ANTIGRAVITY", "platform": "PLATFORM_UNSPECIFIED", "pluginType": "GEMINI"}},
            {"Authorization": f"Bearer {token}", "User-Agent": _antigravity_user_agent()},
        )

    return "Unknown provider"


# ── Save credentials ──────────────────────────────────────────────────────────

def save_api_key(provider_id: str, key: str, account_id: str = "", base_url: str = "") -> None:
    vault = get_vault("auth")
    vault.set_profile_secret(provider_id, "api_key", key)
    if not get_active_provider():
        default_model = _oauth_models(provider_id)
        set_active_provider(provider_id, default_model[0][0] if default_model else "")

def save_gateway_key(aery_key: str) -> None:
    vault = get_vault("auth")
    vault.set("gateway_key", aery_key)
    # Kilo-only configuration - do not auto-switch provider
    # User explicitly requested only Kilo provider support


# ── OAuth login flow ──────────────────────────────────────────────────────────

def login_provider(provider_id: str) -> bool:
    """Run OAuth login. Returns True on success."""
    cfg = OAUTH_CONFIGS.get(provider_id)
    if not cfg:
        raise ValueError(f"Unknown OAuth provider: {provider_id}")

    if cfg.get("device_flow"):
        return _device_flow_login(provider_id, cfg)
    return _pkce_login(provider_id, cfg)


def _device_flow_login(provider_id: str, cfg: dict, code_callback=None) -> bool:
    if provider_id == "kilo":
        req = urllib.request.Request(
            cfg["auth_url"],
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode())
        except Exception as e:
            raise RuntimeError(f"Device code request failed: {e}")

        user_code = data.get("code", "")
        verification_uri = data.get("verificationUrl", "https://app.kilo.ai/device-auth")
        # Mirror main Aery kilo.ts: cap the poll window at the server-provided
        # expiry when present, else fall back to a sane 120s default.

        expires_in = data.get("expiresIn", 0) or 120
        deadline = time.time() + (expires_in if expires_in > 0 else 120)

        if code_callback:
            code_callback(user_code, verification_uri)
        else:
            print(f"Kilo Gateway: go to {verification_uri} and enter code: {user_code}")
            import webbrowser
            webbrowser.open(verification_uri)

        while time.time() < deadline:
            time.sleep(5)
            poll_req = urllib.request.Request(
                f"{cfg['token_url']}/{urllib.parse.quote(user_code)}",
                headers={"Accept": "application/json"},
                method="GET",
            )
            try:
                with urllib.request.urlopen(poll_req, timeout=10) as resp:
                    if resp.status == 202:
                        continue
                    token_data = json.loads(resp.read().decode())
                    # Mirror main Aery kilo.ts status handling: approved+token
                    # succeeds; denied / expired terminate the poll loop.
                    if token_data.get("status") in ("denied", "expired"):
                        return False
                    if token_data.get("status") == "approved" and token_data.get("token"):
                        vault = get_vault("auth")
                        vault.set_oauth_tokens(
                            provider_id,
                            token_data["token"],
                            "",
                            int(time.time() * 1000) + 31536000 * 1000
                        )
                        try:
                            refresh_kilo_models(force=True)
                        except Exception:
                            pass
                        if not get_active_provider():
                            models = _oauth_models(provider_id)
                            set_active_provider(provider_id, models[0][0] if models else "")
                        return True
            except urllib.error.HTTPError as e:
                if e.code in (202,):
                    pass  # still pending — keep polling
                elif e.code in (403, 410):  # denied / expired, matching kilo.ts
                    return False
                else:
                    print(f"Poll error: {e}")
            except Exception:
                pass
        return False

    return False


def _pkce_login(provider_id: str, cfg: dict) -> bool:
    """Authorization-code + PKCE login via a local callback server.

    Used by Google OAuth providers (Antigravity). Client credentials come from
    the provider config (env-driven, never embedded in the repo). After the
    token exchange, project-scoped providers run Antigravity project discovery
    (``loadCodeAssist``/``onboardUser``) and the access token is stored wrapped
    as JSON ``{"token": ..., "projectId": ...}`` so the request builder can hand
    both back to the Cloud Code Assist API.
    """
    port = cfg["redirect_port"]
    redirect_path = cfg["redirect_path"]
    redirect_uri = f"http://localhost:{port}{redirect_path}"
    client_id = cfg.get("client_id", "")
    if not client_id:
        raise RuntimeError(
            "Google OAuth client id is not configured. Set ENV_GOOGLE_OAUTH_CLIENT_ID "
            "(and ENV_GOOGLE_OAUTH_CLIENT_SECRET) in the QGIS environment and restart."
        )

    state = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode()).digest()
    ).rstrip(b"=").decode()

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(cfg.get("scopes", [])),
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "select_account consent",
    }
    auth_url = cfg["auth_url"] + "?" + urllib.parse.urlencode(params)
    result: dict = {"code": None, "error": None}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == redirect_path:
                qs = urllib.parse.parse_qs(parsed.query)
                if "error" in qs:
                    result["error"] = qs["error"][0]
                    self._respond(400, "OAuth error: " + qs["error"][0])
                elif "code" in qs and qs.get("state", [""])[0] == state:
                    result["code"] = qs["code"][0]
                    self._respond(200, "Authentication complete. You can close this window.")
                else:
                    result["error"] = "State mismatch or missing code"
                    self._respond(400, "Authentication failed")
            else:
                self._respond(404, "Not found")

        def _respond(self, status: int, body: str):
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args, **kwargs):
            pass

    server = http.server.HTTPServer(("127.0.0.1", port), Handler)
    server.timeout = 120

    def run():
        while result["code"] is None and result["error"] is None:
            server.handle_request()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    webbrowser.open(auth_url)
    t.join(timeout=120)
    server.server_close()

    if not result["code"]:
        return False

    exchange = {
        "client_id": client_id,
        "client_secret": cfg.get("client_secret", ""),
        "code": result["code"],
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
        "code_verifier": code_verifier,
    }
    req = urllib.request.Request(
        cfg["token_url"],
        data=urllib.parse.urlencode(exchange).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            token_data = json.loads(resp.read().decode())
    except Exception as e:
        raise RuntimeError(f"Token exchange failed: {e}")

    access = token_data.get("access_token")
    if not access:
        raise RuntimeError(f"No access_token in response: {token_data}")

    refresh = token_data.get("refresh_token", "")
    expires_ms = int(time.time() * 1000) + int(token_data.get("expires_in", 3600)) * 1000

    stored_access = access
    if cfg.get("discover_project"):
        project_id = _discover_antigravity_project(
            access,
            cfg.get("cloud_code_endpoint", "https://cloudcode-pa.googleapis.com"),
        )
        envelope = {"token": access, "projectId": project_id}
        user_email = _fetch_antigravity_user_email(access)
        if user_email:
            envelope["email"] = user_email
        stored_access = json.dumps(envelope)

    vault = get_vault("auth")
    vault.set_oauth_tokens(provider_id, stored_access, refresh, expires_ms)
    try:
        clear_antigravity_models_cache()
        refresh_antigravity_models(force=True)
    except Exception:
        pass
    active = get_active_provider()
    models = _oauth_models(provider_id)
    if not active:
        set_active_provider(provider_id, models[0][0] if models else "")
    elif active.get("id") == provider_id and models:
        valid_ids = [m[0] for m in models]
        if active.get("model") not in valid_ids:
            set_active_provider(provider_id, valid_ids[0])
    return True


def refresh_oauth_token(provider_id: str) -> dict:
    """Refresh an expired OAuth access token using the stored refresh token.
    Works for any provider defined in OAUTH_CONFIGS (Kilo).

    Static-bearer providers (Kilo) issue a long-lived device token with no
    refresh token and no refresh endpoint. Mirroring the main Aery agent's
    ``refreshOAuthToken`` (``case "kilo": ... return as-is``), those tokens
    are returned unchanged instead of raising — the server rejects a truly
    dead token with 401 and the user re-authenticates.
    """
    vault = get_vault("auth")
    tokens = vault.get_oauth_tokens(provider_id)
    if not tokens:
        raise RuntimeError(f"No OAuth credentials for {provider_id}. Re-authenticate via /login.")

    cfg = OAUTH_CONFIGS.get(provider_id, {})
    if cfg.get("static_bearer"):
        # Static bearer (Kilo): no refresh token / endpoint. Return as-is.
        return tokens

    refresh_token = tokens.get("refresh_token", "")
    if not refresh_token:
        raise RuntimeError(f"No refresh token for {provider_id}. Re-authenticate via /login.")

    token_url = cfg.get("token_url", "")
    client_id = cfg.get("client_id", "")
    client_secret = cfg.get("client_secret", "")

    data = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode()

    req = urllib.request.Request(
        token_url,
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            token_data = json.loads(resp.read().decode())
    except Exception as e:
        raise RuntimeError(f"Token refresh failed: {e}")

    access = token_data.get("access_token")
    if not access:
        raise RuntimeError(f"No access_token in refresh response: {token_data}")

    # Preserve the Cloud Code Assist projectId across refreshes for
    # project-scoped providers (Antigravity): the access token is stored wrapped
    # as JSON {"token": ..., "projectId": ...} so _resolve_google_credentials in
    # llm_client can hand both back to the Cloud Code request builder.
    stored_access = access
    if cfg.get("discover_project"):
        project_id = ""
        user_email = ""
        old_access = tokens.get("access_token", "")
        try:
            old_wrapped = json.loads(old_access)
            project_id = old_wrapped.get("projectId", "")
            user_email = old_wrapped.get("email", "")
        except (json.JSONDecodeError, AttributeError):
            pass
        envelope = {"token": access, "projectId": project_id}
        if isinstance(user_email, str) and user_email.strip():
            envelope["email"] = user_email.strip()
        stored_access = json.dumps(envelope)

    vault.set_oauth_tokens(
        provider_id,
        stored_access,
        token_data.get("refresh_token", refresh_token),
        int(time.time() * 1000) + int(token_data.get("expires_in", 3600)) * 1000
    )
    return vault.get_oauth_tokens(provider_id)


def refresh_google_token(provider_id: str) -> dict:
    """Backward-compatible alias for Google OAuth refresh.
    Delegates to refresh_oauth_token, which handles both Google and
    non-Google OAuth providers uniformly.
    """
    return refresh_oauth_token(provider_id)


# ── Env-key auto-detection ─────────────────────────────────────────────────────
# Per-provider env-var names so the plugin can surface env credentials without
# requiring the user to open a terminal first.

ENV_KEY_MAP: dict[str, str] = {
    "kilo": "KILO_API_KEY",
}


def get_env_key(provider_id: str) -> str:
    """Return the environment variable name for a provider's API key."""
    return ENV_KEY_MAP.get(provider_id, "")


def read_env_credentials(provider_id: str) -> dict:
    """Read API key from the environment; returns empty dict if not set."""
    env_key = get_env_key(provider_id)
    if not env_key:
        return {}
    value = os.environ.get(env_key, "")
    if not value:
        return {}
    return {"key": value}


# ── Model changelog ────────────────────────────────────────────────────────────

def get_model_changelog() -> str:
    """Return Aery model registry changelog string.

    Tries the Aery package first; falls back to a static string when offline.
    """
    try:
        from aery_ai import getModelChangelog  # type: ignore
        return getModelChangelog()
    except Exception:
        return (
            "Aery Model Registry — load changelog\n\n"
            "Model lists are managed by the Aery AI package.\n"
            "Updates are fetched from the model registry on startup.\n"
            "See https://github.com/eminent337/aery for the latest models."
        )


def get_custom_providers() -> list[dict]:
    """Return list of custom OpenAI-compatible providers saved in models.json.

    Each entry: {"id": str, "name": str, "base_url": str, "models": list[str]}.
    """
    models_path = os.path.join(AGENT_DIR, "models.json")
    if not os.path.exists(models_path):
        return []
    try:
        with open(models_path) as f:
            data = json.load(f)
    except Exception:
        return []
    result = []
    for pid, cfg in (data.get("providers") or {}).items():
        result.append({
            "id": pid,
            "name": cfg.get("name", pid),
            "base_url": cfg.get("baseUrl", "https://api.openai.com/v1"),
            "models": cfg.get("models", []),
        })
    return result


# ── Earth Engine OAuth & Project Configuration (env-only) ────────────────────
def get_earth_engine_config() -> dict:
    """Get GEE OAuth Client ID and configured Google Cloud Project ID."""
    client_id = os.environ.get("GEE_OAUTH_CLIENT_ID", "")
    project_id = os.environ.get("GEE_PROJECT_ID") or os.environ.get("EARTHENGINE_PROJECT", "")
    return {
        "client_id": client_id,
        "project_id": project_id,
    }