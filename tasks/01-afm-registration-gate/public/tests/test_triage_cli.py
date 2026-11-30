"""`afm triage finalize` 的判据测试（issue #73 · 含双谱系评审整改）。

**每一条都对应一次真实发生过的失效**——触发输入抄自评审报告，不是假想的边界。
全程走合成 fixture、`AFM_RUN_DIR` 指向不存在的路径 ⇒ 不读 `state/run/`，能进 CI。
"""

import argparse
import errno
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys

import pytest
from conftest import run_cli

from afm import safeio
from afm.cli.cmd_triage_finalize import _triage_finalize

REPO = pathlib.Path(__file__).resolve().parent.parent
# 合成卡文件的落点（仓内、gitignored；evidence 的 `file` 约定相对仓根）
# ⚠️ **必须按 xdist worker 分目录**（issue #171）：卡文件名**只由卡键决定**
#    （全文件 62 处用 `s#1` 这类固定键），而 `pytest -n N` 的多个 worker **并发**
#    写同一批文件名 ⇒ 互相覆盖 ⇒ 被测代码 fail-closed 重算 `source_sha256` 时对不上
#    ⇒ 假红（本机可复现：`n=2` 三跑两红 · `n=4` 三跑两红 · `n=8` 一次红四条；
#    撞上哪条随机——CI 撞的与本地撞的不是同一批）。
#    **同 worker 内的测试是串行的**，故按 worker 隔离即消除竞态；
#    单进程跑（`-p no:xdist`）时回落 `single`。
CARD_DIR = (
    REPO
    / "_tmp"
    / "20260917-pytest-cards"
    / os.environ.get("PYTEST_XDIST_WORKER", "single")
)

GOOD_RUBRIC = """# 合成 rubric（测试用）

### A1 · 机制增量

合成 fixture 的 A1 判据正文：与账本全部已测机制不同族，且范式级拥挤度低。

### A2 · 区分性质量

合成 fixture 的 A2 判据正文：两个预测给出方向或形态不同的观测。

### A3 · 决策价值

合成 fixture 的 A3 判据正文：正负结果各自指名下一步，且两者不同。

### A4 · 封族核验

合成 fixture 的 A4 判据正文：方向不在任何已封族里，且卡里显式核过。

> **本轮仪器**：合成 fixture——WQ USA / TOP3000 / Delay-1，字段池 4367 字段（测试用）。
"""

BAD_TITLE = "合成坏卡（阳性对照，不是真假设）"


def _card(key, score, *, synthetic=False, **extra):
    c = {
        "key": key,
        "number": key.rsplit("#", 1)[-1],
        "title": BAD_TITLE if synthetic else f"卡 {key}",
        "score": score,
        "why": "理由",
        "synthetic": synthetic,
        # A5 必填句（issue #149）：全卡必填，缺一即拒跑
        "fails_on": "UNKNOWN",
        "fails_on_evidence": "合成 fixture：无账本实测，缺数据",
        "instrument": {
            "needs": "n",
            "have": "误差 0.3 vs 效应 0.5",
            "swappable": "换得了",
        },
    }
    c.update(extra)
    return c


def _scores(cards, **extra):
    return {
        "judge": "test",
        "dimensions": ["A1", "A2", "A3", "A4"],
        "control_sank": True,
        "cards": cards,
        **extra,
    }


def _evidence(keys, *, warnings=False, check_stats=None):
    cards = [
        {
            "key": k,
            "number": k.rsplit("#", 1)[-1],
            "title": f"卡 {k}",
            "fields": ["f1"],
            # ⚠️ 指纹核对是 **fail-closed** 的：`file` + `source_sha256` 缺一即阻断
            # （评审 A：原版「没哈希就跳过」= 删一行就能让证据绑定失效）。
            # `file` 的真实值由 fixture 写卡时填（路径**相对仓根**，与 evidence 的约定一致）。
        }
        for k in keys
    ]
    # 账本近邻锚的闸读数（issue #149）：给了它，finalize 就要求本卡**点名那条撞过的闸**。
    if check_stats:
        for _c in cards:
            _c["ledger"] = [{"field": "f1", "check_stats": check_stats}]
    if warnings:
        cards.append({"key": "s#<parse-warnings>", "warnings": ["像卡标题但不是"]})
    return {
        "card_count": len(keys),
        "cards": cards,
        "referenced_fields": {"f1": True, "ghost_field_xxx": False},
        "synthetic_bad_card": {"number": "0", "title": BAD_TITLE, "fields": ["f1"]},
    }


