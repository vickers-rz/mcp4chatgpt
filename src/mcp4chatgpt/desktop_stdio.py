"""Lightweight single-process stdio MCP entrypoint for local desktop automation.

Exposes only the minimal visible-terminal (``co-te``) and window-scoped macOS
Computer Use (Accessibility / CUA) surface without importing ``ToolRegistry``,
``jsonschema``, ``PyMuPDF``, ``DownstreamMCPManager``, or the HTTP server.

Startup and ``tools/list`` rely solely on the Python standard library and
static tool definitions. Subsystems are imported lazily on first ``tools/call``,
owned native/CUA helpers are reclaimed when idle past the 45-second snapshot
protection window, and ``stdin`` EOF terminates only helpers spawned by this
process.
"""
from __future__ import annotations

import copy
import json
import os
import re
import sys
import threading
import time
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__

CLIENT_ID = "stdio:antigravity-desktop"
SERVER_NAME = "mcp4chatgpt-desktop"
CAPABILITIES: dict[str, Any] = {"tools": {"listChanged": False}}

_LEGACY_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_MODERN_PROTOCOL_VERSION = "2026-07-28"
_PROTOCOL_VERSION_META_KEY = "io.modelcontextprotocol/protocolVersion"
_SERVER_INFO_META_KEY = "io.modelcontextprotocol/serverInfo"
_CACHEABLE_MODERN_METHODS = frozenset({"server/discover", "tools/list"})

# Strictly allowlist non-secret desktop configuration keys from .env so master
# secrets (MCP_AUTH_SECRET, MCP_STATIC_*, API keys, TLS paths) never enter this
# lightweight process.
_SAFE_DOTENV_KEYS: frozenset[str] = frozenset({
    "MCP_CO_TE_PATH",
    "MCP_COMPUTER_MODE",
    "MCP_COMPUTER_ALLOWED_APPS",
    "MCP_COMPUTER_BACKEND",
    "MCP_COMPUTER_CODESIGN_IDENTITY",
    "MCP_CUA_CODEX_BINARY",
    "MCP_CODEX_BINARY",
    "MCP_PERSONAL_FULL_ACCESS",
    "MCP_AUDIT_LOG",
    "MCP_LOG_ROTATE_BYTES",
    "MCP_LOG_RETENTION_DAYS",
    "MCP_DESKTOP_IDLE_SEC",
})
_PASSTHROUGH_ENV_KEYS: tuple[str, ...] = (
    "MCP_COMPUTER_CODESIGN_IDENTITY",
    "MCP_CUA_CODEX_BINARY",
    "MCP_CODEX_BINARY",
)
_SAFE_ADMISSION_REASONS: frozenset[str] = frozenset({
    "capability_arguments_invalid",
    "computer_mode_off",
    "computer_interaction_disabled",
    "computer_allowlist_empty",
    "computer_app_not_allowed",
    "computer_pid_invalid",
    "computer_key_not_allowed",
    "computer_modifiers_invalid",
    "computer_text_invalid",
    "computer_keyboard_text_invalid",
})

_CO_TE_APP_KEYS: list[str] = [
    "android_studio",
    "appcode",
    "apple_notes",
    "bbedit",
    "clion",
    "cursor",
    "datagrip",
    "goland",
    "intellij",
    "iterm2",
    "notion",
    "phpstorm",
    "prompt",
    "pycharm",
    "quip",
    "rider",
    "rubymine",
    "script_editor",
    "sublime_text",
    "terminal",
    "termius",
    "textedit",
    "vscode",
    "vscode_insiders",
    "vscodium",
    "warp",
    "webstorm",
    "windsurf",
    "xcode",
]
_CO_TE_TERMINAL_APP_KEYS: list[str] = ["terminal", "iterm2", "termius"]
_ALLOWED_KEY_NAMES: list[str] = [
    "A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", "M",
    "N", "O", "P", "Q", "R", "S", "T", "U", "V", "W", "X", "Y", "Z",
    "0", "1", "2", "3", "4", "5", "6", "7", "8", "9",
    "Return", "Tab", "Escape", "Left", "Right", "Up", "Down",
    "Backspace", "Space", "DeleteForward", "Home", "End", "PageUp", "PageDown",
]
_ALLOWED_MODIFIERS: list[str] = ["shift", "option", "control", "command"]


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


