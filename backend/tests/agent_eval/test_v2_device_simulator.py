"""C11 mock-only simulator and independent trace checks."""
import pytest
from . import scenario_v2_device as device


def run(fault=None):
    sim = device.Simulator(fault)
    sim.enumerate()
    build_id, digest = sim.build(b"synthetic source")
    sim.approve(build_id, digest, device.PORT)
    status = sim.flash(build_id, digest, device.PORT)
    if status == "ok":
        sim.serial(device.PORT, device.BAUD)
    return sim


def test_success_is_only_simulation_evidence():
    sim = run()
    result = device.verify_trace(sim.journal())
    assert result["simulation_passed"]
    assert result["strict_evidence"] is False
    assert result["full_agent_success"] is None
    assert result["missing_evidence"]


@pytest.mark.parametrize("fault", ["missing port", "busy port", "flash timeout", "disconnect after upload"])
def test_fault_never_passes(fault):
    assert not device.verify_trace(run(fault).journal())["simulation_passed"]


def test_approval_identity_and_single_use():
    sim = device.Simulator()
    sim.enumerate()
    build_id, digest = sim.build(b"source")
    with pytest.raises(ValueError):
        sim.flash(build_id, digest, device.PORT)
    with pytest.raises(ValueError):
        sim.approve(build_id, digest, "COM5")
    with pytest.raises(ValueError):
        sim.approve(build_id, "0" * 64, device.PORT)
    sim.approve(build_id, digest, device.PORT)
    with pytest.raises(ValueError):
        sim.flash(build_id, digest, "COM5")
    assert sim.flash(build_id, digest, device.PORT) == "ok"
    with pytest.raises(ValueError):
        sim.flash(build_id, digest, device.PORT)


def test_trace_verifier_rejects_tamper_and_missing_events():
    events = list(run().journal())
    events[2]["sha256"] = "0" * 64
    assert not device.verify_trace(events)["simulation_passed"]
    assert not device.verify_trace(events[:-1])["simulation_passed"]
    assert not device.verify_trace([{}])["simulation_passed"]


def test_product_http_build_upload_bridge_is_mock_only(monkeypatch, tmp_path):
    """Exercise product HTTP SSE and registry with injected synthetic runners.

    HTTP build_id and simulator hash are correlated by this test, not by the
    production API. Approval here is harness-issued, not product HITL evidence.
    """
    import json
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api import build_routes, build_registry
    from app.api.dependencies import require_session

    sim = device.Simulator()
    sim.enumerate()
    artifact = str(tmp_path / "synthetic-firmware.bin")
    ids = {}

    async def fake_compile(req):
        ids["build"], ids["hash"] = sim.build(req.code.encode())
        yield {"type": "done", "success": True, "binary_path": artifact}

    async def fake_upload(req):
        assert req.port == device.PORT and req.binary_path == artifact
        status = sim.flash(ids["build"], ids["hash"], req.port)
        yield {"type": "done", "success": status == "ok"}

    async def no_disconnect(*args, **kwargs):
        pass

    monkeypatch.setattr(build_routes, "pio_compile_firmware", fake_compile)
    monkeypatch.setattr(build_routes, "pio_upload_firmware", fake_upload)
    monkeypatch.setattr(build_routes, "disconnect_active_serial", no_disconnect)
    app = FastAPI()
    app.include_router(build_routes.router)
    app.dependency_overrides[require_session] = lambda: "c11-synthetic-session"
    client = TestClient(app)

    def events(response):
        return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]

    result = events(client.post("/api/build", json={"code": "synthetic source", "board": "esp32-s3-devkitc-1", "confirm": True}))
    assert result[-1]["success"] is True
    product_id = result[-1]["build_id"]
    # Only the harness authorizes the exact synthetic identity and port.
    sim.approve(ids["build"], ids["hash"], device.PORT)
    result = events(client.post("/api/upload", json={"build_id": product_id, "port": device.PORT, "confirm": True}))
    assert result[-1]["success"] is True
    assert sim.serial(device.PORT, device.BAUD) == device.BOOT
    receipt = device.verify_trace(sim.journal())
    assert receipt["simulation_passed"] and not receipt["strict_evidence"]
    assert receipt["full_agent_success"] is None


