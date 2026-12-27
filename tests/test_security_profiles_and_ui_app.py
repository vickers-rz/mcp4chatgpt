from __future__ import annotations

import hashlib
import json
import subprocess
import threading
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path

import pytest

from mcp4chatgpt import client_profiles, ui_resources
from mcp4chatgpt.audit import AuditLogger
from mcp4chatgpt.config import Config, normalize_origin
from mcp4chatgpt.jobs import tool_api as job_tool_api
from mcp4chatgpt.server import create_server
from mcp4chatgpt.tools import ToolRegistry
from mcp4chatgpt.workspace import coding_task_tool_api
from test_core import make_config


def _http_request(
    url: str,
    *,
    method: str = "POST",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()
        finally:
            exc.close()


def _mcp_post(
    url: str,
    payload: dict,
    *,
    token: str | None = None,
    content_type: str = "application/json",
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], dict]:
    headers = {"Content-Type": content_type, **(extra_headers or {})}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    status, resp_headers, body = _http_request(
        url,
        method="POST",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
    )
    return status, resp_headers, json.loads(body.decode("utf-8") or "{}")


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.test"], check=True)
    (repo / "app.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_config_forbids_full_access_with_local_auth_disabled(tmp_path):
    base = make_config(tmp_path)
    with pytest.raises(ValueError, match="MCP_LOCAL_AUTH_DISABLED"):
        replace(base, personal_full_access=True, local_auth_disabled=True)


def test_origin_normalization_and_profile_parsing():
    assert normalize_origin("HTTPS://Example.TEST/") == "https://example.test"
    with pytest.raises(ValueError):
        normalize_origin("https://example.test/path")
    with pytest.raises(ValueError):
        normalize_origin("javascript:alert(1)")

    parsed = client_profiles.parse_static_client_profiles(
        "antigravity-local=antigravity_local, antigravity-https=antigravity, default=probe"
    )
    assert client_profiles.profile_for_principal("static-mcp:antigravity-local", parsed) == "antigravity_local"
    assert client_profiles.profile_for_principal("static-mcp:antigravity-https", parsed) == "antigravity"
    assert client_profiles.profile_for_principal("static-mcp:other", parsed) == "probe"
    assert client_profiles.profile_for_principal("static-mcp", parsed) == "probe"
    assert client_profiles.profile_for_principal("oauth-client-1", parsed) == "full"
    assert len(client_profiles.ANTIGRAVITY_TOOLS) == 23
    assert len(client_profiles.ANTIGRAVITY_LOCAL_EXT_TOOLS) == 11
    assert len(client_profiles.ANTIGRAVITY_LOCAL_TOOLS) == 34

    with pytest.raises(ValueError):
        client_profiles.parse_static_client_profiles("bad=unknown_profile")
    with pytest.raises(ValueError):
        client_profiles.parse_static_client_profiles("dup=probe,dup=full")


def test_transport_blocks_simple_content_type_and_untrusted_origin(tmp_path):
    config = replace(
        make_config(tmp_path),
        public_base_url="https://mcp.example.test",
        allowed_hosts=["127.0.0.1", "localhost", "mcp.example.test"],
        allowed_origins=("https://trusted.example",),
        local_auth_disabled=True,
    )
    server = create_server(config)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    mcp_url = f"http://{host}:{port}/mcp"
    try:
        status, headers, body = _mcp_post(
            mcp_url,
            {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}},
            content_type="text/plain",
        )
        assert status == 415
        assert body["error"] == "unsupported_media_type"
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["x-frame-options"] == "DENY"
        assert headers["cache-control"] == "no-store"

        for bad_origin in ("https://evil.example", "null"):
            status, headers, body = _mcp_post(
                mcp_url,
                {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}},
                extra_headers={"Origin": bad_origin},
            )
            assert status == 403
            assert body["error"] == "forbidden_origin"
            assert headers["cache-control"] == "no-store"

            get_status, _, _ = _http_request(
                mcp_url,
                method="GET",
                headers={"Origin": bad_origin},
            )
            assert get_status == 403

        for good_origin in (None, "https://trusted.example", "https://mcp.example.test"):
            extra = {"Origin": good_origin} if good_origin else None
            status, headers, body = _mcp_post(
                mcp_url,
                {"jsonrpc": "2.0", "id": 3, "method": "ping", "params": {}},
                extra_headers=extra,
            )
            assert status == 200
            assert body["result"] == {}
            assert headers["x-content-type-options"] == "nosniff"
            assert headers["x-frame-options"] == "DENY"
            assert headers["cache-control"] == "no-store"

        status, headers, body = _mcp_post(
            mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "ping",
                "params": {
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientCapabilities": {},
                    }
                },
            },
            extra_headers={
                "MCP-Protocol-Version": "2026-07-28",
                "Mcp-Method": "ping",
            },
        )
        assert status == 200
        assert body["result"]["resultType"] == "complete"

        auth_status, auth_headers, _ = _http_request(
            f"http://{host}:{port}/oauth/authorize?client_id=c1",
            method="GET",
        )
        assert auth_status == 200
        assert auth_headers["x-content-type-options"] == "nosniff"
        assert auth_headers["x-frame-options"] == "DENY"
        assert auth_headers["cache-control"] == "no-store"
        assert auth_headers["referrer-policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in auth_headers["content-security-policy"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_per_principal_profiles_enforce_list_and_call_boundaries(tmp_path):
    probe_token = "p" * 40
    agy_token = "a" * 40
    admin_token = "m" * 40
    config = replace(
        make_config(tmp_path),
        static_mcp_clients=(
            ("probe-client", probe_token),
            ("agy-client", agy_token),
            ("admin-client", admin_token),
        ),
        static_client_profiles=(
            ("probe-client", "probe"),
            ("agy-client", "antigravity"),
        ),
        tool_exposure="compact",
    )
    server = create_server(config)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    mcp_url = f"http://{host}:{port}/mcp"
    try:
        _, _, probe_list = _mcp_post(
            mcp_url, {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, token=probe_token
        )
        assert {t["name"] for t in probe_list["result"]["tools"]} == {"server_info", "status_dashboard"}

        _, _, agy_list = _mcp_post(
            mcp_url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, token=agy_token
        )
        agy_names = {t["name"] for t in agy_list["result"]["tools"]}
        assert agy_names == client_profiles.ANTIGRAVITY_TOOLS
        assert "local_run_command" not in agy_names
        assert "capability_call" not in agy_names

        for call_name, call_args in (
            ("local_run_command", {"command": "echo nope"}),
            ("MCP4ChatGPT.local_run_command", {"command": "echo nope"}),
            ("capability_call", {"name": "local_run_command", "arguments": {"command": "echo nope"}}),
        ):
            _, _, err_resp = _mcp_post(
                mcp_url,
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": call_name, "arguments": call_args}},
                token=agy_token,
            )
            assert "error" in err_resp
            assert "capability_not_allowed" in err_resp["error"]["message"]

        _, _, ok_resp = _mcp_post(
            mcp_url,
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "knowledge_list_sources", "arguments": {}}},
            token=agy_token,
        )
        assert "result" in ok_resp

        _, _, admin_list = _mcp_post(
            mcp_url, {"jsonrpc": "2.0", "id": 5, "method": "tools/list", "params": {}}, token=admin_token
        )
        admin_names = {t["name"] for t in admin_list["result"]["tools"]}
        assert "capability_call" in admin_names
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_status_dashboard_ui_resource_scoping_staleness_and_rollback(tmp_path):
    alice_token = "1" * 40
    bob_token = "2" * 40
    config = replace(
        make_config(tmp_path),
        static_mcp_clients=(("alice", alice_token), ("bob", bob_token)),
        static_client_profiles=(("alice", "full"), ("bob", "antigravity")),
    )
    repo = config.allowed_roots[0] / "demo-repo"
    _init_git_repo(repo)

    registry = ToolRegistry(config, AuditLogger(config.audit_log))
    tool_def = registry.tools["status_dashboard"].definition(auth_required=False)
    assert tool_def["_meta"]["ui"]["resourceUri"] == ui_resources.STATUS_DASHBOARD_URI
    assert tool_def["_meta"]["ui/resourceUri"] == ui_resources.STATUS_DASHBOARD_URI
    entrypoints = tool_def["_meta"]["com.google.antigravity/ui"]["entrypoints"]
    assert {item["type"] for item in entrypoints} == {"aux_pane", "global"}

    resources = registry.list_tool_resources()["resources"]
    ui_entry = next(item for item in resources if item["uri"] == ui_resources.STATUS_DASHBOARD_URI)
    assert ui_entry["mimeType"] == ui_resources.MCP_APP_MIME_TYPE
    ui_doc = registry.read_tool_resource(ui_resources.STATUS_DASHBOARD_URI, auth_required=False)
    content_item = ui_doc["contents"][0]
    assert content_item["mimeType"] == ui_resources.MCP_APP_MIME_TYPE
    html = content_item["text"]
    assert len(html.encode("utf-8")) < 10 * 1024 * 1024
    assert '<meta name="color-scheme" content="light dark">' in html
    assert "innerHTML" not in html
    assert "localStorage" not in html
    assert "sessionStorage" not in html

    # Create a scoped job and coding task owned by alice.
    job = job_tool_api.start(
        config,
        {"operation_id": "dash-job-1", "command": "printf 'api_key=supersecret12345\\n'", "cwd": str(repo)},
        "static-mcp:alice",
    )
    job_id = job["job_id"]
    # Wait briefly for job to complete.
    import time
    for _ in range(40):
        status = job_tool_api.status(config, {"job_id": job_id}, "static-mcp:alice")
        if status.get("state") in {"succeeded", "failed", "cancelled"}:
            break
        time.sleep(0.1)

    task = coding_task_tool_api.create(
        config,
        {"task_id": "dash-task", "cwd": str(repo), "paths": ["app.txt"]},
        "static-mcp:alice",
    )
    before = coding_task_tool_api.read_file(
        config,
        {"task_id": "dash-task", "cwd": str(repo), "path": "app.txt"},
        "static-mcp:alice",
    )
    coding_task_tool_api.write_file(
        config,
        {
            "task_id": "dash-task",
            "cwd": str(repo),
            "path": "app.txt",
            "content": "v2\n",
            "overwrite": True,
            "expected_sha256": before["sha256"],
            "full_replace_token": before["full_replace_token"],
        },
        "static-mcp:alice",
    )
    coding_task_tool_api.validate(
        config,
        {"task_id": "dash-task", "cwd": str(repo), "operation_id": "val-1", "command": "true"},
        "static-mcp:alice",
    )
    # Modify validated task file so validation becomes stale.
    (Path(task["path"]) / "app.txt").write_text("v3\n", encoding="utf-8")

    alice_dash = registry.call_tool(
        "status_dashboard",
        {"cwd": str(repo), "job_id": job_id},
        "static-mcp:alice",
    )
    assert alice_dash["content"][0]["type"] == "text"
    summary_text = alice_dash["content"][0]["text"]
    assert "MCP4ChatGPT Status (" in summary_text
    assert "Caller: static-mcp:alice (profile=full)" in summary_text
    assert "dash-task: state=" in summary_text
    assert "validation=stale" in summary_text
    assert "supersecret12345" not in summary_text
    assert "[REDACTED]" in summary_text
    assert not summary_text.lstrip().startswith("{")
    alice_data = alice_dash["structuredContent"]
    assert alice_data["caller"] == {"principal": "static-mcp:alice", "profile": "full"}
    assert any(item["job_id"] == job_id for item in alice_data["jobs"])
    assert alice_data["selected_job_logs"] is not None
    stdout_text = alice_data["selected_job_logs"]["stdout"]["text"]
    assert "supersecret12345" not in stdout_text
    assert "[REDACTED]" in stdout_text
    assert len(alice_data["coding_tasks"]) == 1
    assert alice_data["coding_tasks"][0]["task_id"] == "dash-task"
    assert alice_data["coding_tasks"][0]["validation_current"] is False
    assert alice_data["coding_tasks"][0]["validation_status"] == "stale"

    # Verify ui_resources mtime/size cache invalidates cleanly when file changes.
    custom_html = tmp_path / "custom_dash.html"
    custom_html.write_text("<!doctype html><title>v1</title>", encoding="utf-8")
    monkeypatch_env = "MCP_STATUS_DASHBOARD_HTML"
    import os
    old_override = os.environ.get(monkeypatch_env)
    try:
        os.environ[monkeypatch_env] = str(custom_html)
        assert "v1" in ui_resources.read_resource(ui_resources.STATUS_DASHBOARD_URI)["contents"][0]["text"]
        custom_html.write_text("<!doctype html><title>v2-updated</title>", encoding="utf-8")
        assert "v2-updated" in ui_resources.read_resource(ui_resources.STATUS_DASHBOARD_URI)["contents"][0]["text"]
    finally:
        if old_override is None:
            os.environ.pop(monkeypatch_env, None)
        else:
            os.environ[monkeypatch_env] = old_override

    bob_dash = registry.call_tool("status_dashboard", {}, "static-mcp:bob")["structuredContent"]
    assert bob_dash["caller"] == {"principal": "static-mcp:bob", "profile": "antigravity"}
    assert bob_dash["jobs"] == []
    assert bob_dash["coding_tasks"] == []

    # Rollback switch disables both tool and ui:// resource cleanly.
    disabled_registry = ToolRegistry(replace(config, ui_apps_enabled=False), AuditLogger(tmp_path / "disabled.jsonl"))
    disabled_names = {t["name"] for t in disabled_registry.list_tools(auth_required=False)["tools"]}
    assert "status_dashboard" not in disabled_names
    disabled_resources = {r["uri"] for r in disabled_registry.list_tool_resources()["resources"]}
    assert ui_resources.STATUS_DASHBOARD_URI not in disabled_resources
    with pytest.raises(ValueError, match="Unknown UI resource"):
        disabled_registry.read_tool_resource(ui_resources.STATUS_DASHBOARD_URI, auth_required=False)


