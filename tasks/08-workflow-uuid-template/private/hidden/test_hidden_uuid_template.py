"""Hidden tests: hyphenated (UUID) workflow node IDs must work in templates.

Only the behavior stated in TASK.md is asserted:
- condition expressions and prompt templates resolve outputs of UUID node IDs
- the true/false branch routing follows the expression result
- plain IDs, nested variable paths and condition pass-through keep working
"""
from datetime import datetime, timezone

import pytest

from app.core.workflow.workflow_context import ExecutionContext, safe_eval
from app.core.workflow.workflow_engine import WorkflowEngine
from app.models.workflow import GraphData, Workflow

UUID_START = "beddf374-3de6-4aba-bd0e-03a49b5baac7"
UUID_COND = "4ba79d4a-1111-4222-8333-944455556666"
TEXT = "项目存在进度风险，需要关注资源。"


def _workflow(nodes, edges):
    now = datetime.now(timezone.utc)
    return Workflow(
        id="wf-hidden-uuid",
        name="Hidden UUID",
        description=None,
        graph_data=GraphData(nodes=nodes, edges=edges),
        created_at=now,
        updated_at=now,
    )


def _graph():
    nodes = [
        {"id": UUID_START, "type": "start", "data": {}},
        {
            "id": UUID_COND,
            "type": "condition",
            "data": {"expression": '"风险" in {{%s.output}}' % UUID_START},
        },
        {"id": "end-true", "type": "end", "data": {}},
        {"id": "end-false", "type": "end", "data": {}},
    ]
    edges = [
        {"source": UUID_START, "target": UUID_COND},
        {"source": UUID_COND, "target": "end-true", "sourceHandle": "true"},
        {"source": UUID_COND, "target": "end-false", "sourceHandle": "false"},
    ]
    return nodes, edges


async def _run(text):
    nodes, edges = _graph()
    return [event async for event in WorkflowEngine(_workflow(nodes, edges)).execute(text)]


def _started(events):
    return [e.get("node_id") for e in events if e.get("type") == "node_start"]


def test_uuid_id_resolves_in_condition_expression():
    ctx = ExecutionContext(TEXT)
    ctx.set_output(UUID_START, TEXT)

    resolved = ctx.resolve_expression('"风险" in {{%s.output}}' % UUID_START)

    assert "{{" not in resolved
    assert safe_eval(resolved) is True


def test_uuid_id_resolves_in_prompt_template():
    ctx = ExecutionContext(TEXT)
    ctx.set_output(UUID_START, TEXT)

    rendered = ctx.resolve_template("请分析：{{%s.output}}" % UUID_START)

    assert TEXT in rendered
    assert "{{" not in rendered


@pytest.mark.asyncio
async def test_engine_takes_true_branch_for_uuid_condition():
    events = await _run(TEXT)

    started = _started(events)
    assert "end-true" in started
    assert "end-false" not in started
    assert events[-1]["type"] == "workflow_complete"
    assert events[-1]["final_output"] == TEXT

    condition_done = [
        e for e in events
        if e.get("type") == "node_complete" and e.get("node_id") == UUID_COND
    ]
    assert condition_done and condition_done[0]["output"] == TEXT


@pytest.mark.asyncio
async def test_engine_takes_false_branch_when_text_absent():
    events = await _run("无关内容")

    started = _started(events)
    assert "end-false" in started
    assert "end-true" not in started
    assert events[-1]["type"] == "workflow_complete"


def test_plain_id_and_nested_paths_still_resolve():
    ctx = ExecutionContext("hello world")
    ctx.set_output("start1", "hello world")
    ctx.variables["group"] = {"output": "nested value"}

    assert ctx.resolve_template("{{start1.output}}") == "hello world"
    assert ctx.resolve_template("{{group.output}}") == "nested value"
    resolved = ctx.resolve_expression('"hello" in {{start1.output}}')
    assert safe_eval(resolved) is True
