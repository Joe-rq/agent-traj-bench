"""命令行门面：uv run python -m afm <command>（issue #114 起为子包）。

PR1：init / ledger。PR2：replay-select / grant / plan。
PR3：run（含 --resume）/ attempt resolve / pending / confirm。
命令实现按命令族分住 cmd_*.py、共享辅助在 _shared.py；本文件只留 parser 组装
与入口收口，并 re-export 对外面（tests/conftest 与 __main__ 的 import 面）。
"""

import argparse
import sys

from .. import projection
from ..models import OutcomeClass
from .cmd_candidate import cmd_candidate_register
from .cmd_design import (
    cmd_design_fields,
    cmd_design_ledger,
    cmd_design_next,
    cmd_design_project,
)
from .cmd_grants import (
    cmd_grant,
    cmd_grant_daily,
    cmd_init,
    cmd_ledger,
    cmd_replay_select,
)
from .cmd_plan import cmd_controls, cmd_plan
from .cmd_pool import cmd_pool
from .cmd_run import (
    cmd_attempt_reclassify,
    cmd_attempt_resolve,
    cmd_confirm,
    cmd_pending,
    cmd_render,
    cmd_run,
    cmd_submit,
)
from .cmd_triage import cmd_triage


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="afm", description="自主因子挖掘系统 — WQ V1 最小真实挖掘闭环"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="建运行目录 state/run/ 与台账")
    p_init.set_defaults(func=cmd_init)

    p_ledger = sub.add_parser("ledger", help="台账摘要：四类计数、预算消耗、无价值率")
    p_ledger.set_defaults(func=cmd_ledger)

    p_replay = sub.add_parser(
        "replay-select", help="从参考原台账导出 replay 候选（只读打开，表达式不入库）"
    )
    p_replay.add_argument("--db", required=True, help="参考原台账路径（wq_lab.sqlite）")
    p_replay.add_argument(
        "--result-id", required=True, help="simulation_results.result_id"
    )
    p_replay.set_defaults(func=cmd_replay_select)

    p_candidate = sub.add_parser(
        "candidate", help="候选登记（issue #176）：设计好的私有表达式 → generated 候选"
    )
    candidate_sub = p_candidate.add_subparsers(dest="candidate_command", required=True)
    p_cand_reg = candidate_sub.add_parser(
        "register",
        help="登记私有表达式为 generated 候选（字段核验 → 重复核验 → 身份落账）",
    )
    p_cand_reg.add_argument(
        "--expr-file",
        required=True,
        help="表达式文件路径（**只从文件读**：命令行参数会进 shell 历史与 ps 输出）",
    )
    p_cand_reg.add_argument(
        "--settings-file",
        help="sim settings 覆盖（JSON 对象；缺省用 V1 常设值，见 cmd_candidate 常量）",
    )
    p_cand_reg.add_argument(
        "--origin-ref",
        required=True,
        help="来源坐标：指向机制卡与设计摘要（渲染进认可档案，必填非空）",
    )
    p_cand_reg.add_argument(
        "--dry-run", action="store_true", help="只跑核验与身份计算，不落盘不登记"
    )
    p_cand_reg.set_defaults(func=cmd_candidate_register)

    p_grant = sub.add_parser(
        "grant",
        help="登记授权（数值人手填，确认短语 = AUTHORIZE + 去前缀哈希段前 12 位）",
    )
    p_grant.add_argument("file", help="授权 YAML 路径")
    p_grant.add_argument(
        "--confirm",
        required=True,
        help='确认短语："AUTHORIZE " + grant_id 去掉 GRANT-v1- 后的前 12 位哈希段',
    )
    p_grant.set_defaults(func=cmd_grant)

    p_grant_daily = sub.add_parser(
        "grant-daily",
        help="从常设授权幂等派生当日 grant 行（日预算闸，UTC 日界，无确认短语）",
    )
    p_grant_daily.add_argument(
        "--standing", required=True, help="常设授权 grant_id（kind=standing）"
    )
    p_grant_daily.set_defaults(func=cmd_grant_daily)

    p_plan = sub.add_parser("plan", help="建不可变 plan（候选+授权+设置+门槛快照）")
    p_plan.add_argument("--candidate", required=True, help="candidate_id")
    p_plan.add_argument("--grant", required=True, help="grant_id")
    p_plan.add_argument(
        "--gates",
        required=True,
        help="人定验收门槛 JSON 文件路径（版本化快照进 plan，缺失拒建）",
    )
    p_plan.add_argument(
        "--skip-controls",
        metavar="理由",
        help="跳过判定装置阳性对照（issue #74）——必须写明理由，跳过动作会留痕",
    )
    p_plan.add_argument(
        "--prereg",
        help="预注册文档路径：额外过一遍判读表失效档闸（issue #74；不传则只跑装置对照）",
    )
    p_plan.set_defaults(func=cmd_plan)

    p_controls = sub.add_parser(
        "controls", help="判定装置阳性对照：证明闸会开火（issue #74）"
    )
    p_controls.add_argument(
        "--prereg",
        help="预注册文档路径：额外过一遍判读表失效档闸（真检查，不是对照）",
    )
    p_controls.add_argument(
        "--selftest", action="store_true", help="框架自己的阳性对照（合成 fixture）"
    )
    p_controls.set_defaults(func=cmd_controls)

    p_run = sub.add_parser(
        "run", help="执行 plan：建 attempt → 预算预占 → POST 一次 → 轮询 → 落账"
    )
    p_run.add_argument("plan_id", nargs="?", help="要执行的 plan（--resume 时不带）")
    p_run.add_argument(
        "--again", action="store_true", help="plan 已有成功 attempt 时强制再跑一次"
    )
    p_run.add_argument(
        "--resume", action="store_true", help="续查在途 attempt（只 GET 不 POST）"
    )
    p_run.set_defaults(func=cmd_run)

    p_resolve = sub.add_parser(
        "attempt", help="attempt 子命令（resolve：ambiguous 人工决议）"
    )
    resolve_sub = p_resolve.add_subparsers(dest="attempt_command", required=True)
    p_attempt_reclassify = resolve_sub.add_parser(
        "reclassify",
        help="人决议改判：--to pending（operational_error→pending，现场重拉 check）"
        "或 --to effective_negative（no_value→有效负证据，不重拉不触网）；"
        "两方向都需 --by/--note 留痕",
    )
    p_attempt_reclassify.add_argument("attempt_id", help="要改判的 attempt id")
    p_attempt_reclassify.add_argument(
        "--to",
        choices=[OutcomeClass.PENDING, OutcomeClass.EFFECTIVE_NEGATIVE],
        default=OutcomeClass.PENDING,
        help="改判目标（默认 pending，SELF_CORR 仍 PENDING 时快速拒、等出结论重跑；"
        "effective_negative = no_value 补判有效负证据，不重拉不触网）",
    )
    p_attempt_reclassify.add_argument(
        "--by", required=True, help="决议人（维护者署名）"
    )
    p_attempt_reclassify.add_argument(
        "--note", required=True, help="核实结论（决议留痕，进 incidents）"
    )
    p_attempt_reclassify.set_defaults(func=cmd_attempt_reclassify)
    p_attempt_resolve = resolve_sub.add_parser(
        "resolve", help="人查平台后决议：--simulation-id 补登续跑 / --lost 关账"
    )
    p_attempt_resolve.add_argument("attempt_id", help="ambiguous 的 attempt id")
    p_attempt_resolve.add_argument(
        "--simulation-id", help="平台上查到的 simulation id（补登续跑）"
    )
    p_attempt_resolve.add_argument(
        "--lost", action="store_true", help="判定副作用丢失（关账，预算不返还）"
    )
    p_attempt_resolve.set_defaults(func=cmd_attempt_resolve)

    p_pending = sub.add_parser("pending", help="待确认清单（指标+Check+WQ 链接）")
    p_pending.set_defaults(func=cmd_pending)

    p_confirm = sub.add_parser(
        "confirm", help="人工确认：去重计入 + 晋升 recognized + 渲染档案"
    )
    p_confirm.add_argument("alpha_id", help="待确认的 WQ Alpha ID")
    p_confirm.add_argument("--by", required=True, help="确认人")
    p_confirm.add_argument(
        "--feedback", required=True, help="明确反馈（点链接不算确认）"
    )
    p_confirm.set_defaults(func=cmd_confirm)

    p_submit = sub.add_parser(
        "submit",
        help="平台 Submit 记账（人工提交后记下游状态；不是 simulation POST）",
    )
    p_submit.add_argument("alpha_id", help="已确认认可因子的 WQ Alpha ID")
    p_submit.add_argument("--by", required=True, help="记账人（维护者署名）")
    p_submit.add_argument(
        "--evidence", required=True, help="平台回执/所见（明确证据，点链接不算）"
    )
    p_submit.add_argument(
        "--state",
        choices=["submitted", "active"],
        default="submitted",
        help="submitted=已提交等 check（默认）；active=平台已判 ACTIVE（档案翻 active）",
    )
    p_submit.add_argument(
        "--evidenced-at",
        help="人证取证时间（RFC3339 带时区；缺省记现在；回填历史用）",
    )
    p_submit.add_argument(
        "--verify",
        action="store_true",
        help="拉平台状态核验（fetch_alpha_status）：矛盾即拒，原文与取证时间入账",
    )
    p_submit.set_defaults(func=cmd_submit)

    p_pool = sub.add_parser(
        "pool",
        help="平台在池核对：拉全部已落账 alpha 的状态，落核对层并报差集（只读 GET，零预算）",
    )
    p_pool.set_defaults(func=cmd_pool)

    p_render = sub.add_parser(
        "render", help="重渲染已确认档案（确认后渲染失败的恢复入口；幂等）"
    )
    p_render.add_argument("alpha_id", help="已确认的 WQ Alpha ID")
    p_render.set_defaults(func=cmd_render)

    p_design = sub.add_parser(
        "design", help="设计空间工具组（issue #14）：账本构建 / 推演模型"
    )
    design_sub = p_design.add_subparsers(dest="design_command", required=True)
    p_ds_ledger = design_sub.add_parser(
        "ledger", help="构建设计空间账本 md（本仓台账 + 旧仓只读快照）"
    )
    p_ds_ledger.add_argument(
        "--legacy-db", help="旧仓 wq_lab.sqlite 路径（缺省跳过旧仓段）"
    )
    p_ds_ledger.add_argument(
        "--out",
        help="输出 md 路径（缺省打 stdout；研究结论级档案走 docs/research/ 编号）",
    )
    p_ds_ledger.set_defaults(func=cmd_design_ledger)
    p_ds_project = design_sub.add_parser(
        "project", help="推演模型：混合稀释公式 / 窗口-相关曲线（输出永远是预估）"
    )
    project_modes = p_ds_project.add_mutually_exclusive_group(required=True)
    project_modes.add_argument(
        "--mix", type=float, metavar="W_MAIN", help="混合稀释：主体组件权重（0-1）"
    )
    project_modes.add_argument(
        "--window", type=int, help="窗口-相关曲线：目标窗口（天）"
    )
    p_ds_project.add_argument(
        "--rho-ac",
        type=float,
        help="主体组件与参照池的实测相关（--mix 必伴；如 G11 的 0.7512）",
    )
    p_ds_project.add_argument(
        "--rho-ab",
        type=float,
        default=projection.RHO_AB_DEFAULT,
        help="组件间相关（缺省 = projection.RHO_AB_DEFAULT，hypothesis-006 先验）",
    )
    p_ds_project.add_argument(
        "--rho-bc",
        type=float,
        default=projection.RHO_BC_DEFAULT,
        help="正交源与参照池相关（缺省 = projection.RHO_BC_DEFAULT，hypothesis-006 先验）",
    )
    p_ds_project.set_defaults(func=cmd_design_project)
    p_ds_next = design_sub.add_parser(
        "next",
        help="排序建议：信息增益×过线概率 → top-N 候选 + 假设草案（预估，不冒充实测）",
    )
    p_ds_next.add_argument(
        "--top", type=int, default=3, help="输出候选数（缺省 3；issue 措辞 top-3）"
    )
    p_ds_next.add_argument(
        "--legacy-db",
        help="旧仓 wq_lab.sqlite 路径（强源判定依赖历史实测，建议显式传入）",
    )
    p_ds_next.add_argument(
        "--out",
        help="输出 md 路径（缺省 stdout；草案含私有表达式原文，勿写入入库路径，"
        "落 gitignored 区如 state/run/）",
    )
    p_ds_next.set_defaults(func=cmd_design_next)
    p_ds_fields = design_sub.add_parser(
        "fields",
        help="datafields 缓存（issue #32）：--refresh 只读拉取（零额度）；缺省显示统计",
    )
    p_ds_fields.add_argument(
        "--refresh",
        action="store_true",
        help="真实拉取全量字段并覆写缓存（429 退避内置；只读零额度）",
    )
    p_ds_fields.set_defaults(func=cmd_design_fields)

    p_triage = sub.add_parser(
        "triage", help="假设筛选（issue #73）：机器层证据 / 排序可用性自查 / 产物校验"
    )
    triage_sub = p_triage.add_subparsers(dest="triage_command", required=True)

    p_tr_ev = triage_sub.add_parser(
        "evidence", help="机器层证据：逐卡字段证据 + 账本近邻锚 + 合成坏卡（阳性对照）"
    )
    p_tr_ev.add_argument(
        "--cards", nargs="*", default=[], help="卡文件（缺省扫 state/hypotheses/*.md）"
    )
    p_tr_ev.add_argument(
        "--out", help="输出 JSON（缺省 state/triage/<时间戳>/evidence.json）"
    )
    p_tr_ev.add_argument(
        "--no-ledger", action="store_true", help="不读账本（近邻锚留空）"
    )
    p_tr_ev.add_argument("--legacy-db", help="旧仓台账（禁区标注来源，只读）")
    p_tr_ev.set_defaults(func=cmd_triage)

    p_tr_sort = triage_sub.add_parser(
        "sort-usability",
        help="验收 2：统计排序里「同分项靠 tie-breaker 决定顺序」的比例（两处都查）",
    )
    p_tr_sort.add_argument("--out", help="输出 JSON（缺省打屏）")
    p_tr_sort.add_argument(
        "--top", type=int, default=3, help="入围边界（报「第 N/N+1 名是否同分」）"
    )
    p_tr_sort.add_argument(
        "--with-external",
        action="store_true",
        help="注入 datafields 外部池（两档必须都跑——这是决定性变量）",
    )
    p_tr_sort.add_argument("--legacy-db", help="旧仓台账（只读）")
    p_tr_sort.set_defaults(func=cmd_triage)

    p_tr_fin = triage_sub.add_parser(
        "finalize",
        help="校验判据层产物（scores.json）→ 写 manifest + 渲染 shortlist.md",
    )
    p_tr_fin.add_argument("--scores", required=True, help="判据层打分产物 JSON")
    p_tr_fin.add_argument("--evidence", help="机器层证据 JSON（校验「只标不删」）")
    p_tr_fin.add_argument("--rubric", help="冻结的 rubric 文件（含占位符即拒跑）")
    p_tr_fin.add_argument("--out-dir", help="产物目录（缺省 state/triage/<时间戳>/）")
    p_tr_fin.add_argument("--top", type=int, default=3, help="入围上限")
    p_tr_fin.set_defaults(func=cmd_triage)

    p_tr_init = triage_sub.add_parser(
        "init-rubric", help="把 rubric 模板拷进项目（已存在即拒覆盖）"
    )
    p_tr_init.add_argument("path", help="拷贝目标路径")
    p_tr_init.set_defaults(func=cmd_triage)

    p_tr_self = triage_sub.add_parser(
        "selftest", help="框架自检：判据器两向都要有反应（合成 fixture，不读运行态）"
    )
    p_tr_self.set_defaults(func=cmd_triage)

    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    import sqlite3

    from ..wq_client import WQError

    try:
        code = args.func(args)
    except (ValueError, OSError, WQError) as exc:
        # 领域错误（身份不符/文件不合法/白名单拒绝/WQ 交互）给一句话 stderr
        # + exit 1，不砸 traceback——错误消息自身不得含私有数据
        # （见 candidates.load_candidate / wq_client 异常文本纪律）
        print(f"错误：{exc}", file=sys.stderr)
        sys.exit(1)
    except sqlite3.IntegrityError as exc:
        # 并发唯一冲突（两个 confirm/分类进程都过了先查、后到者撞 UNIQUE）：
        # 一句话 + exit 1，不砸 traceback
        print(f"并发冲突（唯一约束）：{exc}", file=sys.stderr)
        sys.exit(1)
    except sqlite3.OperationalError as exc:
        # 仅锁争用给「可重试」指引（双谱系轮 2 A-P3：坏库/缺表/迁移失败也是
        # OperationalError，笼统报「台账忙」会掩盖真实诊断）
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            print(f"台账忙（另一进程在写，稍后重跑）：{exc}", file=sys.stderr)
        else:
            print(f"错误：{exc}", file=sys.stderr)
        sys.exit(1)
    sys.exit(code)
