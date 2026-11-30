"""判定装置阳性对照（issue #74）：登记表 · 判据 · 框架自检 · CLI · 留痕。

⚠️ 本文件的重点不是「跑一遍是绿的」，是**两向都测**：正常时框架不误报，
把**真装置**打断时框架必须报红。只测前者的话，「见谁都报绿」的框架会满分通过
（memory `vacuous-guard-tests`：守护测试空转的三种形态）。
"""

import errno
import json
import os

import pytest
from conftest import run_cli

from afm import controls, executor, projection, safeio, suggest

# 本仓**真实**的预注册表格形态：「两腿组合 → 判读」三列（`hypothesis-003` 同款）。
# ⚠️ 故意**不**复用 `controls` 里那两份合成文档——两份逐字节相同的样本，
# 改一处另一处不跟，两处都还绿（**静默**）。用真形态顺带把「判据不耦合表头」钉住。
BAD_PREREG = (
    "## 预注册判读\n\n| A 腿 | B 腿 | 判读 |\n|---|---|---|\n"
    "| 正 | 负 | H3 首次获得严格证据 |\n| 负 | 正 | H2 强支持 |\n"
)
# 与 BAD 的**唯一差别**：多一行失效档（装置 7 认的就是这一行），外加**前提节**。
# ⚠️ 装置 8（程序前提闸，issue #168）落地后，「合规文档」还要含前提节——
# 本常量是 `run_all(prereg=...)` 的**合规样本**，两道文档闸都得过。
GOOD_PREREG = (
    BAD_PREREG
    + "| 逐位相同 | 逐位相同 | **没测到**：实验失效 |\n"
    + "\n## 程序前提\n\n| # | 前提 | 状态 |\n|---|---|---|\n| P1 | 字段在池 | 已核实 |\n"
)


# --- 登记表的结构护栏（防「只配阳性不配阴性」）---


def test_every_device_has_both_directions():
    """每个装置两向都要有，且期望值 ≥2 种——否则恒过/恒不过的闸查不出来。"""
    for device in controls.DEVICES:
        assert any(c.fires for c in device.cases), f"{device.name} 缺阳性对照"
        assert any(not c.fires for c in device.cases), f"{device.name} 缺阴性对照"
        distinct = len({repr(c.expected) for c in device.cases})
        assert distinct >= 2, f"{device.name} 的对照期望值只有 {distinct} 种"


def test_registry_size_is_pinned():
    """SKILL.md 转述「八个装置、二十三条对照」——**文档转述要有机器守护**，否则静默漂移。"""
    assert len(controls.DEVICES) == 8
    assert sum(len(d.cases) for d in controls.DEVICES) == 23


def test_all_controls_green():
    run = controls.run_all()
    assert run["verdict"] == "green", controls.render(run)
    assert run["code_fingerprint"].startswith("sha256:")
    assert run["skipped"] is False


def test_code_fingerprint_covers_the_cli_subpackage(tmp_path):
    """#114 拆包回归钉（双谱系同中 P0/P2）：指纹必须**递归**覆盖 cli/ 子包——
    旧 `glob("*.py")` 只扫顶层，CLI 层任何修改都不再反映进留痕指纹，
    「这次对照的是哪一版装置」对拆包后的代码失查。同名文件（顶层与子包的
    `__init__.py`）都要在指纹面内且互不顶替（第二轮 B 谱系 P3）。"""
    pkg = tmp_path / "src" / "afm"
    (pkg / "cli").mkdir(parents=True)
    (pkg / "controls.py").write_text("# top\n", encoding="utf-8")
    (pkg / "__init__.py").write_text("# root\n", encoding="utf-8")
    (pkg / "cli" / "__init__.py").write_text("# cli\n", encoding="utf-8")
    (pkg / "cli" / "cmd_plan.py").write_text("# v1\n", encoding="utf-8")
    before = controls.code_fingerprint(root=tmp_path)
    assert controls.code_fingerprint(root=tmp_path) == before  # 稳定（排序确定）
    (pkg / "cli" / "cmd_plan.py").write_text("# v2\n", encoding="utf-8")
    assert controls.code_fingerprint(root=tmp_path) != before  # 子包改动必变
    (pkg / "cli" / "__init__.py").write_text("# cli!\n", encoding="utf-8")
    after = controls.code_fingerprint(root=tmp_path)
    assert after != before  # 子包同名文件（__init__.py）的内容也在指纹面内


# --- 反证：把真装置打断，框架必须报红 ---


def test_break_line_status_is_caught(monkeypatch):
    """三线判读恒返 pass ⇒ 判读装置坏了，框架必须报红。"""
    monkeypatch.setattr(suggest, "_line_status", lambda lo, hi, line: "pass")
    run = controls.run_all()
    assert run["verdict"] == "red"
    red = [d for d in run["devices"] if d["status"] == "red"]
    assert [d["name"] for d in red] == ["line_status"]


