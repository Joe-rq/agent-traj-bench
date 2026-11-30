"""排序建议测试（issue #14 完成标准 4）：三路线生成 + 护栏 + 判读 + 排序 + 渲染 + CLI。

fixture 直接构造 AggRow（规则面测试；表达式形态解析已在 test_design_space 覆盖），
字段名全为假名；对候选表达式的断言用结构断言（组件/窗口/权重），不把完整
新设计表达式逐字写死进测试——草案是私有设计产出（candidates YAML 同红线）。
"""

import dataclasses

import pytest
from conftest import run_cli

from afm import datafields, design_space, suggest


def _row(
    field,
    denom,
    op,
    window,
    group="industry",
    neut="INDUSTRY",
    *,
    direction=1,
    second=None,
    sharpe=None,
    fitness=None,
    sc=None,
    annotation="tested",
    outer=(),
    sharpe_min=None,
):
    return design_space.AggRow(
        field=field,
        denominator=denom,
        op=op,
        window=window,
        group=group,
        neutralization=neut,
        direction=direction,
        n_tested=1,
        best_sharpe=sharpe,
        best_fitness=fitness,
        self_corr=sc,
        annotation=annotation,
        second_field=second,
        outer_ops=outer,
        sharpe_min=sharpe if sharpe_min is None else sharpe_min,
        sources={"ledger"},
    )


def _agg(*rows):
    # 键含 direction（issue #45 PR-A）、second_field（issue #52 B-2）与 outer_ops
    # （#52 A 切片）：否则只差这一维的两行会互相覆盖，测试悄悄只剩一行——生产侧
    # aggregate 保留两格，测试侧提前丢一格，「两族/两格并存」类断言就成了空转。
    # 顺序与 design_space._dim_key 同（second_field / outer_ops 属维度前缀，
    # 排在头部维度之后）。
    return {
        (
            r.field,
            r.denominator,
            r.op,
            r.window,
            r.group,
            r.second_field,
            r.outer_ops,
            r.neutralization,
            r.direction,
        ): r
        for r in rows
    }


# --- 路线 window：强源 × 未测窗口 ---


def test_window_route_generates_untested_window():
    """强族（close 分母 ts_rank、族 best≥1.25）的未测窗口成候选，只动窗口一维。"""
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9, fitness=1.3, sc=0.5),
        _row(
            "fake_main",
            "close",
            "rank",
            252,
            sharpe=2.5,
            fitness=2.0,
            annotation="forbidden",
        ),
    )
    result = suggest.suggest(agg)
    windows = [s for s in result.top if s.kind == "window"]
    assert len(windows) == 1
    w = windows[0]
    assert "ts_rank(fake_main/close, 126)" in w.expression
    assert "group_rank(" in w.expression
    assert w.sharpe_est == (pytest.approx(1.75), pytest.approx(2.5))  # 2.5×[0.7,1.0]
    # SELF_CORR 族内最近窗借代（|126-63|=63）→ 值 0.5 照显示，判读 unknown（#134）
    assert w.self_corr_est[0] == pytest.approx(0.5)
    assert "族内最近窗实测借代" in w.self_corr_est[1]
    # 方向警示（#108 拍板 / #127，codex 轮一 P1 收窄为「往往」）：借代值是提交
    # 时点读数，比对池更大且候选会与该锚额外比对。不断「借代」二字就够——
    # 断方向那半句 + 不确定性标注，否则文案被改回平铺形态（本 issue 要修的病）
    # 或把近似写成必然，测试照样绿。
    # 四个语义点逐个钉住（codex 轮二 P2：整句断点删掉「与该锚额外比对」这半句
    # 仍能过——条件句恰恰是方向推理的全部依据，丢了它就只剩无据的方向断言）：
    # 池只增 · 候选与该锚额外比对 · 方向往往是高 · 不保证。
    assert "比对集只增不减" in w.self_corr_est[1]
    assert "同族候选提交后会与该锚额外比对" in w.self_corr_est[1]
    assert "往往更高" in w.self_corr_est[1]
    assert "不保证，以平台值为准" in w.self_corr_est[1]
    # 信息增益如实化（#127）：SELF_CORR 平台只在提交后计算——不能承诺
    # 「无论过不过线都有实测值进曲线」。
    assert "平台只在提交后才有值" in w.info_gain
    assert "不得读成低相关" in w.info_gain
    # 旧承诺不得以「新警示 + 旧句并存」形态回归（codex 轮一 P2）：只断新句的话，
    # 有人把「无论过不过线…」补回去、新警示留着，测试照样绿。
    assert "无论过不过线" not in w.info_gain


def test_window_all_windows_tested_no_candidate():
    """族窗口 63/126/252 测尽 → window 路线空 + 注记（不静默）。"""
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9),
        _row("fake_main", "close", "rank", 126, sharpe=1.8),
        _row("fake_main", "close", "rank", 252, sharpe=2.5),
    )
    result = suggest.suggest(agg)
    assert not [s for s in result.top if s.kind == "window"]
    assert any("window 路线无候选" in n for n in result.notes)


def test_window_self_corr_fail_goes_to_rejected():
    """族内锚 SELF_CORR 已过线 → **风险过滤**：不进 top、进未推荐节（透明）。

    #134 轮 3 拆开（A-P1）：判读归判读、保守归保守——借代值**不改判读**
    （非实测 ⇒ `unknown`，两个方向都不许），「锚都已过线」这条悲观信号由
    `_self_corr_risk` 记成风险、交路由处置。**参考值必须一起渲染**，否则读的人
    只看到被拦、看不到凭什么（轮 3 A-P2 抓到我先前 docstring 里那句「带参考值」
    是假话——那时未推荐节确实只渲染标题）。
    """
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9, sc=0.75),
        _row("fake_main", "close", "rank", 252, sharpe=2.5, annotation="forbidden"),
    )
    result = suggest.suggest(agg)
    assert not [s for s in result.top if s.kind == "window"]
    rejected = [s for s in result.rejected if s.kind == "window"]
    assert len(rejected) == 1
    # 判读诚实：**SELF_CORR 那条线**是非实测 ⇒ unknown（整体 verdict 因另两线
    # pass + 缺一线而封顶 near——那是组合语义，不是把估值判成了 near）
    assert rejected[0].line_verdicts["self_corr"] == "unknown"
    assert rejected[0].risk_flags  # 拦它的是策略，不是判读
    assert "0.7500" in rejected[0].fail_reason  # 参考值与理由一起可见


def test_window_curve_borrow_explicitly_annotated():
    """族内无 SELF_CORR 实测 → 曲线推演且文案显式标注（结构假设不冒充实测）。

    126 窗曲线推演 ≈ 0.8220 ≥ 0.7 → **风险过滤**进未推荐节（判读仍是 `unknown`：
    曲线是别的族的实测点连线，两个方向都不许；理由与代价见 `_self_corr_verdict`
    的 docstring，改它之前先读那段）。借代/推演文案仍须可见。
    """
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9),
        _row("fake_main", "close", "rank", 252, sharpe=2.5),
    )
    result = suggest.suggest(agg)
    windows = [s for s in result.rejected if s.kind == "window"]
    assert len(windows) == 1
    assert "借用" in windows[0].self_corr_est[1]
    assert windows[0].self_corr_est[0] == pytest.approx(0.8220, abs=1e-3)
    # 同上：钉的是**线**，不是组合判读（整体因缺一线封顶 near）
    assert windows[0].line_verdicts["self_corr"] == "unknown"
    assert "非本候选实测" in windows[0].self_corr_est[1]
    # ⭐ 标签必须落到**未推荐节读者看得见的地方**（轮 2 两条谱系重合）：该节的渲染
    # 只取 `fail_reason`——只写 docstring 等于没写。且**参考值要一起出**（轮 3 A-P2）。
    assert "风险过滤" in windows[0].fail_reason
    assert "0.8220" in windows[0].fail_reason
    # 曲线借代 ≠ 族内实测借代：方向警示只挂在后者（前者的值本就来自模型外推，
    # 「比对集只增不减」那套推理不适用）。反证：一旦有人把警示文案提到
    # 公共路径，这条会红。
    assert "比对集只增不减" not in windows[0].self_corr_est[1]
    # 但「提交后才有 SELF_CORR」是 window 路线的**统一**兑现条件，与 self_corr_est
    # 走哪条借代路径无关——曲线借代路径同样要带（否则读者会问「既然不是实测值，
    # 为何提 PENDING」）。正向钉住，防「曲线路径不需要这半句」式误删。
    assert "平台只在提交后才有值" in windows[0].info_gain


def test_borrowed_self_corr_cannot_produce_pass():
    """借代值再低也不得给出乐观档（#134）——值仍作参考值显示，判读为 unknown。

    实证：pension/close 63→126 窗「借 0.5042」→ 实测 0.9373 FAIL（差 0.43）；
    G27 那一发的 `pass` 就是这么发出去的，烧掉一发预算。**反证**：把判读改回
    `_self_corr_status(sc[0])`，本条立刻红（见 PR 记录）。
    """
    agg = _agg(
        _row(
            "fake_main", "close", "rank", 63, sharpe=1.9, sc=0.5, annotation="forbidden"
        ),
        _row("fake_main", "close", "rank", 252, sharpe=2.5, fitness=2.0),
    )
    result = suggest.suggest(agg)
    windows = [s for s in result.top if s.kind == "window"]
    assert len(windows) == 1, "fixture 没活——window 候选不在场，以下断言会空转"
    w = windows[0]
    assert w.self_corr_est[0] == pytest.approx(0.5)  # 参考值照旧显示
    assert w.line_verdicts["self_corr"] == "unknown"  # 但不定档
    assert w.verdict == "near"  # 缺线封顶——不得宣称 pass
    assert "非本候选实测" in w.self_corr_est[1]
    # 渲染层同步（不反解析，但那一行的结论必须与结构化判读一致）
    assert w.verdict_lines[1].endswith("→ unknown")


def test_self_corr_verdict_is_provenance_gated():
    """来处是判读的输入（#134）：**只有实测**能定档；非实测一律 `unknown`。

    非实测值两个方向都不许（借代与推演都不是对本候选的测量）——保守不推荐由
    `_self_corr_risk` 单独承担（见下一条测试），判读栏保持诚实。
    本仓今日无任何生产路径产出 `measured`（候选按构造未测），此函数是契约本身。
    """
    measured = suggest.SELF_CORR_MEASURED
    assert suggest._self_corr_verdict(0.60, measured) == "pass"
    assert suggest._self_corr_verdict(0.68, measured) == "near"  # 悬区下界（含）
    assert suggest._self_corr_verdict(0.70, measured) == "fail"  # 平台线（含）
    for prov in (suggest.SELF_CORR_BORROWED, suggest.SELF_CORR_EXTRAPOLATED):
        for v in (0.10, 0.69, 0.70, 0.71, 0.99):
            assert suggest._self_corr_verdict(v, prov) == "unknown"


def test_self_corr_risk_is_policy_not_verdict():
    """风险过滤是**策略**（拦不拦），不是结论（过没过）——两者分开（#134 轮 3 A-P1）。

    过线才拦；`measured` 恒不拦（有实测就该让判读说话）；理由里必须带参考值，
    否则未推荐节只显示「被拦」、不显示「凭什么」。
    """
    measured = suggest.SELF_CORR_MEASURED
    assert suggest._self_corr_risk(0.99, measured) is None
    for prov in (suggest.SELF_CORR_BORROWED, suggest.SELF_CORR_EXTRAPOLATED):
        assert suggest._self_corr_risk(0.69, prov) is None  # 未过线不拦
        risk = suggest._self_corr_risk(0.9637, prov)
        assert risk is not None and "风险过滤" in risk
        assert "0.9637" in risk and "非本候选实测" in risk


def test_window_weak_family_skipped():
    """族 best < 1.25 非强源——不生成窗口候选（强形态判定有牙齿）。"""
    agg = _agg(_row("fake_weak", "close", "rank", 63, sharpe=0.9))
    result = suggest.suggest(agg)
    assert not [s for s in result.top if s.kind == "window"]


def test_window_non_close_family_skipped():
    """非 close 分母族不进窗口路线（唯一强形态 = close 分母 yield）。"""
    agg = _agg(
        _row("fake_main", "assets", "rank", 63, sharpe=2.0),
        _row("fake_main", "assets", "rank", 252, sharpe=2.0),
    )
    result = suggest.suggest(agg)
    assert not [s for s in result.top if s.kind == "window"]


def _neg_mixture_pair(**main_extra):
    """一对**同向取反**格（主体 + 合格正交源）——direction 相关测试共用。

    三条测试的 fixture 原先逐字重复（轮 6 simplify 评审指出），改一处要动三处。
    """
    return _agg(
        _row(
            "fake_main",
            "close",
            "rank",
            63,
            direction=-1,
            sharpe=1.9,
            sc=0.75,
            **main_extra,
        ),
        _row(
            "fake_ortho",
            "fake_avg",
            "zscore",
            126,
            group="subindustry",
            direction=-1,
            sharpe=1.6,
        ),
    )


# --- 路线 mixture：主体 + 正交源 + 压线配比 ---


def test_mixture_weight_scan_replicates_g13_ratio():
    """ρ_ac=0.75 的主体：扫描取最大可行主体权重 = 0.70（G13 配比复现）。"""
    agg = _agg(
        _row(
            "fake_main",
            "close",
            "rank",
            63,
            sharpe=1.9,
            sc=0.75,
            annotation="falsified",
        ),
        _row("fake_ortho", "fake_avg", "zscore", 126, group="subindustry", sharpe=1.6),
    )
    result = suggest.suggest(agg)
    mixes = [s for s in result.top if s.kind == "mixture"]
    assert len(mixes) == 1
    m = mixes[0]
    assert "0.7*group_rank(ts_rank(fake_main/close, 63), industry)" in m.expression
    assert (
        "0.3*group_rank(ts_zscore(fake_ortho/fake_avg, 126), subindustry)"
        in m.expression
    )
    # 推演 SELF_CORR = mix_correlation(0.70, 0.75) ≈ 0.6962：**值仍显示**（参考值），
    # 但来处是推演 ⇒ 自相关线判 unknown（#134），整体因缺线封顶 near。
    assert m.self_corr_est[0] == pytest.approx(0.6962, abs=1e-3)
    assert m.line_verdicts["self_corr"] == "unknown"
    assert m.verdict == "near"
    # sharpe：下界线性加权（含正交项，hypothesis-006 口径）0.7×1.9+0.3×1.6；上界 1.2×max
    assert m.sharpe_est == (pytest.approx(1.81), pytest.approx(2.28))
    # 假设草案显式要求设计者复核正交性（无字段元数据可判——留给人）
    assert "复核" in m.hypothesis


def test_mixture_propagates_direction_into_expression():
    """取反格当主体/正交源时，产出的表达式必须带前导负号（issue #45 PR-A）。

    池子按 _rebuildable 收格、不看方向：漏传 direction 会把取反格的实测强度
     写成一个正号表达式——正是本 issue 要防的「反向信号污染正向格」。
    """
    agg = _neg_mixture_pair(annotation="falsified")
    result = suggest.suggest(agg)
    mixes = [s for s in result.top if s.kind == "mixture"]
    assert len(mixes) == 1
    m = mixes[0]
    # 解析回来验方向（不靠子串：加权项写作 `-0.7*A`，子串形态随权重而变）
    parsed = design_space.parse_expression(m.expression)
    assert [c.direction for c in parsed.components] == [-1, -1]
    assert not parsed.unparsed
    # 标题也要能分辨正反（同字段对两个候选不许逐字相同）；带分母时负号加括号
    assert "-(fake_main/close)" in m.title


def test_mixture_expression_roundtrips_through_parser():
    """建议产出必须能被本仓解析器读回（issue #45 PR-A 评审 P1）。

    `0.7*-A` 是本仓分割器读不回的写法（顶层在深度 0 的 `-` 处切，`0.7*` 成残件），
    候选回流账本时整行指标会被残件护栏丢弃。断言往返：组件数/权重/方向全保真。
    """
    agg = _neg_mixture_pair()
    mixes = [s for s in suggest.suggest(agg).top if s.kind == "mixture"]
    assert len(mixes) == 1
    parsed = design_space.parse_expression(mixes[0].expression)
    assert not parsed.unparsed, f"建议产出读不回：{mixes[0].expression}"
    assert len(parsed.components) == 2
    assert [c.direction for c in parsed.components] == [-1, -1]
    assert [c.weight for c in parsed.components] == [
        pytest.approx(0.7),
        pytest.approx(0.3),
    ]


def test_window_title_carries_direction():
    """同族正反两版窗口候选的标题必须可分辨（rejected 节只显示标题）。"""
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9, sc=0.5),
        _row("fake_main", "close", "rank", 63, direction=-1, sharpe=1.8, sc=0.4),
    )
    windows = [s for s in suggest.suggest(agg).top if s.kind == "window"]
    titles = {w.title for w in windows}
    assert any(t.startswith("-(fake_main/close)") for t in titles)
    assert any(t.startswith("fake_main/close") for t in titles)
    assert len(titles) == len(windows)  # 逐字同题的候选不许存在


def test_mixture_no_feasible_weight_note():
    """ρ_ac 过高（0.9）稀释不动 → 混合不构造 + 注记。"""
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9, sc=0.9),
        _row("fake_ortho", "fake_avg", "zscore", 126, sharpe=1.6),
    )
    result = suggest.suggest(agg)
    assert not [s for s in result.top if s.kind == "mixture"]
    assert any("稀释不动" in n for n in result.notes)


def test_mixture_requires_main_self_corr():
    """主体无 SELF_CORR 实测（懒计算未出）→ ρ_ac 不猜，混合跳过 + 注记。"""
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9),
        _row("fake_ortho", "fake_avg", "zscore", 126, sharpe=1.6),
    )
    result = suggest.suggest(agg)
    assert not [s for s in result.top if s.kind == "mixture"]
    assert any("SELF_CORR 实测" in n for n in result.notes)


def test_mixture_orth_source_min_sharpe():
    """正交源 <1.0（弱源拖不动）→ 混合不构造 + 注记（两因并说口径）。"""
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9, sc=0.6),
        _row("fake_ortho", "fake_avg", "zscore", 126, sharpe=0.9),
    )
    result = suggest.suggest(agg)
    assert not [s for s in result.top if s.kind == "mixture"]
    assert any("无合格正交源" in n for n in result.notes)


def test_mixture_main_downgrades_when_undilutable():
    """主体降级：最强格 ρ_ac 过高稀释不动 → 次强可稀释格接棒（G13 实证路径）。

    锚点全为已公开实测值（六发 hypothesis-005/006 + 旧仓 189 结果）：
    最强格 1.98/ρ_ac 0.916（旧仓 FCF 族实测）不可稀释，G11 格 1.87/0.7512
    可稀释 → 主体 = G11 格，配比 0.70 = G13 实配精确复现。
    """
    agg = _agg(
        _row("fcf_test", "close", "rank", 252, sharpe=1.98, sc=0.916),
        _row(
            "est_eps_test",
            "close",
            "rank",
            63,
            sharpe=1.87,
            sc=0.7512,
            annotation="falsified",
        ),
        _row(
            "stddev_test",
            "abs(avg_test)",
            "zscore",
            126,
            group="subindustry",
            sharpe=1.87,
            sc=0.6728,
        ),
    )
    result = suggest.suggest(agg)
    m = next(s for s in result.top if s.kind == "mixture")
    assert "0.7*group_rank(ts_rank(est_eps_test/close, 63), industry)" in m.expression
    # 第二组件 = 分歧度格（codex 轮 4 P1 回归断言：被淘汰的不可稀释主体 fcf_test
    # 不得回头当正交源——高 ρ_ac 格与参照池高相关，恰是最差正交选择）
    assert (
        "0.3*group_rank(ts_zscore(stddev_test/abs(avg_test), 126), subindustry)"
        in m.expression
    )
    assert "fcf_test" not in m.expression
    # SELF_CORR 推演 = mix_correlation(0.70, 0.7512) ≈ 0.6972：值照显示，但**来处是
    # 推演** ⇒ 该线判 unknown（#134）；整体 near 来自 fitness 无锚封顶，不是这条线。
    assert m.self_corr_est[0] == pytest.approx(0.6972, abs=1e-3)
    assert m.line_verdicts["self_corr"] == "unknown"
    assert m.verdict == "near"


