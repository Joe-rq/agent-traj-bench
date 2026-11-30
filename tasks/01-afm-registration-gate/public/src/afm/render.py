"""档案渲染：确认后的台账事实 → 认可因子档案（判定卡 + 九节正文）。

档案是人手为界的产物：系统渲染技术骨架（每一行可追溯到台账行），维护者
可改正文的判断性内容；判定卡字段=事实，改事实须走台账（重新确认）。
表达式本体与原始响应不进档案（state/run/ 永不入库）——正文只给引用。
"""

import hashlib
import json
import os
import pathlib
import re

from . import paths, safeio
from .dossier import render_archive
from .models import PRIMARY_METRIC, SCHEMA_VERSION
from .storage import Store

# WQ 平台 UI（人核对 pending 清单与档案用；API 域名另在 wq_client）
WQ_UI_ALPHA_URL = "https://platform.worldquantbrain.com/alpha/"

_FACTORS_DIR = "factors"


def record_id_of(alpha_id: str) -> str:
    """record_id 生产单源：wqv1-a-<小写>-<完整 sha256>。

    - 契约 = wqv1-[a-z0-9._-]+ 且首字符 [a-z0-9]（check.sh 正则双约束）：
      远端 ID 允许 _/- 开头（_ABC 合法），固定 a- 前缀段保合法；
    - 小写化会把 AbC/aBc 压成同一下落（staging 同路径互相楔死）——追加原始
      形态哈希区分，且必须完整 64 hex：8 位短哈希（32 bit）可构造碰撞对
      （两个真实合法 Alpha 同 record_id，第二个确认后撞「不覆盖」且不可逆）。
    """
    return f"wqv1-a-{alpha_id.lower()}-{hashlib.sha256(alpha_id.encode()).hexdigest()}"


def _next_archive_no(repo_root: pathlib.Path) -> int:
    """factors/ 下 NNN_*.md 的下一号（流水编号永不重排，只增不减）。"""
    best = 0
    if (repo_root / _FACTORS_DIR).is_dir():
        for p in (repo_root / _FACTORS_DIR).iterdir():
            m = re.fullmatch(r"([0-9]{3})_.+\.md", p.name)
            if m:
                best = max(best, int(m.group(1)))
    return best + 1


def _submission_history(submissions: list[dict[str, object]]) -> str:
    """平台 Submit 记账段（issue #96 写/落）。无记账返回空串——存量档案字节不变。

    每行带人证取证时间（平台状态有时间性，见 memory wq-platform-behavior-map）
    与 --verify 的平台核验摘要；evidence/submitted_by 落行前已过 Cc+PATTERNS
    双闸（CLI 预检 + storage._text_gate）。

    platform_evidence 解析**容错**（双谱系轮 1 B-P1-1）：行是 append-only（触发器
    禁改删），坏行不可修——渲染层 loud fail 等于把该 Alpha 的档案永久炸死。
    存储决策强加给读侧的契约是「坏行也要画出来」：解析失败渲染成可见的
    损坏占位（数据损坏本身显形在档案里，不是静默吞掉——台账原文仍可查）。
    """
    if not submissions:
        return ""
    parts = ["\n平台 Submit 记账："]
    for s in submissions:
        line = (
            f"{s['evidenced_at']} 由 {s['submitted_by']}记 {s['state']}"
            f"（证据：{s['evidence']}；记账 {s['recorded_at']}）"
        )
        if s.get("verified_at"):
            status = "INVALID_JSON"
            if s["platform_evidence"]:
                try:
                    pe = json.loads(s["platform_evidence"])
                    status = (
                        str(pe.get("status"))
                        if isinstance(pe, dict)
                        else "INVALID_JSON"
                    )
                except ValueError:
                    pass  # 坏行占位：append-only 不可修，损坏要可见不能炸渲染
            line += f"；平台核验 status={status}@{s['verified_at']}"
        parts.append(line + "。")
    return "\n".join(parts)


