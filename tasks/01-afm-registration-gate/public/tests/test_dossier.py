"""判定卡：渲染/解析/校验。契约字面量与 check.sh 的互验在 test_contract_sync.py。"""

import pathlib

import pytest

from afm.dossier import parse, render_frontmatter, validate_card, validate_text

FIXTURE = (
    pathlib.Path(__file__).resolve().parent.parent
    / "factors"
    / "wq-v1-reference"
    / "fixtures"
    / "pending.md"
)


def fixture_fields():
    fields, _ = parse(FIXTURE.read_text())
    return fields


def recognized_fields():
    fields = fixture_fields()
    fields.update(
        {
            "outcome_class": "recognized_factor",
            "counts_as_success": True,
            "ready_to_submit": True,
            "human_confirmation": "confirmed",
            "decision_effect": "promote_to_factors",
            "confirmation_ref": "fixture-confirmation",
            "confirmed_alpha_id": "fixture-alpha",
            "confirmed_evidence_ref": "fixture-observation",
        }
    )
    return fields


def test_fixture_pending_passes():
    assert validate_card(fixture_fields()) == []


def test_recognized_passes_and_release():
    assert validate_card(recognized_fields(), release=True) == []


def test_replay_never_counts_as_success():
    fields = recognized_fields()
    fields["candidate_source"] = "replay"
    errors = validate_card(fields)
    assert any("replay" in e for e in errors)


def test_replay_release_rejected():
    fields = recognized_fields()
    fields["candidate_source"] = "replay"
    errors = validate_card(fields, release=True)
    assert any("replay" in e for e in errors)


def test_release_rejects_pending():
    errors = validate_card(fixture_fields(), release=True)
    assert any("recognized_factor" in e for e in errors)


def test_wrong_scope_rejected():
    fields = fixture_fields()
    fields["region"] = "EUR"
    assert validate_card(fields)


def test_effective_negative_needs_actionable_effect():
    fields = fixture_fields()
    fields.update(
        {
            "outcome_class": "effective_negative",
            "check_status": "failed",
            "decision_effect": "promote_to_factors",
        }
    )
    errors = validate_card(fields)
    assert any("decision_effect" in e for e in errors)


def test_operational_error_excluded_from_denominator_and_needs_evidence():
    fields = fixture_fields()
    fields.update(
        {
            "outcome_class": "operational_error",
            "research_denominator": "excluded",
            "decision_effect": "none",
            "simulation_status": "not_completed",
            "check_status": "not_run",
            "correlation_status": "not_run",
            "evidence_origin": "local_executor",
            "operational_evidence": "http 401",
        }
    )
    assert validate_card(fields) == []
    fields["operational_evidence"] = "none"
    assert validate_card(fields)


def test_placeholder_rejected():
    fields = fixture_fields()
    fields["plan_id"] = "<待补>"
    assert validate_card(fields)


def test_render_parse_round_trip():
    fields = fixture_fields()
    text = render_frontmatter(fields) + "# 正文\n"
    parsed, body = parse(text)
    assert parsed == fields
    assert "# 正文" in body


def test_render_requires_all_fields():
    with pytest.raises(ValueError):
        render_frontmatter({"schema_version": "wq-factor-dossier/v1"})


def test_validate_text_catches_duplicate_field():
    text = FIXTURE.read_text().replace("region: USA", "region: USA\nregion: USA", 1)
    errors = validate_text(text)
    assert any("重复" in e for e in errors)


def test_validate_text_requires_nine_blocks():
    text = FIXTURE.read_text().replace("## 来源链", "## 改名了", 1)
    errors = validate_text(text)
    assert any("来源链" in e for e in errors)


def test_validate_text_requires_frontmatter():
    assert validate_text("# 没有判定卡\n")


def test_bare_date_rejected_by_both_implementations():
    """裸日期（无时分秒）不得被 YAML 类型强制升级为合法：与 check.sh 正则同拒。"""
    text = FIXTURE.read_text().replace(
        "evidence_captured_at: 2026-09-05T00:00:00Z",
        "evidence_captured_at: 2026-09-05",
        1,
    )
    errors = validate_text(text)
    assert any("RFC3339" in e for e in errors)


def test_yaml_coercion_divergences_rejected():
    """check.sh 验原文、validate_card 验 YAML 强转后的值——on/True/1.0/01/亚秒都会被
    强转放过，原文级护栏保证两边同拒（方向：fast-path 不得比定标闸松）。"""
    base = FIXTURE.read_text()
    for good, bad in [
        ("counts_as_success: false", "counts_as_success: on"),
        ("counts_as_success: false", "counts_as_success: True"),
        ("delay: 1", "delay: 1.0"),
        ("delay: 1", "delay: 01"),
    ]:
        assert validate_text(base.replace(good, bad, 1)), f"{bad} 必须被拒"
    subsecond = base.replace(
        "evidence_captured_at: 2026-09-05T00:00:00Z",
        "evidence_captured_at: 2026-09-05T00:00:00.5Z",
        1,
    )
    assert any("RFC3339" in e for e in validate_text(subsecond))