def test_mixture_picks_highest_sharpe_main():
    """主体 = 非 forbidden 且有 SELF_CORR 实测的 best_sharpe 最高格。"""
    agg = _agg(
        _row("fake_a", "close", "rank", 63, sharpe=1.5, sc=0.6),
        _row("fake_b", "close", "rank", 63, sharpe=1.9, sc=0.6),
        _row("fake_top", "close", "rank", 252, sharpe=2.5, annotation="forbidden"),
        _row("fake_ortho", "fake_avg", "zscore", 126, sharpe=1.6),
    )
    result = suggest.suggest(agg)
    m = next(s for s in result.top if s.kind == "mixture")
    # 字段断言用词边界（fake_avg 含子串 fake_a——裸 in 会误判）
    import re

    fields_in = lambda expr: set(re.findall(r"([A-Za-z_][A-Za-z0-9_]*)", expr))
    assert "fake_b" in fields_in(m.expression)
    assert "fake_top" not in fields_in(m.expression)  # 禁区不作主体（SELF_CORR=自己）
    assert "fake_a" not in fields_in(m.expression)
    # info_gain 同窗口路线同修（#127 修类不修例，codex 轮二 P2）：mixture 的
    # 旧句承诺「过线即先验可信」，但提交前拿不到 SELF_CORR ⇒ 兑现条件必须
    # 前置「提交且 SELF_CORR 出值」。只断 window fixture 的话，这条文案可以
    # 单独退回旧形态而全绿——故本 fixture 也钉方向 + 反证。
    assert "提交且 SELF_CORR 出值后过线" in m.info_gain
    assert "平台只在提交后才有值" in m.info_gain
    assert "不得读成低相关" in m.info_gain
    assert "无论过不过线" not in m.info_gain


# --- 路线 field：强形态 × 新字段开族 ---


def test_field_route_opens_unseen_close_field():
    """只在非 close 分母出现过的原子字段 → close 形态开族候选（unknown 判读）。

    issue #57 缺口三后**成对产出**：同一字段两条腿，无分母在前（先买「字段本身
    有无信号」那一位）。本条验的是「有分母腿能被开出来」，故按 `field_leg` 选腿
    ——不从 title 反解析（那是渲染文案）。
    """
    agg = _agg(
        _row("fake_seen", "assets", "rank", 252, sharpe=0.5),
        _row("fake_main", "close", "rank", 63, sharpe=1.9, sc=0.5),
    )
    # top_n=10：成对产出后 field 路线有两条腿，默认 top-3 会截断（首次改这条时
    # 就是栽在这——断言 `len(fields) == 2` 却只收到 1 条）
    result = suggest.suggest(agg, top_n=10)
    fields = [s for s in result.top if s.kind == "field"]
    assert len(fields) == 2, "成对产出：同一字段应有两条腿"
    assert [s.field_leg for s in fields] == [
        suggest.LEG_NO_DENOMINATOR,
        suggest.LEG_WITH_DENOMINATOR,
    ], "无分母腿必须排在前面（memory single-variable-control）"
    f = fields[1]
    assert "ts_rank(fake_seen/close, 63)" in f.expression
    assert f.verdict == "unknown"
    assert f.sharpe_est is None  # 无锚不编数字
    assert "开/封" in f.info_gain
    # 对照腿只问字段本身有无信号，不挂分母
    assert "ts_rank(fake_seen, 63)" in fields[0].expression
    assert "/close" not in fields[0].expression


def test_field_route_excludes_composite_fields():
    """复合结构字段（无法重建表达式）不进 field 路线。"""
    agg = _agg(
        _row("(fake-comp)", "vwap", "decay_linear", 5, sharpe=1.5),
        _row("fake_main", "close", "rank", 63, sharpe=1.9, sc=0.5),
    )
    result = suggest.suggest(agg)
    assert not [s for s in result.top if s.kind == "field" and "fake-comp" in s.title]


# --- 判读单元 ---


def test_rebuildable_rules():
    """表达式可重建判定：原子字段 + 分母 None/原子/abs(原子)。"""
    cases = [
        (_row("f", "close", "rank", 63), True),
        (_row("f", None, "rank", 63), True),
        (_row("f", "abs(f2)", "zscore", 63), True),
        (_row("(vwap-close)", "vwap", "rank", 63), False),
        (_row("f", "abs(f2+f3)", "zscore", 63), False),
        (_row("f", "a*b", "rank", 63), False),
    ]
    for row, expected in cases:
        assert suggest._rebuildable(row) is expected, row.field


def test_line_status_interval_semantics():
    """区间 vs 线三态（越大越好线）：全过 pass / 跨线 near / 全不过 fail / 无锚 unknown。

    SELF_CORR（越小越好 + 双阈值悬区）不走 _line_status——见 test_self_corr_near_zone。
    """
    assert suggest._line_status(1.3, 1.5, 1.25) == "pass"
    assert suggest._line_status(1.1, 1.3, 1.25) == "near"
    assert suggest._line_status(1.0, 1.2, 1.25) == "fail"
    assert suggest._line_status(None, 1.3, 1.25) == "unknown"


def test_self_corr_near_zone():
    """悬区 [0.68, 0.7)：回测误差 0.0244 内实际可能超线——判悬不判过。

    只对**实测**值适用（#134 起 Suggestion 生产路径只经 `_self_corr_verdict` 的
    measured 分支；`controls.py` 仍直接调本函数，但喂的是合成校准点）。
    """
    assert suggest._self_corr_status(0.60) == "pass"
    assert suggest._self_corr_status(0.69) == "near"
    assert suggest._self_corr_status(0.71) == "fail"


def test_combined_verdict_worst_line_wins():
    assert suggest._combined_verdict({"sharpe": "pass", "self_corr": "fail"}) == "fail"
    assert suggest._combined_verdict({"sharpe": "pass", "self_corr": "near"}) == "near"
    assert suggest._combined_verdict({"sharpe": "unknown"}) == "unknown"
    # 有 unknown 线不得宣称完整过（平台过线 = 三线全过起步）——封顶 near
    assert suggest._combined_verdict({"sharpe": "unknown", "fitness": "pass"}) == "near"
    assert (
        suggest._combined_verdict(
            {"sharpe": "pass", "self_corr": "pass", "fitness": "pass"}
        )
        == "pass"
    )
    # fail 线不受 unknown 封顶影响（最差优先）
    assert suggest._combined_verdict({"sharpe": "fail", "fitness": "unknown"}) == "fail"


# --- 排序与护栏 ---


def test_top3_kind_diversity_verdict_first():
    """三类型齐备 → top 各占一型；判读优先（near 的 window 居首——#134 后自相关线
    恒 unknown ⇒ 无候选能宣称完整 pass，见 `_combined_verdict` 的封顶规则）。"""
    agg = _agg(
        # window 候选：126 窗，族 best 2.5 × [0.7,1.0] → [1.75, 2.5]，sc 借 0.5，
        # fitness 锚（252 格 fitness 2.0 → ratio 0.8 → [1.4,2.0]）
        # ⇒ sharpe/fitness 两线 pass + self_corr unknown（借代，非实测）⇒ 整体封顶 near
        _row("fake_w", "close", "rank", 63, sharpe=1.9, sc=0.5, annotation="forbidden"),
        _row("fake_w", "close", "rank", 252, sharpe=2.5, fitness=2.0),
        # mixture：主体 fake_m（sc 0.5 → w=0.95）；fitness 恒 unknown → 封顶 near
        _row("fake_m", "close", "rank", 63, sharpe=1.4, sc=0.5, annotation="falsified"),
        _row("fake_ortho", "fake_avg", "zscore", 126, sharpe=1.2),
        # field：开族
        _row("fake_seen", "assets", "rank", 252, sharpe=0.5),
    )
    result = suggest.suggest(agg)
    kinds = [s.kind for s in result.top]
    # 判读优先：window 与 mixture 同为 near（各缺一线），靠下界决胜；field unknown 殿后
    assert kinds == ["window", "mixture", "field"]


def test_kind_order_tiebreak_constant():
    """同分同锚时的类型稳定序直测（kimi 轮 2 P2：fixture 钉不住 KINDS 序——
    unknown 封顶后 mixture 恒 near，无法在真实路线里构造精确 tie）。"""
    assert suggest.KINDS == ("mixture", "window", "field")
    assert suggest._kind_order("mixture") < suggest._kind_order("window")
    assert suggest._kind_order("window") < suggest._kind_order("field")
    # 排序键观察：同判读同 sharpe 下界，KINDS 序决定先后
    a, b = suggest._kind_order("mixture"), suggest._kind_order("window")
    assert (0, 1.0, a, "t") < (0, 1.0, b, "t")


def test_verdict_rank_near_above_unknown():
    """near（有锚悬区）排 unknown（无锚首测）之前——kimi 轮 2 P2 直测常量防倒退。"""
    assert suggest._VERDICT_RANK["fail"] < suggest._VERDICT_RANK["unknown"]
    assert suggest._VERDICT_RANK["unknown"] < suggest._VERDICT_RANK["near"]
    assert suggest._VERDICT_RANK["near"] < suggest._VERDICT_RANK["pass"]


def test_top1_picks_global_best_not_kind_order():
    """top_n=1 给全局最优（codex 轮 2 P1：小上限不被类型顺序绑架）。

    判读同档时由 `sort_key` 的 sharpe 下界决胜；KINDS 首位是 mixture，故本
    fixture 让 window 的**下界更高**——若有人改回「按类型序挑」，本条即红。
    （#134 后 window 的 self_corr 是借代 ⇒ 判读封顶 near，与 mixture 同档。）
    """
    agg = _agg(
        # window：sharpe/fitness 看着全过，但 self_corr 来处是借代 ⇒ 封顶 near
        _row("fake_w", "close", "rank", 63, sharpe=1.9, sc=0.5, annotation="forbidden"),
        _row("fake_w", "close", "rank", 252, sharpe=3.0, fitness=2.4),
        # mixture：fitness 无锚 ⇒ 同样封顶 near，下界更低
        _row("fake_m", "close", "rank", 63, sharpe=1.9, sc=0.5, annotation="falsified"),
        _row("fake_ortho", "fake_avg", "zscore", 126, sharpe=1.6),
    )
    result = suggest.suggest(agg, top_n=1)
    assert [s.kind for s in result.top] == ["window"]  # 全局最优，非 KINDS 首位 mixture
    assert result.top[0].verdict == "near"  # 借代 self_corr ⇒ 不得宣称 pass（#134）
    full = suggest.suggest(agg, top_n=3)
    mix = next((s for s in full.top if s.kind == "mixture"), None)
    assert mix is not None, "fixture 没活——mixture 不在场，下一条断言会空转"
    assert result.top[0].sharpe_est[0] > mix.sharpe_est[0]  # 决胜依据是下界


def test_suggest_rejects_bad_top_n():
    """纯函数入口校验 top_n（直接调用者同受保护——codex 轮 2 P2）。"""
    agg = _agg(_row("fake_w", "close", "rank", 63, sharpe=1.9, sc=0.5))
    for bad in (0, -1, 1.5, True):
        with pytest.raises(ValueError, match="top_n"):
            suggest.suggest(agg, top_n=bad)


def test_anchor_settings_inherited_and_same_window_other_settings_not_blocking():
    """锚定格驱动：设置原样继承；同窗异设置实测不屏蔽锚定设置的候选（codex 轮 2 P1）。"""
    agg = _agg(
        # 锚定格：industry/INDUSTRY 63 窗（族内最强）
        _row(
            "fake_main",
            "close",
            "rank",
            63,
            group="industry",
            neut="INDUSTRY",
            sharpe=2.0,
            sc=0.5,
        ),
        # 同族 126 窗 subindustry 实测——不屏蔽 industry 口径的 126 候选
        _row(
            "fake_main",
            "close",
            "rank",
            126,
            group="subindustry",
            neut="SUBINDUSTRY",
            sharpe=1.8,
        ),
    )
    result = suggest.suggest(agg)
    w = next(s for s in result.top if s.kind == "window")
    assert "ts_rank(fake_main/close, 126)" in w.expression
    assert "industry" in w.expression  # 设置从锚定格继承，不拼接众数
    assert (w.group, w.neutralization) == ("industry", "INDUSTRY")


def test_field_route_op_aware_close_detection():
    """close_fields 只认 rank 可重建格：仅测过 close+zscore 的字段仍可开族（codex 轮 2 P1）。"""
    agg = _agg(
        # fake_x 测过 close 分母但只有 zscore 形态——强形态族未开
        _row("fake_x", "close", "zscore", 126, sharpe=1.5),
        # 另一个真正开过族的字段（防「全字段已开」误判）
        _row("fake_open", "close", "rank", 63, sharpe=1.9, sc=0.5),
    )
    result = suggest.suggest(agg)
    fields = [s for s in result.top if s.kind == "field"]
    assert any("fake_x" in f.title for f in fields)


def test_rejected_capped_to_top_n():
    """FAIL 明细与 top 同限（codex 轮 1 P0：未推荐节无界违反输出有界红线）。"""
    # 四个族各有高实测 sc → 四个 window 候选全 FAIL
    rows = [
        _row(f"fake_f{i}", "close", "rank", 63, sharpe=2.0, sc=0.75) for i in range(4)
    ]
    result = suggest.suggest(_agg(*rows), top_n=3)
    assert len(result.rejected) <= 3
    assert any("另有" in n and "未推荐候选略" in n for n in result.notes)


def test_never_tried_undilutable_cell_not_picked_as_orth():
    """预扫描排除集与谁当选解耦（轮 5 双谱系同中 P1：单趟边扫边累积漏掉
    比当选主体弱的、从未被试作主体的高 ρ_ac 格——它回头当正交源恰是最差选择）。"""
    agg = _agg(
        # 最强主体 fake_a 可稀释（sc 0.5）
        _row("fake_a", "close", "rank", 63, sharpe=1.9, sc=0.5),
        # 次强异字段格：sc 0.9 高相关但从未被试作主体（fake_a 先成功即 break）
        _row("fake_b", "close", "rank", 63, group="subindustry", sharpe=1.85, sc=0.9),
        # 合格正交源（低相关）
        _row("fake_ortho", "fake_avg", "zscore", 126, sharpe=1.2, sc=0.4),
    )
    result = suggest.suggest(agg)
    m = next(s for s in result.top if s.kind == "mixture")
    assert "fake_b" not in m.expression  # 高 ρ_ac 格不得当选正交源
    assert "fake_ortho" in m.expression


def test_orth_pool_rejects_line_crossing_self_corr():
    """正交源定义即低相关：实测 SELF_CORR≥线的格不进正交池（kimi 轮 5——
    覆盖 sharpe∈[1.0,1.25) 进不了 mains 的高相关格）。"""
    agg = _agg(
        _row("fake_a", "close", "rank", 63, sharpe=1.9, sc=0.5),
        # sc 0.78 超线格：mixture 主体稀释后它是最强「正交」候选——必须被拒
        _row("fake_hot", "fake_avg", "zscore", 126, sharpe=1.4, sc=0.78),
        _row("fake_ortho", "fake_avg2", "zscore", 126, sharpe=1.2, sc=0.4),
    )
    result = suggest.suggest(agg)
    m = next(s for s in result.top if s.kind == "mixture")
    assert "fake_hot" not in m.expression
    assert "fake_ortho" in m.expression


def test_mixture_note_omits_zero_count_clause():
    """全部主体可稀释但无正交源——注记不输出「另 0 个」赘句（kimi 轮 5 P3）。"""
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9, sc=0.6),
        _row("fake_ortho", "fake_avg", "zscore", 126, sharpe=0.9),
    )
    result = suggest.suggest(agg)
    notes = [n for n in result.notes if "mixture" in n]
    assert notes and "另 0 个" not in notes[0]


def test_overlap_exact_uses_value_equality_not_wildcard():
    """exact 判定设置两维值等值（kimi 轮 6 P2：`is None or` 通配把裸形态候选
    误报与带分组禁区「必撞」——裸对裸才匹配，裸对 industry 是另一个表达式）。"""
    agg = _agg(
        # 锚定格裸形态（group=None）
        _row(
            "fake_main", "close", "rank", 63, group=None, neut=None, sharpe=2.0, sc=0.5
        ),
        # 同窗带分组的禁区格——非精确撞
        _row(
            "fake_main",
            "close",
            "rank",
            126,
            group="industry",
            neut="INDUSTRY",
            sharpe=1.5,
            annotation="forbidden",
        ),
    )
    result = suggest.suggest(agg)
    w = next(s for s in result.top if s.kind == "window")
    assert "异形态/异设置变体" in w.overlap_note
    assert "必撞" not in w.overlap_note


def test_design_next_out_rejects_input_db_paths(run_env, capsys):
    """--out 指向 ledger.db（输入库）拒写（codex 轮 6 P0：原子覆盖数据源）。"""
    from afm import paths

    ledger = paths.ledger_path()
    code, _ = run_cli("design", "next", "--out", str(ledger))
    assert code == 2
    assert "不得指向输入库" in capsys.readouterr().err
    # 台账未被覆盖（init 后仍可正常打开）
    code2, _ = run_cli("ledger")
    assert code2 == 0


def test_ghost_expression_excluded_from_suggestions():
    """G13 幽灵防线：与已登记候选归一化表达式相同的建议不入池 + 注记
    （issue #14 实效验证第一发现——建议器曾把已确认因子原配重组装成 top1，
    重发撞平台幂等白烧预算）。"""
    agg = _agg(
        _row(
            "est_eps_test",
            "close",
            "rank",
            63,
            sharpe=1.87,
            sc=0.7512,
            annotation="falsified",
        ),
        _row(
            "stddev_test",
            "abs(avg_test)",
            "zscore",
            126,
            group="subindustry",
            sharpe=1.87,
            sc=0.6728,
        ),
    )
    # 不带去重集：正常产出 mixture
    result_free = suggest.suggest(agg)
    m = next(s for s in result_free.top if s.kind == "mixture")
    # 带去重集（含该表达式归一化形态——空白/贴靠差异必须仍命中）。
    # 断言用标量比对（双谱系同中 P1：str == set 恒 False 使旧断言失效——
    # 防线测试自身钉不住的元级教训），且不限 kind（任何路线的幽灵都得出池）
    ghost = design_space.normalize_expression(m.expression)
    known_variant = {m.expression.replace(", ", ",") + "  "}  # 空白变体
    for ghost_set in ({ghost}, known_variant):
        result = suggest.suggest(agg, known_expressions=ghost_set)
        assert all(
            design_space.normalize_expression(s.expression) != ghost
            for s in result.top + result.rejected
        ), "幽灵候选必须整体出池（top 与 rejected 都不得含，任何路线）"
        assert any("幂等冲突" in n for n in result.notes)


def test_ghost_none_set_keeps_backward_compatible():
    """known_expressions=None 缺省不检查（向后兼容——既有测试与纯函数消费者）。"""
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9, sc=0.5),
        _row("fake_ortho", "fake_avg", "zscore", 126, sharpe=1.6),
    )
    result = suggest.suggest(agg, known_expressions=None)
    assert any(s.kind == "mixture" for s in result.top)
    assert not any("幂等冲突" in n for n in result.notes)


