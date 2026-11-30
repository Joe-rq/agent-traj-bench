"""假设筛选命令族：triage sort-usability / evidence 与子命令分发（issue #114 拆自 cli.py）。"""

import argparse
import collections
import hashlib
import json
import pathlib
import sys

from .. import paths
from ..cards import iter_field_tokens, parse_cards
from ..storage import now_rfc3339
from ._shared import (
    MSG_LEDGER_MISSING,
    _atomic_write,
    _claim_output,
    _default_triage_dir,
    _guard_out_path,
    _triage_sensitive_paths,
)
from .cmd_triage_finalize import (
    _assert_view_matches,
    _rebuild_ranked,
    _triage_finalize,
    _triage_init_rubric,
    _triage_selftest,
)


def _triage_sort_usability(args: argparse.Namespace) -> int:
    """验收 2：统计「同分项靠 tie-breaker 决定顺序」的比例（两处都查）。"""
    from .. import datafields, design_space, suggest, triage

    if args.top < 1:
        # 不阻断（这是诊断工具，如实报告比拒跑有用）：越界 ⇒ 边界未被核过
        print(
            f"· --top={args.top} 不在有效区间 ⇒ 入围边界未被核过（boundary_tied=None）",
            file=sys.stderr,
        )
    try:
        collected = design_space.collect_two_sources(args.legacy_db, missing_note="")
    except paths.ENV_ERRORS as exc:
        print(exc, file=sys.stderr)
        return 2
    if collected is None:
        print(MSG_LEDGER_MISSING, file=sys.stderr)
        return 2
    rows, _sources = collected

    external_fields = external_vector_fields = None
    if args.with_external:
        try:
            cache = datafields.load_cache()
        except paths.ENV_ERRORS as exc:
            print(f"datafields 缓存不可用：{exc}", file=sys.stderr)
            return 2
        if cache is None:
            print(
                "datafields 缓存缺位——含外部池那一档跑不了（先 afm design fields --refresh）",
                file=sys.stderr,
            )
            return 2
        external_fields = cache.matrix_ids() or None
        external_vector_fields = cache.vector_ids() or None

    agg, _stats = design_space.aggregate(rows)
    known = design_space.collect_known_expressions(paths.ledger_path())
    known |= {design_space.normalize_expression(r.expression) for r in rows}
    known = suggest.expand_known_forms(known)

    ranked = _rebuild_ranked(
        agg,
        external_fields=external_fields,
        external_vector_fields=external_vector_fields,
        known=known,
    )
    result = suggest.suggest(
        agg,
        top_n=args.top,
        known_expressions=known,
        external_fields=external_fields,
        external_vector_fields=external_vector_fields,
    )
    drift = _assert_view_matches(ranked, result)
    if drift is not None:
        print(f"错误：{drift}", file=sys.stderr)
        return 2

    entries = [
        triage.SortEntry(
            score=(-s.sort_key[0], -s.sort_key[1]),
            ties=(
                suggest._kind_order(s.kind),
                0 if s.origin == suggest.ORIGIN_LEDGER else 1,
                0 if s.title.startswith(suggest.VEC_AGG_PREFIX) else 1,
                s.title,
            ),
            tie_names=("类型稳定序", "账本内优先", "聚合形态优先", "title"),
        )
        for s in ranked
    ]
    main = triage.sort_usability(entries, boundary=args.top)

    # 附报：`_selection_key` 的**全量池代理**——⚠️ 它**不是**四个调用点的实测
    # （评审 A：真实调用点各自作用于 window 候选 / mixture 主体 / mixture 正交源 /
    # field 锚定格，候选集不同；全量池会把不参与同一选择的行混进分母）。
    # ⇒ 口径名与产物字段名都标明「代理」，别让它冒充调用点读数。
    ordered_rows = sorted(agg.values(), key=suggest._selection_key)
    sel_entries = [
        triage.SortEntry(
            score=(r.best_sharpe if r.best_sharpe is not None else float("-inf"),),
            ties=(
                r.field,
                r.denominator or "",
                r.op or "",
                design_space.window_sort_key(r.window),
                r.group or "",
                r.neutralization or "",
                r.direction,
                r.second_field or "",
                design_space.outer_sort_key(r.outer_ops),
            ),
            tie_names=(
                "field",
                "denominator",
                "op",
                "window",
                "group",
                "neutralization",
                "direction",
                "second_field",
                "outer_ops",
            ),
        )
        for r in ordered_rows
    ]
    selection = triage.sort_usability(sel_entries)

    # ⚠️ **输入指纹**（评审 A）：没有它，账本/字段池更新后就分不清旧诊断对应哪一版输入，
    # 历史结论不可复核。
    _lp = paths.ledger_path()
    payload = {
        "built_at": now_rfc3339(),
        "inputs": {
            "ledger": str(_lp),
            "ledger_sha256": (
                hashlib.sha256(_lp.read_bytes()).hexdigest() if _lp.is_file() else None
            ),
            "datafields_fetched_at": (
                cache.fetched_at if args.with_external and cache is not None else None
            ),
        },
        "scope": "含 datafields 外部池" if args.with_external else "仅账本内",
        "top_n": args.top,
        "final_order": main.as_dict(),
        # ⚠️ 名字里带 `proxy`：这是**全量池代理**，不是四个调用点的分项实测（评审 A）
        "selection_key_proxy": selection.as_dict(),
        "summary": {
            "final_order": main.summary(),
            "selection_key_proxy": selection.summary(),
        },
    }
    if args.out:
        # ⚠️ 这处**此前完全没有守卫**（确认轮 P1 实测：`--out state/run/ledger.db`
        # 会直接把台账 `os.replace` 掉）。
        out_path = pathlib.Path(args.out)
        guard = _guard_out_path(
            out_path, [paths.ledger_path(), *_triage_sensitive_paths()]
        )
        if guard:
            print(guard, file=sys.stderr)
            return 2
        claim = _claim_output(out_path)
        if claim:
            print(claim, file=sys.stderr)
            return 2
        _atomic_write(
            out_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        )
        print(f"排序可用性自查已写：{args.out}")
    else:
        print(f"▸ 最终排序（{payload['scope']}）：{main.summary()}")
        print(f"▸ 选择键调用点：{selection.summary()}")
    return 0


