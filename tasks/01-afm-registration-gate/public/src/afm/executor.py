"""执行器：唯一 WQ 写入口——run / resume / resolve / 分类落账。

组合契约（storage 模块头写明，这里执行）：create_attempt（commit）→
start_submission（commit：预算门+消耗预占）→ POST 一次（库外）→
成功 set(SUBMITTED, location) / 不确定 set(AMBIGUOUS)（停下问人）。
事务内禁止网络 IO：POST 关进写事务会让写锁被网络时延持有，且崩溃回滚掉
submitting 痕迹后恢复路径会误以为未发而重发 = 双花。
关账与落账同事务（fail_with_outcome）：拆开会在中间留下 failed-without-outcome
孤儿，resume 的孤儿扫描是兜底不是主路径。

分类决策表（规格 docs/plan/001 状态机节的代码形态）：
  观测→Check→相关性→门槛（plan.gates vs 指标）全过 → pending
  SELF_CORRELATION FAIL            → effective_negative（封死重复提交路径——
                                      同 plan 重跑被拒，绕过它须换新 plan）
  其他不过（check 其他项 FAIL / 门槛不满足）        → no_value
  运行故障（认证/限流/解析/持久化/ambiguous 决议 lost/SimulationError/契约漂移）→
                                    operational_error（不进研究分母）
evidence_origin 红线：拿得到平台原文的（SimulationError/Check 响应）= wq_brain；
本地状态推断的（lost 决议/预算门拒）= local_executor——两者都不是 pending/recognized。
audit_status 列语义 = 我方审计轨迹完整（DDL CHECK 恒 passed，判定卡矩阵同规则）；
门槛比对不落三门列，只决定分类走向。
"""

import contextlib
import hashlib
import json
import math
import os
import pathlib
import re
from typing import Any

from . import candidates, paths, safeio
from . import identity as _identity
from .dossier import pattern_guard_violations
from .identity import (
    canonical_json,
    content_hash,
    observation_id,
    strict_json_loads,
)

# 提交身份住 identity 层（storage 复核身份需要无环依赖——executor import storage，
# 身份函数放这里会造环）；此处赋值 re-export，调用方（cmd_run/tests）import 面不变
submission_identity = _identity.submission_identity
from .models import (
    DECISION_EFFECT_AWAIT_PLATFORM_CONFIRMATION,
    DECISION_EFFECT_BLOCK_RESUBMISSION,
    HUMAN_RECLASSIFY_EVENT,
    SELF_CORRELATION_CHECK,
    AttemptStatus,
    GateStatus,
    OutcomeClass,
    ResearchDenominator,
    SimulationStatus,
    has_control_characters,
    require_human_decision,
    self_corr_item,
    self_corr_pending,
    simulation_id_of,
    valid_remote_id,
)
from .storage import Store, now_rfc3339
from .wq_client import (
    ALLOWED_IS_METRICS,
    CHECK_FETCH_TIMEOUT,
    CheckNotReadyError,
    NoLocation,
    RateLimited,
    ResponseContractError,
    SimulationError,
    WQClient,
    WQError,
)

CLASSIFIER_VERSION = "afm-classify-v2"  # v2（issue #26）：sc PENDING 分流


def _check_not_ready_evidence(shape: str) -> str:
    """check 未就绪的运行证据串——对台账/运维的外部契约，逐字稳定。
    classify 等满异常路径与 sc-pending 排队落账共用单源（sibling P2：
    类名与前缀不再一处动态一处硬编码）。"""
    return f"check_fetch_failed:CheckNotReadyError:{shape}"


# check 条目数上限：异常网关吐超大数组会在投影/序列化/落库各环节放大内存
_MAX_CHECK_ITEMS = 1000


class MetricsContractError(WQError):
    """alpha 指标契约漂移（非有限/非数值）——不是瞬时故障，原子关账为运行故障。"""


# effective_negative 的可执行决策效果（check.sh 只要求非占位具体值）
EFFECTIVE_NEGATIVE_DECISION = DECISION_EFFECT_BLOCK_RESUBMISSION

# 在途状态全集（run 防重跑用）：created 也在内——它没预占没 POST，看似无害，
# 但若不算在途，并发进程会对同一 plan 各开一个 attempt 各发一次 POST
_INFLIGHT = ("created", "submitting", "submitted", "ambiguous")


def attempt_identity(plan_id: str, attempt_no: int) -> str:
    """attempt 身份 = plan + 序号（内容寻址）：同一 plan 第 N 次尝试永远同 ID，
    并发进程撞 PK 即「别人刚创建了它」——重试即复用，不会双开。"""
    return "ATT-v1-" + content_hash({"plan_id": plan_id, "attempt_no": attempt_no})


def idempotency_key(plan_id: str, attempt_no: int) -> str:
    return f"{plan_id}#{attempt_no}"


def outcome_identity(attempt_id: str, outcome_class: str) -> str:
    return "OUT-v1-" + content_hash(
        {"attempt_id": attempt_id, "outcome_class": outcome_class}
    )


def confirmation_identity(
    outcome_id: str, alpha_id: str, confirmed_by: str, feedback: str
) -> str:
    """确认身份 = 确认内容哈希：同内容重放同 ID，UNIQUE 挡重复。"""
    return "CONF-v1-" + content_hash(
        {
            "outcome_id": outcome_id,
            "wq_alpha_id": alpha_id,
            "confirmed_by": confirmed_by,
            "feedback": feedback,
        }
    )


def build_target(plan_row: dict[str, Any], expression: str) -> dict[str, Any]:
    """POST body（参考原 build_simulation_target 同形态）。settings 用 plan 落库的
    归一化快照——执行内容与 plan 身份一致，不重新归一引入漂移。"""
    return {
        "type": "REGULAR",
        "settings": json.loads(plan_row["sim_settings"]),
        "regular": expression,
    }


def _load_expression(root: pathlib.Path, store: Store, plan_row: dict[str, Any]) -> str:
    """从候选 YAML 读表达式，并核对登记身份（plan 建立后文件被改过就拒）。"""
    cand_file = paths.candidates_dir(root) / f"{plan_row['candidate_id']}.yaml"
    # 不做存在性预检：`load_candidate` 自己就 loud fail——不存在 / symlink / 坏 YAML 都由它
    # 抛 `ValueError`（**消息各不相同**，同一的是「类型 + 出口」）。预检是**同一判据的第二份
    # 拷贝**，还让 happy path 把文件读两遍（第 5 轮 B 谱系 P2）。
    doc = candidates.load_candidate(cand_file)
    if doc["candidate_id"] != plan_row["candidate_id"]:
        raise ValueError(
            f"候选文件身份与 plan 不符：文件 {doc['candidate_id']}，plan 挂 "
            f"{plan_row['candidate_id']}——重跑登记命令（replay-select / candidate register）"
        )
    registered = store.get_candidate(plan_row["candidate_id"])
    if registered is None or registered[
        "file_sha256"
    ] != candidates.candidate_file_sha256(cand_file):
        raise ValueError(
            f"候选文件与台账登记哈希不符：{cand_file}"
            "（文件被改过，重跑登记命令：replay-select / candidate register）"
        )
    return doc["expression"]


# ---- 门槛形态校验（plan 创建与分类器共享，不许两处各判各的） ----


def validate_gates(gates: dict[str, Any]) -> list[str]:
    """门槛形态：{"min_<指标>": 数值, "max_<指标>": 数值}，指标限 is 白名单。

    返回违规列表（空=通过）。plan 创建时先验（烧完预算才发现门槛读不了，
    attempt 永久卡在 completed 无 outcome）；分类时同函数再验（plan 与分类器
    之间的契约漂移落 operational_error）。
    """
    errors: list[str] = []
    if not isinstance(gates, dict) or not gates:
        return ["门槛必须是非空对象"]
    for key, value in gates.items():
        m = re.fullmatch(r"(min|max)_([a-z_]+)", str(key))
        if not m:
            errors.append(f"门槛键 {key!r} 不符合 min_<指标>/max_<指标> 形态")
            continue
        metric = m.group(2)
        if metric not in ALLOWED_IS_METRICS:
            errors.append(
                f"门槛指标 {metric!r} 不在 is 白名单 {sorted(ALLOWED_IS_METRICS)}"
            )
            continue
        if not _is_finite_number(value):
            errors.append(f"门槛 {key} 必须是有限数值：{value!r}")
    return errors


def _gates_satisfied(gates: dict[str, Any], metrics: dict[str, Any]) -> bool:
    for key, bound in gates.items():
        m = re.fullmatch(r"(min|max)_([a-z_]+)", str(key))
        if not m:  # validate_gates 已在 plan 层拦过；防御
            raise ValueError(f"门槛键形态非法：{key!r}")
        direction, metric = m.groups()
        actual = metrics.get(metric)
        if not _is_finite_number(actual):
            return False  # 平台没给该指标/非数值 = 门槛无从满足（保守判不过）
        if direction == "min" and not actual >= bound:
            return False
        if direction == "max" and not actual <= bound:
            return False
    return True


@contextlib.contextmanager
def _single_instance(root: pathlib.Path):
    """run/resume/resolve/reclassify 的进程级互斥（flock 非阻塞）。

    并发 resume 会把另一进程仍在执行的 submitting 行误收成 ambiguous：
    不产生重复 POST（CAS 拒写），但已拿到的 Location 被丢弃，正常执行
    退化为人工平台排查。单机单人 V1 用文件锁串行化；拿不到锁 = 另一
    实例在跑，直接 loud fail。

    reclassify 走同一把锁（评审 P2）：改判的「查旧决议 → 写决议 → 改台账」
    三段并发时会各写一份决议、只兑现一份；且它与 run 都写 outcomes，
    本就该互斥。改判段只做文件与台账写，秒级，不阻塞 run。
    """
    import fcntl

    root.mkdir(parents=True, exist_ok=True)
    lock = root / ".afm.lock"
    # ⚠️ **不能**用 O_EXCL：锁文件必须**重复打开**（第二次 run 会 EEXIST 直接崩），
    # 故判据只有 O_NOFOLLOW 一条。它拦的是「预置 `.afm.lock -> ../outside` 的 symlink
    # ⇒ `open("w")` 顺着它把**外部文件截断**」——不可逆，是本条通道里后果最重的一处
    # 同源洞（issue #100，第 5 处）。
    fd = safeio.open_no_follow(
        lock, os.O_WRONLY | os.O_CREAT
    )  # ELOOP 的翻译在 safeio 内
    try:
        # `flock` 直接吃**裸 fd**（第 3 轮 simplification 视角实测）：外面原套着一层
        # `os.fdopen(fd, "w")` + 一段 fd 泄漏守卫——那是多出来的中间态
        # （`fdopen(fd, "w")` 不会截断，因为 `O_CREAT` 没带 `O_TRUNC`）。删掉后
        # 「fd 归谁」只有一个答案，守卫连同注释一起消失。
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise ValueError(
            "另一 afm 实例正在执行（run/resume/resolve/reclassify）——等它结束再跑，"
            "并发执行会让在途 attempt 被误收、或让人决议与台账对不上"
        ) from None
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# ---- run：唯一发起新 attempt 的入口 ----