def test_cli_ghost_pipeline_full_assembly(run_env, capsys):
    """CLI 装配路径端到端：分母外候选（operational_error）的表达式进幂等集，
    幽灵在最终输出整体出池（双谱系 P2：纯函数测试盖不住 CLI 漏传 known 或
    采集退回只看分母的回归——G13 类「代码对建议错」的回归方式）。

    走真台账：主体格行（effective_negative，included）让建议器认识该族；
    混合候选（其表达式 = 建议器会拼出的 mixture）落 operational_error（分母外）
    ——CLI design next 的输出不得含该混合表达式。
    """
    import hashlib
    import json as json_mod

    from afm import candidates as cand_mod
    from afm import paths
    from afm.identity import observation_id
    from afm.models import AttemptStatus
    from afm.storage import Store, now_rfc3339

    settings = {
        "region": "USA",
        "universe": "TOP3000",
        "delay": 1,
        "decay": 4,
        "language": "FASTEXPR",
        "neutralization": "INDUSTRY",
        "truncation": 0.08,
        "instrumentType": "EQUITY",
        "visualization": False,
        "pasteurization": "ON",
        "nanHandling": "OFF",
        "unitHandling": "VERIFY",
        "maxPosition": "OFF",
        "maxTrade": "OFF",
    }
    metrics = json_mod.dumps({"sharpe": 1.87, "fitness": 1.3})

    def _chain(expression: str, tag: str, outcome_class: str) -> None:
        doc = cand_mod.build_candidate(
            expression=expression,
            sim_settings=settings,
            source="generated",
            origin_ref=f"幽灵装配测试-{tag}",
        )
        path = cand_mod.save_candidate(paths.run_root(), doc)
        gid = f"GRANT-v1-ghost-{tag}"
        plan_id = f"PLAN-v1-ghost-{tag}"
        att = f"ATT-v1-ghost-{tag}"
        with Store(paths.ledger_path()) as store:
            store.init_schema()
            store.register_candidate(
                doc["candidate_id"],
                "generated",
                str(path),
                hashlib.sha256(path.read_bytes()).hexdigest(),
                doc["origin_ref"],
            )
            store.register_grant(
                {
                    "grant_id": gid,
                    "scope_region": "USA",
                    "scope_universe": "TOP3000",
                    "scope_delay": 1,
                    "max_simulations": 1,
                    "authorized_by": "测试",
                    "intent": f"幽灵装配-{tag}",
                    "file_sha256": f"sha-{tag}",
                }
            )
            store.create_plan(
                {
                    "plan_id": plan_id,
                    "grant_id": gid,
                    "candidate_id": doc["candidate_id"],
                    "sim_settings": json_mod.dumps(settings, sort_keys=True),
                    "gates": json_mod.dumps({"min_sharpe": 1.25}),
                }
            )
            store.create_attempt(att, plan_id, f"IDO-{tag}")
            store.start_submission(att)
            store.set_attempt_status(
                att,
                AttemptStatus.SUBMITTED,
                expected=AttemptStatus.SUBMITTING,
                remote_location=f"https://api.worldquantbrain.com/simulations/{tag}",
            )
            store.complete_with_observation(
                att,
                observation_id(f"obs-{tag}".encode()),
                f"obs/{tag}.md",
                wq_alpha_id=f"{tag}ALPHA01",
                simulation_id=f"SIM-{tag}",
            )
            denominator = (
                "excluded" if outcome_class == "operational_error" else "included"
            )
            store.record_outcome(
                {
                    "outcome_id": f"OUT-ghost-{tag}",
                    "attempt_id": att,
                    "outcome_class": outcome_class,
                    "counts_as_success": 0,
                    "research_denominator": denominator,
                    "evidence_origin": "wq_brain",
                    "decision_effect": "none",
                    "simulation_status": "completed",
                    "check_status": "failed",
                    "correlation_status": "not_run",
                    "audit_status": "passed",
                    "operational_evidence": (
                        "check_fetch_failed:ResponseContractError"
                        if outcome_class == "operational_error"
                        else "none"
                    ),
                    "classifier_version": "clf-v1",
                    "metrics": metrics,
                    "checks": json_mod.dumps(
                        [
                            {
                                "name": "SELF_CORRELATION",
                                "value": 0.4 if tag == "orth" else 0.75,
                            }
                        ]
                    ),
                    "recorded_at": now_rfc3339(),
                }
            )

    # 主体格：included（effective_negative）——建议器经聚合认识 fake_ghost 族
    _chain(
        "group_rank(ts_rank(fake_ghost/close, 63), industry)",
        "main",
        "effective_negative",
    )
    # 正交源格：included——mixture 路线需要它（field 互异、低相关、sharpe≥1.0）
    _chain(
        "group_rank(ts_zscore(fake_ortho/fake_avg, 126), subindustry)",
        "orth",
        "no_value",
    )
    # 混合候选：operational_error（分母外）——其表达式是建议器会拼的 mixture
    _chain(
        "0.7*group_rank(ts_rank(fake_ghost/close, 63), industry)"
        "+0.3*group_rank(ts_zscore(fake_ortho/fake_avg, 126), subindustry)",
        "mix",
        "operational_error",
    )

    code, _ = run_cli("design", "next")
    assert code == 0
    out = capsys.readouterr().out
    assert "幂等冲突" in out, "分母外候选的幽灵必须被注记排除"
    assert "0.7*group_rank(ts_rank(fake_ghost/close" not in out


def test_b_view_sc_suppression_multicomponent_only():
    """B 口径 sc 防污染只压多组件行（kimi 评审 P2）：
    混合行 sc 归因单格失真 → 抑制；单组件行 sc 归属准确 → 保留（一并丢
    会让正交池漏过滤相关源——非保守方向）。"""
    rows_multi = [
        # 主体格（falsified 提供强源）
        design_space.ResultRow(
            expression="group_rank(ts_rank(fake_m/close, 63), industry)",
            neutralization="INDUSTRY",
            source="ledger",
            status="effective_negative",
            sharpe=1.9,
            fitness=1.3,
            self_corr=0.5,
        ),
        # 混合 operational_error 行（B 口径进聚合）：整条 sc 0.9 不得上组件格
        design_space.ResultRow(
            expression=(
                "0.95*group_rank(ts_rank(fake_m/close, 63), industry)"
                "+0.05*group_rank(ts_zscore(fake_o/fake_d, 126), subindustry)"
            ),
            neutralization="INDUSTRY",
            source="ledger",
            status="operational_error",
            sharpe=1.8,
            fitness=1.2,
            self_corr=0.9,
        ),
        # 单组件 operational_error 行：sc 0.85 归属准确 → 必须保留上格
        design_space.ResultRow(
            expression="group_rank(ts_zscore(fake_o/fake_d, 126), subindustry)",
            neutralization="SUBINDUSTRY",
            source="ledger",
            status="operational_error",
            sharpe=1.5,
            fitness=1.0,
            self_corr=0.85,
        ),
    ]
    agg, _ = design_space.aggregate(rows_multi)
    orth_key = (
        "fake_o",
        "fake_d",
        "zscore",
        126,
        "subindustry",
        None,  # second_field（issue #52 B-2；维度前缀末位，单序列恒 None）
        (),  # outer_ops（issue #52 A 切片，追加在 second_field 之后；无外层算子恒空元组）
        "SUBINDUSTRY",
        1,  # direction（issue #45 PR-A 第七维，排在维度前缀之后）
    )
    # 单组件行的 sc 保留（混合行的 0.9 与单组件行的 0.85 同格取 max=0.85？——
    # 混合行被抑制贡献 None，单组件行 0.85 上格）
    assert agg[orth_key].self_corr == 0.85
    # legacy 行不受抑制（status 是平台 status 非 outcome_class，guard 限定 ledger）
    rows_legacy = [
        design_space.ResultRow(
            expression="group_rank(ts_zscore(fake_l/fake_d, 126), subindustry)",
            neutralization="SUBINDUSTRY",
            source="legacy",
            status="operational_error",  # 旧仓 status 串恰好同名的假想形态
            sharpe=1.5,
            fitness=1.0,
            self_corr=0.6,
        ),
    ]
    agg2, _ = design_space.aggregate(rows_legacy)
    key2 = (
        "fake_l",
        "fake_d",
        "zscore",
        126,
        "subindustry",
        None,  # second_field（issue #52 B-2；单序列恒 None）
        (),  # outer_ops（issue #52 A 切片；无外层算子恒空元组）
        "SUBINDUSTRY",
        1,  # direction（issue #45 PR-A 第七维）
    )
    assert agg2[key2].self_corr == 0.6  # legacy sc 照并


def test_none_sharpe_cell_does_not_crash_selection():
    """族内 sharpe 缺失格不崩锚定/主体选取（轮 3 双谱系同中 P1：None 进
    _selection_key 比较 TypeError——真实台账 sharpe 缺失格存在）。"""
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=None, sc=None),  # 指标缺失格
        _row("fake_main", "close", "rank", 252, sharpe=2.0, sc=0.5),
        _row("fake_seen", "assets", "rank", 63, sharpe=None),  # field 锚定同样不崩
    )
    result = suggest.suggest(agg)  # 不抛 TypeError 即过
    w = next(s for s in result.top if s.kind == "window")
    assert "ts_rank(fake_main/close, 126)" in w.expression  # 126 窗未测成候选
    assert any(s.kind == "field" for s in result.top)


def test_combined_verdict_missing_line_fail_closed():
    """缺线按 unknown 处理（codex 轮 3 P2：不完整字典不得因缺线漏判封顶）。"""
    assert suggest._combined_verdict({"sharpe": "pass"}) == "near"  # 缺两线
    assert suggest._combined_verdict({"sharpe": "pass", "self_corr": "pass"}) == "near"
    assert (
        suggest._combined_verdict(
            {"sharpe": "pass", "self_corr": "pass", "fitness": "pass"}
        )
        == "pass"
    )


def test_overlap_note_same_window_other_form_not_exact_hit():
    """同窗异形态禁区不误报「必撞」——只有同窗同形态才精确冲突（codex 轮 3 P2）。"""
    agg = _agg(
        # fake_main 126 窗 zscore 形态禁区——rank 形态 126 候选不该宣称必撞
        _row("fake_main", "close", "zscore", 126, sharpe=1.5, annotation="forbidden"),
        _row("fake_main", "close", "rank", 63, sharpe=2.0, sc=0.5),
    )
    result = suggest.suggest(agg)
    w = next(s for s in result.top if s.kind == "window")
    assert "异形态" in w.overlap_note
    assert "必撞" not in w.overlap_note


def test_window_route_ignores_other_op_cells():
    """族内异 op 格不进 window 口径：不算已测、不抬预估（codex 轮 1 P1）。"""
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9, sc=0.5),
        # 同族 zscore 格 126 窗 sharpe 2.5——不许把 126 标成已测、也不许抬高锚点
        _row("fake_main", "close", "zscore", 126, sharpe=2.5),
    )
    result = suggest.suggest(agg)
    w = next(s for s in result.top if s.kind == "window")
    assert "126" in w.expression  # rank 形态 126 未测 → 成候选
    assert w.sharpe_est == (
        pytest.approx(1.33),
        pytest.approx(1.9),
    )  # 锚=rank 格 1.9 非 2.5


def test_bare_form_when_group_missing():
    """族内 group 全 None → 裸 ts 形态表达式（不伪造 group——codex 轮 1 P1）。"""
    agg = _agg(
        _row(
            "fake_main", "close", "rank", 63, group=None, neut=None, sharpe=1.9, sc=0.5
        ),
        _row("fake_main", "close", "rank", 252, group=None, neut=None, sharpe=2.5),
    )
    result = suggest.suggest(agg)
    w = next(s for s in result.top if s.kind == "window")
    assert w.expression == "ts_rank(fake_main/close, 126)"
    assert w.group is None


def test_empty_agg_honest_no_candidate():
    """空账本如实「无候选+原因」，不是错误。"""
    result = suggest.suggest({})
    assert not result.top
    assert any("账本为空" in n for n in result.notes)


def test_output_deterministic():
    """同输入两次调用输出同序（排序键全序：判读→sharpe→类型→title）。"""
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9, sc=0.6),
        _row("fake_main", "close", "rank", 252, sharpe=2.5, annotation="forbidden"),
        _row("fake_ortho", "fake_avg", "zscore", 126, sharpe=1.6),
        _row("fake_seen", "assets", "rank", 252, sharpe=0.5),
    )
    r1 = suggest.suggest(agg)
    r2 = suggest.suggest(agg)
    assert [s.title for s in r1.top] == [s.title for s in r2.top]
    assert [s.title for s in r1.rejected] == [s.title for s in r2.rejected]


# --- 渲染 ---


def test_render_structure_full():
    agg = _agg(
        _row(
            "fake_main",
            "close",
            "rank",
            63,
            sharpe=1.9,
            sc=0.75,
            annotation="falsified",
        ),
        _row("fake_ortho", "fake_avg", "zscore", 126, sharpe=1.6),
        _row("fake_seen", "assets", "rank", 252, sharpe=0.5),
    )
    result = suggest.suggest(agg)
    text = suggest.render_suggestions(
        result, top_n=3, built_at="2026-09-12T00:00:00Z", sources_desc="测试源"
    )
    assert "# 下一发排序建议（top-3）" in text
    assert "预估永远是预估" in text
    assert "state/memory/20260910-yield-expression-design-space.md" in text
    assert "账本外新入场" in text  # PR1 后头注改口径（issue #32）
    assert "信息增益（失败预案）" in text
    assert "重叠度" in text


def test_render_empty_state_honest():
    text = suggest.render_suggestions(
        suggest.suggest({}),
        top_n=3,
        built_at="t",
        sources_desc="s",
    )
    # PR2 后标题改「top-N 无候选」——epsilon 存在时本节与 epsilon 节不矛盾
    # （codex 轮 1 P3：断言完整标题，防标题退化/epsilon 提示丢失）
    assert "## top-N 无候选（如实；epsilon 探索位如有见下方独立节）" in text


# --- CLI ---


@pytest.fixture
def run_env(tmp_path, monkeypatch):
    """隔离运行目录 + 已 init 的台账（CLI 测试共用样板）。"""
    from afm import paths

    monkeypatch.setenv(paths.ENV_RUN_DIR, str(tmp_path / "run"))
    run_cli("init")
    return tmp_path


def test_design_next_cli_empty_ledger_zero_exit(run_env, capsys):
    """空台账：正常退出 0 + 如实空态（空不是错误）。"""
    code, _ = run_cli("design", "next")
    assert code == 0
    out = capsys.readouterr().out
    assert "下一发排序建议" in out
    assert "无候选" in out


def test_design_next_cli_top_boundary(run_env, capsys):
    code, _ = run_cli("design", "next", "--top", "0")
    assert code == 2
    assert "--top" in capsys.readouterr().err


def test_top_n_expands_and_one_limits():
    """top_n 真生效（上限传入 suggest）：>3 放开条数，=1 只取最优。"""
    agg = _agg(
        _row("fake_a", "close", "rank", 63, sharpe=1.9, sc=0.5),
        _row("fake_b", "close", "rank", 63, sharpe=1.8, sc=0.5),
        _row("fake_c", "close", "rank", 63, sharpe=1.7, sc=0.5),
    )
    assert len(suggest.suggest(agg, top_n=5).top) > 3
    assert len(suggest.suggest(agg, top_n=1).top) == 1


def test_fitness_ratio_counts_only_line_crossing_cells():
    """fitness 比只计过线格（≥平台线）：弱变体（sharpe 0.05）不进比、
    不再把 fitness 判读抬成 pass（pr-ready boundary P2）。"""
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9, fitness=1.3, sc=0.5),
        _row("fake_main", "close", "rank", 252, sharpe=0.05, fitness=0.6),
    )
    result = suggest.suggest(agg)
    w = next(s for s in result.top if s.kind == "window")
    # 只有 63 窗格过线 → ratio = 1.3/1.9 ≈ 0.68（弱格不参与）
    assert "0.68" in w.fitness_est


def test_design_next_cli_missing_legacy_db(run_env, capsys):
    code, _ = run_cli("design", "next", "--legacy-db", str(run_env / "nope.db"))
    assert code == 2
    assert "不存在" in capsys.readouterr().err


def test_design_next_cli_out_atomic_write(run_env, capsys):
    """--out 落盘 + 无 .tmp- 残留（原子写纪律）。"""
    out = run_env / "suggestion.md"
    code, _ = run_cli("design", "next", "--out", str(out))
    assert code == 0
    assert out.exists()
    assert "下一发排序建议" in out.read_text(encoding="utf-8")
    assert not list(run_env.glob("*.tmp-*"))


# --- 账本外字段池（issue #32 PR1） ---


def _ledger_with_one_open_family():
    """一个已开族强字段（不再进 field 路线）+ 一个账本内未测 close 字段。"""
    return _agg(
        _row("fake_open", "close", "rank", 63, sharpe=1.9, sc=0.5),
        _row("fake_open", "close", "rank", 252, sharpe=2.5, annotation="forbidden"),
        # 账本内已见但只测过 zscore（未开 close 族）——field 路线候选
        _row("fake_seen", None, "zscore", 63, sharpe=1.0),
    )


def test_external_fields_join_field_route():
    """外部字段并入开族池：标注「账本外新入场」、标准组、origin=external、unknown 判读。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(
        agg, top_n=10, external_fields=["fake_ext_a", "fake_ext_b"]
    )
    ext = [s for s in result.top if s.origin == "external"]
    assert {s.field_pair_key for s in ext} == {"fake_ext_a", "fake_ext_b"}
    e = ext[0]
    assert "账本外新入场" in e.title
    assert e.group == suggest.EXTERNAL_DEFAULT_GROUP
    assert e.neutralization == suggest.EXTERNAL_DEFAULT_NEUTRALIZATION
    assert "industry" in e.expression
    assert e.verdict == "unknown"
    assert e.sharpe_est is None  # 不编数字
    assert e.self_corr_est is None
    assert any("账本外新入场 2 个字段" in n for n in result.notes)


def test_external_fields_difference_auto_computed():
    """差集自动算：账本已见字段（含仅见过非 close 形态的）不再从外部池入场。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(
        agg, top_n=10, external_fields=["fake_open", "fake_seen", "fake_ext_new"]
    )
    ext = [s for s in result.top if s.origin == "external"]
    assert {s.field_pair_key for s in ext} == {"fake_ext_new"}


def test_external_candidates_rank_after_ledger_field():
    """同 unknown 判读下账本内 field 候选排前（origin 层级）——外部字典序不挤占。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(agg, top_n=10, external_fields=["fake_aaa_ext"])
    fields_in_order = [s.field_pair_key for s in result.top if s.kind == "field"]
    # fake_seen（账本内）在 fake_aaa_ext（账本外，字典序更靠前）之前
    assert fields_in_order.index("fake_seen") < fields_in_order.index("fake_aaa_ext")


def test_external_fields_none_keeps_ledger_only():
    """external_fields=None 行为与 PR1 前一致：无外部候选、无外部注记。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(agg)
    assert not [s for s in result.top if s.origin == "external"]
    assert not any("账本外" in n for n in result.notes)


def test_unknown_self_corr_renders_unknown_without_curve_promise():
    """`self_corr_est=None` 的**渲染层**断言（codex 轮一 P2）：对象级 `is None`
    已有测试，渲染层没钉——未来若把未知误渲染成数值、或把 window 路线专属的
    「进曲线」承诺挂到无锚候选上，输出会凭空长出不存在的信息。
    用弱族（无 window 候选）+ 外部字段构造纯无锚场景，避免把 window 候选的
    合法曲线承诺误判成违规。"""
    agg = _agg(_row("fake_weak", "close", "rank", 63, sharpe=0.9))
    result = suggest.suggest(agg, top_n=10, external_fields=["fake_ext_new"])
    ext = [s for s in result.top if s.origin == "external"]
    assert ext and ext[0].self_corr_est is None, "fixture 没活——断言会空转"
    # 前置条件（codex 轮二 P2）：下面两条断的是**整篇**文本，只有「池中每个
    # 候选都无锚」时才有意义——否则「SELF_CORR 未知」可能来自别的候选（误绿），
    # 而合法的 window 曲线文案会把 `not in` 判成违规（误红）。钉住这个前提，
    # 断言才真的在测 external 候选的渲染。
    assert all(s.self_corr_est is None for s in result.top), (
        "fixture 变了：池中出现有锚候选，整篇断言不再指向无锚场景"
    )
    text = suggest.render_suggestions(
        result, top_n=10, built_at="2026-09-19T00:00:00Z", sources_desc="测试源"
    )
    assert "SELF_CORR 未知" in text
    assert "实测值进窗口-相关曲线" not in text