@pytest.fixture
def env(tmp_path):
    """三份输入 + 一个跑 finalize 的调用器（全部落在 tmp_path 里）。"""

    def _write(name, obj, *, text=False):
        p = tmp_path / name
        p.write_text(
            obj if text else json.dumps(obj, ensure_ascii=False), encoding="utf-8"
        )
        return p

    def run(scores, evidence, rubric=GOOD_RUBRIC, *, top=2, out_name="out"):
        # 合成卡文件 + 指纹：fail-closed 的核验要求 `file` 真实存在且哈希对得上
        for _c in evidence.get("cards", []):
            if not isinstance(_c, dict) or "warnings" in _c:
                continue  # 坏形态（None 等）留给被测的 schema 闸去拦
            # ⚠️ 卡文件必须落在**仓内**（evidence 的 `file` 是相对仓根的路径）；
            # 落 `_tmp/` 下（过程材料区，gitignored）。
            _fp = CARD_DIR / f"{_c['key'].replace('#', '_')}.md"
            _fp.parent.mkdir(parents=True, exist_ok=True)
            _fp.write_text(f"# {_c['key']}\n", encoding="utf-8")
            _c["file"] = str(_fp.relative_to(REPO))
            _c["source_sha256"] = hashlib.sha256(_fp.read_bytes()).hexdigest()
        sp = _write("scores.json", scores)
        ep = _write("evidence.json", evidence)
        rp = _write("rubric.md", rubric, text=True)
        out = tmp_path / out_name
        proc = subprocess.run(
            check=False,
            args=[
                sys.executable,
                "-m",
                "afm",
                "triage",
                "finalize",
                "--scores",
                str(sp),
                "--evidence",
                str(ep),
                "--rubric",
                str(rp),
                "--out-dir",
                str(out),
                "--top",
                str(top),
            ],
            cwd=REPO,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PYTHONPATH": str(REPO / "src"),
                "AFM_RUN_DIR": str(tmp_path / "no-such-run-dir"),
            },
        )
        return proc.returncode, proc.stdout + proc.stderr, out

    return run


def _ok_scores():
    return _scores([_card("s#1", 7), _card("s#2", 3), _card("0", 0, synthetic=True)])


# ---- issue #148：文档里的 schema 是**可执行的正本**，不是散文 ----


def _doc_schema_example() -> dict:
    """逐字取 `references/rubric.md` 里那段 schema json。

    ⛔ 这是本文件里**唯一**一处**读真文档**的地方（其余 fixture 都自带合成 rubric）：
    「照文档逐字写会不会红」这件事，只有读真文档才答得了——合成 fixture 答的是
    「照我的 fixture 写会不会红」。
    """
    text = (REPO / "skills" / "afm-triage" / "references" / "rubric.md").read_text(
        encoding="utf-8"
    )
    blocks = re.findall(r"```json\n(.*?)\n```", text, re.DOTALL)
    assert blocks, "rubric.md 里找不到 json 代码块——正本没了"
    # 取 cards 里带 key 的那块（文件里只有这一块是 scores schema）
    for b in blocks:
        obj = json.loads(b)
        if isinstance(obj, dict) and "cards" in obj:
            return obj
    raise AssertionError("rubric.md 的 json 块里没有带 cards 的 schema")


def _fill_placeholders(obj, values):
    """把文档示例里的 `<…>` 占位换成真值（文档写的是**模板**，跑之前要填）。

    ⚠️ **只填本文档里真有的那些**：`values` 是「本测试知道怎么填的全部占位符」，
    而文档可以不含其中某几个（示例随版本增删字段）。硬编码全部 ⇒ 文档一精简
    测试就 KeyError——那是**测试脆**，不是文档错。
    """
    if isinstance(obj, dict):
        return {k: _fill_placeholders(v, values) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_fill_placeholders(v, values) for v in obj]
    if isinstance(obj, str) and obj.startswith("<") and obj.endswith(">"):
        return values.get(obj, obj)
    return obj


def test_rubric_doc_schema_is_executable(env):
    """**照 `rubric.md` 的示例逐字构造 scores.json，finalize 必须退出码 0。**

    这是 issue #148 的复现测试：示例里缺 `number` 时，合成坏卡的身份核对
    （`cmd_triage_finalize` 拿 scores 的 `number` 比坏卡编号）判不过 ⇒ exit 1。
    ⚠️ 它还顺带守住一件事：示例里 `swappable` 的值写成一个 `<…>` 占位时，
    那次拒跑**不是缺陷**（模板本来就该留占位）——所以本测试只填**值的位置**，
    不动 rubric 的**判据文字**。
    """
    example = _doc_schema_example()
    real_cards = [c for c in example["cards"] if not c["synthetic"]]
    assert real_cards, "rubric.md 的示例里没有真卡"
    real = _fill_placeholders(
        real_cards[0],
        {
            "<卡名>": "卡 001_mechanism-cards#1",
            "<为什么是这个分——逐维一句话，指名证据；A5 的扣分也在这一句里说明>": "逐维一句话理由",
            "<LOW_SHARPE | HIGH_TURNOVER | … | UNKNOWN——这一发若失败最可能死在哪条线>": "UNKNOWN",
            "<依据：账本实测（点名哪些字段）· 字段属性代理 · 或数据缺口>": "合成 fixture：无账本实测",
            "<需要什么：字段/数据集/聚合方式/语义前提>": "需要 f1",
            "<现有为什么不够——量化：误差 vs 效应量>": "误差 0.3 vs 效应 0.5",
            "<换得了 | 拿得到但有代价 | 只有这一台且换不了——三选一，后面可跟一句说明>": "换得了",
        },
    )
    # ⛔ **示例的 `key` / `number` 原样保留、不许在测试里补**（评审 A P2）：
    # 此前这里手写 `real["key"]="s#1"; real["number"]="1"`——那等于**测试自己把
    # 文档缺的字段补上了**，于是「文档缺 number」这个缺陷**测不出来**（一条
    # 自证式的绿）。现在 fixture 去适配示例：卡就用示例写的那个 key。
    doc_key = str(real["key"])
    bad = dict(real)
    bad.update(
        {
            "key": "0",
            "number": "0",
            "synthetic": True,
            "title": BAD_TITLE,
            "score": 0,
            "why": "同义反复，无区分性观测",
        }
    )
    scores = {
        **{k: v for k, v in example.items() if k != "cards"},
        "judge": "doc-schema-test",
        "cards": [real, bad],
    }
    ev = _evidence([doc_key])
    ev["cards"][0]["fields"] = ["f1"]
    rc, out, _ = env(scores, ev)
    assert rc == 0, f"照 rubric.md 的 schema 逐字写却跑不过：\n{out}"