def test_break_gates_satisfied_is_caught(monkeypatch):
    """门槛满足闸恒 True ⇒ 越界也放行，框架必须报红（换一个装置证明不是单点硬编码）。"""
    monkeypatch.setattr(executor, "_gates_satisfied", lambda gates, metrics: True)
    run = controls.run_all()
    assert run["verdict"] == "red"
    red = [d for d in run["devices"] if d["status"] == "red"]
    assert [d["name"] for d in red] == ["gates_satisfied"]


def test_device_that_raises_counts_as_red(monkeypatch):
    """判据 4：装置抛异常一律记「不符期望」——**故意不把异常当开火**。

    接线坏掉（私名被改、签名变了）或对照写错都会抛异常，那必须**报红**而不是
    被读成「闸响了」。这条测试是 `except Exception` 那个宽捕存在的唯一理由
    （收窄成 `except ValueError` 时它必须变红）。
    """

    def boom(lo, hi, line):
        raise AttributeError("no attr _line_status")

    monkeypatch.setattr(suggest, "_line_status", boom)
    run = controls.run_all()
    assert run["verdict"] == "red"
    dev = next(d for d in run["devices"] if d["name"] == "line_status")
    assert dev["status"] == "red"
    assert "AttributeError" in dev["cases"][0]["actual"]  # 原文留着，人能分辨红的原因


def test_framework_selftest_passes(tmp_path):
    """框架自己的阳性对照：恒过 / 恒不过 / 常数三种坏形态都报红，正常装置报绿。"""
    ok, failures = controls.run_selftest(tmp_path)
    assert ok, failures


# --- 校准点 vs 真常量：「常量一变对照就红」不能是空头承诺 ---


def test_calibration_points_use_the_real_constants():
    """**常量由调用方喂进去**的那一路，常量变装置自己不红——另用断言钉住输入。"""
    line = next(d for d in controls.DEVICES if d.name == "line_status")
    assert {c.feed[2] for c in line.cases} == {projection.SHARPE_PLATFORM_LINE}
    gates = next(d for d in controls.DEVICES if d.name == "gates_satisfied")
    assert {c.feed[0]["min_sharpe"] for c in gates.cases} == {
        projection.SHARPE_PLATFORM_LINE
    }


def test_self_corr_calibration_still_brackets_the_real_lines():
    """**装置内部读常量**的那一路：校准点必须真的跨在真值两侧，常量一动就红。"""
    device = next(d for d in controls.DEVICES if d.name == "self_corr_status")
    by_expect = {c.expected: c.feed for c in device.cases}
    assert by_expect["fail"] >= projection.SELF_CORR_PLATFORM_LINE
    assert (
        suggest.SELF_CORR_NEAR <= by_expect["near"] < projection.SELF_CORR_PLATFORM_LINE
    )
    assert by_expect["pass"] < suggest.SELF_CORR_NEAR


# --- 装置 7：预注册判读表失效档闸 ---


def test_prereg_gate_only_the_failure_slot_separates():
    assert controls.check_prereg_verdict_text(BAD_PREREG) == (
        controls.MISSING_FAILURE_SLOT_ERROR,
    )
    assert controls.check_prereg_verdict_text(GOOD_PREREG) == ()


def test_prereg_gate_is_shape_agnostic():
    """初版耦合了发明的表头名，会把这份**合格形态**的表判成「表头缺列」——
    报出来的还不是它真正缺的那一格。这条测试钉住「不耦合形态」。"""
    # 档名与判据写在同一格（`**没测到**：…`）也算
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n| 组合 | 判读 |\n|---|---|\n| 逐位相同 | 没测到（实验失效） |\n"
        )
        == ()
    )
    # 档名独占一格也算
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n| 档 | 判据 |\n|---|---|\n| 没测到 | 逐位相同 |\n"
        )
        == ()
    )


def test_prereg_gate_other_shapes():
    assert controls.check_prereg_verdict_text("## 别的节\n\n正文。\n") != ()
    assert controls.check_prereg_verdict_text("## 判读\n\n没有表格。\n") != ()
    # 有档无判据 = 没写
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n| 档 | 判据 |\n|---|---|\n| 没测到 |  |\n"
        )
        != ()
    )
    # 只有表头也要有话说，不是静默过
    assert (
        controls.check_prereg_verdict_text("## 判读\n\n| 档 | 判据 |\n|---|---|\n")
        != ()
    )