def test_resources_and_skills_enforce_principal_scoping_and_file_isolation(tmp_path):
    alice_token = "a" * 44
    bob_token = "b" * 44
    probe_token = "c" * 44
    agy_token = "d" * 44
    config = replace(
        make_config(tmp_path),
        static_mcp_clients=(
            ("alice", alice_token),
            ("bob", bob_token),
            ("probe", probe_token),
            ("agy", agy_token),
        ),
        static_client_profiles=(
            ("alice", "full"),
            ("bob", "full"),
            ("probe", "probe"),
            ("agy", "antigravity"),
        ),
    )
    secret_file = config.allowed_roots[0] / "alice-only.txt"
    secret_file.write_text("alice confidential bytes", encoding="utf-8")

    server = create_server(config)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    mcp_url = f"http://{host}:{port}/mcp"
    try:
        # Alice (full) exposes a local file as a file:// -> mcp4chatgpt://files/<token> resource.
        _, _, expose_resp = _mcp_post(
            mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "local_expose_file", "arguments": {"path": str(secret_file)}},
            },
            token=alice_token,
        )
        file_uri = expose_resp["result"]["structuredContent"]["uri"]

        # Alice sees and reads her exposed file resource.
        _, _, alice_res = _mcp_post(
            mcp_url, {"jsonrpc": "2.0", "id": 2, "method": "resources/list", "params": {}}, token=alice_token
        )
        alice_uris = {item["uri"] for item in alice_res["result"]["resources"]}
        assert file_uri in alice_uris
        _, _, alice_read = _mcp_post(
            mcp_url,
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": file_uri}},
            token=alice_token,
        )
        assert "contents" in alice_read["result"]

        # Bob (also full, different principal) cannot list or read Alice's exposed file resource!
        _, _, bob_res = _mcp_post(
            mcp_url, {"jsonrpc": "2.0", "id": 4, "method": "resources/list", "params": {}}, token=bob_token
        )
        bob_uris = {item["uri"] for item in bob_res["result"]["resources"]}
        assert file_uri not in bob_uris
        _, _, bob_read = _mcp_post(
            mcp_url,
            {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": file_uri}},
            token=bob_token,
        )
        assert "error" in bob_read

        # Antigravity profile sees only its 23 tool resources + skill:// + ui://, never unpermitted tools or files.
        _, _, agy_res = _mcp_post(
            mcp_url, {"jsonrpc": "2.0", "id": 6, "method": "resources/list", "params": {}}, token=agy_token
        )
        agy_uris = {item["uri"] for item in agy_res["result"]["resources"]}
        assert file_uri not in agy_uris
        assert "mcp4chatgpt://tools/local_run_command" not in agy_uris
        assert "mcp4chatgpt://tools/read_webpage" in agy_uris
        assert ui_resources.STATUS_DASHBOARD_URI in agy_uris
        assert "skill://mcp4chatgpt/local-web-access/SKILL.md" in agy_uris

        for blocked_uri in (file_uri, "mcp4chatgpt://tools/local_run_command", "MCP4ChatGPT.local_run_command"):
            _, _, blocked = _mcp_post(
                mcp_url,
                {"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": blocked_uri}},
                token=agy_token,
            )
            assert "error" in blocked
            assert "capability_not_allowed" in blocked["error"]["message"]

        # Probe profile only sees server_info, status_dashboard, and ui:// (not local-web-access skill).
        _, _, probe_res = _mcp_post(
            mcp_url, {"jsonrpc": "2.0", "id": 8, "method": "resources/list", "params": {}}, token=probe_token
        )
        probe_uris = {item["uri"] for item in probe_res["result"]["resources"]}
        assert probe_uris == {
            "mcp4chatgpt://tools/server_info",
            "mcp4chatgpt://tools/status_dashboard",
            ui_resources.STATUS_DASHBOARD_URI,
        }
        _, _, probe_skills = _mcp_post(
            mcp_url, {"jsonrpc": "2.0", "id": 9, "method": "skills/list", "params": {}}, token=probe_token
        )
        assert probe_skills["result"]["skills"] == []
        _, _, probe_skill_get = _mcp_post(
            mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "skills/get",
                "params": {"uri": "skill://mcp4chatgpt/local-web-access/SKILL.md"},
            },
            token=probe_token,
        )
        assert "capability_not_allowed" in probe_skill_get["error"]["message"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_knowledge_descriptions_have_clear_routing_boundaries(tmp_path):
    registry = ToolRegistry(make_config(tmp_path), AuditLogger(tmp_path / "audit.jsonl"))
    for name in (
        "web_add_to_knowledge",
        "knowledge_add_source",
        "knowledge_list_sources",
        "knowledge_search",
        "knowledge_fetch",
        "knowledge_summarize",
        "knowledge_study_guide",
        "knowledge_quiz",
        "knowledge_flashcards",
    ):
        desc = registry.tools[name].description
        assert desc.startswith("Use when "), f"{name} description should start with 'Use when '"
        assert len(desc) >= 60, f"{name} description too terse: {desc!r}"


def test_antigravity_local_profile_allows_interactive_ext_but_blocks_host_exec(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_EXT_ASYNC_JOBS_ENABLED", "1")
    agy_remote_token = "r" * 40
    agy_local_token = "l" * 40
    config = replace(
        make_config(tmp_path),
        static_mcp_clients=(
            ("agy-remote", agy_remote_token),
            ("agy-local", agy_local_token),
        ),
        static_client_profiles=(
            ("agy-remote", "antigravity"),
            ("agy-local", "antigravity_local"),
        ),
        tool_exposure="compact",
        computer_mode="interact",
        computer_allowed_apps=("*",),
    )
    server = create_server(config)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    mcp_url = f"http://{host}:{port}/mcp"
    try:
        # Remote antigravity profile (23 tools) still blocks interactive ext_* tools.
        _, _, remote_list = _mcp_post(
            mcp_url, {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, token=agy_remote_token
        )
        assert {t["name"] for t in remote_list["result"]["tools"]} == client_profiles.ANTIGRAVITY_TOOLS
        for blocked_name, blocked_args in (
            ("ext_list_tabs", {}),
            ("ext_click_element", {"selector": "#btn"}),
            ("capability_call", {"name": "ext_click_element", "arguments": {"selector": "#btn"}}),
        ):
            _, _, err_resp = _mcp_post(
                mcp_url,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": blocked_name, "arguments": blocked_args}},
                token=agy_remote_token,
            )
            assert "error" in err_resp
            assert "capability_not_allowed" in err_resp["error"]["message"]

        # Local antigravity_local profile (34 tools) allows interactive ext_* admission
        # while still blocking shell/file/desktop/ext_start_js_job tools.
        _, _, local_list = _mcp_post(
            mcp_url, {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}}, token=agy_local_token
        )
        local_names = {t["name"] for t in local_list["result"]["tools"]}
        assert local_names == client_profiles.ANTIGRAVITY_LOCAL_TOOLS
        assert len(local_names) == 34

        for allowed_name, allowed_args in (
            ("ext_list_tabs", {}),
            ("ext_click_element", {"selector": "#btn"}),
        ):
            _, _, resp = _mcp_post(
                mcp_url,
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": allowed_name, "arguments": allowed_args}},
                token=agy_local_token,
            )
            assert "error" in resp
            assert "capability_not_allowed" not in resp["error"]["message"]
            assert "not connected" in resp["error"]["message"].lower() or "not running" in resp["error"]["message"].lower()

        for blocked_name, blocked_args in (
            ("local_run_command", {"command": "echo nope"}),
            ("local_write_file", {"path": str(tmp_path / "x.txt"), "content": "x"}),
            ("computer_click", {"app_id": "com.apple.Terminal", "window_id": "w1", "snapshot_id": "s1", "element_id": "e1"}),
            ("terminal_run_command", {"command": "echo nope"}),
            ("ext_start_js_job", {"code": "1+1"}),
        ):
            _, _, err_resp = _mcp_post(
                mcp_url,
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": blocked_name, "arguments": blocked_args}},
                token=agy_local_token,
            )
            assert "error" in err_resp
            assert "capability_not_allowed" in err_resp["error"]["message"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_antigravity_local_enforces_direct_loopback_and_rejects_proxy_or_remote(tmp_path, monkeypatch):
    from unittest import mock
    from mcp4chatgpt import desktop_stdio
    from mcp4chatgpt.oauth import issue_token, register_client, create_auth_redirect
    from urllib.parse import parse_qs, urlparse

    agy_remote_token = "r" * 40
    agy_local_token = "l" * 40
    gemini_full_token = "g" * 40
    config = replace(
        make_config(tmp_path),
        public_base_url="https://mcp.example.test",
        allowed_hosts=["127.0.0.1", "localhost", "::1", "mcp.example.test"],
        static_mcp_clients=(
            ("agy-remote", agy_remote_token),
            ("agy-local", agy_local_token),
            ("gemini-full", gemini_full_token),
        ),
        static_client_profiles=(
            ("agy-remote", "antigravity"),
            ("agy-local", "antigravity_local"),
            ("gemini-full", "full"),
        ),
        tool_exposure="compact",
    )
    reg = register_client(
        config,
        {
            "client_name": "ChatGPT Test",
            "redirect_uris": ["https://chatgpt.example/callback"],
            "token_endpoint_auth_method": "none",
        },
    )
    verifier = "v" * 64
    import base64 as _b64
    challenge = _b64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    redirect_url = create_auth_redirect(
        config,
        {
            "client_id": reg["client_id"],
            "redirect_uri": "https://chatgpt.example/callback",
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "s1",
        },
        config.auth_secret,
    )
    code = parse_qs(urlparse(redirect_url).query)["code"][0]
    oauth_token = issue_token(
        config,
        {
            "grant_type": "authorization_code",
            "client_id": reg["client_id"],
            "redirect_uri": "https://chatgpt.example/callback",
            "code": code,
            "code_verifier": verifier,
        },
    )["access_token"]

    server = create_server(config)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    mcp_url = f"http://{host}:{port}/mcp"
    gemini_url = f"http://{host}:{port}/gemini/mcp?mcp_token={agy_local_token}"
    gemini_full_url = f"http://{host}:{port}/gemini/mcp?mcp_token={gemini_full_token}"
    ping_req = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}
    try:
        # 1. Direct loopback without proxy headers succeeds for antigravity_local.
        status, _, body = _mcp_post(mcp_url, ping_req, token=agy_local_token)
        assert status == 200
        assert body["result"] == {}

        # 2. Every proxy/tunnel forwarding header, public Host, or non-loopback Origin is rejected with 403.
        rejected_header_sets = [
            {"X-Forwarded-For": "203.0.113.10"},
            {"X-Forwarded-Proto": "https"},
            {"X-Forwarded-Host": "mcp.example.test"},
            {"Forwarded": "for=203.0.113.10;proto=https"},
            {"X-Real-IP": "203.0.113.10"},
            {"CF-Connecting-IP": "203.0.113.10"},
            {"CF-RAY": "89abcdef-SJC"},
            {"True-Client-IP": "203.0.113.10"},
            {"Via": "1.1 proxy"},
            {"Host": "mcp.example.test"},
            {"Origin": "https://mcp.example.test"},
        ]
        for extra in rejected_header_sets:
            st, hdrs, err_body = _mcp_post(
                mcp_url, ping_req, token=agy_local_token, extra_headers=extra
            )
            assert st == 403, f"expected 403 for {extra}, got {st}"
            assert err_body["error"] == "loopback_only_profile"
            assert hdrs["cache-control"] == "no-store"
            assert "www-authenticate" not in hdrs

        # GET /mcp and POST /gemini/mcp with proxy headers are also rejected with 403.
        get_st, _, get_raw = _http_request(
            mcp_url,
            method="GET",
            headers={
                "Authorization": f"Bearer {agy_local_token}",
                "X-Forwarded-For": "203.0.113.10",
            },
        )
        assert get_st == 403
        assert json.loads(get_raw.decode())["error"] == "loopback_only_profile"

        gem_st, _, gem_err = _mcp_post(
            gemini_url,
            ping_req,
            extra_headers={"CF-Connecting-IP": "203.0.113.10"},
        )
        assert gem_st == 403
        assert gem_err["error"] == "loopback_only_profile"

        # 3. Non-loopback peer IP (e.g. LAN client hitting 0.0.0.0:8766 with Host: 127.0.0.1) is rejected with 403.
        with mock.patch("mcp4chatgpt.server._is_loopback_ip", return_value=False):
            lan_st, _, lan_err = _mcp_post(mcp_url, ping_req, token=agy_local_token)
            assert lan_st == 403
            assert lan_err["error"] == "loopback_only_profile"

        # 4. Remote HTTPS antigravity (23 tools), ChatGPT OAuth, and Gemini full continue to work via proxy/tunnel!
        proxy_headers = {
            "Host": "mcp.example.test",
            "X-Forwarded-For": "203.0.113.10",
            "X-Forwarded-Proto": "https",
            "CF-Connecting-IP": "203.0.113.10",
        }
        r_st, _, r_list = _mcp_post(
            mcp_url,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            token=agy_remote_token,
            extra_headers=proxy_headers,
        )
        assert r_st == 200
        assert {t["name"] for t in r_list["result"]["tools"]} == client_profiles.ANTIGRAVITY_TOOLS

        o_st, _, o_ping = _mcp_post(
            mcp_url,
            ping_req,
            token=oauth_token,
            extra_headers=proxy_headers,
        )
        assert o_st == 200
        assert o_ping["result"] == {}

        gf_st, _, gf_ping = _mcp_post(
            gemini_full_url,
            ping_req,
            extra_headers=proxy_headers,
        )
        assert gf_st == 200
        assert gf_ping["result"] == {}

        # Audit records rejections without leaking the raw token.
        audit_text = config.audit_log.read_text(encoding="utf-8")
        assert agy_local_token not in audit_text
        assert '"mcp_transport_rejected"' in audit_text
        assert '"loopback_only_profile"' in audit_text
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)

    # 5. Verify template tool allowlists stay in lockstep with server profiles (34 / 23 / 14).
    repo_root = Path(__file__).resolve().parents[1]
    local_tpl = json.loads(
        (repo_root / "deploy" / "antigravity" / "mcp4chatgpt-local" / "mcp_config.json").read_text(encoding="utf-8")
    )
    https_tpl = json.loads(
        (repo_root / "deploy" / "antigravity" / "mcp4chatgpt-https" / "mcp_config.json").read_text(encoding="utf-8")
    )
    desktop_tpl = json.loads(
        (repo_root / "deploy" / "antigravity" / "mcp4chatgpt-desktop" / "mcp_config.json").read_text(encoding="utf-8")
    )
    assert set(local_tpl["mcpServers"]["gateway"]["enabledTools"]) == client_profiles.ANTIGRAVITY_LOCAL_TOOLS
    assert len(local_tpl["mcpServers"]["gateway"]["enabledTools"]) == 34
    assert set(https_tpl["mcpServers"]["gateway"]["enabledTools"]) == client_profiles.ANTIGRAVITY_TOOLS
    assert len(https_tpl["mcpServers"]["gateway"]["enabledTools"]) == 23
    assert set(desktop_tpl["mcpServers"]["desktop"]["enabledTools"]) == desktop_stdio.ALLOWED_TOOLS
    assert len(desktop_tpl["mcpServers"]["desktop"]["enabledTools"]) == 14