def test_missing_number_is_rejected(env):
    """缺 `number` 必须**明着拒**，不是静默放过（#148 的失效面）。"""
    s = _ok_scores()
    del s["cards"][0]["number"]
    rc, out, _ = env(s, _evidence(["s#1", "s#2"]))
    assert rc == 2, out
    assert "number" in out


# ---- issue #150：报出了「不可用」，渲染形态必须跟着改 ----


def test_unusable_ranking_renders_no_ordered_list(env):
    """`ranking_usable=false` ⇒ 产物里**不许出现任何有序序号**（issue #150 现象 1）。

    由来：`manifest` 如实报了不可用、`shortlist.md` 顶部也写了「按卡号次级序取的」，
    正文却照样输出 `### 入围 1 / 2 / 3`——**下游把带序号的名单读成了合法排序**
    （项目自己的对抗评审判定：「top-3 是卡号序取的、不是合法排序」）。
    判据 5 此前只把 `ranking_usable` 做成了**字段**，没约束**渲染形态**。
    """
    # 三张同分 ⇒ 入围边界同分 ⇒ ranking_usable=false
    s = _scores(
        [
            _card("s#1", 7),
            _card("s#2", 7),
            _card("s#3", 7),
            _card("0", 0, synthetic=True),
        ]
    )
    rc, out, d = env(s, _evidence(["s#1", "s#2", "s#3"]), top=2)
    assert rc == 0, out
    m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    assert m["ranking_usable"] is False, "输入没造成「不可用」——本测试就问不到它"
    md = (d / "shortlist.md").read_text(encoding="utf-8")
    assert "### 入围" not in md, f"报了不可用却仍渲染有序序号：\n{md[:500]}"
    assert "### 并列候选" in md, "并列候选段落没渲染出来"


def test_usable_ranking_still_ordered(env):
    """边界可分辨时**保持**有序形态——别把可用的排序也拆了（反向对照）。

    ⚠️ 三张真卡是本测试的**前提**：`ranking_usable` 要边界落在 `0 < n < len` 区间里
    （只有两张真卡时 `top=2` 的边界没得可核，判据 4 一律判不可用）。
    """
    s = _scores(
        [
            _card("s#1", 9),
            _card("s#2", 3),
            _card("s#3", 1),
            _card("0", 0, synthetic=True),
        ]
    )
    rc, out, d = env(s, _evidence(["s#1", "s#2", "s#3"]))
    assert rc == 0, out
    m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    assert m["ranking_usable"] is True, m["ranking_usable_why"]
    md = (d / "shortlist.md").read_text(encoding="utf-8")
    assert "### 入围 1" in md and "### 入围 2" in md


def test_exposed_judge_is_flagged(env):
    """`judge_exposure="exposed"` ⇒ 产物必须报红（issue #150 现象 2）。

    纪律 8（负例）只挡「生成者自评」，**挡不住「打分者已看过上一轮分数」**——
    本轮栽的正是后者。`fresh` 是纪律要求的取值；`exposed` 要留下可见痕迹。
    """
    s = _ok_scores()
    s["judge_exposure"] = "exposed"
    rc, out, d = env(s, _evidence(["s#1", "s#2"]))
    assert rc == 0, out
    md = (d / "shortlist.md").read_text(encoding="utf-8")
    assert "exposed" in md and "不是未暴露的评分者" in md


def test_judge_exposure_takes_closed_values(env):
    """`judge_exposure` 只收 `fresh` / `exposed`——写别的值等于没定义（#150 现象 2）。"""
    s = _ok_scores()
    s["judge_exposure"] = "blind"
    rc, out, _ = env(s, _evidence(["s#1", "s#2"]))
    assert rc == 2, out
    assert "judge_exposure" in out


# ---- 基线：这一组输入本身必须是绿的（否则下面每条断言都无从谈起）----


def test_baseline_input_passes(env):
    rc, out, d = env(_ok_scores(), _evidence(["s#1", "s#2"]))
    assert rc == 0, out
    m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    assert m["control_sank"] is True
    assert m["shortlist"] == ["s#1", "s#2"]  # 坏卡不在名单里


# ---- 阳性对照：机器现算，不信自报（评审 P1）----