def test_external_non_atomic_filtered():
    """非原子「字段」（含运算符/括号）不入场——与账本内同一条原子性闸。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(agg, top_n=10, external_fields=["vec_avg(x)*y", "f_ok"])
    ext = [s for s in result.top if s.origin == "external"]
    assert {s.field_pair_key for s in ext} == {"f_ok"}


def test_external_ghost_filtered_by_known_expressions():
    """幂等去重对外部候选同样生效：已知表达式不入池（G13 幽灵同防线）。"""
    agg = _ledger_with_one_open_family()
    known = {
        "group_rank(ts_rank(fake_ext_a/close, 63), industry)",
    }
    result = suggest.suggest(
        agg, external_fields=["fake_ext_a"], known_expressions=known
    )
    assert not [s for s in result.top if "fake_ext_a" in s.title]
    assert any("幂等冲突" in n for n in result.notes)


def test_external_pool_all_ledger_covered_notes_honest():
    """外部池差集为空（全被账本覆盖）→ 如实注记，不冒充扩容。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(agg, external_fields=["fake_open", "fake_seen"])
    assert not [s for s in result.top if s.origin == "external"]
    assert any("差集为空" in n for n in result.notes)


# --- CLI：datafields 缓存注入（issue #32 PR1） ---


def _write_cache(run_env, fields):
    """缓存写入真实运行目录（run_env 根是 tmp_path，运行目录在其 run/ 子目录）。

    ⚠️ 合成字段必须带上**最小富元数据**：load_cache 有一道「整列全空即拒收」的
    契约漂移闸（issue #72 评审 P2）。纯三键的合成缓存会被它拦下——**那是闸在
    正常工作，不是闸过严**：真实缓存里这几个键实测 100% 有值（见 test_datafields
    的 test_load_cache_all_none_rich_metadata_refuses / _partial_）。
    """
    from afm import datafields

    datafields.save_cache(
        datafields.DatafieldsCache(
            fetched_at="2026-09-13T00:00:00+00:00",
            fields=[
                datafields.DataField(
                    id=i,
                    type=t,
                    dataset="fake_ds",
                    description=f"fake {i}",
                    dataset_name="Fake DS",
                    subcategory_name="Fake",
                    coverage=0.5,
                    user_count=1,
                    alpha_count=2,
                    date_created="2026-01-01",
                )
                for i, t in fields
            ],
        ),
        run_env / "run" / "datafields-cache.json",
    )


def test_design_next_cli_reads_datafields_cache(run_env, capsys):
    """缓存存在 → MATRIX 计数进来源行、VECTOR 不计（候选生成在纯函数层覆盖；
    空台账空态下建议器不启动外部池——账本空时强形态无系统内证据，第一发
    设计留给设计者，G1 先例）。"""
    _write_cache(
        run_env,
        [("fake_ext_m", "MATRIX"), ("fake_ext_v", "VECTOR")],
    )
    code, _ = run_cli("design", "next")
    assert code == 0
    out = capsys.readouterr().out
    assert "datafields 缓存 MATRIX 1 字段" in out
    assert "缓存缺位" not in out


def test_design_next_cli_missing_cache_notes_refresh(run_env, capsys):
    """缓存缺位：不拦（本地账本建议仍出）、注记提示刷新。"""
    code, _ = run_cli("design", "next")
    assert code == 0
    assert "缓存缺位" in capsys.readouterr().out


def test_design_next_cli_broken_cache_refuses(run_env, capsys):
    """缓存结构损坏 loud 拒跑（exit 2）——静默降级会让开族池悄悄缺一大块。"""
    (run_env / "run" / "datafields-cache.json").write_text(
        '{"schema_version": "wrong", "fields": []}', encoding="utf-8"
    )
    code, _ = run_cli("design", "next")
    assert code == 2
    assert "缓存" in capsys.readouterr().err


# --- 外部池注记如实与入口校验（pr-ready sibling P1 / boundary P3） ---


def test_external_all_non_atomic_honest_note():
    """差集非空但全非原子 → 注记「全为非原子未入场」，不说「均在视野内」假话。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(agg, top_n=10, external_fields=["vec_avg(x)*y"])
    assert not [s for s in result.top if s.origin == "external"]
    assert any("全为非原子" in n for n in result.notes)
    assert not any("视野内" in n for n in result.notes)


def test_external_mixed_atomic_note_counts_filtered():
    """混合差集：主注记带「另有 N 个非原子结构未入场」——如实且不静默。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(
        agg, top_n=10, external_fields=["f_ok", "vec_avg(x)*y", "abs(z)"]
    )
    assert any("另有 2 个非原子" in n for n in result.notes)
    assert any("1 个字段已并入" in n for n in result.notes)


def test_external_empty_list_difference_note():
    """tri-state：[] = 启用但差集空 → 差集空注记（不与 None 混同塌缩）。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(agg, external_fields=[])
    assert any("差集为空" in n for n in result.notes)


def test_external_fields_type_validation():
    """入口校验：非列表/元素非 str → ValueError（传字符串会被 set() 拆单字符）。"""
    agg = _ledger_with_one_open_family()
    with pytest.raises(ValueError, match="external_fields"):
        suggest.suggest(agg, external_fields="fake_str")
    with pytest.raises(ValueError, match="external_fields"):
        suggest.suggest(agg, external_fields=["ok", 123])


def test_first_test_window_single_source():
    """开族首测窗口单源：两构造点（账本内/外）表达式同用 FIRST_TEST_WINDOW。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(agg, top_n=10, external_fields=["f_ext"])
    fields = [s for s in result.top if s.kind == "field"]
    for s in fields:
        assert f", {suggest.FIRST_TEST_WINDOW})" in s.expression
        assert f"，{suggest.FIRST_TEST_WINDOW} 窗" in s.title


# --- CLI 接线与 design fields 收口（双谱系轮 1：stats 分支裸调 + 接线未测） ---


def test_design_fields_cli_stats_broken_cache_exit_2(run_env, capsys):
    """design fields 缺省查统计遇坏缓存 → 一句话 + exit 2（不砸 traceback）。"""
    (run_env / "run" / "datafields-cache.json").write_text(
        '{"schema_version": "afm-datafields', encoding="utf-8"
    )
    code, _ = run_cli("design", "fields")
    assert code == 2
    err = capsys.readouterr().err
    assert "缓存" in err
    assert "Traceback" not in err


def test_design_fields_cli_stats_prints_summary(run_env, capsys):
    """design fields 缺省正常路径：类型/数据集统计输出 + exit 0。"""
    _write_cache(run_env, [("fake_m", "MATRIX"), ("fake_v", "VECTOR")])
    code, _ = run_cli("design", "fields")
    assert code == 0
    out = capsys.readouterr().out
    assert "MATRIX 1" in out
    assert "VECTOR 1" in out
    assert "fake_ds" in out


def _seed_minimal_ledger(run_env, expression):
    """手造最小台账（collect 层兼容结构，test_design_space 同款模式）：
    一条 close 分母 rank 族实测行——开族已发生，外部差集候选应出现。"""
    import hashlib
    import json
    import sqlite3

    from afm.candidates import build_candidate, save_candidate

    doc = build_candidate(
        expression=expression,
        sim_settings={
            "region": "USA",
            "universe": "TOP3000",
            "delay": 1,
            "neutralization": "INDUSTRY",
        },
        source="generated",
        origin_ref="CLI 接线测试",
    )
    cand_path = save_candidate(run_env / "run", doc)
    db = run_env / "run" / "ledger.db"
    db.unlink()  # init 建的全 schema 库换最小库（collect 层兼容）
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, plan_id TEXT,"
        " wq_alpha_id TEXT)"
    )
    conn.execute("CREATE TABLE plans (plan_id TEXT PRIMARY KEY, candidate_id TEXT)")
    # 在池信号两源（issue #135）：submissions 人手记账 + pool_members 平台核对。
    # 桩只长读取侧碰到的列（last_verified_at 供 design next 的陈旧提示用）——
    # 完整 DDL 由 test_pool.py 的真 schema 测试罩着
    conn.execute("CREATE TABLE submissions (wq_alpha_id TEXT)")
    conn.execute(
        "CREATE TABLE pool_members (wq_alpha_id TEXT, platform_status TEXT,"
        " last_verified_at TEXT)"
    )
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
        (json.dumps({"sharpe": 1.62, "fitness": 1.13}), json.dumps([])),
    )
    conn.commit()
    conn.close()


def test_design_next_cli_wiring_external_candidate_in_top(run_env, capsys):
    """CLI→suggest 外部池接线端到端（双谱系轮 1 P2）：非空账本 + 缓存 →
    top 含「账本外新入场」候选；VECTOR 以 vec_avg 包装入场（PR3 后语义）。"""
    _seed_minimal_ledger(
        run_env, "group_rank(ts_rank(fake_ledger_main/close, 63), industry)"
    )
    _write_cache(run_env, [("fake_ext_m", "MATRIX"), ("fake_ext_v", "VECTOR")])
    code, _ = run_cli("design", "next")
    assert code == 0
    out = capsys.readouterr().out
    # 成对产出后占位的是**无分母腿**（同一字段两腿去重前排在前）
    assert "fake_ext_m（无分母对照腿·账本外新入场" in out
    # PR3 后 VECTOR 合法入场——以 vec_avg 包装形态（裸字段名不得出现）
    assert "vec_avg(fake_ext_v)" in out
    assert "fake_ext_v/close" not in out
    assert "VECTOR 聚合 1 个字段" in out
    assert "datafields 缓存 MATRIX 1 字段" in out


def test_design_next_cli_zero_matrix_notes_actual_types(run_env, capsys):
    """零 MATRIX 注记按实际类型分布（轮 2 复核：GROUP 等类型实存，无测试）。"""
    _write_cache(run_env, [("fake_g", "GROUP"), ("fake_s", "SYMBOL")])
    code, _ = run_cli("design", "next")
    assert code == 0
    out = capsys.readouterr().out
    assert "MATRIX 0 字段" in out
    assert "GROUP 1" in out and "SYMBOL 1" in out
    assert "全 VECTOR" not in out


def test_design_next_cli_matrix_only_no_vector_line(run_env, capsys):
    """M>0/V=0：源行报 MATRIX 计数、不出现 VECTOR 行、不自相矛盾
    （pr-ready P1 对角盲区：原 else 被换父输出「MATRIX 0（其余 MATRIX N）」）。"""
    _write_cache(run_env, [("fake_m", "MATRIX")])
    code, _ = run_cli("design", "next")
    assert code == 0
    out = capsys.readouterr().out
    assert "MATRIX 1 字段" in out
    # 无 VECTOR 来源行（头注的「VECTOR 聚合以 vec_avg 标注」措辞除外）
    assert "VECTOR 字段" not in out and "VECTOR 0" not in out
    assert "MATRIX 0" not in out


def test_design_next_cli_vector_only_source_line(run_env, capsys):
    """M=0/V>0：VECTOR 入场有独立来源行量化（原被换父后丢失）。"""
    _write_cache(run_env, [("fake_v", "VECTOR"), ("fake_g", "GROUP")])
    code, _ = run_cli("design", "next")
    assert code == 0
    out = capsys.readouterr().out
    assert "MATRIX 0 字段" in out  # 零 MATRIX 如实
    assert "VECTOR 1 字段（vec_avg 聚合入场）" in out


# --- epsilon 探索槽位（issue #32 PR2 拍板②：维度多样性） ---


def _ext_ds(**overrides):
    """字段→数据集映射样板：账本内两字段挂 fake_ds_seen，差集字段挂各数据集。"""
    base = {
        "fake_open": "fake_ds_seen",  # 账本已见（其数据集即已测）
        "fake_seen": "fake_ds_seen",
        "fake_ext_a": "fake_ds_new",  # 未触数据集
        "fake_ext_b": "fake_ds_seen",  # 已测数据集的新字段
    }
    base.update(overrides)
    return base


def test_epsilon_generated_prefers_untested_dataset():
    """epsilon 生成：未触数据集字段优先 + 强形态外形态 + kind/origin 正确。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(
        agg,
        external_fields=["fake_ext_a", "fake_ext_b"],
        external_datasets=_ext_ds(),
    )
    assert result.epsilon is not None
    e = result.epsilon
    assert e.kind == "epsilon"
    assert e.origin == "external"
    assert e.title.startswith("fake_ext_a")  # fake_ds_new 未触优先
    assert "fake_ds_new" in e.title
    # 强形态外：无 close 分母（裸形态），非 group_rank 包裹
    assert "/close" not in e.expression
    assert "group_rank(" not in e.expression
    assert e.verdict == "unknown"
    assert e.sharpe_est is None


def test_epsilon_not_in_top_or_rejected():
    """epsilon 不进 top-N 排序竞争（独立字段保底）——top/rejected 均无它。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(
        agg, top_n=10, external_fields=["fake_ext_a"], external_datasets=_ext_ds()
    )
    assert result.epsilon is not None
    assert result.epsilon not in result.top
    assert result.epsilon not in result.rejected
    assert not [s for s in result.top if s.kind == "epsilon"]


def test_epsilon_form_avoids_tested_combination():
    """形态维：账本已测 (zscore, None) 时选 rank 变体（避开已测组合）。"""
    agg = _agg(
        _row("fake_seen", None, "zscore", 63, sharpe=1.0),  # (zscore, None) 已测
        _row("fake_open", "close", "rank", 63, sharpe=1.9),
        _row("fake_open", "close", "rank", 252, sharpe=2.5, annotation="forbidden"),
    )
    result = suggest.suggest(
        agg, external_fields=["fake_ext_a"], external_datasets=_ext_ds()
    )
    e = result.epsilon
    assert e is not None
    assert "ts_rank(fake_ext_a, 252)" in e.expression  # rank 变体接棒


def test_epsilon_tested_dataset_only_fields_still_generated():
    """差集只有已测数据集字段时仍生成（数据集距离降级，字段维度仍在）。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(
        agg,
        external_fields=["fake_ext_b"],
        external_datasets=_ext_ds(),
    )
    assert result.epsilon is not None
    assert "已测数据集的新字段" in result.epsilon.title


def test_epsilon_ghost_defers_to_next_field():
    """幂等撞车顺延：首选字段的表达式已登记 → 试下一字段（幽灵同防线）。"""
    agg = _ledger_with_one_open_family()
    # 形态避让：账本已测 (zscore, None)（fake_seen 格）→ 首选 rank 变体；
    # 双层顺延（codex/deepseek 轮 1）：字段顺延先于形态降级
    known = {"ts_rank(fake_ext_a, 252)", "ts_zscore(fake_ext_a, 126)"}
    result = suggest.suggest(
        agg,
        known_expressions=known,
        external_fields=["fake_ext_a", "fake_ext_b"],
        external_datasets=_ext_ds(),
    )
    e = result.epsilon
    assert e is not None
    assert e.title.startswith("fake_ext_b")  # 同形态内顺延到次选字段


def test_epsilon_all_ghosts_returns_none_with_note():
    """差集在全部形态下全撞幂等 → None + 如实注记（双层顺延后仍不静默）。"""
    agg = _ledger_with_one_open_family()
    # 双层顺延（codex/deepseek 轮 1）：两种形态都堵才全撞
    known = {
        "ts_rank(fake_ext_a, 252)",
        "ts_rank(fake_ext_b, 252)",
        "ts_zscore(fake_ext_a, 126)",
        "ts_zscore(fake_ext_b, 126)",
    }
    result = suggest.suggest(
        agg,
        known_expressions=known,
        external_fields=["fake_ext_a", "fake_ext_b"],
        external_datasets=_ext_ds(),
    )
    assert result.epsilon is None
    assert any("epsilon 槽位未生成" in n for n in result.notes)


def test_epsilon_requires_both_inputs():
    """只传 external_fields 不传 datasets → 不生成（两输入齐才打分）。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(agg, external_fields=["fake_ext_a"])
    assert result.epsilon is None


def test_epsilon_input_validation():
    agg = _ledger_with_one_open_family()
    with pytest.raises(ValueError, match="external_datasets"):
        suggest.suggest(
            agg,
            external_fields=["f"],
            external_datasets=["not", "a", "dict"],
        )


def test_render_epsilon_section_independent():
    """渲染：epsilon 独立成节（保底·不参与排序竞争），行渲染与 top 同构。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(
        agg, external_fields=["fake_ext_a"], external_datasets=_ext_ds()
    )
    text = suggest.render_suggestions(
        result, top_n=3, built_at="t", sources_desc="测试源"
    )
    assert "## epsilon 探索位（保底 · 不参与排序竞争）" in text
    assert "信息增益" in text


def test_design_next_cli_epsilon_section_present(run_env, capsys):
    """CLI 端到端：缓存（带数据集映射）+ 非空账本 → epsilon 节出现。"""
    _seed_minimal_ledger(
        run_env, "group_rank(ts_rank(fake_ledger_main/close, 63), industry)"
    )
    _write_cache(run_env, [("fake_ext_m", "MATRIX"), ("fake_ext_v", "VECTOR")])
    code, _ = run_cli("design", "next")
    assert code == 0
    out = capsys.readouterr().out
    assert "## epsilon 探索位" in out
    assert "fake_ext_m" in out[out.index("## epsilon") :]  # 出现在该节内


def test_epsilon_non_atomic_filtered():
    """epsilon 原子闸（sibling P1/boundary P2-1 双中）：非原子串不得从
    epsilon 侧入场（与 field 路线同一条闸）。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(
        agg,
        external_fields=["vec_avg(x)*y", "f_ok"],
        external_datasets={"vec_avg(x)*y": "fake_ds_new", "f_ok": "fake_ds_new"},
    )
    e = result.epsilon
    assert e is not None
    assert e.title.startswith("f_ok")


def test_epsilon_all_non_atomic_no_generation():
    """差集全非原子 → 不生成 + 如实注记（无自相矛盾）。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(
        agg,
        external_fields=["vec_avg(x)*y"],
        external_datasets={"vec_avg(x)*y": "fake_ds_new"},
    )
    assert result.epsilon is None
    assert any("均无数据集映射或均非原子" in n for n in result.notes)


def test_epsilon_form_library_exhausted_notes_honest():
    """形态库全撞已测组合 → 退回 FORMS[0] + 如实注记（不静默失真）。"""
    agg = _agg(
        _row("fake_seen", None, "zscore", 63, sharpe=1.0),  # (zscore, None) 已测
        _row("fake_seen2", None, "rank", 252, sharpe=1.0),  # (rank, None) 已测
        _row("fake_open", "close", "rank", 63, sharpe=1.9),
        _row("fake_open", "close", "rank", 252, sharpe=2.5, annotation="forbidden"),
    )
    result = suggest.suggest(
        agg,
        external_fields=["fake_ext_a"],
        external_datasets={"fake_ext_a": "fake_ds_new", "fake_open": "fake_seen_ds"},
    )
    e = result.epsilon
    assert e is not None
    assert "ts_zscore(fake_ext_a, 126)" in e.expression  # 退用已测变体
    # 候选文案如实标注退用（不再依赖全局注记——codex 轮 1 P2-2）
    assert "退用已测变体" in e.hypothesis
    assert "同形" in e.verdict_lines[1]


def test_epsilon_dataset_empty_string_rejected():
    """入口校验：dataset 值空串拒（渲染悬挂空格防线）。"""
    agg = _ledger_with_one_open_family()
    with pytest.raises(ValueError, match="external_datasets"):
        suggest.suggest(agg, external_fields=["f"], external_datasets={"f": ""})


def test_epsilon_form_defer_when_primary_form_all_ghosts():
    """形态降级顺延：首选形态全字段撞 → 降次选形态构造（保底位不消失）。"""
    agg = _ledger_with_one_open_family()
    # rank 形态（避让序首选）两字段全撞；zscore 形态未堵 → 降级用它
    known = {"ts_rank(fake_ext_a, 252)", "ts_rank(fake_ext_b, 252)"}
    result = suggest.suggest(
        agg,
        known_expressions=known,
        external_fields=["fake_ext_a", "fake_ext_b"],
        external_datasets=_ext_ds(),
    )
    e = result.epsilon
    assert e is not None
    assert "ts_zscore(fake_ext_a, 126)" in e.expression


def test_epsilon_title_carries_external_tag():
    """epsilon title 带 EXTERNAL_TAG（codex 轮 1 P2-1：PR1 检索规则统一——
    按 title 识别外部候选的消费者不漏 epsilon）。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(
        agg, external_fields=["fake_ext_a"], external_datasets=_ext_ds()
    )
    assert suggest.EXTERNAL_TAG in result.epsilon.title