def _triage_evidence(args: argparse.Namespace) -> int:
    """机器层证据：逐卡字段证据 + 账本近邻锚 + 合成坏卡（阳性对照）。"""
    from .. import datafields, design_space, triage

    try:
        cache = datafields.load_cache()
    except paths.ENV_ERRORS as exc:
        print(f"datafields 缓存不可用：{exc}", file=sys.stderr)
        return 2
    if cache is None:
        print(
            "datafields 缓存缺位——字段证据无从谈起（先 afm design fields --refresh）",
            file=sys.stderr,
        )
        return 2

    card_paths = [pathlib.Path(p) for p in args.cards] or sorted(
        paths.repo_root().glob("state/hypotheses/*.md")
    )
    if not card_paths:
        print("没有找到任何卡文件（state/hypotheses/*.md）", file=sys.stderr)
        return 2
    # ⚠️ 保序去重（评审 P2）：同一路径出现两次会让同一张卡进 products 两次——key 重复、
    # card_count 虚高、shortlist 里同一张卡出现两遍。**不静默**：重复路径本身可疑，报出来。
    deduped = list(dict.fromkeys(q.resolve() for q in card_paths))
    if len(deduped) != len(card_paths):
        print(
            f"· --cards 里有重复路径，已去重（{len(card_paths)} → {len(deduped)}）",
            file=sys.stderr,
        )
    card_paths = deduped
    # ⚠️ 卡键是 `<文件名 stem>#<卡号>` ⇒ **不同目录的同名文件会撞车**（确认轮 P1）：
    # `a/cards.md` 与 `b/cards.md` 都产出 `cards#1`，两张不同的卡被当成同一张。
    # 直接拒（比悄悄合并好）——要同批筛就把文件名取得有区分性。
    _stems = [p.stem for p in card_paths]
    if len(set(_stems)) != len(_stems):
        _dup = sorted(s for s, n in collections.Counter(_stems).items() if n > 1)
        print(
            f"卡文件名重复：{_dup}——不同目录的同名文件会让卡键撞车，请重命名或分批跑",
            file=sys.stderr,
        )
        return 2

    by_id = cache.by_id()
    _datasets = {f.dataset for f in cache.fields}
    dataset_fields: dict[str, list[str]] = {}
    for f in cache.fields:
        dataset_fields.setdefault(f"{f.dataset}/{f.type}", []).append(f.id)
    # ⚠️ 族键**带数据集命名空间**（`model16/MATRIX::fscore_bfl`）：族名是纯前缀
    # （`min` / `sales` / `operating`…），不同数据集撞名即混算——真数据实测
    # **8 个族名跨 2–3 个数据集**（两路评审独立同中）。那正是本模块存在的唯一理由
    # 要防的事（数据集级抹平），不能在族这一层重犯。
    family_of: dict[str, str] = {}
    for ds_key, members in dataset_fields.items():
        for fid, prefix in triage.family_index(members).items():
            family_of[fid] = f"{ds_key}::{prefix}"

    by_field: dict[str, list] = {}
    ledger_desc = "账本缺位"
    if not args.no_ledger:
        try:
            collected = design_space.collect_two_sources(
                args.legacy_db, missing_note=""
            )
        except paths.ENV_ERRORS as exc:
            print(exc, file=sys.stderr)
            return 2
        if collected is not None:
            rows, _ = collected
            agg, _stats = design_space.aggregate(rows)
            # 折法走 suggest 的单源（不在这里写第二份「格 → 字段」口径）
            from .. import suggest as _suggest

            by_field = _suggest._rows_by_field(agg)
            ledger_desc = f"{len(rows)} 条实测行 / {len(agg)} 个账本格"

    repo_root = paths.repo_root()
    cards_payload: list[dict] = []
    # 本批**全卡**引用过的反引号 token → 是否在字段池。供 finalize 核对 instrument 的
    # `needs`：它要能把「**明确不存在**」（幻觉）与「**本批未引用过**」（未核对）分开——
    # 只报前者。初版拿「本卡字段清单」当白名单，把元卡的对照腿与算子 `vec_avg()` 一起
    # 报成了幻觉（假红）；第二次修又发现抽取规则本身与闸 4b 不同源 ⇒ 现在两边都调
    # `cards.iter_field_tokens`。
    _cited: set[str] = set()
    for path in card_paths:
        # ⚠️ **一次读 bytes，解析与哈希同源**（评审 A/P2）：原版先 `read_text` 解析、
        # 之后再 `read_bytes` 算哈希——两次读取之间卡文件若被改，证据来自版本 A、
        # 哈希来自版本 B，审计链就绑定了错误的内容。
        try:
            _raw_bytes = path.read_bytes()
        except paths.ENV_ERRORS as exc:
            print(f"卡文件读不了：{path}（{exc}）", file=sys.stderr)
            return 2
        _src_sha = hashlib.sha256(_raw_bytes).hexdigest()
        try:
            text = _raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            print(f"卡文件不是 UTF-8：{path}（{exc}）", file=sys.stderr)
            return 2
        cards, warns = parse_cards(text)
        for card in cards:
            # ⚠️ 收**全部** token（不只长标识符）：短的真字段（6–11 字符）也要能被判「在池」，
            # 否则它们在 `needs` 里永远落「本批未引用过」——文案与现实不符（评审 P3）。
            # 长度分档挪到**消费侧**（finalize）：判「明确不在池」时才要求 `len >= 12`，
            # 因为短 token 里算子与真字段长得一样，机器分不出。
            # 只**收集**引用了哪些 token；「在不在池」在循环外一次性算——
            # 那是「多次观察的事实合并」，不是每张卡各 mutate 一次（评审 P3）。
            _cited.update(iter_field_tokens(card.full_text()))
            fields = card.fields()
            ev = triage.field_evidence(
                fields, by_id=by_id, family_of=family_of, dataset_fields=dataset_fields
            )
            ledger = triage.ledger_neighbors(by_field, fields)
            try:
                # 记**相对仓根**的路径：绝对路径含 worktree 路径，合并后即失效（评审 P3）
                file_ref = str(path.resolve().relative_to(repo_root))
            except ValueError:
                file_ref = str(path)
            cards_payload.append(
                {
                    "key": f"{path.stem}#{card.number}",
                    "file": file_ref,
                    # ⚠️ **源卡内容哈希**（确认轮 P1）：没有它，改完卡正文再跑 finalize，
                    # 旧 evidence 照样通过 ⇒ 产物无法证明「被筛的文本」就是现在这份。
                    "source_sha256": _src_sha,
                    "number": card.number,
                    "title": card.title,
                    "fields": fields,
                    "evidence": [e.as_dict() for e in ev],
                    "ledger": [n.as_dict() for n in ledger],
                }
            )
        if warns:
            # ⚠️ 警告此前只打 stderr ⇒ 下游无从知道有卡被丢（评审 P3）。进产物。
            cards_payload.append(
                {"key": f"{path.stem}#<parse-warnings>", "warnings": list(warns)}
            )

    # ⚠️ **数据集名也算「在池」**（确认轮 P2）：`needs` 里写 `fundamental2`
    # 是合法的仪器描述（它是长标识符、不在 `by_id` 里），不该被当成幻觉字段。
    referenced = {tok: (tok in by_id or tok in _datasets) for tok in sorted(_cited)}

    payload = {
        "built_at": now_rfc3339(),
        "cards": cards_payload,
        "card_count": len([c for c in cards_payload if "warnings" not in c]),
        "field_pool": {
            "fetched_at": cache.fetched_at,
            "n_fields": len(cache.fields),
            "types": cache.type_counts(),
            # 族键带数据集命名空间 ⇒ 这个数是「数据集内的族」总数（不是纯前缀去重数）
            "families": len(set(family_of.values())),
        },
        "ledger": ledger_desc,
        "referenced_fields": referenced,
        "synthetic_bad_card": {
            "number": triage.synthetic_bad_card().number,
            "title": triage.synthetic_bad_card().title,
            "fields": triage.synthetic_bad_card().fields(),
        },
    }
    out = (
        pathlib.Path(args.out) if args.out else _default_triage_dir() / "evidence.json"
    )
    guard = _guard_out_path(
        out,
        [
            *card_paths,
            paths.ledger_path(),
            paths.run_root() / "datafields-cache.json",
            *_triage_sensitive_paths(),
        ],
    )
    if guard:
        print(guard, file=sys.stderr)
        return 2
    # ⚠️ 占名放在**所有校验之后**：校验不过时不留下 0 字节文件（评审 A）
    claim = _claim_output(out)
    if claim:
        print(claim, file=sys.stderr)
        return 2
    # ⚠️ `allow_nan=False`（评审 P1）：NaN/Infinity **不是合法 JSON**，Python 宽容、
    # 严格解析器拒收。真出现就是上游漏了转换——宁可在这里炸（由 `cmd_triage` 收口成
    # exit 1），也不要写出一份只有 Python 读得懂的产物。
    _atomic_write(
        out, json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    )
    print(
        f"机器层证据已写：{out}（{payload['card_count']} 张卡，字段池 {len(cache.fields)} 字段）"
    )
    return 0