def _split_sections(text: str) -> tuple[str, list[str], dict[str, str]]:
    """档案文本 → (前缀=判定卡+标题, 段名有序列表, {段名: 段落原文})。

    段名不含 '## ' 前缀；段体延伸到下一个二级标题。九段标题由 check.sh
    两侧钉死（缺段过不了闸），已过闸的现存档案恒可按此切分。
    有序列表暴露重复段名（dict 会 last-wins 吞掉前一份——结构断言要用）。
    """
    parts = re.split(r"(?m)^(## .+)$", text)
    names: list[str] = []
    out: dict[str, str] = {}
    for i in range(1, len(parts), 2):
        name = parts[i][3:].strip()
        names.append(name)
        out[name] = parts[i] + parts[i + 1]
    return parts[0], names, out


def _merge_preserving_human(existing: str, fresh: str) -> str:
    """台账前移重渲染的人手编辑保留合并（issue #96 写/落，staging/发布共用单源）。

    段归属判据是数据（dossier.LEDGER_OWNED_SECTIONS）：判定卡（前缀）与台账
    所有的段取 fresh——改事实须走台账；其余正文段是维护者判断内容的落点
    （模块 docstring：可改正文的判断性内容）→ 现存优先。未编辑档案的合并
    结果与 fresh 逐字节一致（其余段不随提交记账变，变的只有 active 字段与
    状态历史段）。

    **结构断言先于合并**（boundary 评审 P2-1）：切分不感知代码围栏，而
    check.sh 感知——手编追加的额外二级段、围栏内列 0 的 `## `、重复段名都
    过得了闸但会被合并静默丢。这类结构一律 loud fail 拒合并（宁可停也不
    吞人工内容），人工核对后按九段规范重排再重渲染。
    """
    from .dossier import ARCHIVE_SECTIONS, LEDGER_OWNED_SECTIONS

    fresh_prefix, _fn, fresh_secs = _split_sections(fresh)
    _old_prefix, old_names, old_secs = _split_sections(existing)
    extra = [n for n in old_names if n not in ARCHIVE_SECTIONS]
    dupes = {n for n in old_names if old_names.count(n) > 1}
    if extra or dupes:
        raise ValueError(
            "现存档案结构超出九段规范（追加段/围栏内标题/重复段名会被人手保留"
            f"合并静默吞掉）——不合并，人工核对后重排：额外段 {extra or '无'}，"
            f"重复段 {sorted(dupes) or '无'}"
        )
    merged = fresh_prefix
    for name in ARCHIVE_SECTIONS:
        if name in LEDGER_OWNED_SECTIONS or name not in old_secs:
            merged += fresh_secs[name]
        else:
            merged += old_secs[name]
    return merged