def _annotations(*, read_only: bool, destructive: bool, open_world: bool) -> dict[str, bool]:
    return {
        "readOnlyHint": read_only,
        "destructiveHint": destructive,
        "openWorldHint": open_world,
        "idempotentHint": read_only,
    }


def _build_static_tool_def(
    name: str,
    description: str,
    input_schema: dict[str, Any],
    *,
    read_only: bool,
    destructive: bool,
    open_world: bool,
) -> dict[str, Any]:
    title = name.replace("_", " ").title()
    return {
        "name": name,
        "title": title,
        "description": description,
        "inputSchema": input_schema,
        "_meta": {
            "openai/toolInvocation/invoking": f"Running {title}",
            "openai/toolInvocation/invoked": f"Finished {title}",
        },
        "annotations": _annotations(
            read_only=read_only,
            destructive=destructive,
            open_world=open_world,
        ),
    }


_TOOL_DEFINITIONS: tuple[dict[str, Any], ...] = (
    # Core co-te tools (4)
    _build_static_tool_def(
        "terminal_list_supported_apps",
        "List all macOS apps supported by co-te, including read/write capability flags.",
        _schema({}),
        read_only=True,
        destructive=False,
        open_world=True,
    ),
    _build_static_tool_def(
        "app_get_context",
        "Read selected text, focused editor content, window context, or terminal history from any co-te supported macOS app. The optional label is a safety check and must be a substring of the actual front-window title; omit it unless that title text is known.",
        _schema(
            {
                "app": {"type": "string", "enum": _CO_TE_APP_KEYS},
                "max_chars": {"type": "integer"},
                "redact_secrets": {"type": "boolean"},
                "label": {
                    "type": "string",
                    "description": "Optional substring of the actual front-window title. Do not use a task description here; omit unless the title is known.",
                },
            },
            ["app"],
        ),
        read_only=True,
        destructive=False,
        open_world=True,
    ),
    _build_static_tool_def(
        "terminal_run_command",
        "Send one visible single-line shell command to the front Terminal.app/iTerm2/Termius tab and press Return. For multiple non-interactive commands, join them on one line with semicolons. Use terminal_send_input for prompts or interactive programs. The optional label must be a substring of the actual front-window title; omit it unless known.",
        _schema(
            {
                "command": {
                    "type": "string",
                    "description": "One shell command with no newline or carriage-return characters. Join multiple commands with semicolons.",
                },
                "app": {"type": "string", "enum": _CO_TE_TERMINAL_APP_KEYS, "default": "terminal"},
                "label": {
                    "type": "string",
                    "description": "Optional substring of the actual front-window title. Do not use a task description here; omit unless the title is known.",
                },
            },
            ["command"],
        ),
        read_only=False,
        destructive=True,
        open_world=True,
    ),
    _build_static_tool_def(
        "terminal_send_input",
        "Type or paste text into Terminal.app/iTerm2/Termius; set press_return=false to paste without executing.",
        _schema(
            {
                "text": {"type": "string"},
                "press_return": {"type": "boolean", "default": True},
                "sensitive": {"type": "boolean", "default": False},
                "app": {"type": "string", "enum": _CO_TE_TERMINAL_APP_KEYS, "default": "terminal"},
                "label": {"type": "string"},
            },
            ["text"],
        ),
        read_only=False,
        destructive=True,
        open_world=True,
    ),
    # Window-scoped Computer Use tools (10)
    _build_static_tool_def(
        "computer_permissions",
        "Return current macOS Accessibility, Screen Recording, and event-posting permission status for native Computer Use.",
        _schema({}),
        read_only=True,
        destructive=False,
        open_world=False,
    ),
    _build_static_tool_def(
        "computer_list_apps",
        "List running macOS apps in the explicit computer allowlist. In auto mode OpenAI CUA/Sky is the primary inventory source.",
        _schema({"limit": {"type": "integer", "minimum": 1, "maximum": 64, "default": 32}}),
        read_only=True,
        destructive=False,
        open_world=True,
    ),
    _build_static_tool_def(
        "computer_get_state",
        "Inspect one allowlisted macOS app window and its bounded Accessibility tree. In auto mode OpenAI CUA/Sky is preferred while native WindowServer/AX inventory supplies exact multi-window identity. If the app has multiple eligible windows and window_id is omitted, returns window_selection_required with stable CUA window tokens; select one and observe again. Background selection does not make the target app frontmost. Refresh after each action.",
        _schema(
            {
                "app_id": {"type": "string"},
                "pid": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Exact process from computer_list_apps. Supplying pid deliberately uses the native identity-fenced path.",
                },
                "window_id": {
                    "type": "string",
                    "description": "Opaque window token returned by computer_get_state. CUA tokens are bound to the target process and WindowServer window identity.",
                },
                "max_elements": {"type": "integer", "minimum": 1, "maximum": 400, "default": 200},
            },
            ["app_id"],
        ),
        read_only=True,
        destructive=False,
        open_world=True,
    ),
    _build_static_tool_def(
        "computer_screenshot",
        "Capture an exact allowlisted app window as an MCP image. For a CUA window token, the adapter rebinds and verifies the same WindowServer/AX window in the background before Sky capture; stale or mismatched windows fail closed. Native capture remains the fallback for native-bound windows.",
        _schema(
            {
                "app_id": {"type": "string"},
                "pid": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Exact process from computer_list_apps; supplying pid uses the native path.",
                },
                "window_id": {
                    "type": "string",
                    "description": "Exact opaque window token returned by computer_get_state.",
                },
            },
            ["app_id", "window_id"],
        ),
        read_only=True,
        destructive=False,
        open_world=True,
    ),
    _build_static_tool_def(
        "computer_launch_app",
        "Launch or bind an allowlisted macOS application. CUA/Sky is preferred and can launch the app in the background; the native helper is fallback. Set activate=true to explicitly bring an already-running app (and its Space) to the foreground before observing.",
        _schema(
            {
                "app_id": {"type": "string"},
                "activate": {
                    "type": "boolean",
                    "default": False,
                    "description": "Explicitly activate the app and switch to its macOS Space before observing.",
                },
            },
            ["app_id"],
        ),
        read_only=False,
        destructive=True,
        open_world=True,
    ),
    _build_static_tool_def(
        "computer_activate_window",
        "Bring an allowlisted app window to the foreground and verify it became the focused window.",
        _schema(
            {
                "app_id": {"type": "string"},
                "pid": {"type": "integer", "minimum": 1},
                "window_id": {"type": "string"},
            },
            ["app_id", "window_id"],
        ),
        read_only=False,
        destructive=True,
        open_world=True,
    ),
    _build_static_tool_def(
        "computer_click",
        "Click a fresh observed element. CUA/Sky is preferred for CUA snapshots so the target can stay in the background without moving the user's physical pointer; observe again afterward.",
        _schema(
            {
                "app_id": {"type": "string"},
                "pid": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Exact process from computer_list_apps; required to disambiguate multiple instances.",
                },
                "window_id": {"type": "string"},
                "snapshot_id": {"type": "string"},
                "element_id": {"type": "string"},
            },
            ["app_id", "window_id", "snapshot_id", "element_id"],
        ),
        read_only=False,
        destructive=True,
        open_world=True,
    ),
    _build_static_tool_def(
        "computer_press_key",
        "Send one key or shortcut chord to the observed app. CUA/Sky is preferred for CUA snapshots so the target can remain in the background; native Quartz is fallback.",
        _schema(
            {
                "app_id": {"type": "string"},
                "pid": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Exact process from computer_list_apps; required to disambiguate multiple instances.",
                },
                "window_id": {"type": "string"},
                "snapshot_id": {"type": "string"},
                "key": {"type": "string", "enum": _ALLOWED_KEY_NAMES},
                "modifiers": {
                    "type": "array",
                    "items": {"type": "string", "enum": _ALLOWED_MODIFIERS},
                    "maxItems": 4,
                },
            },
            ["app_id", "window_id", "snapshot_id", "key"],
        ),
        read_only=False,
        destructive=True,
        open_world=True,
    ),
    _build_static_tool_def(
        "computer_type_text",
        "Replace the value of a fresh observed writable text element. CUA setValue is preferred for CUA snapshots; native AXValue is fallback.",
        _schema(
            {
                "app_id": {"type": "string"},
                "pid": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Exact process from computer_list_apps; required to disambiguate multiple instances.",
                },
                "window_id": {"type": "string"},
                "snapshot_id": {"type": "string"},
                "element_id": {"type": "string"},
                "text": {"type": "string", "maxLength": 20000},
                "mode": {"type": "string", "enum": ["replace_value"], "default": "replace_value"},
            },
            ["app_id", "window_id", "snapshot_id", "element_id", "text"],
        ),
        read_only=False,
        destructive=True,
        open_world=True,
    ),
    _build_static_tool_def(
        "computer_type_keyboard",
        "Enter Unicode text into the observed control. For CUA snapshots this uses OpenAI Sky background paste, preserving the user's physical pointer/keyboard and restoring the macOS pasteboard; native Quartz Unicode is fallback.",
        _schema(
            {
                "app_id": {"type": "string"},
                "pid": {"type": "integer", "minimum": 1},
                "window_id": {"type": "string"},
                "snapshot_id": {"type": "string"},
                "text": {"type": "string", "minLength": 1, "maxLength": 4000},
            },
            ["app_id", "window_id", "snapshot_id", "text"],
        ),
        read_only=False,
        destructive=True,
        open_world=True,
    ),
)