def test_epsilon_render_position_after_top():
    """渲染位置性断言（deepseek 轮 1 P3-4：epsilon 表达式须出现在节标题之后）。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(
        agg, external_fields=["fake_ext_a"], external_datasets=_ext_ds()
    )
    text = suggest.render_suggestions(
        result, top_n=3, built_at="t", sources_desc="测试源"
    )
    idx_section = text.index("## epsilon 探索位")
    assert text.index(result.epsilon.expression) > idx_section


def test_epsilon_all_without_dataset_mapping_notes():
    """差集字段有、数据集映射全缺 → 不生成 + 注记半句「均无数据集映射」。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(agg, external_fields=["f_no_map"], external_datasets={})
    assert result.epsilon is None
    assert any("均无数据集映射" in n for n in result.notes)


# --- VECTOR 聚合入场（issue #32 PR3：vec_avg 通用语法，先验 anl4_buy） ---


def test_aggregated_field_grammar():
    """聚合原子文法：vec_avg(纯原子) 恰一层；嵌套/复合/空参不认（不猜）。"""
    from afm.design_space import is_aggregated_field, is_atomic_or_aggregated

    assert is_aggregated_field("vec_avg(anl4_buy)")
    assert is_aggregated_field("vec_avg(f_x1)")
    assert not is_aggregated_field("vec_avg(vec_avg(x))")  # 嵌套拒
    assert not is_aggregated_field("vec_avg(a,b)")  # 逗号拒
    assert not is_aggregated_field("vec_avg()")  # 空参拒
    assert not is_aggregated_field("vec_avg(a)*b")  # 复合拒
    assert not is_aggregated_field("vec_avg(a-b)")
    assert is_atomic_or_aggregated("est_eps")
    assert is_atomic_or_aggregated("vec_avg(est_eps)")


def test_vec_avg_expression_parses_roundtrip():
    """表达式构造含聚合算子的合法性：构造 → design_space 解析器 roundtrip
    （issue 完成标准逐字——field=vec_avg(x)/denominator=close 精确解析回）。"""
    from afm.design_space import parse_expression

    expr = suggest._component_expression(
        "vec_avg(anl4_buy)", "close", "rank", 63, "industry"
    )
    parsed = parse_expression(expr)
    assert len(parsed.components) == 1 and not parsed.unparsed
    c = parsed.components[0]
    assert c.field == "vec_avg(anl4_buy)"
    assert c.denominator == "close"
    assert c.op == "rank" and c.window == 63 and c.group == "industry"


def test_vector_fields_join_field_route():
    """VECTOR 入场：vec_avg 包装表达式 + title 标注 + unknown 判读 + origin。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(
        agg, top_n=10, external_vector_fields=["fake_vec_a", "fake_vec_b"]
    )
    vecs = [s for s in result.top if s.title.startswith("vec_avg(")]
    assert {s.field_pair_key for s in vecs} == {
        "vec_avg(fake_vec_a)",
        "vec_avg(fake_vec_b)",
    }
    # 成对产出：每条候选按腿选（无分母腿的表达式没有 `/close`）
    v = next(s for s in vecs if s.field_leg == suggest.LEG_WITH_DENOMINATOR)
    assert "VECTOR 聚合" in v.title
    assert "vec_avg(fake_vec_a)/close" in v.expression
    assert v.verdict == "unknown" and v.origin == "external"
    assert v.group == suggest.EXTERNAL_DEFAULT_GROUP
    assert any("VECTOR 聚合 2 个字段已并入" in n for n in result.notes)


def test_vector_fields_difference_against_seen():
    """VECTOR 差集自动算：账本已见字段（含曾以 vec_avg 形态入账的）不再入场。"""
    agg = _agg(
        _row("vec_avg(fake_seen_vec)", "close", "rank", 63, sharpe=1.9),
        _row("fake_open", "close", "rank", 63, sharpe=1.9),
        _row("fake_open", "close", "rank", 252, sharpe=2.5, annotation="forbidden"),
    )
    result = suggest.suggest(
        agg, top_n=10, external_vector_fields=["fake_seen_vec", "fake_vec_new"]
    )
    vecs = [s for s in result.top if s.title.startswith("vec_avg(")]
    # fake_seen_vec 已以 vec_avg 形态入账（seen_fields 含 vec_avg(fake_seen_vec)）
    assert {s.field_pair_key for s in vecs} == {"vec_avg(fake_vec_new)"}


def test_vector_non_atomic_inner_filtered():
    """VECTOR 内层必须纯原子：嵌套/复合字段名不入场（不猜）。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(agg, top_n=10, external_vector_fields=["a*b", "f_ok"])
    vecs = [s for s in result.top if s.title.startswith("vec_avg(")]
    assert {s.field_pair_key for s in vecs} == {"vec_avg(f_ok)"}


def test_vector_input_validation():
    agg = _ledger_with_one_open_family()
    with pytest.raises(ValueError, match="external_vector_fields"):
        suggest.suggest(agg, external_vector_fields="fake_str")
    with pytest.raises(ValueError, match="external_vector_fields"):
        suggest.suggest(agg, external_vector_fields=["ok", 1])


def test_rebuildable_accepts_aggregated_rows():
    """账本 vec_avg 行可重建（_rebuildable 认聚合原子）——开族判定不误报。"""
    row = design_space.AggRow(
        field="vec_avg(fake_vec)",
        denominator="close",
        op="rank",
        window=63,
        group="industry",
        neutralization="INDUSTRY",
        direction=1,
        n_tested=1,
        best_sharpe=1.9,
        best_fitness=None,
        self_corr=None,
        annotation="tested",
        sources={"ledger"},
    )
    assert suggest._rebuildable(row)


def test_vector_ghost_filtered_by_known():
    """VECTOR 候选同样过幂等闸（G13 幽灵防线对聚合形态生效）。"""
    agg = _ledger_with_one_open_family()
    # 成对产出后**两条腿都要登记**：幂等闸按**完整表达式**判，只登记有分母腿的话
    # 无分母腿仍是新表达式、会照常入池——那测的就不是「已登记的不再出现」了。
    known = {
        "group_rank(ts_rank(vec_avg(fake_vec_a)/close, 63), industry)",
        "group_rank(ts_rank(vec_avg(fake_vec_a), 63), industry)",
    }
    result = suggest.suggest(
        agg, top_n=10, known_expressions=known, external_vector_fields=["fake_vec_a"]
    )
    assert not [s for s in result.top if "fake_vec_a" in s.title]
    assert any("幂等冲突" in n for n in result.notes)


def test_aggregated_form_has_representative_seat_in_top():
    """聚合形态保底代表位（PR3 实测发现：真库几十个账本内 field 候选把
    1385 个 vec_avg 全挤出 top-N——新形态维必须在建议里可见）。"""
    agg = _agg(
        _row("fake_ledger_a", None, "zscore", 63, sharpe=1.0),
        _row("fake_ledger_b", None, "zscore", 63, sharpe=1.0),
        _row("fake_open", "close", "rank", 63, sharpe=1.9),
        _row("fake_open", "close", "rank", 252, sharpe=2.5, annotation="forbidden"),
    )
    # 多个账本内 field 候选在排序上全部先于 external VECTOR
    result = suggest.suggest(agg, top_n=3, external_vector_fields=["fake_vec_a"])
    top_titles = [s.title for s in result.top]
    assert len(top_titles) == 3
    assert any(t.startswith("vec_avg(") for t in top_titles)  # 保底位
    # 其余位仍是类型代表/全局序——保底位不挤占 window/mixture 代表
    kinds = {s.kind for s in result.top}
    assert "field" in kinds


# --- PR3 pr-ready 三路审计修复的钉子测试 ---


def _full_kinds_agg():
    """三类代表齐全的账本（pr-ready P1 复现场景：mixture 可生成）。"""
    return _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9, sc=0.5),
        _row("fake_open", "close", "rank", 252, sharpe=2.5, annotation="forbidden"),
        _row("fake_orth", "fake_avg", "zscore", 126, group="subindustry", sharpe=1.6),
        _row("fake_seen", None, "zscore", 63, sharpe=1.0),
    )


def test_aggregated_seat_survives_full_kinds_top3():
    """保位预算（P1 四路同中）：三类代表齐全 + 缺省 top=3 → 聚合位仍可见
    （占末位顶替全局序最末代表——信息增益：新形态维 > 又一个同类字段）。"""
    agg = _full_kinds_agg()
    result = suggest.suggest(agg, top_n=3, external_vector_fields=["fake_vec_a"])
    titles = [s.title for s in result.top]
    assert len(titles) == 3
    assert any(t.startswith("vec_avg(") for t in titles)
    # 被顶替的是 field 普通代表（fake_seen），mixture/window 代表保住
    kinds = [s.kind for s in result.top]
    assert "mixture" in kinds and "window" in kinds


def test_ledger_aggregated_row_gets_close_first_test():
    """账本内聚合闸（P2）：vec_avg(x) 行只测过裸 zscore → close+rank 首测
    候选可达（原 is_atomic_field 把它挡在两头 unreachable）。"""
    agg = _agg(
        _row("vec_avg(fake_ledger_vec)", None, "zscore", 63, sharpe=1.0),
        _row("fake_open", "close", "rank", 63, sharpe=1.9),
        _row("fake_open", "close", "rank", 252, sharpe=2.5, annotation="forbidden"),
    )
    result = suggest.suggest(agg, top_n=10)
    target = [
        s for s in result.top if s.title.startswith("vec_avg(fake_ledger_vec)/close")
    ]
    assert target, "账本内聚合字段的 close 首测候选应可达"
    assert target[0].origin == "ledger"


def test_vector_pool_skips_matrix_intersection():
    """MATRIX∩VECTOR 交集跳过（boundary P3）：同字段传两池不双构造。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(
        agg,
        top_n=10,
        external_fields=["both_f", "fake_ext_m"],
        external_vector_fields=["both_f", "fake_vec_a"],
    )
    # both_f 只以裸形态入场（MATRIX 侧），不产 vec_avg(both_f)
    assert not [s for s in result.top if s.title.startswith("vec_avg(both_f)")]
    assert any(s.title.startswith("both_f/") for s in result.top)


def test_vector_empty_list_notes_difference_empty():
    """VECTOR tri-state：[] 差集空 → 如实注记（不与 None 塌缩）。"""
    agg = _ledger_with_one_open_family()
    result = suggest.suggest(agg, external_vector_fields=[])
    assert any("VECTOR 差集为空" in n for n in result.notes)


def test_ghost_notes_folded_to_top_n():
    """幽灵注记折计数（pr-ready 三路同点）：全幽灵 5 条 → 明细限 top_n + 折计数。"""
    agg = _ledger_with_one_open_family()
    ghosts = {
        f"group_rank(ts_rank(vec_avg(v{i})/{suggest.STRONG_DENOMINATOR}, 63), industry)"
        for i in range(5)
    }
    result = suggest.suggest(
        agg,
        top_n=3,
        known_expressions=ghosts,
        external_vector_fields=[f"v{i}" for i in range(5)],
    )
    detail = [n for n in result.notes if n.startswith("已排除")]
    folded = [n for n in result.notes if "幂等冲突候选略" in n]
    assert len(detail) == 3  # 明细限 top_n
    assert folded and "2 条" in folded[0]


def test_aggregated_seat_not_duplicated_when_field_rep_is_agg():
    """field 代表已是聚合形态 → 不另抓第二个 vec 顶掉它（deepseek 轮 1 P2：
    那是「又一个同类字段」不是保底）。"""
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9, sc=0.5),
        _row("fake_main", "close", "rank", 252, sharpe=2.5, annotation="forbidden"),
        _row("fake_orth", "close", "rank", 63, sharpe=1.6, sc=0.55),
        _row("fake_orth", "close", "rank", 252, sharpe=2.0, annotation="forbidden"),
    )
    result = suggest.suggest(
        agg,
        top_n=3,
        external_vector_fields=["fake_vec_a", "fake_vec_b", "fake_vec_c"],
    )
    vecs_in_top = [s for s in result.top if s.title.startswith("vec_avg(")]
    assert len(vecs_in_top) == 1
    assert vecs_in_top[0].title.startswith("vec_avg(fake_vec_a)")  # 全局序最前


def test_small_top_keeps_aggregated_visible():
    """小上限（top_n=1/2）聚合可见性例外（双谱系轮 1 同中 P1）：top 全为
    纯 MATRIX 开族且池中有聚合候选 → 末位让给聚合候选。fixture 用只在非
    close 分母出现过的账本字段（origin=ledger 排前——deepseek 轮 2 P2：
    原fixture non_fail 仅 vec 一条，例外分支永不执行，守护空转）。"""
    agg = _agg(
        _row("fake_ledger", "sales", "rank", 63, sharpe=1.5),
    )
    # 对照：无 VECTOR 时 ledger field 占 top-1（成对后占位的是**无分母腿**）
    r0 = suggest.suggest(agg, top_n=1)
    assert r0.top[0].field_pair_key == "fake_ledger"
    assert r0.top[0].field_leg == suggest.LEG_NO_DENOMINATOR
    # 有 VECTOR 时例外分支触发：ledger field 让位给聚合候选
    r1 = suggest.suggest(agg, top_n=1, external_vector_fields=["fake_vec_a"])
    assert r1.top[0].title.startswith("vec_avg(")
    r2 = suggest.suggest(agg, top_n=2, external_vector_fields=["fake_vec_a"])
    # deepseek 轮 3 P3：钉住前置排序（ledger 先于 vec）——例外分支的必要性
    # 依赖此序，未来排序层级重排若破坏它，本测试不空转。
    # 成对产出后按**字段**去重再看顺序：top-2 现在是同一字段的两条腿。
    assert list(dict.fromkeys(s.field_pair_key for s in r2.top)) == [
        "fake_ledger",
        "vec_avg(fake_vec_a)",
    ]


def test_small_top_no_agg_swap_when_mixture_present():
    """小上限例外不越权：top 含 mixture/window（有据候选）时不让位——
    全局最优优先（codex 轮 2 哲学），聚合可见性只在「全为同类开族」时生效。"""
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9, sc=0.5),
        _row("fake_open", "close", "rank", 252, sharpe=2.5, annotation="forbidden"),
        _row("fake_orth", "fake_avg", "zscore", 126, group="subindustry", sharpe=1.6),
    )
    result = suggest.suggest(agg, top_n=1, external_vector_fields=["fake_vec_a"])
    assert result.top[0].kind == "mixture"  # 有据候选不让位


# --- 嵌套字段可重建（issue #45 PR-B）---


def test_rebuildable_accepts_nested_field_without_denominator():
    """字段位一层嵌套 + 无分母 → 可重建（拼回去解析器读得回）。"""
    row = design_space.AggRow(
        field="ts_delta(fake_a/fake_b,63)",
        denominator=None,
        op="rank",
        window=126,
        group="industry",
        neutralization="INDUSTRY",
        direction=1,
        n_tested=1,
        best_sharpe=1.47,
        best_fitness=None,
        self_corr=None,
        annotation="tested",
        sources={"legacy"},
    )
    assert suggest._rebuildable(row)
    expr = suggest._component_expression(
        row.field, row.denominator, row.op, row.window, row.group
    )
    back = design_space.parse_expression(expr)
    assert not back.unparsed
    assert back.components[0].field == row.field


def test_rebuildable_rejects_nested_field_with_denominator():
    """嵌套字段**带分母**不可重建——文法没放行该形态，放行就会生成读不回的候选。"""
    assert not design_space.is_nested_ts_field("ts_delta(fake_a,63)/close")
    assert not suggest._rebuildable(
        design_space.AggRow(
            field="ts_delta(fake_a,63)",
            # 分母非 None：即便字段本身匹配嵌套文法也不放行
            denominator="close",
            op="rank",
            window=126,
            group="industry",
            neutralization="INDUSTRY",
            direction=1,
            n_tested=1,
            best_sharpe=1.4,
            best_fitness=None,
            self_corr=None,
            annotation="tested",
            sources={"legacy"},
        )
    )


def test_nested_field_reaches_suggestion_end_to_end():
    """嵌套字段必须在 suggest() 链路上真的被选中（轮 4 deepseek P3）。

    属性式护栏（test_every_suggestion_expression_roundtrips）的 fixture 里
    嵌套行从不入选（mixture 一次只产一条、取最强主体），所以那条护栏对嵌套
    路径是空转。这里把嵌套格设成最强主体，逼它走完整条构造链。
    """
    agg = _agg(
        _row(
            "ts_delta(fake_a/fake_b,63)",
            None,
            "rank",
            126,
            sharpe=2.4,
            sc=0.4,  # 嵌套字段做主体（可稀释）
        ),
        _row("fake_ortho", "fake_avg", "zscore", 126, group="subindustry", sharpe=1.6),
    )
    result = suggest.suggest(agg, top_n=5)
    mixes = [s for s in result.top if s.kind == "mixture"]
    assert len(mixes) == 1, "嵌套格没被选为主体——覆盖仍是空转"
    assert "ts_delta(fake_a/fake_b,63)" in mixes[0].expression
    parsed = design_space.parse_expression(mixes[0].expression)
    assert not parsed.unparsed and len(parsed.components) == 2


def test_mixture_restricted_to_same_direction():
    """跨方向不混合（issue #45 PR-A 评审 P1）。

    推演模型是符号盲的（ρ_ab/ρ_bc 先验常量、ρ_ac 取实测最大值不带符号），
    `-A+B` 与 `-A-B` 会算出同一个数——跨方向混合产出的是无法解释的推演值。
    """
    agg = _agg(
        _row("fake_main", "close", "rank", 63, direction=-1, sharpe=1.9, sc=0.75),
        _row("fake_ortho", "fake_avg", "zscore", 126, sharpe=1.6),  # 正向 → 不合格
    )
    assert not [s for s in suggest.suggest(agg).top if s.kind == "mixture"]


def test_mixture_canonical_sign_joining():
    """符号归连接符：`-0.7*A-0.3*B`，不是 `-0.7*A+-0.3*B`（评审 P2）。

    后者本仓读得回，但是非规范写法，贴进 WQ 的 Fast Expression 是否接受
    本仓无证据可判——不拿无依据的形态去赌。
    """
    agg = _neg_mixture_pair()
    mixes = [s for s in suggest.suggest(agg).top if s.kind == "mixture"]
    assert len(mixes) == 1
    e = mixes[0].expression
    assert "+-" not in e and "-+" not in e
    assert e.startswith("-")


def test_every_suggestion_expression_roundtrips():
    """属性式护栏（评审 P2）：suggest() 产出的**每一条**表达式都必须无残件。

    逐构造点断言会漏（P1「`0.7*-A` 读不回」正是漏在构造点之外的拼接上）——
    这一条覆盖 window/mixture/field/epsilon 四路 + top/rejected/epsilon 三个
    输出面，任何新增构造点自动入网。

    fixture 特意让**取反格**做最强主体：mixture 一次只产一条（取最强主体），
    正向主体打头时带符号的拼接路径根本走不到——那样这条护栏就是空转
    （元级教训：守护测试钉不住自己没跑到的分支）。

    轮 3 codex P2 又抓出第二层空转：只传 `external_vector_fields` 时 epsilon
    必为 None、也没有 FAIL 候选，`rejected` 恒空——号称覆盖四路三面其实只跑到
    一路。现补齐外部字段/数据集映射（epsilon 用）并断言四路 + 三个输出面**都
    真的出现**，任一路径坏掉即红。
    """
    agg = _agg(
        _row("fake_main", "close", "rank", 63, sharpe=1.9, fitness=1.3, sc=0.5),
        _row("fake_main", "close", "rank", 252, sharpe=2.5, annotation="forbidden"),
        # 取反主体最强 → mixture 选它 → 走带符号拼接
        _row("fake_neg", "close", "rank", 63, direction=-1, sharpe=2.6, sc=0.5),
        _row(
            "fake_orth_neg",
            "fake_avg",
            "zscore",
            126,
            group="subindustry",
            direction=-1,
            sharpe=1.9,
        ),
        _row(
            "ts_delta(fake_a/fake_b,63)",
            None,
            "rank",
            126,
            sharpe=1.47,
            sc=0.4,
        ),
        _row("fake_ortho", "fake_avg", "zscore", 126, group="subindustry", sharpe=1.6),
        # FAIL 候选：族内实测 SELF_CORR 超线 → 进 rejected 面
        _row("fake_fail", "close", "rank", 63, sharpe=1.9, sc=0.75),
        _row("fake_fail", "close", "rank", 252, sharpe=2.5, annotation="forbidden"),
    )
    result = suggest.suggest(
        agg,
        top_n=10,
        external_fields=["fake_ext_a", "fake_ext_b"],
        external_datasets={"fake_ext_a": "ds1", "fake_ext_b": "ds2"},
        external_vector_fields=["fake_vec_a", "fake_vec_b"],
    )
    produced = [*result.top, *result.rejected]
    if result.epsilon is not None:
        produced.append(result.epsilon)
    # 四个构造路径都真的跑到了（空转护栏的正面断言）。
    # **三个输出面分别断言**（轮 4 codex P2）：只断言 kinds 的并集不够——
    # 若回归让所有候选都判 FAIL，`top` 会空而 `rejected` 仍带 window/mixture/
    # field、epsilon 仍在，并集断言照样过。故逐面钉住。
    assert result.top, "top 面为空——全部候选被判 FAIL 了？"
    assert {"window", "mixture", "field"} <= {s.kind for s in result.top}
    assert result.rejected, "rejected 面为空——FAIL 路径没跑到"
    assert [s.kind for s in result.rejected] == ["window"], "rejected 面内容变了"
    assert result.epsilon is not None and result.epsilon.kind == "epsilon"
    for s in produced:
        parsed = design_space.parse_expression(s.expression)
        assert not parsed.unparsed, f"[{s.kind}] 产出读不回：{s.expression}"
        assert parsed.components, f"[{s.kind}] 产出无组件：{s.expression}"


def test_overlap_note_distinguishes_opposite_direction():
    """渲染出去的重叠提示必须区分同向「必撞」与反向「可能撞」（轮 3 P2）。

    前提（平台按 |ρ| 判）未验证——放进渲染文案的必须是假设口吻，不能是事实
    陈述句。轮 2 只把限定写进 docstring、没进渲染文本，是同一种病的复发。

    构造（要精确命中 exact 分支）：正号族在 63 窗是禁区格，负号族只测过 252 窗
    → 负号族提出 63 窗候选时，禁区集合里确有「同窗同形态同设置」的正号格。
    """
    agg = _agg(
        _row(
            "fake_main",
            "close",
            "rank",
            63,
            sharpe=2.5,
            annotation="forbidden",  # 正号、63 窗、禁区
        ),
        _row(
            "fake_main",
            "close",
            "rank",
            252,
            direction=-1,
            sharpe=1.9,
            sc=0.5,  # 负号族唯一实测格在 252 窗
        ),
    )
    result = suggest.suggest(agg, top_n=10)
    cands = [
        s for s in result.top if s.kind == "window" and s.expression.startswith("-")
    ]
    assert cands, "负号族没产出窗口候选——fixture 没命中要测的分支"
    note = next(s for s in cands if " × 63 " in s.title).overlap_note
    assert "相反方向" in note
    assert "未验证" in note  # 前提以假设口吻出现
    assert "必撞" not in note  # 反向不得宣称必撞


# --- issue #52：market 分组 / 无窗口形态 / 双序列的第二字段 ---


def test_rebuildable_rejects_non_atomic_second_field():
    """双序列的第二字段非原子 ⇒ 不可重建（拼回去有歧义，不猜）。"""
    ok = _row("fake_a", None, "corr", 5, second="fake_b")
    assert suggest._rebuildable(ok)
    bad = _row("fake_a", None, "corr", 5, second="fake_b/fake_c")
    assert not suggest._rebuildable(bad)


def test_component_expression_roundtrips_new_forms():
    """`_component_expression` 写出的三种新形态都读得回**同一个格**（#52）。

    往返是解析端与重建端共用的契约：market 包裹（写 `rank(X)`、不写
    `group_rank(X, market)`——解析端只认前者为 market 取值）· 无算子无窗口
    的裸信号体 · 双序列 ts_corr。任一侧独走都会破坏它。
    """
    cases = [
        (("fake_a", None, None, None, "market"), {"direction": -1}),
        (("fake_r", "close", "rank", 63, "market"), {}),
        (("fake_a", None, "corr", 5, "market"), {"second_field": "fake_b"}),
        (
            ("fake_a", None, "corr", 5, "industry"),
            {"second_field": "fake_b", "direction": -1},
        ),
    ]
    for args, kw in cases:
        expr = suggest._component_expression(*args, **kw)
        parsed = design_space.parse_expression(expr)
        assert not parsed.unparsed, expr
        field, denom, op, window, group = args
        c = parsed.components[0]
        assert (c.field, c.denominator, c.op, c.window, c.group) == (
            field,
            denom,
            op,
            window,
            group,
        )
        assert c.direction == kw.get("direction", 1)
        assert c.second_field == kw.get("second_field")


def test_overlap_note_handles_windowless_forbidden_cell():
    """window=None 的禁区格不崩 `_overlap_note`（#52 把 window 放宽为可空后可达）。

    删掉排序键里的 None 折 -1 → `sorted({None, 63})` 抛 TypeError，本测试必红。
    """
    cells = {
        "fake_x": [
            _row("fake_x", None, None, None, group="market", annotation="forbidden"),
            _row("fake_x", "close", "rank", 63, annotation="forbidden"),
        ]
    }
    note = suggest._overlap_note("fake_x", None, cells)
    assert "无窗口" in note and "63 窗" in note


def test_window_route_excludes_windowless_cells():
    """window=None 的格不进窗口路线——该路线按窗口锚定，混进一个没有窗口的格
    就会拿它去外推「窗口差异」。

    本测试钉的是 route_rows 的 op 过滤：`r.op == STRONG_OP` 既排除裸信号体
    格（op=None），也保证入选格必有窗口（解析端 ts_* 形态的 window 是必填）。
    """
    agg = _agg(
        _row("fake_a", "close", None, None, group="market", sharpe=1.9, fitness=1.3),
    )
    result = suggest.suggest(agg, top_n=3)
    # top 与 rejected 都要查：弱格会被判 FAIL 落进 rejected，只查 top 会漏
    assert not [s for s in result.top + result.rejected if s.kind == "window"]


def test_expand_known_forms_adds_canonical_forms():
    """幂等去重集并入**规范形**：同格的不同文本写法不许漏判（#52 评审 P1）。

    漏判的代价是重发等价候选 → 撞 `close_duplicate_alpha` 白烧预算
    （issue #8 实证）。本仓有两组同格异写：`group_rank(X, market)` /
    `rank(X)`（拍板二）、`ts_rank(-X, W)` / `-ts_rank(X, W)`（拍板④）。
    """
    known = {"group_rank(fake_a, market)", "ts_rank(-fake_b, 63)"}
    expanded = suggest.expand_known_forms(known)
    assert "rank(fake_a)" in expanded
    assert "-ts_rank(fake_b,63)" in expanded
    assert known <= expanded  # 原文照留，只增不减


def test_expand_known_forms_skips_multicomponent_and_weighted():
    """只并入**单组件且无显式权重**者——展开多组件/带权重的会让建议器
    **漏推**真正未测的形态，比漏判更坏（评审 P1 的修法边界）。"""
    known = {"0.7*fake_a+0.3*fake_b", "0.5*fake_c", "fake_d/fake_e"}
    expanded = suggest.expand_known_forms(known)
    assert "fake_a" not in expanded  # 混合式的组件不因此算"单独测过"
    assert "fake_c" not in expanded  # 带权重的单组件同理（去权重=另一条形态）
    assert "fake_d/fake_e" in expanded  # 顶层裸式解析不了，原文照留（不猜）


def test_signed_label_includes_second_field():
    """格标签纳入第二字段；带分母时负号加括号的既有可读性规则不变（#52）。"""
    assert suggest._signed_label(1, "fake_a", None) == "fake_a"
    assert suggest._signed_label(-1, "fake_a", None) == "-fake_a"
    assert suggest._signed_label(1, "fake_a", None, "fake_b") == "fake_a×fake_b"
    assert (
        suggest._signed_label(-1, "fake_a", "close", "fake_b")
        == "-(fake_a/close×fake_b)"
    )


