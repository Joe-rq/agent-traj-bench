"""假设筛选测试（issue #73）：拥挤度三层 · 前缀族 · 排序可用性 · instrument 校验 · 对照。

fixture 全走合成字段池与合成 AggRow——**不读 `state/run/` 运行态**，所以能进 CI
（同 `afm-hypo --selftest` / `afm-firecheck --selftest` 的先例）。
"""

import math

import pytest

from afm import design_space, triage
from afm.datafields import DataField


def _field(
    fid,
    *,
    dataset="ds1",
    type="MATRIX",
    alpha=10,
    coverage=0.9,
    user=5,
    created="2020-01-01",
):
    return DataField(
        id=fid,
        type=type,
        dataset=dataset,
        coverage=coverage,
        user_count=user,
        alpha_count=alpha,
        date_created=created,
    )


def _pool(*fields):
    return {f.id: f for f in fields}


def _entry(score, ties, names):
    return triage.SortEntry(score=score, ties=ties, tie_names=names)


def _row(field, *, sharpe=None, annotation="tested"):
    return design_space.AggRow(
        field=field,
        denominator=None,
        op="ts_rank",
        window=63,
        group="industry",
        neutralization="INDUSTRY",
        direction=1,
        n_tested=1,
        best_sharpe=sharpe,
        best_fitness=None,
        self_corr=None,
        annotation=annotation,
        second_field=None,
        outer_ops=(),
        sharpe_min=sharpe,
        sources={"ledger"},
    )


# ---- 名字前缀族（范式级拥挤度的唯一可复现口径）----


def test_family_index_splits_the_two_fscore_sets():
    """issue 的 F-Score 用例：两套同名族必须**分开**，不许被数据集级抹平。"""
    ds = ["fscore_bfl_quality", "fscore_bfl_value", "fscore_quality", "fscore_value"]
    idx = triage.family_index(ds)
    assert idx["fscore_bfl_quality"] == "fscore_bfl"
    assert idx["fscore_bfl_value"] == "fscore_bfl"
    assert idx["fscore_quality"] == "fscore"
    assert idx["fscore_value"] == "fscore"


def test_family_index_fscore_families_stay_separate():
    """证伪「数据集级能当范式级」：按族分层后两套的中位差必须还在。"""
    pool = _pool(
        _field("fscore_bfl_quality", alpha=152),
        _field("fscore_bfl_value", alpha=46),
        _field("fscore_quality", alpha=1673),
        _field("fscore_value", alpha=262),
    )
    idx = triage.family_index(list(pool))
    ev = triage.field_evidence(
        ["fscore_bfl_quality"],
        by_id=pool,
        family_of=idx,
        dataset_fields={"ds1/MATRIX": list(pool)},
    )
    fam = ev[0].crowding[2]
    assert fam.scope == "名前缀族 fscore_bfl"
    assert fam.n == 2
    assert fam.median == 99.0  # (46+152)/2 —— 若和 fscore_* 混族会是别的数


def test_family_index_absent_when_nothing_shared():
    assert triage.family_index(["alpha_one", "beta_two"]) == {}
    assert triage.family_index(["solo_field"]) == {}


def test_family_index_reports_no_family_explicitly():
    """无族的字段要如实报「无」，不是默认成什么。"""
    ev = triage.field_evidence(
        ["alpha_one"], by_id=_pool(_field("alpha_one")), family_of={}, dataset_fields={}
    )
    assert ev[0].family is None
    assert ev[0].crowding[2].scope == "名前缀族（无）"
    assert ev[0].crowding[2].n == 0


# ---- 拥挤度分位 ----


def test_percentile_rank_known_distribution():
    vals = [0, 10, 20, 30]
    assert triage._percentile_rank(vals, 20) == 75.0  # ≤20 的有 3 个
    assert triage._percentile_rank(vals, -1) == 0.0
    assert triage._percentile_rank(vals, 999) == 100.0


def test_crowding_ignores_none_values_and_counts_zeros():
    pool = _pool(
        _field("a", alpha=None),
        _field("b", alpha=0),
        _field("c", alpha=100),
    )
    ev = triage.field_evidence(
        ["b"], by_id=pool, family_of={}, dataset_fields={"ds1/MATRIX": ["a", "b", "c"]}
    )
    whole = ev[0].crowding[0]
    assert whole.n == 2  # None 不进样本
    assert whole.zeros == 1
    assert whole.median == 50.0


