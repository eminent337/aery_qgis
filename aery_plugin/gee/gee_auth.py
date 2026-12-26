"""Google Earth Engine authentication and Cloud Project configuration."""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from typing import Any, Callable, Optional

DEFAULT_GEE_CONFIG_PATH = os.path.expanduser("~/.local/share/aery_qgis/gee_config.json")
GEE_REGISTER_URL = "https://code.earthengine.google.com/register"
GEE_CLOUD_PROJECTS_URL = "https://console.cloud.google.com/earth-engine/configuration"
GEE_ENABLE_API_URL_TMPL = "https://console.cloud.google.com/apis/library/earthengine.googleapis.com?project={project_id}"
_RESOURCE_MANAGER_PROJECTS_URL = (
    "https://cloudresourcemanager.googleapis.com/v1/projects"
    "?filter=lifecycleState:ACTIVE&pageSize=50"
)
_INITIALIZED_PROJECT: Optional[str] = None
_INITIALIZED = False


def _config_file(config_path: Optional[str] = None) -> str:
    return config_path or os.environ.get("AERY_GEE_CONFIG_PATH") or DEFAULT_GEE_CONFIG_PATH


def _load_config(config_path: Optional[str] = None) -> dict[str, Any]:
    path = _config_file(config_path)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_config(data: dict[str, Any], config_path: Optional[str] = None) -> None:
    path = _config_file(config_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


def is_ee_installed() -> bool:
    """Return True if ``earthengine-api`` (``ee``) can be imported."""
    try:
        import ee  # noqa: F401
        return True
    except Exception:
        return False


def has_ee_credentials() -> bool:
    """Return True if local Earth Engine OAuth credentials exist on disk."""
    override = os.environ.get("EE_CREDENTIALS_PATH", "").strip()
    if override and os.path.exists(override):
        return True
    return os.path.exists(os.path.expanduser("~/.config/earthengine/credentials"))


def load_gee_project_id(config_path: Optional[str] = None) -> str:
    """Load the saved GEE Cloud Project ID, falling back to environment variables."""
    cfg = _load_config(config_path)
    pid = str(cfg.get("project_id") or "").strip()
    if pid:
        return pid
    return (
        os.environ.get("EE_PROJECT_ID", "").strip()
        or os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    )


def save_gee_project_id(project_id: str, config_path: Optional[str] = None) -> None:
    """Persist the user's Google Cloud Project ID for Earth Engine."""
    cfg = _load_config(config_path)
    cfg["project_id"] = (project_id or "").strip()
    _save_config(cfg, config_path)


def get_gee_status(config_path: Optional[str] = None) -> dict[str, Any]:
    """Return a concise status snapshot for the UI and bot."""
    cfg = _load_config(config_path)
    installed = is_ee_installed()
    signed_out = bool(cfg.get("explicitly_signed_out", False))
    creds = has_ee_credentials() and not signed_out
    pid = load_gee_project_id(config_path)
    return {
        "ee_installed": installed,
        "authenticated": creds,
        "project_id": pid,
        "initialized": bool(_INITIALIZED and creds),
        "error": None if installed else "earthengine-api is not installed in this Python environment.",
    }


def classify_gee_init_error(error_text: str, project_id: str = "") -> dict[str, str]:
    """Classify an ``ee.Initialize`` failure into actionable guidance & URL."""
    raw = str(error_text or "").strip()
    low = raw.lower()
    pid = str(project_id or "").strip()

    if any(k in low for k in ("not registered", "not signed up", "registration")):
        return {
            "code": "not_registered",
            "message": (
                "This Google account/project is not registered for Earth Engine yet. "
                "Register it in your browser, then click 'Save & Test'."
            ),
            "action_label": "Register for Earth Engine",
            "action_url": GEE_REGISTER_URL,
        }
    if any(k in low for k in ("earthengine.googleapis.com", "has not been used", "is disabled", "not enabled")):
        url = (
            GEE_ENABLE_API_URL_TMPL.format(project_id=urllib.parse.quote(pid))
            if pid
            else GEE_CLOUD_PROJECTS_URL
        )
        return {
            "code": "api_not_enabled",
            "message": (
                f"The Earth Engine API is not enabled for project '{pid or '(selected)'}'. "
                "Enable it in Google Cloud Console, wait ~30s, then click 'Save & Test'."
            ),
            "action_label": "Enable Earth Engine API",
            "action_url": url,
        }
    if pid and any(
        k in low
        for k in ("does not exist", "not found", "permission denied", "caller does not have permission", "invalid project")
    ):
        return {
            "code": "invalid_project",
            "message": (
                f"Project '{pid}' was not found or your Google account does not have access to it. "
                "Click 'Find' to pick an available project, or create/register a new one."
            ),
            "action_label": "Create / Register GEE Project",
            "action_url": GEE_REGISTER_URL,
        }
    if not pid or any(k in low for k in ("no project", "project is required", "project id", "specify a project")):
        return {
            "code": "missing_project",
            "message": (
                "No Earth Engine Cloud Project ID is configured. "
                "Click 'Find' to pick an existing project, or create/register a free one."
            ),
            "action_label": "Create / Register GEE Project",
            "action_url": GEE_REGISTER_URL,
        }
    return {
        "code": "other",
        "message": raw or "Earth Engine initialization failed.",
        "action_label": "Open GEE Cloud Setup",
        "action_url": GEE_CLOUD_PROJECTS_URL,
    }


def list_gee_projects(timeout: int = 12) -> dict[str, Any]:
    """List active Google Cloud Projects accessible to the signed-in Earth Engine account."""
    try:
        import ee.oauth
        creds = ee.oauth.get_credentials()
        if creds is None:
            return {"ok": False, "projects": [], "error": "No Earth Engine OAuth credentials found."}
        if not getattr(creds, "valid", False) or not getattr(creds, "token", None):
            from google.auth.transport.requests import Request
            creds.refresh(Request())
        token = getattr(creds, "token", "") or ""
        if not token:
            return {"ok": False, "projects": [], "error": "Could not obtain OAuth access token."}

        req = urllib.request.Request(
            _RESOURCE_MANAGER_PROJECTS_URL,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))

        projects: list[dict[str, str]] = []
        for item in payload.get("projects") or []:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("projectId") or "").strip()
            if not pid:
                continue
            name = str(item.get("name") or pid).strip()
            projects.append({"project_id": pid, "name": name})

        def _sort_key(p: dict[str, str]) -> tuple[int, str]:
            pl = p["project_id"].lower()
            nl = p["name"].lower()
            preferred = 0 if (pl.startswith("ee-") or "earth" in nl or "earthengine" in pl or "gee" in pl) else 1
            return (preferred, pl)

        projects.sort(key=_sort_key)
        return {"ok": True, "projects": projects, "error": None}
    except Exception as exc:
        return {"ok": False, "projects": [], "error": str(exc)}


