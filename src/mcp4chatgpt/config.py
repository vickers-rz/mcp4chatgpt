from __future__ import annotations

import hmac
import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from .client_profiles import parse_static_client_profiles


def normalize_origin(raw: str) -> str:
    value = str(raw or "").strip()
    if not value:
        raise ValueError("Origin cannot be empty.")
    parsed = urlparse(value)
    scheme = parsed.scheme.lower()
    if (
        scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"Invalid origin (expected bare scheme://host[:port]): {value}")
    return f"{scheme}://{parsed.netloc.lower()}"


def _split_origins(value: str) -> tuple[str, ...]:
    origins: list[str] = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        normalized = normalize_origin(part)
        if normalized not in origins:
            origins.append(normalized)
    return tuple(origins)


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def _split_paths(value: str) -> list[Path]:
    paths: list[Path] = []
    for part in value.split(":"):
        part = part.strip()
        if part:
            paths.append(Path(part).expanduser().resolve())
    return paths


def _split_hosts(value: str) -> list[str]:
    hosts: list[str] = []
    for part in value.split(","):
        part = part.strip()
        if part:
            hosts.append(part.lower())
    return hosts


def _host_from_url(value: str) -> str:
    parsed = urlparse(value)
    return (parsed.hostname or "").lower()


def _static_clients(raw: str, legacy_token: str, secret: str) -> tuple[tuple[str, str], ...]:
    if not raw:
        return ()
    clients: dict[str, str] = {}
    used_tokens = {legacy_token, secret}
    for entry in raw.split(","):
        name, _, token = entry.strip().partition("=")
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) or name in clients
                or not re.fullmatch(r"[A-Za-z0-9_-]{32,}", token) or token in used_tokens):
            raise ValueError("MCP_STATIC_CLIENTS requires unique names and separate URL-safe tokens of at least 32 characters.")
        clients[name] = token
        used_tokens.add(token)
    return tuple(clients.items())


@dataclass(frozen=True)
class Config:
    public_base_url: str
    bind_host: str
    bind_port: int
    auth_secret: str
    allowed_roots: list[Path]
    co_te_path: Path
    data_dir: Path
    audit_log: Path
    firecrawl_api_key: str
    firecrawl_base_url: str
    brave_api_key: str
    brave_base_url: str
    open_webui_search_default_engine: str
    knowledge_roots: list[Path]
    knowledge_store_dir: Path
    tls_cert_path: str
    tls_key_path: str
    max_output_chars: int
    log_rotate_bytes: int
    log_retention_days: int
    allowed_hosts: list[str]
    local_auth_disabled: bool
    modern_protocol_enabled: bool
    ext_bridge_port: int
    ext_screenshot_dir: Path
    computer_mode: str = "off"
    computer_allowed_apps: tuple[str, ...] = ()
    computer_backend: str = "native"
    tool_exposure: str = "full"
    personal_full_access: bool = False
    static_mcp_token: str = field(default="", repr=False)
    static_mcp_clients: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    project_root: Path | None = None
    ui_apps_enabled: bool = True
    allowed_origins: tuple[str, ...] = ()
    static_client_profiles: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if self.personal_full_access and self.local_auth_disabled:
            raise ValueError(
                "MCP_LOCAL_AUTH_DISABLED cannot be combined with MCP_PERSONAL_FULL_ACCESS."
            )

    @property
    def static_auth_enabled(self) -> bool:
        return bool(self.static_mcp_token or self.static_mcp_clients)

    def static_principal(self, credential: str) -> str | None:
        candidate = credential.encode()
        if self.static_mcp_token and hmac.compare_digest(candidate, self.static_mcp_token.encode()):
            return "static-mcp"
        for name, token in self.static_mcp_clients:
            if hmac.compare_digest(candidate, token.encode()):
                return f"static-mcp:{name}"
        return None

    @property
    def mcp_url(self) -> str:
        return f"{self.public_base_url.rstrip('/')}/mcp"


