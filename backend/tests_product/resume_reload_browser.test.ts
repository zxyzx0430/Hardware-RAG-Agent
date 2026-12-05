// Run from repository root (with frontend dependencies installed):
// ln -s frontend/node_modules node_modules  # only if root node_modules is absent
// frontend/node_modules/.bin/vitest run --config frontend/vitest.config.ts backend/tests_product/resume_reload_browser.test.ts
// Real chat store, SSE reader and CRUD client; fixture substitutes the HTTP peer.
const runId = "reload-browser-run";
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

describe("approved chat reload through the product client", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it.each([false, true])("commits the restored assistant row once (replay gap=%s)", async (gap) => {
    const sid = `reload-browser-session-${gap}`;
    vi.resetModules();
    localStorage.clear();
    rows.clear();
    writes.length = 0;
    resumeBodies.length = 0;
    let status = "running";
    const resumeEvents = [
      { type: "approval_decision", call_id: callId, decision: "allow" },
      { type: "tool_call", tool: "write_file", call_id: callId, args: calls[0].args, phase: "execution", decision_source: "user_allow" },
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
      if (path === "chat") {
        status = "awaiting_confirmation";
        return sse([
          { type: "run_started" },
          { type: "text", content: "Awaiting approval." },
          { type: "tool_call", tool: "write_file", call_id: callId, args: calls[0].args },
          { type: "tool_confirm_required", calls, count: 1 },
          { type: "done", success: true, completed: false, awaiting_confirmation: true },
        ], 1);
      }
      if (path === "agent-sandbox/resume") {
        resumeBodies.push(JSON.parse(String(init?.body)));
        status = "completed";
        return gap ? sse(resumeEvents.slice(2), 8, 5) : sse(resumeEvents, 6, 5);
      }
      if (path === `runs/${runId}/events`) {
        expect(gap).toBe(true);
        expect(new URL(input, "http://localhost").searchParams.get("after")).toBe("5");
        return sse(resumeEvents, 6);
      }
      if (path === `sessions/${sid}/messages`) {
        if (init?.method === "POST") {
          const row = JSON.parse(String(init.body));
          writes.push(row);
          rows.set(row.id, { ...row, created_at: "2026-12-01T00:00:00Z" });
          return json(row);
        }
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
      if (path === `runs/${runId}`) return Response.json({ success: true, status, run: { id: runId, status } });
      return json({});
    }));

    const before = (await import("../../frontend/src/stores/useChatStore")).useChatStore;
    await before.getState().sendMessage("Save the sample notes.");
    await vi.waitFor(() => {
      expect(rows.size).toBe(2);
      expect(before.getState().isStreaming).toBe(false);
      expect(before.getState().pendingConfirm?.calls[0].call_id).toBe(callId);
      expect(before.getState().pendingSaveBySession[sid]).toBeUndefined();
    });
    const assistantId = [...rows.values()].find((row) => row.role === "assistant")?.id;
    expect(assistantId).toBeTruthy();

    // Fresh JS page with no locally tracked ID: the persisted server pause
    // must reconstruct the permission card, with no cached request payload.
    (await import("../../frontend/src/utils/runRecovery")).flushRunRecords();
    localStorage.removeItem("hwrag_active_runs_v1");
    vi.resetModules();
    const after = (await import("../../frontend/src/stores/useChatStore")).useChatStore;
    await after.getState().fetchMessages(sid);
    await vi.waitFor(() => expect(after.getState().pendingConfirm?.calls[0].call_id).toBe(callId));
    expect(after.getState()._lastAgentPayload).toBeNull();
    after.getState().resumeAgent("allow");
    after.getState().resumeAgent("allow"); // duplicate click, same pause
    await vi.waitFor(() => {
      expect(after.getState().isStreaming).toBe(false);
      expect(after.getState().pendingSaveBySession[sid]).toBeUndefined();
      expect(rows.get(String(assistantId))?.content).toBe("Awaiting approval. Saved.");
    });

    expect(resumeBodies).toEqual([{ decision: "allow", call_id: callId, run_id: runId }]);
    expect(rows.size).toBe(2);
    // Let the real 500 ms streaming shard debounce fire, then instantiate a
    // second fresh page, as in the Chromium/FastAPI failure reproduction.
    await new Promise((resolve) => setTimeout(resolve, 600));
    const writesAfterTerminal = writes.length;
    vi.resetModules();
    const reopened = (await import("../../frontend/src/stores/useChatStore")).useChatStore;
    await reopened.getState().fetchMessages(sid);
    expect(writes).toHaveLength(writesAfterTerminal);
    expect(reopened.getState().messages.at(-1)?.activity?.status).toBe("done");
    expect(writes.filter((row) => row.role === "user")).toHaveLength(1);
    const terminalWrites = writes.filter((row) => row.content === "Awaiting approval. Saved.");
    expect(terminalWrites).toHaveLength(1);
    expect(terminalWrites[0].id).toBe(assistantId);
    const activity = terminalWrites[0].activity as { status: string; steps: { type: string }[] };
    expect(activity.status).toBe("done");
    expect(activity.steps.filter((step) => step.type === "tool")).toEqual([
      expect.objectContaining({ call_id: callId, status: "done", decision_source: "user_approved" }),
    ]);
  });
});