def test_slot_list_is_self_consistent():
    """槽位清单被称为「闭合清单，扩充是一次显式编辑」——那次编辑要有护栏。

    反证过：把空串加进 `FAILURE_SLOT_NAMES`，既有测试**照过**，而「判据格是空格」
    的表会变成假绿。三条断言把这次编辑管住。
    """
    assert "" not in controls.FAILURE_SLOT_NAMES
    assert len(set(controls.FAILURE_SLOT_NAMES)) == len(controls.FAILURE_SLOT_NAMES)
    for name in controls.FAILURE_SLOT_NAMES:
        assert controls._slot_label(name) == name  # 名单自己不能被归一化吃掉
        assert name in controls.MISSING_FAILURE_SLOT_ERROR  # 文案由名单派生，不手抄


def test_prereg_gate_scans_every_table_in_the_section():
    """节里有两张表时，只看第一张会给假绿（boundary 评审 F1 的真触发路径）。"""
    doc = (
        "## 判读\n\n| 变量 | 取值 |\n|---|---|\n| a | b |\n\n"
        "| A 腿 | B 腿 | 判读 |\n|---|---|---|\n| 正 | 负 | H3 获证 |\n"
        "| 逐位相同 | 逐位相同 | **没测到**：实验失效 |\n"
    )
    assert controls.check_prereg_verdict_text(doc) == ()


def test_prereg_gate_known_limit_slot_may_sit_in_any_column():
    """**已知限度**（boundary 评审 F1，有意接受）：判据不限定列——槽位名写在
    备注列也算命中。

    取舍理由：限定列会**误伤**「| 逐位相同 | 没测到 |」这类合格写法，而「过严」
    在真预注册上已被证伪过一次（`hypothesis-003`）。它钉的是「有没有留下痕迹」，
    不是「写得对不对」——限度写进 SKILL.md，不装作没有。
    """
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n| 档 | 判据 | 备注 |\n|---|---|---|\n| 降下来 | 集中度降 50% | 没测到 |\n"
        )
        == ()
    )


def test_prereg_gate_sees_nested_and_deeper_headings():
    """`### 判读` 也要定位得到——报「缺判读节」是**假因**，会把修的人引到错方向。"""
    assert (
        controls.check_prereg_verdict_text(
            "### 判读\n\n| 组合 | 判读 |\n|---|---|\n| 逐位相同 | 没测到：实验失效 |\n"
        )
        == ()
    )
    assert "没定位到" in controls.check_prereg_verdict_text("## 别的节\n\n正文。\n")[0]
    # ⚠️ 单行 `| a | b |` **不是表**——GFM 要求分隔行（手写版曾认它，那是错的）
    assert (
        controls.check_prereg_verdict_text("### 判读\n\n| 逐位相同 | 没测到 |\n") != ()
    )


def test_prereg_gate_ignores_header_row_and_fenced_blocks():
    """两处**假绿**（评审 P1）：表头行只写列名、围栏代码块里的是示例——都不算档。"""
    # 表头写了「没测到」当列名，数据行缺格 → 不许过
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n| 没测到 | 说明 |\n|---|---|\n"
            "| 降下来 | 降幅 > 50% |\n| 没降下来 | 变化 < 5% |\n"
        )
        != ()
    )
    # 围栏代码块里的示例表 → 不算
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n```md\n| 档 | 判据 |\n|---|---|\n| 没测到 | 逐位相同 |\n```\n"
        )
        != ()
    )


def test_prereg_gate_blank_rule_column_is_not_escaped_by_invisibles():
    """Cf 类不可见字符（零宽空格 U+200B、左右标记 U+200E）绕过 `str.strip()`——
    而「有档无判据」正是闸要抓的那一格。按 Unicode 类别判，列清单必然漏。"""
    for invisible in ("\u200b", "\u200e", "\ufeff"):
        assert (
            controls.check_prereg_verdict_text(
                f"## 判读\n\n| 档 | 判据 |\n|---|---|\n| 没测到 | {invisible} |\n"
            )
            != ()
        )
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n| 档 | 判据 |\n|---|---|\n| 没测到 | 　 |\n"
        )
        != ()
    )


def test_trace_failure_leaves_no_tmp_garbage(run_dir, monkeypatch):
    """写失败（磁盘满/被 kill）不许在留痕目录里攒 `.tmp-*`。"""
    import os as _os

    monkeypatch.setattr(
        _os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError("满"))
    )
    with pytest.raises(OSError):
        controls.write_trace(controls.run_all())
    assert not list((run_dir / "controls").glob(".*tmp*"))


def test_prereg_gate_any_complete_failure_row_passes():
    """同一个失效档写了两行、第一行漏填判据——**不该把写对的第二行一起否掉**（评审 P2）。"""
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n| 档 | 判据 |\n|---|---|\n| 没测到 |  |\n| 没测到 | 两腿逐位相同 |\n"
        )
        == ()
    )
    # 两行都空才是真的没写
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n| 档 | 判据 |\n|---|---|\n| 没测到 |  |\n| 没测到 |  |\n"
        )
        != ()
    )


