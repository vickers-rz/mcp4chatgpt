"""MCP Apps (ui://) resource delivery for interactive host surfaces."""
from __future__ import annotations

import os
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


def _load_dashboard_html() -> tuple[str, int]:
    path = _dashboard_html_path()
    data = path.read_bytes()
    if not data:
        raise ValueError(f"UI resource is empty: {path}")
    if len(data) >= _MAX_HTML_BYTES:
        raise ValueError(f"UI resource exceeds 10 MiB limit: {len(data)} bytes")
    return data.decode("utf-8"), len(data)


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
