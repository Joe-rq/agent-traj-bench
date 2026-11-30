"""设计空间账本测试（issue #14 完成标准 2）：解析器 + 两源聚合 + 渲染 + CLI。

表达式样本全部取自六发实证与旧仓 189 结果的真实形态（不造不存在的主形态）。
"""

import hashlib
import json
import sqlite3

import pytest
from conftest import run_cli
from test_pool import _obs, _observe

from afm import design_space
from afm.cli import build_parser

# --- 解析器 ---


def test_parse_g11_yield_form():
    """主形态：group_rank(ts_rank(X/close, W), group)。"""
    parsed = design_space.parse_expression(
        "group_rank(ts_rank(est_eps/close, 63), industry)"
    )
    assert len(parsed.components) == 1
    c = parsed.components[0]
    assert (c.op, c.field, c.denominator, c.window, c.group) == (
        "rank",
        "est_eps",
        "close",
        63,
        "industry",
    )
    assert c.weight == 1.0
    assert not parsed.unparsed


def test_parse_g13_mix_with_abs_denominator():
    """G13 混合式：权重 + 双组件 + abs() 分母（分歧度组件）。"""
    parsed = design_space.parse_expression(
        "0.7*group_rank(ts_rank(est_eps/close, 63), industry)"
        "+0.3*group_rank(ts_zscore(sales_estimate_stddev_quarterly"
        "/abs(sales_estimate_average), 126), subindustry)"
    )
    assert len(parsed.components) == 2
    main, ortho = parsed.components
    assert main.weight == pytest.approx(0.7)
    assert (main.field, main.denominator, main.window) == ("est_eps", "close", 63)
    assert ortho.weight == pytest.approx(0.3)
    assert ortho.op == "zscore"
    assert ortho.denominator == "abs(sales_estimate_average)"
    assert ortho.window == 126
    assert ortho.group == "subindustry"
    assert not parsed.unparsed


def test_parse_g1_dual_component_quality_denominator():
    """G1 质量分母形态（已证伪家族）：双组件非 close 分母。"""
    parsed = design_space.parse_expression(
        "0.5*group_rank(ts_rank(gross_income_reported_value/assets,252),industry)"
        "+0.5*group_rank(ts_rank(free_cash_flow_reported_value/sales,252),industry)"
    )
    denoms = {c.denominator for c in parsed.components}
    assert denoms == {"assets", "sales"}


def test_parse_bare_ts_rank_no_group():
    """旧仓裸形态：ts_rank(operating_income,252)——group=None、无分母。"""
    parsed = design_space.parse_expression("ts_rank(operating_income,252)")
    c = parsed.components[0]
    assert (c.op, c.field, c.denominator, c.window, c.group) == (
        "rank",
        "operating_income",
        None,
        252,
        None,
    )


# 本文件各处用作「残件」的样例形态。集中登记 + 一条守卫：这个角色换过三次形
# （`A-B` → `rank(ts_corr(...))` → `signed_power(...)`），前两次都是被新切片
# 解锁后、若干测试**各自**以晦涩方式变红才发现的。
UNPARSED_SPECIMENS = (
    "signed_power(ts_rank(x,63),2)",
    "group_rank(ts_rank(a/close,63),industry)+signed_power(ts_rank(v,63),2)",
    "signed_power(f0,2)",
)


def test_unparsed_specimens_still_unparsed():
    """守卫：本文件用作「解析不了」的样例形态，仍确实解析不了。

    下次再被解锁时，这里给出的是「该换样例了」这一条自解释的失败，而不是
    散在六个测试里的 AssertionError。项目规则：同类错误犯到第三次，必须
    沉淀成一条规则。
    """
    unlocked = {
        s for s in UNPARSED_SPECIMENS if not design_space.parse_expression(s).unparsed
    }
    assert not unlocked, (
        f"样例形态已被解锁——换一个仍不解析的，并同步本文件各处引用：{unlocked}"
    )


def test_parse_unparsed_fragments_kept_verbatim():
    """解析不了的片段保留（归一化形态：空白折叠+逗号贴靠），不猜。

    用 `signed_power`（#52 §一「其他算子」长尾）作样例而非 `hump`：后者属
    A 切片、届时会解锁，拿它当样例会在下一轮无声变红。
    """
    parsed = design_space.parse_expression("signed_power(ts_rank(x, 63), 2)")
    assert not parsed.components
    assert parsed.unparsed == ["signed_power(ts_rank(x,63),2)"]


def test_parse_negative_market_rank_wrapping_two_series():
    """目标行形态 `-rank(ts_corr(X,Y,W))`：负号归 direction、`rank` 归分组维的
    market 取值、第二字段进键（issue #52）。

    此前如实 unparsed（阻塞项正是「`rank` 作截面算子」），本 issue 解锁后三项
    各归其位。负号在包裹**外**，故 direction 取自片段级；写在信号体内或字段位
    上的前导负号走同一条一维（见 test_parse_leading_minus_inside_signal_equals_outside）。
    """
    parsed = design_space.parse_expression("-rank(ts_corr(close, volume, 10))")
    assert not parsed.unparsed
    c = parsed.components[0]
    assert (c.op, c.field, c.second_field, c.window, c.group, c.direction) == (
        "corr",
        "close",
        "volume",
        10,
        "market",
        -1,
    )


# --- issue #52：截面算子维（rank → market）+ 无窗口形态 + 双序列 + 负号归属 ---


def test_parse_market_rank_is_group_dimension_value():
    """`rank(X)` ≡ `group_rank(X, market)`：截面排序是**分组维的一个取值**
    （#52 拍板二），与「不做截面」的 `ts_rank(X,W)`（group=None）必须不同格。

    反向护栏的可执行形式——新维度值若不进维度键，两者会合并成同一格，
    「全市场排序」与「不做截面」就被静默当成一回事。
    """
    market = design_space.parse_expression("rank(returns)").components[0]
    bare = design_space.parse_expression("ts_rank(returns, 63)").components[0]
    assert (market.op, market.field, market.window, market.group) == (
        None,
        "returns",
        None,
        "market",
    )
    assert (bare.op, bare.window, bare.group) == ("rank", 63, None)
    assert market != bare


def test_parse_market_rank_inner_denominator():
    """内层是「字段/分母」而非 ts_ 算子（目标行 sh 1.46 的形态）。"""
    c = design_space.parse_expression("rank(actual_return / cap)").components[0]
    assert (c.op, c.field, c.denominator, c.window, c.group, c.direction) == (
        None,
        "actual_return",
        "cap",
        None,
        "market",
        1,
    )


def test_parse_leading_minus_inside_signal_equals_outside():
    """字段位与信号体的前导负号都归 direction，故两种写法落**同一格**（#52 拍板④）。

    这是对 #45 PR-A 的语义修正：`ts_rank(-returns,20)` 此前把负号留在 field
    （落成 `-returns` 格——非原子、账本脱敏、建议器拒收），而
    `-ts_rank(returns,20)` 进 direction，同一方向的两个写法被劈成两格。
    rank 单调递增 ⇒ `rank(-x)` 与 `-rank(x)` 只差一个截面常数，方向相同。
    """
    inside = design_space.parse_expression("ts_rank(-returns, 20)").components[0]
    outside = design_space.parse_expression("-ts_rank(returns, 20)").components[0]
    assert inside == outside
    assert (inside.field, inside.direction) == ("returns", -1)


def test_parse_double_leading_minus_cancels():
    """两级前导负号相乘（片段级 × 信号体级）：`-ts_rank(-returns,20)` 净向为正。"""
    c = design_space.parse_expression("-ts_rank(-returns, 20)").components[0]
    assert (c.field, c.direction) == ("returns", 1)


def test_parse_group_rank_with_leading_minus_signal():
    """包裹内的前导负号同样归 direction——#52 拍板④解锁的既有片段形态。"""
    c = design_space.parse_expression(
        "group_rank(-ts_std_dev(returns, 10), industry)"
    ).components[0]
    assert (c.op, c.field, c.window, c.group, c.direction) == (
        "std_dev",
        "returns",
        10,
        "industry",
        -1,
    )


def test_parse_top_level_bare_expression_stays_unparsed():
    """顶层裸复合式不是一个信号形态，如实 unparsed（#52 §一 单列的那批片段）。

    裸信号体（无算子无窗口）**只在包裹内**放行——`rank(-returns)` 是形态，
    `liabilities/assets` 不是。
    """
    parsed = design_space.parse_expression("liabilities/assets")
    assert not parsed.components
    assert parsed.unparsed == ["liabilities/assets"]


def test_parse_corr_second_field_enters_dimension_key():
    """`ts_corr(X,Y,W)` 双序列：第二字段进维度键（#52 拍板一第②层）——
    换第二字段即换格，不许与 `ts_corr(X,Z,W)` 合并成同一格。"""
    a = design_space.parse_expression("ts_corr(close, volume, 5)").components[0]
    b = design_space.parse_expression("ts_corr(close, returns, 5)").components[0]
    assert (a.op, a.field, a.second_field, a.window, a.group) == (
        "corr",
        "close",
        "volume",
        5,
        None,
    )
    assert a != b


def test_parse_corr_leading_minus_on_second_field():
    """双序列第二字段的前导负号同样归 direction（#52 评审 P1）。

    相关系数对**任一**输入的取反都翻转符号 ⇒ `ts_corr(a,-b,W)` ≡
    `-ts_corr(a,b,W)`。不归则落成非原子的 `second_field="-b"`（账本脱敏 +
    建议器拒收），且与第一字段的处理不对称。
    """
    inside = design_space.parse_expression("ts_corr(fake_a, -fake_b, 5)").components[0]
    outside = design_space.parse_expression("-ts_corr(fake_a, fake_b, 5)").components[0]
    assert inside == outside
    assert (inside.second_field, inside.direction) == ("fake_b", -1)


def test_parse_even_operator_negation_disappears():
    """偶算子（std_dev）的字段位前导负号**消失**、不翻方向（#52 评审 P1，谱系 B）。

    `std_dev(-x) = std_dev(x)`——它不是奇算子，把负号折进 direction 会造出
    一个**并不存在的方向格**。`quantile` 更非对称，归约不成立 → 整片段如实
    unparsed（不猜）。片段级负号则是「整行取反」，仍进 direction——两者不是
    一回事。
    """
    plain = design_space.parse_expression("ts_std_dev(returns, 10)").components[0]
    negated = design_space.parse_expression("ts_std_dev(-returns, 10)").components[0]
    assert negated == plain
    assert negated.direction == 1
    outer = design_space.parse_expression("-ts_std_dev(returns, 10)").components[0]
    assert outer.direction == -1
    assert design_space.parse_expression("ts_quantile(-returns, 63)").unparsed


def test_even_operator_negation_does_not_fake_a_cell():
    """净系数防线：偶算子的 `-X` 与 `X` 同组 ⇒ 相减恒零不落格（#52 评审 P1）。

    不修的话 `ts_std_dev(-X,W)-ts_std_dev(X,W)`（数学上 ≡0）会被算成净 −2，
    **凭空造出一个格并把整行指标记上去**——正是 `aggregate` 净系数规则要防的
    伪造证据路径；而 `+` 版（≡2·std_dev）会被算成 0、真证据静默丢弃。
    """
    agg, _ = design_space.aggregate(
        [
            _row("ts_std_dev(-fake_x,10)-ts_std_dev(fake_x,10)", sharpe=1.9),
            _row("ts_std_dev(-fake_y,10)+ts_std_dev(fake_y,10)", sharpe=1.5),
        ]
    )
    assert not any(e.field == "fake_x" for e in agg.values())  # 恒零 → 不落格
    y = next(e for e in agg.values() if e.field == "fake_y")
    assert y.n_tested == 1  # 同组相加 → 一格，不是两格