# --- 装置 8：预注册程序前提闸（issue #168）---


def test_premise_gate_two_way():
    """两向都要有：没有「前提」节 ⇒ 开火；有节有表 ⇒ 不响。"""
    assert controls.check_prereg_premises_text("## 一、唯一问题\n\n正文。\n") == (
        controls.MISSING_PREMISE_SECTION_ERROR,
    )
    assert (
        controls.check_prereg_premises_text(
            "## 程序前提\n\n| # | 前提 | 状态 |\n|---|---|---|\n"
            "| P1 | 字段在池 | 未核实 |\n"
        )
        == ()
    )


def test_premise_gate_empty_table_is_not_silently_green():
    """只有表头 = 没写；不许静默过。"""
    assert controls.check_prereg_premises_text(
        "## 程序前提\n\n| # | 前提 | 状态 |\n|---|---|---|\n"
    ) == (controls.EMPTY_PREMISE_TABLE_ERROR,)


def test_premise_gate_accepts_deeper_headings():
    """`### 程序前提` / 含「前提」二字的四级标题都认——不耦合具体标题名。"""
    assert (
        controls.check_prereg_premises_text(
            "### 程序前提\n\n| # | 前提 | 状态 |\n|---|---|---|\n| P1 | 字段在池 | 已核 |\n"
        )
        == ()
    )


def test_premise_gate_does_not_police_status_words():
    """⛔ **反证：本闸不许认「状态词」**——钉住「撤掉闭合清单」这个设计决定。

    初版把状态写成 `已验证` / `未验证` 的闭合清单，拿本仓**真预注册**一试就红：
    `hypothesis-022` 写的是 `未核实` / `发前已实测` / `元数据已核`，一个都不在清单里。
    「状态」的表达是**开放集合**，枚举必漏；而**假红是最坏的失败**
    （装置 7 的原文：合格的预注册被报成格式错）。
    ⇒ 本条测试：**五花八门的状态写法一律不许构成红**。谁要把清单加回来，先过这条。
    """
    for status in (
        "未核实",
        "发前已实测",
        "元数据已核",
        "✅ **已验证**",
        "⚠️ **未验证**",
        "豁免",
        "还没想",
    ):
        assert (
            controls.check_prereg_premises_text(
                f"## 程序前提\n\n| # | 前提 | 状态 |\n|---|---|---|\n| P1 | 字段在池 | {status} |\n"
            )
            == ()
        ), f"状态写法「{status}」不该构成红"


def test_glue_strips_symbol_and_mark_categories():
    """`_glue` 必须剥掉**符号类（S*）与组合标记类（M*）**——两类都是一次真实假红换来的。

    `⚠️` = `⚠`(`So`) + `️`(`U+FE0F`, `Mn`)：只补 `S*` 会**卡在 `U+FE0F` 上**，
    整格成了 `'️ 未验证'`，状态认不出（装置 8 落地时对照连抓两次）。
    这里是**装置 7 的行为**测试（`_glue` 是共享构件）：
    「其它格只写一个 emoji」不算判据 ⇒ 有档无判据 ⇒ 必须红。
    """
    for decor in ("✅", "⚠️", "⭐", "🔥"):
        assert (
            controls.check_prereg_verdict_text(
                f"## 判读\n\n| 档 | 判据 |\n|---|---|\n| 没测到 | {decor} |\n"
            )
            != ()
        ), f"只写「{decor}」不算判据"


def test_prereg_gate_fenced_heading_does_not_hijack():
    """围栏代码块里的 `## 判读` 是**示例**，不该劫持真节（评审 P1）。"""
    doc = (
        "```md\n## 判读\n\n| 档 | 判据 |\n|---|---|\n| 没测到 | 逐位相同 |\n```\n\n"
        "## 判读\n\n| A 腿 | B 腿 | 判读 |\n|---|---|---|\n| 正 | 负 | H3 获证 |\n"
    )
    assert controls.check_prereg_verdict_text(doc) == (
        controls.MISSING_FAILURE_SLOT_ERROR,
    )


def test_prereg_gate_single_column_slot_with_rule_passes():
    """单列表里「档名：判据」写在同一格——没有「其它单元格」可看，照样算写全（评审 P1）。"""
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n| 判读 |\n|---|\n| **没测到**：两腿五个指标逐位相同 |\n"
        )
        == ()
    )
    # 只有档名、冒号后空着 → 仍是没写
    assert (
        controls.check_prereg_verdict_text("## 判读\n\n| 判读 |\n|---|\n| 没测到： |\n")
        != ()
    )