def test_offset_time_normalized_faithfully():
    """带 offset 的时间保真归一为 UTC（astimezone）——不是贴 Z 标签把时刻平移 8 小时。"""
    text = FIXTURE.read_text().replace(
        "evidence_captured_at: 2026-09-05T00:00:00Z",
        "evidence_captured_at: 2026-09-05T08:00:00+08:00",
        1,
    )
    fields, _ = parse(text)
    assert fields["evidence_captured_at"] == "2026-09-05T00:00:00Z"
    assert validate_text(text) == []


def test_frontmatter_boundary_exact():
    """--- 边界行精确匹配（对齐 check.sh awk $0=='---'）：带尾空格两边同拒。"""
    text = FIXTURE.read_text().replace("---\n", "--- \n", 1)
    assert validate_text(text)


def test_key_must_be_topleft_with_colon():
    """key 顶格紧跟冒号（对齐 check.sh meta_count）：'region : USA' 两边同拒。"""
    text = FIXTURE.read_text().replace("region: USA", "region : USA", 1)
    errors = validate_text(text)
    assert any("region" in e for e in errors)


def test_render_rejects_newline_value():
    """字段值内嵌换行会产出坏 YAML（注入键/续行垃圾）：渲染侧拒。"""
    fields = fixture_fields()
    fields["decision_effect"] = "none\ninjected_key:"
    with pytest.raises(ValueError):
        render_frontmatter(fields)


def test_malformed_yaml_rejected_not_crash():
    """畸形 YAML（未闭合列表）归一为 ValueError 拒绝，validate_text 不崩。"""
    text = FIXTURE.read_text().replace("region: USA", "region: [unclosed", 1)
    errors = validate_text(text)
    assert errors


def test_quoted_and_commented_scalars_rejected():
    """check.sh 按原文字符串精确比较：引号包裹/行内注释两边同拒。"""
    base = FIXTURE.read_text()
    for bad in ('region: "USA"', "region: USA # note"):
        assert any(
            "region" in e for e in validate_text(base.replace("region: USA", bad, 1))
        )


def test_pattern_guard_flags_placeholders_and_credentials():
    """字面护栏（negatives.md PATTERNS）在 Python 侧同拦：TODO/占位/疑似凭据/ACTIVE 偷换。"""
    base = FIXTURE.read_text()
    assert validate_text(base) == []  # fixture 本身干净
    assert any("TODO" in e for e in validate_text(base + "\nTODO 检查这块\n"))
    cred = base.replace("wq_alpha_id: fixture-alpha", "Password: hunter2")
    assert any("Password" in e for e in validate_text(cred))
    active = base.replace("primary_metric: ready_to_submit", "primary_metric: ACTIVE")
    assert any("ACTIVE" in e for e in validate_text(active))


def test_replay_recognized_valid_but_never_counts():
    """replay 走到人工确认是合法管道验证：晋升照走、counts_as_success 恒 0、发布门恒拒。"""
    fields = recognized_fields()
    fields["candidate_source"] = "replay"
    fields["counts_as_success"] = False
    assert validate_card(fields) == []
    assert validate_card(fields, release=True)


def test_validate_card_rejects_trailing_newline_placeholder():
    """结构级直调也要过 fullmatch：尾换行占位（"none\n"）不得经 operational 豁免放行。"""
    fields = fixture_fields()
    fields.update(
        {
            "outcome_class": "operational_error",
            "research_denominator": "excluded",
            "decision_effect": "none",
            "simulation_status": "not_completed",
            "check_status": "not_run",
            "correlation_status": "not_run",
            "evidence_origin": "local_executor",
            "operational_evidence": "http 401",
            "wq_alpha_id": "none\n",
        }
    )
    errors = validate_card(fields)
    assert any("wq_alpha_id" in e for e in errors)


def test_parse_rejects_yaml_bool_keys():
    """YAML 类型词键（on/yes）被 PyYAML 强转成 {True: ...}——bash 读字符串键，
    Python 消费者 fields.get("on") 永远拿不到。按结构非法拒。"""
    text = FIXTURE.read_text().replace("region: USA", "on: x\nregion: USA", 1)
    errors = validate_text(text)
    assert any("字符串" in e for e in errors)