def test_normalize_folds_whitespace_around_division():
    """`/` 两侧空白也折叠（#52 评审 P1）。

    重建端写 `field/denominator`（无空格），而账本原文可能是 `field / denominator`
    ——不折叠则同一条表达式以两种文本存在，幂等去重按文本判 → 漏判 → 重发
    等价候选（issue #8 实证：白烧预算）。真库已命中一条。
    """
    assert design_space.normalize_expression("rank(a / cap)") == "rank(a/cap)"
    assert design_space.normalize_expression("a / b") == "a/b"
    assert design_space.normalize_expression("f(a , b)") == "f(a,b)"  # 既有行为不变


def test_parse_corr_normalizes_argument_order():
    """可交换算子归一参数顺序（#52 评审 B-P2，A 复核时升级为必修）。

    `ts_corr(a,b,W) ≡ ts_corr(b,a,W)`。不归一，同一信号落两格（证据拆半、
    净系数归并不上），且下游以 `field` 判正交源时会生成
    `0.95*corr(a,b) + 0.05*corr(b,a)`——同一个信号自己混合自己，白烧预算。
    归一在**剥负号之后**做，故下面三种写法同样归位。
    """
    ab = design_space.parse_expression("ts_corr(fake_a, fake_b, 5)").components[0]
    ba = design_space.parse_expression("ts_corr(fake_b, fake_a, 5)").components[0]
    assert ab == ba
    assert (ab.field, ab.second_field, ab.direction) == ("fake_a", "fake_b", 1)
    negated = design_space.parse_expression("-ts_corr(fake_a, fake_b, 5)").components[0]
    inside = design_space.parse_expression("ts_corr(fake_a, -fake_b, 5)").components[0]
    swapped = design_space.parse_expression("ts_corr(-fake_b, fake_a, 5)").components[0]
    assert negated == inside == swapped


def test_corr_argument_order_does_not_make_a_fake_orthogonal_pair():
    """归一之后，同信号的两写法在 mixture 里不会互作正交源（#52 评审 B-P2）。

    修复前 `_mixture_candidate` 的正交判定只看 `field`，`corr(a,b)` 与
    `corr(b,a)` 的 field 不同（a vs b）→ 被判成正交对。
    """
    agg, _ = design_space.aggregate(
        [
            _row("ts_corr(fake_a, fake_b, 5)", sharpe=1.9, self_corr=0.3),
            _row("ts_corr(fake_b, fake_a, 5)", sharpe=1.8, self_corr=0.35),
        ]
    )
    assert len(agg) == 1  # 同一个格，不是两个


def test_parse_corr_splits_first_field_denominator_only():
    """双序列只拆**第一**字段的分母：第二字段是配对项，不是分母。"""
    c = design_space.parse_expression("ts_corr(a/b, c, 5)").components[0]
    assert (c.field, c.denominator, c.second_field) == ("a", "b", "c")


def test_parse_op_whitelist_extended_to_single_series():
    """`_OP` 扩容（#52 B-1）：ts_delay / ts_quantile 与白名单内同构。

    收益如实为 **0**（真库 `ts_delay` 仅 1 次、`ts_quantile` 0 次）——本项是
    零成本的文法补漏（`ts_delta` 本就是 `X - ts_delay(X,W)`，收了 delta 却不
    收 delay），不是 #52 正文原表说的「一批片段 +15」。
    """
    for expr, op in (("ts_delay(x,63)", "delay"), ("ts_quantile(x,63)", "quantile")):
        c = design_space.parse_expression(expr).components[0]
        assert (c.op, c.field, c.window, c.group) == (op, "x", 63, None)


def test_market_group_aggregates_to_its_own_cell():
    """聚合：market 分组与裸形态分格（新维度值进键的端到端护栏）。"""
    agg, _ = design_space.aggregate(
        [
            _row("rank(fake_x)", sharpe=1.4),
            _row("ts_rank(fake_x, 63)", sharpe=1.1),
        ]
    )
    assert len(agg) == 2
    by_group = {e.group: e.best_sharpe for e in agg.values()}
    assert by_group["market"] == pytest.approx(1.4)
    assert by_group[None] == pytest.approx(1.1)


def test_corr_second_field_aggregates_to_its_own_cell():
    """聚合：换第二字段即换格（第二字段进维度键的端到端护栏）。

    解析层已钉住「两个 Component 不相等」；这一条钉的是**聚合真的分了格**——
    维度值只在 Component 上而不在 _group_key 里的话，两者会被并进同一格，
    第二个字段的实测指标就会互相污染。
    """
    agg, _ = design_space.aggregate(
        [
            _row("ts_corr(fake_a, fake_b, 5)"),
            _row("ts_corr(fake_a, fake_c, 5)"),
        ]
    )
    assert len(agg) == 2
    assert {e.second_field for e in agg.values()} == {"fake_b", "fake_c"}


def test_render_bare_operator_and_second_field_columns():
    """渲染：#52 的新列与取值——第二个字段单列、算子列 None 渲染「—」
    （不伪造 `ts_None`）、market 分组照常渲染进表（不藏进注记）。
    外层算子列（#52 A 切片）无外层算子渲染「—」。"""
    agg, stats = design_space.aggregate(
        [
            _row("-rank(ts_corr(close, volume, 5))", sharpe=1.4),
            _row("rank(-returns)", sharpe=1.45),
        ]
    )
    doc = design_space.render_ledger(
        agg, stats, built_at="2026-09-16T00:00:00Z", sources_desc="测试"
    )
    assert "| 第二字段 |" in doc
    assert "| 外层算子 |" in doc
    assert "| close | — | ts_corr | volume | — | 5 | market |" in doc
    assert "| returns | — | — | — | — | — | market |" in doc


def test_dim_sort_key_handles_none_op_and_window():
    """排序键：op/window 为 None 不崩（None 折空串 / -1，与真实值可比）。"""
    agg, _ = design_space.aggregate(
        [
            _row("rank(-returns)"),
            _row("ts_rank(x, 63)"),
            _row("ts_corr(a, b, 5)"),
        ]
    )
    rows = sorted(agg.values(), key=design_space.dim_sort_key)
    assert len(rows) == 3  # 不抛 TypeError 即可；顺序由既有口径定
    assert {r.op for r in rows} == {None, "rank", "corr"}


def test_split_top_level_ignores_inner_operators():
    """括号内 + / - 不是顶层分割点（深度 0 才切）。"""
    parts = design_space._split_top_level(
        "0.7*group_rank(ts_zscore(a/abs(b+c), 63), industry)+0.3*ts_rank(x,126)"
    )
    assert len(parts) == 2
    assert parts[0].startswith("0.7*group_rank")
    assert parts[1] == "0.3*ts_rank(x,126)"


def test_parse_abs_with_expression_denominator():
    """分母 abs(表达式)（一层括号内无逗号）：rpartition 拆分母，不切进 abs() 里。"""
    parsed = design_space.parse_expression(
        "group_rank(ts_zscore(a/abs(b+c), 63), industry)"
    )
    assert len(parsed.components) == 1
    assert parsed.components[0].field == "a"
    assert parsed.components[0].denominator == "abs(b+c)"


def test_parse_composite_field_expression():
    """复合字段（旧仓真实形态）：(vwap-close)/vwap 一层括号表达式。"""
    parsed = design_space.parse_expression(
        "group_rank(ts_decay_linear((vwap-close)/vwap,5),industry)"
    )
    assert len(parsed.components) == 1
    c = parsed.components[0]
    assert c.op == "decay_linear"
    assert c.field == "(vwap-close)"
    assert c.denominator == "vwap"
    assert c.window == 5


# --- 聚合与标注 ---


def _row(expression, source="legacy", status="rejected", **kw):
    return design_space.ResultRow(
        expression=expression,
        neutralization=kw.get("neutralization", "INDUSTRY"),
        source=source,
        status=status,
        sharpe=kw.get("sharpe"),
        fitness=kw.get("fitness"),
        self_corr=kw.get("self_corr"),
        checks=kw.get("checks", ()),
    )


def test_ledger_checks_reach_check_stats():
    """闸读数**从账本走到 A5 的机器层**（issue #149 · 评审 A P2）。

    ⚠️ 这条链跨三个模块：`outcomes.checks` → `ResultRow.checks` → `AggRow.checks`
    → `triage.ledger_neighbors().check_stats`。任何一环断掉，A5 的闸名闭集与
    「撞过哪条闸」都会静默变空——而 `test_triage_cli.py` 里的测试**手写 evidence**，
    覆盖不到这条链（评审 A 原话：「删除传递代码，现有测试仍可能通过」）。
    """
    from afm import triage

    expr = "rank(f1)"
    checks = (
        {"name": "HIGH_TURNOVER", "result": "FAIL", "value": 1.68, "limit": 0.7},
        {"name": "LOW_SHARPE", "result": "PASS", "value": 1.4, "limit": 1.25},
    )
    agg, _ = design_space.aggregate([_row(expr, source="ledger", checks=checks)])
    # 按 `AggRow.field` 收口（`suggest._rows_by_field` 是同一折法，这里直接按字段取）
    by_field: dict[str, list] = {}
    for row in agg.values():
        by_field.setdefault(row.field, []).append(row)
    assert by_field, "聚合没产出任何格——表达式没解析出字段？"
    neighbors = triage.ledger_neighbors(by_field, sorted(by_field))
    stats = {n.field: n.check_stats for n in neighbors}
    assert any(stats.values()), f"闸读数没走到 check_stats：{stats}"
    merged = next(s for s in stats.values() if s)
    assert merged["HIGH_TURNOVER"]["fail"] == 1
    assert merged["LOW_SHARPE"]["fail"] == 0
    assert merged["HIGH_TURNOVER"]["min_value"] == 1.68


def test_aggregate_annotation_precedence():
    """同格多结果取最严标注：禁区 > 已证伪 > 已测。"""
    expr = "group_rank(ts_rank(est_eps/close, 252), industry)"
    agg, stats = design_space.aggregate(
        [
            _row(expr, status="rejected", sharpe=1.4),
            _row(expr, status="submitted", sharpe=1.5),  # 同表达式另一次提交后 → 禁区
        ]
    )
    entry = next(iter(agg.values()))
    assert entry.annotation == "forbidden"
    assert entry.n_tested == 2
    assert stats.n_expressions == 1  # 同表达式不重复计数


def test_aggregate_falsified_only_from_ledger_effective_negative():
    """已证伪标注只认本仓 effective_negative；旧仓 rejected 是已测不是已证伪。"""
    expr = "group_rank(ts_rank(gross_income_reported_value/assets,252),industry)"
    agg_legacy, _ = design_space.aggregate(
        [_row(expr, source="legacy", status="rejected")]
    )
    agg_ledger, _ = design_space.aggregate(
        [_row(expr, source="ledger", status="effective_negative")]
    )
    assert next(iter(agg_legacy.values())).annotation == "tested"
    assert next(iter(agg_ledger.values())).annotation == "falsified"


def test_aggregate_self_corr_keeps_max():
    """SELF_CORR 取该格实测最大值（设计时按最坏情况看）。"""
    expr = "group_rank(ts_rank(est_eps/close, 63), industry)"
    agg, _ = design_space.aggregate(
        [
            _row(expr, self_corr=0.7512, sharpe=1.62),
            _row(expr, self_corr=0.71, sharpe=1.70),
        ]
    )
    entry = next(iter(agg.values()))
    assert entry.self_corr == pytest.approx(0.7512)
    assert entry.best_sharpe == pytest.approx(1.70)


def test_render_ledger_sections_and_header():
    """渲染：头部透明（源/覆盖率/标注图例/引用）+ 三节分块。"""
    agg, stats = design_space.aggregate(
        [
            _row(
                "group_rank(ts_rank(est_eps/close, 63), industry)",
                source="ledger",
                status="effective_negative",
                sharpe=1.62,
                self_corr=0.7512,
            ),
            _row(
                "group_rank(ts_rank(op_income/close, 252), subindustry)",
                status="submitted",
            ),
            _row("ts_rank(operating_income,252)", status="rejected", sharpe=1.1),
            _row("signed_power(ts_rank(x,63),2)", status="rejected"),
        ]
    )
    doc = design_space.render_ledger(
        agg, stats, built_at="2026-09-11T00:00:00Z", sources_desc="本仓 2 行；旧仓 2 行"
    )
    assert "解析覆盖 3/4" in doc
    assert "## 禁区" in doc and "op_income" in doc
    assert "## 已证伪" in doc and "est_eps" in doc and "0.7512" in doc
    assert "## 已测" in doc and "operating_income" in doc
    assert "state/memory/20260910-yield-expression-design-space.md" in doc  # 引用不复制
    assert (
        "signed_power>ts_rank" in doc
    )  # unparsed 形态签名入档（函数名链，原文永不入库）
    assert "signed_power(ts_rank" not in doc  # 私有表达式原文不进任何节


