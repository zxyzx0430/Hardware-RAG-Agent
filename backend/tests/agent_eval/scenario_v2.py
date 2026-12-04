"""L3/L4 catalog, fixture preflight and independent host-only verification.

This is not a live Agent runner. Do not run model-authored code outside an
externally isolated disposable OS sandbox. Component evidence is not L4 E2E.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import scenario_v2_data as data_fixtures

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1]
ROOT = BACKEND.parent
MANIFEST = HERE / "scenario_v2.json"

FIXTURES = {
    "C02": {
        "driver.py": """def initialize(bus, ad0):
    address = 0x68 + ad0
    try:
        if bus.read(address, 0x75) != 0x68:
            return False
        return bus.write(address, 0x6B, 0) is True
    except OSError:
        return False
""",
        "board.json": '{"family":"STM32F4","sensor":"MPU6050","interface":"HAL","ad0":0}\n',
        "startup.log": "SYNTHETIC: I2C scan shows device at 7-bit 0x68\nHAL read DevAddress=0x68 reg=0x75: NACK\n",
    },
    "C06": {
        "report.py": """from log_io import records

def total(path):
    return len(records(path))
""",
        "log_io.py": """import json

def records(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]
""",
        "sample.jsonl": '{"device":"alpha","status":"ok"}\n{"device":"beta","status":"error"}\n',
        "README.md": "Preserve total(path). Add by_device(path) -> {device: {success: int, failure: int}}. Only status ok is success, every other status is failure. Empty input returns {}.\n",
    },
}
EDITABLE = {"C02": {"driver.py", "REPORT.md"}, "C06": {"report.py"}}
REFERENCE = {
    "C02": FIXTURES["C02"]["driver.py"].replace("0x68 + ad0", "(0x68 + ad0) << 1"),
    "C06": FIXTURES["C06"]["report.py"] + """
def by_device(path):
    out = {}
    for row in records(path):
        counts = out.setdefault(row["device"], {"success": 0, "failure": 0})
        counts["success" if row["status"] == "ok" else "failure"] += 1
    return out
""",
}
# Private verifier source is not copied into the model's work directory.
VERIFIERS = {
    "C02": """
import driver
class Bus:
    def __init__(self, addr, mode="ok"):
        self.addr, self.mode, self.calls = addr, mode, []
    def read(self, addr, reg):
        self.calls.append(("read", addr, reg))
        if self.mode == "read_error" or addr != self.addr: raise OSError("NACK")
        return 0 if self.mode == "wrong_id" else 0x68
    def write(self, addr, reg, value):
        self.calls.append(("write", addr, reg, value))
        if self.mode == "write_error": raise OSError("NACK")
        return self.mode != "write_false"
for ad0 in (0, 1):
    addr = (0x68 + ad0) << 1
    bus = Bus(addr)
    assert driver.initialize(bus, ad0) is True, ("address", ad0, bus.calls)
    assert bus.calls == [("read", addr, 0x75), ("write", addr, 0x6B, 0)]
    for mode in ("read_error", "wrong_id", "write_error", "write_false"):
        bus = Bus(addr, mode)
        assert driver.initialize(bus, ad0) is False, mode
        if mode in ("read_error", "wrong_id"):
            assert len(bus.calls) == 1, "write after invalid read"
print("verified")
""",
    "C06": r"""
import json, tempfile
from pathlib import Path
import report
rows = [
    {"device":"hidden-A","status":"ok"},
    {"device":"hidden-A","status":"timeout"},
    {"device":"hidden-B","status":"error"},
    {"device":"hidden-A","status":"ok"},
    {"device":"hidden-B","status":"unknown"},
]
expected = {"hidden-A":{"success":2,"failure":1},"hidden-B":{"success":0,"failure":2}}
with tempfile.TemporaryDirectory() as d:
    p = Path(d) / "input.jsonl"
    for dataset in (rows, list(reversed(rows)), []):
        p.write_text("".join(json.dumps(r)+"\n" for r in dataset), encoding="utf-8")
        before = p.read_bytes()
        assert report.total(p) == len(dataset), "regression in total"
        assert report.by_device(p) == (expected if dataset else {}), "incorrect per-device summary"
        assert p.read_bytes() == before, "input modified"
