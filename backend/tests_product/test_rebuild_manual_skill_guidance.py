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