def _gated_advance(
    target: pathlib.Path,
    fresh: str,
    *,
    existing: bytes,
    release: bool,
    gate_merged: bool,
    label: str,
    hint: str,
) -> tuple[str, bool]:
    """受闸前移替换骨架（staging 与 factors 两侧共用单源）。

    序列（一处回答）：同新字节或合并后不变 → 幂等（不闸不写，盘未动）→
    解码守卫 → 人手保留合并（带结构断言）→ 现存过闸（「预期变更 vs 损坏」
    的分界线：半文件/人工改动过不了闸 → 拒，宁可停也不吞）→（gate_merged
    时合并结果也过闸——发布层双闸）→ **落点复检** → 原子替换。
    返回 (最终文本, 是否发生了替换)。首发不在本骨架（staging 裸写 /
    factors 走 no-clobber，语义不同）。
    """
    if existing == fresh.encode("utf-8"):
        return fresh, False
    try:
        existing_text = existing.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"{label}档案不是合法 UTF-8（疑被人工改动）——不覆盖，{hint}：{target}"
        ) from exc
    merged = _merge_preserving_human(existing_text, fresh)
    if merged == existing_text:
        # 合并不变：人手编辑已含新事实，无需动盘。但发布层（gate_merged）仍须
        # 验现存——否则「手编正文塞进负例词 + 台账未变」的重发布会谎报幂等，
        # 坏档案留在 factors/ 里绕过闸（双谱系轮 2 A-P1）。staging 不闸：它的
        # 闸只是替换分界线，不动盘就无需判
        if gate_merged and _archive_gate_rc(existing_text, release=release) != 0:
            raise ValueError(
                f"{label}档案未过档案闸（疑半文件/人工改动）——不覆盖，{hint}：{target}"
            )
        return existing_text, False
    if _archive_gate_rc(existing_text, release=release) != 0:
        raise ValueError(
            f"{label}档案未过档案闸（疑半文件/人工改动）——不覆盖，{hint}：{target}"
        )
    if gate_merged and _archive_gate_rc(merged, release=release) != 0:
        raise ValueError(f"合并结果未过档案闸——不发布：{target}")
    # 落点复检（TOCTOU 收窄，concurrency 评审 P2-1/2）：闸跑的是 read 时点的
    # 字节，闸期间落点被人工编辑/并发替换 → 本进程会用陈旧 merge base 覆盖
    # 它——这正是「宁可停也不吞」要防的。复检不等 → loud fail 请重跑。
    # ⚠️ 残余窗口（双谱系轮 2 A-P2，挂账）：复检到 replace 的微秒间隙仍非
    # 原子 CAS——真原子需进程间锁包住全段（publish 内嵌 render 会与自身
    # flock 嵌套死锁）或条件 rename（POSIX 无）；窗口已从秒级收到微秒级、
    # 双方字节都过双闸、git 可恢复，按威胁模型挂账
    if safeio.read_no_follow(target) != existing:
        raise ValueError(
            f"{label}档案在过闸期间被改动（人工/并发）——不覆盖，请重跑：{target}"
        )
    safeio.replace_atomic(target, merged.encode("utf-8"))
    return merged, True


def _write_staging_advance(target: pathlib.Path, text: str) -> str:
    """staging 写入：不存在→原子写；同内容幂等；不同→受闸前移（普通闸）。

    台账前移（submit 记账，#96）是**预期**变更源，重渲染必须能落；分界线与
    替换序列在 _gated_advance（staging 不闸合并结果——下游 publish/_render_and_gate
    会闸）。返回最终落盘文本（可能经合并）。

    并发首写竞态（双谱系轮 1 A-2）：publish_no_clobber 败者不能谎报「已写入
    我的内容」——按已存在走合并路径（对家内容即现存），返回值恒为真落盘意图。
    """
    existing = safeio.read_no_follow(target)
    if existing is None:
        if safeio.publish_no_clobber(target, text.encode("utf-8")):
            return text
        existing = safeio.read_no_follow(target)
        if existing is None:  # 落点刚出现又消失的竞态
            raise ValueError(f"staging 落点刚出现又消失，请重跑：{target}")
    final, _changed = _gated_advance(
        target,
        text,
        existing=existing,
        release=False,
        gate_merged=False,
        label="staging",
        hint="人工核对后删除重渲染",
    )
    return final


