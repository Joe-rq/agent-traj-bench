"""设计空间命令族：design ledger / fields / project / next（issue #114 拆自 cli.py）。"""

import argparse
import pathlib
import sys
from datetime import UTC, datetime

from .. import paths, projection, safeio
from ..storage import now_rfc3339
from ._shared import MSG_LEDGER_MISSING, _atomic_write, _make_wq_client


def cmd_design_ledger(args: argparse.Namespace) -> int:
    """构建设计空间账本（issue #14 完成标准 2）：本仓台账 + 旧仓只读 → md。"""
    from .. import design_space

    try:
        collected = design_space.collect_two_sources(
            args.legacy_db,
            missing_note="旧仓未提供（--legacy-db 缺省，设计空间不含历史段）",
        )
    except FileNotFoundError as exc:
        print(exc, file=sys.stderr)
        return 2
    if collected is None:
        print(MSG_LEDGER_MISSING, file=sys.stderr)
        return 2
    rows, sources_desc = collected
    agg, stats = design_space.aggregate(rows)
    document = design_space.render_ledger(
        agg, stats, built_at=now_rfc3339(), sources_desc="；".join(sources_desc)
    )
    if stats.parsed_ratio < design_space.MIN_PARSED_RATIO:
        # 覆盖率不足是构建器的短板不是数据的错——警告给维护者，不静默吞
        print(
            f"警告：表达式解析覆盖率 {(stats.parsed_ratio * 100):.1f}% "
            f"< {design_space.MIN_PARSED_RATIO:.0%}（解析器形态覆盖不足，账本可能缺格）",
            file=sys.stderr,
        )
    if args.out:
        out_path = pathlib.Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        text = document + "\n"
        # ⚠️ **读取侧也不跟随 symlink**（`safeio.read_no_follow`）：这里读到的东西会被
        # **写进新文件**（已归档文件的 frontmatter 原样保留）——落点是 symlink 时
        # 采纳外部内容，等于把仓外文件的头部搬进我方档案。第 3 轮 B 谱系 P2。
        existing = safeio.read_no_follow(out_path)
        if existing is not None:
            existing = existing.decode("utf-8")
            # 已归档文件：frontmatter（编号/日期/title，dev-docs 纪律）原样保留，
            # 只换正文——重建是一等公民操作，不许丢档案头部。
            # 精确行语义（行首尾都是 ---，与 dossier 解析同款）：substring 匹配
            # 会把正文里恰好含 --- 的行误当边界；未闭合（畸形头部）loud 拒写不静默
            body_lines = existing.splitlines(keepends=True)
            if body_lines and body_lines[0].strip() == "---":
                end_idx = next(
                    (
                        i
                        for i in range(1, len(body_lines))
                        if body_lines[i].strip() == "---"
                    ),
                    None,
                )
                if end_idx is None:
                    print(
                        f"归档文件 frontmatter 未闭合（首行 --- 无配对）：{out_path}"
                        "——拒写，先人工修复头部",
                        file=sys.stderr,
                    )
                    return 1
                frontmatter = "".join(body_lines[: end_idx + 1])
                text = frontmatter + "\n" + text
        _atomic_write(out_path, text)
        print(f"设计空间账本已写：{out_path}")
    else:
        print(document)
    return 0


def cmd_design_fields(args: argparse.Namespace) -> int:
    """datafields 缓存管理（issue #32 PR1）：--refresh 真实拉取；缺省显示统计。

    拉取只读零额度（issue #30 实证）；429 退避内置。缓存无 TTL——平台
    字段集低频变动，何时刷新由设计者定。
    """
    from .. import datafields

    if args.refresh:
        try:
            client = _make_wq_client()
            with client:
                client.authenticate()
                cache = datafields.fetch_datafields(
                    lambda offset: datafields.wq_get_page(client, offset)
                )
        except RuntimeError as exc:
            # 429 耗尽/契约漂移/半截拒写都是写给人看的一句话——不砸 traceback
            # （concurrency 审计 P2-2；WQError 凭据类由 main 统一收口）
            print(f"错误：{exc}", file=sys.stderr)
            return 1
        path = datafields.save_cache(cache)
        # 落盘后立刻回读一次：契约漂移闸挂在 load 上，不验这一下就等于把问题
        # 推迟到下次使用——那时命令早已报过「刷新成功」（issue #72 评审 P3）。
        try:
            datafields.load_cache(path)
        except RuntimeError as exc:
            print(f"错误：刷新成功但回读未过闸——{exc}", file=sys.stderr)
            return 2
        counts = cache.type_counts()
        type_desc = "、".join(f"{t} {n}" for t, n in counts.items())
        print(f"datafields 缓存已刷新（回读校验通过）：{path}")
        print(
            f"  共 {len(cache.fields)} 字段（{type_desc}）· fetched_at {cache.fetched_at}"
        )
        return 0
    try:
        cache = datafields.load_cache()
    except RuntimeError as exc:
        # 坏缓存一句话收口（双谱系轮 1 同中 P1：查统计正是本命令的用途，
        # 坏形态路径必须最先被走到）
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    if cache is None:
        print(
            "datafields 缓存缺位（首次使用先拉取：afm design fields --refresh；"
            "只读零额度）",
        )
        return 2
    counts = cache.type_counts()
    print(f"缓存：{paths.datafields_cache_path()}")
    print(f"  fetched_at {cache.fetched_at} · 共 {len(cache.fields)} 字段")
    print("  类型：" + "、".join(f"{t} {n}" for t, n in counts.items()))
    ds_counts = cache.dataset_counts()
    print(
        f"  数据集 {len(ds_counts)} 个："
        + "、".join(f"{d} {n}" for d, n in ds_counts.items())
    )
    return 0


