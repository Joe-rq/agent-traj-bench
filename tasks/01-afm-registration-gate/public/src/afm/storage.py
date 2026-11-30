"""SQLite 台账：七表 + 唯一约束 + 消耗事件 + 事务捆多写。

exactly-once 三板斧（机制对齐参考原 storage.py，代码自写）：
1. 内容哈希主键 + 先 SELECT 后 INSERT（重复即返回已存在；不用 INSERT OR IGNORE——
   它会把 CHECK 违规也静默吞掉，约束形同虚设）；
2. atomic() 事务把相互依赖的多写捆成一个全有或全无；
3. 远端标识（simulation_id / wq_alpha_id）部分唯一索引——远端副作用最多归属一个 attempt。

预算消耗是单调事件，不是状态的函数：进入 submitting（预算门通过、即将 POST）那一刻
在同事务里落 attempts.consumed_at（预占即消耗），之后任何状态迁移（包括 failed）都不再
影响它——「消耗不返还」由这条不变量保证，而不是靠投影当前状态（状态会变，事件不回滚）。
预占后 POST 未发出的罕见路径也不释放：多计比少计安全，授权额度由人手填、可向人追加。

事务切分契约（atomic() 不嵌套、事务内禁止网络 IO——把 POST 关进写事务会让写锁被网络
时延持有，且进程死于 POST 后、commit 前会回滚掉 submitting 痕迹，恢复路径误以为未发而
重发 = 双花）。PR3 执行器按此组合：
  create_attempt（commit）→ start_submission（commit：预算门+消耗预占，持久化"即将 POST"）
  → POST 一次（库外）→ 成功 set_attempt_status(SUBMITTED, location)
                     → 不确定 set_attempt_status(AMBIGUOUS)（停下问人）
恢复契约：resume 只 GET 不 POST；submitting 残留只许 →ambiguous（人查平台决议），
绝不许 submitting→重新 POST。在途清单用 list_inflight()。
submitted→failed 只用于平台明确声明的永久失败（ERROR 终态）；瞬时 GET 错误/限流
保持 submitted 等下次 resume 继续轮询同一 Location——不因超时终结。
"""

import contextlib
import os
import pathlib
import sqlite3
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from typing import Any, ClassVar, Self

from .identity import submission_identity
from .models import (
    DECISION_EFFECT_AWAIT_PLATFORM_CONFIRMATION,
    DECISION_EFFECT_BLOCK_RESUBMISSION,
    OBS_ID_RE,
    REMOTE_ID_RULE,
    RFC3339_FORMAT,
    RFC3339_RE,
    AttemptStatus,
    require_human_decision,
    valid_remote_id,
    validate_simulation_location,
)
from .schema import (
    _MIGRATION_14_15,
    _MIGRATION_15_16,
    _MIGRATION_16_17,
    _MIGRATION_19_20,
    _MIGRATION_20_21,
    _MIGRATION_21_22,
    _MIGRATION_22_23,
    _MIGRATION_23_24,
    _PENDING_PRECHECK_COLUMNS,
    _PENDING_REQUIRED,
    _RECLASSIFY_NEGATIVE_UPDATE,
    _RECLASSIFY_PENDING_UPDATE,
    _TERMINAL_TRIGGER_DROP,
    _TERMINAL_TRIGGER_REPLACE,
    DDL,
    USER_VERSION,
)

# 跨 CLI/Store 两道闸的共享文案（双写会漂移——测试锚全句，改动两处必须同步）
MSG_GRANT_NOT_REGISTERED = "授权未登记：{gid}"
MSG_STANDING_ON_PLAN = (
    "常设授权不可直接挂 plan：{gid}（制度授权非额度——先 grant-daily 派生当日行）"
)

# 研究分母 B 口径（issue #23 拍板，2026-09-13）：分母 = 台账列 included
# + 携带实测指标的 operational_error（研究结果实际拿到，check 补档被
# SELF_CORR 懒计算 PENDING 阻塞——#22 实证）。口径在查询端解释，落账原文
# 不动（数据变异要动 DDL 表 CHECK + 不可变触发器，代价与风险不成比例；
# 「有指标进分母」是今天的拍板视角，不是当时的落账事实）。
# 「有指标」= metrics 非空 JSON 对象且非全 null 值（GLOB '*: null*' 排除
# ——canonical_json 落账形态下空 dict 是 '{}'、无指标是 NULL，全 null 值
# dict 是防御位；含 ': null' 的混合形态误挡属保守方向）。
# 两个形态单源成对维护：裸列名版（denominator_counts 用）与带 o. 前缀版
# （collect_from_ledger 多表 JOIN 用）——评审 P2：replace 前缀有列名碰撞
# 窗口，显式两版 + 等价测试锁同步。
DENOMINATOR_B_SQL = (
    "(research_denominator = 'included'"
    " OR (outcome_class = 'operational_error'"
    "     AND metrics IS NOT NULL AND metrics NOT IN ('null', '{}')"
    "     AND metrics NOT GLOB '*: null*'))"
)
DENOMINATOR_B_SQL_O = (
    "(o.research_denominator = 'included'"
    " OR (o.outcome_class = 'operational_error'"
    "     AND o.metrics IS NOT NULL AND o.metrics NOT IN ('null', '{}')"
    "     AND o.metrics NOT GLOB '*: null*'))"
)
# 「手上已知的 alpha 全集」（去重）——**单源**：平台核对的**作用域**（list_alpha_ids）
# 与「还有几条没核对」（design_space.pool_staleness）问的是同一个集合，两处各写一遍
# 就会漂移（一边改了过滤条件、另一边照旧 ⇒ 分母悄悄对不上）。调用方自己加 ORDER BY。
# 取**全量**而非 B 分母的理由见 list_alpha_ids 的 docstring（池子是账号级的）。
KNOWN_ALPHAS_SQL = (
    "SELECT wq_alpha_id FROM attempts"
    " WHERE wq_alpha_id IS NOT NULL AND trim(wq_alpha_id) <> ''"
    " GROUP BY wq_alpha_id"
)
# 「在池」的判据 = 平台状态恰为 ACTIVE。**Python 侧单源**：设计空间的禁区 SQL
# （`_P` 带别名版）、`pool_staleness` 的 ACTIVE 计数（裸版）、`afm pool` 的差集运算、
# 本表 upsert 的单调判断都在问这一件事——各写一遍就会漂移，而漂移的后果正是本 PR
# 要治的那种**静默盲态**（判据改了、差集没跟上 ⇒ 不再响亮报错）。
# 带别名的变体与 DENOMINATOR_B_SQL_O 同款理由：多表 JOIN 里裸列名有碰撞窗口
# （两条 SQL 各自成句 + 等价测试锁同步，不用 replace 拼前缀）。
# ⚠️ **DDL 与 memory 里那两份是第二份文本，且不靠引用消掉**：触发器 WHEN 只收字面量；
# 更要紧的是迁移文本**一经发布即冻结**（旧库重跑的是当年那份），把常量插值进 DDL
# 会让「新库用新值、老库用旧值」而无人察觉——比字面量更坏。所以它的防线是**机器凭证**：
# `test_pool_active_predicate_pins_triggers` 断言**装进库里的** sqlite_master 文本
# 与常量同字（assert_on_installed，不只是模板），与本文件对 DENOMINATOR_B_SQL 的
# 等价测试同族。
POOL_ACTIVE_STATUS = "ACTIVE"
POOL_ACTIVE_SQL = f"platform_status = '{POOL_ACTIVE_STATUS}'"
POOL_ACTIVE_SQL_P = f"p.platform_status = '{POOL_ACTIVE_STATUS}'"


# attempt 状态机迁移表（唯一守卫）：规格 docs/plan/001 状态机节的代码形态
_ALLOWED_TRANSITIONS: dict[AttemptStatus, frozenset[AttemptStatus]] = {
    AttemptStatus.CREATED: frozenset({AttemptStatus.SUBMITTING, AttemptStatus.FAILED}),
    AttemptStatus.SUBMITTING: frozenset(
        {AttemptStatus.SUBMITTED, AttemptStatus.AMBIGUOUS, AttemptStatus.FAILED}
    ),
    AttemptStatus.SUBMITTED: frozenset({AttemptStatus.COMPLETED, AttemptStatus.FAILED}),
    # ambiguous 的两条出口都是人工决议：补登 remote_id 续跑 / 判丢失
    AttemptStatus.AMBIGUOUS: frozenset({AttemptStatus.SUBMITTED, AttemptStatus.FAILED}),
    AttemptStatus.COMPLETED: frozenset(),
    AttemptStatus.FAILED: frozenset(),
}

# 进入这些状态意味着预算已消耗。正常路径 consumed_at 在 start_submission 预占即落；
# 这里的 COALESCE 置位是防御性幂等，实际不可达——状态触发器已保证进提交态必带
# consumed_at，真遇 NULL 时首落触发器会拦（fail-closed）。
_CONSUME_ON_ENTER = frozenset({AttemptStatus.SUBMITTED, AttemptStatus.AMBIGUOUS})

_STATUS_TIMESTAMP = {
    AttemptStatus.SUBMITTED: "submitted_at",
    AttemptStatus.COMPLETED: "completed_at",
    AttemptStatus.FAILED: "failed_at",
}


def _loc_rejected(location: str, *, official_only: bool = True) -> bool:
    """严格版 Location 校验的布尔包装（complete 闸与 list_inflight 过滤用）。"""
    try:
        validate_simulation_location(location, official_only=official_only)
    except ValueError:
        return True
    return False


def _text_gate(value: Any, label: str) -> None:
    """进档案的自由文本闸（登记边界统一调用）：控制字符（Cc 全集）与
    PATTERNS 命中词（TODO/待补等）在登记时就拒——这些值会渲染进认可档案
    正文，确认晋升不可逆后才被 check.sh 全文闸拦下就是永久卡账。"""
    from .dossier import pattern_guard_violations
    from .models import has_control_characters

    text = str(value)
    if has_control_characters(text):
        raise ValueError(f"{label} 含控制字符：拒绝登记")
    hits = pattern_guard_violations(text)
    if hits:
        raise ValueError(f"{label} 命中负例护栏（会卡死档案渲染）：{hits}——拒绝登记")


def now_rfc3339() -> str:
    return datetime.now(UTC).strftime(RFC3339_FORMAT)