def test_missing_bad_card_is_blocked(env):
    """删掉合成坏卡、只留一个自报的 `control_sank: true` ⇒ 必须拦。

    这是评审实测出的最狠一条：原版会给出 `ranking_usable=true` + problems 空 + exit 0。
    """
    s = _scores([_card("s#1", 7), _card("s#2", 3)])
    rc, out, d = env(s, _evidence(["s#1", "s#2"]))
    assert rc == 1
    assert "合成坏卡" in out
    assert not d.exists()


def test_titled_impostor_cannot_stand_in_for_the_bad_card(env):
    """把一张**普通低分卡**标成 synthetic ⇒ 身份核对要抓住（评审 P1）。"""
    s = _scores(
        [
            _card("s#1", 7),
            _card("s#2", 3),
            _card("s#9", 0, synthetic=True, title="普通卡"),
        ]
    )
    rc, out, _ = env(s, _evidence(["s#1", "s#2", "s#9"]))
    assert rc == 1
    assert "不是合成坏卡" in out


# ---- 输入校验（评审 P1/P2）----


@pytest.mark.parametrize(
    "mutate, needle",
    [
        (lambda c: c.update(score=None), "必须是数字"),
        (lambda c: c.update(score=float("inf")), "不是合法分数"),
        (lambda c: c.update(score=99), "越界"),
        (lambda c: c.pop("key"), "缺必填字段"),
        (lambda c: c.pop("synthetic"), "缺必填字段"),
        (lambda c: c.update(synthetic="false"), "必须是布尔"),
        (lambda c: c.update(title="  "), "缺必填内容"),
    ],
)
def test_schema_violations_exit_2(env, mutate, needle):
    c = _card("s#1", 7)
    mutate(c)
    s = _scores([c, _card("s#2", 3), _card("0", 0, synthetic=True)])
    rc, out, _ = env(s, _evidence(["s#1", "s#2"]))
    assert rc == 2, out
    assert needle in out
    assert "Traceback" not in out


def test_duplicate_card_key_is_blocked(env):
    """重复 key 会让「逐键相等」退化成集合比较（评审 P1）。"""
    s = _scores([_card("s#1", 7), _card("s#1", 3), _card("0", 0, synthetic=True)])
    rc, out, _ = env(s, _evidence(["s#1"]))
    assert rc == 2
    assert "卡键重复" in out


def test_missing_evidence_is_blocked(env):
    """缺 --evidence ⇒ 字段真实性核验静默关闭（评审 P1）⇒ 必传。"""
    s = _ok_scores()
    rc, _out, d = env(s, _evidence(["s#1", "s#2"]))
    assert rc == 0  # 基线 OK
    # 再来一次，不传 evidence
    import subprocess as sp_mod

    proc = sp_mod.run(
        check=False,
        args=[
            sys.executable,
            "-m",
            "afm",
            "triage",
            "finalize",
            "--scores",
            str(d.parent / "scores.json"),
            "--rubric",
            str(d.parent / "rubric.md"),
            "--out-dir",
            str(d.parent / "out2"),
            "--top",
            "2",
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PYTHONPATH": str(REPO / "src"),
            "AFM_RUN_DIR": str(d.parent / "no-such-run-dir"),
        },
    )
    assert proc.returncode == 1
    assert "未提供 --evidence" in proc.stdout + proc.stderr


# ---- rubric（评审 P1：一个固定串不够）----


@pytest.mark.parametrize(
    "text, needle",
    [
        ("# 空 rubric\n", "维度小节缺失"),
        (
            # 四个维度小节都有正文、但**没有**「本轮仪器」栏 ⇒ 该报的是仪器栏
            (
                "# r\n\n### A1\n\n合成 fixture 的判据正文（必须够长才算非空小节）\n"
                "\n### A2\n\n合成 fixture 的判据正文（必须够长才算非空小节）\n"
                "\n### A3\n\n合成 fixture 的判据正文（必须够长才算非空小节）\n"
                "\n### A4\n\n合成 fixture 的判据正文（必须够长才算非空小节）\n"
            ),
            "本轮仪器",
        ),
        (
            "# r\n\n### A1\n\n### A2\n\n### A3\n\n### A4\n\n> **本轮仪器**：<在此填写>\n",
            "占位符",
        ),
    ],
)
def test_rubric_structural_gate(env, text, needle):
    rc, out, d = env(_ok_scores(), _evidence(["s#1", "s#2"]), rubric=text)
    assert rc == 1, out
    assert needle in out
    assert not d.exists()


# ---- 边界（评审 P1）----


def test_boundary_outside_range_never_claims_resolvable(env):
    """边界落在区间外（`top_n` == 真卡数）⇒ 判不可用，且文案**不许**写出具体名次。

    由来：原版在这种情形下写出过「第 99 / 100 名分数可分辨」，而当时只有 3 张卡。
    ⚠️ 构造用「卡数 == top_n」而非 `--top 99`——后者现在被**阻断**（见下一条）。
    """
    rc, out, d = env(_ok_scores(), _evidence(["s#1", "s#2"]), top=2)
    assert rc == 0, out
    m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    assert m["ranking_usable"] is False
    assert "未被核过" in m["ranking_usable_why"]
    assert "名分数可分辨" not in m["ranking_usable_why"]