def test_corr_component_label_reaches_mixture_title():
    """`ts_corr(X,Y,W)` 格作 mixture 主体时，标题必须带第二字段（issue #52）。

    不带第二字段的后果是**两条不同表达式共用一个标签**：`-fake_close` 会同时
    指向 `-rank(fake_close)` 与 `-ts_corr(fake_close, fake_vol, 5)`——#45 PR-A
    修掉「正反两版同题、人无法分辨」之后，同类漏项在新维度上复发。sibling
    审计还指出这不是理论窗口：真库已有满足 mixture 主体全部闸的 corr 格。
    """
    agg = _agg(
        _row("fake_close", None, "corr", 5, second="fake_vol", sharpe=1.9, sc=0.4),
        _row("fake_other", "close", "rank", 63, sharpe=1.5, sc=0.3),
    )
    result = suggest.suggest(agg, top_n=5)
    mixtures = [s for s in result.top + result.rejected if s.kind == "mixture"]
    assert mixtures, "mixture 路线没产出——fixture 没命中要测的分支"
    assert "fake_vol" in mixtures[0].title, mixtures[0].title


def test_market_anchor_produces_market_shaped_suggestion():
    """#52 V2（拿产出核、不拿代码核）：market 格当锚定时，field 路线产出的候选
    是 `rank(…)` 形态，而不是悄悄退回默认分组。

    #45 踩过「放宽后 `design next` 产出逐字不变」，而当时 V2 的措辞也是
    「能进建议器」——故这一条盯的是**产出的表达式形状**。
    """
    agg = _agg(
        _row(
            "fake_x",
            "cap",
            None,
            None,
            group="market",
            neut="SUBINDUSTRY",
            sharpe=1.4,
            fitness=1.0,
        ),
    )
    result = suggest.suggest(agg, top_n=5)
    field_sugs = [s for s in result.top + result.rejected if s.kind == "field"]
    assert field_sugs, "field 路线没产出——fixture 没命中要测的分支"
    assert any(s.group == "market" for s in field_sugs)
    assert any((s.expression or "").startswith("rank(") for s in field_sugs)


# --- 外层算子（issue #52 A 切片）---


def _parsed_agg(expr: str, **kw):
    """真解析链路（ResultRow → aggregate）取格——构造 outer_ops 的**解析真身**，
    不手工拼结构：往返闭环要测的正是「解析出的结构与写回的结构同形」。"""
    return design_space.aggregate(
        [
            design_space.ResultRow(
                expression=expr,
                neutralization=kw.get("neutralization", "INDUSTRY"),
                source="legacy",
                status="rejected",
                sharpe=kw.get("sharpe"),
                fitness=None,
                self_corr=None,
            )
        ]
    )


def test_outer_operator_enters_family_key():
    """外层算子进**族键**：外层算子格不去抬裸族的统计量（#52 §二 A「真污染」）。

    与 #45 PR-A 给族键加 direction 同型——族级统计量（best / SELF_CORR 借代 /
    fitness 比）会被路线当作「这个族有多强」的证据用。
    """
    outer = (("trade_when", None),)
    agg = _agg(
        _row("f", "close", "rank", 63, sharpe=2.5),
        _row("f", "close", "rank", 63, sharpe=0.6, outer=outer),
    )
    fams = suggest._families(agg)
    assert len(fams) == 2, "外层算子没进族键——两格会被当成一族"
    assert {k[3] for k in fams} == {"", suggest.outer_sort_key(outer)}


def test_outer_operator_rebuild_roundtrip():
    """可重建（拍板 Y）+ 往返闭环：写回的表达式被解析器读回**同一外层算子结构**。

    拍板 Y 的前提是「格代表形态族」——若写回的读不回同格，候选会漂到别的格上，
    预估就锚错了源。
    """
    expr = "trade_when(returns<0, group_rank(ts_rank(est_eps/close, 63), industry), -1)"
    agg, _ = _parsed_agg(expr, sharpe=1.2)
    row = next(iter(agg.values()))
    assert suggest._rebuildable(row)
    rebuilt = suggest._component_expression(
        row.field,
        row.denominator,
        row.op,
        row.window,
        row.group,
        direction=row.direction,
        second_field=row.second_field,
        outer_ops=row.outer_ops,
    )
    back = design_space.parse_expression(rebuilt)
    assert not back.unparsed, rebuilt
    assert len(back.components) == 1
    assert back.components[0].outer_ops == row.outer_ops


def test_outer_operator_composite_operand_not_rebuildable():
    """条件操作数是复合结构时**不可重建**：拼回有歧义，如实排除（不猜）。

    解析端已先拒（`_parse_operand` 的原子闸，见 design_space 侧的同名测试），
    故这里**手工构造** AggRow——该判据防的是绕过解析端的入口（存量格 / 手工
    输入的 AggRow）。两层各守一段：解析端「不猜」，重建端「不生成读不回的候选」。
    """
    cond = design_space.Condition(
        left=design_space.Operand(field="abs(x)"),
        cmp=">",
        right=design_space.Operand(field=None),
    )
    agg = _agg(_row("f", "close", "rank", 63, outer=(("trade_when", cond),)))
    row = next(iter(agg.values()))
    assert not suggest._rebuildable(row)


def test_outer_templates_cover_whitelist():
    """`_OUTER_TEMPLATES`（写回）与 `_OUTER_OPS`（解析白名单）键集必须一致。

    防的是「白名单加了第三个算子、写回表忘了加」——那种情况下
    `_component_expression` 会 KeyError（loud fail，好过静默生成错表达式），
    但错误要到运行时才暴露；本测试把它提前到测试期。
    """
    assert set(suggest._OUTER_TEMPLATES) == set(design_space._OUTER_OPS)


def test_hump_operator_rebuild_roundtrip():
    """hump 可重建且往返闭环（它无条件，只有数值阈值，阈值用代表值 0.01 写回）。"""
    agg, _ = _parsed_agg("hump(group_rank(ts_rank(est_eps/close, 63), industry), 0.02)")
    row = next(iter(agg.values()))
    assert row.outer_ops == (("hump", None),)
    assert suggest._rebuildable(row)
    rebuilt = suggest._component_expression(
        row.field,
        row.denominator,
        row.op,
        row.window,
        row.group,
        direction=row.direction,
        second_field=row.second_field,
        outer_ops=row.outer_ops,
    )
    back = design_space.parse_expression(rebuilt)
    assert not back.unparsed and back.components[0].outer_ops == row.outer_ops


def test_span_floor_lowers_window_lower_bound():
    """分布补偿（拍板一「格补记分布」的判读面）：外层算子格在同格内实测到过低值时，
    窗口路线的预估下界被压回它——否则 G20 反例随拍板 Y 的可重建搬进候选生成。

    构造即 G20 原形：同格（系数不进键 ⇒ 两个阈值同格）实测 1.75 与 −0.22。
    反证：删掉 `_span_floor` 的使用点，本断言的 est[0] 会变回 1.75×0.7≈1.22。
    """

    def _g20(threshold: str, sharpe: float):
        return design_space.ResultRow(
            expression=(
                f"trade_when(adv20>{threshold}*ts_mean(adv20,20), "
                "group_rank(ts_rank(f/close,63),industry), -1)"
            ),
            neutralization="INDUSTRY",
            source="legacy",
            status="rejected",
            sharpe=sharpe,
            fitness=None,
            self_corr=None,
        )

    agg, _ = design_space.aggregate([_g20("1.0", 1.75), _g20("1.3", -0.22)])
    # 前提自检：两个阈值确实落**同一格**（系数不进键），否则下面测的不是跨度
    assert len(agg) == 1, "两个阈值没落同格——分布补偿的前提不成立"
    assert next(iter(agg.values())).sharpe_min == pytest.approx(-0.22)
    result = suggest.suggest(agg, top_n=5)
    cands = [s for s in result.top + result.rejected if s.kind == "window"]
    assert cands, "窗口路线没产出——fixture 没命中要测的分支"
    est = next(s.sharpe_est for s in cands if "126" in s.title)
    assert est is not None
    assert est[0] == pytest.approx(-0.22), "下界没被同格实测最低值压回"


def test_span_floor_ignores_cells_without_outer_operator():
    """范围限定：**无外层算子**的格即使同格多值也不触发分布补偿。

    那是 `best_*` 的既有语义近似（issue #23 已拍板、属另一次设计）；本切片的
    靶子只有「系数/阈值/退出值不进键」这一条。真库实测依据：不限定范围会波及
    57/130 个族（其中 `est_eps` 族 best 2.50 会被压到 0.51——那条是另一条
    多组件表达式的指标，不是该格的参数变体）。
    """
    agg = _agg(
        _row("f", "close", "rank", 63, sharpe=1.75, sharpe_min=0.5),
    )
    result = suggest.suggest(agg, top_n=5)
    cands = [s for s in result.top + result.rejected if s.kind == "window"]
    assert cands, "窗口路线没产出——fixture 没命中要测的分支"
    est = next(s.sharpe_est for s in cands if "126" in s.title)
    assert est is not None
    assert est[0] == pytest.approx(1.75 * suggest.WINDOW_DISCOUNT[0])


def test_mixture_span_floor_only_applies_to_outer_cells():
    """**P1**（三源同点：谱系 A、谱系 B、sibling）：mixture 的分布补偿与 window
    路线同规——只对**有外层算子**的格启用。

    不修的话，无外层标的多组件格（成因 (b)，issue #23 已拍板、属另一次设计）
    会被一并压低：裸格 best 2.5 / min 0.0 会把混合下界从 ≈1.5 拖到 ≈0.45，
    正是 board 上量过、已决定不要的过头补偿。
    """
    agg = _agg(
        # main：无外层算子，跨度大（成因 (b)）
        _row("main_f", "close", "rank", 63, sharpe=2.5, sharpe_min=0.0, sc=0.5),
        _row("orth_f", "close", "rank", 63, sharpe=1.5, sc=0.5),
    )
    result = suggest.suggest(agg, top_n=5)
    mixes = [s for s in result.top + result.rejected if s.kind == "mixture"]
    assert mixes, "mixture 路线没产出——fixture 没命中要测的分支"
    est = mixes[0].sharpe_est
    assert est is not None
    assert est[0] >= 1.5, f"下界被无关格的 sharpe_min 压低：{est}"


def test_overlap_note_distinguishes_outer_operator():
    """**P1**（三源同点）：`_overlap_note` 比 `outer_ops`——外层候选与裸禁区格
    不是同一表达式（平台 SELF_CORR 对象不同），不 +比会误报「必撞」。"""
    forbidden = {
        "x": [
            _row(
                "x",
                "close",
                "rank",
                63,
                group="industry",
                neut="INDUSTRY",
                annotation="forbidden",
            )
        ]
    }
    note = suggest._overlap_note(
        "x",
        63,
        forbidden,
        op="rank",
        denominator="close",
        group="industry",
        neutralization="INDUSTRY",
        direction=1,
        outer_ops=(("hump", None),),
    )
    assert "必撞" not in note, note
    assert "禁区" in note