def normalize_grant_time(value: Any, label: str) -> str | None:
    """grant 时限归一为 UTC Z 形态落库：混 offset 直接落库会让字符串比较判错过期。

    接受 RFC3339 字符串或 YAML 已解析出的 datetime；必须带时区、秒级精度。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value)
        if not RFC3339_RE.match(text):
            raise ValueError(f"{label} 必须是带时区的 RFC3339 秒级时间：{text!r}")
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None or dt.microsecond:
        raise ValueError(f"{label} 必须带时区且为秒级精度：{value!r}")
    try:
        return dt.astimezone(UTC).strftime(RFC3339_FORMAT)
    except OverflowError as exc:  # 9999 末尾负 offset → UTC 年溢出，与 dossier 同归一
        raise ValueError(f"{label} 归一 UTC 溢出（该时刻不可表示）") from exc


def _require_completed_with_observation(
    conn: sqlite3.Connection, attempt_id: str
) -> None:
    """改判原语共用前置：attempt completed 且观测行在（证据链完整，loud fail）。"""
    row = conn.execute(
        "SELECT a.status FROM attempts a"
        " JOIN observations o ON o.attempt_id = a.attempt_id"
        " WHERE a.attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    if row is None:
        raise ValueError(
            f"改判要求 attempt completed 且观测行在（证据链完整）：{attempt_id}"
        )
    if row["status"] != "completed":
        raise ValueError(f"attempt 非 completed（当前 {row['status']}），不可改判")


def _raise_unless_reclassified(
    conn: sqlite3.Connection, cur: sqlite3.Cursor, attempt_id: str, from_class: str
) -> None:
    """CAS 改判兜底：rowcount==0 → 回查当前类给出 loud fail（含 outcome 缺失）。"""
    if cur.rowcount != 0:
        return
    cur_row = conn.execute(
        "SELECT outcome_class FROM outcomes WHERE attempt_id = ?", (attempt_id,)
    ).fetchone()
    if cur_row is None:
        raise ValueError(f"outcome 不存在：{attempt_id}")
    raise ValueError(f"只可从 {from_class} 改判（当前 {cur_row['outcome_class']}）")


def _precheck_no_value_reclassifiable(
    conn: sqlite3.Connection, attempt_id: str
) -> None:
    """no_value→effective_negative 改判的台账前置（原语与 executor 决议前预检共用，
    同一函数——保证「决议写成功 ⇒ 改判必可达」，审计先于落库不留孤儿决议）。"""
    _require_completed_with_observation(conn, attempt_id)
    out_row = conn.execute(
        "SELECT research_denominator FROM outcomes WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    if out_row is None:
        raise ValueError(f"outcome 不存在：{attempt_id}")
    if out_row["research_denominator"] != "included":
        raise ValueError("no_value 的 research_denominator 必须 included（分母不许动）")


def _reclassify_negative_params(attempt_id: str) -> tuple:
    """臂二改判语句的绑定参数（单源，理由同 _reclassify_pending_params）。
    decision_effect 由 storage 层钉死常量——调用方传什么都不作数。"""
    return (DECISION_EFFECT_BLOCK_RESUBMISSION, attempt_id)


def _reclassify_pending_params(updates: dict[str, Any], attempt_id: str) -> tuple:
    """改判语句的绑定参数（单源）：干跑与真跑必须传同一份，否则「跑通」不作数。
    顺序照 `_RECLASSIFY_PENDING_UPDATE` 的占位符。"""
    return (
        updates["decision_effect"],
        updates["check_status"],
        updates["correlation_status"],
        updates["checks"],
        updates.get("metrics"),
        attempt_id,
    )


def _precheck_reclassify_to_pending(conn: sqlite3.Connection, attempt_id: str) -> None:
    """op_error→pending 改判的台账前置（原语与 executor 决议前预检共用，
    同一函数——保证「决议写成功 ⇒ 改判必可达」）。

    共用前置之外，还要验 pending 后态对**钉死列**的要求：臂只放行
    _ARM_PENDING_MUTABLE，其余列改判后原样保留，OLD 值不达标则 UPDATE 必被
    DDL 跨列 CHECK 拒——先验，不留孤儿决议。覆盖哪些列由
    _PENDING_PRECHECK_COLUMNS 派生，不是手写清单。
    """
    _require_completed_with_observation(conn, attempt_id)
    # 列名拼进 SQL 的是常量（_OUTCOMES_COLUMNS 家族），不是输入；谓词仍走参数绑定
    select_cols = ", ".join(("attempt_id", *_PENDING_PRECHECK_COLUMNS))
    row = conn.execute(
        f"SELECT {select_cols} FROM outcomes WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"outcome 不存在：{attempt_id}")
    stale = [
        f"{col}={row[col]!r}（pending 要求 {_PENDING_REQUIRED[col]!r}）"
        for col in _PENDING_PRECHECK_COLUMNS
        if str(row[col]) != _PENDING_REQUIRED[col]
    ]
    if stale:
        raise ValueError(
            "改判为 pending 后不满足 DDL 契约："
            + "；".join(stale)
            + "——该行是运行故障才落账的（证据来源/仿真状态/审计轨迹由分类时定死，"
            "本通道改不了），平台侧错误请重跑该 attempt 由平台重新取证分类；"
            "「把本地证据行提升为平台证据行」不在本通道授权范围内"
        )


class Store:
    def __init__(self, db_path: pathlib.Path, *, official_only: bool | None = None):
        self.db_path = pathlib.Path(db_path)
        # Location 白名单模式：默认随 AFM_WQ_BASE_URL 推导（与 WQClient 同源同宽——
        # 两处白名单一宽一窄会把 stub 测试卡在台账层，或让生产放宽而不自知）；
        # 显式传值优先（stub 全链测试传 False 放行回环 Location）
        if official_only is None:
            from .models import official_only_from_base_url

            base_url = os.getenv("AFM_WQ_BASE_URL") or "https://api.worldquantbrain.com"
            official_only = official_only_from_base_url(base_url)
        self._official_only = official_only
        self._conn: sqlite3.Connection | None = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            # isolation_level=None：纯 autocommit，事务边界全由 atomic() 显式控制。
            # legacy 模式下裸写会被驱动隐式 BEGIN 且挂起不提交——此后 atomic() 的
            # BEGIN IMMEDIATE 直接炸，或进程结束时挂起的写被静默回滚（无声丢账）。
            # 单写者假设：默认 5s busy timeout，并发写者 loud fail，不重试不排队。
            self._conn = sqlite3.connect(self.db_path, isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys = ON")
            # recursive_triggers：不开时 `INSERT OR REPLACE` 的隐式 DELETE 不触发
            # 行级 no_delete 触发器——append-only 审计表可被整行静默替换
            # （双谱系轮 1 A-4 实证：candidates 同主键 REPLACE 换 sha 成功）。
            # 开启后 REPLACE 的删除臂撞触发器 ABORT，绕过口封死
            self._conn.execute("PRAGMA recursive_triggers = ON")
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # 版本常量已随 DDL 面搬到 schema（issue #115）——值与版本史注释见 schema.USER_VERSION。
    # 类属性名保留：init_schema 分支与测试引用 Store._USER_VERSION。
    # 别名而非字面量：保证与 schema 单源同变（int 不可变，求值即绑定、运行期无漂移）
    # ——写成 _USER_VERSION = 19 会造出第二份真相，改 schema 版本时这里静默落后。
    _USER_VERSION = USER_VERSION

    def _replace_terminal_trigger(self, to_version: int) -> int:
        """换终态触发器到当前单源文本并盖版本章，返回新版本号。

        DROP+CREATE 包进显式事务（codex 评审 P2）：executescript 隐式 COMMIT 会让
        「DROP 已生效、CREATE 未执行」留下 fail-open 窗口（触发器缺失期间终态可被
        裸 SQL 改写）——两条 execute 同事务，kill 在一半则一起回滚，版本章未盖则
        下次重开重跑本段（幂等）。v17→v18 与 v18→v19 都是这一步，只是版本号不同，
        故共用本方法（改一处必 grep 同源 sibling）。
        """
        with self.atomic():
            self.conn.execute(_TERMINAL_TRIGGER_DROP)
            self.conn.execute(_TERMINAL_TRIGGER_REPLACE)
            self.conn.execute(f"PRAGMA user_version = {to_version}")
        return to_version

    def init_schema(self) -> None:
        """建七表与索引。DDL 全 IF NOT EXISTS 自幂等，不走事务——
        executescript 会隐式 COMMIT 挂起事务，包 atomic() 是假包装。

        dev 期策略：版本严格相等，不符即停（删库重建 state/run/ledger.db）；
        真实数据上线后第一次演进前，把「删库重建」换成真正的迁移并递增版本。
        """
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version == self._USER_VERSION:
            return
        if 0 < version < self._USER_VERSION:
            # 链式迁移：从存量版本逐段跑到当前版本（数据全保留——台账已含
            # 真实预算记录后不再删库重建）。未知段落/未来版本仍停。
            applied = version
            while applied < self._USER_VERSION:
                if applied == 14:
                    # v14→v15（issue #8）：trg_outcomes_insert_lifecycle 加
                    # no_value 的 duplicate_alpha 特例
                    self.conn.executescript(_MIGRATION_14_15)
                    applied = 15
                elif applied == 15:
                    # v15→v16（issue #5 收官）：trg_terminal_outcomes_immutable 加
                    # 人决议改判唯一出口（operational_error→pending）
                    self.conn.executescript(_MIGRATION_15_16)
                    applied = 16
                elif applied == 16:
                    # v16→v17（issue #14 日预算闸）：grants 加 kind 列，
                    # 存量行默认 one_shot（数据全保留）。
                    # ALTER 型迁移非幂等（重跑撞 duplicate column），与版本章
                    # 同一显式事务——kill 在两语句间 → 一起回滚，重跑安全；
                    # 不用 executescript（隐式 COMMIT 破坏原子性）。往后再加
                    # ALTER 型迁移照此模式（触发器型 DROP+CREATE 幂等，无需）。
                    with self.atomic():
                        # 并发初始化：另一进程可能在本进程读版本之后已完成迁移——
                        # 锁内重探列存在性，已存在则只补版本章（幂等重入）
                        cols = {
                            r[1] for r in self.conn.execute("PRAGMA table_info(grants)")
                        }
                        if "kind" not in cols:
                            self.conn.execute(_MIGRATION_16_17.strip().rstrip(";"))
                        self.conn.execute("PRAGMA user_version = 17")
                    applied = 17
                elif applied == 17:
                    # v17→v18（issue #57 缺口二）：trg_terminal_outcomes_immutable 加
                    # 人决议改判第二出口（no_value→effective_negative）。
                    applied = self._replace_terminal_trigger(18)
                elif applied == 18:
                    # v18→v19：同一条 DROP+CREATE，换的是臂的写法——正列举（列
                    # 「必须相等」的字段清单，结构上不可能完备，两轮评审各点出一个
                    # 漏格字段）换成反列举（只列允许改动的列，其余由构造钉死）。
                    # 已被本分支迁到 v18 的库靠这一步追上新写法（改旧段对它们无效）。
                    applied = self._replace_terminal_trigger(19)
                elif applied == 19:
                    # v19→v20（issue #96 写/落）：submissions 表 + 触发器——
                    # 全 CREATE IF NOT EXISTS 幂等，直接跑（无 DROP 替换需求）
                    self.conn.executescript(_MIGRATION_19_20)
                    applied = 20
                elif applied == 20:
                    # v20→v21（issue #135 下半场）：pool_members 平台在池核对层
                    # ——同 19→20 形态，全 CREATE IF NOT EXISTS 幂等
                    self.conn.executescript(_MIGRATION_20_21)
                    applied = 21
                elif applied == 21:
                    # v21→v22：补 pool_members 的 BEFORE DELETE 兜底（REPLACE 的隐式
                    # DELETE 能整行换掉 ACTIVE 行，BEFORE UPDATE 管不着）——单条
                    # CREATE TRIGGER IF NOT EXISTS 幂等
                    self.conn.executescript(_MIGRATION_21_22)
                    applied = 22
                elif applied == 22:
                    # v22→v23：补 BEFORE INSERT——把「ACTIVE 不可逆」从**连接级**
                    # （BEFORE DELETE 要靠 `PRAGMA recursive_triggers`）提到**库级**，
                    # 裸 sqlite3 连接上的 REPLACE 也拦得住
                    self.conn.executescript(_MIGRATION_22_23)
                    applied = 23
                elif applied == 23:
                    # v23→v24：补 BEFORE UPDATE「主键不许改写」——`UPDATE OR REPLACE`
                    # 换键能顶掉另一行（含 ACTIVE 行），前三臂恰好都不成立
                    self.conn.executescript(_MIGRATION_23_24)
                    applied = 24
                else:
                    raise SystemExit(
                        f"台账 user_version={applied} 无迁移路径至"
                        f" {self._USER_VERSION}：dev 期请删除重建 state/run/ledger.db"
                    )
            self.conn.execute(f"PRAGMA user_version = {self._USER_VERSION}")
            return
        if version != 0:
            raise SystemExit(
                f"台账 user_version={version} ≠ 本 afm 的 {self._USER_VERSION}："
                "dev 期请删除重建 state/run/ledger.db（真实数据上线后再写迁移）"
            )
        # v0 但已有 afm 表 = 无版本戳的旧库：IF NOT EXISTS 会保留旧结构直接盖章，
        # 缺新 CHECK/触发器而不报——先确认是真正的空库
        stale = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN"
            " ('candidates','grants','plans','attempts','observations','outcomes','confirmations')"
        ).fetchone()
        if stale:
            raise SystemExit(
                f"台账无版本戳但已有表 {stale['name']}：dev 期请删除重建，别静默盖章 v{self._USER_VERSION}"
            )
        self.conn.executescript(DDL)
        self.conn.execute(f"PRAGMA user_version = {self._USER_VERSION}")

    @contextlib.contextmanager
    def atomic(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE：写锁立即获取，多写全有或全无。不可嵌套（无 savepoint）；
        事务内禁止网络 IO——切分契约见模块 docstring。"""
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.rollback()
            raise
        else:
            try:
                conn.commit()
            except BaseException:
                # commit 失败（SQLITE_BUSY/IOERR）后连接可能仍持有事务与写锁——
                # 尽力 rollback 再原样重抛，别让长生命周期执行器带着半开事务继续跑
                with contextlib.suppress(sqlite3.Error):
                    conn.rollback()
                raise

    # ---- 登记：先 SELECT 后 INSERT——幂等去重，但不吞 CHECK 违规 ----
    # （INSERT OR IGNORE 会把 CHECK 冲突也静默忽略，约束形同虚设，故不用）
    # 同 ID 已存在时必须逐字段比对：完全一致才算幂等重放；内容有差就是身份碰撞，
    # loud fail——静默返回 False 会把「授权错配/哈希碰撞」伪装成「已登记过」。

    @staticmethod
    def _diff_existing(row: sqlite3.Row, expected: dict[str, Any], label: str) -> bool:
        """已存在行的不可变字段与本次输入逐字段比对。一致 False；不一致 loud fail。"""
        diff = [k for k, v in expected.items() if row[k] != v]
        if diff:
            raise ValueError(f"身份碰撞：{label} 同 ID 不同内容，字段分歧 {diff}")
        return False

    def register_candidate(
        self,
        candidate_id: str,
        source: str,
        file_ref: str,
        file_sha256: str,
        origin_ref: str | None,
    ) -> bool:
        """返回是否新建（False = 同内容已存在，幂等）。"""
        if origin_ref is not None:
            # origin_ref 渲染进认可档案「假设与经济逻辑」节：文本闸同 register_grant
            _text_gate(origin_ref, "origin_ref")
        with self.atomic() as conn:
            row = conn.execute(
                "SELECT * FROM candidates WHERE candidate_id = ?", (candidate_id,)
            ).fetchone()
            if row:
                return self._diff_existing(
                    row,
                    {
                        "source": source,
                        "file_ref": file_ref,
                        "file_sha256": file_sha256,
                        "origin_ref": origin_ref,
                    },
                    f"candidate {candidate_id}",
                )
            conn.execute(
                "INSERT INTO candidates"
                " (candidate_id, source, file_ref, file_sha256, origin_ref, registered_at)"
                " VALUES (?,?,?,?,?,?)",
                (
                    candidate_id,
                    source,
                    file_ref,
                    file_sha256,
                    origin_ref,
                    now_rfc3339(),
                ),
            )
            return True

    def register_grant(self, grant: dict[str, Any]) -> bool:
        # 严格整型在事务外先拦：DDL 的 typeof 守卫在类型亲和之后执行，
        # '2000'/2.0/True 会被亲和成 integer 静默放行
        for key in ("max_simulations", "scope_delay"):
            if type(grant[key]) is not int:
                raise ValueError(f"{key} 必须是整数字面量：{grant[key]!r}")
        # kind 缺省 = one_shot（存量登记路径的调用方不必全带新键，None 同缺省）；
        # 值域在入口 loud fail，别等 DDL CHECK 抛裸 IntegrityError；空串同拒
        kind = grant.get("kind")
        if kind is None:
            kind = "one_shot"
        if kind not in ("one_shot", "standing", "daily"):
            raise ValueError(f"kind 必须是 one_shot/standing/daily：{kind!r}")
        if kind == "daily":
            # daily 行唯一入库口 = register_derived_daily（来源绑死 standing）——
            # 直连伪造日额度（自定义额度/时窗）的口子在这里封死
            raise ValueError(
                "daily 行由 grant-daily 派生流程生成，不许直接登记（防伪造日额度）"
            )
        # 进档案的自由文本（authorized_by/intent 会渲染进认可档案正文）：
        # 控制字符与 PATTERNS 命中词登记时拒（确认晋升不可逆后才被全文闸
        # 拦下 = 永久卡账）
        _text_gate(grant["authorized_by"], "authorized_by")
        _text_gate(grant["intent"], "intent")
        not_before = normalize_grant_time(grant.get("not_before"), "not_before")
        not_after = normalize_grant_time(grant.get("not_after"), "not_after")
        # 30 天复核期在 Store 层同样封死（与 load_grant 同款不变量、同款文案）：
        # 直连 register_grant（executor/自主循环）落无截止 standing = 无限派生口子
        if kind == "standing" and not_after is None:
            raise ValueError(
                "常设授权必须写 not_after（30 天复核期，不自动续命——"
                "缺失 = 无截止 = 无限授权）"
            )
        if not_before is not None and not_after is not None and not_before > not_after:
            raise ValueError(
                f"授权时窗倒置：not_before {not_before} > not_after {not_after}"
            )
        if grant["max_simulations"] <= 0:
            raise ValueError(f"max_simulations 必须为正：{grant['max_simulations']!r}")
        with self.atomic() as conn:
            return self._upsert_grant(conn, grant, kind, not_before, not_after)

    def _upsert_grant(
        self,
        conn: sqlite3.Connection,
        grant: dict[str, Any],
        kind: str,
        not_before: str | None,
        not_after: str | None,
    ) -> bool:
        """grants 行 upsert 共用体（register_grant / register_derived_daily 唯二调用方）：
        已存在行走逐字段比对（幂等 False），新行 INSERT。"""
        row = conn.execute(
            "SELECT * FROM grants WHERE grant_id = ?", (grant["grant_id"],)
        ).fetchone()
        if row:
            return self._diff_existing(
                row,
                {
                    "scope_region": grant["scope_region"],
                    "scope_universe": grant["scope_universe"],
                    "scope_delay": grant["scope_delay"],
                    "max_simulations": grant["max_simulations"],
                    "not_before": not_before,
                    "not_after": not_after,
                    "authorized_by": grant["authorized_by"],
                    "intent": grant["intent"],
                    "file_sha256": grant["file_sha256"],
                    "kind": kind,
                },
                f"grant {grant['grant_id']}",
            )
        conn.execute(
            "INSERT INTO grants"
            " (grant_id, scope_region, scope_universe, scope_delay, max_simulations,"
            "  not_before, not_after, authorized_by, intent, file_sha256, registered_at,"
            "  kind)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                grant["grant_id"],
                grant["scope_region"],
                grant["scope_universe"],
                grant["scope_delay"],
                grant["max_simulations"],
                not_before,
                not_after,
                grant["authorized_by"],
                grant["intent"],
                grant["file_sha256"],
                now_rfc3339(),
                kind,
            ),
        )
        return True

    def register_derived_daily(self, row: dict[str, Any], standing_id: str) -> bool:
        """grant-daily 派生行专用登记——daily 唯一入库口（register_grant 拒 daily）。

        来源绑死 standing：父授权在场且为 standing、日行窗 ⊆ 父窗、额度与
        授权人/scope 继承一致——伪造 daily 绕过常设授权的口子封死在这里。
        row：grant_row_from_doc 展平载荷；幂等语义同 register_grant。
        """
        if row.get("kind") != "daily":
            raise ValueError("register_derived_daily 只收 kind=daily 的派生载荷")
        with self.atomic() as conn:
            standing = conn.execute(
                "SELECT * FROM grants WHERE grant_id = ? AND kind = 'standing'",
                (standing_id,),
            ).fetchone()
            if standing is None:
                raise ValueError(f"常设授权未登记或不为 standing：{standing_id}")
            # 继承一致性：伪造载荷改额度/授权人/scope 在这里拦
            for label, parent in (
                ("max_simulations", standing["max_simulations"]),
                ("authorized_by", standing["authorized_by"]),
                ("scope_region", standing["scope_region"]),
                ("scope_universe", standing["scope_universe"]),
                ("scope_delay", standing["scope_delay"]),
            ):
                if row[label] != parent:
                    raise ValueError(
                        f"派生行 {label} 与父授权不符：{row[label]!r} ≠ {parent!r}"
                    )
            # 窗 ⊆ 父窗：日行不得越父复核期（derive_daily_doc 已夹，此处防绕过）
            if standing["not_before"] and row["not_before"] < standing["not_before"]:
                raise ValueError("派生行时窗越父授权下界（not_before）")
            if standing["not_after"] and row["not_after"] > standing["not_after"]:
                raise ValueError("派生行时窗越父授权复核期（not_after）")
            return self._upsert_grant(
                conn, row, "daily", row["not_before"], row["not_after"]
            )

    def create_plan(self, plan: dict[str, Any]) -> bool:
        with self.atomic() as conn:
            row = conn.execute(
                "SELECT * FROM plans WHERE plan_id = ?", (plan["plan_id"],)
            ).fetchone()
            if row:
                return self._diff_existing(
                    row,
                    {
                        "grant_id": plan["grant_id"],
                        "candidate_id": plan["candidate_id"],
                        "sim_settings": plan["sim_settings"],
                        "gates": plan["gates"],
                    },
                    f"plan {plan['plan_id']}",
                )
            # 制度不变量在 Store 层封死（issue #14）：standing 是制度授权非额度，
            # CLI 闸之下的第二道——executor/自主循环直连 Store 也拦
            grant_kind = conn.execute(
                "SELECT kind FROM grants WHERE grant_id = ?", (plan["grant_id"],)
            ).fetchone()
            if grant_kind is None:
                raise ValueError(MSG_GRANT_NOT_REGISTERED.format(gid=plan["grant_id"]))
            if grant_kind["kind"] == "standing":
                raise ValueError(MSG_STANDING_ON_PLAN.format(gid=plan["grant_id"]))
            conn.execute(
                "INSERT INTO plans"
                " (plan_id, grant_id, candidate_id, sim_settings, gates, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (
                    plan["plan_id"],
                    plan["grant_id"],
                    plan["candidate_id"],
                    plan["sim_settings"],
                    plan["gates"],
                    now_rfc3339(),
                ),
            )
            return True

    # ---- 执行：attempt 生命周期（迁移表集中守卫） ----

    def create_attempt(
        self, attempt_id: str, plan_id: str, idempotency_key: str
    ) -> int:
        """attempt_no = 该 plan 现有 attempt 数 + 1；同事务内计算+插入。返回 attempt_no。"""
        with self.atomic() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(attempt_no), 0) + 1 AS next_no FROM attempts WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            attempt_no = row["next_no"]
            conn.execute(
                "INSERT INTO attempts (attempt_id, plan_id, attempt_no, status, idempotency_key,"
                " status_entered_at)"
                " VALUES (?,?,?,'created',?,?)",
                (attempt_id, plan_id, attempt_no, idempotency_key, now_rfc3339()),
            )
            return attempt_no

    def start_submission(self, attempt_id: str) -> None:
        """created→submitting 的唯一入口：预算门与消耗预占在同一事务（防并发双花）。

        余额校验折进 UPDATE 的 WHERE 子查询：BEGIN IMMEDIATE 写事务内校验+预占同时
        生效，两个进程无法同时通过额度门（grant_remaining 是裸读，只做展示，严禁门控）。
        授权时窗（not_before/not_after，登记时已归一 UTC Z 形态）与次数额度同一道 WHERE——
        plan 在窗口内创建、过期后执行照样拦住。consumed_at 在进 submitting 时落
        （预占即消耗，单调不返还——预占后 POST 未发出的罕见路径也不释放：
        多计比少计安全，额度由人手填、可向人追加）。
        时间采样在取得写锁之后：锁竞争下最多等 busy timeout 秒，锁前采样会让
        过期授权以旧时间通过门。
        """
        # 不用 WITH...UPDATE：sqlite3 的 rowcount 对 CTE 前缀语句恒为 -1，门控会失效。
        # grant 子查询出现三次（消耗计数/额度上限/时窗各一），代价是同一子查询写三遍。
        grant_of = (
            "SELECT p.grant_id FROM attempts a JOIN plans p ON p.plan_id = a.plan_id"
            " WHERE a.attempt_id = ?"
        )
        with self.atomic() as conn:
            now = now_rfc3339()  # BEGIN IMMEDIATE 已持锁，此刻的时间才作数
            cur = conn.execute(
                f"UPDATE attempts"
                f" SET status = 'submitting', consumed_at = COALESCE(consumed_at, ?),"
                f"     status_entered_at = ?"
                f" WHERE attempt_id = ? AND status = 'created'"
                f" AND (SELECT COUNT(*) FROM attempts a2 JOIN plans p2 ON p2.plan_id = a2.plan_id"
                f"      WHERE p2.grant_id = ({grant_of}) AND a2.consumed_at IS NOT NULL)"
                f"   < (SELECT g.max_simulations FROM grants g WHERE g.grant_id = ({grant_of}))"
                f" AND (SELECT CASE WHEN (g.not_before IS NULL OR g.not_before <= ?)"
                f"                  AND (g.not_after IS NULL OR g.not_after >= ?)"
                f"                  THEN 1 ELSE 0 END FROM grants g"
                f"      WHERE g.grant_id = ({grant_of})) = 1",
                (now, now, attempt_id, attempt_id, attempt_id, now, now, attempt_id),
            )
            if cur.rowcount == 0:
                row = conn.execute(
                    "SELECT status FROM attempts WHERE attempt_id = ?", (attempt_id,)
                ).fetchone()
                if row is None:
                    raise ValueError(f"attempt 不存在：{attempt_id}")
                if row["status"] != "created":
                    raise ValueError(
                        f"不允许的 attempt 迁移：{row['status']} → submitting"
                    )
                grant = conn.execute(
                    f"SELECT g.max_simulations, g.not_before, g.not_after, g.kind"
                    f" FROM grants g WHERE g.grant_id = ({grant_of})",
                    (attempt_id,),
                ).fetchone()
                if grant is None:
                    raise ValueError(
                        f"attempt {attempt_id} 挂不上授权（grant 缺失或库损坏）"
                    )
                if grant["not_before"] and grant["not_before"] > now:
                    raise ValueError(f"授权未生效（not_before={grant['not_before']}）")
                if grant["not_after"] and grant["not_after"] < now:
                    raise ValueError(f"授权已过期（not_after={grant['not_after']}）")
                if grant["kind"] == "daily":
                    raise ValueError(
                        "日额度耗尽：当日消耗已达 max_simulations，"
                        "等次日 grant-daily 派生或人工追加授权（超限不自动滚入次日额度）"
                    )
                raise ValueError(
                    "预算耗尽：消耗事件数已达 max_simulations，向人申请新授权"
                )

    # 远端标识：一次落、不可改（审计链）。UPDATE 的 WHERE 追加 (col IS NULL OR col = ?)，
    # 传了不同值则 rowcount=0 报错；ambiguous→submitted 的补登（NULL→有值）不受影响。
    _WRITE_ONCE_FIELDS = ("remote_location", "simulation_id", "wq_alpha_id")

    def set_attempt_status(
        self,
        attempt_id: str,
        status: AttemptStatus,
        *,
        expected: AttemptStatus,
        **fields: Any,
    ) -> None:
        """状态迁移的唯一入口（created→submitting 除外，那走 start_submission 带预算门）。

        迁移表守卫 + 原子比较交换（expected 必传：调用方声明读到的一手状态，
        漏传就退化成宽泛的 status IN (...)，陈旧快照能覆盖别人刚写的新状态）
        + 远端标识写一次守卫 + 远端标识字符域校验。
        可选字段：remote_location/simulation_id/wq_alpha_id/error。
        时间戳（submitted_at 等）、status_entered_at、consumed_at 由本方法按目标状态
        自动落，不接受传入。
        """
        if status == AttemptStatus.SUBMITTING:
            raise ValueError(
                "created→submitting 必须走 start_submission()：预算门与消耗预占需在同一事务"
            )
        if status == AttemptStatus.COMPLETED:
            raise ValueError(
                "完成必须走 complete_with_observation()：COMPLETED 与观测同事务落，"
                "拆开会在中间留下 completed-but-unobserved 死账"
            )
        allowed = {*self._WRITE_ONCE_FIELDS, "error"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"不允许的字段：{unknown}")
        if "remote_location" in fields:
            loc = str(fields["remote_location"])
            if not loc.strip():
                raise ValueError(
                    "remote_location 不允许空白（空白 Location = 远端副作用永久失联）"
                )
            # 平台白名单（纵深防御第二层：client 已拦，台账层再拦——resume 的 GET 直接用此值）
            try:
                validate_simulation_location(loc, official_only=self._official_only)
            except ValueError as exc:
                raise ValueError(f"remote_location 白名单校验失败：{exc}") from exc
        for key in ("simulation_id", "wq_alpha_id"):
            if key in fields and not valid_remote_id(fields[key]):
                raise ValueError(
                    f"{key} 必须是真实非占位的 {REMOTE_ID_RULE}（尾换行/None/NULL 都拒）"
                )
        if status == AttemptStatus.COMPLETED and not valid_remote_id(
            fields.get("wq_alpha_id")
        ):
            # sim 完成 = alpha 已知：本次没带就看行里是否已有（submit 阶段落过）；
            # 都没有就是渲染不出卡、确认不了的死账（DDL CHECK 兜底）
            row = self.conn.execute(
                "SELECT wq_alpha_id FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if row is None or not valid_remote_id(row["wq_alpha_id"]):
                raise ValueError(
                    "进 completed 必须已有合法 wq_alpha_id（sim COMPLETE 即平台已给 alpha）"
                )

        now = now_rfc3339()
        assignments = {"status": str(status), **fields}
        if status in _STATUS_TIMESTAMP:
            assignments[_STATUS_TIMESTAMP[status]] = now
        assignments["status_entered_at"] = now

        # 能迁到目标状态的前态集合；空集 = 没有迁移能进入该状态（如 created 只能是初始态）
        allowed_from = sorted(
            str(s) for s, targets in _ALLOWED_TRANSITIONS.items() if status in targets
        )
        if not allowed_from:
            raise ValueError(f"没有迁移能进入状态 {status}")
        if str(expected) not in allowed_from:
            raise ValueError(
                f"expected={expected} 不是 {status} 的合法前态（合法前态：{allowed_from}）"
            )
        # 等值 CAS：只信调用方读到的一手状态（expected 必传，无宽泛退化）
        from_clause = "status = ?"
        from_params = [str(expected)]

        # 消耗事件幂等：COALESCE 保证同 attempt 只计首次（如 ambiguous→submitted 补登不重计）
        consume_at = now if status in _CONSUME_ON_ENTER else None

        sets = ", ".join(f"{k} = ?" for k in assignments)
        write_once = "".join(
            f" AND ({k} IS NULL OR {k} = ?)"
            for k in self._WRITE_ONCE_FIELDS
            if k in fields
        )
        with self.atomic() as conn:
            cur = conn.execute(
                f"UPDATE attempts SET {sets}, consumed_at = COALESCE(consumed_at, ?)"
                f" WHERE attempt_id = ? AND {from_clause}"
                f"{write_once}",
                (
                    *assignments.values(),
                    consume_at,
                    attempt_id,
                    *from_params,
                    *(fields[k] for k in self._WRITE_ONCE_FIELDS if k in fields),
                ),
            )
            if cur.rowcount == 0:
                row = conn.execute(
                    "SELECT status, remote_location, simulation_id, wq_alpha_id"
                    " FROM attempts WHERE attempt_id = ?",
                    (attempt_id,),
                ).fetchone()
                if row is None:
                    raise ValueError(f"attempt 不存在：{attempt_id}")
                if row["status"] != str(expected):
                    raise ValueError(
                        f"一手状态已变：读到 {expected}，实际 {row['status']}——重新决议，别用旧快照"
                    )
                if row["status"] not in allowed_from:
                    raise ValueError(
                        f"不允许的 attempt 迁移：{row['status']} → {status}"
                    )
                clashes = [
                    k
                    for k in self._WRITE_ONCE_FIELDS
                    if k in fields and row[k] is not None and row[k] != fields[k]
                ]
                raise ValueError(f"远端标识写一次不可改：{clashes}")

    # ---- 预算消耗：数单调事件，不从可变状态反推 ----

    def grant_consumed(self, grant_id: str) -> int:
        """消耗事件数。不存在的 grant 返回 0（与 grant_remaining 的 None 不对称：
        消耗计数天然可为 0；存在性判断走 grant_remaining）。"""
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM attempts a JOIN plans p ON a.plan_id = p.plan_id"
            " WHERE p.grant_id = ? AND a.consumed_at IS NOT NULL",
            (grant_id,),
        ).fetchone()
        return row["n"]

    def get_grant(self, grant_id: str) -> dict[str, Any] | None:
        """单条授权（CLI plan 前置校验用，避免裸 SQL 散落调用方）。"""
        row = self.conn.execute(
            "SELECT * FROM grants WHERE grant_id = ?", (grant_id,)
        ).fetchone()
        return dict(row) if row else None

    def get_candidate(self, candidate_id: str) -> dict[str, Any] | None:
        """单条候选（plan 边界核对登记文件身份用，避免裸 SQL 散落调用方）。"""
        row = self.conn.execute(
            "SELECT * FROM candidates WHERE candidate_id = ?", (candidate_id,)
        ).fetchone()
        return dict(row) if row else None

    def grant_remaining(self, grant_id: str) -> int | None:
        """None = grant 不存在。仅供展示（ledger 输出、给人看）——严禁用于预算门控：
        裸读与消耗写不绑定同一事务，并发下会双花；门控唯一入口是 start_submission。"""
        row = self.conn.execute(
            "SELECT max_simulations FROM grants WHERE grant_id = ?", (grant_id,)
        ).fetchone()
        if row is None:
            return None
        return row["max_simulations"] - self.grant_consumed(grant_id)

    # ---- 观测与落账 ----

    def complete_with_observation(
        self, attempt_id: str, obs_id: str, file_path: str, **fields: Any
    ) -> None:
        """SUBMITTED→COMPLETED（带 alpha）+ 观测落盘，同一事务。

        拆成两次提交会在中间留下 completed-but-unobserved 死账：completed 是终态、
        恢复清单（list_inflight）看不到它、observation 又要求先 completed——两头堵。
        远端标识与 set_attempt_status 同语义：先过字符域；已有值只许同值重放
        （不同值 loud fail，绝无静默覆盖——写一次守卫没有豁免口）。
        """
        allowed = {"simulation_id", "wq_alpha_id"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"不允许的字段：{unknown}")
        if not valid_remote_id(fields.get("wq_alpha_id")):
            raise ValueError("完成必须带合法 wq_alpha_id")
        if not OBS_ID_RE.fullmatch(obs_id):
            raise ValueError(
                "obs_id 必须是原文 sha256（64 位十六进制，identity.observation_id）"
            )
        if fields.get("simulation_id") is not None and not valid_remote_id(
            fields["simulation_id"]
        ):
            raise ValueError(f"simulation_id 必须是真实非占位的 {REMOTE_ID_RULE}")
        # WHERE 只守卫传入的远端字段（与 set_attempt_status 同构）：省略 = 保留已有值
        # ——ambiguous 决议补登过 sim id 的 attempt，完成时只传 alpha 也能过
        guards = ""
        guard_params: list[Any] = []
        for key in ("simulation_id", "wq_alpha_id"):
            if fields.get(key) is not None:
                guards += f" AND ({key} IS NULL OR {key} = ?)"
                guard_params.append(fields[key])
        if (
            (
                loc := self.conn.execute(
                    "SELECT remote_location FROM attempts WHERE attempt_id = ?",
                    (attempt_id,),
                ).fetchone()
            )
            and loc["remote_location"] is not None
            and _loc_rejected(loc["remote_location"], official_only=self._official_only)
        ):
            raise ValueError(
                "remote_location 不在平台白名单（台账值是脏的——原值见台账行，"
                "不进异常文本）"
            )
        now = now_rfc3339()
        with self.atomic() as conn:
            cur = conn.execute(
                "UPDATE attempts SET status = 'completed', completed_at = ?,"
                " status_entered_at = ?,"
                " simulation_id = COALESCE(simulation_id, ?), wq_alpha_id = ?"
                f" WHERE attempt_id = ? AND status = 'submitted'{guards}",
                (
                    now,
                    now,
                    fields.get("simulation_id"),
                    fields["wq_alpha_id"],
                    attempt_id,
                    *guard_params,
                ),
            )
            if cur.rowcount == 0:
                row = conn.execute(
                    "SELECT status, simulation_id, wq_alpha_id FROM attempts"
                    " WHERE attempt_id = ?",
                    (attempt_id,),
                ).fetchone()
                if row is None:
                    raise ValueError(f"attempt 不存在：{attempt_id}")
                if row["status"] != "submitted":
                    raise ValueError(
                        f"attempt 不在 submitted 态（当前 {row['status']}）"
                    )
                clashes = [
                    k
                    for k in ("simulation_id", "wq_alpha_id")
                    if fields.get(k) is not None
                    and row[k] is not None
                    and row[k] != fields[k]
                ]
                raise ValueError(f"远端标识写一次不可改：{clashes}")
            conn.execute(
                "INSERT INTO observations (obs_id, attempt_id, file_path, captured_at)"
                " VALUES (?,?,?,?)",
                (obs_id, attempt_id, file_path, now),
            )

    def record_observation(self, obs_id: str, attempt_id: str, file_path: str) -> None:
        """观测来自完成的 sim：attempt 必须 completed，否则拒（台账不与状态机分裂）。

        obs_id 必须是原文 sha256（64 位十六进制）：观测按内容寻址，自造 ID 会让
        认可链引用一个换得了内容的"证据"。
        """
        if not OBS_ID_RE.fullmatch(obs_id):
            raise ValueError(
                "obs_id 必须是原文 sha256（64 位十六进制，identity.observation_id）"
            )
        with self.atomic() as conn:
            row = conn.execute(
                "SELECT status FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"attempt 不存在：{attempt_id}")
            if row["status"] != "completed":
                raise ValueError(
                    f"观测只能落在已完成的 attempt（当前 {row['status']}）"
                )
            conn.execute(
                "INSERT INTO observations (obs_id, attempt_id, file_path, captured_at) VALUES (?,?,?,?)",
                (obs_id, attempt_id, file_path, now_rfc3339()),
            )

    # 分类结果对 attempt 状态的合法挂载点：运行故障可从 failed 或 completed 落
    # （sim 完成后 Check 拉取失败也是 operational_error）；其余四类必须 sim 真完成
    # （duplicate_alpha 的 failed+no_value 特例走 close_duplicate_alpha 专用收口，
    # 不经本表——通用校验要求判定卡渲染前提，duplicate 恰恰永不渲染）。
    _OUTCOME_ATTEMPT_STATUS: ClassVar[dict[str, tuple[str, ...]]] = {
        "operational_error": ("completed", "failed"),
    }

    def record_outcome(self, outcome: dict[str, Any]) -> str:
        """每个 attempt 恰好一个分类结果：attempt_id UNIQUE，重复落账抛 IntegrityError。

        同事务校验 attempt 状态与分类匹配——分类挂在错误状态的 attempt 上会堵死
        后续真实落账（attempt_id UNIQUE 冲突，恢复循环每跑必炸）。
        认可不是分类器判得出来的：初始落账禁 recognized_factor、counts_as_success
        恒 0——成果计数只能由 confirm() 晋升产生（DDL 触发器兜底，绕过本方法也拦）。
        """
        with self.atomic() as conn:
            self._insert_outcome_checked(conn, outcome)
            return outcome["outcome_id"]

    def _insert_outcome_checked(
        self, conn: sqlite3.Connection, outcome: dict[str, Any]
    ) -> None:
        """outcome 校验 + INSERT（在调用方事务内执行；record_outcome 与
        fail_with_outcome 共用——同一套校验，不许两处各判各的）。"""
        if outcome["outcome_class"] == "operational_error":
            ev = str(outcome.get("operational_evidence", "")).strip().lower()
            if ev in (
                "",
                "none",
                "null",
                "unknown",
                "n/a",
                "na",
                "todo",
                "tbd",
                "fixme",
            ):
                raise ValueError(
                    "operational_error 必须给出非占位的运行证据 operational_evidence"
                )
        if outcome["outcome_class"] == "recognized_factor":
            raise ValueError(
                "recognized_factor 不能直接落账：只能由 confirm() 从 pending 晋升"
            )
        if outcome["counts_as_success"]:
            raise ValueError(
                "初始落账 counts_as_success 必须为 0；计 1 只发生在 confirm() 晋升"
            )
        allowed_status = self._OUTCOME_ATTEMPT_STATUS.get(
            outcome["outcome_class"], ("completed",)
        )
        row = conn.execute(
            "SELECT status FROM attempts WHERE attempt_id = ?",
            (outcome["attempt_id"],),
        ).fetchone()
        if row is None:
            raise ValueError(f"attempt 不存在：{outcome['attempt_id']}")
        if row["status"] not in allowed_status:
            raise ValueError(
                f"{outcome['outcome_class']} 只能落在 {'/'.join(allowed_status)} 的 attempt"
                f"（当前 {row['status']}）"
            )
        # 非运行故障的分类都声称「sim 完成且观测到手」：观测行必须已在账上
        if outcome["outcome_class"] != "operational_error":
            if not conn.execute(
                "SELECT 1 FROM observations WHERE attempt_id = ?",
                (outcome["attempt_id"],),
            ).fetchone():
                raise ValueError(
                    "非 operational_error 的分类必须先落观测（observations 行缺失）"
                )
            # 判定卡对可信研究类要求具体 wq_alpha_id；缺 alpha 的 pending
            # 渲不出卡也 confirm 不了，attempt 已终态又补不上——楔死
            alpha = conn.execute(
                "SELECT wq_alpha_id FROM attempts WHERE attempt_id = ?",
                (outcome["attempt_id"],),
            ).fetchone()["wq_alpha_id"]
            if not valid_remote_id(alpha):
                raise ValueError(
                    "非 operational_error 的分类要求 attempt 已落合法 wq_alpha_id"
                )
        self._insert_outcome_row(conn, outcome)

    def _insert_outcome_row(
        self, conn: sqlite3.Connection, outcome: dict[str, Any]
    ) -> None:
        """outcomes 行 INSERT 单源：通用校验路径（_insert_outcome_checked）与
        专用收口（close_duplicate_alpha）共用同一语句——列序/占位符不许两处
        各写各的。"""
        conn.execute(
            "INSERT INTO outcomes"
            " (outcome_id, attempt_id, outcome_class, counts_as_success, research_denominator,"
            "  evidence_origin, decision_effect, simulation_status, check_status,"
            "  correlation_status, audit_status,"
            "  metrics, checks, operational_evidence, classified_at, classifier_version)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                outcome["outcome_id"],
                outcome["attempt_id"],
                outcome["outcome_class"],
                outcome["counts_as_success"],
                outcome["research_denominator"],
                outcome["evidence_origin"],
                outcome["decision_effect"],
                outcome["simulation_status"],
                outcome["check_status"],
                outcome["correlation_status"],
                outcome["audit_status"],
                outcome.get("metrics"),
                outcome.get("checks"),
                outcome.get("operational_evidence", "none"),
                now_rfc3339(),
                outcome["classifier_version"],
            ),
        )

    def fail_with_outcome(
        self,
        attempt_id: str,
        *,
        expected: AttemptStatus,
        error: str,
        outcome: dict[str, Any],
    ) -> None:
        """CAS→failed 与 operational outcome 同一事务——拆成两次提交会在中间留下
        failed-without-outcome 孤儿（resume 只扫 completed，没人收，完成标准②被
        永久违反）。CAS 语义与 set_attempt_status 同（expected 必传一手状态）。"""
        if outcome["outcome_class"] != "operational_error":
            raise ValueError(
                "fail_with_outcome 只落 operational_error（分类走 record_outcome）"
            )
        if outcome["attempt_id"] != attempt_id:
            # A 关账、outcome 落 B：会把 A 留成 failed-without-outcome 孤儿、
            # 给 B 挂上与它无关的失败结论——同一事务里两个 attempt 各错一半
            raise ValueError(
                f"fail_with_outcome 的 CAS 对象与 outcome 对象不一致："
                f"{attempt_id} vs {outcome['attempt_id']}"
            )
        now = now_rfc3339()
        with self.atomic() as conn:
            cur = conn.execute(
                "UPDATE attempts SET status = 'failed', failed_at = ?,"
                " status_entered_at = ?, error = ?"
                " WHERE attempt_id = ? AND status = ?",
                (now, now, error, attempt_id, str(expected)),
            )
            if cur.rowcount == 0:
                row = conn.execute(
                    "SELECT status FROM attempts WHERE attempt_id = ?", (attempt_id,)
                ).fetchone()
                if row is None:
                    raise ValueError(f"attempt 不存在：{attempt_id}")
                raise ValueError(
                    f"一手状态已变：读到 {expected}，实际 {row['status']}——重新决议"
                )
            self._insert_outcome_checked(conn, outcome)

    def close_duplicate_alpha(
        self,
        attempt_id: str,
        *,
        expected: AttemptStatus,
        holder: str,
        obs_id: str,
        outcome: dict[str, Any],
    ) -> None:
        """重复验证收口（issue #8）：CAS→failed(duplicate_alpha) + no_value
        outcome，同一事务——不留孤儿、不留卡死。

        为什么不走 _insert_outcome_checked 与 observations 表：通用校验要求
        no_value 挂 completed 且已落合法 alpha、观测表行也只许挂 completed
        （触发器）——duplicate 的 attempt 恰恰皆无（completed 写 alpha 即撞
        归属唯一闸）。它永不渲染判定卡（counts=0、不进 factors、仅 pending
        可确认）：观测**文件**照落（内容寻址，盘上可回查），不进 observations
        表（表行 = completed 专属索引）。**审计链闭合**（codex 终审 P2 收口）：
        持有者与本次观测的 obs_id（文件名=内容 sha256，即可核验摘要）都落在
        attempts.error（自由文本列）：`duplicate_alpha:<holder>;obs=<obs_id>`
        ——从台账行可定位观测文件并验完整性（sha256(文件)==obs_id）。跨列
        CHECK 钉死非 operational 的 operational_evidence 恒 'none'，研究分类
        不占用运行证据列。outcomes INSERT 与通用路径单源（_insert_outcome_row）。"""
        if outcome["outcome_class"] != "no_value":
            raise ValueError("close_duplicate_alpha 只落 no_value（专用收口）")
        if outcome["attempt_id"] != attempt_id:
            raise ValueError(
                f"close_duplicate_alpha 的 CAS 对象与 outcome 对象不一致："
                f"{attempt_id} vs {outcome['attempt_id']}"
            )
        if str(outcome.get("operational_evidence", "none")).strip() != "none":
            raise ValueError("no_value 的 operational_evidence 必须 none（跨列 CHECK）")
        if not OBS_ID_RE.fullmatch(obs_id):
            raise ValueError(
                "obs_id 必须是原文 sha256（64 位十六进制，identity.observation_id）"
            )
        now = now_rfc3339()
        with self.atomic() as conn:
            cur = conn.execute(
                "UPDATE attempts SET status = 'failed', failed_at = ?,"
                " status_entered_at = ?, error = ?"
                " WHERE attempt_id = ? AND status = ?",
                (
                    now,
                    now,
                    f"duplicate_alpha:{holder};obs={obs_id}",
                    attempt_id,
                    str(expected),
                ),
            )
            if cur.rowcount == 0:
                row = conn.execute(
                    "SELECT status FROM attempts WHERE attempt_id = ?", (attempt_id,)
                ).fetchone()
                if row is None:
                    raise ValueError(f"attempt 不存在：{attempt_id}")
                raise ValueError(
                    f"一手状态已变：读到 {expected}，实际 {row['status']}——重新决议"
                )
            self._insert_outcome_row(conn, outcome)

    def reclassify_to_pending(
        self, attempt_id: str, *, decided_by: str, note: str, updates: dict[str, Any]
    ) -> None:
        """人决议改判：operational_error → pending（issue #5 收官，v16 唯一出口）。

        机器当时把「check 未就绪」判成运行故障是诚实记录；人核实证据链后由此
        纠正（intent：维护者是最终定标者）。前置（全部 loud fail）：
        - decided_by/note 非空白（人决议必须留痕——谁、核实了什么）
        - 当前 outcome 是 operational_error（CAS：WHERE 带旧类，竞态安全）
        - updates 只许改判决定的列（check 结论三门/原文/metrics），其余拒——
          counts_as_success/research_denominator/attempt_id 触发器钉死
        - attempt 必须 completed 且观测行在（pending 语义：证据链完整，
          与 confirmations 绑定触发器的要求一致）
        审计：人决议（谁/note/被纠正的错误码）写 incidents 文件由调用方完成，
        本方法只管台账。"""
        require_human_decision(decided_by, note)
        allowed = {
            "check_status",
            "correlation_status",
            "checks",
            "metrics",
            "decision_effect",
        }
        unknown = set(updates) - allowed
        if unknown:
            raise ValueError(f"reclassify 不允许改这些列：{sorted(unknown)}")
        if (
            updates.get("decision_effect")
            != DECISION_EFFECT_AWAIT_PLATFORM_CONFIRMATION
        ):
            raise ValueError(
                "改判后的 decision_effect 必须是"
                f" {DECISION_EFFECT_AWAIT_PLATFORM_CONFIRMATION}"
            )
        _precheck_reclassify_to_pending(self.conn, attempt_id)
        self.assert_reclassify_to_pending_reachable(attempt_id, updates=updates)
        with self.atomic() as conn:
            cur = conn.execute(
                _RECLASSIFY_PENDING_UPDATE,
                _reclassify_pending_params(updates, attempt_id),
            )
            _raise_unless_reclassified(conn, cur, attempt_id, "operational_error")

    def assert_reclassify_to_pending_reachable(
        self, attempt_id: str, *, updates: dict[str, Any]
    ) -> None:
        """在 SAVEPOINT 里把**真实的**改判语句跑一遍再回滚：后态可达性由数据库自己回答。

        为什么不是「预检算一遍后态」：那要么正列举要验的列（漏一格就 fail-open），
        要么解析 DDL 文本（解析不完备，换种 SQL 写法就漏收）——评审连四轮都在这两族上
        找洞。干跑不问「后态该长什么样」，它直接跑真语句：DDL 跨列 CHECK、触发器两臂、
        未来新增的任何约束，一并在内。

        调用点两处，缺一不可：
        - executor 在**写决议之前**调（审计先于落库的纪律下，决议一写就该必达）；
        - 本类的改判原语自己也调（直调者同样不该把库撞进 IntegrityError）。
        参数与真实执行同源（`_reclassify_pending_params`），故干跑跑通的语句与真跑的
        是同一句。回滚用 `ROLLBACK TO` + `RELEASE`，不留半开事务。

        「可达」= **SQL 不违规 ∧ 恰命中一行**：CAS 的 WHERE 没命中（行不在/已换类）时，
        数据库当然不会报约束错——只看「没抛异常」会把 0 行也算通过，那证明的只是
        「这句 SQL 合法」，不是「这次改判真能达成」（评审 P1）。故显式断 rowcount。
        """
        conn = self.conn
        conn.execute("SAVEPOINT afm_reclassify_reachable")
        try:
            cur = conn.execute(
                _RECLASSIFY_PENDING_UPDATE,
                _reclassify_pending_params(updates, attempt_id),
            )
            if cur.rowcount != 1:
                raise ValueError(
                    "改判不可能达成（这条改判在该行上没有命中，"
                    f"rowcount={cur.rowcount}）：目标行不存在或已不在可改判的类上"
                    "——别写决议"
                )
        except sqlite3.Error as exc:
            raise ValueError(
                f"改判不可能达成（数据库自己拒了这条改判：{exc}）——"
                "改判前置与后态要求不满足，别写决议"
            ) from exc
        finally:
            conn.execute("ROLLBACK TO afm_reclassify_reachable")
            conn.execute("RELEASE afm_reclassify_reachable")

    def reclassify_to_effective_negative(
        self, attempt_id: str, *, decided_by: str, note: str, decision_effect: str
    ) -> None:
        """人决议改判：no_value → effective_negative（issue #57 缺口二，v18 出口）。

        intent 定义有效负证据的三条判据（证伪假设 / 封死重复路径 / 改变下轮
        预算分配）分类器只看指标过线判不了；no_value 行证据链已完整（check
        当场出结论才落账），改判依据即人决议本身，**不需触网重拉**（与
        reclassify_to_pending 的关键差异）。前置（全部 loud fail）：
        - decided_by/note 非空白（人决议必须留痕——谁、依据哪条判据核实了什么）
        - 当前 outcome 是 no_value（CAS：WHERE 带旧类，竞态安全）
        - research_denominator 必须 included（两类同为 included，分母不动，
          无价值率口径自改判起恢复正确）
        - attempt 必须 completed 且观测行在（证据链完整，同 reclassify 前置）
        decision_effect 由调用方传入（executor 以 EFFECTIVE_NEGATIVE_DECISION
        单源常量传入，与分类器落账同源）并在此复验——与 reclassify_to_pending
        钉 await_platform_confirmation 的纪律对称（storage 层是最后一道闸，
        不信调用方；codex 评审 P1）。
        审计：人决议写 incidents 文件由调用方完成（审计先于落库），本方法只管台账。"""
        require_human_decision(decided_by, note)
        if decision_effect != DECISION_EFFECT_BLOCK_RESUBMISSION:
            raise ValueError(
                f"改判后的 decision_effect 必须是 {DECISION_EFFECT_BLOCK_RESUBMISSION}"
            )
        _precheck_no_value_reclassifiable(self.conn, attempt_id)
        self.assert_reclassify_to_effective_negative_reachable(attempt_id)
        with self.atomic() as conn:
            cur = conn.execute(
                _RECLASSIFY_NEGATIVE_UPDATE,
                _reclassify_negative_params(attempt_id),
            )
            _raise_unless_reclassified(conn, cur, attempt_id, "no_value")

    def precheck_reclassify_to_pending(self, attempt_id: str) -> None:
        """executor 写决议 incident 之前的同款台账前置（与改判原语同一函数）。

        臂一要在决议前先验：改判后钉死列（证据来源/仿真状态）必须已满足 pending
        契约，否则 UPDATE 必被 DDL 拒、incidents/ 留下永不兑现的孤儿决议
        （payload 带 evidenced_at，重跑内容寻址也不同，越积越多）。"""
        _precheck_reclassify_to_pending(self.conn, attempt_id)

    def precheck_reclassify_to_effective_negative(self, attempt_id: str) -> None:
        """executor 写决议 incident 之前的同款台账前置（与改判原语同一函数）。

        duplicate_alpha 的 failed attempt 无观测行也能落 no_value——若先写决议
        再撞原语前置校验，incidents/ 会留下从未兑现的孤儿决议且重试累积
        （payload 带 evidenced_at，内容寻址哈希不同）。预检先于决议，孤儿窗口不存在。"""
        _precheck_no_value_reclassifiable(self.conn, attempt_id)

    def assert_reclassify_to_effective_negative_reachable(
        self, attempt_id: str
    ) -> None:
        """改判后态可达性的干跑（同 assert_reclassify_to_pending_reachable）：
        在 SAVEPOINT 里跑真实改判语句再回滚。臂二的后态全靠 DDL 跨列 CHECK
        （分母/计数不动、目标类枚举），干跑一次全都在内，不必逐条预检。
        同样断 rowcount==1：没命中 ≠ 没违规（见臂一的注释）。"""
        conn = self.conn
        conn.execute("SAVEPOINT afm_reclassify_reachable")
        try:
            cur = conn.execute(
                _RECLASSIFY_NEGATIVE_UPDATE, _reclassify_negative_params(attempt_id)
            )
            if cur.rowcount != 1:
                raise ValueError(
                    "改判不可能达成（这条改判在该行上没有命中，"
                    f"rowcount={cur.rowcount}）：目标行不存在或已不在可改判的类上"
                    "——别写决议"
                )
        except sqlite3.Error as exc:
            raise ValueError(
                f"改判不可能达成（数据库自己拒了这条改判：{exc}）——"
                "改判前置与后态要求不满足，别写决议"
            ) from exc
        finally:
            conn.execute("ROLLBACK TO afm_reclassify_reachable")
            conn.execute("RELEASE afm_reclassify_reachable")

    def confirm(self, confirmation: dict[str, Any]) -> str:
        """人工确认 = 绑定事实 + 原子晋升，同一事务：

        - outcome 必须 pending（确认别的分类没有意义）；
        - 确认的 Alpha 必须等于该 attempt 落账的 wq_alpha_id，证据必须是该 attempt 的观测
          ——确认必须是「对这条证据链的确认」，不许张冠李戴；
        - confirmed_by/feedback 非空白（点链接不算确认）；
        - 晋升 pending→recognized_factor 同事务落：generated 计成果（counts_as_success=1），
          replay 恒 0（管道验证不算新挖出的因子；check.sh --release 对 replay 恒拒）。
        幂等：wq_alpha_id / outcome_id 重复确认撞 UNIQUE， loud fail 不新增成果。
        """
        # 输入自检在最前（不依赖台账状态）：远端 ID 域 + 确认字段进认可档案
        # 正文（不可变）的 Cc+PATTERNS 全闸——直调本方法与 CLI 同一套，不留绕过口
        if not valid_remote_id(confirmation["wq_alpha_id"]):
            raise ValueError(
                f"wq_alpha_id 必须是真实非占位的 {REMOTE_ID_RULE}（尾换行/None/NULL 都拒）"
            )
        _text_gate(confirmation["confirmed_by"], "confirmed_by")
        _text_gate(confirmation["feedback"], "feedback")
        with self.atomic() as conn:
            row = conn.execute(
                "SELECT o.outcome_class, a.wq_alpha_id, o.attempt_id, c.source"
                " FROM outcomes o"
                " JOIN attempts a ON a.attempt_id = o.attempt_id"
                " JOIN plans p ON p.plan_id = a.plan_id"
                " JOIN candidates c ON c.candidate_id = p.candidate_id"
                " WHERE o.outcome_id = ?",
                (confirmation["outcome_id"],),
            ).fetchone()
            if row is None:
                raise ValueError(f"outcome 不存在：{confirmation['outcome_id']}")
            if row["outcome_class"] != "pending":
                # 第一次确认会把 outcome 晋升为 recognized_factor：非 pending 但已有确认
                # 记录 = 重复确认，走 UNIQUE 兜底报「重复」；确认从未确认过的非 pending
                # outcome 才是张冠李戴，报「只能确认 pending」
                dup = conn.execute(
                    "SELECT 1 FROM confirmations WHERE outcome_id = ? OR wq_alpha_id = ?",
                    (confirmation["outcome_id"], confirmation["wq_alpha_id"]),
                ).fetchone()
                if dup is None:
                    raise ValueError(
                        f"只能确认 pending 的 outcome（当前 {row['outcome_class']}）"
                    )
                raise sqlite3.IntegrityError(
                    f"重复确认：outcome {confirmation['outcome_id']} 或"
                    f" Alpha {confirmation['wq_alpha_id']} 已有确认记录"
                )
            if (
                row["wq_alpha_id"] is None
                or row["wq_alpha_id"] != confirmation["wq_alpha_id"]
            ):
                raise ValueError(
                    "确认的 Alpha ID 必须与该 attempt 落账的 wq_alpha_id 一致"
                )
            if not conn.execute(
                "SELECT 1 FROM observations WHERE attempt_id = ? AND obs_id = ?",
                (row["attempt_id"], confirmation["evidence_ref"]),
            ).fetchone():
                raise ValueError("确认的证据必须是该 attempt 的观测（obs_id 不匹配）")
            for key in ("confirmed_by", "feedback"):
                if not str(confirmation[key]).strip():
                    raise ValueError(f"{key} 必须非空白——点链接不算确认")
            conn.execute(
                "INSERT INTO confirmations"
                " (confirmation_id, outcome_id, wq_alpha_id, confirmed_by, feedback, evidence_ref, confirmed_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (
                    confirmation["confirmation_id"],
                    confirmation["outcome_id"],
                    confirmation["wq_alpha_id"],
                    confirmation["confirmed_by"],
                    confirmation["feedback"],
                    confirmation["evidence_ref"],
                    now_rfc3339(),
                ),
            )
            # 晋升由 trg_confirmations_auto_promote 在 INSERT 同事务完成
            return confirmation["confirmation_id"]

    def recognized_confirmation(
        self, alpha_id: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """认可因子的 (outcome, confirmation)——「什么算已确认可操作态」的单源
        判定（cmd_submit 等操作入口共用；render/publish 各自的消息文案与这
        两个 ValueError 对齐）。非认可因子 / 确认记录缺失都 loud fail。"""
        outcome = self.get_outcome_by_alpha(alpha_id)
        if outcome is None or outcome["outcome_class"] != "recognized_factor":
            raise ValueError(f"Alpha {alpha_id} 不是已确认的认可因子")
        confirmation = self.get_confirmation(outcome["outcome_id"])
        if confirmation is None:
            raise ValueError(f"确认记录缺失（库损坏）：{outcome['outcome_id']}")
        return outcome, confirmation

    def get_submission(self, alpha_id: str, state: str) -> dict[str, Any] | None:
        """该 (alpha, state) 的在案提交行——幂等键 (wq_alpha_id, state) 的单点
        查询（CLI 前置短路与 submit() 幂等共用；UNIQUE 约束是最后兜底）。"""
        row = self.conn.execute(
            "SELECT * FROM submissions WHERE wq_alpha_id = ? AND state = ?",
            (alpha_id, state),
        ).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def _validated_platform_evidence(value: Any, verified_at: str | None) -> str | None:
        """平台核验列的配对校验（boundary 评审 P2-2）——行落定不可改删，
        坏行会永久楔死该 Alpha 的档案渲染：

        - 同置同空：platform_evidence 与 verified_at 必须成对出现/成对缺省
          （只给一半：要么渲染出 status=None，要么核验证据被静默不渲染）；
        - 非空时必须是合法 JSON 对象且含非空 status 键（渲染层 json.loads +
          pe.get('status') 的前置——'null'/'[1]' 会在渲染时 AttributeError）。
        """
        import json as _json

        if value is None:
            if verified_at is not None:
                raise ValueError(
                    "verified_at 有值而 platform_evidence 为空——核验列必须成对"
                )
            return None
        if verified_at is None:
            raise ValueError(
                "platform_evidence 有值而 verified_at 为空——核验列必须成对"
            )
        try:
            parsed = _json.loads(str(value))
        except ValueError as exc:
            raise ValueError(
                f"platform_evidence 必须是合法 JSON（渲染层会解析）：{exc}"
            ) from exc
        # status 必须是非空字符串（双谱系轮 3 同点 P3：str(None)="None" truthy
        # 会放行 {"status": null}，渲染出 status=None）——类型收紧而不是 strip 判空
        status_val = parsed.get("status") if isinstance(parsed, dict) else None
        if not isinstance(status_val, str) or not status_val.strip():
            raise ValueError(
                "platform_evidence 必须是 JSON 对象且 status 为非空字符串（渲染摘要用）"
            )
        # 平台状态值过 Cc 闸（双谱系轮 1 A-5）：fetch_alpha_status 只验「非空非空白」，
        # "AB\nCD".strip() 非空可过——换行/ESC 会拼进 CLI 输出与档案正文
        # （check.sh Cc 闸拒整份档案 = 该 Alpha 永久卡闸），入账前拦
        from .models import has_control_characters

        for k, v in parsed.items():
            if isinstance(k, str) and has_control_characters(k):
                raise ValueError("platform_evidence 的键含控制字符——拒绝")
            if isinstance(v, str) and has_control_characters(v):
                raise ValueError(
                    f"platform_evidence 的 {k} 含控制字符（会拼进档案正文）——拒绝"
                )
        return str(value)

    def submit(self, submission: dict[str, Any]) -> dict[str, Any]:
        """平台 Submit 记账（issue #96 写/落）：append-only，不改任何现有行。

        与 confirm 同款纪律：人给明确反馈（submitted_by/evidence 非空白 + 文本闸）、
        留痕不可变（触发器禁改删）、绑定事实链（confirmation 在案、Alpha 一致、
        outcome 已 recognized_factor——SQL 触发器是最后一道闸，顺序即防线）。
        幂等与 confirm 有一处**差异**：重复提交同 (alpha, state) = no-op 返回
        在案行而非 loud fail——confirm 的重复意味着有人想改不可逆晋升史，submit
        是纯追加记录，重复最可能的原因是「忘了记过」（对齐 reclassify 的 already
        语义）。回退（active 后再记 submitted）Python 前置与触发器双拦。
        """
        # 输入自检在最前（不依赖台账状态）：远端 ID 域 + 进档案正文的 Cc+PATTERNS
        # 全闸——直调本方法与 CLI 同一套，不留绕过口
        if not valid_remote_id(submission["wq_alpha_id"]):
            raise ValueError(
                f"wq_alpha_id 必须是真实非占位的 {REMOTE_ID_RULE}（尾换行/None/NULL 都拒）"
            )
        _text_gate(submission["submitted_by"], "submitted_by")
        _text_gate(submission["evidence"], "evidence")
        evidenced_at = normalize_grant_time(submission["evidenced_at"], "evidenced_at")
        verified_at = normalize_grant_time(submission.get("verified_at"), "verified_at")
        platform_evidence = self._validated_platform_evidence(
            submission.get("platform_evidence"), verified_at
        )
        state = submission["state"]
        if state not in ("submitted", "active"):
            raise ValueError(f"state 只能是 submitted/active（当前 {state!r}）")
        # 身份复核（双谱系轮 1 A-3）：内容寻址身份必须与内容一致——用归一后的
        # evidenced_at 重算（CLI 同源），伪造/漂移 ID 破坏审计链，最后一道闸拦
        expected_id = submission_identity(
            submission["wq_alpha_id"],
            state,
            submission["submitted_by"],
            submission["evidence"],
            evidenced_at,
        )
        if submission["submission_id"] != expected_id:
            raise ValueError(
                "submission_id 与提交内容不符（按 identity.submission_identity "
                "重算不一致）——身份与内容必须一致"
            )
        with self.atomic() as conn:
            # 幂等短路（事务内查）。并发注记：BEGIN IMMEDIATE 串行化写者，
            # 短路与 INSERT 之间跨进程无插入窗口；下方 UNIQUE catch 是够不着
            # 的防御（未来换存储引擎时的兜底），保留无害
            row = self.get_submission(submission["wq_alpha_id"], state)
            if row is not None:
                return {"already": row}
            # 绑定前置（人话版；SQL 触发器兜裸 SQL）
            bind = conn.execute(
                "SELECT o.outcome_class FROM confirmations c"
                " JOIN outcomes o ON o.outcome_id = c.outcome_id"
                " WHERE c.confirmation_id = ? AND c.wq_alpha_id = ?",
                (submission["confirmation_id"], submission["wq_alpha_id"]),
            ).fetchone()
            if bind is None:
                raise ValueError(
                    "提交必须绑定在案的确认记录且 Alpha 一致："
                    f"{submission['confirmation_id']}"
                )
            if bind["outcome_class"] != "recognized_factor":
                raise ValueError(
                    f"只能给认可因子记 Submit（当前 {bind['outcome_class']}）"
                )
            if (
                state == "submitted"
                and conn.execute(
                    "SELECT 1 FROM submissions WHERE wq_alpha_id = ? AND state = 'active'",
                    (submission["wq_alpha_id"],),
                ).fetchone()
            ):
                raise ValueError(
                    "该 Alpha 已记 active——状态不回退（submitted 是它的过去）"
                )
            for key in ("submitted_by", "evidence"):
                if not str(submission[key]).strip():
                    raise ValueError(f"{key} 必须非空白——点链接不算提交记账")
            try:
                conn.execute(
                    "INSERT INTO submissions"
                    " (submission_id, confirmation_id, wq_alpha_id, state,"
                    "  submitted_by, evidence, evidenced_at, platform_evidence,"
                    "  verified_at, recorded_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        submission["submission_id"],
                        submission["confirmation_id"],
                        submission["wq_alpha_id"],
                        state,
                        submission["submitted_by"],
                        submission["evidence"],
                        evidenced_at,
                        platform_evidence,
                        verified_at,
                        now_rfc3339(),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                if "UNIQUE constraint failed" in str(exc):
                    # 并发对家刚落同一 (alpha, state)：转报在案（幂等），不升级
                    row = conn.execute(
                        "SELECT * FROM submissions WHERE wq_alpha_id = ? AND state = ?",
                        (submission["wq_alpha_id"], state),
                    ).fetchone()
                    if row is not None:
                        return {"already": dict(row)}
                raise
            return {"submission_id": submission["submission_id"], "state": state}

    def list_submissions_by_alpha(self, alpha_id: str) -> list[dict[str, Any]]:
        """该 Alpha 的提交记账（recorded_at 升序）——渲染档案 active 与状态历史。

        rowid 作 tiebreaker：时间戳是秒级精度，同秒两行（测试/批量回填）按
        插入序稳定排序，不抖。"""
        rows = self.conn.execute(
            "SELECT submission_id, state, submitted_by, evidence, evidenced_at,"
            "       platform_evidence, verified_at, recorded_at"
            " FROM submissions WHERE wq_alpha_id = ? ORDER BY recorded_at, rowid",
            (alpha_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_submission_alphas(self) -> set[str]:
        """有提交记账的 alpha 全集——差集报告的「记账了几条」一侧。

        一条集合查询而非逐 alpha 两次点查：问的是**存在性**（`get_submission` 是单点
        幂等键查询，拿来做全集扫描是 N+1 形态）。**不列 state 白名单**：判据与设计空间
        那句 `EXISTS (SELECT 1 FROM submissions …)` 保持同一口径——「有一条提交记账」
        即「已入池」，两态（submitted/active）对这件事无差别；这里若枚举状态词表，
        日后加第三态就会与本方法静默分叉（DDL 的 `CHECK(state IN (…))` 是今天的等价
        保证，不是明天的）。
        """
        rows = self.conn.execute(
            "SELECT DISTINCT wq_alpha_id FROM submissions"
        ).fetchall()
        return {r["wq_alpha_id"] for r in rows}

    # ---- 平台在池核对层（issue #135 下半场） ----

    def observe_pool_members(
        self, observations: Iterable[dict[str, Any]], *, source: str, verified_at: str
    ) -> dict[str, Any]:
        """批量落平台在池观测（一行一 alpha，重复核验**刷新**）——**本方法不触网**。

        网络全部在写事务之外（storage 纪律）：调用方先把整批观测拉回来，这里只
        做一次原子写。**有意 upsert 而非 append-only**——本表是平台事实的缓存、
        可复验，与 submissions（人手断言、不可变）分表正是为了不混两种强度的证据。

        `first_verified_at` 只在初见时写一次（历史不丢）；status **单调**：在案
        ACTIVE 遇上平台报别的状态时**不写、并如实报回**——「池子只增不减」是假设，
        平台若证伪它，那是要给人看的事实，不是可以静默吞掉的噪声。裸 SQL 另由
        `pool_members` 上的**四道守卫**兜底（普通降级 / 显式删除 / 换态 REPLACE /
        改主键，见 `schema.py` 各臂的来由）——本方法那几条 `WHERE` 只守自己这条路。

        ⚠️ **两句话的射程不一样，别读混**（轮 3 两谱系各自点到，故写明）：
        - 「status 单调」是**库级**保证——四道守卫，任何连接、任何 DML 形态都拦得住；
        - 「`first_verified_at` 只写一次」是**这条写入路径**的性质，不是库级不变式
          （裸连接的同值 REPLACE / 普通 UPDATE 都改得动它，与 `platform_evidence`、
          `source` 这些缓存列同等，见 `test_active_row_cannot_be_replaced_away` 末尾
          钉住的那条边界）。**判据**：本表被库保证的只有「在池不可逆」这一条；
          缓存列的正确性靠「只有这一个写者」，不靠守卫。补字段级守卫会连带禁掉
          合法的历史纠正，且拦不住同一族的其它列——不补是判过的，不是没想到。

        返回 {"new": n, "refreshed": n, "regressed": [人话描述, …],
        "rejected": [人话描述, …]}。

        **单条坏数据不楔死整层**（pr-ready 三路同点 P2：boundary 实测微秒级
        `dateSubmitted`、concurrency 实测 `stage` 带换行，均整批回滚 0 行）：观测
        之间彼此独立，一行坏值不该让另外 40 条网络 GET 白做——更坏的是**平台若
        长期这么返回，每次核对都同样失败，这层就永久停更**（正是本 PR 要治的
        盲窗，只不过换了个成因）。故**形态类**失败逐条丢进 `rejected` 回报；
        而 sqlite 约束/连接类异常照旧上抛——那些是本仓自己的 bug，该响亮。
        """
        from .identity import canonical_json

        verified_at = normalize_grant_time(verified_at, "verified_at")
        if verified_at is None:
            raise ValueError("verified_at 必须给出（观测时刻是这层数据的一半信息）")
        _text_gate(source, "source")
        # 空白非空是**另一条闸**（_text_gate 只管控制字符与负例词）：空状态落库
        # 会把「核过、不在池」写成一个谁也读不懂的值。DDL 的 trim 守卫是兜底
        # （裸 SQL 那道），Python 前置在直调路径上先响亮报错
        if not isinstance(source, str) or not source.strip():
            # isinstance 先于 strip：`_text_gate` 走 `str(value)`，None 会被它当
            # 「"None"这个字符串」放行，随后 strip 抛 AttributeError——非受控异常
            # （评审点名）。这类调用方契约的错该是 ValueError，不是堆栈
            raise ValueError("source 必须是非空字符串——空值答不出「这些观测哪来的」")
        counts: dict[str, Any] = {
            "new": 0,
            "refreshed": 0,
            "regressed": [],
            "rejected": [],
        }
        with self.atomic() as conn:
            for obs in observations:
                alpha = obs["wq_alpha_id"]
                # 分界线：**调用方契约**（这一条）与**平台形态**（下面那个 try）。
                # 前者的坏值只可能出在本仓自己身上——直调本方法传了空状态、假 ID，
                # 那是 bug，该响亮（`test_observe_input_gates` 锁的就是这条）；
                # 后者是平台真会这样返回的东西，每次运行都原样复发，逐条丢才不楔死。
                status = obs["platform_status"]
                # 空白非空同 source：判据只认 'ACTIVE'，别的值一律不进禁区——
                # 但一个空串答不出「核过什么」，不该被当成「不在池」静默存下。
                # isinstance 先于 strip，理由同 source（None 会在 strip 上抛
                # AttributeError 而不是 ValueError）
                if not isinstance(status, str) or not status.strip():
                    raise ValueError("platform_status 必须是非空字符串")
                if not valid_remote_id(alpha):
                    raise ValueError(
                        f"wq_alpha_id 必须是真实非占位的 {REMOTE_ID_RULE}"
                        f"（表格里的 {alpha!r} 不是）"
                    )
                # 平台形态类校验整块进 try：坏行**逐条丢弃并点名**，不拖垮同批其余
                # 观测（见 docstring）。只吃 ValueError——那是本方法自己那几道闸的
                # 出口；sqlite 约束/连接异常不在其列，照旧上抛。
                try:
                    # 平台文本过自由文本闸（Cc / 负例词）：`fetch_alpha_status`
                    # 只验「非空非空白」，换行能过——它拼进 CLI 输出与档案正文
                    _text_gate(status, "platform_status")
                    # dateSubmitted 可为 None（未提交）——归一成 UTC Z 再落，混 offset
                    # 会让日后的字符串比较判错。平台给非秒级形态（微秒）时这里抛，
                    # 属**平台形态漂移**，逐条丢而不是整批丢
                    date_submitted = normalize_grant_time(
                        obs.get("date_submitted"), "date_submitted"
                    )
                    # 平台原文过**同一道**核验列闸（与 submit 单源）：渲染层会
                    # json.loads 它，且平台给的值会拼进 CLI 输出与档案正文——
                    # `fetch_alpha_status` 只验「非空非空白」，"AB\nCD" 恰恰能过，
                    # 那会让整份档案卡在 Cc 闸上（实证见该函数的轮 1 A-5 注释）。
                    # 直写 canonical_json 只留了 DDL 的 json_valid，形态与 Cc 两道闸都没了
                    evidence = self._validated_platform_evidence(
                        canonical_json(obs["platform_evidence"]), verified_at
                    )
                except ValueError as exc:
                    counts["rejected"].append(f"{alpha}（{exc}）")
                    continue
                prev = conn.execute(
                    "SELECT platform_status FROM pool_members WHERE wq_alpha_id = ?",
                    (alpha,),
                ).fetchone()
                if prev is None:
                    conn.execute(
                        "INSERT INTO pool_members (wq_alpha_id, platform_status,"
                        " date_submitted, platform_evidence, first_verified_at,"
                        " last_verified_at, source) VALUES (?,?,?,?,?,?,?)",
                        (
                            alpha,
                            status,
                            date_submitted,
                            evidence,
                            verified_at,
                            verified_at,
                            source,
                        ),
                    )
                    counts["new"] += 1
                elif (
                    prev["platform_status"] == POOL_ACTIVE_STATUS
                    and status != POOL_ACTIVE_STATUS
                ):
                    counts["regressed"].append(
                        f"{alpha}（在案 ACTIVE，平台现报 {status}）"
                    )
                else:
                    conn.execute(
                        "UPDATE pool_members SET platform_status = ?,"
                        " date_submitted = ?, platform_evidence = ?,"
                        " last_verified_at = ?, source = ? WHERE wq_alpha_id = ?",
                        (status, date_submitted, evidence, verified_at, source, alpha),
                    )
                    counts["refreshed"] += 1
        return counts

    def list_alpha_ids(self) -> list[str]:
        """全部已落账的 wq_alpha_id（去重、稳定序）——平台在池核对的**作用域**。

        取**全量**而非 B 分母：池子是账号级的，核对的作用域是「手上所有已知
        alpha」，不是「设计空间看得见的那些」——按 B 口径筛会漏掉恰恰最需要
        核对的边界个案（实证：`A10jgdgg` 是 operational_error，B 口径留它但
        任何按结局类筛的口径都会把它当噪声剔掉）。
        """
        rows = self.conn.execute(f"{KNOWN_ALPHAS_SQL} ORDER BY wq_alpha_id").fetchall()
        return [r["wq_alpha_id"] for r in rows]

    def list_pool_members(self) -> list[dict[str, Any]]:
        """核对层全量（alpha 升序）——差集报告与设计空间的读法共用一张表。"""
        rows = self.conn.execute(
            "SELECT wq_alpha_id, platform_status, date_submitted,"
            "       first_verified_at, last_verified_at, source"
            " FROM pool_members ORDER BY wq_alpha_id"
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- 摘要（CLI 只格式化，查询都住这里） ----

    def list_inflight(self) -> list[dict[str, Any]]:
        """在途 attempt（submitting/submitted/ambiguous）——resume 与人工排查共用。

        resume 契约：submitting 残留只许 →ambiguous（人查平台决议），绝不许重新 POST。
        输出前过 Location 白名单：坏行（手工 SQL 绕过写入口的）不进 resume 流——
        resume 会带着会话 cookie GET 这个 URL，不能发给外站。
        """
        rows = self.conn.execute(
            "SELECT attempt_id, plan_id, status, remote_location, simulation_id,"
            "       consumed_at, status_entered_at"
            " FROM attempts WHERE status IN ('submitting','submitted','ambiguous')"
            " ORDER BY status_entered_at"
        ).fetchall()
        out = []
        for row in rows:
            d = dict(row)
            d["location_rejected"] = False  # 恒有此键——下游 resume 统一探测不 KeyError
            if d["remote_location"] is not None and _loc_rejected(
                d["remote_location"], official_only=self._official_only
            ):
                d["remote_location"] = None  # 白名单外的 Location 不下发给 resume
                d["location_rejected"] = True  # 标记给人查（台账值是脏的）
            out.append(d)
        return out

    def outcome_counts(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT outcome_class, COUNT(*) AS n FROM outcomes GROUP BY outcome_class"
        ).fetchall()
        return {row["outcome_class"]: row["n"] for row in rows}

    def success_count(self) -> int:
        """成果数 = counts_as_success 之和：recognized 且 generated 才计 1，replay 恒 0。"""
        row = self.conn.execute(
            "SELECT COALESCE(SUM(counts_as_success), 0) AS n FROM outcomes"
        ).fetchone()
        return row["n"]

    def denominator_counts(self) -> dict[str, int]:
        """研究分母计数（B 口径视图，issue #23 拍板）。

        分母 = 台账列 included + 携带实测指标的 operational_error（研究结果
        实际拿到——check 补档被 SELF_CORR 懒计算阻塞的行，#22 实证）。落账
        原文不动（当时的诚实记录），口径在查询端解释（DENOMINATOR_B_SQL
        单源，与 design_space.collect_from_ledger 同一表达式）。
        附 included_b_metrics 键：B 视图特供行数（审计对账可分辨「原 included
        vs 有指标运行故障」——评审 P2：并桶后无区分出口）。
        """
        rows = self.conn.execute(
            "SELECT CASE WHEN " + DENOMINATOR_B_SQL + " THEN 'included'"
            " ELSE research_denominator END AS denom, COUNT(*) AS n"
            " FROM outcomes GROUP BY denom"
        ).fetchall()
        counts = {row["denom"]: row["n"] for row in rows}
        b_rows = self.conn.execute(
            "SELECT COUNT(*) AS n FROM outcomes WHERE outcome_class = 'operational_error'"
            " AND metrics IS NOT NULL AND metrics NOT IN ('null', '{}')"
            " AND metrics NOT GLOB '*: null*'"
        ).fetchone()
        counts["included_b_metrics"] = b_rows["n"]
        return counts

    def list_grants(self) -> list[dict[str, Any]]:
        """授权清单 + 消耗数，一条 GROUP BY 出全部（不在调用方逐行再查）。"""
        rows = self.conn.execute(
            "SELECT g.grant_id, g.max_simulations, g.authorized_by, g.not_after, g.kind,"
            "       COUNT(a.consumed_at) AS consumed"
            " FROM grants g"
            " LEFT JOIN plans p ON p.grant_id = g.grant_id"
            " LEFT JOIN attempts a ON a.plan_id = p.plan_id AND a.consumed_at IS NOT NULL"
            " GROUP BY g.grant_id ORDER BY g.registered_at, g.grant_id"
        ).fetchall()
        return [dict(row) for row in rows]

    # ---- 执行器（PR3）查询面：同样只在这里写 SQL ----

    def get_plan(self, plan_id: str) -> dict[str, Any] | None:
        """plan 行 + 候选来源（run 入口与档案渲染都要 source，join 一次给全）。"""
        row = self.conn.execute(
            "SELECT p.*, c.source, c.file_ref, c.origin_ref FROM plans p"
            " JOIN candidates c ON c.candidate_id = p.candidate_id"
            " WHERE p.plan_id = ?",
            (plan_id,),
        ).fetchone()
        return dict(row) if row else None

    def list_attempts(self, plan_id: str) -> list[dict[str, Any]]:
        """某 plan 的全部 attempt（run 防重跑与编号推进用）。"""
        rows = self.conn.execute(
            "SELECT attempt_id, attempt_no, status FROM attempts WHERE plan_id = ?"
            " ORDER BY attempt_no",
            (plan_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_attempt(self, attempt_id: str) -> dict[str, Any] | None:
        """单条 attempt 全列（resolve / 续跑驱动的读入快照）。"""
        row = self.conn.execute(
            "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()
        return dict(row) if row else None

    def attempt_holding_alpha(self, alpha_id: str) -> str | None:
        """已认领该 wq_alpha_id 的 attempt（归属唯一索引保证最多一个）。

        issue #8：平台对同表达式重放幂等返回同 alpha——落账前先查持有者，
        有主则撞闸 attempt 收口 no_value（重复验证），绝不放宽索引。
        """
        row = self.conn.execute(
            "SELECT attempt_id FROM attempts WHERE wq_alpha_id = ?", (alpha_id,)
        ).fetchone()
        return row["attempt_id"] if row else None

    def completed_without_outcome(self) -> list[str]:
        """completed 却未落 outcome 的 attempt——resume 的补分类入口。

        观测→Check→分类不在同一事务：complete 之后任何一步死掉都会留下这种行；
        不补账它们就是永远没人认领的完成记录（完成标准②的另一半）。
        """
        rows = self.conn.execute(
            "SELECT a.attempt_id FROM attempts a"
            " WHERE a.status = 'completed'"
            " AND NOT EXISTS (SELECT 1 FROM outcomes o WHERE o.attempt_id = a.attempt_id)"
            " ORDER BY a.status_entered_at"
        ).fetchall()
        return [row["attempt_id"] for row in rows]

    def failed_without_outcome(self) -> list[dict[str, Any]]:
        """failed 却未落 outcome 的 attempt（含 error 列）——孤儿收编入口。

        fail_with_outcome 之前的旧账、或绕过它的任何路径留下的行；
        evidence 取 attempts.error（关账时记的原因），恢复层据此重构造 outcome。
        """
        rows = self.conn.execute(
            "SELECT a.attempt_id, a.error FROM attempts a"
            " WHERE a.status = 'failed'"
            " AND NOT EXISTS (SELECT 1 FROM outcomes o WHERE o.attempt_id = a.attempt_id)"
            " ORDER BY a.status_entered_at"
        ).fetchall()
        return [dict(row) for row in rows]

    def plan_outcome_classes(self, plan_id: str) -> set[str]:
        """某 plan 全部 attempt 的已落分类集合（run 防重跑面：effective_negative
        封死重复提交，--again 也不能绕）。"""
        rows = self.conn.execute(
            "SELECT DISTINCT o.outcome_class FROM outcomes o"
            " JOIN attempts a ON a.attempt_id = o.attempt_id"
            " WHERE a.plan_id = ?",
            (plan_id,),
        ).fetchall()
        return {row["outcome_class"] for row in rows}

    def get_outcome(self, attempt_id: str) -> dict[str, Any] | None:
        """按 attempt 取唯一 outcome（分类幂等检查与确认渲染共用）。"""
        row = self.conn.execute(
            "SELECT * FROM outcomes WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()
        return dict(row) if row else None

    def pending_outcomes(self) -> list[dict[str, Any]]:
        """待确认清单：outcome × attempt × plan × 候选 一条 join 给全（CLI 只格式化）。"""
        rows = self.conn.execute(
            "SELECT o.outcome_id, o.metrics, o.checks, o.classified_at,"
            "       o.check_status, o.correlation_status, o.audit_status,"
            "       a.attempt_id, a.wq_alpha_id, a.completed_at,"
            "       p.plan_id, p.grant_id, c.source AS candidate_source,"
            "       c.origin_ref"
            " FROM outcomes o"
            " JOIN attempts a ON a.attempt_id = o.attempt_id"
            " JOIN plans p ON p.plan_id = a.plan_id"
            " JOIN candidates c ON c.candidate_id = p.candidate_id"
            " WHERE o.outcome_class = 'pending'"
            " ORDER BY o.classified_at"
        ).fetchall()
        return [dict(row) for row in rows]

    def pending_outcome_by_alpha(self, alpha_id: str) -> dict[str, Any] | None:
        """confirm 入口：按 Alpha ID 找 pending outcome（同上 join，加观测引用）。"""
        row = self.conn.execute(
            "SELECT o.outcome_id, o.attempt_id, o.classified_at,"
            "       obs.obs_id, obs.file_path, obs.captured_at,"
            "       c.source AS candidate_source, c.origin_ref, g.authorized_by"
            " FROM outcomes o"
            " JOIN attempts a ON a.attempt_id = o.attempt_id"
            " JOIN plans p ON p.plan_id = a.plan_id"
            " JOIN candidates c ON c.candidate_id = p.candidate_id"
            " JOIN grants g ON g.grant_id = p.grant_id"
            " JOIN observations obs ON obs.attempt_id = a.attempt_id"
            " WHERE o.outcome_class = 'pending' AND a.wq_alpha_id = ?",
            (alpha_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_confirmation(self, outcome_id: str) -> dict[str, Any] | None:
        """按 outcome 取确认记录（档案渲染需要 confirmed_at/confirmed_by）。"""
        row = self.conn.execute(
            "SELECT * FROM confirmations WHERE outcome_id = ?", (outcome_id,)
        ).fetchone()
        return dict(row) if row else None

    def get_outcome_by_alpha(self, alpha_id: str) -> dict[str, Any] | None:
        """按 Alpha ID 取唯一 outcome（确认后渲染入口）。"""
        row = self.conn.execute(
            "SELECT o.* FROM outcomes o JOIN attempts a ON a.attempt_id = o.attempt_id"
            " WHERE a.wq_alpha_id = ?",
            (alpha_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_observation_by_attempt(self, attempt_id: str) -> dict[str, Any] | None:
        """attempt 的唯一观测行（分类读回指标与档案渲染共用）。"""
        row = self.conn.execute(
            "SELECT obs_id, file_path, captured_at FROM observations WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"attempt 缺观测行（库损坏）：{attempt_id}")
        return dict(row)
