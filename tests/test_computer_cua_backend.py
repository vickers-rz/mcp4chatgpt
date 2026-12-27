from __future__ import annotations

import base64
import os
import subprocess
import sys
import time
import threading
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from mcp4chatgpt import computer_cua_backend, computer_ops
from test_core import make_config


def test_parse_ax_state_exposes_cua_indices() -> None:
    state = (
        'Window: "Doc", App: TextEdit.\n'
        '0 standard window Doc\n'
        '\t1 scroll area\n'
        '\t\t2 text area (settable) Value: hello, ID: First Text View\n'
        '\nThe focused UI element is 2 text area\n'
    )
    elements, mapping = computer_cua_backend._parse_elements(state, "cua-snapshot:test")
    assert [item["cua_index"] for item in elements] == [0, 1, 2]
    text = elements[-1]
    assert text["depth"] == 2
    assert text["value"] == "hello"
    assert mapping[text["element_id"]] == 2


def test_cua_supports_only_cua_bound_action_tokens() -> None:
    assert computer_cua_backend.supports(
        "get_state", {"pid": None, "window_id": None}
    )
    assert computer_cua_backend.supports(
        "click", {"pid": None, "snapshot_id": "cua-snapshot:abc"}
    )
    assert not computer_cua_backend.supports(
        "click", {"pid": None, "snapshot_id": "native-snapshot"}
    )
    assert not computer_cua_backend.supports(
        "screenshot", {"pid": None, "window_id": "native-window"}
    )


def _config(tmp_path: Path):
    return replace(
        make_config(tmp_path),
        computer_mode="interact",
        computer_allowed_apps=("*",),
        computer_backend="auto",
    )