def run_plan(
    store: Store, client: WQClient, plan_id: str, *, again: bool = False
) -> dict[str, Any]:
    """run <plan_id>：建 attempt → 预算门预占 → POST 一次 → 轮询 → 落账。

    返回摘要 dict；域内失败（预算/时窗/平台拒收/ambiguous）抛 ValueError，
    CLI 翻译成非零退出。已 succeeded 的 plan 默认拒，--again 才开新 attempt；
    effective_negative 的 plan 恒拒（block_resubmission 不能被 --again 绕过）。
    """
    plan_row = store.get_plan(plan_id)
    if plan_row is None:
        raise ValueError(f"plan 不存在：{plan_id}")

    with _single_instance(paths.run_root()):
        return _run_plan_locked(store, client, plan_id, again=again)


def _run_plan_locked(
    store: Store, client: WQClient, plan_id: str, *, again: bool
) -> dict[str, Any]:
    """run_plan 的锁内实现（锁在 run_plan 里拿）。"""
    plan_row = store.get_plan(plan_id)
    if plan_row is None:
        raise ValueError(f"plan 不存在：{plan_id}")

    # 认证预检（幂等只读，POST 前置）：失败 = 明确运行故障，此刻无 attempt 无
    # 消耗，直接抛——绝不进 ambiguous（那是「POST 可能已发出」的专用态，
    # 认证失败时 POST 确定未发出，把人引去平台查一个不存在的 simulation）
    client.authenticate()

    attempts = store.list_attempts(plan_id)
    if any(a["status"] == "completed" for a in attempts) and not again:
        raise ValueError(
            "plan 已有成功 attempt（completed），重跑需 --again（会消耗新额度）"
        )
    if "effective_negative" in store.plan_outcome_classes(plan_id):
        raise ValueError(
            "plan 已落 effective_negative（block_resubmission：封死重复提交路径）——"
            "推翻负结论须换新候选/新门槛建新 plan，不能重跑"
        )
    # 分类并发窗口：completed 但还没落 outcome（正在拉 Check）时，--again 会
    # 放行第二次提交、negative 结论随后才落——先 resume 完成分类再谈重跑
    unclassified = set(store.completed_without_outcome())
    if any(a["attempt_id"] in unclassified for a in attempts):
        raise ValueError(
            "plan 有 completed 未分类的 attempt——先 run --resume 完成分类，再考虑重跑"
        )
    inflight = [a for a in attempts if a["status"] in _INFLIGHT]
    aid: str
    if inflight:
        # created 残留 = 上次进程死在 create 与 start_submission 之间：没预占没
        # POST，唯一在途时可安全收编复用；其他在途态要先 resume/resolve
        if len(inflight) == 1 and inflight[0]["status"] == "created":
            aid = inflight[0]["attempt_id"]
        else:
            raise ValueError(
                f"plan 有在途 attempt（{[(a['attempt_id'], a['status']) for a in inflight]}）——"
                "先 run --resume 或 attempt resolve，不要开新 attempt"
            )
    else:
        attempt_no = len(attempts) + 1
        aid = attempt_identity(plan_id, attempt_no)
        try:
            store.create_attempt(aid, plan_id, idempotency_key(plan_id, attempt_no))
        except Exception as exc:
            # 并发进程同时开跑：同 plan 同序号同 ID，后到者撞 PK/UNIQUE——
            # 重试即复用对方创建的 attempt，不会双开
            raise ValueError(
                f"并发开跑：attempt {aid} 已被另一进程创建（{type(exc).__name__}）——"
                "立即重试即复用"
            ) from exc

    root = paths.run_root()
    expression = _load_expression(root, store, plan_row)
    try:
        store.start_submission(aid)  # 预算门+消耗预占，同事务
    except ValueError as exc:
        # 门没过：消耗未发生（consumed_at NULL）。关账与 outcome 同事务——
        # 拆开的孤儿没人收（resume 只补 completed/failed，failed 有 outcome）
        _fail_rejected(
            store,
            aid,
            expected=AttemptStatus.CREATED,
            error=str(exc),
            evidence_origin="local_executor",
        )
        raise

    # TOCTOU 重验（预占后、POST 前一瞬）：开头的三次检查与 create/start 之间，
    # 并发分类器可能刚落下 effective_negative——重验把穿透窗口从「整个 run」
    # 窄化到「本行与 POST 之间」。撞上即原子关账（额度已预占不返还，多计安全）
    if "effective_negative" in store.plan_outcome_classes(plan_id):
        _fail_rejected(
            store,
            aid,
            expected=AttemptStatus.SUBMITTING,
            error="rerun_rejected:effective_negative_landed_concurrently",
            evidence_origin="local_executor",
        )
        raise ValueError(
            "并发分类器刚落下 effective_negative——本次 attempt 已关账"
            "（额度不返还），重跑被 block_resubmission 拒"
        )

    target = build_target(plan_row, expression)
    try:
        location = client.start_simulation(target)  # POST 恰好一次（库外）
    except (RateLimited, NoLocation) as exc:
        # 平台明确拒收（429/无 Location）：无副作用，但额度已预占不返还——
        # 多计比少计安全（storage 模块头的不变量）
        # 平台拒收原因（NoLocation.detail，第五跑后随异常携带）进 error 列——
        # 诊断不再靠猜；RateLimited 无 body 走类名
        detail = getattr(exc, "detail", "")
        _fail_rejected(
            store,
            aid,
            expected=AttemptStatus.SUBMITTING,
            error=f"post_rejected:{type(exc).__name__}"
            + (f":{detail}" if detail else ""),
            evidence_origin="wq_brain",
        )
        raise ValueError(
            f"提交被平台拒收（{type(exc).__name__}"
            + (f"：{detail}" if detail else "")
            + "），额度不返还；已落 operational_error"
        ) from exc
    except Exception as exc:  # POST 发出后网络异常：副作用不明
        store.set_attempt_status(
            aid,
            AttemptStatus.AMBIGUOUS,
            expected=AttemptStatus.SUBMITTING,
            error=f"post_unconfirmed:{type(exc).__name__}",
        )
        raise ValueError(
            f"POST 发出但未确认（{type(exc).__name__}）——attempt 已进 ambiguous，"
            "人查平台后 attempt resolve <id> --simulation-id X 或 --lost；绝不重发"
        ) from exc

    store.set_attempt_status(
        aid,
        AttemptStatus.SUBMITTED,
        expected=AttemptStatus.SUBMITTING,
        remote_location=location,
    )
    return _drive_submitted(store, client, aid, root)


def _fail_rejected(
    store: Store,
    attempt_id: str,
    *,
    expected: AttemptStatus,
    error: str,
    evidence_origin: str,
) -> None:
    """提交前被拒（预算/时窗/平台拒收）的原子关账：CAS→failed + operational
    outcome 同事务（evidence 复用 error 串——它是拒收原因的第一手记录）。"""
    store.fail_with_outcome(
        attempt_id,
        expected=expected,
        error=error,
        outcome=_operational_outcome_dict(
            attempt_id,
            simulation_status=SimulationStatus.NOT_COMPLETED,
            evidence=error,
            evidence_origin=evidence_origin,
        ),
    )


# ---- submitted → completed：轮询、观测、分类（run/resume/resolve 共用） ----