def load_config() -> Config:
    project_root = Path(
        os.environ.get("MCP_PROJECT_ROOT", Path(__file__).resolve().parents[2])
    ).expanduser().resolve()
    _load_dotenv(project_root / ".env")

    data_dir = Path(os.environ.get("MCP_DATA_DIR", project_root / "data")).expanduser().resolve()
    knowledge_store = Path(
        os.environ.get("KNOWLEDGE_STORE_DIR", data_dir / "knowledge")
    ).expanduser().resolve()
    audit_log = Path(os.environ.get("MCP_AUDIT_LOG", project_root / "logs" / "audit.jsonl")).expanduser().resolve()

    secret = os.environ.get("MCP_AUTH_SECRET", "")
    if not secret or secret == "replace-with-a-long-random-secret":
        secret = secrets.token_urlsafe(32)
    static_mcp_token = os.environ.get("MCP_STATIC_TOKEN", "")
    if static_mcp_token and (
        not re.fullmatch(r"[A-Za-z0-9_-]{32,}", static_mcp_token) or static_mcp_token == secret
    ):
        raise ValueError("MCP_STATIC_TOKEN must be a separate URL-safe token of at least 32 characters.")
    default_co_te_path = project_root.parent / "codex_work_with_apps" / "co-te.py"

    public_base_url = os.environ.get("MCP_PUBLIC_BASE_URL", "http://127.0.0.1:8766").rstrip("/")
    bind_host = os.environ.get("MCP_BIND_HOST", "127.0.0.1")
    default_hosts = {
        "localhost",
        "127.0.0.1",
        "::1",
        bind_host.lower(),
        _host_from_url(public_base_url),
    }
    allowed_hosts = sorted(host for host in default_hosts if host)
    for host in _split_hosts(os.environ.get("MCP_ALLOWED_HOSTS", "")):
        if host not in allowed_hosts:
            allowed_hosts.append(host)

    ext_screenshot_dir = Path(
        os.environ.get("EXT_SCREENSHOT_DIR", data_dir / "screenshots")
    ).expanduser().resolve()
    computer_mode = os.environ.get("MCP_COMPUTER_MODE", "off").strip().lower()
    if computer_mode not in {"off", "observe", "interact"}:
        raise ValueError("MCP_COMPUTER_MODE must be off, observe, or interact")
    computer_allowed_apps = tuple(dict.fromkeys(
        app.strip() for app in os.environ.get("MCP_COMPUTER_ALLOWED_APPS", "").split(",") if app.strip()
    ))
    if computer_mode != "off" and not computer_allowed_apps:
        raise ValueError("MCP_COMPUTER_ALLOWED_APPS is required when computer mode is enabled")
    computer_backend = os.environ.get("MCP_COMPUTER_BACKEND", "auto").strip().lower()
    if computer_backend not in {"auto", "cua", "native"}:
        raise ValueError("MCP_COMPUTER_BACKEND must be auto, cua, or native")
    tool_exposure = os.environ.get("MCP_TOOL_EXPOSURE", "full").strip().lower()
    if tool_exposure not in {"full", "compact"}:
        raise ValueError("MCP_TOOL_EXPOSURE must be full or compact")
    personal_full_access = os.environ.get("MCP_PERSONAL_FULL_ACCESS", "").strip().lower() in {
        "1", "true", "yes", "on",
    }
    ui_apps_enabled = os.environ.get("MCP_UI_APPS_ENABLED", "true").strip().lower() in {
        "1", "true", "yes", "on",
    }
    allowed_origins = _split_origins(os.environ.get("MCP_ALLOWED_ORIGINS", ""))
    static_client_profiles = parse_static_client_profiles(
        os.environ.get("MCP_STATIC_CLIENT_PROFILES", "")
    )

    return Config(
        public_base_url=public_base_url,
        bind_host=bind_host,
        bind_port=int(os.environ.get("MCP_BIND_PORT", "8766")),
        auth_secret=secret,
        allowed_roots=_split_paths(os.environ.get("MCP_ALLOWED_ROOTS", str(Path.home() / "Documents"))),
        co_te_path=Path(os.environ.get("MCP_CO_TE_PATH", str(default_co_te_path))).expanduser().resolve(),
        data_dir=data_dir,
        audit_log=audit_log,
        firecrawl_api_key=os.environ.get("FIRECRAWL_API_KEY", ""),
        firecrawl_base_url=os.environ.get("FIRECRAWL_BASE_URL", "https://api.firecrawl.dev").rstrip("/"),
        brave_api_key=os.environ.get("BRAVE_SEARCH_API_KEY", ""),
        brave_base_url=os.environ.get("BRAVE_SEARCH_BASE_URL", "https://api.search.brave.com/res/v1").rstrip("/"),
        open_webui_search_default_engine=os.environ.get("OPEN_WEBUI_SEARCH_DEFAULT_ENGINE", "brave").strip().lower(),
        knowledge_roots=_split_paths(os.environ.get("KNOWLEDGE_ROOTS", str(Path.home() / "Documents"))),
        knowledge_store_dir=knowledge_store,
        tls_cert_path=os.environ.get("TLS_CERT_PATH", ""),
        tls_key_path=os.environ.get("TLS_KEY_PATH", ""),
        max_output_chars=int(os.environ.get("MCP_MAX_OUTPUT_CHARS", "50000")),
        log_rotate_bytes=int(os.environ.get("MCP_LOG_ROTATE_BYTES", str(20 * 1024 * 1024))),
        log_retention_days=int(os.environ.get("MCP_LOG_RETENTION_DAYS", "30")),
        allowed_hosts=allowed_hosts,
        local_auth_disabled=os.environ.get("MCP_LOCAL_AUTH_DISABLED", "").strip().lower() in {"1", "true", "yes", "on"},
        modern_protocol_enabled=os.environ.get("MCP_MODERN_PROTOCOL_ENABLED", "true").strip().lower()
        in {"1", "true", "yes", "on"},
        ext_bridge_port=int(os.environ.get("EXT_BRIDGE_PORT", "8765")),
        ext_screenshot_dir=ext_screenshot_dir,
        computer_mode=computer_mode,
        computer_allowed_apps=computer_allowed_apps,
        computer_backend=computer_backend,
        tool_exposure=tool_exposure,
        personal_full_access=personal_full_access,
        static_mcp_token=static_mcp_token,
        static_mcp_clients=_static_clients(os.environ.get("MCP_STATIC_CLIENTS", ""), static_mcp_token, secret),
        project_root=project_root,
        ui_apps_enabled=ui_apps_enabled,
        allowed_origins=allowed_origins,
        static_client_profiles=static_client_profiles,
    )