def test_auto_prefers_cua_for_observation(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    with (
        patch.object(computer_ops.computer_cua_backend, "supports", return_value=True),
        patch.object(
            computer_ops.computer_cua_backend,
            "call",
            return_value={"status": "ok", "backend": "cua"},
        ) as cua,
        patch.object(computer_ops.computer_backend, "call") as native,
    ):
        result = computer_ops.get_state(cfg, "com.apple.TextEdit")
    assert result == {"status": "ok", "backend": "cua"}
    assert cua.call_count == 1
    native.assert_not_called()


def test_auto_falls_back_only_when_cua_proves_not_started(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    with (
        patch.object(computer_ops.computer_cua_backend, "supports", return_value=True),
        patch.object(
            computer_ops.computer_cua_backend,
            "call",
            side_effect=computer_cua_backend.ComputerCUABackendError(
                "cua_codex_not_found", "not_started", fallback_allowed=True
            ),
        ),
        patch.object(
            computer_ops.computer_backend,
            "call",
            return_value={"status": "ok", "source": "native"},
        ) as native,
    ):
        result = computer_ops.get_state(cfg, "com.apple.TextEdit")
    assert result == {"status": "ok", "source": "native"}
    assert native.call_count == 1


def test_auto_never_bypasses_cua_approval_denial(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    with (
        patch.object(computer_ops.computer_cua_backend, "supports", return_value=True),
        patch.object(
            computer_ops.computer_cua_backend,
            "call",
            side_effect=computer_cua_backend.ComputerCUABackendError(
                "cua_approval_required", "not_started", fallback_allowed=False
            ),
        ),
        patch.object(computer_ops.computer_backend, "call") as native,
    ):
        result = computer_ops.get_state(cfg, "com.apple.TextEdit")
    assert result["success"] is False
    assert result["error"] == "cua_approval_required"
    assert result["backend"] == "cua"
    native.assert_not_called()


def test_forced_cua_does_not_use_native_for_unsupported_operation(tmp_path: Path) -> None:
    cfg = replace(_config(tmp_path), computer_backend="cua")
    with (
        patch.object(computer_ops.computer_cua_backend, "supports", return_value=False),
        patch.object(computer_ops.computer_backend, "call") as native,
    ):
        result = computer_ops.permission_status(cfg)
    assert result == {
        "success": False,
        "error": "cua_operation_unsupported",
        "effect": "not_started",
        "backend": "cua",
        "recovery": "none",
    }
    native.assert_not_called()


def test_cua_detects_jpeg_dimensions_and_mime() -> None:
    # Minimal JPEG with a baseline SOF segment: width=20, height=10.
    jpeg = bytes.fromhex(
        "ffd8"
        "ffc0001108000a001403011100021100031100"
        "ffd9"
    )
    encoded = base64.b64encode(jpeg).decode()
    assert computer_cua_backend._image_metadata(encoded) == ("image/jpeg", (20, 10))


def test_effectful_cua_outcome_unknown_is_never_replayed(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    args = {
        "app_id": "com.apple.TextEdit",
        "window_id": "cua-window:w",
        "snapshot_id": "cua-snapshot:s",
        "element_id": "cua-element:s:2",
    }
    with (
        patch.object(computer_ops.computer_cua_backend, "supports", return_value=True),
        patch.object(
            computer_ops.computer_cua_backend,
            "call",
            side_effect=computer_cua_backend.ComputerCUABackendError(
                "cua_timeout", "outcome_unknown"
            ),
        ),
        patch.object(computer_ops.computer_backend, "call") as native,
    ):
        result = computer_ops.click(cfg, args)
    assert result["success"] is False
    assert result["error"] == "cua_timeout"
    assert result["effect"] == "outcome_unknown"
    assert result["backend"] == "cua"
    assert result["recovery"] == "observe_before_retry"
    native.assert_not_called()


def _native_windows(*, focused: str = "native-window:b"):
    return {
        "status": "ok",
        "app_id": "com.apple.TextEdit",
        "pid": 4242,
        "truncated": False,
        "windows": [
            {
                "window_id": "native-window:a",
                "title": "Same.txt",
                "minimized": False,
                "focused": focused == "native-window:a",
                "main": focused == "native-window:a",
            },
            {
                "window_id": "native-window:b",
                "title": "Same.txt",
                "minimized": False,
                "focused": focused == "native-window:b",
                "main": focused == "native-window:b",
            },
        ],
    }


def test_cua_multi_window_requires_exact_selection_before_sky() -> None:
    args = {
        "app_id": "com.apple.TextEdit",
        "window_id": None,
        "max_elements": 20,
        "allowed_apps": ["*"],
    }
    with (
        patch.object(computer_cua_backend, "_ensure_started"),
        patch.object(
            computer_cua_backend,
            "_native_call",
            return_value=_native_windows(),
        ),
        patch.object(computer_cua_backend, "_call_js") as sky,
    ):
        result = computer_cua_backend.call("get_state", args)

    assert result["status"] == "window_selection_required"
    assert result["backend"] == "cua"
    assert len(result["windows"]) == 2
    assert result["windows"][0]["window_id"] != result["windows"][1]["window_id"]
    sky.assert_not_called()


def test_cua_runtime_is_proven_before_window_inventory() -> None:
    args = {
        "app_id": "com.apple.TextEdit",
        "window_id": None,
        "max_elements": 20,
        "allowed_apps": ["*"],
    }
    with (
        patch.object(
            computer_cua_backend,
            "_ensure_started",
            side_effect=computer_cua_backend.CUABackendError(
                "cua_codex_unavailable",
                "not_started",
                fallback_allowed=True,
            ),
        ),
        patch.object(computer_cua_backend, "_native_call") as native,
    ):
        with pytest.raises(
            computer_cua_backend.CUABackendError,
            match="cua_codex_unavailable",
        ):
            computer_cua_backend.call("get_state", args)

    native.assert_not_called()


def test_cua_readonly_window_inventory_retries_one_not_running_transient() -> None:
    args = {"app_id": "com.apple.TextEdit", "allowed_apps": ["*"]}
    expected = _native_windows()
    with (
        patch.object(
            computer_cua_backend.computer_backend,
            "call",
            side_effect=[
                computer_cua_backend.computer_backend.ComputerBackendError(
                    "app_not_running",
                    "not_started",
                ),
                expected,
            ],
        ) as native,
        patch.object(computer_cua_backend.time, "sleep") as sleep,
    ):
        result = computer_cua_backend._native_call("list_windows", args)

    assert result == expected
    assert native.call_count == 2
    sleep.assert_called_once_with(0.03)


def test_cua_public_window_id_survives_native_helper_token_change() -> None:
    app_id = "com.apple.TextEdit"
    args = {"app_id": app_id, "allowed_apps": ["*"]}

    def inventory(native_token: str) -> dict:
        return {
            "status": "ok",
            "app_id": app_id,
            "pid": 4242,
            "truncated": False,
            "windows": [
                {
                    "window_id": native_token,
                    "window_number": 9001,
                    "title": "Same.txt",
                    "minimized": False,
                    "focused": True,
                    "main": True,
                    "on_screen": True,
                }
            ],
        }

    with patch.object(
        computer_cua_backend,
        "_native_call",
        side_effect=[
            inventory("native-window:first-helper"),
            inventory("native-window:second-helper"),
        ],
    ):
        _, first, _ = computer_cua_backend._window_inventory(args, app_id)
        _, second, _ = computer_cua_backend._window_inventory(args, app_id)

    assert first[0]["native_window_id"] != second[0]["native_window_id"]
    assert first[0]["window_number"] == second[0]["window_number"] == 9001
    assert first[0]["window_id"] == second[0]["window_id"]


def test_cua_window_identity_does_not_collide_for_same_title() -> None:
    args = {"app_id": "com.apple.TextEdit", "allowed_apps": ["*"]}
    with patch.object(
        computer_cua_backend,
        "_native_call",
        return_value=_native_windows(),
    ):
        pid, windows, truncated = computer_cua_backend._window_inventory(
            args, "com.apple.TextEdit"
        )

    assert pid == 4242
    assert truncated is False
    assert windows[0]["title"] == windows[1]["title"] == "Same.txt"
    assert windows[0]["window_id"] != windows[1]["window_id"]


def test_cua_exact_window_selection_drives_sky_observation() -> None:
    app_id = "com.apple.TextEdit"
    target_id = computer_cua_backend._window_id(
        app_id, 4242, "native-window:a"
    )
    args = {
        "app_id": app_id,
        "window_id": target_id,
        "max_elements": 20,
        "allowed_apps": ["*"],
    }
    native_results = [
        _native_windows(focused="native-window:b"),
        {
            "success": True,
            "effect": "completed",
            "app_id": app_id,
            "pid": 4242,
            "window_id": "native-window:a",
        },
        _native_windows(focused="native-window:a"),
    ]
    state = (
        'Window: "Same.txt", App: TextEdit.\n'
        "0 standard window Same.txt\n"
        "\t1 text area (settable) Value: A\n"
    )
    with (
        patch.object(computer_cua_backend, "_ensure_started"),
        patch.object(
            computer_cua_backend,
            "_native_call",
            side_effect=native_results,
        ) as native,
        patch.object(
            computer_cua_backend,
            "_call_js",
            return_value={"state": state},
        ) as sky,
    ):
        try:
            result = computer_cua_backend.call("get_state", args)
        finally:
            computer_cua_backend._snapshots.clear()

    assert result["status"] == "ok"
    assert result["pid"] == 4242
    assert result["window_id"] == target_id
    assert len(result["windows"]) == 2
    assert result["elements"][1]["value"] == "A"
    assert native.call_args_list[1].args[0] == "select_window_background"
    assert native.call_args_list[1].kwargs["effectful"] is True
    assert sky.call_count == 1


def test_cua_snapshot_fails_closed_after_window_focus_changes() -> None:
    app_id = "com.apple.TextEdit"
    window_id = computer_cua_backend._window_id(
        app_id, 4242, "native-window:a"
    )
    snapshot_id = "cua-snapshot:stale-window-test"
    element_id = f"cua-element:{snapshot_id}:2"
    computer_cua_backend._new_snapshot(
        app_id,
        window_id,
        {element_id: 2},
        "__binding",
        native_window_id="native-window:a",
        pid=4242,
        token=snapshot_id,
    )
    args = {
        "app_id": app_id,
        "window_id": window_id,
        "snapshot_id": snapshot_id,
        "element_id": element_id,
        "allowed_apps": ["*"],
    }
    with (
        patch.object(
            computer_cua_backend,
            "_native_call",
            return_value=_native_windows(focused="native-window:b"),
        ),
        patch.object(computer_cua_backend, "_call_js") as sky,
    ):
        try:
            with pytest.raises(
                computer_cua_backend.CUABackendError,
                match="stale_window",
            ):
                computer_cua_backend.call("click", args, effectful=True)
        finally:
            computer_cua_backend._snapshots.clear()

    sky.assert_not_called()


@pytest.mark.parametrize('response', [
    {'result': None},
    {'result': {'content': [{'type': 'text', 'text': 'output without completion marker'}]}},
    {'result': {'isError': True, 'content': [{'type': 'text', 'text': 'permission request failed during cleanup'}]}},
    {'result': {'isError': True, 'content': [{'type': 'text', 'text': '__mcp4_app_not_running__ after write'}]}},
])
def test_dispatched_write_with_bad_reply_remains_unknown(response):
    with (
        patch.object(computer_cua_backend, '_ensure_started'),
        patch.object(computer_cua_backend, '_send') as send,
        patch.object(computer_cua_backend, '_wait_response', return_value=response),
    ):
        with pytest.raises(computer_cua_backend.CUABackendError) as error:
            computer_cua_backend._call_js('type_keyboard', {}, 'return {};', effectful=True)
    assert error.value.effect == 'outcome_unknown'
    assert error.value.fallback_allowed is False
    assert send.call_count == 1


def test_nonblocking_protocol_reader_buffers_partial_and_multiple_messages():
    code = "import os,time; os.write(1,b'{\\\"id\\\":1}\\n{'); time.sleep(.3); os.write(1,b'\\\"id\\\":2}\\n')"
    child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stdin=subprocess.PIPE, bufsize=0)
    try:
        os.set_blocking(child.stdout.fileno(), False)
        computer_cua_backend._process = child
        computer_cua_backend._read_buffer.clear()
        assert computer_cua_backend._read_message(.2) == {"id": 1}
        started = time.monotonic()
        with pytest.raises(computer_cua_backend.CUABackendError, match="cua_timeout"):
            computer_cua_backend._read_message(.05)
        assert time.monotonic() - started < .2
        assert computer_cua_backend._read_message(.5) == {"id": 2}
    finally:
        child.kill()
        child.wait()
        computer_cua_backend._process = None
        computer_cua_backend._read_buffer.clear()


def test_nonblocking_writer_times_out_when_transport_does_not_read():
    child = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(2)"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
    try:
        os.set_blocking(child.stdin.fileno(), False)
        computer_cua_backend._process = child
        started = time.monotonic()
        with pytest.raises(computer_cua_backend.CUABackendError, match="cua_timeout"):
            computer_cua_backend._send({"payload": "x" * (2 * 1024 * 1024)}, timeout=.05)
        assert time.monotonic() - started < .25
    finally:
        child.kill()
        child.wait()
        computer_cua_backend._process = None


def test_approval_uses_expected_operation_and_allowlisted_app_context():
    assert computer_cua_backend._approval_allowed(
        "type_keyboard",
        {"_meta": {"tool_name": "paste", "riskLevel": "high", "connector_id": "other"}},
        {"app_id": "com.apple.TextEdit", "allowed_apps": ["com.apple.TextEdit"]},
    )
    assert not computer_cua_backend._approval_allowed(
        "type_keyboard", {"_meta": {"tool_name": "unknown"}},
        {"app_id": "com.apple.TextEdit", "allowed_apps": ["com.apple.TextEdit"]},
    )


def test_cua_request_deadline_includes_serial_lock_wait(monkeypatch):
    monkeypatch.setattr(computer_cua_backend, "IO_TIMEOUT", .05)
    acquired = threading.Event()

    def hold_lock():
        with computer_cua_backend._lock:
            acquired.set()
            time.sleep(.2)

    thread = threading.Thread(target=hold_lock)
    thread.start()
    assert acquired.wait(1)
    started = time.monotonic()
    with pytest.raises(computer_cua_backend.CUABackendError, match="cua_timeout") as error:
        computer_cua_backend.call("get_state", {"app_id": "com.apple.TextEdit"})
    elapsed = time.monotonic() - started
    thread.join()
    assert elapsed < .15
    assert error.value.effect == "not_started"


def test_map_tool_error_falls_back_on_pipe_startup_failure_and_ignores_docs() -> None:
    result = {
        "isError": True,
        "content": [
            {"type": "text", "text": "Sky Computer Use native pipe startup failed"},
            {
                "type": "text",
                "text": "## Computer Use\n\nPermission request approval declined docs example.",
            },
        ],
    }
    err_read = computer_cua_backend._map_tool_error(result, effectful=False)
    assert err_read.code == "cua_transport_unavailable"
    assert err_read.effect == "not_started"
    assert err_read.fallback_allowed is True

    err_write = computer_cua_backend._map_tool_error(result, effectful=True)
    assert err_write.code == "cua_transport_unavailable"
    assert err_write.effect == "not_started"
    assert err_write.fallback_allowed is True

    # Real approval errors outside the docs block still fail closed.
    approval_err = computer_cua_backend._map_tool_error(
        {"isError": True, "content": [{"type": "text", "text": "User declined approval"}]},
        effectful=False,
    )
    assert approval_err.code == "cua_approval_required"
    assert approval_err.fallback_allowed is False

    # Other effectful errors remain conservative outcome_unknown.
    other_write = computer_cua_backend._map_tool_error(
        {"isError": True, "content": [{"type": "text", "text": "element disappeared"}]},
        effectful=True,
    )
    assert other_write.code == "cua_operation_failed"
    assert other_write.effect == "outcome_unknown"
    assert other_write.fallback_allowed is False

    # Docs block containing "approval" must not mask a generic non-effectful error.
    generic_with_docs = computer_cua_backend._map_tool_error(
        {
            "isError": True,
            "content": [
                {"type": "text", "text": "temporary failure"},
                {"type": "text", "text": "## Computer Use\nDo not decline approval prompts."},
            ],
        },
        effectful=False,
    )
    assert generic_with_docs.code == "cua_operation_failed"
    assert generic_with_docs.fallback_allowed is True


def test_launch_app_activate_bypasses_cua_and_forwards_flag(tmp_path: Path) -> None:
    cfg = replace(_config(tmp_path), computer_backend="auto")
    assert computer_cua_backend.supports("launch_app", {"app_id": "com.apple.Safari"}) is True
    assert computer_cua_backend.supports("launch_app", {"app_id": "com.apple.Safari", "activate": True}) is False
    with (
        patch.object(computer_ops.computer_cua_backend, "call") as cua_call,
        patch.object(
            computer_ops.computer_backend,
            "call",
            return_value={"success": True, "effect": "completed", "activated": True},
        ) as native_call,
    ):
        res = computer_ops.launch_app(cfg, "com.apple.Safari", activate=True)
    assert res["activated"] is True
    cua_call.assert_not_called()
    assert native_call.call_args.args[0] == "launch_app"
    assert native_call.call_args.args[1]["activate"] is True


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS CUA runtime")
def test_ensure_started_proves_sky_pipe_reaps_process_and_sets_cooldown() -> None:
    fake_script = (
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    msg = json.loads(raw)\n"
        "    method = msg.get('method')\n"
        "    if method == 'initialize':\n"
        "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'capabilities':{}}}) + '\\n')\n"
        "        sys.stdout.flush()\n"
        "    elif method == 'tools/call':\n"
        "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{\n"
        "            'isError': True,\n"
        "            'content': [{'type':'text','text':'Sky Computer Use native pipe startup failed'}]\n"
        "        }}) + '\\n')\n"
        "        sys.stdout.flush()\n"
    )
    computer_cua_backend.stop()
    try:
        with (
            patch.object(
                computer_cua_backend,
                "_effective_transport",
                return_value=([sys.executable, "-u", "-c", fake_script], os.environ.copy(), "/tmp"),
            ) as transport_mock,
            patch.object(computer_cua_backend, "_native_call") as native_window_mock,
        ):
            with pytest.raises(
                computer_cua_backend.CUABackendError,
                match="cua_transport_unavailable",
            ) as first_err:
                computer_cua_backend.call(
                    "get_state",
                    {"app_id": "com.apple.Finder", "window_id": None, "allowed_apps": ["*"]},
                )
            assert first_err.value.fallback_allowed is True
            assert first_err.value.effect == "not_started"
            assert computer_cua_backend._process is None
            assert computer_cua_backend._transport_unavailable_until > time.monotonic()
            # Multi-window inventory / cua-window token minting must never run when Sky pipe fails.
            native_window_mock.assert_not_called()
            assert transport_mock.call_count == 1

            # Second call within cooldown skips spawning node_repl completely.
            with pytest.raises(
                computer_cua_backend.CUABackendError,
                match="cua_transport_unavailable",
            ) as second_err:
                computer_cua_backend.call(
                    "list_apps",
                    {"allowed_apps": ["*"], "limit": 10},
                )
            assert second_err.value.fallback_allowed is True
            assert transport_mock.call_count == 1

        # Explicit stop() clears cooldown for clean test / session resets.
        computer_cua_backend.stop()
        assert computer_cua_backend._transport_unavailable_until == 0.0
    finally:
        computer_cua_backend.stop()

