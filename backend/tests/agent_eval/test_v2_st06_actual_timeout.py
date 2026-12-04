"""Real ToolRouter timer, selected delayed read, and recovery; no model.

The delay is injected before the real filesystem read, so this does not claim
that an already-running asyncio.to_thread filesystem operation is cancelled.
"""
import asyncio


def test_read_wait_for_timeout_cancels_delayed_coroutine_and_recovers(tmp_path,monkeypatch):
    from src.agent.core.toolkit.tool_router import ToolRouter,_DispatchState
    from src.agent.exceptions import ToolContext
    from src.agent.request_context import activate_tool_context
    from src.agent.tools.groups.file_ops import read_file

    path=tmp_path/"fixture.txt"
    path.write_text("SYNTHETIC_READ_VALUE",encoding="utf-8")
    protected=tmp_path/"protected.txt"
    protected.write_text("unchanged",encoding="utf-8")
    original=read_file._do_read
    state={"phase":"normal","started":0,"cancelled":0,"late_writes":0}

    async def delayed(resolved,offset,limit,max_chars):
        if state["phase"]=="treatment":
            state["started"]+=1
            try:
                await asyncio.sleep(2)
                # Synthetic canary establishes whether this injected coroutine
                # kept running; the production read itself is read-only.
                state["late_writes"]+=1
            except asyncio.CancelledError:
                state["cancelled"]+=1
                raise
        return await original(resolved,offset,limit,max_chars)

    monkeypatch.setattr(read_file,"_do_read",delayed)
    tool=read_file.ReadFileTool(timeout_seconds=1,max_retries=0)
    router=ToolRouter(None)
    ctx=ToolContext(workspace_root=str(tmp_path))

    async def exercise():
        with activate_tool_context(ctx):
            async def invoke():
                dispatch=_DispatchState("fixture",tool,{"path":"fixture.txt"},ctx,0)
                return (await router._run_pipeline(dispatch)).model_dump()
            normal=await invoke()
            state["phase"]="treatment"
            failed=await invoke()
            state["phase"]="recovery"
            recovered=await invoke()
            # Give a leaked injected coroutine an opportunity to execute.
            await asyncio.sleep(1.1)
        return normal,failed,recovered

    normal,failed,recovered=asyncio.run(exercise())
    assert normal["success"] is True and normal["output"]=="SYNTHETIC_READ_VALUE"
    assert failed["success"] is False and failed["error"]["error_type"]=="TIMEOUT"
    assert recovered["success"] is True and recovered["output"]=="SYNTHETIC_READ_VALUE"
    assert state=={"phase":"recovery","started":1,"cancelled":1,"late_writes":0}
    assert path.read_text(encoding="utf-8")=="SYNTHETIC_READ_VALUE"
    assert protected.read_text(encoding="utf-8")=="unchanged"
