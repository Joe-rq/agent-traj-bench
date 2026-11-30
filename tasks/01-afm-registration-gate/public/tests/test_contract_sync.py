"""契约同步：dossier.py 与 check.sh 是同一契约的双实现，字面量必须逐字对齐。

check.sh 是定标闸（独立 bash 实现），本模块是系统内读写——有意冗余、互相对抗。
"""

import pathlib
import re
import subprocess

import pytest

from afm.dossier import REQUIRED_HEADINGS, render_frontmatter
from afm.models import REQUIRED_FIELDS

REF_DIR = pathlib.Path(__file__).resolve().parent.parent / "factors" / "wq-v1-reference"
CHECK_SH = REF_DIR / "check.sh"
FIXTURE = REF_DIR / "fixtures" / "pending.md"


def check_sh_required_fields():
    text = CHECK_SH.read_text()
    match = re.search(r'^required_fields="([^"]+)"', text, re.MULTILINE)
    assert match, "check.sh 里找不到 required_fields"
    return match.group(1).split()


def check_sh_required_headings():
    text = CHECK_SH.read_text()
    match = re.search(r'^required_headings="\n(.*?)"$', text, re.MULTILINE | re.DOTALL)
    assert match, "check.sh 里找不到 required_headings"
    return [line for line in match.group(1).splitlines() if line.strip()]


def test_required_fields_in_sync():
    assert REQUIRED_FIELDS == check_sh_required_fields()


def test_required_headings_in_sync():
    assert REQUIRED_HEADINGS == check_sh_required_headings()


def run_check(args):
    return subprocess.run(
        ["bash", str(CHECK_SH), *args], capture_output=True, text=True, check=False
    )


def test_fixture_passes_check_sh(tmp_path):
    """渲染产物必须过定标闸：以 fixture 为基准 round-trip。"""
    from afm.dossier import parse

    fields, body = parse(FIXTURE.read_text())
    target = tmp_path / "roundtrip.md"
    target.write_text(render_frontmatter(fields) + body)
    result = run_check([str(target)])
    assert result.returncode == 0, result.stdout + result.stderr


def test_check_sh_rejects_replay_claimed_success(tmp_path):
    """check.sh 的 replay 规则与 dossier 侧一致：replay 声称成功必拒。"""
    replay = FIXTURE.read_text().replace(
        "candidate_source: generated", "candidate_source: replay"
    )
    replay = replay.replace("counts_as_success: false", "counts_as_success: true")
    target = tmp_path / "replay.md"
    target.write_text(replay)
    result = run_check([str(target)])
    assert result.returncode == 1


def check_sh_case_domain(field):
    """check.sh 里 case "$<field>" in a|b|c) 的值域。"""
    text = CHECK_SH.read_text()
    match = re.search(rf'^\s*case "\${field}" in ([^)]+)\)', text, re.MULTILINE)
    assert match, f"check.sh 里找不到 {field} 的 case 值域"
    return set(match.group(1).split("|"))


def ddl_check_domains(column, expected_count):
    """schema DDL 里 CHECK(<column> IN (...)) 的值域（同名/同域多列取全部）。

    先断言命中条数——CHECK 整个被删掉时 findall 返回空列表，循环零次执行的
    空集真通过必须拦住。
    """
    from afm.schema import DDL

    domains = [
        set(re.findall(r"'([^']+)'", body))
        for body in re.findall(rf"CHECK\(\s*{column}\s+IN\s*\(([^)]+)\)\s*\)", DDL)
    ]
    assert len(domains) == expected_count, (
        f"DDL 里 {column} 的 CHECK(IN) 应有 {expected_count} 处，实际 {len(domains)} 处"
    )
    return domains


