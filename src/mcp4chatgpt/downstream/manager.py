"""DownstreamMCPManager – orchestrates multiple downstream MCP clients.

Responsibilities:
  - Load downstream configs and start/stop clients
  - Aggregate downstream tools with namespace prefixes
  - Route namespaced tool calls to the correct downstream client
  - Report per-downstream health/status
  - Enforce allow/deny tool filtering
  - Provide fault isolation (one downstream failure doesn't affect others)
"""
from __future__ import annotations

import logging
import threading
from collections import Counter
from contextlib import ExitStack
from copy import deepcopy
from typing import Any

from .client import StdioMCPClient, StdioMCPClientError
from .http_client import HttpMCPClient
from .config import load_downstream_configs
from .models import (
    DownstreamConfig,
    DownstreamState,
    DownstreamStatus,
    DownstreamToolInfo,
)

log = logging.getLogger(__name__)

# Separator between namespace and original tool name
_NS_SEP = "__"


class DownstreamMCPManager:
    """Manages multiple downstream MCP server connections.

    Thread-safe for tool calls from the multi-threaded HTTP server.
    """

    def __init__(self) -> None:
        self._catalog_lock = threading.RLock()
        self._start_locks: dict[str, threading.Lock] = {}
        self._clients: dict[str, StdioMCPClient | HttpMCPClient] = {}
        self._configs: dict[str, DownstreamConfig] = {}
        self._tools: dict[str, DownstreamToolInfo] = {}  # namespaced_name -> info
        self._client_tokens: dict[str, Any] = {}
        self._catalog_seq: int = 0
        self._states: dict[str, DownstreamState] = {}
        self._errors: dict[str, str] = {}

    # ── Lifecycle ───────────────────────────────────────────────

    def start_all(self, project_root: "Path") -> None:  # noqa: F821
        """Load config and start all enabled downstream MCPs.

        Never raises – individual failures are captured as degraded state.
        """
        from pathlib import Path
        root = Path(project_root) if not isinstance(project_root, Path) else project_root

        configs = load_downstream_configs(root)
        if not configs:
            log.info("downstream manager: no downstream MCPs configured")
            return

        seen_namespaces: set[str] = set()
        for cfg in configs:
            self._start_locks.setdefault(cfg.id, threading.Lock())
            self._configs[cfg.id] = cfg
            if not cfg.enabled:
                self._states[cfg.id] = DownstreamState.STOPPED
                log.info("downstream manager: %r is disabled, skipping", cfg.id)
                continue
            if cfg.namespace in seen_namespaces:
                self._states[cfg.id] = DownstreamState.FAILED
                self._errors[cfg.id] = f"duplicate downstream namespace: {cfg.namespace}"
                log.error(
                    "downstream manager: %r duplicates namespace %r",
                    cfg.id, cfg.namespace,
                )
                continue
            seen_namespaces.add(cfg.namespace)

            if cfg.transport not in {"stdio", "http"}:
                self._states[cfg.id] = DownstreamState.FAILED
                self._errors[cfg.id] = f"unsupported transport: {cfg.transport}"
                log.warning(
                    "downstream manager: %r has unsupported transport %r",
                    cfg.id, cfg.transport,
                )
                continue
            if cfg.transport == "http" and (not cfg.url or not cfg.allow_tools):
                self._states[cfg.id] = DownstreamState.FAILED
                self._errors[cfg.id] = "http downstream requires url and explicit allow_tools"
                continue
            if cfg.transport == "stdio" and not cfg.command:
                self._states[cfg.id] = DownstreamState.DEGRADED
                self._errors[cfg.id] = "enabled stdio downstream requires a command"
                log.warning("downstream manager: %r has no command", cfg.id)
                continue

            if cfg.lazy_start:
                self._states[cfg.id] = DownstreamState.DEFERRED
                log.info("downstream manager: %r deferred until tool discovery/use", cfg.id)
                continue

            self._start_one(cfg)

    def _start_one(self, cfg: DownstreamConfig) -> None:
        """Start once, serializing concurrent lazy-start requests."""
        with self._start_locks.setdefault(cfg.id, threading.Lock()):
            existing = self._clients.get(cfg.id)
            state = self._states.get(cfg.id)
            retry_startup = state == DownstreamState.DEGRADED and existing is None
            if cfg.lazy_start and state != DownstreamState.DEFERRED and not retry_startup:
                return
            if existing is not None and existing.is_running:
                self._states[cfg.id] = DownstreamState.RUNNING
                return
            self._start_one_unlocked(cfg)

    def _start_one_unlocked(self, cfg: DownstreamConfig) -> None:
        """Start a single downstream MCP. Captures errors, never raises."""
        self._states[cfg.id] = DownstreamState.STARTING
        try:
            client = (HttpMCPClient(
                downstream_id=cfg.id, url=cfg.url,
                bearer_token_env=cfg.bearer_token_env, call_timeout=cfg.call_timeout,
            ) if cfg.transport == "http" else StdioMCPClient(
                downstream_id=cfg.id, command=cfg.command, args=cfg.args,
                cwd=cfg.cwd or None, env=cfg.env or None,
                startup_timeout=cfg.startup_timeout, call_timeout=cfg.call_timeout,
            ))
            client.start()

            with self._catalog_lock:
                self._clients[cfg.id] = client
                self._states[cfg.id] = DownstreamState.RUNNING
                self._errors.pop(cfg.id, None)
                self._register_tools(cfg, client)
                if hasattr(client, "catalog_token"):
                    self._client_tokens[cfg.id] = client.catalog_token()

            log.info(
                "downstream manager: %r started (pid=%s, tools=%d)",
                cfg.id, client.pid, len(client.tools),
            )

        except Exception as exc:
            # An optional downstream failure degrades only that integration;
            # the MCP4ChatGPT core and other channels remain available.
            self._states[cfg.id] = DownstreamState.DEGRADED
            self._errors[cfg.id] = str(exc)[:1000]
            log.error(
                "downstream manager: %r failed to start: %s",
                cfg.id, exc,
            )

    def _register_tools(
        self, cfg: DownstreamConfig, client: StdioMCPClient | HttpMCPClient,
    ) -> None:
        """Register downstream tools with namespace prefix and filtering."""
        replacement: dict[str, DownstreamToolInfo] = {}
        if isinstance(client, HttpMCPClient):
            instance_id, tools = client.cached_catalog_snapshot()
        else:
            instance_id, tools = client.catalog_snapshot()
        for tool in tools:
            original_name = tool.get("name", "")
            if not original_name:
                continue

            # Apply allow/deny filtering
            if cfg.allow_tools is not None:
                if original_name not in cfg.allow_tools:
                    log.debug(
                        "downstream %s: tool %r filtered by allow_tools",
                        cfg.id, original_name,
                    )
                    continue
            if cfg.deny_tools is not None:
                if original_name in cfg.deny_tools:
                    log.debug(
                        "downstream %s: tool %r filtered by deny_tools",
                        cfg.id, original_name,
                    )
                    continue

            namespaced = f"{cfg.namespace}{_NS_SEP}{original_name}"

            info = DownstreamToolInfo(
                original_name=original_name,
                namespaced_name=namespaced,
                description=tool.get("description", ""),
                input_schema=tool.get("inputSchema", {}),
                downstream_id=cfg.id,
                annotations=tool.get("annotations") if isinstance(tool.get("annotations"), dict) else None,
                output_schema=tool.get("outputSchema") if isinstance(tool.get("outputSchema"), dict) else None,
                backend_instance_id=instance_id,
            )
            replacement[namespaced] = info
        with self._catalog_lock:
            updated = {
                name: info for name, info in self._tools.items()
                if info.downstream_id != cfg.id
            } | replacement
            if updated != self._tools:
                self._tools = updated
                self._catalog_seq += 1

    def stop_all(self, timeout: float = 15.0) -> None:
        """Stop started downstreams; deferred ones need no process cleanup."""
        with ExitStack() as locks:
            for lock in self._start_locks.values():
                locks.enter_context(lock)
            for ds_id, client in list(self._clients.items()):
                log.info("downstream manager: stopping %r", ds_id)
                self._states[ds_id] = DownstreamState.STOPPING
                try:
                    client.stop(timeout=timeout)
                except Exception as exc:
                    log.warning(
                        "downstream manager: error stopping %r: %s", ds_id, exc
                    )
                    self._states[ds_id] = DownstreamState.DEGRADED
                    self._errors[ds_id] = f"shutdown failed: {exc}"[:1000]
                else:
                    self._states[ds_id] = DownstreamState.STOPPED

            for ds_id, cfg in self._configs.items():
                if cfg.lazy_start and ds_id not in self._clients:
                    self._states[ds_id] = DownstreamState.STOPPED

            with self._catalog_lock:
                if self._tools:
                    self._catalog_seq += 1
                self._clients.clear()
                self._client_tokens.clear()
                self._tools.clear()

    # ── Tool aggregation ────────────────────────────────────────

    def activate_lazy(self, target: str = "", *, query: str = "") -> None:
        """Activate only an explicitly targeted deferred integration."""
        import re

        target = target.strip().casefold()
        query = query.casefold()
        for cfg in self._configs.values():
            if not cfg.enabled or not cfg.lazy_start:
                continue
            ids = (cfg.id.casefold(), cfg.namespace.casefold())
            matched = any(target in (key, "downstream:" + key) or target.startswith(key + _NS_SEP) for key in ids)
            if not target and query:
                matched = any(re.search(r"(?<![a-z0-9])" + re.escape(key) + r"(?![a-z0-9])", query) for key in ids)
            if matched:
                self._start_one(cfg)

    def activate_all_lazy(self) -> None:
        for cfg in self._configs.values():
            if cfg.enabled and cfg.lazy_start:
                self._start_one(cfg)

    def sync_catalog(self, *, start_lazy: bool = False) -> int:
        """Synchronize changed client catalogs and return the monotonic catalog sequence."""
        if start_lazy:
            self.activate_all_lazy()

        with self._catalog_lock:
            for ds_id, client in self._clients.items():
                cfg = self._configs.get(ds_id)
                if cfg is None:
                    continue
                try:
                    token = client.catalog_token() if hasattr(client, "catalog_token") else None
                    if token is None or self._client_tokens.get(ds_id) != token:
                        self._register_tools(cfg, client)
                        if token is not None:
                            self._client_tokens[ds_id] = token
                except Exception as exc:
                    self._states[ds_id] = DownstreamState.DEGRADED
                    self._errors[ds_id] = f"catalog_refresh_failed:{type(exc).__name__}"
                    self._client_tokens.pop(ds_id, None)
                    filtered = {
                        name: info for name, info in self._tools.items()
                        if info.downstream_id != ds_id
                    }
                    if filtered != self._tools:
                        self._tools = filtered
                        self._catalog_seq += 1
            return self._catalog_seq

    def get_tools(self, *, start_lazy: bool = False) -> list[DownstreamToolInfo]:
        """Return registered tools, optionally starting deferred integrations.

        The default is deliberately non-starting so process startup and health
        reporting never launch lazy children. Tool-catalog requests opt in.
        """
        self.sync_catalog(start_lazy=start_lazy)
        with self._catalog_lock:
            return deepcopy(list(self._tools.values()))

    def has_tool(self, namespaced_name: str) -> bool:
        """Check if a namespaced tool name belongs to a downstream."""
        with self._catalog_lock:
            return namespaced_name in self._tools

    def call_tool(
        self, namespaced_name: str, arguments: dict[str, Any],
        *, expected_tool: DownstreamToolInfo | None = None,
    ) -> dict[str, Any]:
        """Route a tool call to the appropriate downstream client.

        Returns the raw MCP result from the downstream server.
        Raises StdioMCPClientError on failure.
        """
        self.activate_lazy(namespaced_name)
        if "get_tools" in self.__dict__:
            self.get_tools()
        else:
            self.sync_catalog()
        with self._catalog_lock:
            info = self._tools.get(namespaced_name)
            if (expected_tool is not None and info is not None
                    and info.backend_instance_id != expected_tool.backend_instance_id):
                raise StdioMCPClientError("capability_backend_changed")
            if expected_tool is not None and info != expected_tool:
                raise StdioMCPClientError("capability_definition_changed")
            client = self._clients.get(info.downstream_id) if info else None
        if info is None:
            raise StdioMCPClientError(
                f"Unknown downstream tool: {namespaced_name}"
            )

        if client is None:
            raise StdioMCPClientError(
                f"Downstream {info.downstream_id!r} is not running"
            )

        if not client.is_running:
            self._states[info.downstream_id] = DownstreamState.DEGRADED
            detail = client.transport_error or "downstream process/transport is unavailable"
            self._errors[info.downstream_id] = detail[:1000]
            raise StdioMCPClientError(
                f"Downstream {info.downstream_id!r} is unavailable: {detail}"
            )

        cfg = self._configs.get(info.downstream_id)
        if cfg is not None and info.original_name == "capability_call" and cfg.transport == "http":
            target = arguments.get("name") if isinstance(arguments, dict) else None
            if target not in (cfg.allow_capability_targets or []):
                raise StdioMCPClientError("capability_target_not_allowed")
        try:
            if isinstance(client, StdioMCPClient):
                return client.call_tool(info.original_name, arguments,
                                        expected_instance_id=info.backend_instance_id)
            return client.call_tool(info.original_name, arguments,
                                    expected_instance_id=info.backend_instance_id)
        except StdioMCPClientError as exc:
            # A single tool-level JSON-RPC error does not necessarily mean the
            # process is unhealthy.  Mark degraded only when the process died.
            if not client.is_running:
                self._states[info.downstream_id] = DownstreamState.DEGRADED
                self._errors[info.downstream_id] = str(exc)[:1000]
            raise

    # ── Health / status ─────────────────────────────────────────

    def get_status(self) -> dict[str, Any]:
        """Return aggregated status for all downstream MCPs."""
        self.sync_catalog()
        with self._catalog_lock:
            tool_counts = Counter(t.downstream_id for t in self._tools.values())
        statuses: list[dict[str, Any]] = []
        for ds_id, cfg in self._configs.items():
            client = self._clients.get(ds_id)
            state = self._states.get(ds_id, DownstreamState.STOPPED)
            if client is not None and state == DownstreamState.RUNNING and not client.is_running:
                state = DownstreamState.DEGRADED
                self._states[ds_id] = state
                self._errors[ds_id] = (
                    client.transport_error or "downstream process/transport is unavailable"
                )[:1000]
            last_error = self._errors.get(ds_id)
            if isinstance(client, HttpMCPClient) and client.transport_error:
                state = DownstreamState.DEGRADED
                last_error = client.transport_error
            status = DownstreamStatus(
                id=ds_id,
                name=cfg.name,
                configured=True,
                enabled=cfg.enabled,
                state=state,
                pid=client.pid if client else None,
                tool_count=tool_counts.get(ds_id, 0),
                last_error=last_error,
                started_at=client.started_at if client else None,
            )
            record = status.to_dict()
            if client is not None and client.catalog_error:
                record["catalog_error"] = client.catalog_error
            statuses.append(record)

        return {"downstream": statuses}

    def is_downstream_tool(self, name: str) -> bool:
        """Check if a tool name looks like a downstream-namespaced tool."""
        with self._catalog_lock:
            return _NS_SEP in name and name in self._tools

    # ── Namespace helpers ───────────────────────────────────────

    @staticmethod
    def parse_namespace(namespaced_name: str) -> tuple[str, str] | None:
        """Split 'namespace__tool_name' into (namespace, tool_name)."""
        if _NS_SEP not in namespaced_name:
            return None
        parts = namespaced_name.split(_NS_SEP, 1)
        if len(parts) != 2 or not parts[0] or not parts[1]:
            return None
        return (parts[0], parts[1])
