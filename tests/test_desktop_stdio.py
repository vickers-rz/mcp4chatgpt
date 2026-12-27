from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

from mcp4chatgpt import computer_backend, computer_cua_backend, desktop_stdio
from mcp4chatgpt.tools import build_tools


ROOT = Path(__file__).resolve().parents[1]
START_SH = ROOT / "deploy" / "antigravity" / "mcp4chatgpt-desktop" / "scripts" / "start.sh"


def test_desktop_stdio_startup_and_list_imports_stay_lightweight() -> None:
    code = r"""
import json, sys
from mcp4chatgpt.desktop_stdio import DesktopStdioServer

server = DesktopStdioServer()
try:
    init = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
    ping = server.handle({"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}})
    disc = server.handle({"jsonrpc": "2.0", "id": 3, "method": "server/discover", "params": {}})
    listed = server.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}})
    notif = server.handle({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
finally:
    server.close()

forbidden = [
    "mcp4chatgpt.tools",
    "mcp4chatgpt.server",
    "mcp4chatgpt.config",
    "mcp4chatgpt.terminal_ops",
    "mcp4chatgpt.computer_ops",
    "mcp4chatgpt.computer_backend",
    "mcp4chatgpt.computer_cua_backend",
    "mcp4chatgpt.pdf_ops",
    "mcp4chatgpt.knowledge_ops",
    "mcp4chatgpt.downstream",
    "jsonschema",
    "fitz",
]
loaded_forbidden = [name for name in forbidden if name in sys.modules]
print(json.dumps({
    "init_ok": init["result"]["serverInfo"]["name"] == "mcp4chatgpt-desktop",
    "ping_ok": ping["result"] == {},
    "discover_version": disc["result"]["supportedVersions"][0],
    "discover_result_type": disc["result"]["resultType"],
    "tool_count": len(listed["result"]["tools"]),
    "notif_is_none": notif is None,
    "loaded_forbidden": loaded_forbidden,
}))
"""
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    completed = subprocess.run(
        [sys.executable, "-s", "-c", code],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    summary = json.loads(completed.stdout)
    assert summary["init_ok"] is True
    assert summary["ping_ok"] is True
    assert summary["discover_version"] == "2026-07-28"
    assert summary["discover_result_type"] == "complete"
    assert summary["tool_count"] == 14
    assert summary["notif_is_none"] is True
    assert summary["loaded_forbidden"] == []


def test_desktop_stdio_tool_definitions_match_canonical_tools() -> None:
    canonical = {
        tool.name: tool.definition(auth_required=False, ui_apps_enabled=False)
        for tool in build_tools(computer_mode="interact", ui_apps_enabled=False)
    }
    server = desktop_stdio.DesktopStdioServer()
    try:
        listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        stdio_tools = {item["name"]: item for item in listed["result"]["tools"]}
        assert set(stdio_tools) == desktop_stdio.ALLOWED_TOOLS
        assert len(stdio_tools) == 14
        for name, definition in stdio_tools.items():
            assert name in canonical, f"missing canonical tool {name}"
            assert definition == canonical[name], f"schema/metadata drift for {name}"

        for excluded in (
            "apple_notes_list_sqlite",
            "terminal_get_app_context",
            "app_write_text",
            "computer_request_permissions",
            "computer_list_displays",
            "computer_pointer_click",
            "capability_call",
            "ext_list_tabs",
        ):
            resp = server.handle({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": excluded, "arguments": {}},
            })
            assert resp["error"]["code"] == -32602
    finally:
        server.close()


def test_desktop_stdio_argument_validation_and_secret_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub_cote = tmp_path / "co-te.py"
    stub_cote.write_text(
        'def call_tool(name, arguments):\n'
        '    return {"content": [{"type": "text", "text": f"{name}:{arguments}"}]}\n',
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "\n".join([
            "MCP_AUTH_SECRET=super-secret-value",
            "MCP_STATIC_TOKEN=static-secret-value",
            "FIRECRAWL_API_KEY=fc-secret",
            "MCP_COMPUTER_MODE=observe",
            "MCP_COMPUTER_ALLOWED_APPS=com.apple.Terminal",
            f"MCP_CO_TE_PATH={stub_cote}",
        ]) + "\n",
        encoding="utf-8",
    )
    for key in (
        "MCP_AUTH_SECRET",
        "MCP_STATIC_TOKEN",
        "FIRECRAWL_API_KEY",
        "MCP_COMPUTER_MODE",
        "MCP_COMPUTER_ALLOWED_APPS",
        "MCP_CO_TE_PATH",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MCP_PROJECT_ROOT", str(tmp_path))

    cfg = desktop_stdio.load_desktop_config()
    assert cfg.computer_mode == "observe"
    assert cfg.computer_allowed_apps == ("com.apple.Terminal",)
    assert cfg.co_te_path == stub_cote.resolve()
    assert "MCP_AUTH_SECRET" not in os.environ
    assert "MCP_STATIC_TOKEN" not in os.environ
    assert "FIRECRAWL_API_KEY" not in os.environ

    server = desktop_stdio.DesktopStdioServer(cfg)
    try:
        invalid_calls = [
            ("computer_list_apps", {"limit": True}),
            ("computer_list_apps", {"limit": 1, "extra": "nope"}),
            ("app_get_context", {"app": "not_a_real_app"}),
            ("computer_press_key", {
                "app_id": "com.apple.Terminal",
                "window_id": "w1",
                "snapshot_id": "s1",
                "key": "F13",
            }),
            ("app_get_context", {}),
        ]
        for name, args in invalid_calls:
            resp = server.handle({
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": name, "arguments": args},
            })
            assert resp["result"]["isError"] is True
            assert "capability_arguments_invalid" in resp["result"]["content"][0]["text"]
    finally:
        server.close()


def test_start_sh_subprocess_stdout_hygiene_and_eof_exit(tmp_path: Path) -> None:
    stub_cote = tmp_path / "noisy_co_te.py"
    stub_cote.write_text(
        'print("NOISE_ON_STDOUT")\n'
        'def call_tool(name, arguments):\n'
        '    print("NOISE_ON_STDOUT")\n'
        '    return {"content": [{"type": "text", "text": "ok:stub"}]}\n',
        encoding="utf-8",
    )
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "terminal_list_supported_apps", "arguments": {}}},
    ]
    payload = "".join(json.dumps(req) + "\n" for req in requests)
    env = {
        **os.environ,
        "MCP4CHATGPT_ROOT": str(ROOT),
        "MCP_CO_TE_PATH": str(stub_cote),
        "MCP_AUDIT_LOG": str(tmp_path / "audit.jsonl"),
    }
    proc = subprocess.Popen(
        ["/bin/bash", str(START_SH)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    stdout, stderr = proc.communicate(payload, timeout=5)
    assert proc.returncode == 0
    lines = [line for line in stdout.splitlines() if line.strip()]
    assert len(lines) == 3
    parsed = [json.loads(line) for line in lines]
    assert [item["id"] for item in parsed] == [1, 2, 3]
    assert len(parsed[1]["result"]["tools"]) == 14
    assert parsed[2]["result"]["structuredContent"] == {"result": "ok:stub"}
    assert "NOISE_ON_STDOUT" not in stdout
    assert "NOISE_ON_STDOUT" in stderr


class _FakeProc:
    def __init__(self) -> None:
        self.pid = 999999
        self.stdin = None
        self.stdout = None
        self.terminated = False

    def poll(self) -> int | None:
        return 0 if self.terminated else None

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float = 0) -> int:
        self.terminated = True
        return 0

    def kill(self) -> None:
        self.terminated = True


def test_computer_backends_idle_reclamation_protects_45s_snapshot() -> None:
    # Native backend protection
    fake_native = _FakeProc()
    now = time.monotonic()
    with mock.patch.object(computer_backend, "_process", fake_native), \
         mock.patch.object(computer_backend, "_in_flight", 1), \
         mock.patch.object(computer_backend, "_last_activity_at", now - 300), \
         mock.patch.object(computer_backend, "_last_snapshot_at", now - 300):
        assert computer_backend.stop_if_idle(idle_seconds=10.0) is False
        assert fake_native.terminated is False

    with mock.patch.object(computer_backend, "_process", fake_native), \
         mock.patch.object(computer_backend, "_in_flight", 0), \
         mock.patch.object(computer_backend, "_last_activity_at", now - 20), \
         mock.patch.object(computer_backend, "_last_snapshot_at", now - 20):
        assert computer_backend.stop_if_idle(idle_seconds=10.0) is False
        assert fake_native.terminated is False

    with mock.patch.object(computer_backend, "_process", fake_native), \
         mock.patch.object(computer_backend, "_in_flight", 0), \
         mock.patch.object(computer_backend, "_last_activity_at", now - 120), \
         mock.patch.object(computer_backend, "_last_snapshot_at", now - 120):
        assert computer_backend.stop_if_idle(idle_seconds=10.0) is True
        assert fake_native.terminated is True

    # CUA backend protection
    fake_cua = _FakeProc()
    with mock.patch.object(computer_cua_backend, "_process", fake_cua), \
         mock.patch.object(computer_cua_backend, "_in_flight", 1), \
         mock.patch.object(computer_cua_backend, "_last_activity_at", now - 300), \
         mock.patch.dict(computer_cua_backend._snapshots, {}, clear=True), \
         mock.patch.object(computer_cua_backend.os, "killpg"):
        assert computer_cua_backend.stop_if_idle(idle_seconds=10.0) is False

    fresh_snap = {
        "cua-snapshot:fresh": {
            "app_id": "com.apple.Terminal",
            "window_id": "cua-window:abc",
            "created": now - 20,
            "elements": {},
            "binding": "b",
        }
    }
    with mock.patch.object(computer_cua_backend, "_process", fake_cua), \
         mock.patch.object(computer_cua_backend, "_in_flight", 0), \
         mock.patch.object(computer_cua_backend, "_last_activity_at", now - 20), \
         mock.patch.dict(computer_cua_backend._snapshots, fresh_snap, clear=True), \
         mock.patch.object(computer_cua_backend.os, "killpg") as killpg_mock:
        assert computer_cua_backend.stop_if_idle(idle_seconds=10.0) is False
        killpg_mock.assert_not_called()

    expired_snap = {
        "cua-snapshot:old": {
            "app_id": "com.apple.Terminal",
            "window_id": "cua-window:abc",
            "created": now - 60,
            "elements": {},
            "binding": "b",
        }
    }
    with mock.patch.object(computer_cua_backend, "_process", fake_cua), \
         mock.patch.object(computer_cua_backend, "_in_flight", 0), \
         mock.patch.object(computer_cua_backend, "_last_activity_at", now - 60), \
         mock.patch.dict(computer_cua_backend._snapshots, expired_snap, clear=True), \
         mock.patch.object(computer_cua_backend.os, "killpg") as killpg_mock:
        assert computer_cua_backend.stop_if_idle(idle_seconds=10.0) is True
        killpg_mock.assert_called_once_with(fake_cua.pid, 15)