def test_enum_domains_in_sync():
    """枚举值域三方钉死：check.sh case 分支 ↔ schema DDL CHECK ↔ models 枚举。

    字段清单与 headings 有互验，值域此前零覆盖——加第 4 个枚举值而忘改 DDL/check.sh
    会让台账层拒收 dossier 放行的卡，且全量测试照绿。
    """
    from afm.dossier import _ENUM_FIELDS
    from afm.models import (
        AttemptStatus,
        CandidateSource,
        GateStatus,
        OutcomeClass,
        ResearchDenominator,
        SimulationStatus,
    )

    three_way = {
        "outcome_class": OutcomeClass,
        "simulation_status": SimulationStatus,
        "check_status": GateStatus,
        "correlation_status": GateStatus,
        "audit_status": GateStatus,
    }
    for field, enum_cls in three_way.items():
        expected = {e.value for e in enum_cls}
        assert check_sh_case_domain(field) == expected, f"check.sh 的 {field} 值域漂移"
        for ddl_domain in ddl_check_domains(field, expected_count=1):
            assert ddl_domain == expected, f"DDL 的 {field} 值域漂移"

    # candidate_source：plans 不再冗余存（FK 保证 plan 的 source ≡ candidate 的 source），
    # DDL 只有 candidates.source 一处
    expected_source = {s.value for s in CandidateSource}
    assert check_sh_case_domain("candidate_source") == expected_source
    (source_domain,) = ddl_check_domains("source", expected_count=1)
    assert source_domain == expected_source, "DDL 的 source 值域漂移"

    # attempts.status 不进判定卡（check.sh 无 case）：DDL ↔ 枚举两方
    (status_domain,) = ddl_check_domains("status", expected_count=1)
    assert status_domain == {s.value for s in AttemptStatus}

    # research_denominator：check.sh 无独立值域 case（走分支 expect_value），钉 DDL ↔ 枚举
    (denominator_domain,) = ddl_check_domains("research_denominator", expected_count=1)
    assert denominator_domain == {d.value for d in ResearchDenominator}

    # evidence_origin：outcomes DDL 有红线 CHECK（非 wq_brain 永不进 pending/recognized）
    (origin_domain,) = ddl_check_domains("evidence_origin", expected_count=1)
    assert origin_domain == _ENUM_FIELDS["evidence_origin"]


def test_check_sh_headings_only_counted_in_body(tmp_path):
    """正文九块只在判定卡之后找：标题塞进 frontmatter 不放行（两边同规则）。"""
    from afm.dossier import validate_text

    text = FIXTURE.read_text()
    _, fm, body = text.split("---", 2)  # text = "---" + fm + "---" + body
    moved = "---" + fm + "## 来源链\n---" + body.replace("## 来源链", "## 改名了", 1)
    target = tmp_path / "moved.md"
    target.write_text(moved)
    result = run_check([str(target)])
    assert result.returncode == 1, "标题挪进 frontmatter 后 check.sh 必须拒"
    assert any("来源链" in e for e in validate_text(moved))


def test_pattern_parity_todo_rejected_by_both(tmp_path):
    """字面护栏双边同拦：正文 TODO 在 check.sh 与 dossier 都是拒绝。"""
    from afm.dossier import validate_text

    text = FIXTURE.read_text() + "\nTODO 检查这块\n"
    target = tmp_path / "todo.md"
    target.write_text(text)
    assert run_check([str(target)]).returncode == 1
    assert any("TODO" in e for e in validate_text(text))


def _recognized_card(replay: bool) -> str:
    """从 fixture 构造 recognized 卡（smoke.py 同款变换）。"""
    text = (
        FIXTURE.read_text()
        .replace("outcome_class: pending", "outcome_class: recognized_factor")
        .replace("counts_as_success: false", "counts_as_success: true")
        .replace("ready_to_submit: false", "ready_to_submit: true")
        .replace("human_confirmation: not_confirmed", "human_confirmation: confirmed")
        .replace(
            "decision_effect: await_platform_confirmation",
            "decision_effect: promote_to_factors",
        )
        .replace(
            "schema_version:",
            "confirmation_ref: fixture-confirmation\n"
            "confirmed_alpha_id: fixture-alpha\n"
            "confirmed_evidence_ref: fixture-observation\nschema_version:",
        )
    )
    if replay:
        text = text.replace("candidate_source: generated", "candidate_source: replay")
        text = text.replace("counts_as_success: true", "counts_as_success: false")
    return text


def test_replay_recognized_has_common_representation(tmp_path):
    """合法 replay 闭环两边同收：counts=false 的 recognized 普通闸放行、发布门恒拒。"""
    from afm.dossier import validate_card, validate_text

    card = _recognized_card(replay=True)
    target = tmp_path / "replay-confirmed.md"
    target.write_text(card)
    assert run_check([str(target)]).returncode == 0, "普通闸必须放行合法 replay 确认"
    assert run_check(["--release", str(target)]).returncode == 1
    assert validate_text(card) == []
    fields, _ = __import__("afm.dossier", fromlist=["parse"]).parse(card)
    assert validate_card(fields) == []
    assert validate_card(fields, release=True)


def test_malformed_flat_scalar_rejected_by_both(tmp_path):
    """平面标量文法：junk: [ 畸形 YAML 两边同拒。"""
    from afm.dossier import validate_text

    text = FIXTURE.read_text().replace("region: USA", "junk: [unclosed", 1)
    target = tmp_path / "junk.md"
    target.write_text(text)
    assert run_check([str(target)]).returncode == 1
    assert validate_text(text)


