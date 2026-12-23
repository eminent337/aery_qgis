"""Web research and local image inspection tools for AeryQGIS."""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional


def _extract_chat_text(resp: dict) -> str:
    """Extract assistant text from OpenAI, Anthropic, or Gemini response shapes."""
    if not isinstance(resp, dict):
        return ""
    try:
        choices = resp.get("choices")
        if isinstance(choices, list) and choices:
            msg = choices[0].get("message") or {}
            content = msg.get("content")
            if isinstance(content, str):
                return content
        content = resp.get("content")
        if isinstance(content, list) and content:
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text")
                    if isinstance(text, str):
                        return text
        candidates = resp.get("candidates")
        if isinstance(candidates, list) and candidates:
            parts = ((candidates[0].get("content") or {}).get("parts")) or []
            for part in parts:
                if isinstance(part, dict):
                    text = part.get("text")
                    if isinstance(text, str):
                        return text
        if isinstance(content, str):
            return content
    except Exception:
        return ""
    return ""


def _resolve_project_dir() -> str:
    try:
        from qgis.core import QgsProject
        path = QgsProject.instance().fileName()
        return os.path.dirname(path) if path else ""
    except Exception:
        return ""


async def _read_image_to_data_url(img_path: str) -> str:
    """Read PNG/JPG/WebP directly or render GeoTIFF/rasters to a PNG data URI."""
    if not os.path.isabs(img_path):
        proj_dir = _resolve_project_dir()
        if proj_dir:
            img_path = os.path.join(proj_dir, img_path)

    if not os.path.exists(img_path):
        raise RuntimeError(f"Image file not found: {img_path}")

    _, ext = os.path.splitext(img_path.lower())
    if ext in {".png", ".jpg", ".jpeg", ".webp"}:
        with open(img_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("utf-8")
        mime = "image/png" if ext == ".png" else ("image/jpeg" if ext in {".jpg", ".jpeg"} else "image/webp")
        return f"data:{mime};base64,{b64}"

    try:
        import io
        import numpy as np
        import rasterio
        from PIL import Image

        with rasterio.open(img_path) as src:
            count = min(src.count, 3)
            arr = src.read(list(range(1, count + 1)))
            if arr.dtype != np.uint8:
                arr_min, arr_max = arr.min(), arr.max()
                if arr_max > arr_min:
                    arr = ((arr - arr_min) / (arr_max - arr_min) * 255).astype(np.uint8)
                else:
                    arr = np.zeros_like(arr, dtype=np.uint8)
            img = Image.fromarray(arr[0], mode="L") if count == 1 else Image.fromarray(np.transpose(arr, (1, 2, 0)), mode="RGB")
            img.thumbnail((1600, 1600))
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
            return f"data:image/png;base64,{b64}"
    except Exception:
        with open(img_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("utf-8")
        return f"data:image/png;base64,{b64}"


async def _search_duckduckgo(query: str) -> Optional[list[dict[str, str]]]:
    url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote(query)}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        from aery_plugin.web_caps import read_capped_text
        html = read_capped_text(resp)

    if "prove you are human" in html.lower() or "captcha" in html.lower():
        return None

    link_pattern = re.compile(
        r'<a[^>]*class="[^"]*result[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        re.DOTALL,
    )
    results: list[dict[str, str]] = []
    for href, title in link_pattern.findall(html)[:15]:
        if "duckduckgo.com" in href and "/html/" not in href:
            continue
        clean_title = re.sub(r"<[^>]+>", "", title).strip()
        if not clean_title:
            continue
        actual_url = urllib.parse.unquote(href.split("uddg=")[1].split("&")[0]) if "uddg=" in href else href
        results.append({"url": actual_url, "title": clean_title})
        if len(results) >= 10:
            break
    return results or None


async def _search_lite_duckduckgo(query: str) -> Optional[list[dict[str, str]]]:
    url = f"https://lite.duckduckgo.com/lite/?q={urllib.parse.quote(query)}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        from aery_plugin.web_caps import read_capped_text
        html = read_capped_text(resp)

    results: list[dict[str, str]] = []
    for match in re.finditer(r'<a[^>]*rel="nofollow"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', html):
        href, title = match.groups()
        clean_title = re.sub(r"<[^>]+>", "", title).strip()
        if clean_title and "duckduckgo" not in href.lower():
            results.append({"url": href, "title": clean_title})
            if len(results) >= 10:
                break
    return results or None


async def execute_web_search(params: dict) -> str:
    query = params["query"]
    for backend in (_search_duckduckgo, _search_lite_duckduckgo):
        try:
            results = await backend(query)
            if results:
                return json.dumps(results, indent=2)
        except Exception:
            continue
    return f"No search results found for '{query}'. Try a different query or use web_fetch with a specific URL."


async def execute_web_fetch(params: dict) -> str:
    url = params["url"]
    parsed = urllib.parse.urlparse(url)
    if not parsed.scheme:
        url = "https://" + url
        parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return f"Fetch failed: unsupported scheme '{parsed.scheme}'. Only http/https allowed."

    hostname = parsed.hostname or ""
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        try:
            for _, _, _, _, sockaddr in socket.getaddrinfo(hostname, None):
                addr = sockaddr[0]
                resolved_ip = ipaddress.ip_address(addr)
                if resolved_ip.is_private or resolved_ip.is_loopback or resolved_ip.is_reserved or resolved_ip.is_link_local:
                    return f"Fetch failed: '{hostname}' resolves to a private/reserved address ({addr}). Access denied."
        except socket.gaierror:
            return f"Fetch failed: cannot resolve '{hostname}'."
    else:
        if ip.is_private or ip.is_loopback or ip.is_reserved or ip.is_link_local:
            return f"Fetch failed: access to private/reserved IP '{hostname}' is denied."

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            from aery_plugin.web_caps import read_capped_text
            raw = read_capped_text(resp)
    except urllib.error.HTTPError as e:
        return f"Fetch failed: HTTP {e.code} {e.reason}"
    except urllib.error.URLError as e:
        return f"Fetch failed: {e.reason}"
    except Exception as e:
        return f"Fetch failed: {e}"

    text = re.sub(r"<script[^>]*>.*?</script>", "", raw, flags=re.DOTALL)
    text = re.sub(r"<style[^>]*>.*?</style>", "", text, flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:10000] if text else "No readable content found."


def register_web_and_image_tools(registry: Any) -> None:
    """Register web_search, web_fetch, read_image, and inspect_image on ``registry``."""

    async def _read_image(params: dict) -> str:
        return await _read_image_to_data_url(params["path"].strip())

    async def _inspect_image(params: dict) -> str:
        img_path = params.get("path", "").strip()
        question = (
            params.get("question")
            or "Describe this image in detail, including colors, objects, text, layout, and any notable features."
        )
        if not img_path:
            raise RuntimeError("inspect_image requires a 'path' parameter")
        data_url = await _read_image_to_data_url(img_path)

        agent = getattr(registry, "_agent", None)
        client = getattr(agent, "_client", None) if agent is not None else None
        if client is None:
            return data_url
        model = getattr(agent, "_model", "") or ""
        max_tokens = 2048
        try:
            tokens = getattr(agent, "_model_max_tokens", None)
            if tokens:
                max_tokens = int(tokens() if callable(tokens) else tokens)
        except Exception:
            pass

        messages = [{
            "role": "user",
            "content": [
                {"type": "text", "text": question},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }]
        try:
            resp = await client.chat(messages=messages, model=model, max_tokens=max_tokens)
            text = _extract_chat_text(resp)
        except Exception as e:
            return f"[inspect_image] vision request failed: {e}"
        return text or "[inspect_image] the vision model returned no description."

    registry.register({
        "name": "read_image",
        "description": "Read any local image or raster file from disk (PNG, JPG, JPEG, GeoTIFF, WebP) and return its high-resolution image data directly for visual inspection, object counting, georeferencing analysis, or visual QA.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute or relative path to the image or raster file on disk"},
            },
            "required": ["path"],
        },
        "execute": _read_image,
    })

    registry.register({
        "name": "inspect_image",
        "description": "Inspect any local image or raster file and return a text description of its visual content via a separate one-shot vision completion (never returns raw base64).",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute or relative path to the image or raster file on disk"},
                "question": {"type": "string", "description": "Optional question about the image; defaults to a full detailed description"},
            },
            "required": ["path"],
        },
        "execute": _inspect_image,
    })

    registry.register({
        "name": "web_search",
        "description": "Search the web for GIS documentation, data portals, and spatial datasets.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
            },
            "required": ["query"],
        },
        "execute": execute_web_search,
    })

    registry.register({
        "name": "web_fetch",
        "description": "Fetch and parse content from a URL.",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL to fetch"},
            },
            "required": ["url"],
        },
        "execute": execute_web_fetch,
    })