def test_prereg_gate_all_tables_scanned_before_verdict():
    """前一张表有「有档无判据」的行、后一张写全了——不该被前者提前否掉（评审 P2）。"""
    doc = (
        "## 判读\n\n| 变量 | 说明 |\n|---|---|\n| 没测到 |  |\n\n"
        "| A 腿 | B 腿 | 判读 |\n|---|---|---|\n"
        "| 逐位相同 | 逐位相同 | **没测到**：实验失效 |\n"
    )
    assert controls.check_prereg_verdict_text(doc) == ()


def test_prereg_gate_only_counts_real_tables():
    """**只有真表格才算**：围栏 / HTML 注释 / 引用块 / 缩进代码块 / 嵌套围栏里的「表」
    都不是 Markdown 表格，一律不放过（这五条是第四、五轮评审给出的真反例）。

    旧的手写解析认不出它们（五条**假绿**）；`markdown-it-py` 按标准判，天然不认。
    """
    cases = {
        "四反引号围栏里的三反引号块（嵌套）": (
            "## 判读\n\n````md\n```python\n| 档 | 判据 |\n|---|---|\n"
            "| 没测到 | 逐位相同 |\n```\n````\n"
        ),
        "HTML 注释里的表": (
            "## 判读\n\n<!--\n| 档 | 判据 |\n|---|---|\n| 没测到 | 逐位相同 |\n-->\n"
        ),
        "引用块里的表": (
            "## 判读\n\n> | 组合 | 判读 |\n> |---|---|\n> | 逐位相同 | 没测到：失效 |\n"
        ),
        "缩进代码块里的表": (
            "## 判读\n\n正文。\n\n    | 档 | 判据 |\n    |---|---|\n    | 没测到 | 逐位相同 |\n"
        ),
        "<pre> HTML 块里的表": (
            "## 判读\n\n<pre>\n| 档 | 判据 |\n|---|---|\n| 没测到 | 逐位相同 |\n</pre>\n"
        ),
        "TAB 缩进代码块里的表": (
            "## 判读\n\n\t| 档 | 判据 |\n\t|---|---|\n\t| 没测到 | 逐位相同 |\n"
        ),
        "无分隔行的「表」（GFM 要求分隔行）": (
            "## 判读\n\n| 没测到 | 说明 |\n| 降下来 | 降幅 > 50% |\n"
        ),
    }
    for label, doc in cases.items():
        assert controls.check_prereg_verdict_text(doc), f"{label} 不该放过"


def test_prereg_gate_ignores_fake_tables_but_keeps_real_one():
    """伪表不影响真表：示例表在围栏里、真表在节里 ⇒ 该过。"""
    doc = (
        "## 判读\n\n```md\n| 档 | 判据 |\n|---|---|\n| 没测到 | 只是示例 |\n```\n\n"
        "| 组合 | 判读 |\n|---|---|\n| 逐位相同 | **没测到**：实验失效 |\n"
    )
    assert controls.check_prereg_verdict_text(doc) == ()