def test_uppercase_placeholder_and_empty_alpha_rejected_by_both(tmp_path):
    """None/NULL 大写占位与空 Alpha：bash 大小写归一 + 正则，与 Python 同拒。"""
    from afm.dossier import validate_text

    none_alpha = FIXTURE.read_text().replace(
        "wq_alpha_id: fixture-alpha", "wq_alpha_id: None"
    )
    empty_alpha = FIXTURE.read_text().replace(
        "wq_alpha_id: fixture-alpha", "wq_alpha_id: "
    )
    for name, text in (("none-alpha", none_alpha), ("empty-alpha", empty_alpha)):
        target = tmp_path / f"{name}.md"
        target.write_text(text)
        assert run_check([str(target)]).returncode == 1, name
        assert validate_text(text), name


def test_directional_divergences_rejected_by_both(tmp_path):
    """谱系 B（Kimi）实证的三例「Python 收、bash 拒」——修完后两边同拒。"""
    from afm.dossier import validate_text

    base = FIXTURE.read_text()
    cases = {
        # CRLF：awk 的 $0 带 \r 拒，Python 边界只剥 \n 后同样拒
        "crlf": base.replace("\n", "\r\n"),
        # 块标量：bash 行级文法拒 |，yaml 会静默吃掉——原文文法同拒
        "block-scalar": base.replace(
            "grant_id: fixture-grant", "grant_id: |\n  fixture-grant"
        ),
        # 锚点：同上，& 开头两边同拒
        "anchor": base.replace("grant_id: fixture-grant", "grant_id: &a fixture-grant"),
    }
    for name, text in cases.items():
        target = tmp_path / f"{name}.md"
        target.write_text(text)
        assert run_check([str(target)]).returncode != 0, f"{name}: bash 闸必须拒"
        assert validate_text(text), f"{name}: Python 侧必须拒"


def test_pattern_count_matches_bash_fence():
    """Python 加载的模式条数 = check.sh fence 可见的行数——静默少一条就是护栏缺口。"""
    from afm.dossier import _load_patterns

    neg = (REF_DIR / "negatives.md").read_text()
    inside, bash_visible = False, []
    for line in neg.splitlines():
        if line == "```PATTERNS":
            inside = True
            continue
        if inside and line == "```":
            inside = False  # fence() 收所有块，不 break
            continue
        if inside and line.strip() and not line.lstrip().startswith("#"):
            bash_visible.append(line)
    patterns = _load_patterns()
    assert len(patterns) == len(bash_visible)
    # 无 tab 的行必须 loud fail，不许静默跳过
    assert all("\t" in line for line in bash_visible)


def test_strict_scalar_grammar_rejected_by_both(tmp_path):
    """平面裸标量文法（key: value）：tab 冒号/无空格/引号/行内注释——两边同拒。"""
    from afm.dossier import validate_text

    base = FIXTURE.read_text()
    cases = {
        "tab-after-colon": base.replace("region: USA", "region:\tUSA"),
        "no-space": base.replace("plan_id: fixture-plan", "plan_id:fixture-plan"),
        "quoted-enum": base.replace(
            "outcome_class: pending", 'outcome_class: "pending"'
        ),
        "quoted-alpha": base.replace(
            "wq_alpha_id: fixture-alpha", 'wq_alpha_id: "fixture-alpha"'
        ),
        "inline-comment": base.replace(
            "check_status: passed", "check_status: passed # ok"
        ),
        "colon-space-in-value": base.replace(
            "raw_observation_ref: fixture-observation", "raw_observation_ref: a: b"
        ),
    }
    for name, text in cases.items():
        target = tmp_path / f"{name}.md"
        target.write_text(text)
        assert run_check([str(target)]).returncode != 0, f"{name}: bash 闸必须拒"
        assert validate_text(text), f"{name}: Python 侧必须拒"