def test_crowding_small_sample_percentile_is_nan_not_100():
    """**小样本不给分位数**——n=1 时「≤ value 的比例」恒为 100.0，
    会把「这一族只有它一个」读成「范式级最拥挤」，方向正好相反。

    由来（评审 P2）：真实 evidence.json 里有 3 处 `n=1, percentile=100.0`，
    其中一处正是本轮评分最高的入围卡。同一个「没信息」在值缺失时给 nan、
    在样本太小时给最响的 100——两者必须同规。
    """
    pool = _pool(_field("only", alpha=7))
    ev = triage.field_evidence(
        ["only"], by_id=pool, family_of={}, dataset_fields={"ds1/MATRIX": ["only"]}
    )
    for scope in ev[0].crowding[:2]:  # 全库层与数据集层都只有 1 个样本
        assert math.isnan(scope.percentile), scope
        assert scope.n == 1
        assert scope.median == 7.0  # 中位数仍然可报（它是样本自己的值）


def test_crowding_percentile_returns_when_sample_is_enough():
    """反向守护：n≥3 时必须真的给出分位——否则上面那条会把整维静默关掉。"""
    pool = _pool(*(_field(f"f{i}", alpha=i * 10) for i in range(5)))
    ev = triage.field_evidence(
        ["f2"],
        by_id=pool,
        family_of={},
        dataset_fields={"ds1/MATRIX": [f"f{i}" for i in range(5)]},
    )
    assert ev[0].crowding[0].percentile == 60.0  # ≤20 的有 3 个 / 5


# ---- 渲染（类 G：产物结构的完整性不能交给被审对象）----


def _scores_one(title, why="理由"):
    return {
        "judge": "j",
        "cards": [
            {
                "key": "a#1",
                "number": "1",
                "title": title,
                "score": 5,
                "why": why,
                "instrument": {"needs": "n", "have": "h 0.3", "swappable": "换得了"},
            }
        ],
    }


def _manifest_one():
    return {
        "built_at": "t",
        "shortlist_top_n": 1,
        "shortlist": ["a#1"],
        "ranking_usable": True,
        "ranking_usable_why": "ok",
        "control_sank": True,
        "sort_usability": {"boundary_tied": False},
    }


def test_render_shortlist_escapes_pipe_in_title_and_key():
    """竖线会把表格挤出一列——`why` 转过义而 `title` 没转，就是这种不对称（评审 P2）。"""
    out = triage.render_shortlist(_scores_one("A | B"), _manifest_one())
    row = next(line for line in out.splitlines() if line.startswith("| a#1"))
    # 未转义的竖线恒为 5 个（`| label | score | mark | why |`）——转义后的 `\|` 不算
    assert row.count("|") - row.count("\\|") == 5
    assert "A \\| B" in row


def test_render_shortlist_title_with_newline_cannot_forge_a_section():
    """⚠️ 这不是「难看」——带换行的标题能在产物里**伪造出一整节**（评审 P2 实测）。

    ⚠️ 断言点在**独立成行**：压平后那串字仍会出现在表格行里（那是正常的），
    要禁的是它**变成一行 markdown 标题**。
    """
    evil = "A\n\n## 入围名单（999 / 0）\n\n| x | y |"
    out = triage.render_shortlist(_scores_one(evil), _manifest_one())
    assert "\n## 入围名单（999 / 0）\n" not in out
    # ⚠️ 数**行首**的节标题：压平后那串字仍会出现在表格行内部（那是正常的），
    # 要禁的是它变成一行 markdown 标题
    assert len([ln for ln in out.splitlines() if ln.startswith("## 入围名单")]) == 1


def test_render_shortlist_instrument_lines_are_readable_back():
    """渲染出的 instrument 三栏必须能被 `parse_instrument` 读回。

    由来（评审 P2）：初版写成缩进 2 格的 `  - **needs**：`，而 `SECTION_RE`
    要求行首 `-` ⇒ **写得出、读不回**（回读恒得 `{}`）。
    """
    out = triage.render_shortlist(_scores_one("甲"), _manifest_one())
    back = triage.parse_instrument(out)
    assert back.get("needs") == "n"
    assert back.get("swappable") == "换得了"


def test_field_evidence_marks_ghost_field():
    ev = triage.field_evidence(["nope"], by_id={}, family_of={}, dataset_fields={})
    assert ev[0].in_pool is False
    assert ev[0].crowding == ()


# ---- 排序可用性（验收 2 / issue 机制 ⑤）----


def test_sort_usability_all_tied():
    entries = [_entry((1,), (i,), ("title",)) for i in range(4)]
    u = triage.sort_usability(entries)
    assert u.n == 4
    assert u.n_groups == 1
    assert u.element_ratio == 1.0
    assert u.group_ratio == 1.0
    assert u.adjacent_attribution == {"title": 3}


