"""执行命令族：run / attempt reclassify·resolve / pending / confirm / render（issue #114 拆自 cli.py）。"""

import argparse
import json
import sys

from .. import executor, render
from ..identity import canonical_json
from ..models import OutcomeClass, require_human_decision
from ._shared import _client_or_none, _make_wq_client, _open_store, _render_and_gate


def cmd_run(args: argparse.Namespace) -> int:
    """run <plan_id>：唯一发起新 attempt 的入口；--resume 只 GET 不 POST。"""
    if args.resume and args.plan_id:
        print("run --resume 不带 plan_id（它续查全部在途 attempt）", file=sys.stderr)
        return 2
    if not args.resume and not args.plan_id:
        print("用法：run <plan_id> [--again] 或 run --resume", file=sys.stderr)
        return 2
    if args.resume:
        # 本地恢复不被凭据门阻塞：无凭据时 submitted 续查/补分类跳过，
        # submitting→ambiguous、孤儿补账照常推进
        with _open_store() as store:
            client = _client_or_none()
            if client is not None:
                with client:
                    results = executor.resume(store, client)
            else:
                print("（凭据缺失：网络续查跳过，本地行照常推进）", file=sys.stderr)
                results = executor.resume(store, None)
        if not results:
            print("没有在途 attempt，也没有待补分类/补账的记录")
            return 0
        for r in results:
            outcome = r.get("outcome") or r.get("action") or "?"
            print(f"  {r.get('attempt_id', '?')}: {outcome}")
        return 0
    with _open_store() as store, _make_wq_client() as client:
        summary = executor.run_plan(store, client, args.plan_id, again=args.again)
    print(
        f"attempt {summary['attempt_id']} → {summary.get('outcome', '?')}"
        f"（plan {args.plan_id}）"
    )
    print("  待确认清单：uv run python -m afm pending")
    return 0


def cmd_attempt_reclassify(args: argparse.Namespace) -> int:
    """attempt reclassify <id> --to <pending|effective_negative> --by <人> --note。

    operational_error → pending（issue #5 收官）：机器把 check 未就绪判成运行
    故障是诚实记录，人核实证据链后纠正；check 由系统现场重拉平台原文。
    no_value → effective_negative（issue #57 缺口二）：intent 三判据（证伪/
    封死/改预算）分类器判不了，人决议补判；证据链已完整，不重拉不触网。
    两个方向都留痕（--by/--note 写 incidents），--to 默认 pending（存量用法
    零变化）。
    """
    try:  # 唯一实现共三层五处：本处是给人看的第一道，executor 两臂写在决议之前，
        # storage 两原语是最后一道闸（顺序即防线）
        require_human_decision(args.by, args.note)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    with _open_store() as store:
        if args.to == OutcomeClass.EFFECTIVE_NEGATIVE:
            result = executor.reclassify_negative(
                store, args.attempt_id, decided_by=args.by, note=args.note
            )
        else:
            # 凭据缺失不阻断（同 run --resume 的先例）：在案决议带全平台原文，
            # 可离线兑现；真要首次取证时由 executor loud fail 说清缺什么。
            client = _client_or_none()
            if client is not None:
                with client:
                    result = executor.reclassify(
                        store,
                        client,
                        args.attempt_id,
                        decided_by=args.by,
                        note=args.note,
                    )
            else:
                result = executor.reclassify(
                    store, None, args.attempt_id, decided_by=args.by, note=args.note
                )
    if result.get("already"):
        # 已是目标类：可能是本次会话前的改判，也可能是分类器直接落账——
        # 无论哪种，本次决议都未写入（幂等），明说以免维护者误以为留了痕
        print(
            f"attempt {args.attempt_id} 已是 {result['outcome']}"
            "（此前已改判或分类器落账）——本次决议未重复写入 incidents"
        )
        return 0
    # 方向分句：pending 路径的决议载荷含平台 check 原文，negative 路径不含
    audit_note = (
        "决议留痕已入 incidents"
        if args.to == OutcomeClass.EFFECTIVE_NEGATIVE
        else "决议与平台 check 原文已入 incidents"
    )
    # 重跑兑现（在案决议是此前写的，可能是别人写的）时不写新留痕：此时按本次执行者
    # 报「决议人」是审计归因误导（codex 第 9 轮 P2）——报在案那一位，并说明沿用
    if result.get("decision_reused"):
        detail = (
            f"沿用此前已写的决议，决议人 {result['reclassified_by']}；本次未新增留痕"
        )
    else:
        detail = f"决议人 {result['reclassified_by']}；{audit_note}"
    print(f"attempt {args.attempt_id} 人决议改判 → {result['outcome']}（{detail}）")
    print("  待确认清单：uv run python -m afm pending")
    return 0