def test_prereg_gate_inline_html_comment_is_content_not_a_block():
    """单元格**行内**的 `<!-- … -->` 是内容，不是块级构造——不该把整行判成认不出（假红）。"""
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n| 档 | 判据 |\n|---|---|\n| 没测到 | 逐位相同 <!-- G21 --> |\n"
        )
        == ()
    )
    # 缩进「围栏」是缩进代码块，后面的真表照样算
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n    ```text\n| 档 | 判据 |\n|---|---|\n| 没测到 | 逐位相同 |\n"
        )
        == ()
    )


def test_prereg_gate_does_not_false_red_on_ordinary_prose():
    """白名单**只盯含竖线的行**——正文/列表/引用文本/小标题一律放行。

    宽白名单会把这些全打红（实测连本技能自己的 SKILL.md 都中），那是无意义的噪音。
    """
    doc = (
        "## 判读\n\n"
        "> ⚠️ 这是一句引用说明，里面没有竖线。\n\n"
        "- 第一条注意事项\n- 第二条注意事项\n\n"
        "### 子标题也允许\n\n"
        "| 档 | 判据 |\n|---|---|\n| 没测到 | 两腿逐位相同 |\n"
    )
    assert controls.check_prereg_verdict_text(doc) == ()


def test_prereg_gate_escaped_pipe_is_not_a_column_separator():
    """转义竖线 `\\|` 是**单元格内容**，不是列分隔符——不许靠它伪造出槽位格（评审 P1）。"""
    doc = (
        "## 判读\n\n| 组合 | 判读 |\n|---|---|\n"
        "| G21 | 备注 \\| 没测到：本发无可判读差异 |\n"
    )
    assert controls.check_prereg_verdict_text(doc) != ()


def test_prereg_gate_sees_indented_heading():
    """CommonMark 允许标题前有至多 3 个空格；认不出会报**假因**（评审 P2）。"""
    assert (
        controls.check_prereg_verdict_text(
            "  ### 判读\n\n| 组合 | 判读 |\n|---|---|\n| 逐位相同 | 没测到：实验失效 |\n"
        )
        == ()
    )


def test_prereg_gate_tail_must_be_real_rule_text():
    """同格写法的 tail 也要过 `_blank`：`没测到：<零宽空格>` 的 tail 非空但**不是判据**。

    这一条是第六轮评审的 P1 假绿——`tail` 只判真值，Cf 字符就绕过去了。
    """
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n| 判读 |\n|---|\n| 没测到：\u200b |\n"
        )
        != ()
    )


def test_prereg_gate_tail_splits_on_the_slot_name_not_a_separator_list():
    """判据按**已知档名**切，不按分隔符枚举——分隔符是开放集合，枚举必漏（第六轮 P2）。

    `没测到。判据`（中文句号）与 `__没测到__：判据`（下划线强调）都该认。
    """
    for doc in (
        "## 判读\n\n| 判读 |\n|---|\n| 没测到。两腿五个指标逐位相同 |\n",
        "## 判读\n\n| 判读 |\n|---|\n| __没测到__：两腿五个指标逐位相同 |\n",
        "## 判读\n\n| 判读 |\n|---|\n| 没测到（两腿逐位相同） |\n",
    ):
        assert controls.check_prereg_verdict_text(doc) == (), doc
    # 反面：正文式「本发没测到差异」不以档名开头 → 不是档
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n| 组合 | 判读 |\n|---|---|\n| a | 本发没测到差异 |\n"
        )
        != ()
    )


def test_prereg_gate_only_top_level_headings_open_a_section():
    """引用块里的 `### 判读` 是引用，不是节——顶层表格不该被它收进去（第六轮 P3）。"""
    assert (
        controls.check_prereg_verdict_text(
            "> ### 判读\n>\n> 引用里的示例。\n\n"
            "| 两腿 | 判读 |\n|---|---|\n| 逐位相同 | 没测到：实验失效 |\n"
        )
        != ()
    )


def test_prereg_gate_reads_inline_text_not_raw_markdown():
    """单元格取**纯文本**（走 `children`），不是 inline 原文——两面都得对（第七轮 P1/P2）。

    - `没测到<br>`：尾巴是 `<br>`，看着非空其实**没有判据** ⇒ 必须报红（假绿）
    - `[没测到](url)`：原文以 `[` 开头认不出档名 ⇒ 必须放过（假红）
    """
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n| 判读 |\n|---|\n| 没测到<br> |\n"
        )
        != ()
    )
    for doc in (
        (
            "## 判读\n\n| 档 | 判据 |\n|---|---|\n"
            "| [没测到](https://example.com) | 两腿五个指标逐位相同 |\n"
        ),
        "## 判读\n\n| 判读 |\n|---|\n| `没测到`：逐位相同 |\n",
        "## 判读\n\n| 判读 |\n|---|\n| **没测到**：（实验失效） |\n",
    ):
        assert controls.check_prereg_verdict_text(doc) == (), doc


def test_prereg_gate_edge_stripping_uses_unicode_categories():
    """两端剥的是**标点/空白/不可见**（按 Unicode 类别），不是一张清单。

    ⛔ 清单被评审连抓两次：第六轮漏了 `。`、第八轮漏了 `……`。
    标点是开放集合，枚举必漏——按 `P*`/`Z*`/`Cf` 类别剥，一次收住。
    """
    # 只有标点的尾巴 = 没有判据
    for tail in ("……", "…… ", "：", "——", "…", "<br>"):
        assert (
            controls.check_prereg_verdict_text(
                f"## 判读\n\n| 判读 |\n|---|\n| 没测到{tail} |\n"
            )
            != ()
        ), tail
    # 各类分隔符后接真判据 = 有判据
    for sep in ("：", "。", "（", "，", "—", " \t", "、", "__"):
        assert (
            controls.check_prereg_verdict_text(
                f"## 判读\n\n| 判读 |\n|---|\n| 没测到{sep}两腿逐位相同 |\n"
            )
            == ()
        ), sep


def test_prereg_gate_other_cells_use_the_same_judgment_as_the_tail():
    """「算不算有内容」**只有一把尺子**：其它格与同格 tail 走同一个判定。

    第九轮 P1-a：第八轮把剥边机制换成了按类别，但只接在 tail 上，
    其它格仍走旧尺子（只剥空白+Cf）⇒ `| 没测到 | …… |` 的「……」被判成有判据。
    """
    for filler in ("……", "…", "——", "：", "`*`", "  "):
        assert (
            controls.check_prereg_verdict_text(
                f"## 判读\n\n| 档 | 判据 |\n|---|---|\n| 没测到 | {filler} |\n"
            )
            != ()
        ), filler
    # 有真判据仍然过
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n| 档 | 判据 |\n|---|---|\n| 没测到 | 两腿逐位相同 |\n"
        )
        == ()
    )


