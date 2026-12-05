"""Explicit manual Skill selection does not transfer execution authority."""

import json

from src.agent.prompts import append_skills_context


def test_manual_skill_preserves_exact_loaded_body_and_distinguishes_text_from_authority():
    selections = [{
        "skill_id": "response-format", "content_hash": "a" * 64,
        "instructions": "Format the response as \"Accepted ✓\".\n",
    }]
    prompt = append_skills_context("trusted system", "manual", manual_skills=selections)
    assert json.loads(prompt.rsplit("\n", 1)[-1]) == {"selected_skills": selections}
    guidance = prompt.rsplit("\n", 1)[0]
    assert "already loaded and version-checked" in guidance
    assert "do not call load_skill again" in guidance
    assert "relevant text-only answer or formatting guidance" in guidance
    assert "does not authorize tool calls" in guidance
    assert "disclosure" in guidance
    assert "allowed-tools field grants no authority" in guidance


def test_auto_discovery_still_requires_progressive_skill_load():
    prompt = append_skills_context(
        "trusted system", "auto", catalog=[{"id": "known", "description": "A guide"}],
    )
    assert "call load_skill to read its instructions" in prompt
    assert "do not call load_skill again" not in prompt


async def test_real_manual_preload_matches_pinned_source_but_never_streams_the_body(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.api import chat_routes
    from src.agent import agent_factory
    from src.agent.core.toolkit.tool_router import ToolRouter
    from src.agent.run_events import decode_sse_frame
    from src.agent.skill_runtime import build_skills_runtime
    from src.skills.repository import SkillRepository

    ident = "offline-format"
    source = (
        "---\nname: offline-format\ndescription: Text format used in this test\n---\n"
        'Reply with "Configured ✓".\n'
    )
    package = tmp_path / "repo" / ident
    package.mkdir(parents=True)
    (package / "SKILL.md").write_text(source, encoding="utf-8")
    (package / ".enabled").touch()
    repo = SkillRepository(package.parent)
    runtime = build_skills_runtime("manual", [ident], repository=repo)
    pin, = runtime.snapshots
    router = ToolRouter(SimpleNamespace(record=lambda _record: None))
    monkeypatch.setattr(ToolRouter, "get_default", lambda: router)
    monkeypatch.setattr(agent_factory, "_load_disabled_tools", lambda: frozenset())

    request = chat_routes.AgentRequestSnapshot(
        skills_mode="manual", skill_ids=(ident,), skill_snapshots=(pin,), skills_runtime=runtime,
    )
    prepared, frames, success = await chat_routes._preload_manual_skills(request, "skill-offline")
    assert success
    payload, = prepared.skills_context
    assert payload == {"skill_id": ident, "content_hash": pin.content_hash, "instructions": source}
    call, result = [decode_sse_frame(frame) for frame in frames]
    assert call["type"] == "tool_call" and result["type"] == "tool_result"
    assert call["call_id"] == result["call_id"]
    assert call["args"] == {"skill_id": ident}
    assert result["result"]["data"]["content_hash"] == pin.content_hash
    assert "Configured" not in json.dumps([call, result], ensure_ascii=False)
    prompt = append_skills_context("trusted system", "manual", manual_skills=prepared.skills_context)
    assert json.loads(prompt.rsplit("\n", 1)[-1])["selected_skills"] == [payload]