def cmd_design_project(args: argparse.Namespace) -> int:
    """推演模型（issue #14 完成标准 3）：混合稀释 / 窗口-相关曲线。"""

    if args.mix is not None:
        if args.rho_ac is None:
            print(
                "--mix 需要 --rho-ac（主体组件与参照池的实测相关，如 G11 的 0.7512）",
                file=sys.stderr,
            )
            return 2
        # ρ_ab/ρ_bc 缺省值单源 = projection 常量（argparse default 已指过去）
        value = projection.mix_correlation(
            args.mix, args.rho_ac, rho_ab=args.rho_ab, rho_bc=args.rho_bc
        )
        print("混合稀释推演（预估，不冒充实测）：")
        print(
            f"  w_main={args.mix}  ρ_ac={args.rho_ac}  ρ_ab={args.rho_ab}  ρ_bc={args.rho_bc}"
        )
        print(
            f"  推演 SELF_CORR ≈ {value:.4f}（平台线 {projection.SELF_CORR_PLATFORM_LINE}，"
            f"{'过' if value < projection.SELF_CORR_PLATFORM_LINE else '超'}）"
        )
        return 0
    value, extrapolated = projection.window_correlation(args.window)
    print("窗口-相关曲线推演（预估，不冒充实测；两实测点线性，est_eps/close 族）：")
    if extrapolated:
        print(
            f"  ⚠ 窗口 {args.window} 在区间 [63, 252] 外——外推不可信"
            "（六发实证：短窗 ts_rank 对季度数据失去区分度）"
        )
    print(
        f"  窗口 {args.window} → 推演 SELF_CORR ≈ {value:.4f}"
        f"（平台线 {projection.SELF_CORR_PLATFORM_LINE}）"
    )
    return 0


