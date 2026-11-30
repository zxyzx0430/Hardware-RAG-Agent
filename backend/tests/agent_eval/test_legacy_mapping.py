"""Check that the historical migration ledger stays traceable to both suites."""
from collections import Counter
from pathlib import Path
import re

import yaml

ROOT = Path(__file__).parent
ROW = re.compile(r"^\| (T[1-4]-\d{3}) \| (保留|合并|独立运行|真实缺口) \| ([^|]+) \| ([^|]+) \|$", re.M)


def _cases(directory):
    cases = []
    for path in sorted(directory.glob("*.yaml")):
        cases.extend(yaml.safe_load(path.read_text(encoding="utf-8"))["cases"])
    return cases


def test_legacy_mapping_covers_each_case_and_references_existing_targets():
    old = _cases(ROOT / "cases")
    new = _cases(ROOT / "golden_cases")
    old_ids = [case["id"] for case in old]
    new_ids = [case["id"] for case in new]
    assert len(old_ids) == len(set(old_ids)) == 111
    assert len(new_ids) == len(set(new_ids)) == 116

    document = (ROOT / "LEGACY_MAPPING.md").read_text(encoding="utf-8")
    rows = ROW.findall(document)
    counts = Counter(row[0] for row in rows)
    assert set(counts) == set(old_ids)
    assert all(count == 1 for count in counts.values())
    categories = Counter(row[1] for row in rows)
    for category in ("保留", "合并", "独立运行", "真实缺口"):
        assert f"{category} {categories[category]}" in document
    for old_id, category, targets, reason in rows:
        assert reason.strip(), old_id
        if targets != "—":
            assert set(targets.split(",")) <= set(new_ids), old_id
        else:
            assert category == "独立运行", old_id


def test_independent_retrieval_references_same_questions():
    rag_path = ROOT.parent / "rag_eval" / "golden_dataset.yaml"
    samples = yaml.safe_load(rag_path.read_text(encoding="utf-8"))["samples"]
    rag = {sample["id"]: sample["question"] for sample in samples}
    old = {case["id"]: case for case in _cases(ROOT / "cases")}
    rows = {row[0]: row for row in ROW.findall((ROOT / "LEGACY_MAPPING.md").read_text(encoding="utf-8"))}
    for old_id, case in old.items():
        if old_id.startswith("T3-"):
            assert rows[old_id][1] == "独立运行"
            match = re.search(r"\bG\d{3}\b", rows[old_id][3])
            assert match and rag[match.group()] == case["question"], old_id