def test_calendar_semantics_validated_by_both(tmp_path):
    """RFC3339 日历语义：形状对但日历假的时间两边同拒；合法闰年日放行。"""
    from afm.dossier import validate_text

    base = FIXTURE.read_text()
    good_time = "evidence_captured_at: 2028-02-29T00:00:00Z"
    bad_cases = {
        "feb-31": "evidence_captured_at: 2026-02-31T00:00:00Z",
        "hour-25": "evidence_captured_at: 2026-09-05T25:61:61Z",
        "offset-24": "evidence_captured_at: 2026-09-05T00:00:00+24:00",
        "year-0": "evidence_captured_at: 0000-01-01T00:00:00Z",
        "overflow": "evidence_captured_at: 9999-12-31T23:59:59-23:59",
    }
    ok = base.replace("evidence_captured_at: 2026-09-05T00:00:00Z", good_time)
    target = tmp_path / "leap-ok.md"
    target.write_text(ok)
    assert run_check([str(target)]).returncode == 0, "合法闰年日必须放行"
    assert validate_text(ok) == []
    for name, bad_line in bad_cases.items():
        text = base.replace("evidence_captured_at: 2026-09-05T00:00:00Z", bad_line)
        target = tmp_path / f"{name}.md"
        target.write_text(text)
        assert run_check([str(target)]).returncode == 1, f"{name}: bash 闸必须拒"
        # Python 侧：yaml 构造假日期抛 ValueError / offset 越界由 fromisoformat 兜住
        assert validate_text(text), f"{name}: Python 侧必须拒"


def test_unknown_field_duplicate_rejected_by_both(tmp_path):
    """重复键（含未知键）：YAML 静默覆盖，两边都按重复拒。"""
    from afm.dossier import validate_text

    text = FIXTURE.read_text().replace(
        "region: USA", "region: USA\njunk: a\njunk: b", 1
    )
    target = tmp_path / "junk-dup.md"
    target.write_text(text)
    assert run_check([str(target)]).returncode == 1
    assert any("junk" in e for e in validate_text(text))


def test_rendered_cards_pass_both_gates(tmp_path):
    """渲染属性：render 出的卡必须同时过 Python 快判与 bash 定标闸——
    渲染端不许产出自己读端会拒的卡。"""
    from afm.dossier import parse, render_frontmatter, validate_text

    fields, body = parse(FIXTURE.read_text())
    rendered = render_frontmatter(fields) + body
    assert validate_text(rendered) == []
    target = tmp_path / "rendered.md"
    target.write_text(rendered)
    assert run_check([str(target)]).returncode == 0
    # 值以结构指示符开头：渲染直接拒（否则产出双端都读不了的卡）
    fields["plan_id"] = "[x]"
    with pytest.raises(ValueError, match="指示符"):
        render_frontmatter(fields)


def test_value_level_tab_and_cr_rejected_by_both(tmp_path):
    """值内嵌 tab（轮 4 Kimi：PyYAML 保留、bash 拒）与 CR-only 文件——两边同拒。"""
    from afm.dossier import validate_text

    base = FIXTURE.read_text()
    tab_in_value = base.replace("plan_id: fixture-plan", "plan_id: fix\tture")
    cr_only = base.replace("\n", "\r")
    for name, text in (("tab-in-value", tab_in_value), ("cr-only", cr_only)):
        target = tmp_path / f"{name}.md"
        target.write_text(text)
        assert run_check([str(target)]).returncode != 0, f"{name}: bash 闸必须拒"
        assert validate_text(text), f"{name}: Python 侧必须拒"


def test_indicator_completion_and_spacing_rejected_by_both(tmp_path):
    """值首 #/@（YAML 里恒为 null/保留字）、值首尾空白、冒号后双空格——两边同拒。"""
    from afm.dossier import validate_text

    base = FIXTURE.read_text()
    cases = {
        "hash-start": base.replace("plan_id: fixture-plan", "plan_id: #x"),
        "at-start": base.replace("plan_id: fixture-plan", "plan_id: @x"),
        "trailing-space": base.replace(
            "plan_id: fixture-plan", "plan_id: fixture-plan "
        ),
        "double-space": base.replace("region: USA", "region:  USA"),
    }
    for name, text in cases.items():
        target = tmp_path / f"{name}.md"
        target.write_text(text)
        assert run_check([str(target)]).returncode != 0, f"{name}: bash 闸必须拒"
        assert validate_text(text), f"{name}: Python 侧必须拒"