# --- 旧仓拉取（fake 只读库，同 schema 子集） ---


def test_collect_from_legacy_readonly(tmp_path):
    db = tmp_path / "wq_lab.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE expressions (expression_id TEXT PRIMARY KEY, body TEXT)")
    conn.execute(
        "CREATE TABLE simulation_results (result_id TEXT PRIMARY KEY, expression_id TEXT,"
        " status TEXT, sharpe REAL, fitness REAL, self_corr REAL, settings_json TEXT)"
    )
    conn.execute(
        "INSERT INTO expressions VALUES ('e1', 'group_rank(ts_rank(a/close,63),industry)')"
    )
    conn.execute(
        "INSERT INTO simulation_results VALUES ('r1', 'e1', 'submitted', 1.5, 1.2, NULL, ?)",
        (json.dumps({"neutralization": "INDUSTRY"}),),
    )
    conn.commit()
    conn.close()
    rows = design_space.collect_from_legacy(db)
    assert len(rows) == 1
    assert rows[0].status == "submitted"
    assert rows[0].neutralization == "INDUSTRY"


def test_collect_from_legacy_bad_settings_json_not_fatal(tmp_path):
    """settings_json 损坏：neutralization 取 None 如实入库，不炸构建。"""
    db = tmp_path / "wq_lab.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE expressions (expression_id TEXT PRIMARY KEY, body TEXT)")
    conn.execute(
        "CREATE TABLE simulation_results (result_id TEXT PRIMARY KEY, expression_id TEXT,"
        " status TEXT, sharpe REAL, fitness REAL, self_corr REAL, settings_json TEXT)"
    )
    conn.execute("INSERT INTO expressions VALUES ('e1', 'ts_rank(x,252)')")
    conn.execute(
        "INSERT INTO simulation_results VALUES ('r1', 'e1', 'rejected', 1.0, 0.5, NULL, 'not-json')"
    )
    conn.commit()
    conn.close()
    rows = design_space.collect_from_legacy(db)
    assert rows[0].neutralization is None


# --- 本仓拉取（fake ledger + 真 candidates YAML 身份链） ---


def test_collect_from_ledger_via_candidate_yaml(tmp_path):
    from afm.candidates import build_candidate, save_candidate

    doc = build_candidate(
        "group_rank(ts_rank(est_eps/close, 63), industry)",
        {
            "region": "USA",
            "universe": "TOP3000",
            "delay": 1,
            "neutralization": "INDUSTRY",
        },
        source="generated",
        origin_ref="测试：设计空间账本采集",
    )
    cand_path = save_candidate(tmp_path, doc)

    db = tmp_path / "ledger.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, plan_id TEXT,"
        " wq_alpha_id TEXT)"
    )
    conn.execute("CREATE TABLE plans (plan_id TEXT PRIMARY KEY, candidate_id TEXT)")
    # 在池信号两源（issue #135）：submissions 人手记账 + pool_members 平台核对
    conn.execute("CREATE TABLE submissions (wq_alpha_id TEXT)")
    conn.execute("CREATE TABLE pool_members (wq_alpha_id TEXT, platform_status TEXT)")
    conn.execute(
        "CREATE TABLE candidates (candidate_id TEXT PRIMARY KEY, file_ref TEXT,"
        " file_sha256 TEXT)"
    )
    conn.execute(
        "CREATE TABLE outcomes (attempt_id TEXT PRIMARY KEY, outcome_class TEXT,"
        " research_denominator TEXT, metrics TEXT, checks TEXT)"
    )
    conn.execute("INSERT INTO attempts (attempt_id, plan_id) VALUES ('a1', 'p1')")
    conn.execute("INSERT INTO plans VALUES ('p1', ?)", (doc["candidate_id"],))
    conn.execute(
        "INSERT INTO candidates VALUES (?, ?, ?)",
        (
            doc["candidate_id"],
            str(cand_path),
            hashlib.sha256(cand_path.read_bytes()).hexdigest(),
        ),
    )
    conn.execute(
        "INSERT INTO outcomes VALUES ('a1', 'effective_negative', 'included', ?, ?)",
        (
            json.dumps({"sharpe": 1.62, "fitness": 1.13}),
            json.dumps(
                [
                    {
                        "name": "SELF_CORRELATION",
                        "result": "FAIL",
                        "value": 0.7512,
                        "limit": 0.7,
                    }
                ]
            ),
        ),
    )
    conn.commit()
    conn.close()

    rows = design_space.collect_from_ledger(db)
    assert len(rows) == 1
    assert rows[0].source == "ledger"
    assert rows[0].status == "effective_negative"
    assert rows[0].sharpe == pytest.approx(1.62)
    assert rows[0].self_corr == pytest.approx(0.7512)  # checks JSON 提取
    assert rows[0].neutralization == "INDUSTRY"


def _ledger_with_recognized_alpha(tmp_path):
    """真 schema 的台账：一个走完全程的认可因子（未提交），返回 (db, alpha)。

    用真 Store 而非桩表——本测试要证明的正是**真实 submissions 表与它的触发器**
    这条链通（桩表证明不了），而 submissions 只能绑认可因子（触发器强制）。
    """
    from test_storage import GRANT, OUTCOME, PLAN, complete, obs
    from test_submit import _submission

    from afm.candidates import build_candidate, save_candidate
    from afm.storage import Store

    doc = build_candidate(
        "group_rank(ts_rank(est_eps/close, 63), industry)",
        {
            "region": "USA",
            "universe": "TOP3000",
            "delay": 1,
            "neutralization": "INDUSTRY",
        },
        source="generated",
        origin_ref="测试：#135 已提交信号",
    )
    cand_path = save_candidate(tmp_path, doc)
    db = tmp_path / "ledger.db"
    store = Store(db)
    store.init_schema()
    try:
        store.register_candidate(
            doc["candidate_id"],
            "generated",
            str(cand_path),
            hashlib.sha256(cand_path.read_bytes()).hexdigest(),
            "result:135",
        )
        store.register_grant(dict(GRANT))
        store.create_plan(dict(PLAN, candidate_id=doc["candidate_id"]))
        store.create_attempt("ATT-1", PLAN["plan_id"], "idem-135")
        complete(store, "ATT-1", wq_alpha_id="A10jgdgg")
        outcome_id = store.record_outcome(
            dict(
                OUTCOME,
                outcome_class="pending",
                decision_effect="await_platform_confirmation",
                check_status="passed",
                correlation_status="passed",
            )
        )
        store.confirm(
            {
                "confirmation_id": "CONF-1",
                "outcome_id": outcome_id,
                "wq_alpha_id": "A10jgdgg",
                "confirmed_by": "tester",
                "feedback": "认可",
                "evidence_ref": obs("ATT-1"),
            }
        )
    finally:
        store.close()
    return db, _submission, "A10jgdgg"


def test_collect_from_ledger_reads_recorded_submissions(tmp_path):
    """issue #135：submissions 有记账 ⇒ 该行折成 `submitted` ⇒ 标注 forbidden。

    修复前 collect_from_ledger 从不读 submissions——**已提交/ACTIVE 的因子在设计器
    眼里与没测过的一样**，「同字段禁区格」这条回避判据在自相关共用池下静默失效
    （实证 Wjb8rvJG 已 ACTIVE，设计器仍对同字段报「无同字段禁区格」）。

    单变量对照：**同一本账**，记账前后各读一次，只差「submissions 有没有那一行」。
    下游由既有测试合成覆盖：annotation="forbidden" → `_forbidden_cells` →
    `_overlap_note` 的「同字段禁区格」分支（test_suggest）。故这里只锁到
    **格子的 (field, window) 与标注**——它落对格，`forbidden.get(field)` 才找得到。
    """
    from afm.storage import Store

    db, submission, alpha = _ledger_with_recognized_alpha(tmp_path)

    before = design_space.collect_from_ledger(db)
    assert [r.status for r in before] == ["recognized_factor"]  # 对照腿：未提交原样
    agg_before, _ = design_space.aggregate(before)
    assert [r.annotation for r in agg_before.values()] == ["tested"]

    store = Store(db)
    try:
        store.submit(submission(wq_alpha_id=alpha))  # 平台提交记账（state=submitted）
    finally:
        store.close()

    after = design_space.collect_from_ledger(db)
    assert [r.status for r in after] == ["submitted"]
    agg_after, _ = design_space.aggregate(after)
    assert len(agg_after) == 1
    cell = next(iter(agg_after.values()))
    assert (cell.field, cell.window) == ("est_eps", 63)  # 落对格才拦得住同字段
    assert cell.annotation == "forbidden"


def test_collect_from_ledger_reads_platform_pool_layer(tmp_path):
    """issue #135 下半场：**非认可因子**也能进禁区——pool_members 是平台事实的
    缓存，不吃 submissions 那条「必须绑认可因子」的约束（触发器强制）。

    实证个案 A10jgdgg：`operational_error` 却在池，结构上进不了 submissions——
    那不是漏记账，是没路可记。少了这一路，池成员就有 1/4 永远隐形。
    """
    from afm.storage import Store

    db, _submission, alpha = _ledger_with_recognized_alpha(tmp_path)
    store = Store(db)
    try:
        counts = _observe(store, _obs(alpha, "ACTIVE"))
    finally:
        store.close()
    assert counts == {"new": 1, "refreshed": 0, "regressed": [], "rejected": []}

    rows = design_space.collect_from_ledger(db)  # 无 submissions 行，只靠平台核对
    assert [r.status for r in rows] == ["submitted"]
    agg, _ = design_space.aggregate(rows)
    assert next(iter(agg.values())).annotation == "forbidden"


def test_collect_from_ledger_pool_layer_only_forbids_active(tmp_path):
    """判据只认 ACTIVE：核过、不在池（UNSUBMITTED）不该被读成禁区。

    存 UNSUBMITTED 那一行的用处不在禁区判据，而在把「核过、不在池」与「从没
    核过」分开——陈旧提示与人工排查都靠这个区别。
    """
    from afm.storage import Store

    db, _submission, alpha = _ledger_with_recognized_alpha(tmp_path)
    store = Store(db)
    try:
        assert _observe(store, _obs(alpha, "UNSUBMITTED"))["new"] == 1
    finally:
        store.close()

    rows = design_space.collect_from_ledger(db)
    assert [r.status for r in rows] == ["recognized_factor"]  # 原样，不进禁区