TOOL_MAP: dict[str, dict[str, Any]] = {item["name"]: item for item in _TOOL_DEFINITIONS}
ALLOWED_TOOLS: frozenset[str] = frozenset(TOOL_MAP)
_TERMINAL_TOOLS: frozenset[str] = frozenset({
    "terminal_list_supported_apps",
    "app_get_context",
    "terminal_run_command",
    "terminal_send_input",
})
_OBSERVE_COMPUTER_TOOLS: frozenset[str] = frozenset({
    "computer_permissions",
    "computer_list_apps",
    "computer_get_state",
    "computer_screenshot",
})
_COMPUTER_TOOLS: frozenset[str] = ALLOWED_TOOLS - _TERMINAL_TOOLS


@dataclass(frozen=True)
class DesktopConfig:
    project_root: Path
    co_te_path: Path
    audit_log: Path
    log_rotate_bytes: int
    log_retention_days: int
    computer_mode: str
    computer_allowed_apps: tuple[str, ...]
    computer_backend: str
    personal_full_access: bool
    idle_timeout_sec: float


def _resolve_git_main_root(project_root: Path) -> Path | None:
    dot_git = project_root / ".git"
    if not dot_git.is_file():
        return None
    try:
        content = dot_git.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not content.startswith("gitdir:"):
        return None
    raw_dir = content.split(":", 1)[1].strip()
    if not raw_dir:
        return None
    gitdir = Path(raw_dir)
    if not gitdir.is_absolute():
        gitdir = (project_root / gitdir).resolve()
    else:
        gitdir = gitdir.resolve()
    if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
        return gitdir.parent.parent.parent.resolve()
    return None