def _drive_submitted(
    store: Store, client: WQClient, attempt_id: str, root: pathlib.Path
) -> dict[str, Any]:
    """submitted → completed → 分类。轮询超时/瞬时网络错误保持 submitted 抛出
    （resume 续查同一 Location）；SimulationError 是平台终态 → 原子关账+落账。"""
    row = store.get_attempt(attempt_id)
    if row is None or row["status"] != "submitted":
        raise ValueError(f"attempt 不在 submitted 态：{attempt_id}")
    location = row["remote_location"]
    if not location:
        raise ValueError(f"attempt 缺 remote_location（台账脏）：{attempt_id}")

    try:
        data = client.poll_simulation(location)
    except SimulationError as exc:
        # 原始 payload 先原子落盘再关账：关账是不可变终态，先提交后写盘会在
        # 写盘失败（ENOSPC/权限/进程死）时把平台原文证据永久丢掉——resume
        # 不再处理已有 outcome 的终态行，没人补。incidents 内容寻址幂等，
        # 写盘失败则不关账（resume 重走 poll 重抛，重试安全）
        _write_incident(root, attempt_id, exc.payload)
        store.fail_with_outcome(
            attempt_id,
            expected=AttemptStatus.SUBMITTED,
            error=f"simulation_error:{exc.error_code}",
            outcome=_operational_outcome_dict(
                attempt_id,
                simulation_status=SimulationStatus.NOT_COMPLETED,
                evidence=f"simulation_error:{exc.error_code}",
                evidence_origin="wq_brain",
            ),
        )
        raise ValueError(
            f"平台报 ERROR 终态（{exc.error_code}）——attempt 关账为 operational_error，"
            "证据文件在 state/run/incidents/（gitignored）"
        ) from exc
    except ResponseContractError as exc:
        # poll 响应契约漂移（重复键/非法 JSON/UTF-8）也是确定性错误：
        # 保持 submitted 会让 resume 每次重 GET 每次同炸，永不落账
        store.fail_with_outcome(
            attempt_id,
            expected=AttemptStatus.SUBMITTED,
            error="poll_contract",
            outcome=_operational_outcome_dict(
                attempt_id,
                simulation_status=SimulationStatus.NOT_COMPLETED,
                evidence=f"poll_contract:{exc}",
                evidence_origin="wq_brain",
            ),
        )
        raise ValueError(
            f"轮询响应契约漂移，attempt 关账为 operational_error：{exc}"
        ) from exc
    # WQError（超时/异常）与网络异常：保持 submitted，原样上抛——resume 续查

    alpha_id = data.get("alpha")
    if not valid_remote_id(alpha_id):
        # client 的 _validate_alpha_id 已在 poll 出口拦（ResponseContractError 走
        # 关账）；这是落账前的二次防线——同样原子关账，不留 submitted 死循环
        store.fail_with_outcome(
            attempt_id,
            expected=AttemptStatus.SUBMITTED,
            error="complete_alpha_contract",
            outcome=_operational_outcome_dict(
                attempt_id,
                simulation_status=SimulationStatus.COMPLETED,
                evidence="complete_alpha_contract:alpha 非法或缺失",
                evidence_origin="wq_brain",
            ),
        )
        raise ValueError(
            f"COMPLETE 响应缺合法 alpha（wq_alpha_id 死账防线）：{attempt_id}"
        )
    sim_id = simulation_id_of(location)
    try:
        metrics = client.fetch_alpha(alpha_id)  # 拉取失败保持 submitted，resume 重走
        _validate_metrics(metrics)
    except (MetricsContractError, ResponseContractError) as exc:
        # 契约漂移不是瞬时故障（resume 重走还是漂移）：原子关账为运行故障，
        # 不留每次必炸的 submitted
        store.fail_with_outcome(
            attempt_id,
            expected=AttemptStatus.SUBMITTED,
            error="metrics_contract",
            outcome=_operational_outcome_dict(
                attempt_id,
                # poll 已见 COMPLETE+alpha：本地关账不改写远端事实
                simulation_status=SimulationStatus.COMPLETED,
                evidence=f"metrics_contract:{exc}",
                evidence_origin="wq_brain",
            ),
        )
        raise ValueError(
            f"alpha 指标契约漂移，attempt 关账为 operational_error：{exc}"
        ) from exc

    try:
        obs_id, obs_path = _write_observation(
            root, {"simulation": data, "alpha_metrics": metrics}
        )
    except ValueError as exc:
        # 观测落盘前的序列化失败（如 1e999 类漏网非有限值）：确定性错误，
        # 保持 submitted 会无限重炸——原子关账收口
        store.fail_with_outcome(
            attempt_id,
            expected=AttemptStatus.SUBMITTED,
            error="observation_contract",
            outcome=_operational_outcome_dict(
                attempt_id,
                simulation_status=SimulationStatus.COMPLETED,
                evidence=f"observation_contract:{exc}",
                evidence_origin="wq_brain",
            ),
        )
        raise ValueError(
            f"观测序列化失败，attempt 关账为 operational_error：{exc}"
        ) from exc
    holder = store.attempt_holding_alpha(alpha_id)
    if holder is not None:
        # 平台对同表达式重放幂等返回同 alpha（issue #8 首航第二跑真实击中）：
        # 归属唯一闸保住，撞闸 attempt 诚实收口 no_value——重复验证无增量
        # 证据（进分母、预算照耗）。观测照落（重放含不同 simulation id，
        # 内容哈希不同，不撞 obs_id 全局 PK）；completed 落不了（写 alpha 即
        # 撞归属 UNIQUE），attempt 收 failed(duplicate_alpha)，永不渲染判定卡
        store.close_duplicate_alpha(
            attempt_id,
            expected=AttemptStatus.SUBMITTED,
            holder=holder,
            obs_id=obs_id,
            outcome={
                "outcome_id": outcome_identity(attempt_id, "no_value"),
                "attempt_id": attempt_id,
                "outcome_class": "no_value",
                "counts_as_success": 0,
                "research_denominator": str(ResearchDenominator.INCLUDED),
                "evidence_origin": "wq_brain",  # 指标来自平台真实响应
                "decision_effect": "none",
                "simulation_status": str(SimulationStatus.COMPLETED),
                "check_status": str(GateStatus.NOT_RUN),
                "correlation_status": str(GateStatus.NOT_RUN),
                "audit_status": str(GateStatus.PASSED),
                "metrics": canonical_json(metrics),
                "checks": None,
                "classifier_version": CLASSIFIER_VERSION,
            },
        )
        return {
            "attempt_id": attempt_id,
            "outcome": "no_value",
            "duplicate_of": holder,
        }
    store.complete_with_observation(
        attempt_id, obs_id, str(obs_path), simulation_id=sim_id, wq_alpha_id=alpha_id
    )
    return classify_attempt(store, client, attempt_id, root)


# int 位宽上限：远超任何真实平台指标；Python int→str 默认 4300 位限制会让
# canonical_json 在落盘时才炸（completed 无 outcome）——超宽整数按契约漂移拒
_MAX_INT_BITS = 4096