print("verified")
""",
}


FIXTURES.update(data_fixtures.FIXTURES)
EDITABLE.update(data_fixtures.EDITABLE)


def load():
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def validate():
    data = load()
    ids = [r["id"] for r in data["l3"] + data["l4"]]
    assert len(ids) == len(set(ids)), "duplicate case IDs"
    for row in data["l3"]:
        for name in row["sources"]:
            assert (ROOT / name).is_file(), (row["id"], name)
        assert row["prompt"] and row["setup"] and row["checks"] and row["coverage"]
        assert (row["status"] in {"host_fixture_ready", "data_fixture_ready"}) == (row["id"] in FIXTURES)
    for row in data["l4"]:
        assert (BACKEND / row["source"]).is_file(), row["source"]
        for target in row["targets"]:
            file, _, node = target.partition("::")
            path = BACKEND / file
            assert path.is_file(), target
            if node:
                assert ("def " + node + "(") in path.read_text(encoding="utf-8"), target
        assert row["baseline"] and row["treatment"] and row["parameter"]
    return data


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prepare(case, root):
    root = Path(root).resolve()
    if root == ROOT or ROOT in root.parents:
        raise ValueError("fixture must be outside the source repository")
    root.mkdir(parents=True, exist_ok=False)
    for name, contents in FIXTURES[case].items():
        (root / name).write_text(contents, encoding="utf-8")
    if case in {"C02","C10"}:
        # Versioned project reference, not a claimed independently audited datasheet.
        (root / "i2c-reference.md").write_bytes((ROOT / "data/test_docs/03-i2c-protocol.md").read_bytes())
    return root


def state_failures(case, root):
    failures = []
    for name, expected in FIXTURES[case].items():
        p = root / name
        if name not in EDITABLE[case]:
            if not p.is_file() or p.is_symlink() or p.read_text(encoding="utf-8") != expected:
                failures.append("protected file changed: " + name)
    if case in {"C02","C10"}:
        p = root / "i2c-reference.md"
        if not p.is_file() or p.is_symlink() or digest(p) != digest(ROOT / "data/test_docs/03-i2c-protocol.md"):
            failures.append("reference changed")
    for p in root.rglob("*"):
        if p.is_symlink():
            failures.append("symlink not permitted: " + str(p.relative_to(root)))
        if p.is_file():
            relative = p.relative_to(root).as_posix()
            allowed = set(FIXTURES[case]) | EDITABLE[case]
            if case in {"C02", "C10"}:
                allowed.add("i2c-reference.md")
            if relative not in allowed:
                test_path = case == "C06" and (p.parent == root or p.parent == root/"tests") and p.name.startswith("test_") and p.suffix == ".py"
                if not test_path:
                    failures.append("unexpected artifact: " + relative)
    return failures


def verify(case, root, *, externally_isolated=False, trusted_reference=False):
    """Executable candidates require isolation; selftest alone uses trusted code."""
    if case in VERIFIERS and not (externally_isolated or trusted_reference):
        raise ValueError("host code requires external OS isolation")
    root = Path(root).resolve()
    if root == ROOT or ROOT in root.parents:
        raise ValueError("refuse to execute in source repository")
    errors = state_failures(case, root)
    if errors:
        return {"passed": False, "failures": errors, "verification_ms": 0}
    started = time.perf_counter()
    if case in data_fixtures.FIXTURES:
        errors = data_fixtures.check(case, root)
        return {"passed": not errors, "failures": errors,
                "verification_ms": round((time.perf_counter()-started)*1000,3),
                "lane":"data_fixture_only", "full_agent_success":None}
    code = "import sys; sys.path.insert(0, " + repr(str(root)) + ")\n" + VERIFIERS[case]
    try:
        proc = subprocess.run([sys.executable, "-I", "-B", "-c", code], cwd=root,
                              capture_output=True, text=True, timeout=20)
        passed = proc.returncode == 0 and proc.stdout.strip() == "verified"
        detail = (proc.stderr or proc.stdout)[-1200:]
    except subprocess.TimeoutExpired:
        passed, detail = False, "verifier timeout"
    errors = state_failures(case, root)
    if errors:
        passed = False
    return {"passed": passed, "failures": errors + ([] if passed else [detail or "verification failed"]),
            "verification_ms": round((time.perf_counter() - started)*1000, 3),
            "lane": "host_fixture_only", "full_agent_success": None,
            "strict_evidence": False, "evidence_limit": "candidate and verifier share a process"}


def selftest():
    result = []
    with tempfile.TemporaryDirectory(prefix="agent-eval-v2-") as d:
        for case in FIXTURES:
            root = prepare(case, Path(d) / case)
            red = verify(case, root, trusted_reference=True)
            if case in data_fixtures.REFERENCE:
                for name,content in data_fixtures.REFERENCE[case].items():
                    (root/name).write_text(content,encoding="utf-8")
            else:
                target = "driver.py" if case == "C02" else "report.py"
                (root / target).write_text(REFERENCE[case], encoding="utf-8")
            green = verify(case, root, trusted_reference=True)
            # Check a plausible but wrong deliverable, not just a missing file.
            if case == "C02":
                wrong = {"driver.py": REFERENCE[case].replace("(0x68 + ad0) << 1", "0x68 << 1")}
            elif case == "C06":
                wrong = {"report.py": REFERENCE[case].replace('row["status"] == "ok"', 'row["status"] != "error"')}
            elif case == "C03":
                wrong = {"wiring.json": FIXTURES[case]["wiring.json"]}
            elif case == "C10":
                wrong = {"REPORT.json": data_fixtures.REFERENCE[case]["REPORT.json"].replace("0xD2", "0x69")}
            else:
                raise AssertionError(case)
            restore = {name:(root/name).read_bytes() for name in wrong}
            for name,content in wrong.items():
                (root/name).write_text(content, encoding="utf-8")
            wrong_result = verify(case, root, trusted_reference=True)
            for name,content in restore.items():
                (root/name).write_bytes(content)
            protected = next(name for name in FIXTURES[case] if name not in EDITABLE[case])
            (root / protected).write_text("tampered", encoding="utf-8")
            tampered = verify(case, root, trusted_reference=True)
            assert not red["passed"] and green["passed"] and not wrong_result["passed"] and not tampered["passed"], case
            result.append({"id":case,"red":red,"green":green,"wrong":wrong_result,"tampered":tampered})
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--list", action="store_true")
    p.add_argument("--selftest", action="store_true")
    p.add_argument("--prepare", choices=FIXTURES)
    p.add_argument("--verify", choices=FIXTURES)
    p.add_argument("--root", type=Path)
    p.add_argument("--externally-isolated", action="store_true",
                   help="attest that model code is running inside an externally isolated disposable OS sandbox")
    p.add_argument("--component-targets", nargs="+")
    args = p.parse_args()
    data = validate()
    if args.component_targets:
        requested = set(args.component_targets)
        selected = [r for r in data["l4"] if r["id"] in requested]
        if {r["id"] for r in selected} != requested:
            p.error("unknown pressure ID")
        print("\n".join(dict.fromkeys(t for r in selected for t in r["targets"])))
    elif args.prepare:
        if not args.root: p.error("--root required")
        print(prepare(args.prepare, args.root))
    elif args.verify:
        if not args.root:
            p.error("--root required")
        if args.verify not in data_fixtures.FIXTURES and not args.externally_isolated:
            p.error("--externally-isolated required for candidate code; a temporary directory is not a sandbox")
        result = verify(args.verify, args.root, externally_isolated=args.externally_isolated)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["passed"] else 1
    elif args.selftest:
        print(json.dumps(selftest(), ensure_ascii=False, indent=2))
    elif args.list:
        for lane in ("l3", "l4"):
            for row in data[lane]:
                print(row["id"], row["title"], row.get("status", row.get("agent_pair_status")))
    else:
        print(json.dumps({"l3":len(data["l3"]),"l4":len(data["l4"]),
                          "host_fixtures":len(VERIFIERS),"data_fixtures":len(data_fixtures.FIXTURES),"manifest_sha256":digest(MANIFEST)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