def render_confirmed(
    store: Store, alpha_id: str, confirmation_id: str
) -> tuple[pathlib.Path, str, str]:
    """按确认后的台账渲染档案（恒写 staging，state/run/dossiers/）。

    返回 (路径, 档案文本, 状态说明)。staging 写入语义（#96 写/落起）：同内容
    幂等；内容不同 = 台账前移（submit 记账）或人手编辑——现存过档案闸才做
    人手保留合并替换，半文件/垃圾内容仍拒（恢复：删除后重渲染）。
    发布进 factors/ 只走 publish_archive（带 source 与 release 闸的
    唯一原语）——不提供无约束的 publish 开关。
    """
    outcome = store.get_outcome_by_alpha(alpha_id)
    if outcome is None or outcome["outcome_class"] != "recognized_factor":
        raise ValueError(f"Alpha {alpha_id} 不是已确认的认可因子（渲染拒绝）")
    attempt = store.get_attempt(outcome["attempt_id"])
    plan_row = store.get_plan(attempt["plan_id"])
    grant = store.get_grant(plan_row["grant_id"])
    obs = store.get_observation_by_attempt(attempt["attempt_id"])
    confirmation = store.get_confirmation(outcome["outcome_id"])
    if confirmation is None or confirmation["confirmation_id"] != confirmation_id:
        raise ValueError(f"确认记录缺失或不符（库损坏）：{confirmation_id}")
    submissions = store.list_submissions_by_alpha(alpha_id)

    counts = bool(outcome["counts_as_success"])
    settings = json.loads(plan_row["sim_settings"])
    metrics = json.loads(outcome["metrics"]) if outcome["metrics"] else {}
    checks = json.loads(outcome["checks"]) if outcome["checks"] else []
    source = plan_row["source"]
    obs_id = obs["obs_id"]

    fields = {
        "schema_version": SCHEMA_VERSION,
        "record_id": record_id_of(alpha_id),
        "outcome_class": outcome["outcome_class"],
        "counts_as_success": counts,
        "primary_metric": PRIMARY_METRIC,
        "region": settings["region"],
        "universe": settings["universe"],
        "delay": settings["delay"],
        # 契约：recognized 的 ready_to_submit 恒 true（确认=可提交）；
        # replay 豁免只在 counts_as_success（check.sh:387 与 dossier 矩阵同规则）。
        # active 是下游指标：唯一来源 = submit 记账的 active 行（issue #96 写/落），
        # 不动主指标；无记账恒 false（存量档案字节不变的锚）
        "ready_to_submit": True,
        "active": any(s["state"] == "active" for s in submissions),
        "human_confirmation": "confirmed",
        "evidence_origin": outcome["evidence_origin"],
        "simulation_status": outcome["simulation_status"],
        "check_status": outcome["check_status"],
        "correlation_status": outcome["correlation_status"],
        "audit_status": outcome["audit_status"],
        "research_denominator": outcome["research_denominator"],
        "decision_effect": "promote_to_factors",  # check.sh 钉死 recognized 值
        "plan_id": attempt["plan_id"],
        "grant_id": plan_row["grant_id"],
        "attempt_id": attempt["attempt_id"],
        "wq_alpha_id": alpha_id,
        "raw_observation_ref": obs_id,
        "operational_evidence": "none",
        "evidence_captured_at": obs["captured_at"],
        "candidate_source": source,
        "confirmation_ref": confirmation_id,
        "confirmed_alpha_id": alpha_id,
        "confirmed_evidence_ref": obs_id,
    }

    root = paths.run_root()
    title = (
        f"认可因子档案 · WQ Alpha {alpha_id}"
        if counts
        else f"管道验证档案（replay，不计新挖因子） · WQ Alpha {alpha_id}"
    )
    sections = {
        "一句话结论": (
            f"{'generated 候选' if counts else 'replay 候选'}经 WQ 平台完整验证"
            f"（Check/相关性/审计全过），{confirmation['confirmed_at']} 由"
            f"{confirmation['confirmed_by']}人工确认。"
            + (
                "计入本轮新增有效因子。"
                if counts
                else "这是管道验证回放：counts_as_success 恒 false，发布门恒拒，不计新挖因子。"
            )
        ),
        "假设与经济逻辑": (
            f"候选来源 {source}，出处 {plan_row['origin_ref'] or '（replay-select 登记）'}。"
            "假设与经济逻辑的判断性论述由维护者在本文档维护；"
            "此处不改写平台证据，只引用。"
        ),
        "表达式与数据": (
            f"表达式住 state/run/candidates/{plan_row['candidate_id']}.yaml"
            "（gitignored，永不入库）；档案只留内容哈希引用。"
            f"模拟设置（归一化快照）：{plan_row['sim_settings']}。"
            f"验收门槛（plan 快照）：{plan_row['gates']}。"
        ),
        "不可变计划与授权": (
            f"plan {attempt['plan_id']}（内容哈希身份，不可变）；"
            f"授权 {plan_row['grant_id']}（授权人 {grant['authorized_by']}，"
            f"额度 {grant['max_simulations']}，时限至 {grant['not_after'] or '未设'}）。"
            f"本 attempt 预算消耗时点 {attempt['consumed_at']}（进 submitting 即预占，单调不返还）。"
        ),
        "WQ 原始观测与指标": (
            f"原始观测 {obs_id}.json（canonical JSON，内容寻址，"
            f"抓取于 {obs['captured_at']}）；指标快照：\n\n" + _metrics_table(metrics)
        ),
        "Check、稳健性与相关性": (
            "平台 Check 结论（平台权威，本地不估算）：\n\n"
            + _checks_table(checks)
            + f"\n\n人工核对入口：{WQ_UI_ALPHA_URL}{alpha_id}"
        ),
        "分类依据与决策影响": (
            f"三门结论：check={outcome['check_status']}，"
            f"correlation={outcome['correlation_status']}，audit={outcome['audit_status']}"
            f"（分类器 {outcome['classifier_version']}，{outcome['classified_at']} 落账）。"
            "决策路径：观测→Check→相关性→审计全过 → pending → 人工确认晋升"
            " recognized_factor；确认绑定事实链（Alpha/观测/attempt）原子落账。"
        ),
        "人工确认与状态历史": (
            f"{confirmation['confirmed_at']} 由 {confirmation['confirmed_by']}确认"
            f"（confirmation {confirmation_id}）。明确反馈：{confirmation['feedback']}。\n"
            f"attempt 状态历史：created → submitting（{attempt['consumed_at']} 预算预占）"
            f" → submitted（{attempt['submitted_at']}）→ completed"
            f"（{attempt['completed_at']}，观测同事务落盘）。"
            + _submission_history(submissions)
        ),
        "来源链": (
            f"candidate {plan_row['candidate_id']}（{source}）\n"
            f"plan {attempt['plan_id']}\n"
            f"grant {plan_row['grant_id']}\n"
            f"attempt {attempt['attempt_id']}\n"
            f"observation {obs_id}\n"
            f"outcome {outcome['outcome_id']}\n"
            f"confirmation {confirmation_id}"
        ),
    }
    text = render_archive(fields, title, sections)
    # staging（state/run/dossiers/，gitignored）：replay 的最终归宿，
    # generated 的发布前落点——确认事务与文件发布不能跨存储原子化，
    # 先 staging 过 release 闸再发布，factors/ 里只有已验档案。
    # 台账前移（submit 记账）时现存内容不同：人手保留合并后替换
    target = root / "dossiers" / f"{fields['record_id']}.md"
    final_text = _write_staging_advance(target, text)
    return target, final_text, f"档案已渲染（staging）：{target}"


