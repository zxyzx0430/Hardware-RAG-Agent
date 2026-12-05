// Run from repository root (with frontend dependencies installed):
// ln -s frontend/node_modules node_modules  # only if root node_modules is absent
// frontend/node_modules/.bin/vitest run --config frontend/vitest.config.ts backend/tests_product/versioned_write_browser.test.ts
// Real chat store, SSE reader and CRUD client; fixture substitutes the HTTP peer.
const runId = "versioned-browser-run";
const incarnation = "4".repeat(32);
const callId = "explicit-confirmed-call";
const calls = [{ name: "write_file", args: { path: "notes.txt", content: "synthetic" }, call_id: callId, risk_level: "high" }];
const rows = new Map<string, Record<string, unknown>>();
const writes: Record<string, unknown>[] = [];
const resumeBodies: unknown[] = [];

function sse(events: Record<string, unknown>[], first: number, after?: number) {
  const raw = events.map((event, index) => {
    const seq = first + index;
    return `id: ${runId}:${seq}\ndata: ${JSON.stringify({ ...event, run_id: runId, seq })}\n\n`;
  }).join("");
  return new Response(raw, {
    headers: {
      "Content-Type": "text/event-stream",
      "X-Run-Id": runId,
      ...(after === undefined ? {} : { "X-Resume-After": String(after) }),
    },
  });
}
const json = (data: unknown) => Response.json({ success: true, data });