def test_numeric_alpha_and_operational_placeholder_accepted_by_both(tmp_path):
    """数字开头 alpha（YAML 1.1 数字强转：012345 八进制/0x1A 十六进制/1_000——
    同卡两个身份）两边同拒；operational_error 的占位 alpha（认证失败/限流可能没有
    alpha）两边同收。"""
    from afm.dossier import validate_text

    # 安全的纯十进制（str 强转后逐字还原）两边同收；会变值的形态两边同拒
    ok_numeric = FIXTURE.read_text().replace(
        "wq_alpha_id: fixture-alpha", "wq_alpha_id: 12345"
    )
    target = tmp_path / "numeric-ok.md"
    target.write_text(ok_numeric)
    assert run_check([str(target)]).returncode == 0
    assert validate_text(ok_numeric) == []

    for bad_alpha in ("012345", "0x1A", "1_000", ".5"):
        numeric = FIXTURE.read_text().replace(
            "wq_alpha_id: fixture-alpha", f"wq_alpha_id: {bad_alpha}"
        )
        target = tmp_path / f"numeric-{bad_alpha}.md"
        target.write_text(numeric)
        assert run_check([str(target)]).returncode == 1, bad_alpha
        assert validate_text(numeric), bad_alpha

    operational = (
        FIXTURE.read_text()
        .replace("outcome_class: pending", "outcome_class: operational_error")
        .replace("research_denominator: included", "research_denominator: excluded")
        .replace(
            "decision_effect: await_platform_confirmation", "decision_effect: none"
        )
        .replace("simulation_status: completed", "simulation_status: not_completed")
        .replace("check_status: passed", "check_status: not_run")
        .replace("correlation_status: passed", "correlation_status: not_run")
        .replace("evidence_origin: wq_brain", "evidence_origin: local_executor")
        .replace("operational_evidence: none", "operational_evidence: http 401")
        .replace("wq_alpha_id: fixture-alpha", "wq_alpha_id: none")
    )
    target = tmp_path / "operational.md"
    target.write_text(operational)
    assert run_check([str(target)]).returncode == 0, (
        "operational 占位 alpha 普通闸应放行"
    )
    assert validate_text(operational) == []


def test_headings_inside_fence_or_comment_not_counted(tmp_path):
    """正文九块必须是真证据：代码围栏/HTML 注释里的标题不算（两边同拒）。"""
    from afm.dossier import validate_text

    text = FIXTURE.read_text().replace(
        "## 来源链\n\n合成记录只验证分类与确认契约，不提供平台证据，不计真实成果。",
        "```\n## 来源链\n```\n<!-- ## 来源链 -->",
    )
    # 真标题只存在于围栏与注释里——两边都按「缺少正文块」拒
    target = tmp_path / "fenced.md"
    target.write_text(text)
    assert run_check([str(target)]).returncode == 1
    assert any("来源链" in e for e in validate_text(text))


def test_round5_edges_rejected_by_both(tmp_path):
    """轮 5 边角：时间下溢/上溢（validate_card 同一道闸）、`- `/%/, 值首指示符、
    缩进与波浪号围栏里的标题——两边同拒。"""
    from afm.dossier import validate_text

    base = FIXTURE.read_text()
    for name, line in {
        "underflow": "evidence_captured_at: 0001-01-01T00:00:00+23:59",
        "uppercase-overflow": "evidence_captured_at: 9999-12-31T23:59:59-23:59",
    }.items():
        text = base.replace("evidence_captured_at: 2026-09-05T00:00:00Z", line)
        target = tmp_path / f"{name}.md"
        target.write_text(text)
        assert run_check([str(target)]).returncode == 1, name
        assert validate_text(text), name  # parse 层（_coerce 归一 UTC）已拒

    for name, bad in {
        "dash-seq": "plan_id: - x",
        "percent": "plan_id: %x",
        "comma": "plan_id: ,x",
    }.items():
        text = base.replace("plan_id: fixture-plan", bad)
        target = tmp_path / f"{name}.md"
        target.write_text(text)
        assert run_check([str(target)]).returncode == 1, name
        assert validate_text(text), name

    # 缩进/波浪号围栏内的标题不算证据块（四反引号包三反引号同理）
    fenced = FIXTURE.read_text().replace(
        "## 来源链\n\n合成记录只验证分类与确认契约，不提供平台证据，不计真实成果。",
        "   ~~~\n## 来源链\n~~~",
    )
    target = tmp_path / "tilde-fence.md"
    target.write_text(fenced)
    assert run_check([str(target)]).returncode == 1
    assert any("来源链" in e for e in validate_text(fenced))


def test_lowercase_placeholder_alpha_rejected_by_both(tmp_path):
    """小写 todo 占位 alpha：bash require_concrete 与 Python valid_remote_id 同拒。"""
    from afm.dossier import validate_text

    text = FIXTURE.read_text().replace(
        "wq_alpha_id: fixture-alpha", "wq_alpha_id: todo"
    )
    target = tmp_path / "todo-alpha.md"
    target.write_text(text)
    assert run_check([str(target)]).returncode == 1
    assert validate_text(text)
    # operational 的字符域外占位（<missing>）两边同拒
    operational = (
        FIXTURE.read_text()
        .replace("outcome_class: pending", "outcome_class: operational_error")
        .replace("research_denominator: included", "research_denominator: excluded")
        .replace(
            "decision_effect: await_platform_confirmation", "decision_effect: none"
        )
        .replace("simulation_status: completed", "simulation_status: not_completed")
        .replace("check_status: passed", "check_status: not_run")
        .replace("correlation_status: passed", "correlation_status: not_run")
        .replace("evidence_origin: wq_brain", "evidence_origin: local_executor")
        .replace("operational_evidence: none", "operational_evidence: http 401")
        .replace("wq_alpha_id: fixture-alpha", "wq_alpha_id: <missing>")
    )
    target = tmp_path / "bad-placeholder.md"
    target.write_text(operational)
    assert run_check([str(target)]).returncode == 1
    assert validate_text(operational)


