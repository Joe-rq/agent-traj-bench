"""`afm candidate register`：把已设计好的私有表达式登记成 generated 候选（issue #176）。

软硬分工（#176 的背景）：**提出 / 比较 / 修正表达式**是概率性研究判断，住 Skill
（`afm-formulate`）；**字段核验、去重、登记**是确定性动作，住这里。此前登记
generated 候选只能每次手写一次性脚本（`_tmp/20260912-issue14-completion5/
register-shot*.py` 是实证——同一段 build→save→register 抄了几十遍），本命令把
那条路收敛成一个入口。

复用 `candidates.build_candidate` / `save_candidate` / `Store.register_candidate`：
身份算法（内容寻址）、落点、幂等与冲突语义**一律不变**。本命令只加**前置检查**
与**输出纪律**两样东西。

⛔ 私有表达式边界（`.42cog/real.md`）：表达式只从 `--expr-file` 读、只落
`state/run/candidates/`（gitignored）；本命令的任何输出**不回显表达式原文**
（对齐 `replay-select` 的纪律）。
"""

import argparse
import contextlib
import pathlib
import sqlite3
import subprocess
import sys

from .. import candidates, design_space, identity, paths, registration, storage
from ..models import SCOPE
from ..storage import Store

# 表达式文件的形态/大小闸：表达式是几十个字符的东西；给它开一条「读任意文件」
# 的口，FIFO / 字符设备（`/dev/zero`）会挂死或把内存读爆（`safeio.read_no_follow`
# 的注释记着同款教训：「os.open 一个 FIFO 读端会永久挂死，没有超时能救」）。
_MAX_EXPR_BYTES = 64 * 1024

# V1 常设 sim settings 里**实验设计真正会调**的三项 + scope。另外 8 键
# （instrumentType / visualization / language / pasteurization / nanHandling /
# unitHandling / maxPosition / maxTrade）是「同义同值」层的事，由
# `identity.normalize_settings` 补——不在这里再抄一份（铁律七）。
# scope 三键取自 `models.SCOPE`（唯一编码），不重打字面量。
DEFAULT_SIM_SETTINGS: dict[str, object] = {
    **SCOPE,
    "decay": 4,
    "neutralization": "INDUSTRY",
    "truncation": 0.08,
}

# 蛇形键的**驼峰正名**：白名单收三种蛇形写法（`candidates._ALLOWED_SETTING_KEYS`），
# 但「同义折叠」只做了 instrument 一个（`identity._INSTRUMENT_KEY_ALIASES`）。
# 手写 settings 里出现另两个蛇形键 ⇒ 驼峰默认值同时在场 ⇒ 同义两键并存
# （POST body 带重复语义 + 同一次实验算出第二个 candidate_id）。这里挡住，
# 让手写口只走驼峰——参考原那份 CSV/JSON 的蛇形由 replay-select 负责。
_SNAKE_ALIASES = {
    "instrument_type": "instrumentType",
    "nan_handling": "nanHandling",
    "unit_handling": "unitHandling",
}

# 本地**确认不了**的三件事，如实报未知而不是假装机器已核（issue #176 §2 第 2 条）
UNVERIFIABLE = (
    "语义匹配（字段语义与机制是否真对得上——机器判不了）",
    "数据可用时点（字段在你打算用的时点是否可得——本地无 point-in-time 依据）",
    "平台表达式合法性（平台参数取值范围同属此类——本地解析器不是平台编译器）",
)

_GIT_CHECK_TIMEOUT_SECONDS = 10