def test_top_above_contract_limit_is_blocked(env):
    """`--top > 3` 违反对外契约（SKILL.md：「≤3 张入围名单」）⇒ 阻断，不是警告。"""
    rc, out, d = env(_ok_scores(), _evidence(["s#1", "s#2"]), top=4)
    assert rc == 2, out
    assert "对外契约" in out
    assert not d.exists()


def test_top_below_one_is_blocked(env):
    rc, _out, d = env(_ok_scores(), _evidence(["s#1", "s#2"]), top=-1)
    assert rc == 1
    assert not d.exists()


def test_parse_warnings_in_evidence_are_blocking(env):
    """证据里的解析警告此前被静默过滤（评审 P1）：被警告的行未计入任何卡。"""
    rc, out, _ = env(_ok_scores(), _evidence(["s#1", "s#2"], warnings=True))
    assert rc == 1
    assert "解析警告" in out


# ---- 产物写入（评审 P1/P2）----


def test_existing_artifacts_are_not_overwritten(env):
    """重跑不许抹掉人工批注。"""
    rc, _, d = env(_ok_scores(), _evidence(["s#1", "s#2"]))
    assert rc == 0
    note = d / "shortlist.md"
    note.write_text(
        note.read_text(encoding="utf-8") + "\n<!-- 人工批注 -->\n", encoding="utf-8"
    )
    rc2, _out2, _ = env(_ok_scores(), _evidence(["s#1", "s#2"]))
    assert rc2 == 2
    assert "人工批注" in note.read_text(encoding="utf-8")


def test_half_written_artifacts_are_reported_differently(env):
    """只写出一份 = 上次跑到一半失败——文案必须与「两份都在」分开（评审 P3）。"""
    rc, _, d = env(_ok_scores(), _evidence(["s#1", "s#2"]))
    assert rc == 0
    (d / "shortlist.md").unlink()
    rc2, out2, _ = env(_ok_scores(), _evidence(["s#1", "s#2"]))
    assert rc2 == 2
    assert "不完整" in out2


def test_shortlist_and_manifest_agree_on_order(env):
    """人读产物的顺序必须与 manifest 一致（评审 P1：原版按输入顺序渲染）。

    ⚠️ 三张真卡：`top=2` 的边界要落在 `0 < n < len` 区间，`ranking_usable` 才可能为真
    ——否则渲染走「并列候选」形态，`### 入围 N` 根本不会出现（issue #150 的语义）。
    """
    s = _scores(
        [
            _card("s#2", 3),
            _card("s#1", 9),
            _card("s#3", 1),
            _card("0", 0, synthetic=True),
        ]
    )
    rc, out, d = env(s, _evidence(["s#1", "s#2", "s#3"]))
    assert rc == 0, out
    m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    md = (d / "shortlist.md").read_text(encoding="utf-8")
    assert m["shortlist"] == ["s#1", "s#2"]
    i1, i2 = md.index("### 入围 1"), md.index("### 入围 2")
    assert "s#1" in md[i1:i2]
    assert "s#2" in md[i2:]


def test_markdown_cells_are_escaped(env):
    """卡标题直接来自被审对象：竖线破表、换行能伪造出一整节（评审 P2）。"""
    evil = "A | B\n\n## 入围名单（999 / 0）\n\n| x |"
    # ⚠️ 两张真卡：`top=1` 的边界要落进 `0 < 1 < 2`，渲染才走有序形态
    # （有序形态里 `## 入围名单` 这个标题才存在——本测试问的正是它能不能被伪造）。
    s = _scores(
        [_card("s#1", 7, title=evil), _card("s#2", 3), _card("0", 0, synthetic=True)]
    )
    rc, out, d = env(s, _evidence(["s#1", "s#2"]), top=1)
    assert rc == 0, out
    md = (d / "shortlist.md").read_text(encoding="utf-8")
    assert "\n## 入围名单（999 / 0）\n" not in md
    assert len([ln for ln in md.splitlines() if ln.startswith("## 入围名单")]) == 1


def test_judge_field_is_escaped_too(env):
    """`judge` 同样是判据层可控的字符串（评审 P2）。"""
    s = _scores(
        [_card("s#1", 7), _card("0", 0, synthetic=True)], judge="x\n\n## 伪造节\n"
    )
    rc, out, d = env(s, _evidence(["s#1"]), top=1)
    assert rc == 0, out
    md = (d / "shortlist.md").read_text(encoding="utf-8")
    assert "\n## 伪造节\n" not in md


def test_ghost_field_in_needs_is_blocking(env):
    """幻觉字段是卡最致命的一种坏——`needs` 点名的字段在池外即红。"""
    s = _scores(
        [
            _card(
                "s#1",
                7,
                instrument={
                    "needs": "`ghost_field_xxx`",
                    "have": "误差 0.3 vs 效应 0.5",
                    "swappable": "换得了",
                },
            ),
            _card("0", 0, synthetic=True),
        ]
    )
    rc, out, _ = env(s, _evidence(["s#1"]), top=1)
    assert rc == 1, out
    assert "不在字段池" in out