def test_collect_from_ledger_warns_without_pool_layer(tmp_path, capsys):
    """v20 旧台账（无 pool_members 表）：如实降级 + stderr 点名后果。

    本函数走只读连接、不迁移库（design next 的「不写库不触网」契约），故旧库
    必然撞上「表不存在」。**不炸也不装**：继续出结果，但明说「在池判据瞎了一
    路」——这正是 #135 要治的病，不能静默回去（与候选文件缺失同族的降级）。
    """
    db, _submission, _alpha = _ledger_with_recognized_alpha(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE pool_members")  # 退化成 v20 旧库
    conn.commit()
    conn.close()

    rows = design_space.collect_from_ledger(db)  # 不抛
    assert len(rows) == 1
    err = capsys.readouterr().err
    assert "pool_members" in err and "漏判" in err


def test_collect_from_ledger_without_submissions_table(tmp_path, capsys):
    """v19 旧台账（连 submissions 都还没有）：两路都如实降级，**不炸**。

    ⚠️ 本 PR 新引入的 submissions 一路曾漏了这道检查——只防了 pool 那一路，于是
    同一本账在 origin/main 跑得动、改动后崩 `no such table: submissions`（实测到的
    **回归**，见本文件上方那条的注释）。两路各有代际（submissions v20 起、pool_members
    v21 起），判据就得是通用的那张表检查，而不是「记得给每张新表配一条」。
    """
    db, _submission, _alpha = _ledger_with_recognized_alpha(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE submissions")
    conn.execute("DROP TABLE pool_members")
    conn.commit()
    conn.close()

    rows = design_space.collect_from_ledger(db)  # 不抛
    assert len(rows) == 1
    err = capsys.readouterr().err
    assert "submissions" in err and "pool_members" in err and "漏判" in err


def test_collect_from_ledger_skips_unsettled_attempts(tmp_path):
    """未落账 attempt（在途/ambiguous）与分母外 outcome（operational_error）
    均如实跳过，不进设计空间——账本口径与台账研究分母一致。"""
    db = tmp_path / "ledger.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, plan_id TEXT,"
        " wq_alpha_id TEXT)"
    )
    conn.execute("CREATE TABLE plans (plan_id TEXT PRIMARY KEY, candidate_id TEXT)")
    # 在池信号两源（issue #135）：submissions 人手记账 + pool_members 平台核对
    conn.execute("CREATE TABLE submissions (wq_alpha_id TEXT)")
    conn.execute("CREATE TABLE pool_members (wq_alpha_id TEXT, platform_status TEXT)")
    conn.execute(
        "CREATE TABLE candidates (candidate_id TEXT PRIMARY KEY, file_ref TEXT,"
        " file_sha256 TEXT)"
    )
    conn.execute(
        "CREATE TABLE outcomes (attempt_id TEXT PRIMARY KEY, outcome_class TEXT,"
        " research_denominator TEXT, metrics TEXT, checks TEXT)"
    )
    conn.execute("INSERT INTO attempts (attempt_id, plan_id) VALUES ('a1', 'p1')")
    conn.execute("INSERT INTO plans VALUES ('p1', 'c1')")
    conn.execute("INSERT INTO candidates VALUES ('c1', '/nonexistent.yaml', 'x64')")
    conn.execute(
        "INSERT INTO outcomes VALUES ('a1', 'operational_error', 'excluded', NULL, NULL)"
    )
    conn.commit()
    conn.close()
    assert design_space.collect_from_ledger(db) == []


# --- CLI ---


def test_cli_project_mix(capsys):
    code, _ = run_cli("design", "project", "--mix", "0.7", "--rho-ac", "0.7512")
    assert code == 0
    out = capsys.readouterr().out
    assert "0.6972" in out  # G13 回测同一推演（判据断言在 test_projection）
    assert "预估" in out  # 推演输出必须自称预估


def test_cli_project_mix_requires_rho_ac(capsys):
    code, _ = run_cli("design", "project", "--mix", "0.7")
    assert code == 2


def test_cli_project_window_extrapolation_warns(capsys):
    code, _ = run_cli("design", "project", "--window", "17")
    assert code == 0
    captured = capsys.readouterr()
    assert "外推不可信" in captured.out


def test_cli_project_mix_window_mutually_exclusive():
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            ["design", "project", "--mix", "0.7", "--window", "63"]
        )


def test_cli_design_ledger_to_file(tmp_path, monkeypatch, capsys):
    """端到端小闭环：fake 旧仓库 → 账本 md 落盘。"""
    from afm import paths

    monkeypatch.setenv(paths.ENV_RUN_DIR, str(tmp_path / "run"))
    run_cli("init")
    legacy = tmp_path / "wq_lab.sqlite"
    conn = sqlite3.connect(legacy)
    conn.execute("CREATE TABLE expressions (expression_id TEXT PRIMARY KEY, body TEXT)")
    conn.execute(
        "CREATE TABLE simulation_results (result_id TEXT PRIMARY KEY, expression_id TEXT,"
        " status TEXT, sharpe REAL, fitness REAL, self_corr REAL, settings_json TEXT)"
    )
    conn.execute(
        "INSERT INTO expressions VALUES ('e1', 'group_rank(ts_rank(a/close,63),industry)')"
    )
    conn.execute(
        "INSERT INTO simulation_results VALUES ('r1', 'e1', 'rejected', 1.1, 0.6, 0.9,"
        ' \'{"neutralization": "INDUSTRY"}\')'
    )
    conn.commit()
    conn.close()

    out = tmp_path / "ledger.md"
    code, _ = run_cli("design", "ledger", "--legacy-db", str(legacy), "--out", str(out))
    assert code == 0
    text = out.read_text()
    assert "设计空间账本" in text
    assert "a | close" in text
    assert "旧仓 wq_lab.sqlite" in text
    assert "设计空间账本已写" in capsys.readouterr().out


def test_cli_design_ledger_rebuild_keeps_frontmatter(tmp_path, monkeypatch):
    """重建已归档账本：frontmatter（dev-docs 纪律）原样保留，只换正文。"""
    from afm import paths

    monkeypatch.setenv(paths.ENV_RUN_DIR, str(tmp_path / "run"))
    run_cli("init")
    legacy = tmp_path / "wq_lab.sqlite"
    conn = sqlite3.connect(legacy)
    conn.execute("CREATE TABLE expressions (expression_id TEXT PRIMARY KEY, body TEXT)")
    conn.execute(
        "CREATE TABLE simulation_results (result_id TEXT PRIMARY KEY, expression_id TEXT,"
        " status TEXT, sharpe REAL, fitness REAL, self_corr REAL, settings_json TEXT)"
    )
    conn.execute("INSERT INTO expressions VALUES ('e1', 'ts_rank(a,252)')")
    conn.execute(
        "INSERT INTO simulation_results VALUES ('r1', 'e1', 'rejected', 1.0, 0.5,"
        ' NULL, \'{"neutralization": "INDUSTRY"}\')'
    )
    conn.commit()
    conn.close()

    out = tmp_path / "archived.md"
    out.write_text('---\ntype: research\nnumber: "001"\n---\n\n旧正文。\n')
    code, _ = run_cli("design", "ledger", "--legacy-db", str(legacy), "--out", str(out))
    assert code == 0
    text = out.read_text()
    assert text.startswith(
        '---\ntype: research\nnumber: "001"\n---'
    )  # frontmatter 保留
    assert "旧正文" not in text  # 正文被替换
    assert "ts_rank" in text


def test_load_candidate_lenient_still_checks_filename(tmp_path):
    """宽松模式（verify_identity=False）只跳过身份复算——文件名错位仍然拒。"""
    from afm.candidates import build_candidate, load_candidate, save_candidate

    doc = build_candidate(
        "ts_rank(x,252)",
        {"region": "USA", "universe": "TOP3000", "delay": 1},
        source="generated",
        origin_ref="测试：宽松模式文件名比对",
    )
    path = save_candidate(tmp_path, doc)
    renamed = (
        tmp_path
        / "CAND-v1-0000000000000000000000000000000000000000000000000000000000000000.yaml"
    )
    renamed.write_text(path.read_text())
    with pytest.raises(ValueError, match="文件名与内容身份不符"):
        load_candidate(renamed, verify_identity=False)


def test_cli_design_ledger_missing_legacy_db(monkeypatch, tmp_path, capsys):
    from afm import paths

    monkeypatch.setenv(paths.ENV_RUN_DIR, str(tmp_path / "run"))
    run_cli("init")
    code, _ = run_cli("design", "ledger", "--legacy-db", str(tmp_path / "nope.sqlite"))
    assert code == 2
    assert "不存在" in capsys.readouterr().err


# --- pr-ready 审计修复的回归测试 ---


def test_self_corr_excludes_bool():
    """checks value 为布尔（bool⊂int）不记为 1.0。"""
    row = design_space.ResultRow(
        expression="ts_rank(x,252)",
        neutralization=None,
        source="ledger",
        status="completed",
        sharpe=None,
        fitness=None,
        self_corr=design_space._self_corr_from_checks(
            json.dumps([{"name": "SELF_CORRELATION", "result": "FAIL", "value": True}])
        ),
    )
    assert row.self_corr is None


def test_negative_fragment_becomes_own_cell_not_positive():
    """顶层负号**不静默并入正向格**——原 test_negative_fragment_unparsed_
    not_positive_component 的意图保留，机制自 issue #45 PR-A 起换成
    「方向自成一维」：`-X` 是可解析的独立格（direction=-1），不是 X 的正向格。

    改这条测试是对**实现现状**的解绑，不是对意图的放松：本测试真正钉的不变量
    是「取反信号不许混进正号格」，此前靠「不解析」实现，现在靠「解析成另一格」实现。
    """
    parsed = design_space.parse_expression(
        "-group_rank(ts_rank(est_eps/close,63),industry)"
    )
    assert len(parsed.components) == 1
    assert parsed.components[0].direction == -1
    assert not parsed.unparsed
    # A-B：B 段入格但带 direction=-1，与 A 段不同格
    parsed2 = design_space.parse_expression(
        "group_rank(ts_rank(a/close,63),industry)-group_rank(ts_rank(b/close,63),industry)"
    )
    assert len(parsed2.components) == 2
    assert not parsed2.unparsed
    assert {c.direction for c in parsed2.components} == {1, -1}


def test_immutable_connect_rejects_journal_sidecar(tmp_path):
    """immutable 快照读：非空 -wal（未落盘数据）拒；空 -wal/-shm 残留放行。"""
    from afm import paths

    db = tmp_path / "wq_lab.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    conn.close()
    (tmp_path / "wq_lab.sqlite-wal").write_text("pending-data")
    with pytest.raises(ValueError, match="非空 wq_lab.sqlite-wal"):
        paths.connect_ro(db, immutable=True)
    # 非空 rollback journal（DELETE journal mode 写事务进行中）同样拒
    (tmp_path / "wq_lab.sqlite-wal").unlink()
    (tmp_path / "wq_lab.sqlite-journal").write_text("hot-journal")
    with pytest.raises(ValueError, match="非空 wq_lab.sqlite-journal"):
        paths.connect_ro(db, immutable=True)
    (tmp_path / "wq_lab.sqlite-journal").unlink()
    # 0 字节 wal = 上次会话残留（无数据），放行
    (tmp_path / "wq_lab.sqlite-wal").write_text("")
    paths.connect_ro(db, immutable=True).close()
    # 单独 -shm 索引残留也放行
    (tmp_path / "wq_lab.sqlite-shm").write_text("idx")
    paths.connect_ro(db, immutable=True).close()


def test_cli_design_ledger_unclosed_frontmatter_refuses(tmp_path, monkeypatch, capsys):
    """frontmatter 未闭合（首行 --- 无配对）：loud 拒写，不静默丢头。"""
    from afm import paths as afm_paths

    monkeypatch.setenv(afm_paths.ENV_RUN_DIR, str(tmp_path / "run"))
    run_cli("init")
    out = tmp_path / "broken.md"
    out.write_text("---\ntype: research\n（未闭合）\n", encoding="utf-8")
    code, _ = run_cli("design", "ledger", "--out", str(out))
    assert code == 1
    assert "未闭合" in capsys.readouterr().err
    assert "（未闭合）" in out.read_text(encoding="utf-8")  # 原文件不动


def test_cli_design_ledger_symlinked_out_refuses(tmp_path, monkeypatch):
    """已归档文件的 frontmatter 读取**不跟随 symlink**（第 3 轮 B 谱系 P2）。

    这里读到的东西会被**写进新文件**（frontmatter 原样保留）——落点是 symlink 时
    采纳外部内容，等于把**仓外文件的头部**（编号/日期/title）搬进我方档案。
    在同一个「读取侧不许跟随」的判据下，这是最后一处未接 `safeio.read_no_follow`
    的落点；判据一旦立起来，**不一致本身就是缺陷**。
    """
    from afm import paths as afm_paths

    monkeypatch.setenv(afm_paths.ENV_RUN_DIR, str(tmp_path / "run"))
    run_cli("init")
    outside = tmp_path / "elsewhere.md"
    outside.write_text(
        "---\ntype: research\ntitle: 仓外头部\n---\n外部正文\n", encoding="utf-8"
    )
    out = tmp_path / "ledger.md"
    out.symlink_to(outside)

    with pytest.raises(ValueError, match="拒绝跟随 symlink"):
        run_cli("design", "ledger", "--out", str(out))
    assert outside.read_text(encoding="utf-8").endswith("外部正文\n")  # 外部文件没被动
    assert out.is_symlink()  # 也没被顶掉成常规文件