def _expr_file_boundary(target: pathlib.Path) -> tuple[str | None, str]:
    """表达式文件的私有边界判定：返回 (拒跑理由 | None, 给人看的一句说明)。

    与 `paths.run_root` 的私有边界校验**同源**（同一 `git check-ignore` 语义、
    同一 `_find_repo_root_quiet` 定位；那条拦 `AFM_RUN_DIR` 覆盖，这条拦
    `--expr-file`），但**失败处置不同**：那边 SystemExit，这边回一句可读理由。

    ⚠️ 两处的判据是**同一段逻辑写了两遍**（各 6 行），没有抽公共函数——
    抽取要把 `run_root` 的失败语义一起改（当前 git 不可用时它会抛 traceback，
    抽成返回 None 就成了**静默 fail-open**），那是安全路径上的行为变更，
    不该混在本命令里搭车。此处如实记账，不宣称「判据只有一份」。

    三态都出声：`git check-ignore` 的 0 / 1 / 其它（128 = git 自己出错，
    如 dubious ownership）分别对应「忽略 / 未忽略 / **判不了**」——
    判不了时**拒跑**（fail-closed：宁可挡住一次登记，也不放私有表达式进库），
    且理由要如实说是「判不了」而不是「未被忽略」——后者的补救指引是错的。
    """
    repo = paths._find_repo_root_quiet()
    if repo is None:
        return None, "不在仓内（找不到仓根，无从判断——放行）"
    resolved = target.resolve()
    if not resolved.is_relative_to(repo):
        return None, "不在仓内（放行）"
    try:
        proc = subprocess.run(
            ["git", "check-ignore", "-q", str(resolved)],
            capture_output=True,
            cwd=repo,
            check=False,
            timeout=_GIT_CHECK_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        reason = (
            f"表达式文件在仓内，但**判不了它有没有被 Git 忽略**（{type(exc).__name__}）。"
            "判不了就不放行——私有表达式进库不可逆。修好 git 后重跑。"
        )
        return reason, "判不了（拒跑）"
    if proc.returncode == 0:
        return None, "是"
    if proc.returncode == 1:
        reason = (
            f"⛔ 表达式文件在仓内但**未被 Git 忽略**：{target}\n"
            "   私有表达式会被 git add 收进仓。挪进 gitignored 区"
            "（如 _tmp/ 或 state/run/）或加进 .gitignore 再重跑。"
        )
        return reason, "否（拒跑）"
    reason = (
        f"表达式文件在仓内，但 `git check-ignore` 返回 {proc.returncode}"
        "（git 自己出错，不是「未被忽略」）——判不了就不放行，先修 git 状态。"
    )
    return reason, f"判不了（拒跑，git rc={proc.returncode}）"


def _fail(message: str) -> int:
    """报告**中途**失败：先刷 stdout 再报 stderr。

    不刷的话，stdout 在管道/重定向下是块缓冲、stderr 无缓冲——操作者看到的
    是「错误在最前面、报告在后面」，而实际是反过来发生的。这个命令的输出是
    **一份从头读到尾的报告**，顺序错了就等于读错。

    ⚠️ flush 本身会抛 `BrokenPipeError`（`afm candidate register … | head -1`
    就是这条路径）——不吞掉它的话，「字段核验不过」这个真因会被顶成
    「Broken pipe」，等于用一条无关错误盖住了操作者要看的那一条。
    """
    with contextlib.suppress(BrokenPipeError):
        sys.stdout.flush()
    print(message, file=sys.stderr)
    return 1


def _env_fail(message: str) -> int:
    """环境不对（**2**）：与 `_fail` 同样先刷 stdout，只是退出码不同。

    `paths.ENV_ERRORS` 的契约是「读不到 / 读不对 ⇒ 环境不对 ⇒ exit 2」：台账
    版本不符、库不可用、锁争用都属此类。**别让它们落进 1**——调用方（Skill、
    自主循环）按 2 决定「重试」，按 1 决定「这条内容被否了，放弃」，读错就丢候选。
    """
    with contextlib.suppress(BrokenPipeError):
        sys.stdout.flush()
    print(message, file=sys.stderr)
    return 2


def _read_expression(expr_file: pathlib.Path) -> str | None:
    """读表达式文件：非普通文件 / 超大 / 读不到 / 空文件各给一句话，None 由调用方收口。

    ⚠️ 只收**普通文件**：目录、FIFO、字符设备（`/dev/zero`）在这里就挡掉——
    给它们开读口会挂死或把内存读爆，而错误消息里不该出现文件内容片段。
    ⚠️ 用 `utf-8-sig`：UTF-8 BOM 不被 `re` 的 `\\s` 吃，会原样进候选表达式再进 POST。
    """
    try:
        if not expr_file.is_file():
            print(
                f"表达式文件不是普通文件（目录/FIFO/设备）：{expr_file}",
                file=sys.stderr,
            )
            return None
        if expr_file.stat().st_size > _MAX_EXPR_BYTES:
            print(
                f"表达式文件超 {_MAX_EXPR_BYTES} 字节——这不是一条表达式的形态："
                f"{expr_file}",
                file=sys.stderr,
            )
            return None
        text = expr_file.read_text(encoding="utf-8-sig")
    except OSError as exc:
        print(f"表达式文件读不到：{expr_file}（{exc.strerror}）", file=sys.stderr)
        return None
    except UnicodeDecodeError:
        # 非 UTF-8（二进制/别的编码）：不回显异常原文，它可能带文件片段
        print(f"表达式文件不是 UTF-8 文本：{expr_file}", file=sys.stderr)
        return None
    if not text.strip():
        print(f"表达式文件是空的：{expr_file}", file=sys.stderr)
        return None
    # 换行由 normalize_expression 折成单空格（身份算法同款），这里不做二次处理
    return text


def _read_settings(settings_file: pathlib.Path | None) -> dict | None:
    """读 settings 覆盖文件（**只收 JSON**）并与 V1 默认值合并。

    只收 JSON 是刻意的：`identity.strict_json_loads` 已经拒重复键与 NaN/Infinity
    （last-wins 会让人审值与生效值分裂、非有限值会白烧一次额度），YAML 那条路
    要自己再搭一套同样严的加载器——收益不值这份重复。

    ⚠️ 蛇形同义键在这里挡掉（见 `_SNAKE_ALIASES`）：白名单收它们是为参考原
    导出，不是给手写口用的；放进来的后果是同义两键并存。
    """
    if settings_file is None:
        return dict(DEFAULT_SIM_SETTINGS)
    try:
        text = settings_file.read_text(encoding="utf-8-sig")
    except OSError as exc:
        print(
            f"settings 文件读不到：{settings_file}（{exc.strerror}）", file=sys.stderr
        )
        return None
    except UnicodeDecodeError:
        print(f"settings 文件不是 UTF-8 文本：{settings_file}", file=sys.stderr)
        return None
    try:
        raw = identity.strict_json_loads(text)
    except ValueError:
        # ⛔ 不回显 exc 原文：`strict_json_loads` 的消息含**出错键名/原文片段**
        # （如 `JSON 含重复键 'x'`）——settings 是用户写的内容，错误路径不该把它
        # 带出去（与 `_read_expression` 处理非 UTF-8 同一条纪律）。
        print(
            f"settings 文件不是合法 JSON 对象：{settings_file}"
            "（重复键 / NaN / Infinity / 语法错之一）——"
            "用 `python3 -m json.tool <文件>` 自查",
            file=sys.stderr,
        )
        return None
    if not isinstance(raw, dict):
        print(f"settings 文件必须是 JSON 对象：{settings_file}", file=sys.stderr)
        return None
    snake = sorted(set(raw) & set(_SNAKE_ALIASES))
    if snake:
        want = "、".join(f"{k} → {_SNAKE_ALIASES[k]}" for k in snake)
        print(
            f"settings 含蛇形同义键（{want}）——手写口只走驼峰："
            "同义两键并存会让 POST 带重复语义、同一次实验算出第二个 candidate_id。"
            "改成驼峰名再重跑。",
            file=sys.stderr,
        )
        return None
    return {**DEFAULT_SIM_SETTINGS, **raw}


def _report_shape(expression: str) -> None:
    """本地形态覆盖核验：解析器认不认这条表达式——**只报，不参与放行判定**。

    ⛔ **不认 ≠ 拒登记**（issue #176 §2 第 3 条）。解析器不认时不抛错、片段如实落
    `parsed.unparsed` 是它既有的诚实语义；这里照抄这个语义，只报「本地未覆盖」。
    返回值刻意是 None：这个判断**不接任何闸**，就不该长得像一个闸。

    ⚠️ 两支都要出声：「认得」时沉默与「这一行根本没跑」在报告里长得一样。
    """
    parsed = design_space.parse_expression(expression)
    if not parsed.unparsed:
        print(f"  本地形态 = 已覆盖（解析器认得，{len(parsed.components)} 个组件）")
        return
    # ⛔ 只报「有 N 处未覆盖」的**计数**，不回显片段原文（片段就是私有表达式）
    print(f"  本地形态 = ⚠ 未覆盖（{len(parsed.unparsed)} 处片段解析器不认）")
    print("    ——不拒登记：本地未覆盖不等于平台不合法，平台合法性未经本地确认")


def cmd_candidate_register(args: argparse.Namespace) -> int:
    """把设计好的私有表达式登记成 generated 候选（issue #176 §2）。

    退出码：0 = 已登记（新建或同内容幂等）· 1 = 检查不过（拒登记）·
    2 = 环境/用法不对（文件读不到、缓存缺位、私有边界判不了或违规）。
    """
    if not str(args.origin_ref).strip():
        # `_text_gate` 不管空串（它只查控制字符与负例词），空白检查得自己来
        print("--origin-ref 不能为空（指向机制卡与设计摘要）", file=sys.stderr)
        return 2
    try:
        # 文本闸**提前到落盘之前**（正本在 `storage._text_gate`，登记时也会跑一遍）：
        # 若留到 `register_candidate` 才拒，候选文件已经写下去了——同参数重跑仍被拒，
        # 换 origin_ref 又被「同 ID 不同内容」拦，只能人工删文件（评审 codex P2）。
        # 闸不变，只把位置提前一格。
        storage._text_gate(args.origin_ref, "origin_ref")
    except ValueError as exc:
        # 空的/命中负例的 origin_ref 是**用法**问题（2），不是「内容检查不过」（1）
        print(f"--origin-ref 不合法：{exc}", file=sys.stderr)
        return 2

    expr_file = pathlib.Path(args.expr_file)
    expression = _read_expression(expr_file)
    if expression is None:
        return 2

    boundary_reason, boundary_note = _expr_file_boundary(expr_file)
    if boundary_reason is not None:
        print(boundary_reason, file=sys.stderr)
        return 2

    try:
        root = paths.run_root()
    except SystemExit as exc:
        # `AFM_RUN_DIR` 覆盖落在仓内且未被 Git 忽略 ⇒ `run_root` 抛 SystemExit
        # （默认走成 exit 1）。它与 `--expr-file` 的边界违规是**同一个不变式**，
        # 退出码必须同族——照 `cmd_plan.py` 收 SystemExit 的先例（评审 P1）。
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    db = paths.ledger_path(root)
    if not db.exists():
        from ._shared import MSG_LEDGER_MISSING

        print(MSG_LEDGER_MISSING, file=sys.stderr)
        return 2

    from .. import datafields

    try:
        cache = datafields.load_cache()
    except RuntimeError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    if cache is None:
        print(
            "datafields 缓存缺位——字段核验做不了，先拉取："
            "afm design fields --refresh（只读零额度）",
            file=sys.stderr,
        )
        return 2
    by_id = cache.by_id()

    settings = _read_settings(
        pathlib.Path(args.settings_file) if args.settings_file else None
    )
    if settings is None:
        return 2

    print("候选登记（generated）")
    print(f"  表达式文件 = {expr_file}（Git 忽略：{boundary_note}）")
    print(f"  字段池 = {len(by_id)} 字段（缓存 {cache.fetched_at}）")

    unknown, known, groups, n_field_tokens = registration.check_fields(
        expression, by_id
    )
    if not n_field_tokens:
        # 「0 个字段全部在池」读起来像通过，实际是**什么都没核**——空过不算过。
        # 正常表达式恒有 ≥1 个字段位 token（算子走调用那条道）。
        return _fail(
            "  ⛔ 字段核验不过：这条文本里**一个字段位 token 都没有**"
            "——它不像一条表达式（注释？纯符号？空壳？）。\n"
            "    （若确实是表达式：字段名是否被写成了平台不认的形式？）"
        )
    if unknown:
        if len(unknown) > registration.UNKNOWN_REPORT_MAX:
            where = f"{len(unknown)} 个陌生 token（超过 {registration.UNKNOWN_REPORT_MAX} 个——多半不是一条表达式，逐个列出会泄漏误入文件的内容，故只报计数）"
        else:
            where = "、".join(f"`{tok}`" for tok in unknown)
        return _fail(
            f"  ⛔ 字段核验不过：字段池里查无 → {where}\n"
            "    （若这是平台算子：紧跟 `(` 的算子不会被核；"
            "若是新字段：afm design fields --refresh 重刷缓存后再试）"
        )
    group_note = f"（其中 {', '.join(groups)} 为 GROUP 型分组）" if groups else ""
    print(f"  字段核验 = {len(known)} 个全部在池{group_note}")

    _report_shape(expression)

    registered, unreadable = registration.registered_expressions(db)
    # 判据全在 `registration.collision`（唯一住处）：空白变体 / 规范形双向 /
    # 同一条幂等三条路都在那边，本层只管把它翻成报告与退出码。
    verdict = registration.collision(expression, settings, registered)
    if verdict.candidate_id is not None:
        return _fail(
            f"  ⛔ 重复核验不过：本表达式与已登记候选 **{verdict.candidate_id}** "
            f"{verdict.why}——重发会撞 close_duplicate_alpha 白烧预算，拒登记。"
        )
    # ⚠️ 命中是**表达式级**（文本归一后同形），不是身份级：身份 = 表达式 + settings，
    # 同一表达式换 settings 是一次合法的新实验，故这里只报不拒——身份级重复
    # 交给台账（save/register 同内容幂等、同 ID 异内容拒）。
    hit = (
        "已登记同一 (表达式, settings)（身份级是否同一条由台账判定）"
        if verdict.exact
        else "未命中"
    )
    print(f"  重复核验 = {hit}（索引 {len(registered)} 条 (表达式, settings) 组合）")
    print(
        "   覆盖限度：规范形比对只覆盖「单组件 · 无显式权重」的写法"
        "（`expand_known_forms` 的实现取舍）+ 本地解析器认得的形态"
        "——多组件 / 带权重 / 未覆盖形态不在其内"
    )
    print(
        "   并发限度：判定用的是这一次读（advisory）——两个登记进程并发、"
        "提交等价而文本不同的一对时，两边都可能读到旧集合而双放行"
    )
    if unreadable:
        print(
            f"   ⚠️ 去重集不完整：{unreadable} 条台账行读不回 ⇒ **本轮重复核验有盲区**"
        )

    try:
        doc = candidates.build_candidate(
            expression=expression,
            sim_settings=settings,
            source="generated",
            origin_ref=args.origin_ref,
        )
    except ValueError as exc:
        return _fail(f"  ⛔ 候选构造不合法：{exc}")

    print("  无法判定（本命令不假装已确认）：")
    for item in UNVERIFIABLE:
        print(f"    · {item}")
    print(f"  candidate_id = {doc['candidate_id']}")

    if args.dry_run:
        print("  --dry-run：只核不写（未落盘、未登记）")
        return 0

    try:
        path = candidates.save_candidate(root, doc)
    except ValueError as exc:
        return _fail(f"  ⛔ 候选落盘被拒：{exc}")
    # ⚠️ 落盘与登记**分两段报**：登记失败时磁盘上已经多了一个文件（不可逆的
    # 那一半），合并成一句「落盘/登记被拒」会让操作者以为什么都没写。
    try:
        with Store(db) as store:
            store.init_schema()  # 写入口过版本闸
            created = store.register_candidate(
                doc["candidate_id"],
                "generated",
                str(path),
                candidates.candidate_file_sha256(path),
                args.origin_ref,
            )
    except SystemExit as exc:
        # 台账版本不符（`init_schema` 的版本闸）——环境不对，不是「内容被拒」
        return _env_fail(f"  ⛔ 台账不可用（版本/迁移）：{exc}")
    except sqlite3.OperationalError as exc:
        return _env_fail(f"  ⛔ 台账不可用（{exc}）——先修台账再重跑")
    except ValueError as exc:
        return _fail(
            f"  ⛔ 候选已落盘但**台账登记被拒**：{exc}\n"
            f"     文件已在 {path}——重跑本命令可自愈（落盘幂等 + 登记补写）；"
            "若要换 origin_ref，先删该文件再重跑。"
        )
    print(f"  文件 = {path}")
    print("  台账 = 新建" if created else "  台账 = 已登记（同内容幂等）")
    print("  ⛔ 表达式本体只在 state/run/candidates/（gitignored，不入库）")
    return 0