def test_prereg_gate_scans_every_verdict_section():
    """节也**扫全部**，不取第一个——与「扫全部表」同一条纪律（第九轮 P1-b）。

    前面若有个「## 判读说明」节（它里面没有表），只取第一个会直接报红，
    看不到后面真正的判读节。
    """
    assert (
        controls.check_prereg_verdict_text(
            "## 判读说明\n\n术语说明。\n\n## 预注册判读\n\n"
            "| 两腿组合 | 判读 |\n|---|---|\n| 逐位相同 | 没测到：实验失效 |\n"
        )
        == ()
    )
    # 真节缺格时照旧报红（不能因为「扫全部」就放过）
    assert controls.check_prereg_verdict_text(
        "## 判读说明\n\n术语。\n\n## 预注册判读\n\n"
        "| 两腿组合 | 判读 |\n|---|---|\n| 正 | 负 | 集中度降了 |\n"
    ) == (controls.MISSING_FAILURE_SLOT_ERROR,)


def test_prereg_gate_rejects_prose_mention():
    """正文里提一句「本发没测到差异」不算——否则整张表都能被洗成合格。"""
    assert (
        controls.check_prereg_verdict_text(
            "## 判读\n\n| 组合 | 判读 |\n|---|---|\n| a | 本发没测到差异 |\n"
        )
        != ()
    )


def test_prereg_missing_file_is_content_error_not_env_error(tmp_path):
    """缺文件 = 检查不过（1）；**读不了** = 环境不对（2）——与姊妹技能同款切分。"""
    assert controls.check_prereg_verdict_table(tmp_path / "nope.md") != ()
    directory = tmp_path / "a-directory"
    directory.mkdir()
    with pytest.raises(controls.ENV_ERRORS):
        controls.check_prereg_verdict_table(directory)


def test_run_all_with_real_prereg_doc(tmp_path):
    """真文档是**真检查**不是对照：红绿随文档走，不影响装置 7 自己的对照。"""
    bad = tmp_path / "bad.md"
    bad.write_text(BAD_PREREG, encoding="utf-8")
    good = tmp_path / "good.md"
    good.write_text(GOOD_PREREG, encoding="utf-8")

    red = controls.run_all(prereg=bad)
    assert red["verdict"] == "red"
    assert red["prereg_check"]["ok"] is False
    assert all(d["status"] == "green" for d in red["devices"])  # 装置本身没坏

    green = controls.run_all(prereg=good)
    assert green["verdict"] == "green"
    assert green["prereg_check"]["ok"] is True


# --- 留痕：命名不许撞、写入不许半截、写不下要报对码 ---


def test_trace_names_do_not_collide_within_a_second(run_dir):
    """同秒多次留痕**不许**互相覆盖。

    实测过：秒级名 + 无条件覆盖 ⇒ 同秒四条命令只落一份，前三次连痕迹都没有
    ——而留痕正是本技能唯一的新增产出物。
    """
    run = controls.run_all()
    written = [controls.write_trace(run) for _ in range(4)]
    assert len(set(written)) == 4
    assert len(list((run_dir / "controls").glob("*.json"))) == 4
    assert not list((run_dir / "controls").glob(".*tmp*"))  # 临时件清理干净


def test_same_second_plans_do_not_steal_each_others_trace(run_dir):
    """两条 plan 落在同一秒：各拿各的留痕，谁也别顶掉谁（一次写成，无重写路径）。"""
    first, second = controls.run_all(), controls.run_all()
    p1 = controls.write_trace(first, plan_id="PLAN-A")
    p2 = controls.write_trace(second, plan_id="PLAN-B")
    assert p1 != p2
    assert json.loads(p1.read_text())["plan_id"] == "PLAN-A"
    assert json.loads(p2.read_text())["plan_id"] == "PLAN-B"


def test_trace_refuses_a_swapped_publish(run_dir, monkeypatch):
    """留痕的**发布物**被掉包 ⇒ loud fail——证明本处真的走 `safeio`（issue #100）。

    本处原先是独立的一份旧手法（可预测 pid 临时名 + `write_text` 跟随 symlink +
    无发布后核对）。**回退它不会让 `tests/test_safeio.py` 变红**——判据在那边仍然被
    覆盖，只是这条通道不再经过它。故每个调用点各有一条自己的守卫
    （memory `vacuous-guard-tests`：红的未必是你要的那道闸）。
    """
    outside = run_dir.parent / "outside-trace.json"
    outside.write_text("外部内容", encoding="utf-8")

    def link_as_symlink(src, dst, **kw):
        os.symlink(outside, dst)  # Linux 上 os.link 对 symlink 源的实况

    monkeypatch.setattr(safeio.os, "link", link_as_symlink)
    with pytest.raises(ValueError, match="不是常规文件"):
        controls.write_trace(controls.run_all())
    assert outside.read_text(encoding="utf-8") == "外部内容"  # 外部文件没被写穿
    assert not list((run_dir / "controls").glob("*.json")), "撤掉异常发布物"