def _is_finite_number(value: Any) -> bool:
    """有限数值判定：bool 拒；int 查位宽（math.isfinite(10**10000) 会
    OverflowError 而不是返回 False，且超宽 int 序列化会再炸）；float 查 isfinite。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int):
        return value.bit_length() <= _MAX_INT_BITS
    return math.isfinite(value)


def _validate_metrics(metrics: dict[str, Any]) -> None:
    """白名单指标必须是有限数值：Infinity 可穿过 min/max 门槛、NaN 进 canonical
    JSON 会写出非法 JSON（identity.canonical_json 已 allow_nan=False 兜底，
    这里给人可读的拒收）。"""
    for key, value in metrics.items():
        if not _is_finite_number(value):
            raise MetricsContractError(
                f"alpha 指标非有限数值：{key}（类型 {type(value).__name__}）"
            )


def _write_observation(
    root: pathlib.Path, doc: dict[str, Any]
) -> tuple[str, pathlib.Path]:
    """观测原文 = canonical JSON（poll 响应 + alpha 指标），内容寻址落盘。

    原子发布：临时文件完整写入后 os.replace——直接 write_bytes 会在截断后
    崩溃留下半文件，恢复时 exists() 跳过写、把坏文件登记成观测，分类每次
    json.loads 必炸。已存在（重走）必须逐字节比对：内容寻址文件同 ID 不同
    内容 = 损坏或篡改，loud fail 不静默采纳。captured_at 只进台账列不进
    文件——文件身份只由内容决定。Check 结果不进观测（规格顺序：观测落盘→
    Check→分类），进 outcomes.checks。
    """
    payload = canonical_json(doc).encode("utf-8")
    obs_id = observation_id(payload)
    obs_dir = paths.observations_dir(root)
    path = obs_dir / f"{obs_id}.json"
    data = payload + b"\n"  # 尾换行：diff 友好；不参与身份
    # ⚠️ 读取侧与写入侧**都要**不跟随 symlink：只防一侧时，另一侧立刻成为同一个洞
    # （`exists()`/`read_bytes()` 跟随 symlink ⇒ 内容恰好相符时静默 return，
    # 观测没落进 observations/ 却报成功）。两半都走 `safeio`——issue #100 第 3 轮。
    existing = safeio.read_no_follow(path)
    if existing is not None:
        _verify_observation_bytes(existing, obs_id, path)  # 幂等重走：同 ID 必同内容
        return obs_id, path
    if not safeio.publish_no_clobber(path, data):
        existing = safeio.read_no_follow(path)
        if existing is None:  # 竞态：link 失败后文件又被删了，别报成「内容不符」
            raise ValueError(f"观测落点刚出现又消失，请重跑：{path}")
        _verify_observation_bytes(existing, obs_id, path)
    return obs_id, path


def _verify_observation_bytes(data: bytes, obs_id: str, path: pathlib.Path) -> bytes:
    """校验**已读到的**观测字节：哈希必须等于 obs_id（剥一个尾换行）——
    「本地改过的指标冒充平台观测」拦在门口。与读取分开，是为了让调用方
    一次读取、先验身份、解析同一缓冲区（验的是 A、解析的是 B 那条窗口）。"""
    if not data.endswith(b"\n") or hashlib.sha256(data[:-1]).hexdigest() != obs_id:
        raise ValueError(
            f"观测文件内容与 obs_id 不符（损坏或被篡改）：{path}——人工核对后处理"
        )
    return data


def _verify_observation(path: pathlib.Path, obs_id: str) -> bytes:
    """读回校验并返回已验字节。**读取一律不跟随 symlink**（`safeio.read_no_follow`）
    ——落点是 symlink 时 loud fail，不是把外部文件的内容当成观测采纳。"""
    data = safeio.read_no_follow(path)
    if data is None:
        raise ValueError(f"观测文件缺失：{path}")
    return _verify_observation_bytes(data, obs_id, path)


def _read_observation(store: Store, attempt_id: str) -> dict[str, Any]:
    """分类入口读观测：一次读取、先验身份、解析同一缓冲区（obs 是唯一真相）。"""
    obs_row = store.get_observation_by_attempt(attempt_id)
    path = pathlib.Path(obs_row["file_path"])
    return json.loads(_verify_observation(path, obs_row["obs_id"]))


def _assert_observation_intact(store: Store, attempt_id: str) -> None:
    """确认/发布前再验一次：观测文件仍在且 hash 一致——原始证据缺失或损坏的
    认可档案不许发布。"""
    obs_row = store.get_observation_by_attempt(attempt_id)
    path = pathlib.Path(obs_row["file_path"])
    data = safeio.read_no_follow(path)
    if data is None:
        raise ValueError(f"观测文件缺失：{path}（先人工恢复原始证据）")
    _verify_observation_bytes(data, obs_row["obs_id"], path)


_INCIDENT_DIGEST_LEN = 16  # 内容寻址名里的摘要长度（sha256[:16]）


def _incident_name(attempt_id: str, text: str) -> str:
    """incident 文件名规则的唯一正本（写入与读取两侧共用，见 _incident_belongs）。"""
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:_INCIDENT_DIGEST_LEN]
    return f"{attempt_id}-{digest}.json"


def _incident_belongs(name: str, attempt_id: str) -> bool:
    """文件名是否恰是「本 attempt 的 incident」形态：前缀 + 定长十六进制摘要 + .json。

    读取侧不用 `<attempt_id>-*` 通配判归属，两个理由：
    一是通配把别的 attempt 的文件也算进来（attempt `A` 的 `A-*.json` 含 `A-1-….json`；
       当下 attempt_id 由 content_hash 定长生成、撞不上，但那是生成器的性质，
       不是本函数的保证——storage 未约束 id 格式）；
    二是 attempt_id 若含 `*?[` 会被 glob 当元字符，漏判后重复写决议。
    按位置切 + 校验字符集，两条都不成立，且不需要往 glob 里插值。
    """
    prefix, suffix = f"{attempt_id}-", ".json"
    if not name.startswith(prefix) or not name.endswith(suffix):
        return False
    digest = name[len(prefix) : -len(suffix)]
    return len(digest) == _INCIDENT_DIGEST_LEN and all(
        c in "0123456789abcdef" for c in digest
    )


def _write_incident(
    root: pathlib.Path, attempt_id: str, payload: dict[str, Any]
) -> None:
    """运行故障的原始 payload（可能夹带私有表达式）落 gitignored 目录，不进台账。

    直接 write_text 会先截断目标——首写成功、关账失败、重试时截断旧完整证据，
    恰在最不该丢的时候丢。故落盘的原子性与 symlink 防线（tmp 不跟随、发布后两条
    判据）**一律走 `safeio.publish_no_clobber`**——配方与实证见那份 docstring。
    issue #100 之前这套判据在本仓有 4 份拷贝，第 5–7 轮只加固了本处。
    已存在（同内容寻址名）逐字节比对，幂等——读取侧走 `safeio.read_no_follow`
    （no-follow），故 `incidents/x.json -> ../outside` 也顶不掉这份证据。
    ⚠️ 边界：`incidents/` **目录自身**被换成 symlink 不在本防线内（那是运维配置面，
    不是这条通道能判的）。"""
    incident_dir = paths.incidents_dir(root)
    text = canonical_json(payload)
    name = _incident_name(attempt_id, text)
    path = incident_dir / name
    # 归属检查（结构性，不枚举坏字符）：attempt_id 由本仓生成（content_hash 定长），
    # 但 storage 未约束其格式——`../outside` 会写穿 incidents/，`/etc/x` 因 pathlib
    # 的绝对路径替换语义直接改写挂载点，`a/b` 则落到子目录（去重扫描只看顶层，
    # 永远找不到 ⇒ 「决议已写、改判未达」的重跑会不断产生新的外部文件）。
    # 判据是「落点必须恰在 incidents/ 内」，任何一种写法都被同一条拦住。
    if name != pathlib.PurePath(name).name or path.parent != incident_dir:
        raise ValueError(
            f"attempt_id 非法（incident 文件会写到 incidents/ 之外）：{attempt_id!r}"
        )
    # 归属检查留在 mkdir 之前：坏 attempt_id 不该留下一个空目录当痕迹
    # （mkdir 现在由 safeio 在真正要写时才做，顺序语义不变）
    data = text.encode("utf-8")
    existing = safeio.read_no_follow(path)
    if existing is not None:
        if existing != data:
            raise ValueError(f"incident 文件内容与内容寻址名不符：{path}")
        return
    if not safeio.publish_no_clobber(path, data):
        existing = safeio.read_no_follow(path)
        if existing is None:  # 竞态：link 失败后文件又被删了，别报成「内容不符」
            raise ValueError(f"incident 落点刚出现又消失，请重跑：{path}") from None
        if existing != data:
            raise ValueError(f"incident 文件内容与内容寻址名不符：{path}") from None


_HUMAN_DECISION_FIELDS = ("decided_by", "note")


def _recorded_reclassify_decision(
    root: pathlib.Path, attempt_id: str, from_class: str, to_class: str
) -> dict[str, Any] | None:
    """该 attempt 已有「from_class → to_class」的人决议则返回**那份决议载荷**，否则 None。

    一个函数答三件事，都是「在案决议」这一个事实的不同侧面：
    - 去重（有 ⇒ 不写第二份；载荷含 evidenced_at，内容寻址对重跑去不了重）；
    - 归因（`decided_by` 才是「决议人」，本次执行者不是——第 9/10 轮两度踩）；
    - **复述**（载荷自带 check_payload / check_recomputed / correlation_recomputed，
      故一条已成立的决议不依赖平台就应能兑现——见 `reclassify` 的复述路径）。
    第 9 轮只做到「归因」时是按出口逐个补的，第 10 轮同一根因又在 `already` 路径
    上现形；收成「返回载荷」之后，三种用途只有这一个入口。

    「算不算一份有效决议」全部从**记录本身**判定，不靠文件名前缀或局部字段
    （评审 P1/P2：前缀通配会串 attempt、元字符会漏判；只看 event/to 会让语法
    有效而语义残缺的坏文件顶替有效审计，随后台账照改 ⇒ 有改判、无该 attempt
    的完整留痕）。校验缺一不可：名字形态（_incident_belongs）→ 内容寻址自校验
    （名字里的摘要真的是这份内容）→ 事件与**完整身份三元组**（attempt·from·to，
    只查 to 会让 `from: recognized_factor` 的伪造记录顶掉合法写入）→ 人决议
    必填字段非空白。解析失败/不可读的候选跳过，不因坏文件卡死重跑（写入路径的
    no-clobber 仍是最后防线）。非本 attempt 的文件只在名字阶段就滤掉，不做 IO。
    """
    incident_dir = paths.incidents_dir(root)
    if not incident_dir.is_dir():
        return None
    for path in incident_dir.glob("*.json"):
        if not _incident_belongs(path.name, attempt_id):
            continue
        try:
            raw_bytes = safeio.read_no_follow(path)  # no-follow：symlink 不当决议用
            if raw_bytes is None:
                continue
            doc = json.loads(raw_bytes)
        except ValueError:  # 含 JSON 解析失败、落点是 symlink、不是普通文件
            continue
        if not isinstance(doc, dict):
            continue
        if (
            doc.get("event") != HUMAN_RECLASSIFY_EVENT
            or doc.get("from") != from_class
            or doc.get("to") != to_class
        ):
            continue
        # 人决议字段必须真是非空白**字符串**：`_HUMAN_DECISION_FIELDS` 是要进
        # 认可档案正文的字段，列表/对象 str() 一下也「非空」——那会把语法有效
        # 而语义不是人决议的文件当成有效审计，台账照改（有改判、无该 attempt
        # 的可靠人决议记录）。
        if any(
            not (isinstance(doc.get(key), str) and doc[key].strip())
            for key in _HUMAN_DECISION_FIELDS
        ):
            continue
        # 内容寻址自校验：写入侧 _write_incident 已做，读取侧同样要做——
        # 名字与内容对不上 = 有人改过内容或塞了同名异物，不当有效决议用。
        # 断言「原文就是 canonical_json(自身)」而不仅是「摘要对得上」：摘要是
        # 从规范化文本算的，非规范 JSON（缩进、重复键、多余转义）能算出同一个
        # 名字，只比摘要就等于放过了「文件不是写入侧写的那份」。
        try:
            if _incident_name(attempt_id, canonical_json(doc)) != path.name:
                continue
            if canonical_json(doc).encode("utf-8") != raw_bytes:
                continue
        except (TypeError, ValueError):  # 含重复键/NaN 等 canonical_json 拒收的输入
            continue
        return doc
    return None


def _write_reclassify_decision_once(
    root: pathlib.Path, attempt_id: str, payload: dict[str, Any]
) -> bool:
    """人决议留痕的**唯一写入出口**：同 attempt 同向已有决议则跳过写入。

    两个改判方向共用（抄第二份的代价不是重复代码，是**漏掉去重闸**——那正是
    codex 评审 P2 的形态）。身份三元组直接取自 payload 自身（不与形参各写一份，
    免得两处漂移）。返回本次是否真写了；归因一律交给 `_reclassify_report` 一处定。
    """
    if _recorded_reclassify_decision(root, attempt_id, payload["from"], payload["to"]):
        return False
    _write_incident(root, attempt_id, payload)
    return True


def _reclassify_report(
    root: pathlib.Path,
    attempt_id: str,
    from_class: str,
    to_class: str,
    *,
    outcome: str,
    already: bool,
    wrote: bool | None,
) -> dict[str, Any]:
    """改判返回值的**唯一构造出口**——`reclassified_by` 的语义只在这里定义一次。

    `reclassified_by` = **在案决议的撰写人**（无在案决议则 None），**不是本次执行者**：
    `already`（幂等早退，台账本就在目标类，可能是分类器落的）与 `decision_reused`
    （本次只兑现此前写下的决议、没新增留痕）两条路径上本次都没写决议，报本次 `--by`
    就是把别人的改判记到他头上。第 9 轮只修了兑现路径那一个出口，第 10 轮同一根因
    又在 `already` 路径上现形 ⇒ 不按出口逐个补，收成一个出口。

    出口只提供**事实**（台账已在目标类？本次写决议了吗？None = 没走到写决议那步），
    两个标志位一律在这里推导——不给出口手工填的机会。
    """
    recorded = _recorded_reclassify_decision(root, attempt_id, from_class, to_class)
    return {
        "attempt_id": attempt_id,
        "outcome": outcome,
        "reclassified_by": recorded["decided_by"] if recorded else None,
        "already": already,
        "decision_reused": wrote is False,
    }


# 复述在案决议所需的三项（缺一不可：两项门结论 + 当时的平台原文）
_DECISION_REPLAY_FIELDS = (
    "check_recomputed",
    "correlation_recomputed",
    "check_payload",
)


def _pending_updates_from_decision(decision: dict[str, Any]) -> dict[str, Any]:
    """从在案决议载荷重建 pending 改判参数（复述路径单源：字段与 updates 一一对应）。

    载荷里的 `check_recomputed`/`correlation_recomputed` 就是当时写下的
    `str(GateStatus)`，`check_payload` 就是当时的平台原文——所以台账拿到的证据
    与审计行**逐字同源**，这正是「决议可独立兑现」的依据。

    缺字段时 loud fail 而非 KeyError：写入侧总是带全这三项，真缺了说明这不是
    本通道写下的决议（或文件被改过），报清楚比抛 KeyError 好定位。
    """
    missing = [key for key in _DECISION_REPLAY_FIELDS if key not in decision]
    if missing:
        raise ValueError(f"在案决议缺复述所需的字段 {missing}——不是本通道写下的决议？")
    return {
        "decision_effect": DECISION_EFFECT_AWAIT_PLATFORM_CONFIRMATION,
        "check_status": decision["check_recomputed"],
        "correlation_status": decision["correlation_recomputed"],
        "checks": canonical_json(decision["check_payload"]),
        "metrics": None,  # 指标沿用原 outcome（观测原文同源），不重拉不改
    }


# ---- 分类：决策表 + 红线 ----


def classify_attempt(
    store: Store,
    client: WQClient,
    attempt_id: str,
    root: pathlib.Path,
    *,
    fetch_timeout: float = CHECK_FETCH_TIMEOUT,
) -> dict[str, Any]:
    """completed 的 attempt：拉 Check → 三门 → 决策表 → record_outcome。

    issue #26：check 取证即回（sc PENDING 不等待），按形态分流——其余项
    FAIL / gates 不过 → no_value 当场收案；其余全过只差 sc → operational_
    error 排队（B+ 不变，reclassify 人决议恢复）；端点级未就绪仍有限等待。

    幂等：已有 outcome 直接返回。契约漂移（门槛形态变了 / Check 响应畸形 /
    观测文件对不上）落 operational_error——不留 completed 无 outcome 的行
    （resume 每次重跑同一错误的死循环）。
    """
    existing = store.get_outcome(attempt_id)
    if existing is not None:
        return {
            "attempt_id": attempt_id,
            "outcome": existing["outcome_class"],
            "already_classified": True,
        }

    row = store.get_attempt(attempt_id)
    if row is None:
        raise ValueError(f"attempt 不存在：{attempt_id}")
    if row["status"] != "completed":
        raise ValueError(f"分类只处理 completed 的 attempt（当前 {row['status']}）")
    alpha_id = row["wq_alpha_id"]
    if not valid_remote_id(alpha_id):
        raise ValueError(f"attempt 缺合法 wq_alpha_id，无法分类：{attempt_id}")

    plan_row = store.get_plan(row["plan_id"])
    if plan_row is None:
        raise ValueError(f"attempt 挂的 plan 不存在（库损坏）：{row['plan_id']}")

    # 契约漂移关账（观测读不回 / gates 解码失败或形态非法 / 观测结构坏 /
    # 指标值非有限数值——外壳与值都在内）：attempt 已终态，这些错误 resume
    # 重跑不会自愈，落 operational_error 收口
    try:
        gates = strict_json_loads(plan_row["gates"])  # 重复键/非法常量与建 plan 同拒
        obs_doc = _read_observation(store, attempt_id)
        if not isinstance(obs_doc, dict) or not isinstance(
            obs_doc.get("alpha_metrics"), dict
        ):
            raise ValueError(  # noqa: TRY004
                "观测文件顶层或 alpha_metrics 不是对象"
            )
        _validate_metrics(obs_doc["alpha_metrics"])  # 值也要复检：只查外壳会被
        # 列表/对象型指标洗成可信 no_value；MetricsContractError 不是
        # ValueError 子类，须显式并入收口（否则 completed 无 outcome 死循环）
        gate_errors = validate_gates(gates)
        if gate_errors:
            raise ValueError("；".join(gate_errors))
    except (ValueError, MetricsContractError) as exc:
        store.record_outcome(
            _operational_outcome_dict(
                attempt_id,
                simulation_status=SimulationStatus.COMPLETED,
                evidence=f"classify_contract:{exc}",
                evidence_origin="local_executor",
            )
        )
        return {"attempt_id": attempt_id, "outcome": "operational_error"}

    metrics = obs_doc["alpha_metrics"]

    try:
        # fetch_timeout 与 reclassify 同款注入（测试注短超时；默认 300s）。
        # allow 标志（issue #26）：sc 项 PENDING 也取证即回——不等满 300s，
        # 取回后按形态分流；端点级未就绪（202/空体/缺 is.checks）仍在
        # fetch_check 内有限等待（issue #5 语义不动）
        checks = client.fetch_check(
            alpha_id,
            poll_interval=min(5.0, fetch_timeout),
            max_seconds=fetch_timeout,
            allow_self_corr_pending=True,
        )
    except WQError as exc:
        # 限流/响应异常：规格明列的运行故障。未预期异常（bug、httpx 层）
        # 不在此捕——上抛后 attempt 留 completed 无 outcome，resume 的
        # completed_without_outcome 会重试分类，bug 不会被洗成 operational_error。
        # #26 起 allow 标志下只有端点级未就绪形态（202/空体/缺 is.checks）
        # 能到这——evidence 带 shape 便于辨别；sc 项级 PENDING 不再走异常，
        # 由下方 #26 分流分支处理（分类维持 operational_error 的拍板见彼处）
        evidence = f"check_fetch_failed:{type(exc).__name__}"
        if isinstance(exc, CheckNotReadyError) and exc.shape:
            evidence = _check_not_ready_evidence(exc.shape)
        store.record_outcome(
            _operational_outcome_dict(
                attempt_id,
                simulation_status=SimulationStatus.COMPLETED,
                evidence=evidence,
                evidence_origin="wq_brain",
                metrics=metrics,
            )
        )
        return {"attempt_id": attempt_id, "outcome": "operational_error"}

    if len(checks) > _MAX_CHECK_ITEMS:
        # 上限在投影前：投影会再分配一份列表，超限数组的内存峰值提前一倍
        store.record_outcome(
            _operational_outcome_dict(
                attempt_id,
                simulation_status=SimulationStatus.COMPLETED,
                evidence=f"check_items_over_limit:{len(checks)}",
                evidence_origin="wq_brain",
            )
        )
        return {"attempt_id": attempt_id, "outcome": "operational_error"}
    # 投影为白名单结构：未知字段（如 extra: Infinity）不该炸穿持久化——
    # 平台新增字段的正常演进靠投影吸收，值域错误由 _analyze_checks 拒
    checks = [
        {k: item.get(k) for k in ("name", "result", "limit", "value")}
        if isinstance(item, dict)
        else item
        for item in checks
    ]
    # issue #26：sc 项 PENDING（平台懒计算队列）不绑架整包——剔 sc 项重算
    # 其余项（_rest_check_status，与 reclassify 共用）。sc 无结论 →
    # correlation=not_run（不算否定证据）；其余项 FAIL / gates 不过 → 注定
    # 过不了线，决策表 no_value 分支当场收案（checks 原文含 sc PENDING 项
    # 进账，INCLUDED）；其余全过只差 sc → 决策表 else 照旧 operational_error
    # 排队（B+ 行为不变）
    sc_pending = self_corr_pending(checks)
    try:
        if sc_pending:
            check_status = _rest_check_status(checks)
            correlation_status = GateStatus.NOT_RUN
        else:
            check_status, correlation_status = _analyze_checks(checks)
    except ValueError as exc:
        # Check 契约漂移（未知 result/重名/缺字段/非数值 limit/value）：
        # 不可信输入不许当负证据。坏 checks 原文不进 outcome——含 Infinity
        # 时 canonical_json 会再炸，把收口分支自己炸穿；evidence 已够诊断
        store.record_outcome(
            _operational_outcome_dict(
                attempt_id,
                simulation_status=SimulationStatus.COMPLETED,
                evidence=f"check_contract:{exc}",
                evidence_origin="wq_brain",
                metrics=metrics,
            )
        )
        return {"attempt_id": attempt_id, "outcome": "operational_error"}

    gates_ok = _gates_satisfied(gates, metrics)

    if (
        check_status == GateStatus.PASSED
        and correlation_status == GateStatus.PASSED
        and gates_ok
    ):
        outcome_class, denominator, effect = (
            OutcomeClass.PENDING,
            ResearchDenominator.INCLUDED,
            DECISION_EFFECT_AWAIT_PLATFORM_CONFIRMATION,
        )
    elif correlation_status == GateStatus.FAILED:
        # SELF_CORRELATION FAIL：有效负证据——封死重复提交路径
        outcome_class, denominator, effect = (
            OutcomeClass.EFFECTIVE_NEGATIVE,
            ResearchDenominator.INCLUDED,
            EFFECTIVE_NEGATIVE_DECISION,
        )
    elif GateStatus.FAILED in (check_status, correlation_status) or not gates_ok:
        outcome_class, denominator, effect = (
            OutcomeClass.NO_VALUE,
            ResearchDenominator.INCLUDED,
            "none",
        )
    else:
        # not_run / 缺项：审计链断（拿不到结论就不是可信结果）——运行故障
        outcome_class, denominator, effect = (
            OutcomeClass.OPERATIONAL_ERROR,
            ResearchDenominator.EXCLUDED,
            "none",
        )

    outcome_dict = {
        "outcome_id": outcome_identity(attempt_id, str(outcome_class)),
        "attempt_id": attempt_id,
        "outcome_class": str(outcome_class),
        "counts_as_success": 0,
        "research_denominator": str(denominator),
        "evidence_origin": "wq_brain",
        "decision_effect": effect,
        "simulation_status": str(SimulationStatus.COMPLETED),
        "check_status": str(check_status),
        "correlation_status": str(correlation_status),
        "audit_status": str(GateStatus.PASSED),  # 轨迹完整性恒 passed
        "metrics": canonical_json(metrics),
        "checks": canonical_json(checks),
        "classifier_version": CLASSIFIER_VERSION,
    }
    if outcome_class == OutcomeClass.OPERATIONAL_ERROR:
        # 决策表 else（checks 空列表/缺 SELF_CORRELATION 项 → not_run）也归
        # 运行故障——storage 拒无 evidence 的 operational 行，缺这键会在插入
        # 时炸 ValueError，attempt 永卡 completed 无 outcome（boundary 审计 P1）
        if sc_pending:
            # #26 起取证即回不再等满，但「其余全过只差 sc」的排队标记沿用
            # #22 B+ 的 evidence 形态逐字不变（运维口径稳定，回归零成本）；
            # 构造单源 _check_not_ready_evidence
            outcome_dict["operational_evidence"] = _check_not_ready_evidence(
                CheckNotReadyError.SELF_CORR_PENDING
            )
        else:
            outcome_dict["operational_evidence"] = (
                f"checks_incomplete:check={check_status},"
                f"correlation={correlation_status}"
            )
    store.record_outcome(outcome_dict)
    return {"attempt_id": attempt_id, "outcome": str(outcome_class)}


def _validate_item_scalars(item: dict[str, Any]) -> None:
    """check 项 limit/value 只收有限数值标量：结构化值可能夹带平台私有
    表达式，Infinity 会让 canonical_json 落盘时才炸（completed 永久无
    outcome）。_analyze_checks 全量路径与 _rest_check_status 的 sc 项补验
    共用（issue #26 boundary B1：剔项不得让 sc 豁免此规则）。"""
    for field in ("limit", "value"):
        v = item.get(field)
        if v is None:
            continue
        if not _is_finite_number(v):
            raise ValueError(
                f"check 项 {item['name']} 的 {field} 非有限数值（类型 {type(v).__name__}）"
            )