def test_round6_placeholder_edges(tmp_path):
    """todo/tbd/fixme/~ 占位（_is_concrete 与 require_concrete 同集）与
    前导零 alpha 的 yaml 数字强转——两边同拒。"""
    from afm.dossier import validate_text

    base = FIXTURE.read_text()
    for name, bad in {
        "plan-todo": base.replace("plan_id: fixture-plan", "plan_id: todo"),
        "ref-tbd": base.replace(
            "raw_observation_ref: fixture-observation", "raw_observation_ref: Tbd"
        ),
        "ref-tilde": base.replace(
            "raw_observation_ref: fixture-observation", "raw_observation_ref: ~"
        ),
        "leading-zero-alpha": base.replace(
            "wq_alpha_id: fixture-alpha", "wq_alpha_id: 012345"
        ),
    }.items():
        target = tmp_path / f"{name}.md"
        target.write_text(bad)
        assert run_check([str(target)]).returncode == 1, name
        assert validate_text(bad), name


def test_fence_info_string_not_a_closer(tmp_path):
    """围栏内出现 ```python（带 info string）不是关闭符——其后的围栏内标题仍不算证据。"""
    from afm.dossier import validate_text

    text = FIXTURE.read_text().replace(
        "## 来源链\n\n合成记录只验证分类与确认契约，不提供平台证据，不计真实成果。",
        "```\n```python\n## 来源链\n```",
    )
    target = tmp_path / "info-string.md"
    target.write_text(text)
    assert run_check([str(target)]).returncode == 1
    assert any("来源链" in e for e in validate_text(text))


def test_vt_ff_and_bool_words_in_values(tmp_path):
    """PATTERNS 空白类含 VT/FF（C locale [[:space:]] 全集）与 on/yes 占位词——
    两边同拒；`-x`/`:x` 值首指示符两边同拒。"""
    from afm.dossier import validate_text

    base = FIXTURE.read_text()
    vt_active = base.replace(
        "primary_metric: ready_to_submit", "primary_metric:\vACTIVE"
    )
    cases = {
        "vt-active": vt_active,
        "plan-on": base.replace("plan_id: fixture-plan", "plan_id: on"),
        "dash-x": base.replace("plan_id: fixture-plan", "plan_id: -x"),
        "colon-x": base.replace("plan_id: fixture-plan", "plan_id: :x"),
    }
    for name, text in cases.items():
        target = tmp_path / f"{name}.md"
        target.write_text(text)
        assert run_check([str(target)]).returncode != 0, f"{name}: bash 闸必须拒"
        assert validate_text(text), f"{name}: Python 侧必须拒"


def test_identity_fields_reject_numeric_coercion(tmp_path):
    """身份/引用字段数字强转（plan_id 012345→5349）：bash 与系统同卡两个身份——两边同拒。"""
    from afm.dossier import validate_text

    base = FIXTURE.read_text()
    for name, bad in {
        "plan-octal": base.replace("plan_id: fixture-plan", "plan_id: 012345"),
        "grant-hex": base.replace("grant_id: fixture-grant", "grant_id: 0x1A"),
        "ref-underscore": base.replace(
            "raw_observation_ref: fixture-observation", "raw_observation_ref: 1_000"
        ),
    }.items():
        target = tmp_path / f"{name}.md"
        target.write_text(bad)
        assert run_check([str(target)]).returncode == 1, name
        assert any("身份漂移" in e for e in validate_text(bad)), name


def test_yaml_type_words_and_special_floats_rejected_by_both(tmp_path):
    """true/false/no/.inf/.nan：yaml 隐式类型词与浮点特殊值在身份字段上——两边同拒。"""
    from afm.dossier import validate_text

    base = FIXTURE.read_text()
    for name, bad in {
        "plan-true": base.replace("plan_id: fixture-plan", "plan_id: true"),
        "plan-no": base.replace("plan_id: fixture-plan", "plan_id: no"),
        "plan-inf": base.replace("plan_id: fixture-plan", "plan_id: .inf"),
        "plan-nan": base.replace("plan_id: fixture-plan", "plan_id: .nan"),
    }.items():
        target = tmp_path / f"{name}.md"
        target.write_text(bad)
        assert run_check([str(target)]).returncode == 1, name
        assert validate_text(bad), name


