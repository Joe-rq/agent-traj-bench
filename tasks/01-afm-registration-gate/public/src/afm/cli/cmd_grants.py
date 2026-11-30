"""授权与台账命令族：init / ledger / replay-select / grant / grant-daily（issue #114 拆自 cli.py）。"""

import argparse
import json
import pathlib
import sys

from .. import candidates, grants, paths
from ..models import OutcomeClass, ResearchDenominator
from ..storage import Store
from ._shared import MSG_LEDGER_MISSING


def cmd_init(_args: argparse.Namespace) -> int:
    root = paths.ensure_dirs()
    db = paths.ledger_path(root)
    with Store(db) as store:
        store.init_schema()
    print(f"运行目录就绪：{root}")
    print(f"台账已初始化：{db}")
    return 0


def cmd_ledger(_args: argparse.Namespace) -> int:
    db = paths.ledger_path()
    if not db.exists():
        print(MSG_LEDGER_MISSING, file=sys.stderr)
        return 2
    with Store(db) as store:
        store.init_schema()  # 幂等；版本不符在此 loud fail——读路径同样过版本闸
        counts = store.outcome_counts()
        success = store.success_count()
        denominator = store.denominator_counts()
        grants = store.list_grants()

    total = sum(counts.values())
    print(f"结果落账：{total} 条")
    for klass in OutcomeClass:
        print(f"  {klass}: {counts.get(klass, 0)}")
    included = denominator.get(ResearchDenominator.INCLUDED, 0)
    b_metrics = denominator.get("included_b_metrics", 0)
    no_value = counts.get(OutcomeClass.NO_VALUE, 0)
    rate = (
        f"{no_value / included:.2%}" if included else "—"
    )  # 分母为 0 也显示，不整行隐藏
    b_note = (
        f"（含 {b_metrics} 条有指标运行故障——B 口径，issue #23）" if b_metrics else ""
    )
    print(
        f"有效因子数（人确认后计入）：{success}；研究分母：{included}{b_note}；无价值率：{rate}"
    )
    if grants:
        print("授权：")
        for grant in grants:
            # kind 列 v17 起恒非空（迁移 DEFAULT one_shot）
            print(
                f"  {grant['grant_id']}  [{grant['kind']}]"
                f"  消耗 {grant['consumed']}/{grant['max_simulations']}"
                f"  授权人 {grant['authorized_by']}  时限至 {grant['not_after'] or '未设'}"
            )
    return 0


def cmd_replay_select(args: argparse.Namespace) -> int:
    """从参考原台账选一个有完整历史记录的表达式，导出 replay 候选。

    只读打开（mode=ro&immutable=1，不产生 -wal/-shm）；表达式本体只写
    state/run/candidates/（gitignored，永不入库）。
    """
    db_path = pathlib.Path(args.db)
    if not db_path.exists():
        print(f"参考原库不存在：{db_path}", file=sys.stderr)
        return 2
    # 路径 quote 与只读语义单源在 paths.connect_ro（含 ?/# 的路径会被 URI 语义截断参数）
    conn = paths.connect_ro(db_path, immutable=True)
    try:
        row = conn.execute(
            "SELECT e.body, s.settings_json, s.status FROM expressions e"
            " JOIN simulation_results s ON s.expression_id = e.expression_id"
            " WHERE s.result_id = ?",
            (args.result_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        print(f"result_id 不存在：{args.result_id}", file=sys.stderr)
        return 2
    body, settings_json, status = row

    origin_ref = f"{db_path.name}#simulation_results/{args.result_id}"
    raw_settings = json.loads(settings_json)
    # 参考原 settings_json 可能带研究元数据（test_period_* 等白名单外键）——
    # 它们不是 WQ POST 参数，导入时过滤掉（POST 契约与 V1 白名单保持一致），
    # 过滤动作打印留痕（被滤了什么，可审计）
    from ..candidates import _ALLOWED_SETTING_KEYS

    dropped = sorted(set(raw_settings) - _ALLOWED_SETTING_KEYS)
    if dropped:
        print(f"过滤参考原 settings 白名单外键：{dropped}")
    doc = candidates.build_candidate(
        expression=body,
        sim_settings={
            k: v for k, v in raw_settings.items() if k in _ALLOWED_SETTING_KEYS
        },
        source="replay",
        origin_ref=origin_ref,
    )
    root = paths.run_root()
    path = candidates.save_candidate(root, doc)
    # 顺手登记候选（公开 CLI 全链：replay-select → grant → plan 不再断在中间一步）
    import hashlib

    with Store(paths.ledger_path()) as store:
        store.init_schema()  # 写入口也过版本闸
        created = store.register_candidate(
            doc["candidate_id"],
            "replay",
            str(path),
            hashlib.sha256(path.read_bytes()).hexdigest(),
            origin_ref,
        )
    print(f"replay 候选已导出：{path}")
    print(f"  candidate_id = {doc['candidate_id']}")
    print(f"  来源状态 = {status}；origin = {origin_ref}")
    if not created:
        print("  候选已登记（同内容幂等）")
    print("  表达式本体只在 state/run/candidates/（gitignored，不入库）")
    return 0


def cmd_grant(args: argparse.Namespace) -> int:
    """登记授权：数值人手填（YAML 文件），确认短语证明人读过 ID 并认可。"""
    path = pathlib.Path(args.file)
    if not path.exists():
        print(f"授权文件不存在：{path}", file=sys.stderr)
        return 2
    doc = grants.load_grant(path)  # 身份不符/结构不合法在此 loud fail
    gid = doc["grant_id"]
    grants.check_confirm_phrase(args.confirm, gid)

    with Store(paths.ledger_path()) as store:
        store.init_schema()  # 写入口过版本闸（幂等；版本不符 loud fail）
        created = store.register_grant(grants.grant_row_from_doc(doc))
    if created:
        print(
            f"授权已登记：{gid}  额度 {doc['max_simulations']}  授权人 {doc['authorized_by']}"
        )
    else:
        print(f"授权已存在（同内容幂等）：{gid}")
    return 0


def cmd_grant_daily(args: argparse.Namespace) -> int:
    """从常设授权幂等派生当日 grant 行（issue #14 日预算闸，UTC 日界）。

    派生不是新人手授权——人手边界在常设授权登记那一次（AUTHORIZE 敲一次）；
    本命令机器生成、无确认短语。同日重复调用同 grant_id，幂等。
    """
    with Store(paths.ledger_path()) as store:
        store.init_schema()  # 写入口过版本闸（幂等；版本不符 loud fail）
        standing = store.get_grant(args.standing)
        if standing is None:
            print(f"常设授权未登记：{args.standing}", file=sys.stderr)
            return 2
        try:
            doc = grants.derive_daily_doc(standing)  # kind/复核期时窗校验在此
        except ValueError as exc:
            # 运行状态错误（非 standing / 未生效 / 过复核期）→ 可读报错非栈回溯
            print(f"派生被拒：{exc}", file=sys.stderr)
            return 1
        gid = doc["grant_id"]
        # daily 唯一入库口：来源绑死 standing（继承一致性/窗 ⊆ 父窗在 Store 层复核）
        created = store.register_derived_daily(
            grants.grant_row_from_doc(doc), args.standing
        )
    state = "已派生" if created else "已存在（同日幂等）"
    print(
        f"当日授权{state}：{gid}  额度 {doc['max_simulations']}\n"
        f"  窗口 {doc['not_before']} ~ {doc['not_after']}"
        f"  授权人 {doc['authorized_by']}"
    )
    return 0