def initialize_gee(
    project_id: Optional[str] = None,
    config_path: Optional[str] = None,
) -> dict[str, Any]:
    """Initialize the Python ``ee`` client using local OAuth credentials."""
    global _INITIALIZED, _INITIALIZED_PROJECT

    if not is_ee_installed():
        return {
            "ee_installed": False,
            "authenticated": False,
            "project_id": "",
            "initialized": False,
            "error": "earthengine-api is not installed. Run: pip install earthengine-api",
        }

    if not has_ee_credentials():
        return {
            "ee_installed": True,
            "authenticated": False,
            "project_id": load_gee_project_id(config_path),
            "initialized": False,
            "error": "No Earth Engine credentials found. Click 'Sign in with Google' in Settings → Earth Engine.",
        }

    pid = (project_id if project_id is not None else load_gee_project_id(config_path)).strip()
    if project_id is not None:
        save_gee_project_id(pid, config_path)

    cfg = _load_config(config_path)
    if cfg.get("explicitly_signed_out"):
        cfg["explicitly_signed_out"] = False
        _save_config(cfg, config_path)

    try:
        import ee
        if pid:
            ee.Initialize(project=pid)
        else:
            ee.Initialize()
        _INITIALIZED = True
        _INITIALIZED_PROJECT = pid or None
        return {
            "ee_installed": True,
            "authenticated": True,
            "project_id": pid,
            "initialized": True,
            "error": None,
        }
    except Exception as exc:
        available_projects: list[dict[str, str]] = []
        if not pid:
            disc = list_gee_projects()
            if disc.get("ok") and disc.get("projects"):
                available_projects = list(disc["projects"])
                cand = available_projects[0]["project_id"]
                if cand.lower().startswith("ee-") or len(available_projects) == 1:
                    try:
                        import ee
                        ee.Initialize(project=cand)
                        save_gee_project_id(cand, config_path)
                        _INITIALIZED = True
                        _INITIALIZED_PROJECT = cand
                        return {
                            "ee_installed": True,
                            "authenticated": True,
                            "project_id": cand,
                            "initialized": True,
                            "auto_selected": True,
                            "available_projects": available_projects,
                            "error": None,
                        }
                    except Exception:
                        pass

        _INITIALIZED = False
        _INITIALIZED_PROJECT = None
        diag = classify_gee_init_error(str(exc), pid)
        return {
            "ee_installed": True,
            "authenticated": True,
            "project_id": pid,
            "initialized": False,
            "error": diag["message"],
            "error_code": diag["code"],
            "action_label": diag["action_label"],
            "action_url": diag["action_url"],
            **({"available_projects": available_projects} if available_projects else {}),
        }