def _read_allowlisted_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key not in _SAFE_DOTENV_KEYS:
            continue
        values[key] = value.strip().strip('"').strip("'")
    return values


def _parse_bool(raw: str, default: bool = False) -> bool:
    text = raw.strip().lower()
    if not text:
        return default
    return text in {"1", "true", "yes", "on"}


def _parse_positive_float(raw: str, default: float) -> float:
    text = raw.strip()
    if not text:
        return default
    value = float(text)
    if value <= 0:
        raise ValueError("MCP_DESKTOP_IDLE_SEC must be greater than zero.")
    return value


def _parse_int(raw: str, default: int, *, minimum: int = 1) -> int:
    text = raw.strip()
    if not text:
        return default
    value = int(text)
    return max(minimum, value)


def _select_co_te_path(project_root: Path, git_main_root: Path | None) -> Path:
    candidates: list[Path] = [project_root / ".terminal-runtime" / "co-te.py"]
    if git_main_root is not None:
        candidates.append(git_main_root / ".terminal-runtime" / "co-te.py")
    candidates.append(project_root.parent / "OpenWebUI_Official" / "services" / "co-te.py")
    candidates.append(project_root.parent / "codex_work_with_apps" / "co-te.py")
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return candidates[0].resolve()


def load_desktop_config() -> DesktopConfig:
    project_root = Path(
        os.environ.get("MCP_PROJECT_ROOT", Path(__file__).resolve().parents[2])
    ).expanduser().resolve()
    git_main_root = _resolve_git_main_root(project_root)

    dotenv_path = project_root / ".env"
    if not dotenv_path.is_file() and git_main_root is not None:
        dotenv_path = git_main_root / ".env"
    dotenv_values = _read_allowlisted_dotenv(dotenv_path)

    def setting(key: str, default: str = "") -> str:
        if key in os.environ:
            return os.environ[key]
        if key in dotenv_values:
            return dotenv_values[key]
        return default

    # Forward only explicit non-secret helper discovery settings into os.environ.
    for key in _PASSTHROUGH_ENV_KEYS:
        if key in dotenv_values and key not in os.environ:
            os.environ[key] = dotenv_values[key]

    co_te_raw = setting("MCP_CO_TE_PATH").strip()
    if co_te_raw:
        co_te_path = Path(co_te_raw).expanduser().resolve()
    else:
        co_te_path = _select_co_te_path(project_root, git_main_root)

    computer_mode = setting("MCP_COMPUTER_MODE", "interact").strip().lower()
    if computer_mode not in {"off", "observe", "interact"}:
        raise ValueError("MCP_COMPUTER_MODE must be off, observe, or interact")

    apps_raw = setting("MCP_COMPUTER_ALLOWED_APPS", "*")
    computer_allowed_apps = tuple(dict.fromkeys(
        app.strip() for app in apps_raw.split(",") if app.strip()
    ))
    if computer_mode != "off" and not computer_allowed_apps:
        raise ValueError("MCP_COMPUTER_ALLOWED_APPS is required when computer mode is enabled")

    computer_backend = setting("MCP_COMPUTER_BACKEND", "auto").strip().lower()
    if computer_backend not in {"auto", "cua", "native"}:
        raise ValueError("MCP_COMPUTER_BACKEND must be auto, cua, or native")

    audit_log_raw = setting("MCP_AUDIT_LOG").strip()
    audit_log = (
        Path(audit_log_raw).expanduser().resolve()
        if audit_log_raw
        else (project_root / "logs" / "audit.jsonl").resolve()
    )

    return DesktopConfig(
        project_root=project_root,
        co_te_path=co_te_path,
        audit_log=audit_log,
        log_rotate_bytes=_parse_int(setting("MCP_LOG_ROTATE_BYTES"), 20 * 1024 * 1024, minimum=1024 * 1024),
        log_retention_days=_parse_int(setting("MCP_LOG_RETENTION_DAYS"), 30, minimum=1),
        computer_mode=computer_mode,
        computer_allowed_apps=computer_allowed_apps,
        computer_backend=computer_backend,
        personal_full_access=_parse_bool(setting("MCP_PERSONAL_FULL_ACCESS"), False),
        idle_timeout_sec=_parse_positive_float(setting("MCP_DESKTOP_IDLE_SEC"), 120.0),
    )