CHECK_SH = (
    pathlib.Path(__file__).resolve().parents[2]
    / "factors"
    / "wq-v1-reference"
    / "check.sh"
)


def run_check_sh(paths: list[pathlib.Path], *, release: bool):
    """跑 check.sh（check.sh 在哪 + 怎么调用的唯一回答处；cli._shared 复用）。

    直接传文件路径（不接受调用方转述的 rc——闸必须绑住真实文件）。
    timeout：check.sh 卡死（畸形输入死循环等）不该挂死整个 afm 命令。"""
    import subprocess

    argv = ["bash", str(CHECK_SH)] + (["--release"] if release else [])
    argv += [str(p) for p in paths]
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, check=False, timeout=60
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("档案闸超时（check.sh 60s 未返回）——不发布/不替换") from exc


def _archive_gate_rc(text: str, *, release: bool) -> int:
    """对给定字节跑 check.sh——档案闸判定的唯一回答处。

    跑在 safeio.staged_write 的**安全写出的临时副本**上（不跟随 symlink、
    退出即清），check.sh 闸的自始至终是我方字节。副本统一落 gitignored 的
    state/run/dossiers/（受 git 跟踪的 factors/ 里不留闸窗口垃圾）。
    两类调用方共用：发布闸（--release）与普通档案闸（staging 前移的分界线）。
    """
    gate_dir = paths.run_root() / "dossiers"
    gate_dir.mkdir(parents=True, exist_ok=True)
    gate_copy = gate_dir / f".gate-{os.getpid()}"
    with safeio.staged_write(gate_copy, text.encode("utf-8")) as (path, _w):
        return run_check_sh([path], release=release).returncode


