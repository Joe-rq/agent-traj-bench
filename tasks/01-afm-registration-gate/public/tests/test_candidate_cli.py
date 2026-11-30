"""`afm candidate register` 的规则层验证（issue #176 PR1）。

覆盖：新建 / 幂等 / 幻觉字段拒 / 规范形撞车拒（**双向**）/ 本地未覆盖放行 /
私有边界（含「判不了」三态）/ settings 合并、严格 JSON 与蛇形键拒 /
输出不回显表达式 / dry-run **不碰台账** / 与 `design_space` 读盘口径等价 /
产物过 `plan` 的三值身份核对。

第二段（「对抗评审抓出的边界」）来自 pr-ready 的三视角自检：科学计数法的 `e`、
字段名里的数字、零 token 文本、非 UTF-8、目录/超大文件、空 `--origin-ref`。

⚠️ 字段池用**合成缓存**（`run_dir` 是隔离运行目录，没有真缓存）；合成池里
故意放了 GROUP 型字段（分组名走普通判据）与名字带数字的字段（剥数字字面量
的对照组）——两条都是被评审抓出来的坑，别再删。
"""

import json
import pathlib

import pytest
import yaml
from conftest import run_cli

from afm import candidates, datafields, design_space, paths, registration
from afm.cli import cmd_candidate
from afm.storage import Store

# 表达式与字段：`returns` 进合成池，算子（rank/ts_*）因紧跟 `(` 不被核
EXPR = "rank(ts_mean(ts_rank(returns, 22), 63))"
ORIGIN = "合成卡 smoke#1｜设计摘要 _tmp/smoke/design.md"


@pytest.fixture
def field_pool(run_dir):
    """合成字段池：2 个 MATRIX + 1 个 GROUP（分组）。

    ⚠️ 富元数据必须**逐列至少有一个非 None**：`_reject_all_none_rich_metadata`
    把「某列整列全空」判成平台契约漂移并 fail-closed（消费端不给绕过口）。
    合成缓存也得满足它——这不是可以「测试里放宽」的那类闸。
    """

    def field(fid, ftype, desc):
        return datafields.DataField(
            id=fid,
            type=ftype,
            dataset="pv1",
            description=desc,
            dataset_name="Price Volume",
            subcategory_name="price",
            coverage=0.9,
            user_count=1,
            alpha_count=2,
            date_created="2020-01-01",
        )

    cache = datafields.DatafieldsCache(
        fetched_at="2026-01-01T00:00:00Z",
        fields=[
            field("returns", "MATRIX", "日收益"),
            field("close", "MATRIX", "收盘价"),
            field("industry", "GROUP", "行业分组"),
            # `market` 在真池里是 GROUP 型字段（142 个 GROUP 之一）——分组名不是
            # 例外名单，它就走「字段在池」这条普通判据
            field("market", "GROUP", "全市场"),
            # 名字里带数字的真字段（真池里 `pv13_1l_scibr` 就是 GROUP 型）：
            # 剥数字字面量时若不看词边界，它会被剁成 `pv_l_scibr` ⇒ 反而造出幻觉字段
            field("pv13_1l_scibr", "GROUP", "行业分类"),
        ],
    )
    datafields.save_cache(cache)
    return cache


