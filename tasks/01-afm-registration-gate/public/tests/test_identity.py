"""内容身份：归一化是第一天就要写的防线（参考原 wqb_simulator.py:76-89 的拆账教训）。

测试表达式一律用虚构字段名——真实/候选表达式本体永不入库（含测试）。
"""

from afm.identity import (
    candidate_id,
    canonical_json,
    content_hash,
    grant_id_from_doc,
    normalize_expression,
    normalize_settings,
    observation_id,
    plan_id,
)

EXPR = "rank( fictional_metric_alpha  / fictional_cap )"
SETTINGS = {
    "region": "USA",
    "universe": "TOP3000",
    "delay": 1,
    "language": "fast_expression",
}


def test_canonical_json_sorts_keys_and_compacts():
    assert canonical_json({"b": 1, "a": 2}) == '{"a":2,"b":1}'


def test_normalize_expression_collapses_whitespace():
    assert (
        normalize_expression("  rank(x)\n\n+   ts_zscore(y, 63) ")
        == "rank(x) + ts_zscore(y, 63)"
    )


def test_normalize_settings_fills_defaults_and_unifies_language():
    out = normalize_settings({"region": "USA", "language": "fast_expression"})
    assert out["language"] == "FASTEXPR"
    assert out["instrumentType"] == "EQUITY"
    assert out["visualization"] is False


def test_candidate_id_collapses_equivalent_forms():
    """同一候选经不同写法进入，必须坍缩成同一行账。"""
    a = candidate_id("rank(x/cap)", {"region": "USA"})
    b = candidate_id("  rank(x/cap)  ", {"region": "USA", "language": "FASTEXPR"})
    c = candidate_id("rank(x/cap)", {"region": "USA", "language": "fast_expression"})
    assert a == b == c
    assert a.startswith("CAND-v1-")


def test_candidate_id_is_pure_content():
    """身份不掺 provenance：同一内容经 replay 导出或生成器产生，必须同一候选
    （否则同表达式重复建计划、重复烧预算；来源记 candidates 表列）。"""
    a = candidate_id(EXPR, SETTINGS)
    assert a == candidate_id(EXPR, dict(SETTINGS))
    assert a != candidate_id("rank(fictional_other)", SETTINGS)


def test_plan_id_stable_and_display_fields_excluded():
    p1 = plan_id("CAND-v1-x", "GRANT-v1-y", SETTINGS, {"sharpe": 1.25})
    p2 = plan_id("CAND-v1-x", "GRANT-v1-y", dict(SETTINGS), {"sharpe": 1.25})
    assert p1 == p2 and p1.startswith("PLAN-v1-")
    assert plan_id("CAND-v1-x", "GRANT-v1-y", SETTINGS, {"sharpe": 1.0}) != p1


def test_grant_id_from_doc_is_content_addressed():
    """授权身份 = 去掉 grant_id 字段的 canonical JSON 哈希（自引用字段不进哈希）。"""
    doc = {"max_simulations": 2, "intent": "x"}
    doc2 = {"max_simulations": 3, "intent": "x"}
    assert grant_id_from_doc(doc) != grant_id_from_doc(doc2)
    assert grant_id_from_doc(doc) == grant_id_from_doc(dict(doc))
    # grant_id 字段自身不进哈希（自引用）
    assert grant_id_from_doc(doc) == grant_id_from_doc(
        {**doc, "grant_id": "GRANT-v1-whatever"}
    )


def test_content_hash_is_full_sha256():
    """持久身份用完整 sha256：64 bit 截断在生日界内会碰撞，撞上就静默并账。"""
    assert len(content_hash({"x": 1})) == 64


def test_observation_id_is_full_content_hash():
    """原始观测按原文全哈希寻址，同一原文同一身份。"""
    assert observation_id(b"raw") == observation_id(b"raw")
    assert observation_id(b"raw") != observation_id(b"raw2")
