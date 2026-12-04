"""Real local MCP fixture lifecycle, without a model or backend Agent run."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from . import eval_v2_mcp_pressure as pressure


MARKER = "FIX-0123456789ABCDEF0123"
SERVICE = Path(__file__).with_name("eval_v2_mcp_service.py")


def start(root):
    return subprocess.Popen(
        [sys.executable, str(SERVICE), "--receipt-dir", str(root), "--marker", MARKER],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8",
    )


def call(proc, value):
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": "echo", "arguments": {"text": value}}}) + "\n")
    proc.stdin.flush()
    return json.loads(proc.stdout.readline())


def close(proc):
    proc.stdin.close()
    assert proc.wait(timeout=10) == 0
    proc.stdout.close()
    proc.stderr.close()


def test_real_stop_and_restart_have_independent_receipts(tmp_path):
    first = start(tmp_path)
    try:
        assert call(first, MARKER)["result"]["isError"] is False
        before = pressure.wait_generations(tmp_path, 1)
        old = next(iter(before))
        assert pressure.calls(before[old]) == [{"name": "echo", "args": {"text": MARKER}}]
        identity = pressure.process_identity(before[old], tmp_path, MARKER)
        close(first)
        stopped = pressure.wait_stopped(tmp_path, old, before[old], identity, timeout=1)
        assert pressure.stop_observed(stopped[old])
        with pytest.raises(ValueError):
            first.stdin.write("{}\n")
        second = start(tmp_path)
        try:
            assert call(second, MARKER)["result"]["isError"] is False
            restarted = pressure.wait_generations(tmp_path, 2)
            new = next(k for k in restarted if k != old)
            new_identity = pressure.process_identity(restarted[new], tmp_path, MARKER)
            assert (identity.pid, identity.create_time()) != (new_identity.pid, new_identity.create_time())
            assert restarted[old] == stopped[old]
            assert pressure.calls(restarted[new]) == [{"name": "echo", "args": {"text": MARKER}}]
        finally:
            close(second)
    finally:
        if first.poll() is None:
            first.kill()
            first.wait(timeout=10)


def test_no_stop_receipt_is_not_success_and_invalid_call_is_logged(tmp_path):
    proc = start(tmp_path)
    try:
        assert call(proc, "WRONG")["result"]["isError"] is True
        before = pressure.wait_generations(tmp_path, 1)
        generation = next(iter(before))
        assert pressure.calls(before[generation]) == [{"name": "echo", "args": {"text": "WRONG"}}]
        identity = pressure.process_identity(before[generation], tmp_path, MARKER)
        with pytest.raises(ValueError, match="stop receipt unavailable"):
            pressure.wait_stopped(tmp_path, generation, before[generation], identity, timeout=0)
    finally:
        close(proc)


def test_changed_history_is_rejected(tmp_path):
    generation = "a" * 32
    path = tmp_path / (generation + ".jsonl")
    started = {"event": "started", "generation": generation, "pid": 1}
    path.write_text(json.dumps(started) + "\n", encoding="utf-8")
    before = [dict(started, pid=2)]
    with pytest.raises(pressure.ProbeFailure, match="history changed"):
        pressure.wait_stopped(tmp_path, generation, before, None, timeout=0)


def test_eof_receipt_alone_does_not_prove_process_exit(tmp_path):
    proc = start(tmp_path)
    try:
        before = pressure.wait_generations(tmp_path, 1)
        generation = next(iter(before))
        identity = pressure.process_identity(before[generation], tmp_path, MARKER)
        with (tmp_path / (generation + ".jsonl")).open("a", encoding="utf-8") as journal:
            journal.write(json.dumps({"event": "stdin_closed", "generation": generation}) + "\n")
        with pytest.raises(ValueError, match="stop receipt unavailable"):
            pressure.wait_stopped(tmp_path, generation, before[generation], identity, timeout=0)
        assert proc.poll() is None
    finally:
        close(proc)


def test_unrelated_pid_and_wrong_fixture_are_not_process_evidence(tmp_path):
    proc = start(tmp_path)
    try:
        rows = next(iter(pressure.wait_generations(tmp_path, 1).values()))
        with pytest.raises(ValueError, match="command does not match"):
            pressure.process_identity([dict(rows[0], pid=os.getpid())], tmp_path, MARKER)
        with pytest.raises(ValueError, match="command does not match"):
            pressure.process_identity(rows, tmp_path, "WRONG")
        with pytest.raises(ValueError, match="command does not match"):
            pressure.process_identity(rows, tmp_path / "other", MARKER)
    finally:
        close(proc)