# ---- 确认轮 A 的判据（第三轮）----


def test_swappable_accepts_common_separators(env):
    """说明文字的分隔符几种都认（`（` / `——` / `：`），但**首词**必须恰好是闭集值。

    由来：这条判据首次拿真实 `scores.json` 跑就抓到了它**自己太窄**——
    真实写法是「拿得到但有代价——理由…」，而初版只按左括号切，整句被当成首词。
    """
    for i, sep in enumerate(("（申请 2 周）", "——理由在此", "：理由在此", ": reason")):
        s = _scores(
            [
                _card(
                    "s#1",
                    7,
                    instrument={
                        "needs": "n",
                        "have": "误差 0.3 vs 效应 0.5",
                        "swappable": f"拿得到但有代价{sep}",
                    },
                ),
                _card("0", 0, synthetic=True),
            ]
        )
        rc, out, _d = env(s, _evidence(["s#1"]), top=1, out_name=f"sep{i}")
        assert rc == 0, (sep, out)


def test_swappable_loose_prefix_is_rejected(env):
    """`startswith` 会把「换得了吗」放进来 ⇒ 必须是**相等**（确认轮 P2）。"""
    s = _scores(
        [
            _card(
                "s#1",
                7,
                instrument={
                    "needs": "n",
                    "have": "0.3 vs 0.5",
                    "swappable": "换得了吗",
                },
            ),
            _card("0", 0, synthetic=True),
        ]
    )
    rc, out, _d = env(s, _evidence(["s#1"]), top=1)
    assert rc == 1
    assert "闭集取值" in out


def test_instrument_wrong_type_reports_instead_of_crashing(env):
    """值类型错要出报告，不许 traceback（确认轮 P1：`have: 0.5` 曾炸 TypeError）。"""
    s = _scores(
        [
            _card(
                "s#1",
                7,
                instrument={"needs": "n", "have": 0.5, "swappable": "换得了"},
            ),
            _card("0", 0, synthetic=True),
        ]
    )
    rc, out, _d = env(s, _evidence(["s#1"]), top=1)
    assert rc == 1, out
    assert "必须是字符串" in out
    assert "Traceback" not in out


def test_evidence_with_null_card_is_rejected(env):
    """evidence 的**嵌套**也要校验（确认轮 P1：`cards: [null]` 曾炸 TypeError）。"""
    ev = _evidence(["s#1", "s#2"])
    ev["cards"].append(None)
    rc, out, _d = env(_ok_scores(), ev)
    assert rc == 2, out
    assert "必须是对象" in out
    assert "Traceback" not in out


def test_rubric_tbd_placeholder_is_rejected(env):
    """光看长度会被 `TBD TBD TBD` 骗过（确认轮 P1）——占位符要**点名拒**。"""
    text = GOOD_RUBRIC.replace(
        "合成 fixture——WQ USA / TOP3000 / Delay-1，字段池 4367 字段（测试用）。",
        "TBD TBD TBD TBD TBD",
    )
    rc, out, d = env(_ok_scores(), _evidence(["s#1", "s#2"]), rubric=text)
    assert rc == 1, out
    assert "占位符/TBD" in out
    assert not d.exists()


def test_scores_with_only_the_bad_card_is_not_a_success(env):
    """只有合成坏卡 ⇒ 没有任何假设被筛选过，这不是一次成功的筛选（确认轮 P2）。"""
    s = _scores([_card("0", 0, synthetic=True)])
    rc, out, d = env(s, _evidence([]))
    assert rc == 1, out
    assert "没有真卡" in out
    assert not d.exists()


def test_out_dir_hitting_repo_assets_is_refused(env):
    """`--out-dir` 命中仓库的代码 / 作品区 ⇒ 拒写。

    确认轮 P1：`sort-usability` 此前**一处守卫都没有**，而 `evidence` 只保护了
    「卡文件 + 账本 + 缓存」——`--out src/afm/triage.py` 会直接覆盖源码。
    """
    import subprocess as sp_mod

    rc, _out, d = env(_ok_scores(), _evidence(["s#1", "s#2"]))
    assert rc == 0
    for target in ("src/afm", "factors", "state/hypotheses", "skills"):
        proc = sp_mod.run(
            check=False,
            args=[
                sys.executable,
                "-m",
                "afm",
                "triage",
                "finalize",
                "--scores",
                str(d.parent / "scores.json"),
                "--evidence",
                str(d.parent / "evidence.json"),
                "--rubric",
                str(d.parent / "rubric.md"),
                "--out-dir",
                str(REPO / target),
                "--top",
                "1",
            ],
            cwd=REPO,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PYTHONPATH": str(REPO / "src"),
                "AFM_RUN_DIR": str(d.parent / "no-such-run-dir"),
            },
        )
        assert proc.returncode == 2, (target, proc.stdout + proc.stderr)
        assert "命中输入" in proc.stdout + proc.stderr


