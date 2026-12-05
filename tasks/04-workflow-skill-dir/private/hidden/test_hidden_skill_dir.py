"""Hidden tests: a skill saved through the skill system must be usable by workflow nodes.

Only the behavior stated in TASK.md is asserted:
- Skill node and LLM node can load a skill that the skill system just saved.
- A genuinely missing skill still errors.
- Nodes without a skill reference keep working.
"""
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from app.core.skill.skill_loader import SkillLoader
from app.core.workflow import workflow_nodes
from app.core.workflow.workflow_context import ExecutionContext

SKILL_NAME = "hidden-dir-probe"
SKILL_CONTENT = """---
name: hidden-dir-probe
description: Hidden probe skill
inputs:
  - name: text
    label: Text
    type: text
    required: true
---

Analyze {{text}}"""


def _workspace() -> Path:
    # This file is copied to <workspace>/backend/tests/ by the verifier.
    return Path(__file__).resolve().parents[2]


@pytest.fixture
def saved_skill():
    skills_dir = _workspace() / "backend" / "data" / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(skills_dir / SKILL_NAME, ignore_errors=True)
    SkillLoader(skills_dir).create_skill(SKILL_NAME, SKILL_CONTENT)
    try:
        yield skills_dir
    finally:
        shutil.rmtree(skills_dir / SKILL_NAME, ignore_errors=True)


def _get_input(node_id, ctx):
    return "risk text"


class _FakeExecutor:
    async def execute(self, skill, inputs):
        yield 'event: token\ndata: {"content": "ok"}\n\n'
        yield 'event: done\ndata: {"status": "ok"}\n\n'


async def _collect(agen):
    return [event async for event in agen]


@pytest.mark.asyncio
async def test_skill_node_loads_skill_saved_by_skill_system(saved_skill):
    node = {"id": "skill-1", "type": "skill", "data": {"skillName": SKILL_NAME}}
    ctx = ExecutionContext("risk text")

    with patch.object(
        workflow_nodes, "get_skill_executor", return_value=_FakeExecutor()
    ):
        events = await _collect(
            workflow_nodes.execute_skill_node(node, ctx, _get_input)
        )

    assert not any(e["type"] == "node_error" for e in events), events
    complete = [e for e in events if e["type"] == "node_complete"]
    assert complete, events
    assert complete[0]["output"] == "ok"


@pytest.mark.asyncio
async def test_llm_node_loads_skill_saved_by_skill_system(saved_skill):
    node = {"id": "llm-1", "type": "llm", "data": {"skillName": SKILL_NAME}}
    ctx = ExecutionContext("risk text")

    async def fake_stream(messages, temperature=0.7):
        yield "ok"

    with patch.object(workflow_nodes, "chat_completion_stream", fake_stream):
        events = await _collect(
            workflow_nodes.execute_llm_node(node, ctx, _get_input)
        )

    assert not any(e["type"] == "node_error" for e in events), events
    assert any(
        e["type"] == "thought" and e.get("type_detail") == "skill_loaded"
        for e in events
    ), events
    assert any(e["type"] == "node_complete" for e in events), events


@pytest.mark.asyncio
async def test_skill_node_missing_skill_still_errors():
    node = {
        "id": "skill-2",
        "type": "skill",
        "data": {"skillName": "definitely-missing-xyz"},
    }
    ctx = ExecutionContext("risk text")

    with patch.object(
        workflow_nodes, "get_skill_executor", return_value=_FakeExecutor()
    ):
        events = await _collect(
            workflow_nodes.execute_skill_node(node, ctx, _get_input)
        )

    assert any(e["type"] == "node_error" for e in events), events


@pytest.mark.asyncio
async def test_llm_node_missing_skill_still_errors():
    node = {
        "id": "llm-2",
        "type": "llm",
        "data": {"skillName": "definitely-missing-xyz"},
    }
    ctx = ExecutionContext("risk text")

    async def fake_stream(messages, temperature=0.7):
        yield "should-not-run"

    with patch.object(workflow_nodes, "chat_completion_stream", fake_stream):
        events = await _collect(
            workflow_nodes.execute_llm_node(node, ctx, _get_input)
        )

    assert any(e["type"] == "node_error" for e in events), events


@pytest.mark.asyncio
async def test_llm_node_without_skill_still_generates():
    node = {"id": "llm-3", "type": "llm", "data": {"systemPrompt": "Be brief."}}
    ctx = ExecutionContext("risk text")

    async def fake_stream(messages, temperature=0.7):
        yield "ok"

    with patch.object(workflow_nodes, "chat_completion_stream", fake_stream):
        events = await _collect(
            workflow_nodes.execute_llm_node(node, ctx, _get_input)
        )

    assert not any(e["type"] == "node_error" for e in events), events
    complete = [e for e in events if e["type"] == "node_complete"]
    assert complete and complete[0]["output"] == "ok"


@pytest.mark.asyncio
async def test_skill_node_without_skill_name_still_errors():
    node = {"id": "skill-3", "type": "skill", "data": {}}
    ctx = ExecutionContext("risk text")

    events = await _collect(workflow_nodes.execute_skill_node(node, ctx, _get_input))

    assert any(e["type"] == "node_error" for e in events), events
    assert any("Skill not selected" in e.get("error", "") for e in events), events