def _expr_file(tmp_path, text, name="expr.txt"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _register(tmp_path, text, *extra, name="expr.txt"):
    return run_cli(
        "candidate",
        "register",
        "--expr-file",
        str(_expr_file(tmp_path, text, name)),
        "--origin-ref",
        ORIGIN,
        *extra,
    )


def _candidate_files(run_dir):
    return sorted((run_dir / "candidates").glob("*.yaml"))


def _ledger_rows(run_dir):
    with Store(paths.ledger_path()) as store:
        return [dict(r) for r in store.conn.execute("SELECT * FROM candidates")]


# --- 主路径 ---------------------------------------------------------------


def test_register_creates_generated_candidate(run_dir, field_pool, tmp_path, capsys):
    code, _ = _register(tmp_path, EXPR)
    out = capsys.readouterr().out
    assert code == 0
    files = _candidate_files(run_dir)
    assert len(files) == 1
    doc = yaml.safe_load(files[0].read_text())
    assert doc["source"] == "generated"
    assert doc["origin_ref"] == ORIGIN
    assert doc["candidate_id"] == files[0].stem
    assert doc["sim_settings"]["region"] == "USA"
    assert doc["sim_settings"]["decay"] == 4
    assert len(_ledger_rows(run_dir)) == 1
    assert "台账 = 新建" in out


def test_register_is_idempotent_on_rerun(run_dir, field_pool, tmp_path, capsys):
    assert _register(tmp_path, EXPR)[0] == 0
    code, _ = _register(tmp_path, EXPR)
    assert code == 0
    assert "已登记（同内容幂等）" in capsys.readouterr().out
    assert len(_candidate_files(run_dir)) == 1
    assert len(_ledger_rows(run_dir)) == 1


def test_registered_row_passes_plan_identity_checks(run_dir, field_pool, tmp_path):
    """复刻 `cmd_plan` 的候选身份三值核对（source / file_sha256 / origin_ref）。

    plan 不按 source 分叉——它只比这三个值；这里逐条比一遍，等于把
    「register 出来的东西 plan 读得进」钉成规则层。
    """
    assert _register(tmp_path, EXPR)[0] == 0
    path = _candidate_files(run_dir)[0]
    doc = candidates.load_candidate(path)  # verify_identity=True：身份自洽
    with Store(paths.ledger_path()) as store:
        row = store.get_candidate(doc["candidate_id"])
    assert row is not None
    assert row["source"] == doc["source"] == "generated"
    assert row["origin_ref"] == doc["origin_ref"] == ORIGIN
    assert row["file_sha256"] == candidates.candidate_file_sha256(path)


# --- 检查不过（拒登记）-----------------------------------------------------


def test_register_rejects_ghost_field(run_dir, field_pool, tmp_path, capsys):
    code, _ = _register(tmp_path, "rank(ts_rank(no_such_field_here/close, 63))")
    captured = capsys.readouterr()
    assert code == 1
    assert "no_such_field_here" in captured.err
    assert not _candidate_files(run_dir)
    assert not _ledger_rows(run_dir)


def test_register_treats_group_name_as_field(run_dir, field_pool, tmp_path):
    """分组名在字段池里是 GROUP 型字段——不该被判成幻觉。"""
    code, _ = _register(tmp_path, "group_rank(ts_rank(returns, 63), industry)")
    assert code == 0


def test_register_allows_reserved_words(run_dir, field_pool, tmp_path):
    """`and` / `or` / `not` 是表达式保留字，不是幻觉字段。"""
    code, _ = _register(
        tmp_path, "trade_when(close>0 and returns>0, ts_rank(returns, 63), -1)"
    )
    assert code == 0


def test_register_rejects_mirror_when_existing_is_canonical(
    run_dir, field_pool, tmp_path, capsys
):
    """已登记是规范形（`rank(...)`），新式写歪（`group_rank(..., market)`）⇒ 拒。"""
    assert _register(tmp_path, "rank(ts_rank(returns, 63))", name="a.txt")[0] == 0
    code, _ = _register(
        tmp_path, "group_rank(ts_rank(returns, 63), market)", name="b.txt"
    )
    assert code == 1
    assert "规范形相同" in capsys.readouterr().err
    assert len(_candidate_files(run_dir)) == 1


def test_register_rejects_canonical_when_existing_is_mirror(
    run_dir, field_pool, tmp_path, capsys
):
    """反向：已登记写歪、新式是规范形 ⇒ 同样拒（少这一向等于漏掉最常见的一向）。"""
    assert (
        _register(tmp_path, "group_rank(ts_rank(returns, 63), market)", name="a.txt")[0]
        == 0
    )
    code, _ = _register(tmp_path, "rank(ts_rank(returns, 63))", name="b.txt")
    assert code == 1
    assert "规范形相同" in capsys.readouterr().err


def test_register_allows_locally_uncovered_shape(run_dir, field_pool, tmp_path, capsys):
    """解析器不认的形态**照常登记**（issue #176 §2 第 3 条：不得一概拒绝）。

    两层嵌套 `ts_(ts_(ts_()))` 超出解析器的一层文法 ⇒ 如实落 unparsed。
    """
    code, _ = _register(
        tmp_path, "rank(ts_mean(ts_rank(ts_delta(returns, 5), 22), 63))"
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "本地形态 = ⚠ 未覆盖" in out
    assert "不拒登记" in out
    assert len(_candidate_files(run_dir)) == 1


def test_register_reports_covered_shape(run_dir, field_pool, tmp_path, capsys):
    """已覆盖也要出声——沉默与「这一行没跑」在报告里长得一样。"""
    assert _register(tmp_path, EXPR)[0] == 0
    assert "本地形态 = 已覆盖" in capsys.readouterr().out


def test_register_rejects_out_of_scope_settings(run_dir, field_pool, tmp_path, capsys):
    settings = tmp_path / "s.json"
    settings.write_text(json.dumps({"region": "CHN"}), encoding="utf-8")
    code, _ = _register(tmp_path, EXPR, "--settings-file", str(settings))
    assert code == 1
    assert "region" in capsys.readouterr().err
    assert not _candidate_files(run_dir)


# --- settings -------------------------------------------------------------


def test_settings_file_merges_over_defaults(run_dir, field_pool, tmp_path):
    settings = tmp_path / "s.json"
    settings.write_text(json.dumps({"decay": 12}), encoding="utf-8")
    assert _register(tmp_path, EXPR, "--settings-file", str(settings))[0] == 0
    doc = yaml.safe_load(_candidate_files(run_dir)[0].read_text())
    assert doc["sim_settings"]["decay"] == 12
    # 没被覆盖的仍在（合并而非替换）
    assert doc["sim_settings"]["truncation"] == 0.08
    assert doc["sim_settings"]["neutralization"] == "INDUSTRY"


@pytest.mark.parametrize(
    "payload", ['{"decay": 4, "decay": 5}', '{"decay": NaN}', "[1, 2]"]
)
def test_settings_file_rejects_bad_json(run_dir, field_pool, tmp_path, payload, capsys):
    settings = tmp_path / "s.json"
    settings.write_text(payload, encoding="utf-8")
    code, _ = _register(tmp_path, EXPR, "--settings-file", str(settings))
    assert code == 2
    assert "settings" in capsys.readouterr().err
    assert not _candidate_files(run_dir)


def test_default_settings_missing_only_optional_keys(run_dir, field_pool, tmp_path):
    """默认 settings 的键必须全部落进候选（不因缺键被 validate 拒）。"""
    assert _register(tmp_path, EXPR)[0] == 0
    doc = yaml.safe_load(_candidate_files(run_dir)[0].read_text())
    from afm.candidates import _ALLOWED_SETTING_KEYS

    assert set(doc["sim_settings"]) <= _ALLOWED_SETTING_KEYS


# --- dry-run / 私有边界 / 输出纪律 -----------------------------------------


def test_dry_run_writes_nothing(run_dir, field_pool, tmp_path, capsys):
    code, _ = _register(tmp_path, EXPR, "--dry-run")
    out = capsys.readouterr().out
    assert code == 0
    assert "--dry-run" in out
    assert not _candidate_files(run_dir)
    assert not _ledger_rows(run_dir)


def test_output_never_echoes_expression(run_dir, field_pool, tmp_path, capsys):
    """成功与失败两条路径都不回显表达式原文（私有边界）。"""
    assert _register(tmp_path, EXPR)[0] == 0
    captured = capsys.readouterr()
    assert EXPR not in captured.out + captured.err

    ghost = "rank(ts_rank(no_such_field_here/close, 63))"
    assert _register(tmp_path, ghost, name="g.txt")[0] == 1
    captured = capsys.readouterr()
    assert ghost not in captured.out + captured.err


def test_refuses_expr_file_in_repo_not_ignored(
    run_dir, field_pool, tmp_path, capsys, monkeypatch
):
    """表达式文件落在仓内且未被 Git 忽略 ⇒ exit 2（一次 git add 就进库）。"""
    monkeypatch.setattr(
        cmd_candidate, "_expr_file_boundary", lambda _p: ("⛔ 未忽略", "否（拒跑）")
    )
    code, _ = _register(tmp_path, EXPR)
    assert code == 2
    assert "未忽略" in capsys.readouterr().err
    assert not _candidate_files(run_dir)


def test_boundary_reads_real_repo():
    """`_expr_file_boundary` 的真判据（不造文件，直接问仓）。

    ⚠️ 仓外的 `None` 态是**放行**：那里没有本仓可泄漏。判不了（git 报错）则相反
    ——fail-closed 且理由如实说是「判不了」，不是「未被忽略」。
    """
    repo = paths.repo_root()

    def judge(p):
        reason, note = cmd_candidate._expr_file_boundary(p)
        return reason is None, note

    assert judge(repo / "README.md") == (False, "否（拒跑）")  # 入库件
    assert judge(repo / "_tmp") == (True, "是")  # 忽略区
    assert judge(pathlib.Path("/etc/hosts")) == (True, "不在仓内（放行）")  # 仓外


# --- 对抗评审（pr-ready 三视角）抓出的边界 -------------------------------


def test_register_accepts_scientific_notation(run_dir, field_pool, tmp_path):
    """科学计数法里的 `e` 不是字段（`1e-3*X` 曾在第一版被判幻觉字段而误拒）。

    `design_space._NUMBER` 明示支持 `1e-3`，本仓自己写过 `x>1e-3*adv20` 这个形态。
    """
    assert _register(tmp_path, "hump(rank(returns), 1e-3)", name="a.txt")[0] == 0
    assert (
        _register(tmp_path, "trade_when(close>1e-3, rank(returns), -1)", name="b.txt")[
            0
        ]
        == 0
    )


def test_register_keeps_digits_inside_field_names(run_dir, field_pool, tmp_path):
    """字段名里的数字不能被剥数字字面量剁掉（`pv13_1l_scibr` → `pv_l_scibr`）。"""
    code, _ = _register(tmp_path, "group_rank(returns, pv13_1l_scibr)")
    assert code == 0


def test_register_rejects_text_without_any_field(run_dir, field_pool, tmp_path, capsys):
    """一个字段位 token 都没有 ⇒ 这不是表达式（注释/纯符号），拒——空过不算过。"""
    for i, text in enumerate(["# 待设计\n", "((((\n", "---\n"]):
        code, _ = _register(tmp_path, text, name=f"n{i}.txt")
        assert code == 1
        assert "一个字段位 token 都没有" in capsys.readouterr().err
    assert not _candidate_files(run_dir)


def test_register_rejects_non_utf8_without_traceback(
    run_dir, field_pool, tmp_path, capsys
):
    """非 UTF-8 文件：一句话收口，不砸 traceback，也不回显文件片段。"""
    path = tmp_path / "bin.txt"
    path.write_bytes(b"\xff\xfe\x00secret-payload")
    code, _ = run_cli(
        "candidate", "register", "--expr-file", str(path), "--origin-ref", ORIGIN
    )
    assert code == 2
    err = capsys.readouterr().err
    assert "不是 UTF-8 文本" in err
    assert "secret-payload" not in err


def test_register_rejects_directory_and_oversize(run_dir, field_pool, tmp_path, capsys):
    """目录 / FIFO / 超大文件在入口挡掉（给它们开读口会挂死或读爆内存）。"""
    code, _ = run_cli(
        "candidate", "register", "--expr-file", str(tmp_path), "--origin-ref", ORIGIN
    )
    assert code == 2
    assert "不是普通文件" in capsys.readouterr().err

    big = tmp_path / "big.txt"
    big.write_text(
        "rank(" + "x" * (cmd_candidate._MAX_EXPR_BYTES + 1), encoding="utf-8"
    )
    code, _ = _register(tmp_path, big.read_text(encoding="utf-8"), name="big2.txt")
    assert code == 2
    assert "字节" in capsys.readouterr().err


def test_register_rejects_empty_origin_ref(run_dir, field_pool, tmp_path, capsys):
    """空的来源坐标是**用法**问题 ⇒ 2（不是「检查不过」的 1），且就地拒。"""
    code, _ = run_cli(
        "candidate",
        "register",
        "--expr-file",
        str(_expr_file(tmp_path, EXPR)),
        "--origin-ref",
        "   ",
    )
    assert code == 2
    assert "--origin-ref 不能为空" in capsys.readouterr().err
    assert not _candidate_files(run_dir)


def test_register_rejects_snake_case_settings_keys(
    run_dir, field_pool, tmp_path, capsys
):
    """手写口只走驼峰：蛇形同义键并存会让 POST 带重复语义 + 算出第二个 candidate_id。"""
    settings = tmp_path / "s.json"
    settings.write_text(json.dumps({"nan_handling": "ON"}), encoding="utf-8")
    code, _ = _register(tmp_path, EXPR, "--settings-file", str(settings))
    assert code == 2
    err = capsys.readouterr().err
    assert "nan_handling" in err and "nanHandling" in err
    assert not _candidate_files(run_dir)


def test_dry_run_never_touches_the_ledger(
    run_dir, field_pool, tmp_path, capsys, monkeypatch
):
    """`--dry-run` 连 `init_schema` 都不跑——否则台账落后版本时它会静默迁移，
    「只核不写」就成了假话（可写连接上任何一条语句都算写）。"""

    def _boom(_self):
        raise AssertionError("--dry-run 不该碰台账写路径（含迁移）")

    monkeypatch.setattr(Store, "init_schema", _boom)
    code, _ = _register(tmp_path, EXPR, "--dry-run")
    assert code == 0
    assert "--dry-run" in capsys.readouterr().out


# --- 双谱系评审（codex + MiniMax）抓出的问题 ------------------------------


def test_register_rejects_whitespace_variant_duplicate(
    run_dir, field_pool, tmp_path, capsys
):
    """同一条表达式的**空白变体**必须拒（codex 评审实证的洞）。

    `x , 63` 与 `x,63` 在 `design_space.normalize_expression` 下是同一条，
    在 `identity.normalize_expression` 下**不是** —— 于是同一个 alpha 会算出
    两个 candidate_id。只查 ds 归一化形会让「换个空白写法再登记一次」直接穿透。
    """
    assert _register(tmp_path, "rank(ts_rank(returns, 63))", name="a.txt")[0] == 0
    code, _ = _register(tmp_path, "rank(ts_rank(returns , 63))", name="b.txt")
    assert code == 1
    err = capsys.readouterr().err
    assert "空白写法" in err
    assert len(_candidate_files(run_dir)) == 1

    # 反向：先登记空白变体，再登记规范形 ⇒ 同样拒
    assert _register(tmp_path, "rank(ts_rank(close , 63))", name="c.txt")[0] == 0
    code, _ = _register(tmp_path, "rank(ts_rank(close, 63))", name="d.txt")
    assert code == 1
    assert "空白写法" in capsys.readouterr().err


def test_register_allows_same_expression_with_other_settings(
    run_dir, field_pool, tmp_path
):
    """同一表达式换 settings 是**合法的新实验**，不能当成重复拒掉。"""
    assert _register(tmp_path, EXPR, name="a.txt")[0] == 0
    settings = tmp_path / "s.json"
    settings.write_text(json.dumps({"decay": 12}), encoding="utf-8")
    code, _ = _register(tmp_path, EXPR, "--settings-file", str(settings), name="b.txt")
    assert code == 0
    assert len(_candidate_files(run_dir)) == 2


def test_weighted_mirror_is_a_known_limit(run_dir, field_pool, tmp_path):
    """⚠️ **钉住一条已知限度**（不是「期望行为」，是「当前事实」）。

    规范形比对取自 `suggest.expand_known_forms`，它明说只处理**单组件、无显式
    权重**的写法（多组件要复刻 `_weighted_term` 的权重与连接符约定，搬一遍就是
    第二份约定）。所以 `2*rank(X)` 与 `2*group_rank(X, market)` 这对等价写法
    **拦不住**。报告里的「覆盖限度」一行就是在说这件事。
    ⛔ 哪天这条测试红了，说明有人把覆盖扩到了权重式——那是好事，改动报告行。
    """
    assert _register(tmp_path, "2*rank(ts_rank(returns, 63))", name="a.txt")[0] == 0
    code, _ = _register(
        tmp_path, "2*group_rank(ts_rank(returns, 63), market)", name="b.txt"
    )
    assert code == 0  # 现状：穿透
    assert len(_candidate_files(run_dir)) == 2


def test_register_never_echoes_tokens_past_the_cap(
    run_dir, field_pool, tmp_path, capsys
):
    """未知 token 超过上限时**只报计数**（误指到文档时不该把词倒出来）。"""
    text = "rank(ts_rank(aa_one/close, 63)) + bb_two + cc_three + dd_four + ee_five + ff_six"
    code, _ = _register(tmp_path, text)
    assert code == 1
    err = capsys.readouterr().err
    assert "个陌生 token" in err
    for token in ("aa_one", "bb_two", "ff_six"):
        assert token not in err


def test_settings_parse_error_does_not_echo_content(
    run_dir, field_pool, tmp_path, capsys
):
    """settings 解析失败不回显异常原文（`strict_json_loads` 的消息含出错键名）。"""
    settings = tmp_path / "s.json"
    settings.write_text(
        '{"secret_note_key": 1, "secret_note_key": 2}', encoding="utf-8"
    )
    code, _ = _register(tmp_path, EXPR, "--settings-file", str(settings))
    assert code == 2
    err = capsys.readouterr().err
    assert "secret_note_key" not in err
    assert "不是合法 JSON" in err


def test_boundary_refuses_when_git_cannot_judge(
    run_dir, field_pool, tmp_path, capsys, monkeypatch
):
    """`git check-ignore` 自己报错（rc=128）⇒ 按「判不了」**fail-closed** 拒跑。

    别把第三种状态塞进「未被忽略」：那会给出一条错误的补救指引。
    """
    import subprocess as _sp

    class _Proc:
        returncode = 128

    # 前提：文件得「在仓内」才走得到 subprocess 那一格——临时目录在仓外，
    # 所以把「仓根」也指到临时目录（`_find_repo_root_quiet` 是仓根定位的唯一入口）
    monkeypatch.setattr(cmd_candidate.paths, "_find_repo_root_quiet", lambda: tmp_path)
    monkeypatch.setattr(_sp, "run", lambda *a, **k: _Proc())
    code, _ = _register(tmp_path, EXPR)
    assert code == 2
    assert "判不了" in capsys.readouterr().err
    assert not _candidate_files(run_dir)


# --- 缺失依赖 -------------------------------------------------------------


def test_register_refuses_without_field_cache(run_dir, tmp_path, capsys):
    """没有字段池就做不了字段核验——拒跑，不静默跳过（空过不算过）。"""
    code, _ = _register(tmp_path, EXPR)
    assert code == 2
    assert "缓存缺位" in capsys.readouterr().err
    assert not _candidate_files(run_dir)


# --- 读取口径等价（文档承诺的机器复算）-------------------------------------


def test_registered_set_matches_design_space_collect(run_dir, field_pool, tmp_path):
    """`_registered_expressions` 的键集必须与 `design_space.collect_known_expressions`
    逐字相同——两份口径分叉，重复核验就会与建议器说的不是同一件事。"""
    assert _register(tmp_path, EXPR, name="a.txt")[0] == 0
    assert (
        _register(tmp_path, "group_rank(ts_rank(close, 63), industry)", name="b.txt")[0]
        == 0
    )
    registered, unreadable = registration.registered_expressions(paths.ledger_path())
    assert unreadable == 0
    mine = {key[0] for key in registered}  # 投影到「ds 归一化表达式」这一维
    theirs = design_space.collect_known_expressions(paths.ledger_path())
    assert mine == theirs
    assert len(mine) == 2