def cmd_attempt_resolve(args: argparse.Namespace) -> int:
    """人查平台后的决议：--simulation-id 补登续跑 / --lost 关账。"""
    if bool(args.simulation_id) == bool(args.lost):
        print("必须二选一：--simulation-id <id> 或 --lost", file=sys.stderr)
        return 2
    if args.lost:
        # lost 不触网：凭据被撤销也能关账
        with _open_store() as store:
            result = executor.resolve(store, None, args.attempt_id, lost=True)
    else:
        with _open_store() as store, _make_wq_client() as client:
            result = executor.resolve(
                store, client, args.attempt_id, simulation_id=args.simulation_id
            )
    if result.get("resolved") == "lost":
        print(
            f"attempt {args.attempt_id} 已按丢失关闭：operational_error（预算不返还）"
        )
    else:
        print(f"attempt {args.attempt_id} 补登续跑 → {result.get('outcome', '?')}")
    return 0


def cmd_pending(_args: argparse.Namespace) -> int:
    """待确认清单：关键指标 + Check 结论 + WQ 链接（完成标准④）。"""
    with _open_store() as store:
        rows = store.pending_outcomes()
    if not rows:
        print("待确认清单为空")
        return 0
    print(f"待确认：{len(rows)} 条")
    for row in rows:
        metrics = json.loads(row["metrics"]) if row["metrics"] else {}
        checks = json.loads(row["checks"]) if row["checks"] else []
        failed = [c.get("name", "?") for c in checks if c.get("result") != "PASS"]
        print(
            f"\n  Alpha {row['wq_alpha_id']}（{row['candidate_source']}，"
            f"{row['classified_at']} 落账）"
        )
        print(f"    指标：{json.dumps(metrics, ensure_ascii=False, sort_keys=True)}")
        check_line = "全过" if not failed else f"未过 {failed}"
        print(
            f"    Check：{row['check_status']}（{check_line}）；相关性 "
            f"{row['correlation_status']}；审计 {row['audit_status']}"
        )
        print(f"    人工核对：{render.WQ_UI_ALPHA_URL}{row['wq_alpha_id']}")
        print(
            f"    确认：uv run python -m afm confirm {row['wq_alpha_id']}"
            ' --by <人> --feedback "<明确反馈>"'
        )
    return 0