def cmd_design_next(args: argparse.Namespace) -> int:
    """排序建议（issue #14 完成标准 4）：信息增益×过线概率 → top-N 候选+假设草案。"""
    from .. import datafields, design_space, suggest

    if args.top < 1:
        print(f"--top 必须 ≥1（got {args.top}）", file=sys.stderr)
        return 2
    try:
        collected = design_space.collect_two_sources(
            args.legacy_db,
            missing_note="旧仓未提供（--legacy-db 缺省，强源判定视野=本仓，建议显式传入）",
        )
    except FileNotFoundError as exc:
        print(exc, file=sys.stderr)
        return 2
    if collected is None:
        print(MSG_LEDGER_MISSING, file=sys.stderr)
        return 2
    rows, sources_desc = collected
    # datafields 缓存只读注入（issue #32 PR1）：design next 不自动触网——
    # 纯函数性（不写库不触网）是 suggest 的立身之本，缓存缺位只注记不拦
    try:
        cache = datafields.load_cache()
    except RuntimeError as exc:
        print(f"datafields 缓存不可用：{exc}", file=sys.stderr)
        return 2
    external_fields = None
    external_datasets = None
    external_vector_fields = None
    # 字段原文旁注（issue #57 PR2）：只呈现不判档——判据不足时下结论就是误导
    # （有界小实验见 `docs/experiments/exp003-field-semantic-judgment/`）。
    # 与 external_* 分开注入：账本内字段也吃这一份（查不到即如实标「无描述可查」），
    # 而 external_* 只服务「账本外新入场」那条路。
    field_descriptions = None
    field_dataset_names = None
    field_stats = None
    if cache is not None:
        matrix_ids = cache.matrix_ids()
        vector_ids = cache.vector_ids()
        # 全类型超集投影（不只 MATRIX）：账本内字段若在缓存里也该吃到旁注
        field_descriptions = cache.description_map()
        field_dataset_names = cache.dataset_name_map()
        # 平台元数据三元组（issue #92）：与 description 同一旁注装置同注入
        field_stats = cache.field_stats_map()
        if matrix_ids:
            external_fields = matrix_ids
            # epsilon 槽位打分用（issue #32 PR2）：字段→数据集投影（方法族）
            external_datasets = cache.dataset_map()
            sources_desc.append(
                f"datafields 缓存 MATRIX {len(matrix_ids)} 字段"
                f"（fetched_at {cache.fetched_at}，{suggest.EXTERNAL_TAG}见候选标注）"
            )
        else:
            # 零 MATRIX：如实列实际类型分布（双谱系轮 1 同点：GROUP/SYMBOL/
            # UNIVERSE 等类型存在，写死「全 VECTOR」可能与事实相悖）
            other = cache.type_counts()
            other_desc = "、".join(f"{t} {n}" for t, n in other.items()) or "空"
            sources_desc.append(
                f"datafields 缓存 MATRIX 0 字段（其余 {other_desc}；"
                f"fetched_at {cache.fetched_at}）"
            )
        if vector_ids:
            # VECTOR 聚合入场（issue #32 PR3）：vec_avg 包装在 suggest 层——
            # 独立来源行（pr-ready 三路同中 P1：原插行使上方 else 被换父，
            # M>0/V=0 时输出自相矛盾源行）
            external_vector_fields = vector_ids
            sources_desc.append(
                f"datafields 缓存 VECTOR {len(vector_ids)} 字段（vec_avg 聚合入场）"
            )
    else:
        sources_desc.append(
            "datafields 缓存缺位（开族池不含账本外字段；刷新：afm design fields --refresh）"
        )
    # 平台核对层的陈旧提示（issue #135 下半场）：排不进数据源清单——它不是本
    # 次的输入源，是**判据可信度**的旁注。设计命令照旧不触网（纯函数性是立身
    # 之本），盲窗靠这个数自己现形。
    staleness = design_space.pool_staleness(paths.ledger_path())
    if staleness is None:
        sources_desc.append(
            "在池核对层缺位（台账 v21 之前建库）：在池判据只有 submissions 一路，"
            "跑一次 afm init 迁移"
        )
    else:
        last = staleness["last_at"]
        if last is None:
            sources_desc.append(
                "在池核对层为空（从没跑过 afm pool）：平台在池的因子在设计器眼里"
                "不存在——建议先跑一次 afm pool"
            )
        else:
            days = (datetime.now(UTC) - datetime.fromisoformat(last)).days
            # 负天数 = 上次核对时刻在后面（时钟回拨 / 手工传了未来时刻）。
            # **不许 clamp 成 0**：0 天前是这个数最「新」的值，会把异常伪装成
            # 刚核过——把这层唯一的盲窗信号反过来用。如实报成异常。
            age = f"{days} 天前" if days >= 0 else f"{-days} 天**后**（时钟异常）"
            sources_desc.append(
                f"在池核对：{staleness['n_verified']} 条已核对"
                f"（{staleness['n_active']} 条 ACTIVE）· 上次 {last}（{age}）"
                f" · {staleness['n_unverified']} 条未核对"
            )
    agg, _stats = design_space.aggregate(rows)
    # 全量已登记候选的幂等去重集（不看结局分母——operational_error 也是 POST
    # 过的，重发同样白烧；G13 幽灵修复）+ 旧仓行（表达式重发同理）
    known = design_space.collect_known_expressions(paths.ledger_path())
    known |= {design_space.normalize_expression(r.expression) for r in rows}
    # 并入规范形（issue #52 评审 P1）：同一个格可能有多种文本写法
    # （`group_rank(…,market)` 与 `rank(…)`、`ts_rank(-X,W)` 与 `-ts_rank(X,W)`），
    # 只按原文登记会让重建出的候选被判成「新表达式」→ 重发等价候选白烧预算
    known = suggest.expand_known_forms(known)
    result = suggest.suggest(
        agg,
        top_n=args.top,
        known_expressions=known,
        external_fields=external_fields,
        external_datasets=external_datasets,
        external_vector_fields=external_vector_fields,
        field_descriptions=field_descriptions,
        field_dataset_names=field_dataset_names,
        field_stats=field_stats,
    )
    document = suggest.render_suggestions(
        result,
        top_n=args.top,
        built_at=now_rfc3339(),
        sources_desc="；".join(sources_desc),
    )
    if args.out:
        # 草案是私有设计产出，不自动入库；输出路径不得命中任一输入库——
        # 误把 --out 指到 ledger.db/旧库会原子覆盖数据源（codex 轮 6 P0：
        # 破坏性守卫，拦得住但不堵死——换任意其它路径即放行）
        out_path = pathlib.Path(args.out).resolve()
        input_paths = {paths.ledger_path().resolve()}
        if args.legacy_db:
            input_paths.add(pathlib.Path(args.legacy_db).resolve())
        if out_path in input_paths:
            print(
                f"--out 不得指向输入库（{out_path}）——会覆盖数据源，拒写",
                file=sys.stderr,
            )
            return 2
        _atomic_write(pathlib.Path(args.out), document + "\n")
        print(f"排序建议已写：{args.out}")
    else:
        print(document)
    return 0
