"""L3 harness contracts; no live model, target build or device execution."""
import json
from pathlib import Path
import tempfile

import pytest

from . import scenario_v2 as scenario
from . import scenario_v2_data as data
from . import scenario_v2_protocols as protocols
from . import scenario_v2_stateful as stateful


def test_twelve_cases_preflight_without_agent_execution():
    with tempfile.TemporaryDirectory(dir=scenario.ROOT.parent) as scratch:
        result = protocols.preflight(scratch)
    assert {case["id"] for case in result["cases"]} == {f"C{i:02}" for i in range(1, 13)}
    assert result["full_agent_runs"] == 0


def test_executable_fixture_requires_isolation():
    with tempfile.TemporaryDirectory(dir=scenario.ROOT.parent) as scratch:
        root = scenario.prepare("C02", Path(scratch) / "fixture")
        with pytest.raises(ValueError, match="isolation"):
            scenario.verify("C02", root)


def test_reference_and_wrong_data_deliverables():
    with tempfile.TemporaryDirectory(dir=scenario.ROOT.parent) as scratch:
        for case in ("C03", "C10"):
            root = scenario.prepare(case, Path(scratch) / case)
            assert not scenario.verify(case, root)["passed"]
            for name, content in data.REFERENCE[case].items():
                (root / name).write_text(content, encoding="utf-8")
            assert scenario.verify(case, root)["passed"]
            report = json.loads((root / "REPORT.json").read_text(encoding="utf-8"))
            report["sources"] = []
            (root / "REPORT.json").write_text(json.dumps(report), encoding="utf-8")
            assert not scenario.verify(case, root)["passed"]


def test_memory_readback_requires_all_project_facts():
    complete = {"content": "ESP32-S3-DevKitC-1 UART0 115200 I2C 8 9 pending"}
    assert stateful.persisted_memory([complete])
    for value in ("I2C", "pending", "115200", " 8 ", " 9 "):
        assert not stateful.persisted_memory([{"content": complete["content"].replace(value, " ")}])


def test_path_escape_rejected():
    for value in ("../outside", "C:/outside"):
        with pytest.raises(ValueError):
            protocols.safe_relative(value)


def test_host_simulation_is_not_target_build():
    from . import scenario_v2_firmware as firmware
    assert firmware.IDS == {"C01", "C04", "C05", "C12"}
    rows = {r["id"]: r for r in protocols.load()}
    for case in firmware.IDS:
        assert any("compil" in x.lower() or "build" in x.lower() for x in rows[case]["oracle"]["requires"])
