"""计划命令族：plan / controls（issue #114 拆自 cli.py）。"""

import argparse
import json
import math
import pathlib
import sys
import tempfile

from .. import candidates, executor, paths
from ..identity import plan_id
from ..storage import (
    MSG_GRANT_NOT_REGISTERED,
    MSG_STANDING_ON_PLAN,
    Store,
    now_rfc3339,
)


def cmd_plan(args: argparse.Namespace) -> int:
    """建不可变 plan：候选 + 授权 + settings/门槛快照（内容哈希即身份）。"""
    # 判定装置阳性对照（issue #74）：建 plan 前先证明闸会开火——装置坏了，
    # 后面所有读数都不可信，所以红就**拒绝建 plan**。要跳过须显式写理由，
    # 跳过动作本身留痕（可见，不是静默放行）。
    from .. import controls

    if args.skip_controls is not None and not args.skip_controls.strip():
        # 与 --by/--note、--feedback、authorized_by 同款惯例：要人写的理由不许空白
        print("--skip-controls 必须写明理由（非空白）", file=sys.stderr)
        return 2
    if args.skip_controls and args.prereg:
        # `--skip-controls` 跳过的是**对照**；预注册文档闸是**真检查**，不是对照。
        # 两个一起传是自相矛盾的要求——拒绝，让人自己挑（别静默替他跳过真检查）。
        print(
            "--skip-controls 与 --prereg 不能同时传：前者跳过对照，后者是真的文档检查"
            "（跳过对照不该连它一起绕过）",
            file=sys.stderr,
        )
        return 2
    control_run = None
    try:
        if args.skip_controls:
            control_run = controls.skipped_run(args.skip_controls.strip())
            print(f"⚠️  判定装置对照已跳过（{control_run['skip_reason']}）")
        else:
            control_run = controls.run_all(
                prereg=pathlib.Path(args.prereg) if args.prereg else None
            )
    except (*controls.ENV_ERRORS, SystemExit) as exc:
        # `skipped_run` / `run_all` 都会走 `code_fingerprint` → `repo_root()`（仓外抛
        # SystemExit）——**两条路径都要收**，别只收一条（评审 P1：漏的那条报成 exit 1）
        print(
            f"环境不对：{exc}（判定装置对照阶段——先修环境再建 plan）",
            file=sys.stderr,
        )
        return 2
    if not args.skip_controls and control_run["verdict"] == "red":
        # 报红也要留痕（这是最想看的那一份）——所以这一条在**建 plan 之前**写
        print(controls.render(control_run), file=sys.stderr)
        try:
            trace_path = controls.write_trace(control_run)
        except (OSError, ValueError) as exc:
            # ⚠️ `ValueError` 是**本轮新增的失败类**（发布后判据不过 = loud fail）：
            # 只捕 `OSError` 会让它落到 `main()` 的兜底 ⇒ 退出码从约定的 **2** 变成 1，
            # 且下面那些「按红来自哪里分岔」的指引被整段吞掉（第 3 轮 concurrency P2）。
            print(f"留痕写不了：{exc}", file=sys.stderr)
            return 2
        # 修法提示要**按红来自哪里分岔**：来自真文档时报「传 --skip-controls」是
        # 死路——两者同时传已经被上面那条互斥闸拒了（评审 P2）
        check = control_run.get("prereg_check")
        if check is not None and not check["ok"]:
            hint = f"先修预注册文档：{check['path']}"
        else:
            hint = "确需跳过请显式传 --skip-controls <理由>"
        print(
            f"拒绝建 plan：判定装置对照报红（留痕 {trace_path}）——{hint}",
            file=sys.stderr,
        )
        return 1
    # candidate_id 形态 = CAND-v1- 前缀 + 64hex（防 --candidate ../x 之类路径注入）；
    # 长度含前缀 73 字符，别套远端 ID 的 64 上限
    import re as _re

    if not _re.fullmatch(r"CAND-v1-[0-9a-f]{64}", args.candidate):
        print(f"candidate_id 形态不符：{args.candidate}", file=sys.stderr)
        return 2
    root = paths.run_root()
    cand_file = paths.candidates_dir(root) / f"{args.candidate}.yaml"
    if not cand_file.exists():
        print(
            f"候选文件不存在：{cand_file}（先跑 replay-select 或 candidate register）",
            file=sys.stderr,
        )
        return 2
    cand = candidates.load_candidate(cand_file)

    with Store(paths.ledger_path()) as store:
        store.init_schema()  # 写入口过版本闸
        grant_row = store.get_grant(args.grant)
        if grant_row is None:
            print(MSG_GRANT_NOT_REGISTERED.format(gid=args.grant), file=sys.stderr)
            return 2
        if grant_row["kind"] == "standing":
            print(
                MSG_STANDING_ON_PLAN.format(gid=args.grant),
                file=sys.stderr,
            )
            return 1
        remaining = store.grant_remaining(args.grant)
        if remaining is not None and remaining <= 0:
            print(f"授权已耗尽：{args.grant}（剩余 0）", file=sys.stderr)
            return 1
        # 时窗闸（展示性预检提前给人可读报错；真正的门在 start_submission 同事务）
        now = now_rfc3339()
        if grant_row["not_before"] and grant_row["not_before"] > now:
            print(
                f"授权未生效（not_before={grant_row['not_before']}）", file=sys.stderr
            )
            return 1
        if grant_row["not_after"] and grant_row["not_after"] < now:
            print(f"授权已过期（not_after={grant_row['not_after']}）", file=sys.stderr)
            return 1
        # scope 一致性：候选 sim_settings 与授权 scope 逐项比（candidates 层已强制
        # 三键存在且 delay 严格 int——缺键/类型错在载入时拒，不在这里吃默认值）
        for key, granted in (
            ("region", grant_row["scope_region"]),
            ("universe", grant_row["scope_universe"]),
            ("delay", grant_row["scope_delay"]),
        ):
            actual = cand["sim_settings"].get(key)
            if actual != granted:
                print(
                    f"候选 settings 与授权 scope 不符：{key} 候选={actual!r} 授权={granted!r}"
                    f"（授权语义限定模拟范围）",
                    file=sys.stderr,
                )
                return 1
        # 核对已登记的候选文件身份：source/origin_ref 不参与 candidate_id，
        # 手改文件（如 replay 洗成 generated）后 ID 不变但台账出处已错——同一次
        # 文件读取算哈希并比对登记值
        registered = store.get_candidate(cand["candidate_id"])
        if registered is None:
            print(
                f"候选未登记：{cand['candidate_id']}"
                "（先跑 replay-select 或 candidate register）",
                file=sys.stderr,
            )
            return 2
        file_sha256 = candidates.candidate_file_sha256(cand_file)
        if (
            registered["file_sha256"] != file_sha256
            or registered["source"] != cand["source"]
            or registered["origin_ref"] != cand["origin_ref"]
        ):
            print(
                f"候选文件与登记身份不符：{cand_file}（file_sha256/source/origin_ref "
                "与台账登记值不一致——文件被改过，"
                "重跑登记命令：replay-select / candidate register）",
                file=sys.stderr,
            )
            return 1
        # 人定门槛（数值人手定，不从旧系统继承）：JSON 文件读入快照进 plan——
        # 不同门槛 = 不同 plan；PR3 分类器按 plan.gates 比对
        gates_path = pathlib.Path(args.gates)
        if not gates_path.exists():
            print(f"门槛文件不存在：{gates_path}", file=sys.stderr)
            return 2

        def _no_dupes(pairs):
            # 人审值必须等于生效值：JSON 重复键 last-wins 与 YAML 层同罪
            seen = {}
            for k, v in pairs:
                if k in seen:
                    raise ValueError(f"门槛含重复键 {k!r}（人审值与生效值会分裂）")
                seen[k] = v
            return seen

        def _reject_non_finite(value):
            if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
                raise ValueError(
                    f"门槛含非有限数值 {value}（1e999 溢出绕过 parse_constant）"
                )
            return value

        try:
            gates = json.loads(
                gates_path.read_text(),
                parse_constant=lambda c: (_ for _ in ()).throw(
                    ValueError(f"门槛含非法常量 {c}（NaN/Infinity 会让门槛永不满足）")
                ),
                object_pairs_hook=_no_dupes,
            )

            def _walk_finite(node):
                if isinstance(node, dict):
                    for v in node.values():
                        _walk_finite(v)
                elif isinstance(node, list):
                    for v in node:
                        _walk_finite(v)
                elif isinstance(node, float):
                    _reject_non_finite(node)

            _walk_finite(gates)
        except (json.JSONDecodeError, ValueError) as exc:
            print(f"门槛文件不是合法 JSON：{gates_path}：{exc}", file=sys.stderr)
            return 2
        if not isinstance(gates, dict) or not gates:
            print(
                f"门槛必须是非空 JSON 对象（人定的验收门槛）：{gates_path}",
                file=sys.stderr,
            )
            return 2
        # 形态前置校验（与分类器同一函数）：烧完预算才发现门槛读不了，
        # attempt 会永久卡在 completed 无 outcome——在建 plan 时就拦
        gate_errors = executor.validate_gates(gates)
        if gate_errors:
            print(f"门槛形态不合法（{gates_path}）：", file=sys.stderr)
            for err in gate_errors:
                print(f"  - {err}", file=sys.stderr)
            return 2
        # plan_id 哈希归一化 settings，落库也存归一化后的一份——身份与执行内容一致
        from ..identity import normalize_settings as _norm

        norm_settings = _norm(cand["sim_settings"])
        if (
            "instrument_type" in cand["sim_settings"]
            and "instrumentType" in cand["sim_settings"]
        ):
            print(
                "候选 settings 同时含 instrument_type 与 instrumentType（同义两键）——"
                "回放导出会归一，手工文件请只留驼峰形态",
                file=sys.stderr,
            )
            return 2
        pid = plan_id(cand["candidate_id"], args.grant, norm_settings, gates)
        created = store.create_plan(
            {
                "plan_id": pid,
                "grant_id": args.grant,
                "candidate_id": cand["candidate_id"],
                "sim_settings": json.dumps(
                    norm_settings, sort_keys=True, allow_nan=False
                ),
                "gates": json.dumps(gates, sort_keys=True, allow_nan=False),
            }
        )
    if created:
        print(f"plan 已创建：{pid}")
        print(
            f"  候选 {cand['candidate_id']} + 授权 {args.grant}（剩余额度 {remaining}）"
        )
    else:
        print(f"plan 已存在（同内容幂等）：{pid}")
    # 留痕**一次写成**（含 plan_id）——不再有「先写 null 再回填」那道重写窗口：
    # 对照跑过、plan 却没建成的那十几条提前返回不留痕，因为留痕的**关联对象就是 plan**，
    # 没有 plan 就没有可关联的对照记录（跳过路径同理，见上）。
    try:
        trace_path = controls.write_trace(control_run, plan_id=pid)
    except (
        OSError,
        ValueError,
    ) as exc:  # ValueError：发布后判据不过（本轮新增的失败类）
        # plan 已建成，但审计缺一块 ⇒ 2（环境不对），**且这条是可自愈的**：
        # 同一条命令重跑会走「plan 已存在（幂等）」分支并把留痕补上。
        print(
            f"留痕写不进去：{exc}——plan 已建成但这次没有审计留痕；"
            "同一条命令重跑即可补上（建 plan 是幂等的）",
            file=sys.stderr,
        )
        return 2
    print(f"  判定装置对照：{control_run['verdict']}（留痕 {trace_path}）")
    if not args.skip_controls and args.prereg is None:
        # 绿路径也要把「真文档没跑」说出来——否则「一切都好」是**读小了**的印象
        print(
            "  提示：未传 --prereg，真预注册文档没跑（`afm controls --prereg <doc>` 单跑）"
        )
    return 0