def cmd_confirm(args: argparse.Namespace) -> int:
    """人工确认：去重计入 + 原子晋升 + 档案渲染 + 契约闸。"""
    if not args.feedback.strip():
        print("--feedback 必须非空白——点链接不算确认", file=sys.stderr)
        return 2
    # 确认是不可逆晋升：控制字符与 PATTERNS 命中词（TODO/待补/凭据形态）都会
    # 被 check.sh 全文闸拒掉，档案永过不了闸又改不了确认——进台账前就拦
    from ..dossier import pattern_guard_violations
    from ..models import has_control_characters

    for label, value in (("--by", args.by), ("--feedback", args.feedback)):
        if has_control_characters(value):
            print(f"{label} 含控制字符（会卡死档案渲染）——拒绝", file=sys.stderr)
            return 2
        hits = pattern_guard_violations(value)
        if hits:
            print(
                f"{label} 命中负例护栏（会卡死档案渲染）：{hits}——拒绝", file=sys.stderr
            )
            return 2
    with _open_store() as store:
        row = store.pending_outcome_by_alpha(args.alpha_id)
        if row is None:
            print(
                f"Alpha {args.alpha_id} 不在待确认清单（可能已确认或不存在）；"
                "看 pending 清单",
                file=sys.stderr,
            )
            return 1
        # 晋升前验原始证据在场且未篡改：缺失证据的认可不能先进成功计数
        # 再在发布时才发现（那时已不可回滚）
        executor._assert_observation_intact(store, row["attempt_id"])
        # 将渲染进档案的存量字段过完整 Cc+PATTERNS 闸（storage._text_gate 同源）：
        # 登记边界拦新账，这里复核存量（老台账的 authorized_by/origin_ref 可能
        # 早于文本闸落库）+ alpha_id（远端 ID 域合法但可能含 TODO 等命中词）
        from ..storage import _text_gate

        try:
            _text_gate(args.alpha_id, "alpha_id")
            _text_gate(row["origin_ref"] or "", "origin_ref")
            _text_gate(row["authorized_by"], "authorized_by")
        except ValueError as exc:
            print(f"确认拒绝（晋升不可逆，档案闸会永久卡死）：{exc}", file=sys.stderr)
            return 1
        confirmation_id = executor.confirmation_identity(
            row["outcome_id"], args.alpha_id, args.by, args.feedback
        )
        store.confirm(
            {
                "confirmation_id": confirmation_id,
                "outcome_id": row["outcome_id"],
                "wq_alpha_id": args.alpha_id,
                "confirmed_by": args.by,
                "feedback": args.feedback,
                "evidence_ref": row["obs_id"],
            }
        )
    print(f"已确认：Alpha {args.alpha_id}（{confirmation_id}）")
    with _open_store() as store:
        return _render_and_gate(store, args.alpha_id, confirmation_id)


def cmd_render(args: argparse.Namespace) -> int:
    """重渲染已确认档案（确认后渲染/闸失败的恢复入口；幂等）。"""
    with _open_store() as store:
        outcome = store.get_outcome_by_alpha(args.alpha_id)
        if outcome is None or outcome["outcome_class"] != "recognized_factor":
            print(
                f"Alpha {args.alpha_id} 不是已确认的认可因子（渲染拒绝）",
                file=sys.stderr,
            )
            return 1
        confirmation = store.get_confirmation(outcome["outcome_id"])
        if confirmation is None:
            print(f"确认记录缺失（库损坏）：{outcome['outcome_id']}", file=sys.stderr)
            return 1
        return _render_and_gate(store, args.alpha_id, confirmation["confirmation_id"])


def _report_already(row: dict, tail: str = "") -> None:
    """幂等在案报告（前置短路与并发 UNIQUE 兜底两处共用一份格式）。"""
    print(
        f"Alpha {row['wq_alpha_id']} 已记 {row['state']}"
        f"（{row['evidenced_at']} 由 {row['submitted_by']}，"
        f"证据：{row['evidence']}）——本次未重复写入（幂等{tail}）"
    )