def test_window_hypothesis_declares_representative_values():
    """**P1**（谱系 A/B 同点）：外层算子格的候选假设必须声明「参数是形态代表」。

    系数/常数/退出值/阈值不进键 ⇒ 写回的是形态代表（退出值 −1、阈值 0.01、
    条件常数 0），不是实测过的那条。`_rebuildable` 与 `_component_expression`
    的 docstring 都承诺要标注——本测试钉住承诺落地。
    """
    agg, _ = _parsed_agg(
        "trade_when(returns<0, group_rank(ts_rank(f/close, 63), industry), -1)",
        sharpe=1.8,
    )
    result = suggest.suggest(agg, top_n=5)
    wins = [s for s in result.top + result.rejected if s.kind == "window"]
    assert wins, "窗口路线没产出——fixture 没命中要测的分支"
    assert any("形态代表" in s.hypothesis for s in wins), (
        "候选假设没有声明代表值：" + repr([s.hypothesis[:80] for s in wins])
    )


def test_field_route_not_blocked_by_outer_only_family():
    """**P1**（谱系 A）：只有外层算子族时，裸字段仍应能开族。

    `close_fields` 若不滤外层算子，一个 `trade_when(c, group_rank(ts_rank(f/close,63),industry), -1)`
    格会把 `f` 判成「已开过 close/rank 强族」——而 field 路线生成的是**裸**候选，
    两者按 `_dim_key` 明确是不同格，裸的 `f/close` 就此永远开不了族。
    """
    agg = _agg(
        _row(
            "f",
            "close",
            "rank",
            63,
            sharpe=1.8,
            sc=0.5,
            outer=(("hump", None),),
        )
    )
    result = suggest.suggest(agg, top_n=5)
    # 只看 **field 路线** 的候选：window 路线的候选标题里也含 "f/close" 字样，
    # 混在一起会让断言被 window 候选满足、破坏后仍绿（反证核验实测抓到的假阳性）。
    fields = [s for s in result.top + result.rejected if s.kind == "field"]
    titles = " ".join(s.title for s in fields)
    assert "f/close" in titles, f"裸字段被外层族挡住：{titles[:200]}"


def test_representative_note_at_sentence_end():
    """**第二轮复核 P2-②**：代表值声明必须接在**句尾**。

    插进 `ρAB=` 与数值之间会把那半句拦腰截断——实测输出
    `…ρAB=；**外层算子参数是形态代表**（…）未被实测0.3/ρBC=0.2…`。
    窗口路线本就在句尾，两路同规。
    """
    agg = _agg(
        _row(
            "main_f", "close", "rank", 63, sharpe=1.9, sc=0.5, outer=(("hump", None),)
        ),
        _row(
            "orth_f", "close", "rank", 63, sharpe=1.5, sc=0.5, outer=(("hump", None),)
        ),
    )
    result = suggest.suggest(agg, top_n=5)
    mixes = [s for s in result.top + result.rejected if s.kind == "mixture"]
    assert mixes, "mixture 路线没产出——fixture 没命中要测的分支"
    h = mixes[0].hypothesis
    assert "ρAB=；" not in h, "代表值声明插进了 ρAB= 与数值之间"
    assert h.rstrip().endswith("未被实测"), f"声明不在句尾：{h[-80:]}"


# ---- issue #57 PR2：开族候选的字段原文旁注（只呈现，不判档） ----


def _note_agg():
    """未开族字段（只测过无分母 zscore 形态）⇒ field 路线会产 `f/close`。

    用 `close+rank` 格会把它判成「已开过强形态族」，field 路线直接不产它
    （见 `close_fields` 的判定）。
    """
    return _agg(_row("f", None, "zscore", 63, sharpe=0.4))


def _stats(coverage=0.44, alpha_count=438, user_count=299):
    """issue #92 的元数据三元组——直接用 datafields 的真类（测试层无
    「suggest 不 import 网络层」的约束；鸭子类型另有专测）。"""
    return datafields.FieldStats(
        coverage=coverage, alpha_count=alpha_count, user_count=user_count
    )