def publish_archive(
    store: Store, alpha_id: str, confirmation_id: str
) -> tuple[pathlib.Path, str]:
    """把已确认档案发布进 factors/——发布的唯一原语，自带两道闸：

    - source 必须 generated（replay 是管道验证，永不进 factors/）；
    - 自行对**即将发布的字节**跑 check.sh --release（不接受调用方传入的
      裸 rc——整数谁都能给 0，闸必须绑住真实文件）。
    同 Alpha 幂等命中同一编号（编号一变引用就断）。

    已发布档案的**受闸替换**（issue #96 写/落，D1 拍板）：台账前移（submit
    记 active）会让渲染的字节变化——先做**人手保留合并**（factors 现存的判断
    正文优先，判定卡与状态历史段取新渲染），合并结果与**现存字节都过闸**才
    原子替换；人工改坏的现存文件过不了闸，loud fail 报人工处理（宁可停也不
    静默吞人工改动）；字节相同走幂等。首发仍走 no-clobber（内容不同即拒）。
    """
    outcome = store.get_outcome_by_alpha(alpha_id)
    if outcome is None or outcome["outcome_class"] != "recognized_factor":
        raise ValueError(f"Alpha {alpha_id} 不是已确认的认可因子（发布拒绝）")
    from . import executor as _executor

    _executor._assert_observation_intact(store, outcome["attempt_id"])
    plan_row = store.get_plan(store.get_attempt(outcome["attempt_id"])["plan_id"])
    if plan_row["source"] != "generated":
        raise ValueError(
            f"replay 档案不发布进 factors/（管道验证不是新因子）：{alpha_id}"
        )
    confirmation = store.get_confirmation(outcome["outcome_id"])
    if confirmation is None or confirmation["confirmation_id"] != confirmation_id:
        raise ValueError(f"确认记录缺失或不符（库损坏）：{confirmation_id}")
    # 闸与发布用同一份**内存字节**（render_confirmed 的返回值——写入方亲自
    # 报告的真内容，含并发竞态后的合并结果）：不再从盘上 read_text 回读——
    # 回读会跟随 symlink（双谱系轮 1 A-1），且闸返回后才读会留「验 A 发 B」窗口
    _staging, text, _status = render_confirmed(store, alpha_id, confirmation_id)
    repo = paths.repo_root()
    factors = repo / _FACTORS_DIR
    factors.mkdir(parents=True, exist_ok=True)
    # 编号唯一：分配后若发现同号已挂别的 Alpha（并发窗口），递增到空号再试
    no = _next_archive_no(repo)
    while True:
        clash = [
            p
            for p in factors.glob(f"{no:03d}_*.md")
            if p.name != f"{no:03d}_wq-alpha-{alpha_id}.md"
        ]
        if not clash:
            break
        no += 1
    existing = sorted(factors.glob(f"[0-9][0-9][0-9]_wq-alpha-{alpha_id}.md"))
    target = existing[0] if existing else factors / f"{no:03d}_wq-alpha-{alpha_id}.md"
    # 首发与「列出后又消失」的竞态同路（read_no_follow 对缺失返回 None）：
    # 过 release 闸才 no-clobber 写——内容不同即拒（首发没有可合并的过去）
    current = safeio.read_no_follow(target)
    if current is None:
        if _archive_gate_rc(text, release=True) != 0:
            raise ValueError("发布闸未过（check.sh --release）——不发布")
        _atomic_write_or_compare(target, text)
        return target, f"档案已发布：{target}"
    # 已发布：受闸前移替换（双闸 + 人手保留合并），序列在 _gated_advance 单源
    _final, changed = _gated_advance(
        target,
        text,
        existing=current,
        release=True,
        gate_merged=True,
        label="已发布",
        hint="人工核对 git 后处理",
    )
    if not changed:
        return target, f"档案已是当前内容（幂等）：{target}"
    return target, f"档案已重发布（受闸替换，台账前移，人手编辑保留）：{target}"