def _exact_enum_match(value: Any, allowed: list[Any]) -> bool:
    return any(type(item) is type(value) and item == value for item in allowed)


def _validate_value(field_name: str, value: Any, spec: dict[str, Any]) -> None:
    expected_type = spec.get("type")
    if expected_type == "string":
        if not isinstance(value, str):
            raise ValueError(f"capability_arguments_invalid: {field_name} must be a string")
        min_len = spec.get("minLength")
        max_len = spec.get("maxLength")
        if min_len is not None and len(value) < min_len:
            raise ValueError(f"capability_arguments_invalid: {field_name} is shorter than minLength")
        if max_len is not None and len(value) > max_len:
            raise ValueError(f"capability_arguments_invalid: {field_name} exceeds maxLength")
    elif expected_type == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"capability_arguments_invalid: {field_name} must be a boolean")
    elif expected_type == "integer":
        if type(value) is not int:
            raise ValueError(f"capability_arguments_invalid: {field_name} must be an integer")
        minimum = spec.get("minimum")
        maximum = spec.get("maximum")
        if minimum is not None and value < minimum:
            raise ValueError(f"capability_arguments_invalid: {field_name} is below minimum")
        if maximum is not None and value > maximum:
            raise ValueError(f"capability_arguments_invalid: {field_name} exceeds maximum")
    elif expected_type == "array":
        if not isinstance(value, list):
            raise ValueError(f"capability_arguments_invalid: {field_name} must be an array")
        max_items = spec.get("maxItems")
        if max_items is not None and len(value) > max_items:
            raise ValueError(f"capability_arguments_invalid: {field_name} exceeds maxItems")
        item_spec = spec.get("items")
        if isinstance(item_spec, dict):
            for idx, item in enumerate(value):
                _validate_value(f"{field_name}[{idx}]", item, item_spec)
    enum_values = spec.get("enum")
    if isinstance(enum_values, list) and not _exact_enum_match(value, enum_values):
        raise ValueError(f"capability_arguments_invalid: {field_name} is not an allowed enum value")


