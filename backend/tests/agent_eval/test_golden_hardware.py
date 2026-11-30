"""Offline golden contracts for hardware entrypoints and boundary failures."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.websockets import WebSocketDisconnect

from app.api import build_routes, hardware_routes, locks, tool_routes
from src.agent.exceptions import ToolContext
from src.agent.tools.groups.hardware.audit_pins import AuditPinsTool
from src.hardware import pio_runner as pio


@pytest.mark.asyncio
async def test_device_present(monkeypatch):
    import serial.tools.list_ports
    port = SimpleNamespace(device="TEST-USB", description="Synthetic USB serial", vid=1, pid=2, manufacturer="Test", serial_number="fixture")
    monkeypatch.setattr(serial.tools.list_ports, "comports", lambda: [port])
    result = await hardware_routes.scan_devices()
    assert result["success"] is True
    assert result["data"]["devices"] == [{"port": "TEST-USB", "description": "Synthetic USB serial", "vid": 1, "pid": 2, "manufacturer": "Test", "serial_number": "fixture"}]


@pytest.mark.asyncio
async def test_device_empty(monkeypatch):
    import serial.tools.list_ports
    monkeypatch.setattr(serial.tools.list_ports, "comports", lambda: [])
    assert (await hardware_routes.scan_devices())["data"]["devices"] == []


def _timeout_process(monkeypatch):
    proc = SimpleNamespace(returncode=None, kill=lambda: None)
    killed = AsyncMock(side_effect=lambda _proc: setattr(proc, "returncode", -1))
    monkeypatch.setattr(pio, "_spawn_pio", AsyncMock(return_value=proc))
    monkeypatch.setattr(pio, "_is_timed_out", lambda *_: True)
    monkeypatch.setattr(pio, "_kill_process", killed)
    return killed


@pytest.mark.asyncio
async def test_compile_timeout(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(pio, "_check_pio_installed", AsyncMock(return_value=True))
    killed = _timeout_process(monkeypatch)
    req = pio.CompileRequest("void setup(){}", "esp32-s3-devkitc-1", "espressif32", {}, "golden")
    events = [event async for event in pio.compile_firmware(req)]
    assert events[-1]["error"]["code"] == "COMPILE_TIMEOUT"
    assert events[-1]["success"] is False
    assert "binary_path" not in events[-1]
    killed.assert_awaited_once()


@pytest.mark.asyncio
async def test_unsupported_board(monkeypatch, tmp_path):
    # Upload preflight rejects unsupported platforms before spawning PlatformIO.
    import serial.tools.list_ports
    monkeypatch.chdir(tmp_path)
    path = _firmware(tmp_path)
    monkeypatch.setattr(serial.tools.list_ports, "comports", lambda: [SimpleNamespace(device="COM999")])
    spawn = AsyncMock()
    monkeypatch.setattr(pio, "_spawn_pio", spawn)
    req = pio.UploadRequest(path, "unknown-board", "unknown-platform", "COM999", {}, "golden")
    events = [event async for event in pio.upload_firmware(req)]
    assert events[-1]["error"]["code"] == "UNSUPPORTED_BOARD"
    spawn.assert_not_awaited()


def _firmware(tmp_path):
    path = tmp_path / ".build/tmp/golden/.pio/build/esp32s3/firmware.bin"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"synthetic firmware")
    return ".build/tmp/golden/.pio/build/esp32s3/firmware.bin"


@pytest.mark.asyncio
async def test_port_missing(monkeypatch, tmp_path):
    import serial.tools.list_ports
    monkeypatch.chdir(tmp_path)
    path = _firmware(tmp_path)
    monkeypatch.setattr(serial.tools.list_ports, "comports", lambda: [])
    spawn = AsyncMock()
    monkeypatch.setattr(pio, "_spawn_pio", spawn)
    req = pio.UploadRequest(path, "esp32-s3-devkitc-1", "espressif32", "TEST-MISSING", {}, "golden")
    events = [event async for event in pio.upload_firmware(req)]
    assert events[-1]["error"]["code"] == "PORT_NOT_FOUND"
    spawn.assert_not_awaited()


@pytest.mark.asyncio
async def test_upload_timeout(monkeypatch, tmp_path):
    import serial.tools.list_ports
    monkeypatch.chdir(tmp_path)
    path = _firmware(tmp_path)
    port = "COM999"
    monkeypatch.setattr(serial.tools.list_ports, "comports", lambda: [SimpleNamespace(device=port)])
    killed = _timeout_process(monkeypatch)
    payload = build_routes.UploadRequest(binary_path=path, board="esp32-s3-devkitc-1", platform="espressif32", port=port)
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    events = [json.loads(event.removeprefix("data: ").strip()) async for event in build_routes._stream_upload(payload, request)]
    assert events[-1]["error"]["code"] == "UPLOAD_TIMEOUT"
    assert not locks.is_port_uploading(port)
    assert not locks.get_port_lock(port).locked()
    killed.assert_awaited_once()


@pytest.mark.asyncio
async def test_serial_lifecycle(monkeypatch):
    import serial
    import serial.tools.list_ports
    port = "TEST-SERIAL-LIFECYCLE"
    received = asyncio.Event()
    class FakeSerial:
        dtr = rts = True
        closed = False
        in_waiting = 5
        def read(self, _size):
            self.in_waiting = 0
            return b"hello"
        def close(self):
            self.closed = True
    class FakeSocket:
        messages = []
        async def accept(self): pass
        async def send_text(self, message):
            self.messages.append(json.loads(message))
            if self.messages[-1].get("type") == "data": received.set()
        async def receive_text(self):
            await received.wait()
            raise WebSocketDisconnect(code=1000)
    device, ws = FakeSerial(), FakeSocket()
    monkeypatch.setattr(tool_routes, "ws_auth", lambda _: {})
    monkeypatch.setattr(serial.tools.list_ports, "comports", lambda: [SimpleNamespace(device=port)])
    monkeypatch.setattr(serial, "Serial", lambda *_a, **_kw: device)
    await asyncio.wait_for(tool_routes.serial_monitor(ws, port), timeout=3)
    assert {"type": "data", "payload": "hello"} in ws.messages
    assert device.closed and locks.get_active_serial(port) is None
    assert not locks.get_port_lock(port).locked()


async def _audit(assignments):
    return (await AuditPinsTool().execute({"chip": "esp32-s3", "pin_assignments": assignments}, ToolContext()))["data"]


@pytest.mark.asyncio
async def test_pins_ok():
    result = await _audit([{"pin": "GPIO8", "function": "OUTPUT"}, {"pin": "GPIO9", "function": "OUTPUT"}])
    assert result["safe"] and not result["conflicts"] and not result["warnings"]


@pytest.mark.asyncio
async def test_pins_conflict():
    result = await _audit([{"pin": "GPIO8", "function": "LED"}, {"pin": "GPIO8", "function": "MOTOR"}])
    assert not result["safe"]
    conflict = result["conflicts"][0]
    assert conflict["pin"] == "GPIO8" and "LED" in conflict["message"] and "MOTOR" in conflict["message"]


@pytest.mark.asyncio
async def test_pins_strap():
    result = await _audit([{"pin": "GPIO0", "function": "OUTPUT"}])
    assert any(w["pin"] == "GPIO0" and "Strapping" in w["message"] for w in result["warnings"])
