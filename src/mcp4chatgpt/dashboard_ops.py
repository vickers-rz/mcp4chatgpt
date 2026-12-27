"""Read-only, principal-scoped dashboard aggregator for status_dashboard."""
from __future__ import annotations

import platform
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__, ext_bridge
from .client_profiles import profile_for_principal
from .config import Config
from .jobs import tool_api as job_tool_api
from .safety import redact, resolve_allowed_path
from .workspace import coding_tasks, worktree_tool_api
from .workspace.worktree_store import WorktreeStore


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clamp_limit(value: Any, default: int = 15) -> int:
    if value is None:
        return default
    if type(value) is not int or not 1 <= value <= 50:
        raise ValueError("limit must be an integer between 1 and 50.")
    return value


def _sanitize_downstream(raw_statuses: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for item in raw_statuses:
        entry = dict(item)
        if isinstance(entry.get("last_error"), str):
            entry["last_error"] = redact(entry["last_error"])
        if isinstance(entry.get("catalog_error"), str):
            entry["catalog_error"] = redact(entry["catalog_error"])
        sanitized.append(entry)
    return sanitized


def _sanitize_job(job: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(job)
    if isinstance(cleaned.get("command"), str):
        cleaned["command"] = redact(cleaned["command"])
    return cleaned


def _collect_jobs(
    config: Config,
    client_id: str,
    *,
    job_limit: int,
    job_id: str | None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, str | None, str | None]:
    try:
        listed = job_tool_api.list_jobs(config, {"limit": job_limit}, client_id)
        jobs = [_sanitize_job(item) for item in listed.get("jobs", []) if isinstance(item, dict)]
    except Exception as exc:
        return [], None, f"{type(exc).__name__}: {redact(str(exc))}", None

    selected_logs: dict[str, Any] | None = None
    logs_error: str | None = None
    if job_id:
        try:
            raw_logs = job_tool_api.logs(
                config,
                {"job_id": job_id, "stdout_offset": 0, "stderr_offset": 0, "max_bytes": 8192},
                client_id,
            )
            selected_logs = dict(raw_logs)
            for stream in ("stdout", "stderr"):
                chunk = selected_logs.get(stream)
                if isinstance(chunk, dict) and isinstance(chunk.get("text"), str):
                    selected_logs[stream] = {**chunk, "text": redact(chunk["text"])}
                elif isinstance(chunk, str):
                    selected_logs[stream] = redact(chunk)
        except Exception as exc:
            logs_error = f"{type(exc).__name__}: {redact(str(exc))}"
    return jobs, selected_logs, None, logs_error


def _collect_coding_tasks(
    config: Config,
    client_id: str,
    *,
    cwd: str | None,
    task_id: str | None,
    task_limit: int,
) -> tuple[list[dict[str, Any]], str | None]:
    store_root = Path(config.data_dir) / "managed-worktrees"
    tasks_dir = store_root / "tasks"
    if not tasks_dir.is_dir():
        return [], None

    try:
        principal_hash = worktree_tool_api._principal_hash(config, client_id)
        target_workspace_id: str | None = None
        if cwd:
            _repo, target_workspace_id = worktree_tool_api._workspace(config, cwd)
        validated_task_id = coding_tasks.validate_task_id(task_id) if task_id else None
    except Exception as exc:
        return [], f"{type(exc).__name__}: {redact(str(exc))}"

    store = WorktreeStore(store_root)
    candidates: list[dict[str, Any]] = []
    for path in tasks_dir.glob("*.json"):
        try:
            record = store._read_json(path)
        except Exception:
            continue
        if not isinstance(record, dict):
            continue
        scope = record.get("scope")
        if not isinstance(scope, dict) or scope.get("principal_hash") != principal_hash:
            continue
        if target_workspace_id is not None and scope.get("workspace_id") != target_workspace_id:
            continue
        record_task_id = record.get("task_id")
        if not isinstance(record_task_id, str):
            continue
        if validated_task_id is not None and record_task_id != validated_task_id:
            continue
        raw_repo = record.get("source_repo")
        if not isinstance(raw_repo, str) or not raw_repo:
            continue
        try:
            resolved_repo = resolve_allowed_path(raw_repo, config.allowed_roots, must_exist=True)
        except Exception:
            continue
        if not resolved_repo.is_dir():
            continue
        candidates.append(record)

    candidates.sort(
        key=lambda item: (str(item.get("updated_at", "")), str(item.get("task_id", ""))),
        reverse=True,
    )

    observed: list[dict[str, Any]] = []
    for record in candidates[:task_limit]:
        scope = record["scope"]
        rec_task_id = str(record["task_id"])
        rec_repo = Path(str(record["source_repo"]))
        try:
            item = coding_tasks.inspect_task(
                config,
                task_id=rec_task_id,
                repo=rec_repo,
                principal_hash=principal_hash,
                workspace_id=str(scope["workspace_id"]),
            )
            observed.append(item)
        except Exception as exc:
            observed.append(
                {
                    "task_id": rec_task_id,
                    "source_repo": str(rec_repo),
                    "state": str(record.get("state", "unknown")),
                    "base_commit": record.get("base_commit"),
                    "published_commit": record.get("published_commit"),
                    "integrated_source_commit": record.get("integrated_source_commit"),
                    "updated_at": record.get("updated_at"),
                    "inspect_error": f"{type(exc).__name__}: {redact(str(exc))}",
                }
            )
    return observed, None


def collect_dashboard(
    config: Config,
    args: dict[str, Any],
    client_id: str = "",
    *,
    downstream_manager: Any | None = None,
    server_instance_id: str = "",
    tool_catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Gather a read-only, principal-scoped snapshot of service health, jobs, and tasks."""
    cwd = args.get("cwd")
    if cwd is not None and (not isinstance(cwd, str) or not cwd.strip()):
        raise ValueError("cwd must be a non-empty string when provided.")
    task_id = args.get("task_id")
    if task_id is not None and (not isinstance(task_id, str) or not task_id.strip()):
        raise ValueError("task_id must be a non-empty string when provided.")
    job_id = args.get("job_id")
    if job_id is not None and (not isinstance(job_id, str) or not job_id.strip()):
        raise ValueError("job_id must be a non-empty string when provided.")

    job_limit = _clamp_limit(args.get("job_limit"), 15)
    task_limit = _clamp_limit(args.get("task_limit"), 15)

    downstream_statuses: list[dict[str, Any]] = []
    if downstream_manager is not None:
        try:
            raw = downstream_manager.get_status().get("downstream", [])
            if isinstance(raw, list):
                downstream_statuses = _sanitize_downstream(raw)
        except Exception as exc:
            downstream_statuses = [
                {
                    "id": "downstream_manager",
                    "name": "Downstream Manager",
                    "enabled": True,
                    "state": "degraded",
                    "tool_count": 0,
                    "last_error": f"{type(exc).__name__}: {redact(str(exc))}",
                }
            ]

    jobs, selected_job_logs, jobs_error, logs_error = _collect_jobs(
        config,
        client_id,
        job_limit=job_limit,
        job_id=job_id.strip() if isinstance(job_id, str) else None,
    )
    tasks, tasks_error = _collect_coding_tasks(
        config,
        client_id,
        cwd=cwd.strip() if isinstance(cwd, str) else None,
        task_id=task_id.strip() if isinstance(task_id, str) else None,
        task_limit=task_limit,
    )

    principal_label = client_id or ("local" if getattr(config, "local_auth_disabled", False) else "anonymous")
    profile_name = profile_for_principal(client_id, getattr(config, "static_client_profiles", ()))

    snapshot: dict[str, Any] = {
        "fetched_at": _iso_now(),
        "caller": {
            "principal": principal_label,
            "profile": profile_name,
        },
        "service": {
            "name": "mcp4chatgpt",
            "version": __version__,
            "mcp_url": config.mcp_url,
            "server_instance_id": server_instance_id,
            "personal_full_access": getattr(config, "personal_full_access", False),
            "ui_apps_enabled": getattr(config, "ui_apps_enabled", True),
            "allowed_roots": [str(root) for root in config.allowed_roots],
            "computer": {
                "mode": config.computer_mode,
                "backend": getattr(config, "computer_backend", "native"),
                "platform": platform.system(),
                "allowed_apps_count": len(config.computer_allowed_apps),
            },
            "tool_catalog": tool_catalog or {},
        },
        "chrome_extension": ext_bridge.connection_info(),
        "downstream": downstream_statuses,
        "jobs": jobs,
        "selected_job_logs": selected_job_logs,
        "coding_tasks": tasks,
        "filters": {
            "cwd": cwd.strip() if isinstance(cwd, str) else None,
            "task_id": task_id.strip() if isinstance(task_id, str) else None,
            "job_id": job_id.strip() if isinstance(job_id, str) else None,
            "job_limit": job_limit,
            "task_limit": task_limit,
        },
        "errors": {
            key: val
            for key, val in (("jobs", jobs_error), ("job_logs", logs_error), ("coding_tasks", tasks_error))
            if val
        },
    }
    return snapshot


def _task_validation_label(task: dict[str, Any]) -> str:
    if task.get("inspect_error"):
        return "inspect_error"
    validation = task.get("validation")
    if not validation:
        return "not_validated"
    if (
        task.get("validation_current") is False
        or (isinstance(validation, dict) and (
            validation.get("current") is False
            or validation.get("valid") is False
            or validation.get("stale") is True
        ))
    ):
        return "stale"
    if (
        task.get("validation_current") is True
        or (isinstance(validation, dict) and (
            validation.get("passed") is True
            or validation.get("ok") is True
            or validation.get("exit_code") == 0
        ))
    ):
        return "valid"
    if isinstance(validation, dict) and (validation.get("passed") is False or validation.get("ok") is False):
        return "failed"
    return "recorded"


def _truncate_line(text: str, limit: int = 240) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"


def format_dashboard_summary(snapshot: dict[str, Any]) -> str:
    """Render a concise plain-text summary for model/CLI content while structuredContent carries full JSON."""
    service = snapshot.get("service") or {}
    catalog = service.get("tool_catalog") or {}
    caller = snapshot.get("caller") or {}
    ext = snapshot.get("chrome_extension") or {}
    comp = service.get("computer") or {}

    svc_name = service.get("name") or "mcp4chatgpt"
    svc_ver = service.get("version") or "?"
    instance = service.get("server_instance_id") or "n/a"
    lines = [f"MCP4ChatGPT Status ({svc_name} v{svc_ver}, instance={instance})"]

    principal = caller.get("principal") or "unknown"
    profile = caller.get("profile") or "full"
    exposure = catalog.get("exposure") or "unknown"
    listed = catalog.get("listed_count")
    total = catalog.get("capability_count")
    cat_counts = f"{listed}/{total}" if listed is not None and total is not None else f"{total or '?'}"
    lines.append(f"Caller: {principal} (profile={profile}) | Catalog: {exposure} ({cat_counts} listed)")

    if ext.get("connected"):
        ext_ver = ext.get("version")
        ext_desc = f"connected (v{ext_ver})" if ext_ver else "connected"
    else:
        ext_desc = "disconnected"
    lines.append(
        f"Chrome bridge: {ext_desc} | Computer: {comp.get('mode') or 'off'} ({comp.get('backend') or 'native'})"
    )

    downstream = snapshot.get("downstream") or []
    if not downstream:
        lines.append("Downstream MCP: none")
    else:
        parts: list[str] = []
        for item in downstream:
            ds_id = item.get("id") or item.get("name") or "unknown"
            ds_state = item.get("state") or "unknown"
            ds_tools = item.get("tool_count", 0)
            ds_err = item.get("last_error") or item.get("catalog_error")
            suffix = f", err={_truncate_line(str(ds_err), 80)}" if ds_err else ""
            parts.append(f"{ds_id}={ds_state}({ds_tools} tools{suffix})")
        lines.append(f"Downstream MCP ({len(downstream)}): " + "; ".join(parts))

    tasks = snapshot.get("coding_tasks") or []
    if not tasks:
        lines.append("Coding tasks: 0 visible")
    else:
        lines.append(f"Coding tasks ({len(tasks)} visible):")
        for task in tasks[:8]:
            t_id = task.get("task_id") or "unknown"
            t_state = task.get("state") or "unknown"
            lines.append(f"  - {t_id}: state={t_state}, validation={_task_validation_label(task)}")
        if len(tasks) > 8:
            lines.append(f"  - … (+{len(tasks) - 8} more)")

    jobs = snapshot.get("jobs") or []
    if not jobs:
        lines.append("Local jobs: 0 visible")
    else:
        lines.append(f"Local jobs ({len(jobs)} visible):")
        for job in jobs[:8]:
            j_id = job.get("job_id") or "unknown"
            op_id = job.get("operation_id") or "n/a"
            j_state = job.get("state") or "unknown"
            orphan = " [orphaned]" if job.get("orphaned") else ""
            lines.append(f"  - {j_id} ({op_id}): state={j_state}{orphan}")
        if len(jobs) > 8:
            lines.append(f"  - … (+{len(jobs) - 8} more)")

    selected_logs = snapshot.get("selected_job_logs")
    if isinstance(selected_logs, dict):
        log_job_id = selected_logs.get("job_id") or "selected"
        lines.append(f"Selected job logs ({log_job_id}, redacted):")
        for stream in ("stdout", "stderr"):
            chunk = selected_logs.get(stream)
            raw_text = chunk.get("text", "") if isinstance(chunk, dict) else (chunk if isinstance(chunk, str) else "")
            safe_text = redact(raw_text) if raw_text else ""
            if safe_text.strip():
                lines.append(f"  {stream}: {_truncate_line(safe_text, 240)}")

    errors = snapshot.get("errors") or {}
    if errors:
        err_summary = "; ".join(f"{k}={_truncate_line( redact(str(v)), 120)}" for k, v in errors.items())
        lines.append(f"Errors: {err_summary}")

    return "\n".join(lines)