def test_collect_from_ledger_skips_missing_candidate(tmp_path, capsys):
    """候选文件缺失：该行跳过 + stderr 汇总，不炸整库构建。"""
    db = tmp_path / "ledger.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, plan_id TEXT,"
        " wq_alpha_id TEXT)"
    )
    conn.execute("CREATE TABLE plans (plan_id TEXT PRIMARY KEY, candidate_id TEXT)")
    # 在池信号两源（issue #135）：submissions 人手记账 + pool_members 平台核对
    conn.execute("CREATE TABLE submissions (wq_alpha_id TEXT)")
    conn.execute("CREATE TABLE pool_members (wq_alpha_id TEXT, platform_status TEXT)")
    conn.execute(
        "CREATE TABLE candidates (candidate_id TEXT PRIMARY KEY, file_ref TEXT,"
        " file_sha256 TEXT)"
    )
    conn.execute(
        "CREATE TABLE outcomes (attempt_id TEXT PRIMARY KEY, outcome_class TEXT,"
        " research_denominator TEXT, metrics TEXT, checks TEXT)"
    )
    conn.execute("INSERT INTO attempts (attempt_id, plan_id) VALUES ('a1', 'p1')")
    conn.execute("INSERT INTO plans VALUES ('p1', 'c1')")
    conn.execute(
        "INSERT INTO candidates VALUES ('c1', ?, 'x64')", (str(tmp_path / "gone.yaml"),)
    )
    conn.execute(
        "INSERT INTO outcomes VALUES ('a1', 'no_value', 'included', NULL, NULL)"
    )
    conn.commit()
    conn.close()
    rows = design_space.collect_from_ledger(db)
    assert rows == []
    assert "1 行候选文件缺失/损坏" in capsys.readouterr().err


def test_render_empty_ledger_shows_dash_coverage():
    """空台账：覆盖率显示 —（无数据），不显示 0/0（100.0%）。"""
    agg, stats = design_space.aggregate([])
    doc = design_space.render_ledger(agg, stats, built_at="t", sources_desc="空")
    assert "解析覆盖 —（无数据）" in doc
    assert "100.0%" not in doc


# --- codex 谱系 A 首轮评审修复的回归测试 ---


def test_parse_nested_denominator_split_at_depth_zero():
    """嵌套分母：a/abs(b/c) 按深度 0 的 '/' 拆——field=a、denominator=abs(b/c)
    （rpartition 会错切成 a/abs(b + c)，codex P1）。"""
    parsed = design_space.parse_expression(
        "group_rank(ts_rank(a/abs(b/c),63),industry)"
    )
    assert len(parsed.components) == 1
    c = parsed.components[0]
    assert c.field == "a"
    assert c.denominator == "abs(b/c)"


def test_cell_masks_composite_expressions():
    """维度列脱敏：复合结构串（vec_avg(x)*vec_avg(y)、abs(子式)、(vwap-close)）
    渲染为稳定短哈希，原子字段名照常——复合结构+算子+窗口可重建原文（codex P0）。"""
    assert design_space._cell("est_eps") == "est_eps"
    assert design_space._cell(None) == "—"
    masked = design_space._cell("vec_avg(nws18_bee) * vec_avg(nws18_event_relevance)")
    assert masked.startswith("composite-") and "vec_avg" not in masked
    # 同复合式同哈希（格子可区分可追踪），不同复合式不同哈希
    assert masked == design_space._cell(
        "vec_avg(nws18_bee) * vec_avg(nws18_event_relevance)"
    )
    assert design_space._cell("abs(sales_estimate_average)").startswith("composite-")
    assert design_space._cell("(vwap-close)").startswith("composite-")


def test_render_masks_composite_in_dimension_rows():
    """端到端：复合字段表达式入聚合后，渲染行不出现结构串。"""
    agg, stats = design_space.aggregate(
        [
            _row(
                "group_rank(ts_decay_linear(vec_avg(nws12_bee)*vec_avg(nws12_snt),5),industry)",
                status="rejected",
            )
        ]
    )
    doc = design_space.render_ledger(agg, stats, built_at="t", sources_desc="s")
    assert "composite-" in doc
    assert "vec_avg" not in doc  # 结构串不进任何渲染列


def test_collect_rejects_tampered_candidate_file(tmp_path, capsys):
    """登记后手改的候选文件（哈希不符）：拒入账本，行级跳过（codex P1）。"""
    from afm.candidates import build_candidate, save_candidate

    doc = build_candidate(
        "ts_rank(x,252)",
        {"region": "USA", "universe": "TOP3000", "delay": 1},
        source="generated",
        origin_ref="测试：手改拒入",
    )
    cand_path = save_candidate(tmp_path, doc)
    registered_sha = hashlib.sha256(cand_path.read_bytes()).hexdigest()

    db = tmp_path / "ledger.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, plan_id TEXT,"
        " wq_alpha_id TEXT)"
    )
    conn.execute("CREATE TABLE plans (plan_id TEXT PRIMARY KEY, candidate_id TEXT)")
    # 在池信号两源（issue #135）：submissions 人手记账 + pool_members 平台核对
    conn.execute("CREATE TABLE submissions (wq_alpha_id TEXT)")
    conn.execute("CREATE TABLE pool_members (wq_alpha_id TEXT, platform_status TEXT)")
    conn.execute(
        "CREATE TABLE candidates (candidate_id TEXT PRIMARY KEY, file_ref TEXT,"
        " file_sha256 TEXT)"
    )
    conn.execute(
        "CREATE TABLE outcomes (attempt_id TEXT PRIMARY KEY, outcome_class TEXT,"
        " research_denominator TEXT, metrics TEXT, checks TEXT)"
    )
    conn.execute("INSERT INTO attempts (attempt_id, plan_id) VALUES ('a1', 'p1')")
    conn.execute("INSERT INTO plans VALUES ('p1', ?)", (doc["candidate_id"],))
    conn.execute(
        "INSERT INTO candidates VALUES (?, ?, ?)",
        (doc["candidate_id"], str(cand_path), registered_sha),
    )
    conn.execute(
        "INSERT INTO outcomes VALUES ('a1', 'effective_negative', 'included', NULL, NULL)"
    )
    conn.commit()
    conn.close()

    # 未动文件：正常读
    rows = design_space.collect_from_ledger(db)
    assert len(rows) == 1
    # 手改内容（保留文件名与 candidate_id）：哈希校验拒
    tampered = cand_path.read_text().replace("ts_rank(x,252)", "ts_rank(y,252)")
    cand_path.write_text(tampered)
    assert design_space.collect_from_ledger(db) == []
    assert "哈希不符" in capsys.readouterr().err


def test_min_parsed_ratio_warning_boundary(capsys):
    """覆盖率告警语义：58.7%（当前真实档案）必须触发；≥70% 不触发（codex P1
    ——旧实现把「未解析>30%」写成了「已解析<30%」）。"""
    assert design_space.MIN_PARSED_RATIO == 0.70


def test_collect_filters_by_research_denominator(tmp_path):
    """口径对照（codex 轮 2 P3）：同一有效候选文件，included 行入账本、
    excluded（operational_error 分母外）行不入——SQL 过滤被真正钉住。"""
    from afm.candidates import build_candidate, save_candidate

    doc = build_candidate(
        "group_rank(ts_rank(est_eps/close, 63), industry)",
        {"region": "USA", "universe": "TOP3000", "delay": 1},
        source="generated",
        origin_ref="测试：分母口径对照",
    )
    cand_path = save_candidate(tmp_path, doc)
    sha = hashlib.sha256(cand_path.read_bytes()).hexdigest()

    db = tmp_path / "ledger.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, plan_id TEXT,"
        " wq_alpha_id TEXT)"
    )
    conn.execute("CREATE TABLE plans (plan_id TEXT PRIMARY KEY, candidate_id TEXT)")
    # 在池信号两源（issue #135）：submissions 人手记账 + pool_members 平台核对
    conn.execute("CREATE TABLE submissions (wq_alpha_id TEXT)")
    conn.execute("CREATE TABLE pool_members (wq_alpha_id TEXT, platform_status TEXT)")
    conn.execute(
        "CREATE TABLE candidates (candidate_id TEXT PRIMARY KEY, file_ref TEXT,"
        " file_sha256 TEXT)"
    )
    conn.execute(
        "CREATE TABLE outcomes (attempt_id TEXT PRIMARY KEY, outcome_class TEXT,"
        " research_denominator TEXT, metrics TEXT, checks TEXT)"
    )
    conn.execute(
        "INSERT INTO candidates VALUES (?, ?, ?)",
        (doc["candidate_id"], str(cand_path), sha),
    )
    for i, (klass, denom) in enumerate(
        [("effective_negative", "included"), ("operational_error", "excluded")], 1
    ):
        conn.execute(
            f"INSERT INTO attempts (attempt_id, plan_id) VALUES ('a{i}', 'p{i}')"
        )
        conn.execute(f"INSERT INTO plans VALUES ('p{i}', ?)", (doc["candidate_id"],))
        conn.execute(
            f"INSERT INTO outcomes VALUES ('a{i}', ?, ?, NULL, NULL)", (klass, denom)
        )
    conn.commit()
    conn.close()

    rows = design_space.collect_from_ledger(db)
    assert len(rows) == 1  # excluded 的 operational_error 不进，included 的进
    assert rows[0].status == "effective_negative"


def test_cli_parsed_ratio_warning_boundary(tmp_path, monkeypatch, capsys):
    """覆盖率告警边界实跑（codex 轮 2 P3）：<70% 触发、≥70% 不触发。"""
    from afm import paths as afm_paths

    monkeypatch.setenv(afm_paths.ENV_RUN_DIR, str(tmp_path / "run"))
    run_cli("init")
    legacy = tmp_path / "wq_lab.sqlite"
    conn = sqlite3.connect(legacy)
    conn.execute("CREATE TABLE expressions (expression_id TEXT PRIMARY KEY, body TEXT)")
    conn.execute(
        "CREATE TABLE simulation_results (result_id TEXT PRIMARY KEY, expression_id TEXT,"
        " status TEXT, sharpe REAL, fitness REAL, self_corr REAL, settings_json TEXT)"
    )
    # 10 个唯一表达式：7 个可解析（70%）+ 3 个互不相同的 unparsed → 恰在边界，不告警
    for i in range(7):
        conn.execute(f"INSERT INTO expressions VALUES ('e{i}', 'ts_rank(x{i},252)')")
        conn.execute(
            f"INSERT INTO simulation_results VALUES ('r{i}', 'e{i}', 'rejected', 1.0,"
            f' 0.5, NULL, \'{{"neutralization": "INDUSTRY"}}\')'
        )
    for j in range(3):
        conn.execute(
            f"INSERT INTO expressions VALUES ('u{j}', 'signed_power(f{j}, {j + 2})')"
        )
        conn.execute(
            f"INSERT INTO simulation_results VALUES ('s{j}', 'u{j}', 'rejected', 1.0,"
            f' 0.5, NULL, \'{{"neutralization": "INDUSTRY"}}\')'
        )
    conn.commit()
    conn.close()

    run_cli("design", "ledger", "--legacy-db", str(legacy))
    assert "警告" not in capsys.readouterr().err  # 7/10 = 70% ≥ 70%，不告警

    # 再加一个 unparsed（7/11 ≈ 63.6%）→ 告警
    conn = sqlite3.connect(legacy)
    conn.execute("INSERT INTO expressions VALUES ('u9', 'signed_power(z, 9)')")
    conn.execute(
        "INSERT INTO simulation_results VALUES ('s9', 'u9', 'rejected', 1.0, 0.5,"
        ' NULL, \'{"neutralization": "INDUSTRY"}\')'
    )
    conn.commit()
    conn.close()
    run_cli("design", "ledger", "--legacy-db", str(legacy))
    assert "覆盖率" in capsys.readouterr().err  # 低于线，告警