def _rest_check_status(checks: list[dict[str, Any]]) -> GateStatus:
    """剔掉 SELF_CORRELATION 项后重算其余项的 check 门（#26 起 classify
    分流与 reclassify 快速拒共用；项形状知识单源 models.self_corr_item）。
    sc 项自身同标准补验（boundary B1/B2）：剔项不得让 sc 豁免 limit/value
    标量规则，也不得让重名 SELF_CORRELATION 的第二项越过重名护栏洗进
    终态（同数据两分类 + FAIL 否定证据降级）。契约漂移照 _analyze_checks
    原样上抛 ValueError，由调用方收口。"""
    sc_item = self_corr_item(checks)
    if (
        sum(
            isinstance(c, dict) and c.get("name") == SELF_CORRELATION_CHECK
            for c in checks
        )
        > 1
    ):
        raise ValueError(f"check 项重名：{SELF_CORRELATION_CHECK}")
    if sc_item is not None:  # 两调用点都先判 pending（sc 必在），卫兵防不可达
        _validate_item_scalars(sc_item)
    return _analyze_checks([c for c in checks if c is not sc_item])[0]


def _analyze_checks(checks: list[dict[str, Any]]) -> tuple[GateStatus, GateStatus]:
    """check 门 = 全项 PASS；相关性门 = SELF_CORRELATION 项（平台 check 权威）。

    严格化：result 只认 PASS/FAIL（未知值被当 FAIL 会把契约漂移洗成可信负
    证据 effective_negative）；项必须带非空 name 且不重名（重名按出现顺序
    漂移，同数据两个分类）。缺项 SELF_CORRELATION → not_run（没有结论不算
    否定证据），由决策表归 operational_error。
    """
    if not isinstance(checks, list) or not checks:
        return GateStatus.NOT_RUN, GateStatus.NOT_RUN
    if len(checks) > _MAX_CHECK_ITEMS:
        raise ValueError(f"check 项数超上限 {_MAX_CHECK_ITEMS}（实际 {len(checks)}）")
    passed = True
    correlation = GateStatus.NOT_RUN
    names: set[str] = set()
    for item in checks:
        if not isinstance(item, dict) or "name" not in item or "result" not in item:
            raise ValueError("check 项缺 name/result 字段")
        name = item["name"]
        result = item["result"]
        if not isinstance(name, str) or not name.strip():
            raise ValueError("check 项 name 必须是非空字符串")
        # name 会进档案表格与终端输出：控制字符（Cc 全集，models 单源）和
        # PATTERNS 命中词都会被 check.sh 全文闸拒，确认后渲染永过不了闸
        # ——分类时就拦，不留不可恢复的卡账
        if has_control_characters(name):
            raise ValueError(f"check 项 name 含控制字符：{name!r}")
        if pattern_guard_violations(name):
            raise ValueError(f"check 项 name 命中负例护栏：{name!r}")
        if name in names:
            raise ValueError(f"check 项重名：{name}")
        names.add(name)
        _validate_item_scalars(item)
        if result == "PASS":
            ok = True
        elif result == "FAIL":
            ok = False
        else:
            raise ValueError(
                f"check result 未知（契约漂移）：{name} 的 result 是 {type(result).__name__}"
            )
        passed = passed and ok
        if name == SELF_CORRELATION_CHECK:
            correlation = GateStatus.PASSED if ok else GateStatus.FAILED
    return (GateStatus.PASSED if passed else GateStatus.FAILED), correlation