def test_stray_cr_in_body_rejected_by_both(tmp_path):
    """正文孤立 CR：python 全文拒 \r，bash 全文 CR 扫描同拒（不再只在边界拦）。"""
    from afm.dossier import validate_text

    text = FIXTURE.read_text().replace("## 来源链", "## 来源\r链", 1)
    target = tmp_path / "stray-cr.md"
    target.write_text(text)
    assert run_check([str(target)]).returncode == 2  # 输入错误：含 CR 直接挡在闸外
    assert validate_text(text)


def test_round12_numeric_proxy_forms(tmp_path):
    """+123 / 5.（会变值的数字形态）两边同拒；.info（非占位词）两边同收。"""
    from afm.dossier import validate_text

    base = FIXTURE.read_text()
    for name, bad in {
        "plus-123": base.replace("plan_id: fixture-plan", "plan_id: +123"),
        "trailing-dot": base.replace("plan_id: fixture-plan", "plan_id: 5."),
    }.items():
        target = tmp_path / f"{name}.md"
        target.write_text(bad)
        assert run_check([str(target)]).returncode == 1, name
        assert validate_text(bad), name
    # .info 是合法值（非占位词、非数字形态）——但 operational_evidence 在 pending 恒
    # none（三方对齐后），换 confirmed_evidence_ref（recognized 自由引用）验证放行
    info = _recognized_card(replay=False)
    info = info.replace(
        "raw_observation_ref: fixture-observation", "raw_observation_ref: info-1245"
    )
    info = info.replace(
        "confirmed_evidence_ref: fixture-observation",
        "confirmed_evidence_ref: info-1245",
    )
    target = tmp_path / "dot-info.md"
    target.write_text(info)
    assert run_check(["--release", str(target)]).returncode == 0, (
        "info- 前缀的引用值应放行"
    )
    assert validate_text(info) == []


def test_round13_edges(tmp_path):
    """纯十进制 ID 双边放行（与代理正则同口径）；TAB-only 空行双边拒；
    ticket#123（值内 # 无空格前导）渲染后双边放行。"""
    from afm.dossier import parse, render_frontmatter, validate_text

    base = FIXTURE.read_text()
    decimal_id = base.replace("plan_id: fixture-plan", "plan_id: 12345")
    target = tmp_path / "decimal.md"
    target.write_text(decimal_id)
    assert run_check([str(target)]).returncode == 0, "纯十进制无漂移，放行"
    assert validate_text(decimal_id) == []

    tab_blank = base.replace("region: USA", "region: USA\n\t")
    target = tmp_path / "tab-blank.md"
    target.write_text(tab_blank)
    assert run_check([str(target)]).returncode != 0, "TAB-only 空行双边拒"
    assert validate_text(tab_blank)  # Python：yaml 词法层拒（消息不同，同拒即可）

    fields, body = parse(base)
    fields.update(
        {
            "outcome_class": "operational_error",
            "research_denominator": "excluded",
            "decision_effect": "none",
            "simulation_status": "not_completed",
            "check_status": "not_run",
            "correlation_status": "not_run",
            "evidence_origin": "local_executor",
            "operational_evidence": "ticket#123",
            "wq_alpha_id": "na",
        }
    )
    rendered = render_frontmatter(fields) + body
    target = tmp_path / "hash-inside.md"
    target.write_text(rendered)
    assert run_check([str(target)]).returncode == 0, "值内 #（无空格前导）合法"
    assert validate_text(rendered) == []


def test_timestamp_coercion_on_identity_rejected(tmp_path):
    """身份字段的时间形态（yaml→datetime）：bash 原样收、系统归一值——两个身份，双边拒。"""
    from afm.dossier import validate_text

    base = FIXTURE.read_text()
    for name, bad in {
        "plan-ts": base.replace(
            "plan_id: fixture-plan", "plan_id: 2026-09-05T08:00:00+08:00"
        ),
        "grant-overflow": base.replace(
            "grant_id: fixture-grant", "grant_id: 9999-12-31T23:59:59-23:59"
        ),
    }.items():
        target = tmp_path / f"{name}.md"
        target.write_text(bad)
        assert run_check([str(target)]).returncode == 1, name
        assert any("身份漂移" in e or "不可表示" in e for e in validate_text(bad)), name