def validate_tool_arguments(schema: dict[str, Any], arguments: Any) -> None:
    """Validate MCP tool arguments using stdlib checks matching our strict schemas."""
    if not isinstance(arguments, dict):
        raise ValueError("capability_arguments_invalid: arguments must be an object")
    properties = schema.get("properties") or {}
    required = schema.get("required") or []
    for key in required:
        if key not in arguments:
            raise ValueError(f"capability_arguments_invalid: missing required field {key}")
    if schema.get("additionalProperties") is False:
        unexpected = [key for key in arguments if key not in properties]
        if unexpected:
            raise ValueError(f"capability_arguments_invalid: unexpected field {unexpected[0]}")
    for key, value in arguments.items():
        spec = properties.get(key)
        if isinstance(spec, dict):
            _validate_value(key, value, spec)


def _make_result(result: Any, request_id: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _make_error(code: int, message: str, request_id: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _modernize_result(method: str, result: dict[str, Any]) -> dict[str, Any]:
    modern = dict(result)
    modern["resultType"] = "complete"
    response_meta = modern.get("_meta")
    response_meta = dict(response_meta) if isinstance(response_meta, dict) else {}
    response_meta[_SERVER_INFO_META_KEY] = {"name": SERVER_NAME, "version": __version__}
    modern["_meta"] = response_meta
    if method in _CACHEABLE_MODERN_METHODS:
        modern["ttlMs"] = 0
        modern["cacheScope"] = "private"
    return modern


def _ok(result: Any) -> dict[str, Any]:
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, indent=2)
    structured_content = result if isinstance(result, dict) else {"result": result}
    return {"content": [{"type": "text", "text": text}], "structuredContent": structured_content}


def _safe_error_code(exc: Exception) -> str:
    reason = str(exc).split(":", 1)[0]
    if reason in _SAFE_ADMISSION_REASONS or re.fullmatch(r"[a-z0-9_]{1,80}", reason):
        return reason
    return type(exc).__name__


class DesktopStdioServer:
    """Pure-stdlib JSON-RPC server with lazy subsystem dispatch and idle cleanup."""

    def __init__(self, config: DesktopConfig | None = None) -> None:
        self.config = config or load_desktop_config()
        self._audit: Any | None = None
        self._computer_ops_loaded = False
        self._reaper_lock = threading.Lock()
        self._reaper_thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    def _log_audit(self, event: str, **fields: Any) -> None:
        try:
            if self._audit is None:
                from .audit import AuditLogger

                self._audit = AuditLogger(
                    self.config.audit_log,
                    self.config.log_rotate_bytes,
                    self.config.log_retention_days,
                )
            self._audit.log(event, **fields)
        except OSError:
            pass

    def _active_tool_names(self) -> frozenset[str]:
        mode = self.config.computer_mode
        if mode == "interact":
            return ALLOWED_TOOLS
        if mode == "observe":
            return _TERMINAL_TOOLS | _OBSERVE_COMPUTER_TOOLS
        return _TERMINAL_TOOLS

    def _ensure_reaper(self, computer_ops: Any) -> None:
        with self._reaper_lock:
            if self._stop_event.is_set():
                return
            if self._reaper_thread is not None and self._reaper_thread.is_alive():
                return
            interval = max(0.05, min(15.0, self.config.idle_timeout_sec / 2.0))

            def _reap_loop() -> None:
                while not self._stop_event.wait(interval):
                    computer_ops.stop_idle_backends(self.config.idle_timeout_sec)
                    with self._reaper_lock:
                        if not computer_ops.any_backend_running() or self._stop_event.is_set():
                            self._reaper_thread = None
                            return

            self._reaper_thread = threading.Thread(
                target=_reap_loop,
                name="desktop-stdio-reaper",
                daemon=True,
            )
            self._reaper_thread.start()

    def _dispatch_terminal(self, name: str, arguments: dict[str, Any]) -> Any:
        from . import terminal_ops

        cfg: Any = self.config
        if name == "terminal_list_supported_apps":
            return terminal_ops.list_supported_apps(cfg)
        if name == "app_get_context":
            return terminal_ops.get_app_context(
                cfg,
                arguments["app"],
                arguments.get("max_chars"),
                arguments.get("redact_secrets"),
                arguments.get("label"),
            )
        if name == "terminal_run_command":
            return terminal_ops.run_command(
                cfg,
                arguments["command"],
                arguments.get("app", "terminal"),
                arguments.get("label"),
            )
        if name == "terminal_send_input":
            return terminal_ops.send_input(
                cfg,
                arguments["text"],
                bool(arguments.get("press_return", True)),
                bool(arguments.get("sensitive", False)),
                arguments.get("app", "terminal"),
                arguments.get("label"),
            )
        raise ValueError(f"Unknown terminal tool: {name}")

    def _dispatch_computer(self, name: str, arguments: dict[str, Any]) -> Any:
        from . import computer_ops

        self._computer_ops_loaded = True
        cfg: Any = self.config
        try:
            if name == "computer_permissions":
                return computer_ops.permission_status(cfg)
            if name == "computer_list_apps":
                return computer_ops.list_apps(cfg, int(arguments.get("limit", 32)))
            if name == "computer_get_state":
                return computer_ops.get_state(
                    cfg,
                    arguments["app_id"],
                    arguments.get("window_id"),
                    int(arguments.get("max_elements", 200)),
                    arguments.get("pid"),
                )
            if name == "computer_screenshot":
                return computer_ops.screenshot(
                    cfg,
                    arguments["app_id"],
                    arguments["window_id"],
                    arguments.get("pid"),
                )
            if name == "computer_launch_app":
                return computer_ops.launch_app(
                    cfg,
                    arguments["app_id"],
                    activate=bool(arguments.get("activate", False)),
                )
            if name == "computer_activate_window":
                return computer_ops.activate_window(cfg, arguments)
            if name == "computer_click":
                return computer_ops.click(cfg, arguments)
            if name == "computer_press_key":
                return computer_ops.press_key(cfg, arguments)
            if name == "computer_type_text":
                return computer_ops.type_text(cfg, arguments)
            if name == "computer_type_keyboard":
                return computer_ops.type_keyboard(cfg, arguments)
            raise ValueError(f"Unknown computer tool: {name}")
        finally:
            if computer_ops.any_backend_running():
                self._ensure_reaper(computer_ops)

    def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        tool_def = TOOL_MAP[name]
        try:
            validate_tool_arguments(tool_def["inputSchema"], arguments)
        except Exception as exc:
            self._log_audit(
                "tool_call",
                tool=name,
                client_id=CLIENT_ID,
                ok=False,
                channel="native",
                stage="admission",
                entrypoint="stdio",
                error=type(exc).__name__,
                error_code="capability_arguments_invalid",
            )
            return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}

        try:
            if name in _TERMINAL_TOOLS:
                raw_result = self._dispatch_terminal(name, arguments)
                payload = _ok(raw_result)
                self._log_audit(
                    "tool_call",
                    tool=name,
                    client_id=CLIENT_ID,
                    ok=True,
                    channel="native",
                    entrypoint="stdio",
                )
                return payload

            from .mcp_types import RawMCPToolResult

            raw_result = self._dispatch_computer(name, arguments)
            is_raw = isinstance(raw_result, RawMCPToolResult)
            payload = raw_result.value if is_raw else _ok(raw_result)
            audit_ok = not (is_raw and payload.get("isError") is True)
            audit_fields: dict[str, Any] = {}
            outcome = payload.get("structuredContent", {})
            if isinstance(outcome, dict):
                audit_ok = audit_ok and outcome.get("success") is not False
                if outcome.get("effect") in {"completed", "not_started", "outcome_unknown"}:
                    audit_fields["effect"] = outcome["effect"]
                if not audit_ok:
                    audit_fields["error"] = outcome.get("error", "computer_failed")
            self._log_audit(
                "tool_call",
                tool=name,
                client_id=CLIENT_ID,
                ok=audit_ok,
                channel="native",
                entrypoint="stdio",
                **audit_fields,
            )
            return payload
        except Exception as exc:
            self._log_audit(
                "tool_call",
                tool=name,
                client_id=CLIENT_ID,
                ok=False,
                channel="native",
                entrypoint="stdio",
                error=type(exc).__name__,
                error_code=_safe_error_code(exc),
            )
            return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}

    def handle(self, request: Any) -> dict[str, Any] | None:
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return _make_error(-32600, "Invalid Request", None)
        request_id = request.get("id")
        method = request.get("method")
        if not isinstance(method, str):
            return _make_error(-32600, "Invalid method", request_id)
        if "id" not in request:
            return None
        params = request.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _make_error(-32602, "Expected an object for params", request_id)

        if method == "initialize":
            version = params.get("protocolVersion")
            if version not in _LEGACY_PROTOCOL_VERSIONS:
                version = _LEGACY_PROTOCOL_VERSIONS[0]
            result: dict[str, Any] = {
                "protocolVersion": version,
                "serverInfo": {"name": SERVER_NAME, "version": __version__},
                "capabilities": CAPABILITIES,
            }
        elif method == "server/discover":
            result = {
                "supportedVersions": [_MODERN_PROTOCOL_VERSION, *_LEGACY_PROTOCOL_VERSIONS],
                "capabilities": CAPABILITIES,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            active = self._active_tool_names()
            result = {
                "tools": copy.deepcopy(
                    [item for item in _TOOL_DEFINITIONS if item["name"] in active]
                )
            }
        elif method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments")
            if arguments is None:
                arguments = {}
            if not isinstance(name, str) or name not in self._active_tool_names():
                return _make_error(-32602, "Unknown desktop tool", request_id)
            if not isinstance(arguments, dict):
                return _make_error(-32602, "Expected an object for arguments", request_id)
            result = self._call_tool(name, arguments)
        else:
            return _make_error(-32601, "Method not found", request_id)

        meta = params.get("_meta")
        if method == "server/discover" or (
            isinstance(meta, dict)
            and meta.get(_PROTOCOL_VERSION_META_KEY) == _MODERN_PROTOCOL_VERSION
        ):
            result = _modernize_result(method, result)
        return _make_result(result, request_id)

    def close(self) -> None:
        self._stop_event.set()
        reaper = self._reaper_thread
        if reaper is not None and reaper.is_alive():
            reaper.join(timeout=1.0)
        if self._computer_ops_loaded or "mcp4chatgpt.computer_ops" in sys.modules:
            computer_ops = sys.modules.get("mcp4chatgpt.computer_ops")
            if computer_ops is not None:
                computer_ops.stop_all_backends()


def main() -> None:
    stream = sys.stdout.buffer
    server = DesktopStdioServer()
    try:
        with redirect_stdout(sys.stderr):
            for line in sys.stdin.buffer:
                if not line.strip():
                    continue
                try:
                    request = json.loads(line)
                except (ValueError, RecursionError):
                    response: dict[str, Any] | None = _make_error(-32700, "Parse error", None)
                else:
                    response = server.handle(request)
                if response is not None:
                    stream.write(
                        json.dumps(response, ensure_ascii=False).encode("utf-8") + b"\n"
                    )
                    stream.flush()
    finally:
        server.close()


if __name__ == "__main__":
    main()
