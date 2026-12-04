"""Freshness and false-evidence checks for per-case review records."""
import copy
import json
from dataclasses import replace

import pytest

from .golden import GoldenCase
from . import eval_v2_l1_audit as audit


@pytest.fixture
def fixture(tmp_path):
    files = {
        "docs/contract.md": "contract says safe commands ask\n",
        "backend/src/policy.py": "def check_command(command): return 'ask'\n",
        "backend/tests/test_policy.py": "def test_unsafe():\n    assert check_command('unsafe command') == 'ask'\n",
        "backend/tests/fixture.json": '{"sample":"unsafe command"}\n',
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    case = GoldenCase(id="04-COMMAND-02", module="04", group="COMMAND",
                      initial="initial", action="action", expected="expect ask",
                      contract="docs/contract.md:1", runner="pytest",
                      target="tests/test_policy.py::test_unsafe")
    args = dict(implementation=["backend/src/policy.py"], support=["backend/tests/fixture.json"],
                reviewer="independent reviewer", verdict="partial", rationale="test covers one unsafe command",
                boundary="does not execute a real shell command",
                evidence=[{"file": "backend/src/policy.py", "locator": "def check_command", "analysis": "policy path checked directly"}],
                counterexamples=[{"file": "backend/tests/test_policy.py", "locator": "unsafe command", "analysis": "unsafe input requires confirmation"}])
    return tmp_path, case, args


def test_explicit_review_roundtrip_is_current_not_a_test_pass(fixture):
    root, case, args = fixture
    record = json.loads(json.dumps(audit.create_record(case, root, **args)))
    assert audit.inspect_record(case, root, record) == {
        "status": "current", "verdict": "partial", "boundary": args["boundary"]}
    assert audit.inspect_record(case, root, None) == {"status": "unreviewed"}


@pytest.mark.parametrize("name", ["docs/contract.md", "backend/src/policy.py",
                                  "backend/tests/test_policy.py", "backend/tests/fixture.json"])
def test_changed_contract_implementation_test_or_fixture_invalidates(fixture, name):
    root, case, args = fixture
    record = audit.create_record(case, root, **args)
    with (root / name).open("a", encoding="utf-8") as file:
        file.write("changed\n")
    assert audit.inspect_record(case, root, record)["status"] == "stale"


def test_changed_case_or_deleted_source_is_stale(fixture):
    root, case, args = fixture
    record = audit.create_record(case, root, **args)
    assert audit.inspect_record(replace(case, expected="different expectation"), root, record)["status"] == "stale"
    (root / "backend/tests/test_policy.py").unlink()
    assert audit.inspect_record(case, root, record)["status"] == "stale"


def test_missing_or_tampered_fields_fail_closed(fixture):
    root, case, args = fixture
    record = audit.create_record(case, root, **args)
    changed = copy.deepcopy(record)
    changed["review"]["verdict"] = "full"
    assert audit.inspect_record(case, root, changed)["status"] == "invalid"
    changed = copy.deepcopy(record)
    del changed["review"]["counterexamples"]
    changed["record_sha256"] = audit._digest({k: v for k, v in changed.items() if k != "record_sha256"})
    assert audit.inspect_record(case, root, changed)["status"] == "invalid"


def test_fabricated_locator_and_undeclared_file_rejected_even_with_recomputed_digest(fixture):
    root, case, args = fixture
    for key, value in [("locator", "fabricated source content"), ("file", "docs/unknown.md")]:
        record = audit.create_record(case, root, **args)
        record["review"]["counterexamples"][0][key] = value
        record["record_sha256"] = audit._digest({k: v for k, v in record.items() if k != "record_sha256"})
        assert audit.inspect_record(case, root, record)["status"] == "invalid"


def test_review_cannot_be_created_from_a_bare_full_flag(fixture):
    root, case, args = fixture
    for change in ({"evidence": []}, {"counterexamples": []}, {"implementation": []},
                   {"boundary": ""}, {"reviewer": ""}):
        with pytest.raises(ValueError):
            audit.create_record(case, root, **(args | change | {"verdict": "full"}))


def test_outside_workspace_paths_are_rejected(fixture):
    root, case, args = fixture
    with pytest.raises(ValueError):
        audit.create_record(case, root, **(args | {"implementation": ["../outside.py"]}))


def test_nonexistent_test_selector_rejected(fixture):
    root, case, args = fixture
    with pytest.raises(ValueError, match="selector"):
        audit.create_record(replace(case, target="tests/test_policy.py::test_missing"), root, **args)


def test_nonexistent_contract_line_rejected(fixture):
    root, case, args = fixture
    with pytest.raises(ValueError, match="contract line"):
        audit.create_record(replace(case, contract="docs/contract.md:99"), root, **args)


def test_admission_requires_current_full_review_and_invalidates_on_change(fixture):
    from .eval_v2_full import readiness
    root, case, args = fixture
    record = audit.create_record(case, root, **(args | {"verdict": "full"}))
    data = {"l1": [case], "l2": [], "l3": [], "l4": []}
    def check(value):
        return readiness(data, set(), set(), set(), set(), set(), l1_records={case.id: value}, l1_root=root)
    result = check(record)
    assert result["layers"]["l1"] == {"full": 1}
    assert result["l1_audit"][case.id]["status"] == "current"
    (root / "backend/src/policy.py").write_text("changed implementation\n", encoding="utf-8")
    result = check(record)
    assert result["layers"]["l1"] == {"partial": 1}
    assert result["l1_audit"][case.id]["status"] == "stale"
    assert result["adapters_ready"] is False


def test_record_loader_rejects_duplicate_or_malformed_records(tmp_path):
    path = tmp_path / audit.RECORDS_PATH
    path.parent.mkdir(parents=True)
    assert audit.load_records(tmp_path) == {}
    path.write_text('{"case": {}, "case": {}}', encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        audit.load_records(tmp_path)
    path.write_text('{"case": "full"}', encoding="utf-8")
    with pytest.raises(ValueError, match="invalid L1"):
        audit.load_records(tmp_path)