def test_init_rubric_refuses_a_swapped_publish(tmp_path, monkeypatch, capsys):
    """rubric 落点的**发布物**被掉包 ⇒ loud fail——证明本处真的走 `safeio`（issue #100）。

    本处是 issue **未点名**的第四处同款装置（`cli/cmd_triage_finalize._triage_init_rubric`）：同 `os.link`
    no-clobber 发布、同 `write_text` 跟随 symlink、同 pid 可预测临时名；产物还更敏感
    ——rubric 的 sha256 要进 manifest。**回退它不会让 `tests/test_safeio.py` 变红**
    （判据在那边仍被覆盖，只是这条通道不再经过它），故调用点各有一条自己的守卫
    （memory `vacuous-guard-tests`）。⚠️ 本条必须**进程内**调（`run_cli`）——子进程里
    monkeypatch 不生效，而「发布物被掉包」正是要 monkeypatch 才构造得出来的。
    """
    outside = tmp_path / "outside-rubric.md"
    outside.write_text("外部内容", encoding="utf-8")
    target = tmp_path / "rubric.md"

    def link_as_symlink(src, dst, **kw):
        os.symlink(outside, dst)  # Linux 上 os.link 对 symlink 源的实况

    monkeypatch.setattr(safeio.os, "link", link_as_symlink)
    # 走到 CLI 时由 `cmd_triage` 收口成 exit 2（`paths.ENV_ERRORS` 含 ValueError）
    assert run_cli("triage", "init-rubric", str(target))[0] == 2
    assert "不是常规文件" in capsys.readouterr().err  # 断拒绝理由，不只断退出码
    assert outside.read_text(encoding="utf-8") == "外部内容"  # 外部文件没被写穿
    assert not target.exists(), "撤掉异常发布物"


def test_init_rubric_never_writes_through_a_symlinked_temp_name(tmp_path, monkeypatch):
    """临时名被预置 symlink ⇒ 不写穿——证明本处的**写入侧**也走 `safeio`（第 1 轮 P2）。

    上一条守卫 patch 的是 `os.link`，**只压到发布侧**；若本处私藏一份「带发布后核对、
    但临时名仍用 `write_text`」的实现，上一条照样绿，而预置临时 symlink 仍会写穿
    （memory `vacuous-guard-tests`）。本条压写入侧：固定随机源把临时名变成**可复现的
    攻击面**，字节断言是照妖镜。
    """
    outside = tmp_path / "outside-rubric.md"
    outside.write_text("外部文件原文", encoding="utf-8")
    target = tmp_path / "rubric.md"
    monkeypatch.setattr(os, "urandom", lambda n: b"\x00" * n)
    tmp = tmp_path / f".{target.name}.tmp-{os.getpid()}-{'00' * 4}"
    tmp.symlink_to(outside)

    assert run_cli("triage", "init-rubric", str(target))[0] == 2  # O_EXCL 开火 → 环境错
    assert outside.read_text(encoding="utf-8") == "外部文件原文"  # 没被写穿
    assert not target.exists()