def test_round15_numeric_time_matrix(tmp_path):
    """数字/时间形态终版矩阵（str(float)==raw 完美往返、0o 前缀、空格分隔时间、
    单位数日期、六十进制浮点、.info 合法值）——两边同判定。"""
    from afm.dossier import validate_text

    base = FIXTURE.read_text()
    reject = {
        "float-roundtrip": "plan_id: 1.0",
        "float-pi": "plan_id: 3.14",
        "octal-prefix": "plan_id: 0o17",
        "space-time": "plan_id: 2026-09-05 08:00:00",
        "single-digit-date": "plan_id: 2026-9-5",
        "sexagesimal-float": "plan_id: 1:30.5",
        "binary-prefix": "plan_id: 0b101",
        "decimal-exponent": "plan_id: 1.5e3",
        "dot-exponent": "plan_id: 1.e3",
        "neg-exponent": "plan_id: .5E-2",
        "single-digit-sexagesimal": "plan_id: 1:5",
        "two-single-sexagesimal": "plan_id: 12:5",
        "trailing-single-sexagesimal": "plan_id: 1:30:5",
    }
    for name, line in reject.items():
        text = base.replace("plan_id: fixture-plan", line)  # 整行替换——别把键一起删掉
        target = tmp_path / f"{name}.md"
        target.write_text(text)
        assert run_check([str(target)]).returncode == 1, name
        errs = validate_text(text)
        assert any(
            "数字形态" in e or "时间形态" in e or "身份漂移" in e for e in errs
        ), f"{name}: 必须命中数字/时间形态规则（文法闸充数不算）{errs}"


# ---- afm-triage（issue #73）：闭集与文档副本的交叉校验 ----
# 由来（评审 P2）：`SWAPPABLE_STATES` 三值在文档里抄了 4 份、`INSTRUMENT_KEYS`
# 与 rubric 的 JSON 骨架 3 份、十栏 `REQUIRED` 在 afm-hypo 的 SKILL.md 又一份，
# 而**没有任何测试校验它们与代码相等**——改代码漏改文档，判据层就会写出被拒的值。

SKILLS_DIR = pathlib.Path(__file__).resolve().parent.parent / "skills"
TRIAGE_SKILL = SKILLS_DIR / "afm-triage" / "SKILL.md"
TRIAGE_RUBRIC = SKILLS_DIR / "afm-triage" / "references" / "rubric.md"
HYPO_SKILL = SKILLS_DIR / "afm-hypo" / "SKILL.md"


def test_triage_swappable_states_appear_in_docs():
    """闭集三值必须在 SKILL 与 rubric 模板里都出现——文档可以复述，但要被钉住。"""
    from afm.triage import SWAPPABLE_STATES

    for path in (TRIAGE_SKILL, TRIAGE_RUBRIC):
        text = path.read_text(encoding="utf-8")
        for state in SWAPPABLE_STATES:
            assert state in text, f"{path.name} 里缺 swappable 取值：{state}"


def test_triage_instrument_keys_match_rubric_schema():
    """rubric 的 scores.json 骨架必须列出 instrument 的三个键名。"""
    from afm.triage import INSTRUMENT_KEYS

    text = TRIAGE_RUBRIC.read_text(encoding="utf-8")
    for key in INSTRUMENT_KEYS:
        assert f'"{key}"' in text, f"rubric 的 schema 里缺键：{key}"


def test_triage_rubric_schema_requires_key_and_synthetic():
    """`key` 与 `synthetic` 是 finalize 的**必填**字段——schema 必须写明。

    由来（评审 P1）：这两个字段只活在代码里，照 rubric 逐字打分**必然假红/错标**。
    """
    text = TRIAGE_RUBRIC.read_text(encoding="utf-8")
    assert '"key"' in text
    assert '"synthetic"' in text


def test_card_required_columns_appear_in_hypo_skill():
    """十栏 `REQUIRED` 是卡的结构契约——afm-hypo 的 SKILL.md 里必须逐栏列出。"""
    from afm.cards import REQUIRED

    text = HYPO_SKILL.read_text(encoding="utf-8")
    for col in REQUIRED:
        assert col in text, f"afm-hypo SKILL.md 里缺栏目：{col}"


def test_triage_skill_documents_all_exit_codes():
    """退出码三态是对外承诺——SKILL.md 必须写出 0/1/2，且 2 的含义是「环境不对」。"""
    text = TRIAGE_SKILL.read_text(encoding="utf-8")
    assert "退出码" in text
    # 措辞可以是「环境不对」或「环境或用法不对」——钉的是「2 这一档要说明白」
    assert "环境" in text and "`2`" in text
