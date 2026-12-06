"""Hidden tests: legacy `contains` conditions and unlabeled condition edges.

Only the behavior stated in TASK.md is asserted:
- `A contains B` evaluates as "A contains B" without aborting
- the keyword is case-insensitive and quoted `contains` is not treated as an operator
- condition edges without sourceHandle still route; labeled edges keep their meaning
- existing `in`, UUID templates and explicit branches do not regress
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
        id="wf-hidden-cond",
        name="Hidden Condition",
        description=None,
        graph_data=GraphData(nodes=nodes, edges=edges),
        created_at=now,
        updated_at=now,
    )


def _two_end_graph(expression):
    nodes = [
        {"id": UUID_START, "type": "start", "data": {}},
        {"id": UUID_COND, "type": "condition", "data": {"expression": expression}},
        {"id": "end-true", "type": "end", "data": {}},
        {"id": "end-false", "type": "end", "data": {}},
    ]
    edges = [
        {"source": UUID_START, "target": UUID_COND},
        {"source": UUID_COND, "target": "end-true", "sourceHandle": "true"},
        {"source": UUID_COND, "target": "end-false", "sourceHandle": "false"},
    ]
    return nodes, edges


async def _run(nodes, edges, text=TEXT):
    engine = WorkflowEngine(_workflow(nodes, edges))
    return [event async for event in engine.execute(text)]


def _started(events):
    return [e.get("node_id") for e in events if e.get("type") == "node_start"]


def test_contains_expression_true():
    ctx = ExecutionContext(TEXT)
    ctx.set_output(UUID_START, TEXT)

    resolved = ctx.resolve_expression('{{%s.output}} contains "风险"' % UUID_START)

    assert safe_eval(resolved) is True


def test_contains_expression_false():
    ctx = ExecutionContext("无关内容")
    ctx.set_output(UUID_START, "无关内容")

    resolved = ctx.resolve_expression('{{%s.output}} contains "风险"' % UUID_START)

    assert safe_eval(resolved) is False


def test_contains_keyword_is_case_insensitive_and_quoted_literal_is_kept():
    ctx = ExecutionContext("this contains keyword")
    ctx.set_output(UUID_START, "this contains keyword")

    resolved = ctx.resolve_expression('{{%s.output}} CONTAINS "contains"' % UUID_START)

    assert safe_eval(resolved) is True


@pytest.mark.asyncio
async def test_engine_routes_contains_condition_to_true_branch():
    nodes, edges = _two_end_graph('{{%s.output}} contains "风险"' % UUID_START)

    events = await _run(nodes, edges)

    started = _started(events)
    assert "end-true" in started
    assert "end-false" not in started
    assert events[-1]["type"] == "workflow_complete"
    assert events[-1]["final_output"] == TEXT


@pytest.mark.asyncio
async def test_unlabeled_condition_edge_still_routes():
    nodes = [
        {"id": UUID_START, "type": "start", "data": {}},
        {
            "id": UUID_COND,
            "type": "condition",
            "data": {"expression": '"风险" in {{%s.output}}' % UUID_START},
        },
        {"id": "end", "type": "end", "data": {}},
    ]
    edges = [
        {"source": UUID_START, "target": UUID_COND},
        {"source": UUID_COND, "target": "end"},
    ]

    events = await _run(nodes, edges)

    assert "end" in _started(events)
    assert events[-1]["type"] == "workflow_complete"
    assert events[-1]["final_output"] == TEXT


@pytest.mark.asyncio
async def test_labeled_condition_edges_keep_their_meaning():
    nodes, edges = _two_end_graph('"风险" in {{%s.output}}' % UUID_START)

    events = await _run(nodes, edges)

    started = _started(events)
    assert "end-true" in started
    assert "end-false" not in started


def test_in_expression_and_uuid_template_do_not_regress():
    ctx = ExecutionContext(TEXT)
    ctx.set_output(UUID_START, TEXT)

    assert safe_eval(ctx.resolve_expression('"风险" in {{%s.output}}' % UUID_START)) is True
    rendered = ctx.resolve_template("请分析：{{%s.output}}" % UUID_START)
    assert TEXT in rendered
    assert "{{" not in rendered