def _operational_outcome_dict(
    attempt_id: str,
    *,
    simulation_status: SimulationStatus,
    evidence: str,
    evidence_origin: str,
    metrics: dict[str, Any] | None = None,
    checks: str | None = None,
) -> dict[str, Any]:
    """运行故障落账字典（operational_error）：不进研究分母，决策效果 none
    （check.sh 钉死），evidence_origin 按证据来源标（模块头红线）。"""
    return {
        "outcome_id": outcome_identity(attempt_id, "operational_error"),
        "attempt_id": attempt_id,
        "outcome_class": "operational_error",
        "counts_as_success": 0,
        "research_denominator": str(ResearchDenominator.EXCLUDED),
        "evidence_origin": evidence_origin,
        "decision_effect": "none",
        "simulation_status": str(simulation_status),
        "check_status": str(GateStatus.NOT_RUN),
        "correlation_status": str(GateStatus.NOT_RUN),
        # audit 列 = 审计轨迹完整性，落账即完整（DDL CHECK 恒 passed）
        "audit_status": str(GateStatus.PASSED),
        "metrics": canonical_json(metrics) if metrics is not None else None,
        "checks": checks,
        "classifier_version": CLASSIFIER_VERSION,
        "operational_evidence": evidence,
    }


def reclassify(
    store: Store,
    client: WQClient | None,
    attempt_id: str,
    *,
    decided_by: str,
    note: str,
    fetch_timeout: float = CHECK_FETCH_TIMEOUT,
) -> dict[str, Any]:
    """人决议改判（issue #5 收官）：operational_error → pending。

    机器把「check 未就绪」判成运行故障是当时的诚实记录；人核实证据链后
    纠正。**首次**改判的数据来源：现场重拉平台 check（fetch_check 已等就绪，
    含 SELF_CORR 的 PENDING 等待）——改判依据必须是平台原文，不是人手填数；
    人敲的 --by/--note 只作为决议留痕（写 incidents，内容寻址）。check 拉不到
    结论或重算三门不过 → 拒改判（没有证据就不能改）。
    **在案决议在手**（上一次进程死于决议与台账之间）时走复述路径：不重取证、
    不重写决议，直接用载荷里的平台原文兑现（理由见下方那段注释）——故本函数
    的可达性不依赖平台当时是否可用，`client` 也就可以是 None（凭据缺失/被撤销
    时，在案决议仍能由 CLI 离线兑现，同 `resolve --lost` 的先例）。缺凭据只在
    **锁内**确认「确实要现取平台原文」时报，锁外报会挡住上面那条离线兑现的路
    （第 12 轮 A 谱系 P2）；没有平台原文就没有改判依据，那时 loud fail。
    **判据全在 `_single_instance` 里**（第 11/12/13/14 轮 A 谱系 P1/P2）：锁外读的
    那几次台账（attempt / outcome / 在案决议 / 预检）**只用来决定要不要去取证**——
    「够不够格改判」「已在目标类没有」「在案决议在不在」「预检过不过」的**结论**
    一律由锁内重读或重跑给出。锁外读的是可能过期的
    旧快照：按它直接 `raise`/`return`，恰好被别人完成分类/晋升时给出的就是假结论
    （「已是 pending」可能已变成 `recognized_factor`，「无 outcome」可能刚被 resume
    补上）——那些都是**假失败**，重跑即恢复，但不该由一条没有权威性的读来宣布。
    issue #22（拍板 B+）：pending=三门全过是 DDL/dossier/check.sh 三层同构
    纪律，不在 sc 未出结论时放宽改判——SELF_CORR 项 PENDING（懒计算队列）
    时取证即回（allow 标志，不等满 300s），错误信息带其余项状态，等 sc
    出结论后重跑本命令恢复。
    """
    require_human_decision(decided_by, note)  # 写决议之前：空白留痕 ⇒ 孤儿决议
    root = paths.run_root()
    row = store.get_attempt(attempt_id)
    existing = store.get_outcome(attempt_id)

    # ⚠️ 锁外读的这几次（`row`/`existing`/在案决议/预检）**只决定要不要去取证**
    # （不够格的行别去问平台：省一次最长 CHECK_FETCH_TIMEOUT 的等待，也免得为一条
    # 本来就要拒的行写决议），它们的产物只是**候选**（`fresh_updates`/`fresh_payload`）。
    # **结论一律由锁内重读/重跑定夺**（第 13/14 轮 A 谱系 P2）：按锁外读数直接
    # `raise`/`return`，恰好被别人完成分类/晋升/补观测时给出的就是旧快照的结论——
    # 「已是 pending」可能已经变成 `recognized_factor`，「无 outcome」可能刚被
    # resume 补上，「未 completed」可能刚跑完。那些都是**假失败**（重跑即恢复），
    # 但不该由一条没有权威性的读来宣布。
    can_fetch = (
        row is not None
        and row["status"] == "completed"
        and valid_remote_id(row["wq_alpha_id"])
    )

    # 复述路径（第 10 轮 A 谱系 P1）：在案决议在手时**不重取证、不重写决议**。
    # 决议载荷自带 check_payload / check_recomputed / correlation_recomputed
    # （当初写它就是为了事后可复核），故它本身就是一条**可独立兑现的凭据**：
    # 重拉平台只会带来两件坏事——平台卡在 PENDING 或重算不过时，「决议一写 ⇒
    # 改判必可达」这条不变式被外部依赖打穿；重拉回来的证据与决议载荷不一致时，
    # 台账证据与审计行对不上且无人说明。人决议的依据是**写下那一刻**的证据。
    #
    # ⚠️ 这一次查**只是优化**（有决议就别去问平台，省最长 CHECK_FETCH_TIMEOUT），
    # **不是判据**——它可能过期：上一个进程可以正好死在「这次查」与「拿锁」之间
    # （它写完决议就崩）。判据在锁内那次查（见下），两者**不得混用**。
    #
    # 没有凭据时**整段不进**（第 12 轮 A 谱系 P2）：离线进程不该因为「锁外查到无
    # 决议」就在拿锁之前失败——它可能正好撞上另一个进程刚写完、而本该能离线兑现的
    # 那条决议。缺凭据这件事只在锁内确认「确实要现取平台原文」（= 在案决议也不在）
    # 时才报，那才是它真正的语义（见锁内那段）。
    fresh_updates: dict[str, Any] | None = None
    fresh_payload: dict[str, Any] | None = None
    if (
        can_fetch
        and client is not None
        and existing is not None
        and existing["outcome_class"] == "operational_error"
        and _recorded_reclassify_decision(
            root, attempt_id, "operational_error", "pending"
        )
        is None
    ):
        alpha_id = row["wq_alpha_id"]
        # 台账前置放到取证之前（比臂二更早，因臂二要等平台 check 就绪才写决议）：
        # 钉死列不达标时 UPDATE 必被 DDL 拒，先验可免一次最长 CHECK_FETCH_TIMEOUT
        # 的等待后才告知「这条路走不通」。
        #
        # ⚠️ 但它**不许在锁外报结论**（第 14 轮 A 谱系 P2）：预检不只看钉死列，还查
        # `_require_completed_with_observation`。**这两半在 afm 的写路径下不可变**
        # （completed 是终态；`set_attempt_status` 拒绝直接落它，完成只能由
        # `complete_with_observation` 与观测**同事务**落；钉死列被终态触发器反列举钉死）。
        # ⚠️ 但这只到 **Python 入口**这一层：`trg_attempts_status_rank` 允许裸 SQL
        # `submitted→completed`（只要求已消耗、不要求观测同事务）——第 15 轮 A 谱系
        # 指出，故「completed 必有观测行」是**层内**结论，不是账本的不变式（已挂 hang-off）。
        # 无论如何仍收口，图的是**结构性保证**：留着这个 raise，每加一处锁外调用都得
        # 逐条论证「它验的东西不可变」——第 13 轮我正是这么论证的，且**论证错了**
        # （按函数名的印象概括预检内容，漏读了里面那一半）。故这里只把它当**要不要
        # 取证**的门：挂就不问平台，真实原因由锁内那次重跑（见下）报出。
        try:
            store.precheck_reclassify_to_pending(attempt_id)
        except ValueError:
            pass
        else:
            checks = client.fetch_check(  # 未就绪在此等待/超时抛（测试注短超时）
                alpha_id,
                poll_interval=min(5.0, fetch_timeout),
                max_seconds=fetch_timeout,
                allow_self_corr_pending=True,  # issue #22：sc 项 PENDING 也取证即回
            )
            if self_corr_pending(checks):  # 判定与 fetch_check 项级就绪同源（models）
                # issue #22（拍板 B+）：sc 仍在懒计算队列——证据不全，不改判；
                # 其余项状态随错误信息给出（帮判断是否只差 sc），等出结论后重跑。
                # 其余项契约漂移时并列两拒因（漂移报不顶替「等 sc」的指引）
                try:
                    rest_status = _rest_check_status(checks)
                except ValueError as exc:
                    raise ValueError(
                        "SELF_CORR 仍在平台懒计算队列（PENDING）——sc 无结论不改判，"
                        f"且其余项契约漂移（{exc}）；⚠️ 平台只在提交后计算 sc，"
                        "未提交的 alpha 不会自行出值（重跑本命令只作状态确认）"
                    ) from exc
                raise ValueError(
                    "SELF_CORR 仍在平台懒计算队列（PENDING）——sc 无结论不改判，"
                    f"其余项重算 {rest_status}；⚠️ 平台只在提交后计算 sc，"
                    "未提交的 alpha 不会自行出值（重跑本命令只作状态确认）"
                )
            check_status, correlation_status = _analyze_checks(checks)
            if (
                check_status != GateStatus.PASSED
                or correlation_status != GateStatus.PASSED
            ):
                raise ValueError(
                    "平台 check 重算未全过（"
                    f"check={check_status}, correlation={correlation_status}）"
                    "——没有证据支持改判"
                )

            # 审计先于落库（codex 终审 P2 收口）：先写改判决议（内容寻址幂等——
            # 重跑字节相同不重复），再动台账。顺序保证「pending 无审计」的窗口不存在：
            # 决议写失败则改判未发生（重试收敛）；决议写成功而改判未达（进程死于
            # 中间）则留下「未兑现决议」，重跑 reclassify 即兑现，不产生第二份。
            # 载荷带全证据：被纠正的旧错误码、平台 check 当下原文、取证时间。
            outcome_row = store.conn.execute(
                "SELECT operational_evidence FROM outcomes WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            old_evidence = outcome_row["operational_evidence"] if outcome_row else "?"
            fresh_updates = {
                "decision_effect": DECISION_EFFECT_AWAIT_PLATFORM_CONFIRMATION,
                "check_status": str(check_status),
                "correlation_status": str(correlation_status),
                "checks": canonical_json(checks),
                "metrics": None,  # 指标沿用原 outcome（观测原文同源），不重拉不改
            }
            fresh_payload = {
                "event": HUMAN_RECLASSIFY_EVENT,
                "from": "operational_error",
                "old_operational_evidence": old_evidence,
                "to": "pending",
                "decided_by": decided_by,
                "note": note,
                "alpha_id": alpha_id,
                "evidenced_at": now_rfc3339(),
                "check_recomputed": str(check_status),
                "correlation_recomputed": str(correlation_status),
                "check_payload": checks,  # 平台当下原文（重新取证，非还原当时）
            }

    # 同 reclassify_negative：三段进单实例锁（评审 P2）。平台取证在上面已完成，
    # 不进锁——臂一要等 check 就绪（最长 CHECK_FETCH_TIMEOUT），锁里等会把 run 堵住。
    with _single_instance(root):
        # **判据全在这四次重读里**（第 11/12/13 轮 A 谱系 P1/P2）：锁外读到的任何
        # 东西都是旧快照，只配当「要不要取证」的依据与候选；一切 `raise`/`return`/
        # `updates` 都由这里定夺。四问按序：①行在不在、够不够格改判？②台账已在
        # 目标类？③在案决议在不在？④需要现取平台原文而本次取到了没有？
        current_row = store.get_attempt(attempt_id)
        if current_row is None:
            raise ValueError(f"attempt 不存在：{attempt_id}")
        if current_row["status"] != "completed" or not valid_remote_id(
            current_row["wq_alpha_id"]
        ):
            raise ValueError(
                f"改判要求 completed 且已落合法 wq_alpha_id：{attempt_id}"
                f"（当前 {current_row['status']}）"
            )
        current = store.get_outcome(attempt_id)
        if current is None:
            # 未分类的行错跑 reclassify 会先写 incident 再撞 CAS，留下
            # 「from: operational_error」的误导审计残留——故在写决议之前拦。
            raise ValueError(
                f"attempt 无 outcome（先跑 run/resume 完成分类）：{attempt_id}"
            )
        if current["outcome_class"] == "pending":
            # 幂等：台账已在目标类（本次会话前的改判、或分类器直接落账）——
            # 命中即返回，不写第二次决议，也不去撞下面那个 CAS（第 12 轮 P2：
            # 旧快照下干跑会命中 0 行，报「改判不可能达成」，实情是**已经改好了**）
            return _reclassify_report(
                root,
                attempt_id,
                "operational_error",
                "pending",
                outcome="pending",
                already=True,
                wrote=None,  # 本次没走到写决议那一步
            )
        if current["outcome_class"] != "operational_error":
            raise ValueError(
                f"只可从 operational_error 改判（当前 {current['outcome_class']}）"
            )
        recorded = _recorded_reclassify_decision(
            root, attempt_id, "operational_error", "pending"
        )
        if recorded is not None:
            # 复述：台账拿到的就是决议载荷里的平台原文，与审计行逐字同源
            updates = _pending_updates_from_decision(recorded)
            wrote = False  # 决议已在案：本次只兑现，不新增留痕
            # 这条路径不跑 precheck（它只为「省一次最长 CHECK_FETCH_TIMEOUT 的取证」
            # 存在，复述没有取证）——后态约束由下面那条干跑全覆盖，那是数据库自己裁
        else:
            if fresh_updates is None:
                # **先让台账自己说**（第 15 轮 A 谱系 P2）：不论有没有凭据，真实原因
                # 都可能与凭据无关——钉死列不达标的行，补了凭据也过不了这一关，那时
                # 报「补凭据后重跑」就是**误导**（人照做一遍，得到的还是同一句话）。
                # 预检只读台账、不写，无副作用；它挂就报它的真实原因（钉死列不达标，
                # 自带下一步指引）。它过 ⇒ 才轮到分辨是「缺凭据」还是「该重跑」。
                store.precheck_reclassify_to_pending(attempt_id)
                if client is None:
                    # 缺凭据的**语义**是「要现取平台原文却没有客户端」，故只在此刻报：
                    # 锁外报会挡住「在案决议离线兑现」那条路（第 12 轮 P2）。两支同形，
                    # 靠 client 这个**输入**分辨——它不是快照，不是第二个判定时刻。
                    raise ValueError(
                        f"{attempt_id} 无在案决议，而本次没有可用的平台客户端"
                        "（WQ 凭据缺失）——首次改判的依据只能是平台 check 原文，"
                        "不能凭空改；补凭据后重跑"
                    )
                # 到这里预检确实过了 ⇒ 没取证只剩两种来路：锁外读到的是旧快照
                # （当时不可改判），或在案决议在拿锁后消失（文件只增不删，删它是
                # 模型外的对手）。**不编造精确归因**——两支的处置是同一件事。
                raise ValueError(
                    f"{attempt_id} 拿锁后才确认要现取平台 check 原文，而本次没取到"
                    "（锁外读到的是旧快照，或在案决议在拿锁后消失）——重跑本命令"
                )
            updates = fresh_updates
            wrote = True  # 本次要写决议；下一段写完才是事实
        # 决议一写就该必达：先让数据库自己把这条改判跑一遍（SAVEPOINT 内，回滚）。
        # 早先那次预检只覆盖钉死列（省一次取证用的），可变列的值此刻才定下来——
        # 拿真实语句干跑，任何后态约束（现在或将来加的）都拦在决议之前。
        # 复述路径同样要过：马上要真跑的就是这条语句，干跑验的正是它。
        store.assert_reclassify_to_pending_reachable(attempt_id, updates=updates)
        if wrote:
            # 去重闸在这里出现第二次，是同锁同刻的同一问（上面刚判过，两问之间没有
            # 第二个写入者，不可能分叉）——留着是为了两条改判通道共用同一个写入出口。
            # `fresh_payload` 此刻必然非 None：`wrote=True` 与它是**同一条 fresh 分支**
            # 里一起置位的（复述分支置 `wrote=False`，拿不到这里）。
            wrote = _write_reclassify_decision_once(root, attempt_id, fresh_payload)
        store.reclassify_to_pending(
            attempt_id, decided_by=decided_by, note=note, updates=updates
        )
    return _reclassify_report(
        root,
        attempt_id,
        "operational_error",
        "pending",
        outcome="pending",
        already=False,
        wrote=wrote,
    )


def reclassify_negative(
    store: Store,
    attempt_id: str,
    *,
    decided_by: str,
    note: str,
) -> dict[str, Any]:
    """人决议改判 no_value → effective_negative（issue #57 缺口二）。

    intent 定义有效负证据的三条判据（证伪假设 / 封死重复路径 / 改变下轮
    预算分配），分类器只看指标过线判不了这一维，且没有让人补判的通道——
    无价值率被口径性高估（如 #43 G17：intent 三判据全满足却记 no_value）。
    与 reclassify（op_error→pending）的关键差异：**不触网**——no_value 行
    的 check 当场出结论才落账，证据链已完整，改判依据即人决议本身
    （--by/--note 留痕写 incidents，内容寻址幂等）。
    幂等：已是 effective_negative 直接返回（重跑不写第二份决议）；
    「决议已写、改判未达」的重跑也由 _recorded_reclassify_decision 去重，
    存原决议不写第二份。**判据与臂一同规，全在锁内**（第 12/13 轮 A 谱系 P2）：
    本函数不触网，故整个「读现状 → 定夺 → 写决议 → 改台账」都在 `_single_instance`
    里，锁外一次状态都不读——函数顶那句早退读的是旧快照（另一个进程可能刚做完
    同一条改判，锁内干跑会命中 0 行报「改判不可能达成」，实情是**已经改好了**；
    别人把行推进别的类时，旧快照报的也是过时的拒因）。
    审计先于落库（同 reclassify 的 P2 收口）：决议写失败则改判未发生；
    store 前置预检（completed/观测/分母）也先于决议——保证「决议写成功 ⇒
    改判必可达」，不留孤儿决议（duplicate_alpha 的 failed attempt 无观测行，
    若先写决议再撞前置校验，孤儿会随重试累积）。
    """
    require_human_decision(decided_by, note)  # 写决议之前：空白留痕 ⇒ 孤儿决议
    root = paths.run_root()
    # 「读现状 → 写决议 → 改台账」整体进单实例锁（评审 P2：无闸时两个并发进程都判
    # 「未记录」，各写一份不同时间戳的决议，随后只有一份兑现，留下未兑现的重复审计
    # 行）。复用 run/resume/resolve 的同一把锁——两条路径都写 outcomes，本就该互斥。
    with _single_instance(root):
        # 锁内三问（判据全在这里，理由同臂一）：①行在不在、在不在可改判的源类？
        # ②已在目标类？③在案决议在不在？
        current = store.get_outcome(attempt_id)
        if current is None:
            raise ValueError(
                f"attempt 无 outcome（先跑 run/resume 完成分类）：{attempt_id}"
            )
        if current["outcome_class"] == OutcomeClass.EFFECTIVE_NEGATIVE:
            return _reclassify_report(
                root,
                attempt_id,
                "no_value",
                "effective_negative",
                outcome="effective_negative",
                already=True,
                wrote=None,  # 本次没走到写决议那一步
            )
        if current["outcome_class"] != OutcomeClass.NO_VALUE:
            raise ValueError(f"只可从 no_value 改判（当前 {current['outcome_class']}）")
        store.precheck_reclassify_to_effective_negative(attempt_id)
        # 同臂一：决议之前先让数据库干跑一遍这条改判（人话前置只覆盖「completed/
        # 观测行在/分母」三条判据，后态约束一律由干跑兜住）
        store.assert_reclassify_to_effective_negative_reachable(attempt_id)
        wrote = _write_reclassify_decision_once(
            root,
            attempt_id,
            {
                "event": HUMAN_RECLASSIFY_EVENT,
                "from": "no_value",
                "to": "effective_negative",
                "decided_by": decided_by,
                "note": note,
                "evidenced_at": now_rfc3339(),
                # 不重拉取证：check 原文在 outcome 行内（no_value 落账时已取证）
            },
        )
        store.reclassify_to_effective_negative(
            attempt_id,
            decided_by=decided_by,
            note=note,
            decision_effect=EFFECTIVE_NEGATIVE_DECISION,  # 与分类器落账同源常量
        )
    return _reclassify_report(
        root,
        attempt_id,
        "no_value",
        "effective_negative",
        outcome="effective_negative",
        already=False,
        wrote=wrote,
    )


# ---- resume：只 GET 不 POST ----


def resume(store: Store, client: WQClient | None) -> list[dict[str, Any]]:
    """run --resume：续查 submitted（GET 同一 Location）、submitting 残留转
    ambiguous 待人决议、completed/failed 无 outcome 的补分类/补账。绝不 POST。

    client 可为 None（凭据缺失/被撤销时本地恢复仍可用）：需要网络的行
    （submitted 续查、completed 补分类的 Check 拉取）记为跳过，本地行
    （submitting→ambiguous、failed 孤儿补账）照常推进。
    逐行捕获网络错误继续下一行——排序靠前的行持续故障不能饿死整个队列。
    """
    root = paths.run_root()
    with _single_instance(root):
        return _resume_locked(store, client)


def _resume_locked(store: Store, client: WQClient | None) -> list[dict[str, Any]]:
    """resume 的锁内实现（锁在 resume 里拿）。"""
    root = paths.run_root()
    results: list[dict[str, Any]] = []
    for row in store.list_inflight():
        aid = row["attempt_id"]
        if row["status"] == "submitting":
            # 残留 = 进程死在 POST 途中，副作用不明：只许 →ambiguous 人决议
            store.set_attempt_status(
                aid,
                AttemptStatus.AMBIGUOUS,
                expected=AttemptStatus.SUBMITTING,
                error="interrupted_during_post",
            )
            results.append(
                {"attempt_id": aid, "action": "转 ambiguous（POST 中断，待人决议）"}
            )
        elif row["status"] == "ambiguous":
            results.append(
                {
                    "attempt_id": aid,
                    "action": "ambiguous 待决议：attempt resolve <id>"
                    " --simulation-id X | --lost",
                }
            )
        elif row["status"] == "submitted":
            if row["location_rejected"] or not row["remote_location"]:
                results.append(
                    {
                        "attempt_id": aid,
                        "action": "Location 坏行（白名单外）——"
                        "人查平台后 attempt resolve <id> --lost",
                    }
                )
                continue
            if client is None:
                results.append(
                    {
                        "attempt_id": aid,
                        "action": "跳过续查（无凭据）——补凭据后再 resume",
                    }
                )
                continue
            try:
                results.append(_drive_submitted(store, client, aid, root))
            except (ValueError, WQError) as exc:
                results.append({"attempt_id": aid, "action": f"续查未完成：{exc}"})
    for aid in store.completed_without_outcome():
        if client is None:
            results.append(
                {"attempt_id": aid, "action": "跳过补分类（无凭据）——补凭据后再 resume"}
            )
            continue
        try:
            results.append(classify_attempt(store, client, aid, root))
        except (ValueError, WQError) as exc:
            results.append({"attempt_id": aid, "action": f"补分类未完成：{exc}"})
    # failed 孤儿（fail_with_outcome 之前的旧账/绕过路径）：幂等补账收口。
    # evidence_origin 一律 local_executor——恢复路径的证据是「本地台账推断」，
    # 按 error 文本前缀猜 wq_brain 会让人以命名伪造平台 provenance
    for row in store.failed_without_outcome():
        aid, err = row["attempt_id"], row["error"] or "unknown_failure"
        store.record_outcome(
            _operational_outcome_dict(
                aid,
                simulation_status=SimulationStatus.NOT_COMPLETED,
                evidence=f"recovered_orphan:{err}",
                evidence_origin="local_executor",
            )
        )
        results.append(
            {"attempt_id": aid, "action": "failed 孤儿已补账 operational_error"}
        )
    return results


# ---- attempt resolve：人查平台后的两条决议 ----


def resolve(
    store: Store,
    client: WQClient | None,
    attempt_id: str,
    *,
    simulation_id: str | None = None,
    lost: bool = False,
) -> dict[str, Any]:
    """ambiguous/submitted 的人工决议：--simulation-id 补登续跑 / --lost 关账。

    lost = 本地无法确认副作用：预算已消耗不返还（消耗事件不回滚），
    落 operational_error、evidence_origin=local_executor（本地状态推断，非平台
    原文）。lost 不触网——client 可为 None（凭据被撤销也能关账）。
    """
    with _single_instance(paths.run_root()):
        return _resolve_locked(
            store, client, attempt_id, simulation_id=simulation_id, lost=lost
        )


def _resolve_locked(
    store: Store,
    client: WQClient | None,
    attempt_id: str,
    *,
    simulation_id: str | None,
    lost: bool,
) -> dict[str, Any]:
    """resolve 的锁内实现（锁在 resolve 里拿）。"""
    row = store.get_attempt(attempt_id)
    if row is None:
        raise ValueError(f"attempt 不存在：{attempt_id}")
    if bool(simulation_id) == bool(lost):
        raise ValueError("必须二选一：--simulation-id <id> 或 --lost")
    if simulation_id is not None and row["status"] != "ambiguous":
        # 补登走 ambiguous→submitted 迁移；submitted 已有 Location，状态机无
        # submitted→submitted（自迁移不是迁移），坏 Location 的 submitted 走 --lost
        raise ValueError(
            f"--simulation-id 只处理 ambiguous（当前 {row['status']}；"
            "submitted 已有 Location，坏行走 --lost）"
        )
    if row["status"] not in ("ambiguous", "submitted"):
        raise ValueError(f"resolve 只处理 ambiguous/submitted（当前 {row['status']}）")
    root = paths.run_root()

    if simulation_id is not None:
        if not valid_remote_id(simulation_id):
            raise ValueError("simulation_id 必须满足 ^[A-Za-z0-9_-]{1,64}$ 且非占位词")
        if client is None:
            raise ValueError("补登续跑需要网络（续查同一 Location）——补凭据后再试")
        # Location 从决议给的 sim id 构造（当前会话端点，与台账白名单同闸）
        location = f"{client.base_url}/simulations/{simulation_id}"
        store.set_attempt_status(
            attempt_id,
            AttemptStatus.SUBMITTED,
            expected=AttemptStatus(row["status"]),
            remote_location=location,
            simulation_id=simulation_id,
        )
        return _drive_submitted(store, client, attempt_id, root)

    store.fail_with_outcome(
        attempt_id,
        expected=AttemptStatus(row["status"]),
        error="ambiguous_resolved_lost",
        outcome=_operational_outcome_dict(
            attempt_id,
            simulation_status=SimulationStatus.NOT_COMPLETED,
            evidence="ambiguous_resolved_lost",
            evidence_origin="local_executor",
        ),
    )
    return {
        "attempt_id": attempt_id,
        "outcome": "operational_error",
        "resolved": "lost",
    }