def test_trace_never_writes_through_a_symlinked_temp_name(run_dir, monkeypatch):
    """临时名被预置 symlink ⇒ 不写穿——证明本处的**写入侧**也走 `safeio`（第 1 轮 P2）。

    上一条 patch 的是 `os.link`，只压到**发布侧**；若本处私藏一份「带发布后核对、
    但临时名仍用 `write_text`」的实现，上一条照样绿，而预置临时 symlink 仍会写穿
    （memory `vacuous-guard-tests`：红的未必是你要的那道闸）。本条压的是写入侧：
    临时名带随机段（预置本不可行），固定随机源把它变成**可复现的攻击面**，
    照妖镜是最后的**字节断言**。
    """
    run = controls.run_all()
    run["run_at"] = "2026-09-18T12:00:00Z"  # 钉住秒级名：`20260918-120000.json`
    directory = run_dir / "controls"
    directory.mkdir(parents=True, exist_ok=True)
    outside = run_dir.parent / "outside-trace-tmp.json"
    outside.write_text("外部文件原文", encoding="utf-8")
    monkeypatch.setattr(os, "urandom", lambda n: b"\x00" * n)
    tmp = directory / f".20260918-120000.json.tmp-{os.getpid()}-{'00' * 4}"
    tmp.symlink_to(outside)

    with pytest.raises(OSError) as excinfo:
        controls.write_trace(run)
    assert excinfo.value.errno == errno.EEXIST  # O_EXCL 开火，不是顺着 symlink 写
    assert outside.read_text(encoding="utf-8") == "外部文件原文"
    assert not list(directory.glob("*.json")), "一个字节也没落进留痕目录"


# --- CLI ---


def test_cli_controls_green_and_leaves_trace(run_dir, capsys):
    assert run_cli("controls")[0] == 0
    out = capsys.readouterr().out
    assert "结论：green" in out
    traces = list((run_dir / "controls").glob("*.json"))
    assert len(traces) == 1
    trace = json.loads(traces[0].read_text())
    assert trace["verdict"] == "green"
    assert trace["devices"]
    assert trace["plan_id"] is None


def test_cli_controls_selftest(run_dir, capsys):
    assert run_cli("controls", "--selftest")[0] == 0
    assert "框架自检全过" in capsys.readouterr().out
    # 自检不写留痕（它不是一个 run 产物）
    assert not list((run_dir / "controls").glob("*.json"))


def test_cli_controls_prereg_bad_exits_1(run_dir, tmp_path, capsys):
    bad = tmp_path / "bad.md"
    bad.write_text(BAD_PREREG, encoding="utf-8")
    assert run_cli("controls", "--prereg", str(bad))[0] == 1
    assert "真文档不过闸" in capsys.readouterr().out


def test_cli_controls_rejects_selftest_with_prereg(run_dir, tmp_path, capsys):
    """同时传会让真文档被静默跳过——拒绝，别让人以为查了（评审 P2）。"""
    doc = tmp_path / "bad.md"
    doc.write_text(BAD_PREREG, encoding="utf-8")
    assert run_cli("controls", "--selftest", "--prereg", str(doc))[0] == 2
    assert "不能同时传" in capsys.readouterr().err


def test_cli_controls_prereg_unreadable_exits_2(run_dir, tmp_path, capsys):
    """「2 环境不对」必须真的产得出来——否则调用方按它分支就是静默错。"""
    directory = tmp_path / "a-directory"
    directory.mkdir()
    assert run_cli("controls", "--prereg", str(directory))[0] == 2
    assert "环境不对" in capsys.readouterr().err


def test_cli_controls_unwritable_trace_dir_exits_2(run_dir, capsys):
    """留痕目录占成普通文件：报 2（修目录），不是 1（查判据）。"""
    controls_dir = run_dir / "controls"
    controls_dir.rmdir()
    controls_dir.write_text("占位")
    assert run_cli("controls")[0] == 2
    # ⚠️ 断「留痕」而不断「留痕目录不可写」：那条消息的前缀在**别的失败类**下是错的
    # （第 3 轮 concurrency P2 让调用点也捕 `ValueError`——发布后判据不过时报「目录不可写」
    # 会把人指向错误的方向），故文案改中性；这里仍要证明「说清是哪一步、为什么」。
    err = capsys.readouterr().err
    assert "留痕" in err
    assert "controls" in err  # 原始 OSError 带路径，operator 能直接定位