describe("owner-versioned chat through the product client", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it.each(["normal", "gap", "finished"])("commits the restored assistant row once (%s)", async (variant) => {
    const gap = variant === "gap";
    const finishedBeforeReload = variant === "finished";
    const sid = `versioned-browser-session-${variant}`;
    vi.resetModules();
    localStorage.clear();
    rows.clear();
    writes.length = 0;
    resumeBodies.length = 0;
    let status = "running";
    let originalUserId: string | undefined;
    let historyModeEnabled = false;
    const initialEvents = [
      { type: "run_started" },
      { type: "text", content: "Awaiting approval." },
      { type: "tool_call", tool: "write_file", call_id: callId, args: calls[0].args },
      { type: "tool_confirm_required", calls, count: 1 },
      { type: "done", success: true, completed: false, awaiting_confirmation: true },
    ];
    const resumeEvents = [
      { type: "approval_decision", call_id: callId, decision: "allow" },
      { type: "tool_call", tool: "write_file", call_id: callId, args: calls[0].args, phase: "execution" },
      { type: "tool_result", tool: "write_file", call_id: callId, success: true, result: { ok: true } },
      { type: "text", content: " Saved." },
      { type: "done", success: true, completed: true },
    ];
    localStorage.setItem("hwrag_sessions", JSON.stringify([{
      id: sid, title: "Synthetic fixture", preview: "", model: "", createdAt: 1,
      project: "", pinned: false, msgCount: 0, contextWindow: 262144,
    }]));
    localStorage.setItem("hwrag_active_session", JSON.stringify(sid));
    vi.stubGlobal("fetch", vi.fn(async (input: string, init?: RequestInit) => {
      const path = new URL(input, "http://localhost").pathname.replace("/api/", "");
      if (path === `sessions/${sid}/history-mode`) {
        const bootstrap = new URL(input, "http://localhost").searchParams.get("bootstrap_empty") !== "false";
        if (bootstrap) historyModeEnabled = true;
        return json(historyModeEnabled
          ? { session_id: sid, mode: "owner_v1", incarnation_id: incarnation }
          : { session_id: sid, mode: "legacy" });
      }
      if (path === "chat") {
        const payload = JSON.parse(String(init?.body));
        expect(rows.size).toBe(1);
        expect(payload.history_mode).toBe("server");
        expect(payload.messages).toEqual([
          { role: "system", content: "用户引用了之前的对话内容：\n> Source context." },
          { role: "user", content: "Save the sample notes.", message_id: originalUserId },
        ]);
        status = "awaiting_confirmation";
        return sse(initialEvents, 1);
      }
      if (path === "agent-sandbox/resume") {
        resumeBodies.push(JSON.parse(String(init?.body)));
        status = "completed";
        return gap ? sse(resumeEvents.slice(2), 8, 5) : sse(resumeEvents, 6, 5);
      }
      if (path === `runs/${runId}/events`) {
        const after = new URL(input, "http://localhost").searchParams.get("after");
        if (after === null || after === "0") return sse(
          status === "awaiting_confirmation" ? initialEvents : [...initialEvents, ...resumeEvents], 1,
        );
        expect(gap).toBe(true);
        expect(after).toBe("5");
        return sse(resumeEvents, 6);
      }
      if (path === `sessions/${sid}/messages/append-v1`) {
        const row = JSON.parse(String(init?.body));
        expect(row.expected_incarnation_id).toBe(incarnation);
        if (row.role === "user") originalUserId = row.id;
        if (row.role === "assistant") expect(status).toBe("completed");
        writes.push(row);
        rows.set(row.id, { ...row, created_at: "2026-12-01T00:00:00Z" });
        return json({ id: row.id, status: "saved", message_revision: rows.size, created_at: "2026-12-01T00:00:00Z" });
      }
      if (path === `sessions/${sid}/messages`) {
        expect(init?.method).not.toBe("POST");
        return json({ messages: [...rows.values()] });
      }
      if (path === `sessions/${sid}/runs/active`) {
        const active = status === "awaiting_confirmation" ? {
          id: runId, status, last_event_seq: 5,
          pending_approvals: [{
            id: "approval-1", run_id: runId, call_id: callId, tool_name: calls[0].name,
            args: calls[0].args, risk_level: "high", status: "pending",
          }],
        } : null;
        return Response.json({ success: true, session_id: sid, active_run: active, runs: active ? [active] : [] });
      }
      if (path === `runs/${runId}`) return Response.json({
        success: true, status, run: { id: runId, status, last_event_seq: status === "completed" ? 10 : 5 },
      });
      return json({});
    }));

    const before = (await import("../../frontend/src/stores/useChatStore")).useChatStore;
    expect(await before.getState().enableVersionedHistory(sid)).toBe(true);
    await before.getState().sendMessage("Save the sample notes.", [], {
      id: "quote-fixture", role: "assistant", content: "Source context.", timestamp: 1,
    });
    await vi.waitFor(() => {
      expect(rows.size).toBe(1); // No immutable assistant row while paused.
      expect(before.getState().isStreaming).toBe(false);
      expect(before.getState().pendingConfirm?.calls[0].call_id).toBe(callId);
      expect(before.getState().pendingSaveBySession[sid]).toBeUndefined();
    });
    const assistantId = before.getState().messages.at(-1)?.id;
    expect(assistantId).toBeTruthy();

    // Fresh JS page with no locally tracked ID: the persisted server pause
    // must reconstruct the permission card, with no cached request payload.
    (await import("../../frontend/src/utils/runRecovery")).flushRunRecords();
    localStorage.removeItem("hwrag_active_runs_v1");
    vi.resetModules();
    const after = (await import("../../frontend/src/stores/useChatStore")).useChatStore;
    if (finishedBeforeReload) status = "completed"; // approval happened in the other client
    await after.getState().fetchMessages(sid);
    if (!finishedBeforeReload) {
      await vi.waitFor(() => expect(after.getState().pendingConfirm?.calls[0].call_id).toBe(callId));
      expect(after.getState()._lastAgentPayload).toBeNull();
      after.getState().resumeAgent("allow");
      after.getState().resumeAgent("allow"); // duplicate click, same pause
    }
    await vi.waitFor(() => {
      expect(after.getState().isStreaming).toBe(false);
      expect(after.getState().pendingSaveBySession[sid]).toBeUndefined();
      expect(String(rows.get(String(assistantId))?.content).replace(/\s+/g, " ")).toBe("Awaiting approval. Saved.");
    });

    expect(resumeBodies).toEqual(finishedBeforeReload
      ? []
      : [{ decision: "allow", call_id: callId, run_id: runId }]);
    expect(rows.size).toBe(2);
    expect(writes.filter((row) => row.role === "user")).toHaveLength(1);
    const terminalWrites = writes.filter((row) => row.role === "assistant");
    expect(terminalWrites).toHaveLength(1);
    expect(terminalWrites[0].id).toBe(assistantId);
    const activity = terminalWrites[0].activity as { status: string; steps: { type: string }[] };
    expect(activity.status).toBe("done");
    expect(activity.steps.filter((step) => step.type === "tool")).toEqual([
      expect.objectContaining({ call_id: callId, status: "done" }),
    ]);
  });
});