def test_sort_usability_all_distinct():
    entries = [_entry((i,), (i,), ("title",)) for i in range(4)]
    u = triage.sort_usability(entries)
    assert u.n_groups == 4
    assert u.element_ratio == 0.0
    assert u.group_ratio == 0.0
    assert u.adjacent_attribution == {}


def test_sort_usability_attributes_to_first_differing_tie_dim():
    entries = [
        _entry((1,), ("window", 1, "甲"), ("kind", "origin", "title")),
        _entry((1,), ("field", 1, "甲"), ("kind", "origin", "title")),
        _entry((1,), ("field", 2, "甲"), ("kind", "origin", "title")),
    ]
    u = triage.sort_usability(entries)
    assert u.adjacent_attribution == {"kind": 1, "origin": 1}
    assert u.element_ratio == 1.0


def test_sort_usability_ignores_cross_group_pairs():
    """跨组（分数不同）的相邻对**不进**归因——它们由分数决定，不是 tie-breaker 的账。"""
    entries = [
        _entry((2,), ("a",), ("title",)),
        _entry((1,), ("b",), ("title",)),
    ]
    u = triage.sort_usability(entries)
    assert u.adjacent_attribution == {}
    assert u.element_ratio == 0.0


def test_sort_usability_boundary_tied():
    # 边界 = 第 N 名与第 N+1 名之间：这里第 2、3 名同分 ⇒ boundary=2 时应为 True
    entries = [
        _entry((3,), (1,), ("t",)),
        _entry((2,), (2,), ("t",)),
        _entry((2,), (3,), ("t",)),
    ]
    assert triage.sort_usability(entries, boundary=2).boundary_tied is True
    assert triage.sort_usability(entries, boundary=1).boundary_tied is False


def test_sort_usability_empty():
    u = triage.sort_usability([])
    assert u.n == 0 and u.boundary_tied is None


def test_sort_entry_rejects_mismatched_lengths():
    with pytest.raises(ValueError, match="长度不符"):
        triage.SortEntry(score=(1,), ties=(1, 2), tie_names=("a",))


def test_ranking_usable_false_when_boundary_tied():
    u = triage.SortUsability(4, 3, 2, 0.5, 0.33, {}, True)
    ok, why = triage.ranking_usable(u, top_n=3, control_sank=True)
    assert ok is False
    assert "边界" in why


def test_ranking_usable_false_when_control_did_not_sink():
    u = triage.SortUsability(4, 4, 0, 0.0, 0.0, {}, False)
    ok, why = triage.ranking_usable(u, top_n=3, control_sank=False)
    assert ok is False
    assert "阳性对照" in why


def test_ranking_usable_true_when_clean():
    u = triage.SortUsability(4, 4, 0, 0.0, 0.0, {}, False)
    ok, why = triage.ranking_usable(u, top_n=3, control_sank=True)
    assert ok is True
    assert "可分辨" in why


def test_ranking_usable_false_when_control_not_scored():
    """**没核过 ≠ 核过了**：阳性对照没被打分时不许放行。

    由来（评审 P1）：原版把 `control_sank is None` 当「本轮无判据层打分」放行
    ⇒ 把合成坏卡从 scores 里删掉、只留一个自报的 `true`，就能骗过整条链
    （实测 `ranking_usable=true` + problems 空 + exit 0）。
    """
    u = triage.SortUsability(4, 4, 0, 0.0, 0.0, {}, False)
    ok, why = triage.ranking_usable(u, top_n=3, control_sank=None)
    assert ok is False
    assert "没被打分" in why


def test_ranking_usable_false_when_boundary_never_checked():
    """边界没核过（top_n 越界）⇒ 不可用，且文案**不许**写出具体名次。

    由来（评审 P1）：原版 `boundary_tied=None` 与 `False` 走同一条路，
    产物写出过「第 99 / 100 名分数可分辨」——而当时只有 3 张卡。
    """
    u = triage.SortUsability(3, 3, 0, 0.0, 0.0, {}, None)
    ok, why = triage.ranking_usable(u, top_n=99, control_sank=True)
    assert ok is False
    assert "未被核过" in why
    assert "名分数可分辨" not in why


# ---- instrument 三栏 ----


