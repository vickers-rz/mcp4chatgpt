"""MCP Apps (ui://) resource delivery for interactive host surfaces."""
from __future__ import annotations

import os
import threading
from copy import deepcopy
from pathlib import Path
from typing import Any

STATUS_DASHBOARD_URI = "ui://mcp4chatgpt/status-dashboard.html"
MCP_APP_MIME_TYPE = "text/html;profile=mcp-app"
_MAX_HTML_BYTES = 10 * 1024 * 1024

STATUS_DASHBOARD_META: dict[str, Any] = {
    "ui": {
        "prefersBorder": False,
        "csp": {
            "connectDomains": [],
            "resourceDomains": [],
            "frameDomains": [],
            "baseUriDomains": [],
        },
    }
}

STATUS_DASHBOARD_TOOL_META: dict[str, Any] = {
    "ui": {
        "resourceUri": STATUS_DASHBOARD_URI,
        "visibility": ["model", "app"],
    },
    "ui/resourceUri": STATUS_DASHBOARD_URI,
    "com.google.antigravity/ui": {
        "entrypoints": [
            {
                "type": "aux_pane",
                "title": "MCP4ChatGPT Status",
                "tabKey": "resourceUri",
            },
            {
                "type": "global",
                "title": "MCP4ChatGPT Status",
            },
        ]
    },
}


def is_ui_resource_uri(uri: str) -> bool:
    return uri.startswith("ui://")


def _dashboard_html_path() -> Path:
    override = os.environ.get("MCP_STATUS_DASHBOARD_HTML", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parent / "ui" / "status_dashboard.html"


_HTML_CACHE_LOCK = threading.Lock()
_HTML_CACHE: tuple[str, int, int, str] | None = None


def _load_dashboard_html() -> tuple[str, int]:
    global _HTML_CACHE
    path = _dashboard_html_path()
    stat = path.stat()
    size = stat.st_size
    if size <= 0:
        raise ValueError(f"UI resource is empty: {path}")
    if size >= _MAX_HTML_BYTES:
        raise ValueError(f"UI resource exceeds 10 MiB limit: {size} bytes")
    key_path = str(path)
    with _HTML_CACHE_LOCK:
        cached = _HTML_CACHE
        if cached is not None and cached[0] == key_path and cached[1] == stat.st_mtime_ns and cached[2] == size:
            return cached[3], size
    text = path.read_bytes().decode("utf-8")
    with _HTML_CACHE_LOCK:
        _HTML_CACHE = (key_path, stat.st_mtime_ns, size, text)
    return text, size


def list_resources(*, enabled: bool = True) -> list[dict[str, Any]]:
    if not enabled:
        return []
    _html, size = _load_dashboard_html()
    return [
        {
            "uri": STATUS_DASHBOARD_URI,
            "name": "status-dashboard.html",
            "title": "MCP4ChatGPT Status & Tasks Dashboard",
            "description": (
                "Read-only interactive status, downstream health, durable jobs, "
                "and coding tasks dashboard."
            ),
            "mimeType": MCP_APP_MIME_TYPE,
            "size": size,
            "_meta": deepcopy(STATUS_DASHBOARD_META),
        }
    ]


def read_resource(uri: str, *, enabled: bool = True) -> dict[str, Any]:
    if not enabled or uri != STATUS_DASHBOARD_URI:
        raise ValueError(f"Unknown UI resource: {uri}")
    html, _size = _load_dashboard_html()
    return {
        "contents": [
            {
                "uri": STATUS_DASHBOARD_URI,
                "mimeType": MCP_APP_MIME_TYPE,
                "text": html,
                "_meta": deepcopy(STATUS_DASHBOARD_META),
            }
        ]
    }