def _open_browser_url(url: str) -> bool:
    """Open an OAuth URL reliably on Linux (Wayland/X11), macOS, and Windows."""
    if not url:
        return False
    if sys.platform.startswith("linux"):
        try:
            subprocess.Popen(
                ["xdg-open", url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
        except Exception:
            pass
    try:
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices
        if QDesktopServices.openUrl(QUrl(url)):
            return True
    except Exception:
        pass
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:
        return False


def build_gee_oauth_pkce(port: int) -> tuple[str, str]:
    """Generate a PKCE ``(code_verifier, auth_url)`` pair for ``http://localhost:{port}``."""
    import ee.oauth

    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    redirect_uri = f"http://localhost:{int(port)}"
    auth_url = ee.oauth.get_authorization_url(challenge, ee.oauth.SCOPES, redirect_uri)
    return verifier, auth_url


def authenticate_gee_browser(
    on_done: Optional[Callable[[bool, str], None]] = None,
    on_url: Optional[Callable[[str], None]] = None,
    project_id: Optional[str] = None,
    force: bool = True,
    timeout_s: float = 180.0,
    config_path: Optional[str] = None,
) -> threading.Thread:
    """Run a robust PKCE localhost OAuth flow (free port, ignores favicon, Wayland-safe).

    After saving the refresh token via ``ee.oauth._obtain_and_write_token``,
    immediately initializes ``ee`` so the UI switches straight to Connected.
    """

    def _run() -> None:
        server = None
        try:
            import ee.oauth

            if not force and has_ee_credentials():
                st = initialize_gee(project_id=project_id, config_path=config_path)
                if st.get("initialized"):
                    if on_done:
                        on_done(True, f"Connected to Earth Engine (project: {st.get('project_id') or 'default'}).")
                    return

            result: dict[str, Optional[str]] = {"code": None, "error": None}

            class _CallbackHandler(http.server.BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    parsed = urllib.parse.urlparse(self.path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    if "error" in qs:
                        result["error"] = qs["error"][0]
                        body = b"<h2>Google Earth Engine authorization cancelled or denied.</h2><p>You may close this tab.</p>"
                        self.send_response(200)
                    elif "code" in qs:
                        result["code"] = qs["code"][0]
                        body = b"<h2>Google Earth Engine authorization successful!</h2><p>Return to QGIS - you may close this tab.</p>"
                        self.send_response(200)
                    else:
                        # Ignore /favicon.ico and unrelated browser requests cleanly
                        self.send_response(204)
                        self.end_headers()
                        return
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_args: Any) -> None:
                    return

            class _ReusableServer(http.server.HTTPServer):
                allow_reuse_address = True

            server = _ReusableServer(("127.0.0.1", 0), _CallbackHandler)
            server.timeout = 1.0
            port = int(server.server_address[1])
            redirect_uri = f"http://localhost:{port}"
            code_verifier, auth_url = build_gee_oauth_pkce(port)
            if on_url:
                on_url(auth_url)

            _open_browser_url(auth_url)

            deadline = time.monotonic() + float(timeout_s)
            while result["code"] is None and result["error"] is None and time.monotonic() < deadline:
                server.handle_request()

            if result["error"]:
                if on_done:
                    on_done(False, f"Google sign-in error: {result['error']}")
                return
            if not result["code"]:
                if on_done:
                    on_done(False, "Google sign-in timed out. Click 'Sign in with Google' to try again.")
                return

            ee.oauth._obtain_and_write_token(
                result["code"],
                code_verifier,
                ee.oauth.SCOPES,
                redirect_uri,
            )
            cfg = _load_config(config_path)
            cfg["explicitly_signed_out"] = False
            _save_config(cfg, config_path)

            st = initialize_gee(project_id=project_id, config_path=config_path)
            if st.get("initialized"):
                if on_done:
                    extra = " (auto-selected)" if st.get("auto_selected") else ""
                    on_done(True, f"Connected to Earth Engine (project: {st.get('project_id') or 'default'}){extra}.")
            else:
                if on_done:
                    act = st.get("action_label") or "Open GEE Cloud Setup"
                    on_done(False, f"Signed in, but setup is needed: {st.get('error')} Click '{act}'.")
        except Exception as exc:
            if on_done:
                on_done(False, str(exc))
        finally:
            if server is not None:
                try:
                    server.server_close()
                except Exception:
                    pass

    thread = threading.Thread(target=_run, daemon=True, name="aery-gee-auth")
    thread.start()
    return thread


def sign_out_gee(config_path: Optional[str] = None) -> None:
    """Reset runtime session state and mark Earth Engine signed out in config."""
    global _INITIALIZED, _INITIALIZED_PROJECT
    _INITIALIZED = False
    _INITIALIZED_PROJECT = None
    cfg = _load_config(config_path)
    cfg["explicitly_signed_out"] = True
    _save_config(cfg, config_path)