def cmd_controls(args: argparse.Namespace) -> int:
    """判定装置阳性对照：喂已知输入，证明闸不是恒过也不是恒不过（issue #74）。

    退出码：0 全绿 / 1 有装置对照不通过（或真文档不过闸）/ **2 环境不对**。
    2 必须真的产得出来，否则调用方按它分支就是静默错——两个落点：
    预注册文档读不了（权限/目录/非 UTF-8）、当前目录不是本仓。
    """
    from .. import controls

    if args.selftest and args.prereg:
        # 同时传会让真文档被静默跳过（selftest 分支直接 return）——拒绝，别让人以为查了
        print(
            "--selftest 与 --prereg 不能同时传：前者跑合成 fixture，后者过真文档",
            file=sys.stderr,
        )
        return 2
    if args.selftest:
        try:
            with tempfile.TemporaryDirectory() as tmp:
                ok, failures = controls.run_selftest(pathlib.Path(tmp))
        except (*controls.ENV_ERRORS, SystemExit) as exc:
            # 自检不读运行态，但**仍要 `repo_root()`**（`code_fingerprint` 算 src/afm/*.py）
            print(f"环境不对：{exc}（自检要算代码指纹，得在本仓内跑）", file=sys.stderr)
            return 2
        if ok:
            print("框架自检全过：恒过 / 恒不过 / 常数三种坏形态都报红，正常装置报绿")
            return 0
        print("框架自检不过——对照框架自己坏了：", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1

    prereg = pathlib.Path(args.prereg) if args.prereg else None
    try:
        run = controls.run_all(prereg=prereg)
    except controls.ENV_ERRORS as exc:
        print(f"环境不对：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    except SystemExit as exc:  # paths.repo_root()：当前目录不是本仓
        print(f"环境不对：{exc}", file=sys.stderr)
        return 2
    print(controls.render(run))
    try:
        trace = controls.write_trace(run)
    except (
        OSError,
        ValueError,
    ) as exc:  # ValueError：发布后判据不过（本轮新增的失败类）
        print(f"留痕写不了：{exc}", file=sys.stderr)
        return 2
    print(f"留痕：{trace}")
    return 0 if run["verdict"] == "green" else 1