def cmd_submit(args: argparse.Namespace) -> int:
    """平台 Submit 记账（issue #96 写/落）：人工提交后的下游状态，append-only。

    与 confirm 同款纪律：人给明确反馈（--by/--evidence）、留痕不可变、绑定
    认可因子的确认记录。**不是 simulation POST**（那是 run 的事——attempts 的
    submitted 状态指 simulation，本命令记的是平台 Submit 的人手动作）。
    --verify：拉 fetch_alpha_status 核验，矛盾即拒（分毫不动账），平台原文与
    机器取证时间入账；网络全部在写事务之外（storage 纪律）。
    --state active 落账后重渲染 + 受闸重发布（档案 active 翻 true 的唯一路径）。
    """
    if not args.evidence.strip() or not args.by.strip():
        print("--by / --evidence 必须非空白——点链接不算提交记账", file=sys.stderr)
        return 2
    # 进档案正文的字段先过全闸（判据单源 storage._text_gate——留痕不可变，
    # 落行后再发现卡档案就永久楔死）
    from ..storage import _text_gate, normalize_grant_time, now_rfc3339

    for label, value in (("--by", args.by), ("--evidence", args.evidence)):
        try:
            _text_gate(value, label)
        except ValueError as exc:
            print(f"{exc}（会卡死档案渲染）——拒绝", file=sys.stderr)
            return 2
    # 坏时间戳拦在触网之前（不该为它烧一次平台 GET）；归一结果保留——
    # identity 哈希与落库值同源（store.submit 内那份是直调防线）
    if args.evidenced_at is not None and not args.evidenced_at.strip():
        # 空串显式拒（直调 store.submit 的语义）——`or now` 会把「传了空」
        # 静默当「没传」，两入口语义分叉
        print(
            "--evidenced-at 传了就必须是非空白 RFC3339 时间（缺省=现在）",
            file=sys.stderr,
        )
        return 2
    try:
        evidenced_at = normalize_grant_time(
            args.evidenced_at or now_rfc3339(), "--evidenced-at"
        )
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    with _open_store() as store:
        try:
            _outcome, confirmation = store.recognized_confirmation(args.alpha_id)
        except ValueError as exc:
            print(
                f"{exc}（submit 拒绝）；确认走 afm confirm，"
                "平台 ACTIVE 但账本未认可的另案处理",
                file=sys.stderr,
            )
            return 1
        # 幂等短路前置（网络之前）：同态在案跳过核验与落账，不烧平台 GET；
        # 权威判定在 store.submit（事务内 + UNIQUE 兜底），此处只为省网与提示
        in_case = store.get_submission(args.alpha_id, args.state)
    if in_case is not None:
        _report_already(in_case)
    else:
        platform_evidence = None
        verified_at = None
        if args.verify:
            client = _make_wq_client()
            with client:
                status = client.fetch_alpha_status(args.alpha_id)
            platform_status = status.get("status")
            # 矛盾矩阵（唯一判定处）：submitted 只在「平台确无提交事实」时拒
            # （UNSUBMITTED 且 dateSubmitted null）；active 以平台现言为准拒
            # UNSUBMITTED。未实证档位不拒（值域不锁——误拒代价是人工白跑）。
            contradiction = platform_status == "UNSUBMITTED" and (
                args.state == "active" or status.get("dateSubmitted") is None
            )
            if contradiction:
                print(
                    f"--verify 矛盾：声称 {args.state}，平台 status={platform_status}"
                    f"（dateSubmitted={status.get('dateSubmitted')}）——分毫未动账，"
                    f"人工核对：{render.WQ_UI_ALPHA_URL}{args.alpha_id}",
                    file=sys.stderr,
                )
                return 1
            if platform_status == "ACTIVE" and args.state == "submitted":
                print(
                    "  提示：平台已 ACTIVE，可改记 --state active"
                    "（本次按人证记 submitted）"
                )
            elif platform_status not in ("ACTIVE", "UNSUBMITTED"):
                print(
                    f"  警告：平台 status={platform_status} 为未实证档位，未拒"
                    "（值域不锁）——按人证放行"
                )
            platform_evidence = canonical_json(status)
            verified_at = now_rfc3339()
        submission_id = executor.submission_identity(
            args.alpha_id, args.state, args.by, args.evidence, evidenced_at
        )
        try:
            with _open_store() as store:
                result = store.submit(
                    {
                        "submission_id": submission_id,
                        "confirmation_id": confirmation["confirmation_id"],
                        "wq_alpha_id": args.alpha_id,
                        "state": args.state,
                        "submitted_by": args.by,
                        "evidence": args.evidence,
                        "evidenced_at": evidenced_at,
                        "platform_evidence": platform_evidence,
                        "verified_at": verified_at,
                    }
                )
        except ValueError as exc:
            # 事务内才发现的（绑定/回退/核验列配对）：干净报错，不裸 traceback
            print(exc, file=sys.stderr)
            return 1
        if result.get("already"):
            _report_already(result["already"], "；并发对家刚落同一态")
        else:
            verified_note = (
                f"；平台核验 {status.get('status')}@{verified_at}"
                if platform_evidence
                else ""
            )
            print(
                f"已记账：Alpha {args.alpha_id} → {args.state}（{submission_id}"
                f"{verified_note}）"
            )
    if args.state != "active":
        return 0
    # active（无论新落、在案重入还是渲染/闸失败的恢复）：重渲染 + 受闸重发布
    with _open_store() as store:
        return _render_and_gate(store, args.alpha_id, confirmation["confirmation_id"])