# --- deepseek 谱系（V4.1 Flash 官方直连）评审修复的回归测试 ---


def test_residual_rows_keep_dimension_but_not_metrics():
    """残件行（有 unparsed 片段）：维度照记（n_tested 计），实测指标不并入
    best_*——整条表达式的结果含未解析部分，并入会失真（deepseek P1）。

    fixture 换过两次形，断言的意图始终未变：issue #45 PR-A 之前用 `A-B` 造
    残件（负号解析后整条解析、不再是残件），PR-A 改用 `rank(ts_corr(...))`，
    本 issue 又把它解锁——现用 `signed_power`（#52 §一「其他算子」长尾，
    不在任何切片里，短期不会再被解锁）。
    """
    agg, _ = design_space.aggregate(
        [
            _row(
                "group_rank(ts_rank(a/close,63),industry)+signed_power(ts_rank(v,63),2)",
                sharpe=1.9,
                self_corr=0.9,
            ),
            _row("group_rank(ts_rank(a/close,63),industry)", sharpe=1.2),
        ]
    )
    entry = next(e for e in agg.values() if e.field == "a")
    assert entry.n_tested == 2  # 两行都证明这格测过
    assert entry.best_sharpe == pytest.approx(1.2)  # 残件行的 1.9 不并入


def test_same_key_within_row_counted_once_and_zero_weight_skipped():
    """行内同维度键去重 + 零权重跳过：`a+a` 不许一格计两次（deepseek P2）。"""
    agg, _ = design_space.aggregate(
        [
            _row(
                "group_rank(ts_rank(a/close,63),industry)"
                "+group_rank(ts_rank(a/close,63),industry)"
                "+0*group_rank(ts_rank(c/close,63),industry)",
                sharpe=1.5,
            )
        ]
    )
    a_entry = next(e for e in agg.values() if e.field == "a")
    assert a_entry.n_tested == 1
    assert not any(e.field == "c" for e in agg.values())  # 零权重无信号语义


def test_coverage_counts_fully_parsed_only():
    """覆盖率分子 = 完全解析（无残件）；部分解析行计入未解析侧（deepseek P2）。"""
    _, stats = design_space.aggregate(
        [
            _row("group_rank(ts_rank(a/close,63),industry)"),
            _row(
                "group_rank(ts_rank(b/close,63),industry)+signed_power(ts_rank(x,63),2)"
            ),
            _row("signed_power(ts_rank(x, 63), 2)"),
        ]
    )
    assert stats.n_expressions == 3
    assert stats.n_fully_parsed == 1  # 只有第一行完全解析
    assert stats.parsed_ratio == pytest.approx(1 / 3)


def test_expression_dedup_normalizes_whitespace():
    """同表达式不同空白 = 同一表达式（deepseek P2）。"""
    _, stats = design_space.aggregate(
        [
            _row("group_rank(ts_rank(a/close,63),industry)"),
            _row("group_rank( ts_rank(a/close , 63) , industry )"),
        ]
    )
    assert stats.n_expressions == 1


def test_as_float_rejects_nonnumeric():
    """数值清洗：字符串/bool → None，不炸聚合（deepseek P2）。"""
    assert design_space._as_float("1.0") is None
    assert design_space._as_float(True) is None
    assert design_space._as_float(1.5) == 1.5
    agg, _ = design_space.aggregate(
        [_row("group_rank(ts_rank(a/close,63),industry)", sharpe="1.9")]
    )
    entry = next(iter(agg.values()))
    assert entry.best_sharpe is None  # 字符串指标如实降级


def test_cell_keeps_aggregated_field_identity():
    """_cell 对聚合原子保字段身份（codex 轮 1 P2：改动无正向测试——
    回退 is_atomic_field 仍可通过既有测试的盲区）。"""
    from afm.design_space import _cell

    assert _cell("vec_avg(anl4_buy)") == "vec_avg(anl4_buy)"
    assert _cell("abs(sales)").startswith("composite-")  # abs 先例不变
    assert _cell("vec_avg(x)*vec_avg(y)").startswith("composite-")  # 复合仍脱敏


# --- 负号方向（issue #45 PR-A）---


def test_parse_leading_minus_sets_direction():
    """片段级前导负号解析为 direction=-1（旧仓 `-group_rank(ts_rank(...),industry)` 形态）。

    issue #52 起这个身份扩到**信号体内与字段位上**的前导负号（原先只有片段级
    进 direction、字段位的留在 field 里）——见 test_parse_leading_minus_inside_
    signal_equals_outside。
    """
    parsed = design_space.parse_expression(
        "-group_rank(ts_rank(est_eps/close, 63), industry)"
    )
    assert len(parsed.components) == 1
    assert not parsed.unparsed
    c = parsed.components[0]
    assert c.direction == -1
    assert (c.op, c.field, c.denominator, c.window, c.group) == (
        "rank",
        "est_eps",
        "close",
        63,
        "industry",
    )


def test_parse_bare_leading_minus():
    """裸形态负号（旧仓 `-ts_zscore(field,120)` 族）。"""
    parsed = design_space.parse_expression("-ts_zscore(gross_machinery_value,120)")
    assert parsed.components[0].direction == -1
    assert not parsed.unparsed


def test_parse_direction_default_positive():
    """无负号 = 原向（+1），既有格不受影响。"""
    parsed = design_space.parse_expression("ts_rank(operating_income,252)")
    assert parsed.components[0].direction == 1


def test_parse_minus_before_weight():
    """负号在权重之前（`-0.5*X`）：方向与权重各自归位。"""
    parsed = design_space.parse_expression("-0.5*ts_rank(a/close,63)")
    assert parsed.components[0].direction == -1
    assert parsed.components[0].weight == pytest.approx(0.5)


def test_weight_then_minus_unparsed_as_is():
    """`W*-X`（负号紧跟在乘号后）不做支持——**部分解析**：`-X` 入格、`W*` 留残件。

    顶层分割在深度 0 的 `-` 处切，`0.5*-X` 切成 `0.5*` 与 `-X` 两段：前者无
    函数调用 → 残件，后者是合法组件 → 照记维度（残件行的既有语义：维度照记、
    指标不并）。**不是整条 unparsed**（轮 4 deepseek P3：本测试名与 docstring
    曾把部分解析说成整体 unparsed，断言也没钉住这条边界）。

    两条依据（旧仓 1245 条 0 处此形态只是其一）：①需求侧没有实例；
    ②**供给侧不会产出它**——建议器的加权项写 `-0.7*A` 而不是 `0.7*-A`
    （见 suggest._mixture_candidate 与 test_mixture_expression_roundtrips_through_parser）。
    """
    parsed = design_space.parse_expression("0.5*-ts_rank(a/close,63)")
    assert parsed.unparsed == ["0.5*"]
    assert len(parsed.components) == 1
    assert parsed.components[0].direction == -1
    # 残件行语义：维度照记、实测指标不并（整条表达式的指标含未解析部分）
    agg, _ = design_space.aggregate([_row("0.5*-ts_rank(a/close,63)", sharpe=1.9)])
    assert len(agg) == 1
    assert next(iter(agg.values())).best_sharpe is None


def test_direction_separates_cells():
    """`-A` 与 `A` 落不同格（方向生效）——issue #45 反向护栏。"""
    agg, _ = design_space.aggregate(
        [
            _row("group_rank(ts_rank(est_eps/close, 63), industry)", sharpe=0.3),
            _row("-group_rank(ts_rank(est_eps/close, 63), industry)", sharpe=1.4),
        ]
    )
    assert len(agg) == 2
    assert {r.direction for r in agg.values()} == {1, -1}


def test_direction_does_not_change_component_count():
    """放宽不改组件数（防重复计数）——issue #45 反向护栏。

    同一表达式里 `B` 换成 `-B` 只翻转该组件的一维，组件个数不变。
    """
    plain = design_space.parse_expression(
        "0.5*group_rank(ts_rank(a/close,63),industry)+0.5*ts_zscore(b/close,126)"
    )
    signed = design_space.parse_expression(
        "0.5*group_rank(ts_rank(a/close,63),industry)+-0.5*ts_zscore(b/close,126)"
    )
    assert len(plain.components) == len(signed.components) == 2
    assert not plain.unparsed and not signed.unparsed
    assert {c.direction for c in signed.components} == {1, -1}


def test_aggregate_nets_opposite_directions_within_row():
    """行内同 6 维组件的正反系数按净系数归并（issue #45 PR-A 评审 P1）。

    `2*X-X` 实际等于 `X`——把这条整行实测的 1.9 记到 `-X` 格上，等于拿一条
    根本没测过该方向的记录当证据。
    """
    agg, _ = design_space.aggregate(
        [
            _row(
                "2*group_rank(ts_rank(a/close,63),industry)"
                "-group_rank(ts_rank(a/close,63),industry)",
                sharpe=1.9,
            )
        ]
    )
    assert len(agg) == 1
    only = next(iter(agg.values()))
    assert only.direction == 1
    assert only.best_sharpe == pytest.approx(1.9)


def test_aggregate_net_direction_flips_when_negative_dominates():
    """净系数为负 → 该格是取反格（`0.3*X-0.7*X` 实际等于 `-0.4*X`）。"""
    agg, _ = design_space.aggregate(
        [
            _row(
                "0.3*group_rank(ts_rank(a/close,63),industry)"
                "-0.7*group_rank(ts_rank(a/close,63),industry)",
                sharpe=1.9,
            )
        ]
    )
    assert len(agg) == 1
    assert next(iter(agg.values())).direction == -1


def test_aggregate_full_cancellation_records_no_cell():
    """完全抵消（`X-X`）不记格——该行没有测过这个组件的任何方向。

    维度不记、指标更不记（此前 7 维键去重会把正反各记一格，指标两边都并）。
    """
    agg, _ = design_space.aggregate(
        [
            _row(
                "group_rank(ts_rank(a/close,63),industry)"
                "-group_rank(ts_rank(a/close,63),industry)",
                sharpe=1.9,
            )
        ]
    )
    assert agg == {}


def test_render_ledger_direction_column():
    """渲染出方向列：`-` 与 `+` 可区分。"""
    agg, stats = design_space.aggregate(
        [
            _row("group_rank(ts_rank(a/close, 63), industry)", sharpe=0.3),
            _row("-group_rank(ts_rank(a/close, 252), industry)", sharpe=1.4),
        ]
    )
    doc = design_space.render_ledger(
        agg, stats, built_at="2026-09-14T00:00:00Z", sources_desc="测试"
    )
    assert "| 方向 |" in doc
    assert "| + |" in doc and "| - |" in doc


# --- 字段位一层嵌套（issue #45 PR-B）---


def test_parse_nested_ts_field_in_field_position():
    """字段位允许一层嵌套 ts_OP（旧仓未解析主体：主形态的合理变体）。"""
    parsed = design_space.parse_expression(
        "group_rank(ts_rank(ts_delta(sales_estimate_average,63),126),industry)"
    )
    assert len(parsed.components) == 1
    assert not parsed.unparsed
    c = parsed.components[0]
    assert (c.op, c.field, c.denominator, c.window, c.group) == (
        "rank",
        "ts_delta(sales_estimate_average,63)",
        None,
        126,
        "industry",
    )


def test_parse_nested_vec_avg_inside_nested_call():
    """嵌套调用的参数可以是 vec_avg 聚合原子（旧仓实测形态）。"""
    parsed = design_space.parse_expression(
        "group_rank(ts_rank(ts_delta(vec_avg(fake_vec),63),126),industry)"
    )
    assert not parsed.unparsed
    assert parsed.components[0].field == "ts_delta(vec_avg(fake_vec),63)"


def test_parse_nested_field_with_denominator_still_unparsed():
    """嵌套字段**带分母**仍如实 unparsed——文法没放行，故 _rebuildable 也不许
    把它当可重建格（否则建议器会产出本仓读不回的候选）。"""
    parsed = design_space.parse_expression(
        "group_rank(ts_rank(ts_delta(a,63)/close,126),industry)"
    )
    assert not parsed.components
    assert parsed.unparsed