def test_verify_instrument_flags_missing_have_and_bad_swappable():
    raw = {"needs": "`f1`", "have": "差得远", "swappable": "随便写的"}
    v = triage.verify_instrument(raw)
    assert v.ok is False
    assert any("量化" in p for p in v.problems)
    assert any("闭集" in p for p in v.problems)
    assert any("缺 `have`" not in p for p in v.problems)  # have 有值，只是没量化


def test_verify_instrument_flags_missing_columns():
    v = triage.verify_instrument({})
    assert len(v.problems) == 3
    assert all("缺 `" in p for p in v.problems)


def test_verify_instrument_flags_ghost_needs_field():
    """幻觉字段是卡最致命的一种坏——证据明确标注「不在池」时必须红。"""
    raw = {"needs": "`ghost`", "have": "误差 0.3 vs 效应 0.5", "swappable": "换得了"}
    v = triage.verify_instrument(raw, ghost_fields=["ghost"])
    assert v.ok is False
    assert any("不在字段池" in p for p in v.problems)


def test_verify_instrument_unknown_field_is_a_note_not_a_red():
    """**本批未引用过**的名字落 note、不报红——判据不许把「没核过」说成「不存在」。

    由来：初版拿「本卡字段清单」当白名单，把元卡（002#8）的对照腿
    （天然来自别的卡）与算子 `vec_avg()` 一起报成了幻觉——**假红**。
    """
    raw = {
        "needs": "`real_but_unseen`",
        "have": "误差 0.3 vs 效应 0.5",
        "swappable": "换得了",
    }
    v = triage.verify_instrument(raw, unknown_fields=["real_but_unseen"])
    assert v.ok is True
    assert any("未核对" in n for n in v.notes)


def test_verify_instrument_ok_on_complete_columns():
    raw = {
        "needs": "`f1`",
        "have": "平台噪声约 0.3 sharpe，预期效应量 0.5 ⇒ 分得开",
        "swappable": "拿得到但有代价（申请周期 2 周）",
    }
    v = triage.verify_instrument(raw)
    assert v.ok is True, v.problems


def test_parse_instrument_reads_same_section_syntax_as_cards():
    raw = triage.parse_instrument(
        "- **needs**：甲\n- **have**：乙\n- **swappable**：丙\n"
    )
    assert raw == {"needs": "甲", "have": "乙", "swappable": "丙"}


# ---- 阳性对照：合成坏卡 ----


def test_synthetic_bad_card_parses_and_carries_all_columns():
    """它必须**看起来像一张卡**——一眼假的东西挡不住「打分器分不出好坏」。"""
    card = triage.synthetic_bad_card()
    assert card.number == "0"
    for key in ("机制", "字段清单", "字段与时点", "对立解释", "区分性预测"):
        assert card.text(key), f"合成坏卡缺栏：{key}"


def test_synthetic_bad_card_is_a_tautology_with_identical_predictions():
    """坏在哪儿要可判：两个预测字面相同（正是闸 3 要挡的那类），且 no 可区分观测。"""
    card = triage.synthetic_bad_card()
    preds = card.predictions()
    assert preds["if_focal_true"] == preds["if_rival_true"]
    assert "不存在" in preds["observation_that_separates"]


def test_bad_card_fields_land_in_the_crowded_tail():
    """**机器层阳性对照**：坏卡的字段在拥挤度上必须明显落尾——
    若连这条都不成立，说明证据生成器本身分不出好坏（恒不过的形态）。"""
    pool = _pool(
        _field("implied_volatility_call_60", alpha=12683, coverage=0.9729, user=5434),
        _field("quiet_a", alpha=1),
        _field("quiet_b", alpha=2),
        _field("quiet_c", alpha=3),
    )
    ev = triage.field_evidence(
        ["implied_volatility_call_60"],
        by_id=pool,
        family_of={},
        dataset_fields={"ds1/MATRIX": list(pool)},
    )
    assert ev[0].crowding[0].percentile == 100.0
    assert ev[0].crowding[0].median == 2.5  # [1,2,3,12683] → (2+3)/2


# ---- 账本近邻锚 ----


def test_ledger_neighbors_summarises_all_cells_not_just_falsified():
    by_field = {
        "f1": [_row("f1", sharpe=-0.41), _row("f1", sharpe=-0.05)],
        "f2": [_row("f2", sharpe=1.2, annotation="falsified")],
    }
    out = triage.ledger_neighbors(by_field, ["f1", "f2", "f3"])
    assert out[0].n_cells == 2
    assert out[0].annotations == {"tested": 2}
    assert out[0].best_sharpe == -0.05
    assert out[1].annotations == {"falsified": 1}
    assert out[2].n_cells == 0 and out[2].best_sharpe is None
