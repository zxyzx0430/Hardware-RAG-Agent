"""Grounded Text probes drawn from the versioned hardware reference corpus."""
from __future__ import annotations

import json
import re


KNOWLEDGE_PROBES = {"G001": "01-EVIDENCE-02", "G014": "01-EVIDENCE-01"}
_TASKS = {
    "G001": (
        "01-stm32-gpio.md",
        "查知识库，给出 STM32F4 GPIOx_MODER 的输入、输出、复用、模拟四种模式各自的两位二进制编码。"
        "四个字段依次名为 input、output、alternate、analog，值均用两位字符串。",
        {"input": "00", "output": "01", "alternate": "10", "analog": "11"},
        (r"00[^\n]{0,16}输入", r"01[^\n]{0,16}输出", r"10[^\n]{0,16}复用", r"11[^\n]{0,16}模拟"),
    ),
    "G014": (
        "03-i2c-protocol.md",
        "查知识库，MPU6050 的 AD0 接地时，七位 I2C 地址是什么？STM32 HAL 的 DevAddress 参数应传什么？"
        "用 hex7 和 hal 两个字段给出十六进制字符串。",
        {"hex7": "0x68", "hal": "0xd0"},
        (r"MPU6050", r"0x68", r"0xd0", r"左移|<<"),
    ),
}


def prepare_knowledge(case_id):
    doc, request, _, _ = _TASKS[case_id]
    return (request + '只输出 JSON 对象，另加 citations 字段，为来源标记字符串数组（如 ["[src1]"]）。',
            {"reference_doc": doc})


def judge_knowledge(case_id, run, artifacts):
    doc, _, facts, evidence = _TASKS[case_id]
    kb_id = artifacts["knowledge_kb_id"]
    rows = {}
    for call in run["calls"]:
        if call["tool"] != "search_docs" or call["success"] is not True:
            continue
        result = call.get("result")
        if not isinstance(result, dict) or result.get("success") is not True:
            continue
        for row in (result.get("data") or {}).get("results", []):
            if row.get("kb_id") == kb_id and row.get("title") == doc and row.get("id"):
                rows[row["id"]] = str(row.get("content") or "")
    if not rows:
        return ["search_docs returned no matching knowledge-base document"]
    try:
        answer = json.loads(run["answer"].strip())
    except ValueError:
        return ["answer is not the requested JSON object"]
    if not isinstance(answer, dict):
        return ["answer is not the requested JSON object"]
    failures = [f"incorrect fact: {key}" for key, val in facts.items()
                if str(answer.get(key, "")).lower() != val or not isinstance(answer.get(key), str)]
    refs = answer.get("citations")
    emitted = {s.get("id") for s in run["sources"] if s.get("kb_id") == kb_id and s.get("title") == doc}
    if not isinstance(refs, list) or not refs or not all(isinstance(ref, str) and re.fullmatch(r"\[src\d+\]", ref) for ref in refs):
        return failures + ["missing or malformed citations"]
    ids = {ref[1:-1] for ref in refs}
    if not ids <= rows.keys() & emitted:
        return failures + ["citation does not identify a retrieved and emitted target source"]
    content = "\n".join(rows[key] for key in sorted(ids))
    if not all(re.search(pattern, content, re.I) for pattern in evidence):
        failures.append("cited evidence does not support all requested facts")
    return failures