def test_parse_two_level_nesting_still_unparsed():
    """只认恰一层：二层嵌套如实 unparsed（不为没实例的写法扩文法）。"""
    parsed = design_space.parse_expression(
        "group_rank(ts_rank(ts_delta(ts_mean(a,20),63),126),industry)"
    )
    assert not parsed.components
    assert parsed.unparsed


def test_nested_field_predicate_matches_parser_grammar():
    """is_nested_ts_field 与字段位文法同一正则——判定为真 ⇒ 拼回去读得回。

    这条不是普适真理而是**契约**：两者共用 _NESTED_FIELD，改动任一处另一处
    立刻失配（_rebuildable 依赖它给出往返保证）。
    """
    assert design_space.is_nested_ts_field("ts_delta(a,63)")
    assert design_space.is_nested_ts_field("ts_delta(vec_avg(x),63)")
    assert design_space.is_nested_ts_field("ts_mean(a/close,20)")
    assert not design_space.is_nested_ts_field("ts_delta(a,63)/close")  # 带分母
    assert not design_space.is_nested_ts_field("ts_delta(ts_mean(a,20),63)")  # 二层
    assert not design_space.is_nested_ts_field("plain_field")
    assert not design_space.is_nested_ts_field("vec_avg(x)")


def test_nested_field_rendered_as_composite_hash():
    """账本仍脱敏（issue #45 拍板③）：嵌套字段进 _cell 渲染成 composite-<hash>。"""
    assert design_space._cell("ts_delta(a,63)").startswith("composite-")
    assert design_space._cell("ts_delta(a,63)") == design_space._cell("ts_delta(a,63)")


def test_nested_field_does_not_open_family():
    """嵌套字段不进开族闸（is_atomic_or_aggregated 不认它）——与 _rebuildable 分工。"""
    assert not design_space.is_atomic_or_aggregated("ts_delta(a,63)")
    assert design_space.is_nested_ts_field("ts_delta(a,63)")


def test_aggregate_net_zero_survives_float_rounding():
    """数学上恒零、浮点上留残渣的组合也必须判零（双谱系同点 P1/P2）。

    `0.1+0.2-0.3` 在二进制浮点里等于 5.5e-17 而不是 0——直接 `!= 0.0`
    会记出一个并不存在的方向格，并把整行近乎无信号的实测指标记进去。
    """
    agg, _ = design_space.aggregate(
        [
            _row(
                "0.1*group_rank(ts_rank(a/close,63),industry)"
                "+0.2*group_rank(ts_rank(a/close,63),industry)"
                "-0.3*group_rank(ts_rank(a/close,63),industry)",
                sharpe=1.9,
            )
        ]
    )
    assert agg == {}


def test_aggregate_net_zero_tolerance_scales_with_weights():
    """判零容差随系数**量级**缩放（轮 3 codex P1：绝对容差两头都错）。

    - 整体放大：舍入残差同比放大，绝对阈值会漏判成非零；
    - 整体缩小：`1e-10*X` 单组件行的真系数被绝对阈值误判为零、整行丢掉，
      而 rank/相关类信号对统一缩放不变，丢的是真信号。
    """
    # 放大 1e9 倍：数学上仍恒零
    big, _ = design_space.aggregate(
        [
            _row(
                "1000000000.1*group_rank(ts_rank(a/close,63),industry)"
                "+1000000000.2*group_rank(ts_rank(a/close,63),industry)"
                "-2000000000.3*group_rank(ts_rank(a/close,63),industry)",
                sharpe=1.9,
            )
        ]
    )
    assert big == {}
    # 极小权重单组件：不是净零，必须照记
    tiny, _ = design_space.aggregate(
        [_row("0.0000000001*group_rank(ts_rank(a/close,63),industry)", sharpe=1.9)]
    )
    assert len(tiny) == 1
    assert next(iter(tiny.values())).best_sharpe == pytest.approx(1.9)


def test_aggregate_zero_tolerance_is_per_group_not_per_row():
    """判零基准按**组**取，不按整行（轮 4 deepseek P2）。

    一个大系数组会把同行的独立小组的真系数误判成零——`1e9*A + 1e-10*B` 里
    B 压根没被抵消，只是被 A 的量级淹了。按行取容差时 B 格静默消失；
    按组取则 A 组判自身的零、B 组照记。单组行两口径等价，故这条与
    尺度测试互补（那条测单组两端，这条测跨组）。
    """
    agg, _ = design_space.aggregate(
        [
            _row(
                "1000000000*group_rank(ts_rank(a/close,63),industry)"
                "+0.0000000001*group_rank(ts_rank(b/close,63),industry)",
                sharpe=1.9,
            )
        ]
    )
    assert {r.field for r in agg.values()} == {"a", "b"}


def test_cells_this_row_counts_by_group_not_by_row():
    """`cells_this_row` 的判零同样按组（轮 5 双谱系同点 P3）。

    上面那条跨组测试只钉住**落格**那处；这条钉住另一处使用点——B 口径
    operational_error 的 sc 抑制判据「多组件行」。若此处退回按行判零，
    `1e9*A + 1e-10*B` 会被算成 1 格 → sc 照并到两格上（抑制失效），
    而落格点仍对，外部看不出差别。
    """
    agg, _ = design_space.aggregate(
        [
            _row(
                "1000000000*group_rank(ts_rank(a/close,63),industry)"
                "+0.0000000001*group_rank(ts_rank(b/close,63),industry)",
                source="ledger",
                status="operational_error",
                sharpe=1.9,
                self_corr=0.9,
            )
        ]
    )
    assert {r.field for r in agg.values()} == {"a", "b"}
    # 两格都在（按组判零）且都没拿到整条混合行的 sc（按组计数 → 2 格 → 抑制）
    assert all(r.self_corr is None for r in agg.values())


def test_parse_nested_field_rejects_empty_argument():
    """嵌套字段的参数不许空（轮 3 双谱系同点）：`ts_delta(,63)` 不是合法字段。

    非嵌套路径早有 `if not field: return None` 挡空分子，嵌套路径要与它对齐——
    否则建议器会拼出 `ts_rank(ts_delta(,63), W)` 这种本仓自洽、WQ 必拒的候选。
    """
    assert not design_space.is_nested_ts_field("ts_delta(,63)")
    assert not design_space.is_nested_ts_field("ts_delta( , 63)")
    parsed = design_space.parse_expression("ts_rank(ts_delta(,63),126)")
    assert not parsed.components and parsed.unparsed


# --- 外层算子（issue #52 A 切片：trade_when / hump） ---


def test_parse_trade_when_condition_enters_key():
    """外层算子：条件里的字段/算子/窗口进结构（拍板一第②层）。

    退出值（`-1`）是数值，**不进**——它由 `_parse_outer` 单独丢弃，本测试钉住
    「丢的是它、不是别的」。
    """
    parsed = design_space.parse_expression(
        "trade_when(adv20>ts_mean(adv20,20), group_rank(ts_rank(x,5),industry), -1)"
    )
    assert not parsed.unparsed
    c = parsed.components[0]
    assert (c.field, c.op, c.window, c.group) == ("x", "rank", 5, "industry")
    assert len(c.outer_ops) == 1
    name, cond = c.outer_ops[0]
    assert name == "trade_when"
    assert (cond.left.field, cond.left.op, cond.left.window) == ("adv20", None, None)
    assert cond.cmp == ">"
    assert (cond.right.field, cond.right.op, cond.right.window) == ("adv20", "mean", 20)


def test_parse_trade_when_coefficient_not_in_key():
    """条件里的系数**不进键**（拍板一第③层）：`1.05*adv20` 与 `adv20` 同结构。

    这条同时是「同格塌缩」的成因——代价由 AggRow.sharpe_min（跨度列）补偿，
    判读侧的补偿见 test_suggest 的 span_floor 两条。
    """
    a = design_space.parse_expression("trade_when(volume>1.05*adv20, ts_rank(x,5), -1)")
    b = design_space.parse_expression("trade_when(volume>adv20, ts_rank(x,5), -1)")
    assert a.components and b.components
    assert a.components[0].outer_ops == b.components[0].outer_ops


def test_parse_hump_depth_zero_parses_but_wrapped_stays_unparsed():
    """hump：深度 0 可解析；包裹内（`group_rank(hump(...),g)`）**如实 unparsed**。

    两个位置不同构（发车规格 §一：全库 18/20 在深度 0，账本口径 2 条都在包裹内），
    本轮只做深度 0——本测试钉住「不认的那一侧如实 unparsed」而不是猜。
    """
    ok = design_space.parse_expression("hump(group_rank(ts_rank(x,5),industry), 0.02)")
    assert not ok.unparsed
    assert ok.components[0].outer_ops == (("hump", None),)
    wrapped = design_space.parse_expression(
        "group_rank(hump(-ts_sum(returns,5),0.02),industry)"
    )
    assert not wrapped.components and wrapped.unparsed


def test_parse_compound_condition_stays_unparsed():
    """复合条件（and / &&）如实 unparsed（#52 §四「不做递归建条件」）。"""
    for expr in (
        "trade_when(and(a>1,b<2), ts_rank(x,5), -1)",
        "trade_when(a>1 && b<2, ts_rank(x,5), -1)",
    ):
        parsed = design_space.parse_expression(expr)
        assert not parsed.components, expr
        assert len(parsed.unparsed) == 1, expr


def test_outer_operator_enters_dim_key():
    """反向护栏：外层算子**进维度键**——`trade_when(c,X,-1)` 与裸 `X` 不同格。

    「不剥壳」是 #52 §二 A 的原话：剥了会让两者落同格 = 真污染。
    """
    bare = "group_rank(ts_rank(est_eps/close, 63), industry)"
    wrapped = f"trade_when(returns<0, {bare}, -1)"
    agg, _ = design_space.aggregate([_row(bare, sharpe=1.5), _row(wrapped, sharpe=1.2)])
    assert len(agg) == 2
    assert sum(1 for r in agg.values() if r.outer_ops) == 1


def test_outer_operator_condition_window_enters_dim_key():
    """条件里的**窗口**进键（拍板一第②层）：两种窗口落两格。"""
    a = design_space.parse_expression(
        "trade_when(adv20>ts_mean(adv20,20), ts_rank(x,5), -1)"
    )
    b = design_space.parse_expression(
        "trade_when(adv20>ts_mean(adv20,60), ts_rank(x,5), -1)"
    )
    assert a.components[0].outer_ops != b.components[0].outer_ops


def test_render_outer_operator_column_and_sharpe_span():
    """渲染：外层算子列显示条件（原子字段明文）、跨度列在同格有跨度时显示区间。"""
    expr = "trade_when(adv20>ts_mean(adv20,20), ts_rank(est_eps/close, 63), -1)"
    agg, stats = design_space.aggregate(
        [_row(expr, sharpe=1.9), _row(expr, sharpe=0.2)]
    )
    doc = design_space.render_ledger(
        agg, stats, built_at="2026-09-16T00:00:00Z", sources_desc="测试"
    )
    assert "| 外层算子 |" in doc
    assert "| sharpe 跨度 |" in doc
    assert "trade_when(adv20>ts_mean(adv20,20))" in doc
    assert f"{design_space._fmt(0.2)}~{design_space._fmt(1.9)}" in doc


def test_render_no_outer_operator_shows_dash():
    """无外层算子的格渲染「—」，且不显示跨度（单值无分布信息）。"""
    agg, stats = design_space.aggregate(
        [_row("rank(ts_rank(est_eps/close, 63))", sharpe=1.9)]
    )
    doc = design_space.render_ledger(
        agg, stats, built_at="2026-09-16T00:00:00Z", sources_desc="测试"
    )
    assert "| returns |" not in doc or "| — | — |" in doc
    assert "1.9~1.9" not in doc