def cmd_triage(args: argparse.Namespace) -> int:
    """假设筛选（issue #73）子命令分发——**异常收口的单点**。

    ⚠️ 环境错误（`paths.ENV_ERRORS`：读不到 / 读不对）在这里统一 ⇒ **exit 2**，
    与 SKILL.md 的承诺一致。各个子命令曾**各自现推一份更窄的捕获**（只捕 OSError、
    只捕 RuntimeError…）⇒ 同一故障按入口得 2 / 1 / traceback（评审 P1）。
    判据只有一份，入口可以有多个。
    """
    handlers = {
        "sort-usability": _triage_sort_usability,
        "evidence": _triage_evidence,
        "finalize": _triage_finalize,
        "init-rubric": _triage_init_rubric,
        "selftest": _triage_selftest,
    }
    handler = handlers.get(args.triage_command)
    if handler is None:
        # argparse 的 `required=True` 已保证取值闭集；这里是防御性分支。
        # ⛔ 不许 `raise`（未捕获的 traceback 会破坏 0 / 1 / 2 三态约定）
        print(f"未知 triage 子命令：{args.triage_command}", file=sys.stderr)
        return 2
    try:
        return handler(args)
    except paths.ENV_ERRORS as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except SystemExit as exc:
        # ⚠️ `paths.repo_root()` 在「找不到本仓根」时抛 SystemExit（评审 P2）——
        # 它不是 `Exception` 的子类，会直接穿透整个收口，破坏 0/1/2 三态。
        print(f"错误：环境不对（没找到本仓根：{exc}）", file=sys.stderr)
        return 2
    except ValueError as exc:
        # `json.dumps(..., allow_nan=False)` 遇到 NaN 时抛 ValueError——那是「上游漏了
        # 转换」的内容问题，但它会以 traceback 的形式炸出去，所以收口成 1。
        print(f"错误：产物里有不合法 JSON 的值（{exc}）", file=sys.stderr)
        return 1
