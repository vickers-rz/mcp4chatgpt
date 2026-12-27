from __future__ import annotations

import json
import re
from pathlib import Path
from unittest import mock

from mcp4chatgpt import ext_bridge


ROOT = Path(__file__).resolve().parents[1]
BACKGROUND = ROOT / "src" / "chrome_extension" / "background.js"
MANIFEST = ROOT / "src" / "chrome_extension" / "manifest.json"


def test_extension_protocol_advertisement_matches_dispatch() -> None:
    source = BACKGROUND.read_text(encoding="utf-8")
    match = re.search(
        r"const SUPPORTED_COMMANDS = Object\.freeze\(\[(.*?)\]\);",
        source,
        flags=re.S,
    )
    assert match is not None
    advertised = set(re.findall(r'"([a-z_]+)"', match.group(1)))
    dispatched = set(re.findall(r'case "([a-z_]+)"\s*:', source))
    assert advertised == dispatched
    assert "get_element_state" in advertised
    assert "protocolRevision: BRIDGE_PROTOCOL_REVISION" in source
    assert "supportedCommands: SUPPORTED_COMMANDS" in source


def test_extension_manifest_bumped_for_protocol_advertisement() -> None:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert manifest["version"] == "1.0.5"


def test_normalize_extension_capability_advertisement() -> None:
    assert ext_bridge._normalize_protocol_revision(None) == 1
    assert ext_bridge._normalize_protocol_revision("2") == 2
    assert ext_bridge._normalize_protocol_revision(0) == 1
    assert ext_bridge._normalize_supported_commands(None) is None
    assert ext_bridge._normalize_supported_commands(
        ["list_tabs", "get_element_state", "list_tabs", "", 3]
    ) == ["list_tabs", "get_element_state"]


def test_command_support_distinguishes_legacy_missing_and_present() -> None:
    with mock.patch.object(ext_bridge, "_websocket", object()):
        with mock.patch.object(
            ext_bridge,
            "_client_info",
            {"supported_commands": None},
        ):
            assert ext_bridge.command_support("get_element_state") is None

        with mock.patch.object(
            ext_bridge,
            "_client_info",
            {"supported_commands": ["list_tabs"]},
        ):
            assert ext_bridge.command_support("get_element_state") is False

        with mock.patch.object(
            ext_bridge,
            "_client_info",
            {"supported_commands": ["list_tabs", "get_element_state"]},
        ):
            assert ext_bridge.command_support("get_element_state") is True


def test_replaced_connection_cleanup_does_not_cancel_new_generation_pending() -> None:
    import asyncio

    class _FakeWebSocket:
        def __init__(
            self,
            auth_msg: dict[str, object],
            gate: asyncio.Event | None = None,
            cleanup_gate: asyncio.Event | None = None,
        ) -> None:
            self._messages: list[str] = [json.dumps(auth_msg)]
            self._gate = gate
            self._cleanup_gate = cleanup_gate
            self.sent: list[dict[str, object]] = []
            self.closed = False
            self.remote_address = ("127.0.0.1", 12345)

        async def recv(self) -> str:
            return self._messages.pop(0)

        async def send(self, payload: str) -> None:
            self.sent.append(json.loads(payload))

        async def close(self, code: int = 1000, reason: str = "") -> None:
            self.closed = True
            if self._gate is not None:
                self._gate.set()

        def __aiter__(self) -> "_FakeWebSocket":
            return self

        async def __anext__(self) -> str:
            if self._gate is not None:
                await self._gate.wait()
            if self._cleanup_gate is not None:
                await self._cleanup_gate.wait()
            raise StopAsyncIteration

    async def _run() -> None:
        token = ext_bridge._derive_token("test-secret-for-race")
        ws1_gate = asyncio.Event()
        ws1_cleanup_gate = asyncio.Event()
        ws2_gate = asyncio.Event()
        ws1 = _FakeWebSocket(
            {"type": "auth", "token": token, "version": "1.0.5", "protocolRevision": 2},
            gate=ws1_gate,
            cleanup_gate=ws1_cleanup_gate,
        )
        ws2 = _FakeWebSocket(
            {"type": "auth", "token": token, "version": "1.0.5", "protocolRevision": 2},
            gate=ws2_gate,
        )
        loop = asyncio.get_running_loop()
        orig_state = (
            ext_bridge._loop,
            ext_bridge._websocket,
            ext_bridge._connected_at,
            ext_bridge._connection_generation,
            dict(ext_bridge._client_info),
            dict(ext_bridge._pending),
            ext_bridge._bridge_token,
        )
        ext_bridge._loop = loop
        ext_bridge._websocket = None
        ext_bridge._pending.clear()
        ext_bridge._bridge_token = token
        try:
            task1 = asyncio.create_task(ext_bridge._handler(ws1))
            for _ in range(20):
                if ext_bridge._websocket is ws1:
                    break
                await asyncio.sleep(0.01)
            assert ext_bridge._websocket is ws1

            old_future: asyncio.Future[object] = loop.create_future()
            ext_bridge._pending["old-req"] = old_future

            # Accept replacement connection ws2 while ws1's finally cleanup is still pending.
            task2 = asyncio.create_task(ext_bridge._handler(ws2))
            for _ in range(20):
                if ext_bridge._websocket is ws2:
                    break
                await asyncio.sleep(0.01)
            assert ext_bridge._websocket is ws2
            assert ws1.closed is True
            assert old_future.done() is True
            assert "disconnected" in str(old_future.exception()).lower()

            # Schedule a new request on ws2 BEFORE task1 finishes its finally block.
            assert task1.done() is False
            new_future: asyncio.Future[object] = loop.create_future()
            ext_bridge._pending["new-req"] = new_future

            ws1_cleanup_gate.set()
            await task1  # old generation exits; must NOT cancel ws2's pending future.
            assert ext_bridge._websocket is ws2
            assert new_future.done() is False
            assert "new-req" in ext_bridge._pending

            new_future.set_result({"ok": True})
            ws2_gate.set()
            await task2
            assert ext_bridge._websocket is None
        finally:
            (
                ext_bridge._loop,
                ext_bridge._websocket,
                ext_bridge._connected_at,
                ext_bridge._connection_generation,
                client_info,
                pending,
                ext_bridge._bridge_token,
            ) = orig_state
            ext_bridge._client_info = client_info
            ext_bridge._pending.clear()
            ext_bridge._pending.update(pending)

    asyncio.run(_run())