@pytest.mark.parametrize("preplaced", ["manifest.json", "shortlist.md"])
def test_finalize_never_writes_through_a_symlinked_temp_name(
    tmp_path, monkeypatch, preplaced
):
    """finalize 的两份产物**各自**不写穿：预置临时名 symlink ⇒ `O_EXCL` 开火、外部文件零改动。

    本处走**进程内**调用（`env` fixture 是 subprocess，monkeypatch 跨不过去，而
    「预置临时名」必须固定随机源——两者只能二选一，故选进程内）。
    ⚠️ **参数化是必须的**（第 3 轮 A 谱系 P3）：两份都是 `staged_write`，只预置
    `manifest.json` 时第一次就抛错，**`shortlist.md` 那条路径根本不会执行**——
    那样把 shortlist 的写入回退成不安全实现，测试仍绿。
    """
    ev = _evidence(["s#1", "s#2"])
    for card in ev["cards"]:  # `file` + `source_sha256` 是 fail-closed 的，必须真填
        fp = CARD_DIR / f"{card['key'].replace('#', '_')}.md"
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(f"# {card['key']}\n", encoding="utf-8")
        card["file"] = str(fp.relative_to(REPO))
        card["source_sha256"] = hashlib.sha256(fp.read_bytes()).hexdigest()
    sp = tmp_path / "scores.json"
    sp.write_text(json.dumps(_ok_scores(), ensure_ascii=False), encoding="utf-8")
    ep = tmp_path / "evidence.json"
    ep.write_text(json.dumps(ev, ensure_ascii=False), encoding="utf-8")
    rp = tmp_path / "rubric.md"
    rp.write_text(GOOD_RUBRIC, encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("外部文件原文", encoding="utf-8")
    monkeypatch.setattr(os, "urandom", lambda n: b"\x00" * n)
    (out / f".{preplaced}.tmp-{os.getpid()}-{'00' * 4}").symlink_to(outside)

    args = argparse.Namespace(
        scores=str(sp), evidence=str(ep), rubric=str(rp), out_dir=str(out), top=2
    )
    with pytest.raises(OSError) as excinfo:
        _triage_finalize(args)
    assert excinfo.value.errno == errno.EEXIST  # O_EXCL 开火，不是顺着 symlink 写
    assert outside.read_text(encoding="utf-8") == "外部文件原文"
    assert not (out / "manifest.json").exists()


# ---- issue #149：A5 前置闸必填句——**风险曾只写在 have 栏，进不了排序** ----


def test_fails_on_must_name_the_failed_gate(env):
    """本卡字段在账本里撞过闸 ⇒ `fails_on` **必须点名那条闸**（#149 的机判核心）。

    由来：入围第一名四维满分的 `002#8` 六发全撞 `HIGH_TURNOVER`，风险当时写在 `have` 栏，
    四维里没有一维接它 ⇒「写照写、分照打」。这条把「账本里撞过的」与「卡上报的」对上。
    """
    stats = {"HIGH_TURNOVER": {"n": 6, "fail": 6, "min_value": 1.6794}}
    # 报了别的线 ⇒ 拦
    s = _scores(
        [_card("s#1", 7, fails_on="LOW_SHARPE", fails_on_evidence="账本 sharpe 偏低")]
    )
    s["cards"].append(_card("0", 0, synthetic=True))
    rc, out, _ = env(s, _evidence(["s#1"], check_stats=stats))
    assert rc == 1, out
    assert "HIGH_TURNOVER" in out

    # 点名那条撞过的闸 ⇒ 过
    s2 = _scores(
        [
            _card(
                "s#1",
                7,
                fails_on="HIGH_TURNOVER",
                fails_on_evidence="账本实测：f1 六格全部撞闸，最坏 1.68",
            )
        ]
    )
    s2["cards"].append(_card("0", 0, synthetic=True))
    rc2, out2, _ = env(s2, _evidence(["s#1"], check_stats=stats))
    assert rc2 == 0, out2


def test_missing_fails_on_is_rejected(env):
    """**写不出即拒跑**（形状同「缺失效档」）：不知道可以写 UNKNOWN，但不许空着。"""
    s = _ok_scores()
    del s["cards"][0]["fails_on"]
    rc, out, _ = env(s, _evidence(["s#1", "s#2"]))
    assert rc == 1, out
    assert "fails_on" in out


def test_unknown_fails_on_needs_evidence(env):
    """`UNKNOWN` 是允许的，但**必须写清缺什么**——空着的方向会被平均值填满。"""
    s = _ok_scores()
    s["cards"][0]["fails_on_evidence"] = ""
    rc, out, _ = env(s, _evidence(["s#1", "s#2"]))
    assert rc == 1, out
    assert "fails_on_evidence" in out


def test_unknown_gate_name_is_rejected(env):
    """闸名闭集**由平台给**：写一个不存在的闸名 ⇒ 拒（而不是当成新闸放行）。"""
    s = _ok_scores()
    s["cards"][0]["fails_on"] = "MY_OWN_GATE"
    rc, out, _ = env(s, _evidence(["s#1", "s#2"]))
    assert rc == 1, out
    assert "MY_OWN_GATE" in out


def test_gate_risks_are_surfaced_in_artifacts(env):
    """「至少有一条判据**显式指出**会撞前置闸」（#149 验收后半句）。

    机判能收紧的只是「报的线对不对」；机器**不替判据层扣分**（那是 rubric 的事）。
    但它必须把账本实测的闸风险**摆出来**——`002#8` 那次，风险只写在 `have` 栏的
    散句里，没有任何一处能被下游读到的位置接它。
    """
    stats = {"HIGH_TURNOVER": {"n": 6, "fail": 6, "min_value": 1.6794}}
    s = _scores(
        [
            _card(
                "s#1",
                9,
                fails_on="HIGH_TURNOVER",
                fails_on_evidence="账本实测：f1 六格全撞闸",
            ),
            _card("s#2", 3),
            _card("s#3", 1),
            _card("0", 0, synthetic=True),
        ]
    )
    ev = _evidence(["s#1", "s#2", "s#3"])
    # ⚠️ 闸读数**只挂在 s#1 的字段上**（fixture 默认给所有卡注，那会让「不许牵连」问不出来）
    ev["cards"][0]["ledger"] = [{"field": "f1", "check_stats": stats}]
    rc, out, d = env(s, ev)
    assert rc == 0, out
    m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    assert m["gate_risks"]["s#1"] == ["HIGH_TURNOVER"]
    assert m["gate_risks"]["s#2"] == []  # 没撞过闸的卡不许被牵连
    md = (d / "shortlist.md").read_text(encoding="utf-8")
    assert "前置闸风险" in md


def test_stale_evidence_is_reported(env):
    """旧格式 evidence（有 `ledger`、无 `check_stats`）⇒ 必须**说出来**没核过。

    ⚠️ 不阻断（旧 evidence 本身不是错），但**静默降级是可耻的**：不提示的话，
    读产物的人分不出「真没撞过闸」与「你没重跑 evidence」——而这正是本仓
    反复出现的「把没核过说成核过了」。
    """
    ev = _evidence(["s#1", "s#2"])
    for c in ev["cards"]:
        c["ledger"] = [
            {"field": "f1", "n_cells": 2, "best_sharpe": 1.2}
        ]  # 无 check_stats
    rc, out, _ = env(_ok_scores(), ev)
    assert rc == 0, out
    assert "没核过" in out