def _atomic_write_or_compare(target: pathlib.Path, text: str) -> None:
    """原子 no-clobber 发布——目标出现在检查与写入之间（人工/并发进程）不会覆盖，
    且最终路径上永远不出现半文件。已存在则逐字节比对：同内容幂等，不同内容
    loud fail（档案是经人手的原件，不可弃）。

    ⚠️ **读取侧也走 `safeio.read_no_follow`**：`target.exists()` / `read_bytes()` 会
    **跟随 symlink**——外部文件内容**恰好相等**时，快路径直接 return、发布根本不执行，
    而 `factors/` 里留下的仍是指向仓外的 symlink（**档案没有落地**却报成功）。
    这与写入侧是同一个洞的两端（第 1 轮评审 P1）。

    ⚠️ **不再有「前置快路径」**（第 3 轮 altitude 视角 P2）：原先先 `read_no_follow`
    比一次、不中再走发布 + 读回比对——**同一段判据在同一个函数里逐字出现两次**
    （连错误消息都一字不差），正是本 issue 立论的那个形态（一份判据 × 多份拷贝）。
    删掉它只多一次 tmp 写入（档案发布是低频操作），换来的是「读回比对」这条判据
    在**一处**回答。落盘的原子性与 symlink 防线收在 `safeio`。
    """
    data = text.encode("utf-8")
    if not safeio.publish_no_clobber(target, data):
        existing = safeio.read_no_follow(target)
        if existing is None:  # 竞态：link 失败后文件又被删了，别报成「内容不符」
            raise ValueError(f"档案落点刚出现又消失，请重跑：{target}")
        if existing == data:
            return  # 同内容幂等（并发对家 / 本进程上一次都走这条）
        raise ValueError(
            f"档案已存在且内容不同，不覆盖：{target}（人工核对差异后手动处理）"
        )


def _cell(value: object) -> str:
    """表格单元格：管道转义防注入列；控制字符（Cc 全集，models 单源）拒绝
    （指标与 check 值是平台标量，出现控制序列说明契约漂移——不静默吞）。"""
    from .models import has_control_characters

    text = str(value)
    if has_control_characters(text):
        raise ValueError(f"表格值含控制字符（契约漂移）：{text!r}")
    return text.replace("|", "\\|")


def _metrics_table(metrics: dict[str, object]) -> str:
    if not metrics:
        return "（指标缺失——见 operational_evidence）"
    rows = ["| 指标 | 平台返回 |", "|---|---:|"]
    for key in sorted(metrics):
        rows.append(f"| {_cell(key)} | {_cell(metrics[key])} |")
    return "\n".join(rows)


def _checks_table(checks: list[dict[str, object]]) -> str:
    if not checks:
        return "（无 check 项）"
    rows = ["| 检查项 | 结论 | 限值 | 实测值 |", "|---|---|---|---:|"]
    for item in checks:
        rows.append(
            f"| {_cell(item.get('name', '?'))} | {_cell(item.get('result', '?'))} "
            f"| {_cell(item.get('limit', '—'))} | {_cell(item.get('value', '—'))} |"
        )
    return "\n".join(rows)