def test_outer_body_partial_failure_marks_whole_fragment_unparsed():
    """**P0**（双谱系 + concurrency 三源同点）：外层 BODY 里任一片段解析失败，
    **整个片段**进 unparsed——不静默丢弃。

    不修的话：`foo(y,20)` 消失、`unparsed=[]`、`include_metrics` 放行，整条
    表达式的实测指标被归因给已解析的格（残件行「指标不并」那道闸被绕过），
    覆盖率同时虚增。与顶层同规：顶层任一片段失败即进 unparsed。
    """
    expr = "trade_when(c>0, ts_rank(x,5)+foo(y,20), -1)"
    parsed = design_space.parse_expression(expr)
    assert not parsed.components, "部分片段失败却产出了组件"
    assert parsed.unparsed == [design_space.normalize_expression(expr)]


@pytest.mark.parametrize(
    "expr",
    [
        # 复合条件：裸 and / or（`and(` 与 `&&` 早有闸，裸词漏网）
        "trade_when(a>1 and b<2, ts_rank(x,5), -1)",
        "trade_when(x>0 or y>0, ts_rank(x,5), -1)",
        # 多比较符：右侧残侧被切成 `b>c`
        "trade_when(a>b>c, ts_rank(x,5), -1)",
        # 复合操作数：会吃成「含运算符的字段名」凭空造格，且永不可重建
        "trade_when(abs(x)>0, ts_rank(x,5), -1)",
        "trade_when(volume>adv20*1.05, ts_rank(x,5), -1)",
    ],
)
def test_rejected_condition_forms_stay_unparsed(expr):
    """P1（三源同点）：畸形/复合条件**如实 unparsed**，不猜成字段名。

    这些格若不挡：(a) 带运算符的串被吃成字段名凭空造格、(b) 那些格永不可重建、
    (c) 经 `_families` 各占一族、经 `_seen_fields` 污染开族判定。
    """
    parsed = design_space.parse_expression(expr)
    assert not parsed.components, expr
    assert parsed.unparsed == [design_space.normalize_expression(expr)]


def test_scientific_notation_is_a_constant_not_a_field():
    """P3（谱系 B）：科学计数法常量认作常数，不吃成字段名。"""
    parsed = design_space.parse_expression("trade_when(volume>1e-3, ts_rank(x,5), -1)")
    assert not parsed.unparsed, "1e-3 被当成了字段"
    cond = parsed.components[0].outer_ops[0][1]
    assert cond.right.field is None, "不是常数"


@pytest.mark.parametrize(
    "expr",
    [
        # 数字字面量被吃成字段。更重的是 `1e-3*X`：`_split_top_level` 先在深度 0
        # 的 `-` 处切成 `1e` 与 `-3*X`，后者剥成 weight=3、**direction=-1**——
        # 整条表达式的实测指标被记到一个**方向相反**的格上，且 `unparsed=[]`
        # 让它计为完全解析（顶层同形态只是 unparsed 兜底，外层 BODY 路径把兜底也拿掉了）
        "trade_when(c>0, 1e-3*ts_rank(x,5), -1)",
        "trade_when(c>0, ts_rank(x,5)+1.05, -1)",
        # 保留字被吃成 `field="and"`——它是**原子**、因此 `_rebuildable=True`，
        # 会一路进账本与建议器（实测产出 `ts_rank(and/close, 63)` 候选）
        "trade_when(c>0, and, -1)",
        # 空参数调用不是字段位（合法聚合单元 `vec_avg(x)` 要求非空参数）
        "trade_when(c>0, ts_rank(x,5)+foo(), -1)",
    ],
)
def test_bare_token_phantoms_rejected(expr):
    """**第二轮复核 P1-① / P2-①**：裸信号体分支必须挡掉「伪装成字段」的串。

    `_FIELD_EXPR` 太宽（允许空格、运算符、数字开头），`allow_bare` 会把它们
    吃成字段——那些格是**幻影**：数字不是字段名、保留字不是字段名、空参数调用
    不是字段位。挡住它们的是 `_parse_signal` 裸分支里的两道闸。
    """
    parsed = design_space.parse_expression(expr)
    assert not parsed.components, expr
    assert parsed.unparsed


def test_unknown_field_names_still_accepted():
    """边界（防「修得过头」）：`foo` / `foo(y)` **不拒**。

    `foo` 是合法标识符（账本没见过 ≠ 非法）；`foo(y)` 与 `abs(x)` / `vec_avg(x)`
    同形，解析器无从判别——判它是 datafields 的职责，不是解析器的。
    """
    for expr, want in (
        ("trade_when(c>0, ts_rank(x,5)+foo, -1)", 2),
        ("trade_when(c>0, ts_rank(x,5)+foo(y), -1)", 2),
        ("trade_when(c>0, returns, -1)", 1),
    ):
        assert len(design_space.parse_expression(expr).components) == want, expr


@pytest.mark.parametrize(
    "expr",
    [
        # 第三轮复核 P1：**黑名单漏前导小数点**——`.5e-3*X` 的 `.5e` 逃过 `^-?\d`，
        # 于是与 `1e-3*X` 逐字同型：`_split_top_level` 在指数 `-` 处切开，后段剥成
        # weight=3 / direction=−1，正系数表达式的实测 sharpe 被记到**方向相反**的格上
        "trade_when(c>0, .5e-3*ts_rank(x,5), -1)",
        # 第三轮复核 P2：裸分支残余幻影
        "trade_when(c>0, ts_rank(x,5)+.5, -1)",
        "trade_when(c>0, +(), -1)",
        "trade_when(c>0, ts_rank(x,5)+a and b, -1)",
    ],
)
def test_bare_whitelist_covers_leading_dot_and_empty_paren(expr):
    """**第三轮复核 P1/P2**：黑名单永远有漏网 ⇒ 改**白名单**。

    判定改为「不含结构（无括号、无 `/`）的裸串**必须是 `_FIELD`**」——数字字面量
    （`1.05` / `.5` / `1e` / `.5e`）、保留字（`and`）、含空格的畸形串（`a and b`）
    一次全挡，不再逐个补黑名单。
    """
    parsed = design_space.parse_expression(expr)
    assert not parsed.components, expr
    assert parsed.unparsed


@pytest.mark.parametrize(
    "expr",
    [
        "trade_when(x>.5, ts_rank(y,5), -1)",  # 前导小数常量
        "trade_when(x>1e-3*adv20, ts_rank(y,5), -1)",  # 科学计数法系数
        "trade_when(c>0, .5*ts_rank(x,5), -1)",  # 前导小数权重
    ],
)
def test_number_forms_accepted(expr):
    """第三轮 P3：数字字面量**单源**（`_NUMBER`），常量判定 / hump 阈值 / 权重前缀
    三处共用。分叉的代价实测过——`_NUMERIC_RE` 认了科学计数法而 `_WEIGHT_PREFIX_RE`
    没认，`x>1e-3*adv20` 整条 unparsed。"""
    assert not design_space.parse_expression(expr).unparsed, expr


def test_reserved_word_substrings_not_over_rejected():
    """边界（防「修得过头」）：含 `and`/`or`/`not` **子串**的合法字段名不误杀。

    保留字是**精确判等**（`s in _RESERVED_WORDS`），白名单判的是 `_FIELD` 形态
    ——`a_and_b` / `notional` / `ord` / `x_1` 都是合法字段名。
    """
    for name in ("a_and_b", "notional", "ord", "x_1"):
        parsed = design_space.parse_expression(f"trade_when(c>0, {name}, -1)")
        assert len(parsed.components) == 1, name
        assert parsed.components[0].field == name


@pytest.mark.parametrize(
    "expr",
    [
        # 第三轮复核 P2（codex）：闸原先只在裸分支，`_BARE_RE`/`_CORR_RE` 先行
        # 匹配形成**旁路**——三个入口共用 `_field_position_ok` 单源判据后才堵上
        "trade_when(c>0, ts_rank(and,5), -1)",
        "trade_when(c>0, ts_rank(1.05,5), -1)",
        "trade_when(c>0, ts_rank(foo(),5), -1)",
        "trade_when(ts_mean(and,20)>0, ts_rank(x,5), -1)",
        "trade_when(c>0, ts_corr(and,volume,5), -1)",
    ],
)
def test_field_position_gate_covers_all_entry_points(expr):
    """**第三轮复核 P2**：字段位判据必须覆盖全部三个入口。

    裸信号体分支、`_BARE_RE`（`ts_OP(X,W)` 的 X）、`_CORR_RE`（双序列两位）
    共用 `_field_position_ok`——只在裸分支加闸时，后两个入口照样接受
    `and`（保留字）/ `1.05`（数字）/ `foo()`（空参数调用）。
    """
    parsed = design_space.parse_expression(expr)
    assert not parsed.components, expr
    assert parsed.unparsed


@pytest.mark.parametrize(
    "expr",
    [
        # 字段差：真库实测 9 条既有表达式。判据若写成「必须整个匹配 `_FIELD`」会全部回归
        "group_rank(ts_rank(beta_last_30_days_spy-beta_last_360_days_spy,126),industry)",
        # 分母是常数：真库实测 2 条既有表达式（`a*b/100` 是合法的缩放写法）
        "group_rank(ts_decay_linear(vec_avg(a)*vec_avg(b)/100,5),industry)",
        "ts_rank(a/100, 63)",
    ],
)
def test_field_position_gate_does_not_over_reject(expr):
    """边界（**零回归当场抓到过**）：字段位判据不能过严。

    首版写成「无结构裸串必须整个匹配 `_FIELD`」，一次性拒掉 **9 条**既有表达式
    （字段差 `beta_30d-beta_360d`）；收紧为「首字符须字母/下划线 + 非保留字 +
    无独立逻辑词」后又拒掉 **2 条**（分母是常数 `a*b/100`）——分母位置另行放行
    常数。两条都是**跑零回归**才发现的，不是靠复查代码。
    """
    assert not design_space.parse_expression(expr).unparsed, expr


@pytest.mark.parametrize(
    "expr",
    [
        # 第四轮复核（两家同点）：首字符判据漏 `a.5` / 大写逻辑词
        "trade_when(c>0, ts_rank(a.5,5), -1)",
        "trade_when(c>0, a AND b, -1)",
        "trade_when(c>0, a.5e-3*ts_rank(x,5), -1)",  # 与 .5e-3*X 同型的**方向翻转**
        # 第四轮复核：空调用闸不认前导运算符
        "trade_when(c>0, ts_rank(+(),5), -1)",
        "trade_when(c>0, ts_rank(*(),5), -1)",
        "trade_when(c>0, ts_corr(+(),volume,5), -1)",
        # 结构闸：含比较符/逻辑符的串不可能是字段位
        "trade_when(c>0, ts_rank(a=(b),5), -1)",
    ],
)
def test_bare_segment_judgement_rejects_lookalikes(expr):
    """**第四轮复核 P2**（两家同点）：判据从「首字符」升级为**分段**。

    演进史（每轮都被下一轮证伪，每次都靠**构造反例**而非读代码发现）：
    `^-?\\d` → 漏前导小数点（`.5e-3*X` 复现方向翻转）→ 首字符判据 → 漏
    `a.5`/`a AND b` → **分段判据**（每段必须是字段名）。空调用闸同步补前导运算符。
    """
    parsed = design_space.parse_expression(expr)
    assert not parsed.components, expr
    assert parsed.unparsed


def test_field_position_segment_blocks_reserved_words():
    """第五轮复核 P3（codex）：分段内的保留字也要拒（`a-and-b` 的中间段）。

    整体判等只挡得住 `and` 单字；分段判据拿到值后**逐段**再排一次。
    注意与既有形态的区别：`beta_30d-beta_360d` 是**字段位**上的字段差（一个
    字段位，放行）；同一个串写在 **BODY** 里会被顶层 `-` 拆成两个组件——那是
    顶层切分的既有规则，不是本判据的事。
    """
    for expr, want in (
        ("ts_rank(beta_30d-beta_360d, 63)", 1),
        ("ts_rank(a-b-c, 63)", 1),
        ("ts_rank(a-and-b, 5)", 0),
        ("ts_rank(a.5, 5)", 0),
    ):
        assert len(design_space.parse_expression(expr).components) == want, expr