def test_field_note_renders_platform_text_for_ledger_field():
    """账本内 field 候选旁呈现平台描述原文 + 数据集名（issue #57 PR2）。

    形态是**纯呈现**：不出现任何档位词（「可解释/疑似/无法解释」）——判据不足时
    下结论就是误导，有界小实验已证伪纯关键词判据
    （`docs/experiments/exp003-field-semantic-judgment/`）。
    """
    result = suggest.suggest(
        _note_agg(),
        top_n=5,
        field_descriptions={"f": "Cash Dividends (Cash Flow)"},
        field_dataset_names={"f": "Company Fundamental Data for Equity"},
    )
    fields = [s for s in result.top + result.rejected if s.kind == "field"]
    assert fields, "field 路线没产出——fixture 没命中要测的分支"
    text = suggest.render_suggestions(
        result, top_n=5, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert "字段原文：Cash Dividends (Cash Flow)" in text
    assert "数据集：Company Fundamental Data for Equity" in text
    # 只呈现，不判档：任何档位词都不该出现（本 PR 的核心取舍）
    for word in ("可解释为流量", "疑似", "无法解释"):
        assert word not in text, f"旁注滑向了判档（出现「{word}」）"


def test_field_note_says_unknown_when_field_not_in_cache():
    """查不到就如实说查不到（账本内字段常不在 datafields 缓存里）。

    这条与「描述为空串」是同一渲染结果，但**不能**靠编一个默认值糊过去
    ——「无描述可查」本身就是给设计者的信息（该字段不在缓存视野内）。
    """
    result = suggest.suggest(_note_agg(), top_n=5)  # 完全不注入
    fields = [s for s in result.top + result.rejected if s.kind == "field"]
    assert fields, "field 路线没产出——fixture 没命中要测的分支"
    text = suggest.render_suggestions(
        result, top_n=5, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert "字段原文：无描述可查" in text
    assert "数据集：" not in text, "数据集名缺位时不该渲染半个空标签"


def test_field_note_reaches_external_matrix_pool():
    """外部 MATRIX 池的候选也带旁注（三个产出点，逐个覆盖）。"""
    result = suggest.suggest(
        _note_agg(),
        top_n=10,
        external_fields=["ext_new"],
        field_descriptions={"ext_new": "Total amount of accrued liabilities."},
        field_dataset_names={"ext_new": "Report Footnotes"},
    )
    text = suggest.render_suggestions(
        result, top_n=10, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert "字段原文：Total amount of accrued liabilities." in text
    assert "数据集：Report Footnotes" in text


def test_field_note_reaches_vector_pool_by_raw_field():
    """**VECTOR 池必须用原始字段名查表**——表达式是 `vec_avg(x)` 包装名，而缓存
    的键是 `x`。用包装名查必然 miss，且 miss 的表现是「无描述可查」这种看起来
    完全正常的输出（不报错、不空转）⇒ 只有断言**原文出现**才抓得住。
    """
    result = suggest.suggest(
        _note_agg(),
        top_n=10,
        external_vector_fields=["anl4_buy"],
        field_descriptions={"anl4_buy": "Analyst rating buy count."},
        field_dataset_names={"anl4_buy": "Analyst Estimate Data for Equity"},
    )
    vecs = [s for s in result.top + result.rejected if "vec_avg(" in s.expression]
    assert vecs, "VECTOR 池没产出——fixture 没命中要测的分支"
    text = suggest.render_suggestions(
        result, top_n=10, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert "字段原文：Analyst rating buy count." in text, (
        "VECTOR 候选没吃到旁注——多半是用 vec_avg(x) 包装名查了表（键是 x）"
    )
    assert "数据集：Analyst Estimate Data for Equity" in text


def test_field_note_absent_for_non_field_routes():
    """非 field 路线**整行都不渲染**——它们不回答「分子能否解释为流量」这个问题，
    渲染一行空话只会稀释真正有信息的那几行。

    ⚠️ 断的是**行本身**（标签），不是「某个特异描述没出现」：反证核验实测——把
    `kind != "field"` 的提前返回去掉，非 field 候选照样渲染出「字段原文：无描述
    可查」（因为它的 description 就是 None），只断描述文案的版本**照样绿**。
    """
    agg = _agg(
        _row("main_f", "close", "rank", 63, sharpe=1.9, sc=0.5),
        _row("orth_f", "close", "rank", 63, sharpe=1.5, sc=0.5, direction=-1),
    )
    result = suggest.suggest(
        agg,
        top_n=5,
        field_descriptions={"main_f": "不该出现在 window/mixture 候选旁"},
        field_dataset_names={"main_f": "同左"},
    )
    others = [s for s in result.top + result.rejected if s.kind != "field"]
    assert others, "window/mixture 路线没产出——fixture 没命中要测的分支"
    # 本 fixture 里 close+rank 族已开 ⇒ field 路线一个候选都不产：标签出现即越界
    assert not [s for s in result.top + result.rejected if s.kind == "field"]
    assert all(s.field_description is None for s in others)
    text = suggest.render_suggestions(
        result, top_n=5, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert "不该出现在 window/mixture 候选旁" not in text
    assert "字段原文：" not in text, "非 field 候选也渲染了字段原文行（该整行不出现）"


def test_field_note_does_not_affect_order_or_dedup():
    """**纯展示**：注入旁注前后，排序与**去重结果**逐字相同（不拦排序、不拦发车）。

    这条守的是 issue 的硬约束——标注层不是拦截层。旁注若混进 `sort_key` 或
    去重口径，候选的**顺序/入选集合**会变，而顺序是「先发哪一条」的唯一依据。

    ⚠️ **两处修正都来自反证核验实测**：
    ① **必须真传 `known_expressions`**（第 1 轮评审 P2）：第一版只比 title，
       等于**没测去重**——而函数名与注释都声称测了。这里先把一个候选的归一化
       表达式登记为「已存在」并**先断它确实被滤掉**（否则「两跑相同」是空转：
       两边都没滤，当然相同）。
    ② **fixture 需要三个候选**：第一版只有一个，同 kind 内无区分度 ⇒ 把旁注接进
       排序键的变异**照样绿**（实测）；第二版只修到两个，但其中一个被去重滤掉了
       ⇒ 池里仍只剩一个，**变异还是绿**（又实测一次）。
    ③ **旁注的值要设计成「若真参与，顺序必反转」**（第 2 轮两谱系各报一条 P3）：
       只给部分候选注、或值的字典序恰好与基线一致，都会让「旁注按**内容**参与排序」
       这种变异逃逸。故三个候选**全部**注入，且**池里那两条的值与字段名字典序相反**
       ——`m_f` 给大值、`z_f` 给小值，按内容排会翻转成 `z_f` 在前。
    ④ **被登记（测去重）的那条也要带旁注**：否则只证明「去重会开火」，没证明
       「带旁注的候选仍被去重」——回归若只在候选带旁注时改去重键，照样绿。

    ⚠️ **两个方向都要覆盖**（第 3 轮我判定「不可能」，第 4 轮评审用一个构造**证明我错了**）：
    当时只剩 `m_f`/`z_f` **两个**候选，基线只能与升序或降序之一相同 ⇒ 我把它推广成
    「数学上不可能」。**两个候选时确实如此，三个候选时不是**——基线 `[a,b,c]`、值序
    `a=3,b=1,c=2` 时，升序给 `[b,c,a]`、降序给 `[a,c,b]`，**都不同于基线**。
    故 fixture 用**三条留池候选**，值是「按字段名字典序的 3-1-2 重排」，两个方向都反转。
    （教训：把 n=2 的观察推广成普遍论断——「不可能」这类断言必须以**构造空间**为界。）

    **不覆盖 `__eq__` / 渲染行序**：`Suggestion` 是 dataclass，加字段确实改变了它对
    「旁注不同」的相等性判定——但**没有现实入口**（`s not in picked` 在池内无重复时
    恒真、`sorted(picked, key=order[id(s)])` 用**身份**键、未 frozen 无 `__hash__`
    触发点）。渲染行序由别的判据覆盖。
    """
    # 四个字段：gone 拿去登记（测去重），a/b/c 留池里（测排序）
    agg = _agg(
        _row("gone_f", None, "zscore", 63, sharpe=0.4),
        _row("a_f", None, "zscore", 63, sharpe=0.4),
        _row("b_f", None, "zscore", 63, sharpe=0.4),
        _row("c_f", None, "zscore", 63, sharpe=0.4),
    )
    # 成对产出后每个字段两条腿 ⇒ 4 字段 = 8 条候选（按字段聚簇、无分母在前）
    probe = suggest.suggest(agg, top_n=12)
    fields = [s for s in probe.top + probe.rejected if s.kind == "field"]
    assert len(fields) == 8, f"fixture 应产八条 field 候选（got {len(fields)}）"
    assert [s.field_pair_key for s in fields] == [
        "a_f",
        "a_f",
        "b_f",
        "b_f",
        "c_f",
        "c_f",
        "gone_f",
        "gone_f",
    ], f"基线顺序不是「按字段聚簇、无分母在前」（{[s.field_pair_key for s in fields]}）"
    assert [s.field_leg for s in fields][:2] == [
        suggest.LEG_NO_DENOMINATOR,
        suggest.LEG_WITH_DENOMINATOR,
    ], "同字段两腿的顺序必须是无分母在前"
    # **两条腿都要登记**（同 test_vector_ghost_filtered_by_known 的修法）：幂等闸按
    # 完整表达式判，只登记一条的话另一条仍是新表达式、会照常入池。
    known = {
        design_space.normalize_expression(s.expression)
        for s in fields
        if s.field_pair_key == "gone_f"
    }
    assert len(known) == 2, "fixture 的 gone_f 应有两条腿"

    # 值的**排列**（不是单纯反转）设计成：升序与降序都不同于基线 `[a,b,c]`。
    # 两个字段族都要设计——只给一个设计的话，按另一个排序的变异会因无区分度而逃逸。
    def _notes(prefix):
        return {
            "gone_f": f"{prefix}-被登记的那条也带旁注",
            "a_f": f"3-{prefix}",
            "b_f": f"1-{prefix}",
            "c_f": f"2-{prefix}",
        }

    note_text = _notes("desc")
    note_ds = _notes("ds")
    # issue #92：元数据三元组同一条「纯展示不拦排序/去重」纪律——注入也带上，
    # 且值的排列同样设计成与基线序不同（coverage 升序 ≠ 基线 [a,b,c]）
    note_stats = {
        "gone_f": _stats(coverage=0.99),
        "a_f": _stats(coverage=0.30),
        "b_f": _stats(coverage=0.10),
        "c_f": _stats(coverage=0.20),
    }

    plain = suggest.suggest(agg, top_n=8, known_expressions=known)
    noted = suggest.suggest(
        agg,
        top_n=8,
        known_expressions=known,
        field_descriptions=note_text,
        field_dataset_names=note_ds,
        field_stats=note_stats,
    )
    # 先证去重确实开火**且带旁注那条也被滤掉**（否则下面的相等断言什么也没证明）
    assert not [s for s in plain.top + plain.rejected if s.title.startswith("gone")], (
        "已登记表达式没被滤掉——去重断言空转"
    )
    assert not [s for s in noted.top + noted.rejected if s.title.startswith("gone")], (
        "带旁注的已登记候选没被滤掉——旁注影响了去重"
    )
    # 4 字段 × 2 腿 − 被滤掉的 gone_f 两条 = 6
    assert len([s for s in noted.top + noted.rejected if s.kind == "field"]) == 6
    assert [s.title for s in plain.top] == [s.title for s in noted.top]
    assert [s.title for s in plain.rejected] == [s.title for s in noted.rejected]
    # 注入确实生效（非空转）：元数据段真的出现在输出里，而排序与去重仍逐字不动。
    # 四个值全断（MiniMax 评审 P3-7：只断两个的话，stats 键挂错字段测试仍绿）
    noted_text = suggest.render_suggestions(
        noted, top_n=8, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    # gone_f（99.0%）两条腿都被幂等闸滤掉、正文不渲染它的旁注——只断留池三字段
    for cov in ("30.0%", "10.0%", "20.0%"):
        assert f"覆盖率：{cov}" in noted_text
    # 值与字段绑定（codex 轮二 P3）：光断「三值在文本里」，stats 键挂错字段
    # 照样绿——逐字段核 Suggestion 对象上的快照值
    got = {
        s.field_pair_key: s.field_stats.coverage
        for s in noted.top + noted.rejected
        if s.kind == "field" and s.field_stats is not None
    }
    assert got == {"a_f": 0.30, "b_f": 0.10, "c_f": 0.20}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"field_descriptions": "not-a-dict"},
        {"field_descriptions": {"": "空键等同错表"}},
        {"field_descriptions": {"f": 1}},
        {"field_dataset_names": {"f": 1}},
        {"field_stats": "not-a-dict"},
        {"field_stats": {"": _stats()}},
        {"field_stats": {"f": 1}},
        {"field_stats": {"f": None}},
        {"field_stats": {"f": _stats(coverage="half")}},
        # 非有限数拒（json.loads 接受 NaN 字面量，损坏缓存可携带 nan 进渲染）
        {"field_stats": {"f": _stats(coverage=float("nan"))}},
        {"field_stats": {"f": _stats(coverage=float("inf"))}},
        # bool 显式排除（与 datafields _opt_num 同口径，双谱系评审同点）——
        # 否则 coverage=True 渲染「100.0%」、alpha_count=False 渲染「False」。
        # 三个位 × True/False 镜像齐（轮二 B P3：只测单边，将来按位加白名单
        # 漏一处的回归抓不住）
        {"field_stats": {"f": _stats(coverage=True)}},
        {"field_stats": {"f": _stats(coverage=False)}},
        {"field_stats": {"f": _stats(alpha_count=True)}},
        {"field_stats": {"f": _stats(alpha_count=False)}},
        {"field_stats": {"f": _stats(user_count=True)}},
        {"field_stats": {"f": _stats(user_count=False)}},
    ],
)
def test_field_note_maps_reject_malformed_input(kwargs):
    """同名同形纪律：错误形状的映射在入口就拒（沿用 external_* 的校验传统，
    避免「查不到」与「表本身是错的」混成同一个静默 None）。
    """
    with pytest.raises(ValueError):
        suggest.suggest(_note_agg(), top_n=5, **kwargs)


def test_field_note_accepts_none_dataset_name():
    """`dataset.name` 是可缺元数据 ⇒ 值允许 None，且渲染时如实省略该段。"""
    result = suggest.suggest(
        _note_agg(),
        top_n=5,
        field_descriptions={"f": "有描述无数据集名"},
        field_dataset_names={"f": None},
    )
    text = suggest.render_suggestions(
        result, top_n=5, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert "字段原文：有描述无数据集名" in text
    assert "数据集：" not in text


def test_field_note_unwraps_aggregated_ledger_field():
    """账本内路由也要**剥包装**再查表（第 1 轮两谱系同报的 P1）。

    `is_atomic_or_aggregated` 放行 `vec_avg(x)`——账本里存过该聚合形的实测行、又未开
    close+rank 族时，它会走**账本内**那条路产出候选，而缓存键是平台裸字段 `x`。
    第一版只有 VECTOR 池剥了包装，这条路径用包装名查 ⇒ **静默 miss**（渲染成
    「无描述可查」，看着完全正常）⇒ 只有断言**原文出现**才抓得住。

    变异核验：把本路径的 `raw_field_of(field)` 换回 `field`（或用 `"__never__"` 查）
    ⇒ 本条红。
    """
    agg = _agg(_row("vec_avg(f)", None, "zscore", 63, sharpe=0.4))
    result = suggest.suggest(
        agg,
        top_n=5,
        field_descriptions={"f": "裸字段的描述原文"},
        field_dataset_names={"f": "裸字段的数据集"},
        # 元数据三元组同走剥包装路径（MiniMax 评审 P3-6：PR2 漏一处⇒静默 miss
        # 的教训值得在 stats 上再钉一次）
        field_stats={"f": _stats(coverage=0.61, alpha_count=7, user_count=5)},
    )
    fields = [s for s in result.top + result.rejected if s.kind == "field"]
    assert fields, "账本内聚合形没产出候选——fixture 没命中要测的分支"
    # 成对产出后按腿选：无分母腿排前，`/close` 只出现在有分母腿的标题里
    with_denom = next(s for s in fields if s.field_leg == suggest.LEG_WITH_DENOMINATOR)
    assert "vec_avg(f)/close" in with_denom.title, (
        f"fixture 没造出聚合形候选：{with_denom.title}"
    )
    text = suggest.render_suggestions(
        result, top_n=5, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert "字段原文：裸字段的描述原文" in text, (
        "账本内聚合形没吃到旁注——多半是用 vec_avg(f) 包装名查了表（键是 f）"
    )
    assert "数据集：裸字段的数据集" in text
    assert "覆盖率：61.0% ｜ alphaCount：7 ｜ userCount：5" in text, (
        "聚合形的元数据段没吃到——多半是用 vec_avg(f) 包装名查了表（键是 f）"
    )


# ---- issue #92：平台元数据三元组进旁注（coverage/alphaCount/userCount） ----


def test_field_note_renders_platform_stats_for_ledger_field():
    """候选旁注带 coverage / alphaCount / userCount（issue #92 验收一）。

    与 description 同一装置同一口径：**只呈现不判档**——断言只断三数如实出现，
    不断任何档位词（issue 明确不做：不设阈值不过滤不参与排序，理由写死在
    第四节）。覆盖率是 0..1 小数 ⇒ 渲染成百分比给人读。
    """
    result = suggest.suggest(
        _note_agg(),
        top_n=5,
        field_stats={"f": _stats()},
    )
    fields = [s for s in result.top + result.rejected if s.kind == "field"]
    assert fields, "field 路线没产出——fixture 没命中要测的分支"
    text = suggest.render_suggestions(
        result, top_n=5, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert "覆盖率：44.0% ｜ alphaCount：438 ｜ userCount：299" in text


def test_field_note_stats_say_wu_when_value_missing():
    """字段在缓存里但平台某值缺失 ⇒ 该值如实写「无」（issue #92 验收一后半）。

    「覆盖率：无」本身就是信息（区别于「字段不在缓存」——那种情况整段不出现，
    见下一条）。
    """
    result = suggest.suggest(
        _note_agg(),
        top_n=5,
        field_stats={"f": _stats(coverage=None, alpha_count=None, user_count=None)},
    )
    text = suggest.render_suggestions(
        result, top_n=5, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert "覆盖率：无 ｜ alphaCount：无 ｜ userCount：无" in text


def test_field_note_stats_omitted_when_field_not_in_cache():
    """字段不在缓存里 ⇒ 元数据段**整段不出现**（与「数据集：」缺位省段同款先例）。

    这是「不传缓存时输出逐字不变」验收的 operative 形态：未注入与查不到必须
    渲染上可区分——若没注入也渲染一行「覆盖率：无 ｜ …」，无缓存时的旧输出
    就被改了。⚠️ 断的是**段标签本身**（反证核验形态：只断三数文案，把渲染
    的条件从 `is not None` 改成恒真，缺缓存时也写出「无」的变异照样绿）。
    """
    result = suggest.suggest(
        _note_agg(),
        top_n=5,
        field_stats={"__other_field__": _stats()},
    )
    text = suggest.render_suggestions(
        result, top_n=5, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert "字段原文：无描述可查" in text, "fixture 没活——断言可能空转"
    for label in ("覆盖率：", "alphaCount：", "userCount："):
        assert label not in text, f"查不到时渲染了「{label}」（旧输出不再逐字不变）"


def test_field_note_stats_reach_external_matrix_pool():
    """外部 MATRIX 池的候选也带元数据段（三个产出点，逐个覆盖——#57 PR2 的
    P1 教训正是「漏一处 ⇒ 静默 miss」，且 miss 的表现看起来完全正常）。"""
    result = suggest.suggest(
        _note_agg(),
        top_n=10,
        external_fields=["ext_new"],
        field_stats={
            "ext_new": _stats(coverage=0.287, alpha_count=3196, user_count=12)
        },
    )
    text = suggest.render_suggestions(
        result, top_n=10, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert "覆盖率：28.7% ｜ alphaCount：3196 ｜ userCount：12" in text


def test_field_note_stats_reach_vector_pool_by_raw_field():
    """**VECTOR 池必须用原始字段名查表**——与 description 同教训同防线
    （缓存键是裸字段名，表达式是 vec_avg(x) 包装形）。miss 的表现是整段
    不出现这种看起来完全正常的输出 ⇒ 只有断言**原文出现**才抓得住。"""
    result = suggest.suggest(
        _note_agg(),
        top_n=10,
        external_vector_fields=["anl4_buy"],
        field_stats={"anl4_buy": _stats(coverage=0.9, alpha_count=7, user_count=3)},
    )
    vecs = [s for s in result.top + result.rejected if "vec_avg(" in s.expression]
    assert vecs, "VECTOR 池没产出——fixture 没命中要测的分支"
    text = suggest.render_suggestions(
        result, top_n=10, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert "覆盖率：90.0% ｜ alphaCount：7 ｜ userCount：3" in text, (
        "VECTOR 候选没吃到元数据段——多半是用 vec_avg(x) 包装名查了表（键是 x）"
    )


def test_field_note_stats_accept_duck_typed_value():
    """入口校验是**结构**的（duck），不依赖 datafields.FieldStats 具体类——
    suggest 不 import 网络层（模块头既定口径），装配层唯一来源是
    `field_stats_map()` 投影，结构一致即同一份口径。"""
    import types

    result = suggest.suggest(
        _note_agg(),
        top_n=5,
        field_stats={
            "f": types.SimpleNamespace(coverage=0.5, alpha_count=1, user_count=2)
        },
    )
    text = suggest.render_suggestions(
        result, top_n=5, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert "覆盖率：50.0% ｜ alphaCount：1 ｜ userCount：2" in text


def test_field_note_stats_snapshot_survives_caller_mutation():
    """校验通过后三元组**快照**成内部 frozen 值对象（codex 评审 P2）：注入的
    鸭子对象在 suggest() 返回后被外部变异（coverage 改成 str），渲染不得
    崩、输出不得变——否则渲染期乘法会抛 TypeError，或两次渲染不一致。"""
    import types

    injected = types.SimpleNamespace(coverage=0.5, alpha_count=1, user_count=2)
    result = suggest.suggest(_note_agg(), top_n=5, field_stats={"f": injected})
    injected.coverage = "not-a-number-anymore"
    injected.alpha_count = None
    text1 = suggest.render_suggestions(
        result, top_n=5, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    text2 = suggest.render_suggestions(
        result, top_n=5, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert "覆盖率：50.0% ｜ alphaCount：1 ｜ userCount：2" in text1
    assert text1 == text2


def test_field_note_stats_huge_int_rejected_loudly():
    """coverage 位的大 int 入口 loud 拒成 ValueError（codex 评审 P2）。

    渲染 `f"{huge_int:.1f}"` 会转浮点抛 OverflowError——输入错误就该是
    ValueError 的口径，不许从渲染层崩出来。计数位超 64 bit（10**5000）同理
    拒（codex 轮二 P2：Python ≥3.11 的 int→str 位数上限会让渲染 str() 崩）；
    真实计数永远到不了 2^64，这是防崩溃闸不是域闸。"""
    with pytest.raises(ValueError):
        suggest.suggest(
            _note_agg(),
            top_n=5,
            field_stats={"f": _stats(coverage=10**400, alpha_count=1, user_count=2)},
        )
    with pytest.raises(ValueError):
        suggest.suggest(
            _note_agg(),
            top_n=5,
            field_stats={"f": _stats(coverage=0.5, alpha_count=10**5000, user_count=2)},
        )
    # 计数位大 int（64 bit 内）不拒，且数值如实渲染（断值不断标签）
    result = suggest.suggest(
        _note_agg(),
        top_n=5,
        field_stats={"f": _stats(coverage=0.5, alpha_count=10**18, user_count=2)},
    )
    text = suggest.render_suggestions(
        result, top_n=5, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert f"alphaCount：{10**18}" in text, (
        "只断标签的话，渲染层改成「未知」或截断照样绿（轮二 B P3 收口）"
    )


def test_field_note_stats_numeric_subclass_rejected_loudly():
    """int/float 子类入口 loud 拒（codex 轮三 P2）：子类可覆写
    `__str__`/`__format__`/`bit_length`——`BadInt(1)` 过 isinstance 但在渲染
    `str(st.alpha_count)` 时炸。受理值的渲染行为必须固定，exotic 类型一律拒。
    type() 精确判定同时自然排除 bool（int 子类，与 _opt_num 同口径）。"""
    import math

    class BadInt(int):
        def __str__(self):
            raise RuntimeError("boom")

        def __format__(self, spec):
            raise RuntimeError("boom")

    class BadFloat(float):
        def __str__(self):
            raise RuntimeError("boom")

        def __format__(self, spec):
            raise RuntimeError("boom")

    with pytest.raises(ValueError):
        suggest.suggest(
            _note_agg(),
            top_n=5,
            field_stats={
                "f": _stats(coverage=0.5, alpha_count=BadInt(1), user_count=2)
            },
        )
    with pytest.raises(ValueError):
        suggest.suggest(
            _note_agg(),
            top_n=5,
            field_stats={
                "f": _stats(coverage=BadFloat(0.5), alpha_count=1, user_count=2)
            },
        )
    # 精确内置类型不受牵连：普通 int/float 照常受理（闸不是过宽的一刀切）
    result = suggest.suggest(
        _note_agg(),
        top_n=5,
        field_stats={"f": _stats(coverage=0.5, alpha_count=1, user_count=2)},
    )
    text = suggest.render_suggestions(
        result, top_n=5, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert "覆盖率：50.0% ｜ alphaCount：1 ｜ userCount：2" in text
    assert math.isfinite(0.5)  # fixture 活了——上面断言不是空转
    """「不传缓存时输出逐字不变」的显式钉（MiniMax 评审 P3-5 收口）：

    field_stats **完全不传**（None）时，三个标签一个都不出现——此前这条只被
    「注入但查不到」的用例隐式覆盖，硬约束缺一条独立断言。"""
    result = suggest.suggest(_note_agg(), top_n=5)  # 任何旁注参数都不传
    fields = [s for s in result.top + result.rejected if s.kind == "field"]
    assert fields, "field 路线没产出——fixture 没命中要测的分支"
    text = suggest.render_suggestions(
        result, top_n=5, built_at="2026-09-17T00:00:00Z", sources_desc="测试源"
    )
    assert "字段原文：无描述可查" in text, "fixture 没活——断言可能空转"
    for label in ("覆盖率：", "alphaCount：", "userCount："):
        assert label not in text, f"未注入时渲染了「{label}」（旧输出不再逐字不变）"


# ---- issue #57 缺口三：开族候选成对产出（无分母腿排前） ----


def _pair_agg():
    """一个账本内未开族字段（只在非 close 分母出现过的原子字段）。"""
    return _agg(_row("led_1", "sales", "rank", 63, sharpe=1.5))


def test_every_field_construction_point_produces_both_legs():
    """**三个产出点各产两条腿**（逐点正面断言，不用并集——`vacuous-guard-tests`
    形态二：并集里有就够了，会掩盖某一面整体空掉）。

    漏一处 = 那类字段没有对照腿，而「分母有没有用」这个因果问题对它就永远产不出
    基准——正是 #43 的 G17/G18 白烧两发预算的直接原因。
    """
    result = suggest.suggest(
        _pair_agg(),
        top_n=20,
        external_fields=["ext_1"],
        external_vector_fields=["vec_1"],
    )
    by_key: dict[str, list[str]] = {}
    for s in result.top + result.rejected:
        if s.kind == "field":
            by_key.setdefault(s.field_pair_key, []).append(s.field_leg)
    expected = [suggest.LEG_NO_DENOMINATOR, suggest.LEG_WITH_DENOMINATOR]
    assert by_key.get("led_1") == expected, "账本内产出点没成对"
    assert by_key.get("ext_1") == expected, "外部 MATRIX 产出点没成对"
    assert by_key.get("vec_avg(vec_1)") == expected, "外部 VECTOR 产出点没成对"


def test_field_legs_differ_only_by_the_denominator():
    """两条腿**除分母外全同**（同窗/同组/同 neut）——真·单变量对照。

    用解析器读回两式再比组件，不做子串断言：`/close` 出现在字符串里不等于它
    出现在**分母位**，而「只动一个变量」正是这条判据的全部内容。
    """
    result = suggest.suggest(_pair_agg(), top_n=20)
    legs = {s.field_leg: s for s in result.top + result.rejected if s.kind == "field"}
    no = design_space.parse_expression(legs[suggest.LEG_NO_DENOMINATOR].expression)
    yes = design_space.parse_expression(legs[suggest.LEG_WITH_DENOMINATOR].expression)
    assert not no.unparsed and not yes.unparsed
    (c_no,) = no.components
    (c_yes,) = yes.components
    assert c_no.denominator is None and c_yes.denominator == suggest.STRONG_DENOMINATOR
    # 其余维度逐一相等（这才是「只动一个变量」）。`second_field` / `outer_ops`
    # 由**两谱系同报的 P3** 补上：第一版只比到 `direction`，而它们同为默认值
    # （None / ()）时看不出差别——未来若给两腿之一加上双序列或外层算子而忘检，
    # 判据会静默放行。
    for attr in (
        "field",
        "op",
        "window",
        "group",
        "direction",
        "second_field",
        "outer_ops",
    ):
        assert getattr(c_no, attr) == getattr(c_yes, attr), f"{attr} 不该不同"
    s_no = legs[suggest.LEG_NO_DENOMINATOR]
    s_yes = legs[suggest.LEG_WITH_DENOMINATOR]
    assert (s_no.group, s_no.neutralization) == (s_yes.group, s_yes.neutralization)


def test_field_pairs_stay_adjacent_and_denominator_free_leg_first():
    """多个字段时**每个字段的两条腿相邻**，且**无分母腿在前**。

    相邻性靠 `field_pair_key`（同字段两腿共享的排序键）保证。**不能靠 title 字典序**：
    `X（…）` 与 `X/close（…）` 在公共前缀之后是 `（`(U+FF08) vs `/`(0x2F)，`/` 更小
    ⇒ 有分母腿恒排前，与要求相反。
    """
    agg = _agg(
        _row("b_f", "sales", "rank", 63, sharpe=1.5),
        _row("a_f", "sales", "rank", 63, sharpe=1.5),
        _row("c_f", "sales", "rank", 63, sharpe=1.5),
    )
    result = suggest.suggest(agg, top_n=20)
    fields = [s for s in result.top + result.rejected if s.kind == "field"]
    assert [s.field_pair_key for s in fields] == [
        "a_f",
        "a_f",
        "b_f",
        "b_f",
        "c_f",
        "c_f",
    ]
    assert [s.field_leg for s in fields] == [
        suggest.LEG_NO_DENOMINATOR,
        suggest.LEG_WITH_DENOMINATOR,
    ] * 3


def test_pairing_leaves_non_field_routes_in_their_old_order():
    """成对**不改非 field 路线之间的顺序**（`field_pair_key is None` ⇒ 排序键退化
    成原来的 `s.title`，逐字等价）。

    这条守的是范围：本 PR 只该动开族路线的产出形态，别把 window/mixture 的
    优选序一起搅了——那个顺序是「先发哪一条」的依据。
    """
    agg = _agg(
        _row("m1", "close", "rank", 63, sharpe=1.9, sc=0.5),
        _row("m2", "close", "rank", 63, sharpe=1.6, sc=0.5),
        _row("o1", "avg_x", "zscore", 126, group="subindustry", sharpe=1.5),
    )
    result = suggest.suggest(agg, top_n=10)
    others = [s for s in result.top + result.rejected if s.kind != "field"]
    assert others, "fixture 没产出 window/mixture 候选"
    assert all(s.field_pair_key is None and s.field_leg is None for s in others)
    # 排序键的后两项对它们无区分度 ⇒ 顺序与按 title 排一致
    assert [s.title for s in others] == sorted(s.title for s in others)


def test_denominator_free_leg_hypothesis_asks_about_the_field_itself():
    """无分母腿的假设是「**字段本身**有无信号」——它是只批一发时该先买的那一位
    （memory `single-variable-control`），假设文案必须说清买的是什么。
    """
    result = suggest.suggest(_pair_agg(), top_n=20)
    no = next(
        s
        for s in result.top + result.rejected
        if s.kind == "field" and s.field_leg == suggest.LEG_NO_DENOMINATOR
    )
    assert "本身" in no.hypothesis
    assert "对照" in no.hypothesis
    # 有分母腿仍是原来的「已证强形态迁移」说法
    yes = next(
        s
        for s in result.top + result.rejected
        if s.kind == "field" and s.field_leg == suggest.LEG_WITH_DENOMINATOR
    )
    assert "已证强形态" in yes.hypothesis


def test_pairing_does_not_reorder_across_kinds():
    """成对**不改变跨 kind 的相对顺序**——等价性由**排在它前面的 `_kind_order`** 保证。

    ⚠️ 这条是**用判据回答评审**（第 1 轮 B 谱系 P2 报「field 的裸字段名会与别的路线的
    完整 title 直接比、前缀关系导致反转」）：`_kind_order(s.kind)` 在排序键**第 3 位**
    且对不同 kind 返回不同值 ⇒ `field_pair_key or title` 那一项**只在同 kind 内**参与
    比较，跨 kind 根本比不到它。这里构造评审说的那个形态（字段名恰是某 window 候选
    title 的前缀）来钉死它——**比嘴上说「不成立」强**。

    若将来有人把 `_kind_order` 从排序键里挪走或改成对多 kind 返回同值，本条会红。
    """
    # ⚠️ 第一版用**真实候选**端到端测（构造「field 的字段名恰是 window 候选 title
    # 前缀」的两个字段），**是空转的**——变异核验实测：把 `_kind_order` 从键里删掉，
    # 它照样绿。原因：真实 window 候选必从强源族派生 ⇒ **必有锚** ⇒ `-s.sort_key[0]`
    # （判读）在 `_kind_order` **之前**就把两类分开了，根本走不到成对键那一项。
    # ⇒ 改成**直接测排序键函数**：手工造出「判读相同、kind 不同」的候选，这是真实
    # 数据里造不出的组合（kind 与有无锚耦合），也正是评审那条 P2 的推理前提。
    real = suggest.suggest(
        _agg(_row("abc_f", "sales", "rank", 63, sharpe=1.5)), top_n=5
    )
    field_leg = next(s for s in real.top + real.rejected if s.kind == "field")
    assert field_leg.field_pair_key == "abc_f"
    # 同一份腿，把 kind 换成 window、title 换成「以字段名为前缀」的形态，
    # **并且清掉那两个 field 专属字段**（真实 window 候选的它们就是 None）。
    # ⚠️ 漏清 `field_pair_key` 会让本判据**再次空转**（实测）：成对键两边相同
    # ⇒ 比较落到最后一项 title，而 `abc_f/close…` 与 `abc_f（…` 在 `/`(0x2F) 与
    # `（`(U+FF08) 处已分胜负 ⇒ 删掉 `_kind_order` 也照样绿。
    as_window = dataclasses.replace(
        field_leg,
        kind="window",
        title=f"{field_leg.field_pair_key}/close × 126 窗（未测）",
        field_pair_key=None,
        field_leg=None,
    )
    # 排序键是 8 元组：`[0]`判读 `[1]`sharpe `[2]`kind `[3]`origin `[4]`聚合优先
    # **`[5]`成对键** `[6]`腿序 `[7]`title。先确认两边在第 5 项**确实不同**，
    # 否则比较落到 title，测的就不是 kind 那一层。（第一版这里写成 `[4]` 而红：
    # `[4]` 是聚合优先、两边恒等。）
    assert (
        suggest._candidate_order_key(as_window)[5]
        != (suggest._candidate_order_key(field_leg)[5])
    ), "成对键必须不同，否则测的是 title 而不是 kind 那一层"
    assert (
        suggest._candidate_order_key(field_leg)[:2]
        == (suggest._candidate_order_key(as_window)[:2])
    ), "前置键必须相同，否则本判据测的不是 kind 那一层"
    assert suggest._candidate_order_key(as_window) < suggest._candidate_order_key(
        field_leg
    ), "kind 必须先于成对键生效（KINDS 声明序 window 在 field 之前）"
