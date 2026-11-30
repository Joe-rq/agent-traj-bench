"""领域类型：四类结果 + pending 临时态、attempt 状态机、候选来源。

枚举值与 factors/wq-v1-reference/standard.md、check.sh 的字面量一一对应——
改这里必须先改契约（test_contract_sync.py 会拦）。
"""

import enum
import re
from typing import Any


class OutcomeClass(enum.StrEnum):
    """四类互斥最终结果 + pending 待确认临时态（不是第五类终态）。"""

    PENDING = "pending"
    RECOGNIZED_FACTOR = "recognized_factor"
    EFFECTIVE_NEGATIVE = "effective_negative"
    NO_VALUE = "no_value"
    OPERATIONAL_ERROR = "operational_error"


# decision_effect 取值单源（executor 落账 / 改判原语 / dossier 契约共用，
# 不允许各层自带字面量）——DECISION_EFFECT_NONE 已被 "none" 通用值覆盖不列。
DECISION_EFFECT_AWAIT_PLATFORM_CONFIRMATION = "await_platform_confirmation"
DECISION_EFFECT_BLOCK_RESUBMISSION = "block_resubmission"

# 人决议改判的留痕校验文案（cli/executor/storage 三层共用，防逐层漂移）
RECLASSIFY_AUDIT_REQUIRED = "人决议必须留痕：--by 与 --note 非空白"

# 人决议留痕的事件名（写入与去重读取两侧共用：一处写字面量、一处查字面量，
# 漂移即去重闸静默失效——那正是它要防的事）
HUMAN_RECLASSIFY_EVENT = "human_reclassify"


class AttemptStatus(enum.StrEnum):
    CREATED = "created"
    SUBMITTING = "submitting"
    SUBMITTED = "submitted"
    # POST 发出但未确认 Location：宁可停下问人也绝不重发（重发=二次计费）
    AMBIGUOUS = "ambiguous"
    COMPLETED = "completed"
    FAILED = "failed"


class CandidateSource(enum.StrEnum):
    REPLAY = "replay"
    GENERATED = "generated"


class ConfirmationStatus(enum.StrEnum):
    NOT_CONFIRMED = "not_confirmed"
    CONFIRMED = "confirmed"


# WQ 平台 Check 名（SELF_CORRELATION 与 SELF_CORR 同指一项，平台两形态都见）：
# 单源常量——wq_client 判定 / executor 分类 / design_space 提实测值共用
SELF_CORRELATION_CHECK = "SELF_CORRELATION"


def self_corr_item(checks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """checks 列表里找 SELF_CORRELATION 项（无则 None）。项形状知识单源：
    wq_client 判项级就绪与 executor reclassify 判 PENDING 共用（issue #22）。"""
    return next(
        (
            c
            for c in checks
            if isinstance(c, dict) and c.get("name") == SELF_CORRELATION_CHECK
        ),
        None,
    )


def self_corr_pending(checks: list[dict[str, Any]]) -> bool:
    """SELF_CORRELATION 项存在且 result 仍 PENDING。

    ⚠️ PENDING 不等于「排队中、迟早出」——平台只在**提交后**计算 SELF_CORR，
    未提交的 alpha 恒 PENDING（#127 实证；旧注释「懒计算队列未出」已证伪）。
    判定单源：wq_client 等待决策与 reclassify 快速拒共用（issue #22）。"""
    item = self_corr_item(checks)
    return item is not None and item.get("result") == "PENDING"


class ResearchDenominator(enum.StrEnum):
    INCLUDED = "included"
    EXCLUDED = "excluded"


class GateStatus(enum.StrEnum):
    """check / correlation / audit 三门的共享值域。"""

    PASSED = "passed"
    FAILED = "failed"
    NOT_RUN = "not_run"


class SimulationStatus(enum.StrEnum):
    COMPLETED = "completed"
    NOT_COMPLETED = "not_completed"


# 判定卡必填字段：与 check.sh 的 required_fields 逐字对齐（test_contract_sync 校验）
REQUIRED_FIELDS = [
    "schema_version",
    "record_id",
    "outcome_class",
    "counts_as_success",
    "primary_metric",
    "region",
    "universe",
    "delay",
    "ready_to_submit",
    "active",
    "human_confirmation",
    "evidence_origin",
    "simulation_status",
    "check_status",
    "correlation_status",
    "audit_status",
    "research_denominator",
    "decision_effect",
    "plan_id",
    "grant_id",
    "attempt_id",
    "wq_alpha_id",
    "raw_observation_ref",
    "operational_evidence",
    "evidence_captured_at",
    "candidate_source",
]

# recognized_factor 额外必填
RECOGNIZED_EXTRA_FIELDS = [
    "confirmation_ref",
    "confirmed_alpha_id",
    "confirmed_evidence_ref",
]

SCHEMA_VERSION = "wq-factor-dossier/v1"
PRIMARY_METRIC = "ready_to_submit"
SCOPE = {"region": "USA", "universe": "TOP3000", "delay": 1}

# RFC3339 秒级时间：正则与格式串在本仓 Python 侧的唯一来源
# （check.sh:190 那份是刻意的双实现互验拷贝，不算漂移）
RFC3339_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(Z|[+-][0-9]{2}:[0-9]{2})$"
)
RFC3339_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# WQ 远端标识（alpha/simulation id）字符域：平台契约原样（参考原同规则）。
# 「会变值的数字强转」（012345 八进制 / 0x1A / 1_000 / 1e5）由 dossier 的
# 原文-强转漂移比对拦——不收字符域（1AbC_9 是合法 ID，不该被误杀）。
# 空串/空白/占位词过不了；check.sh 有互验拷贝。
ALPHA_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
REMOTE_ID_RULE = "^[A-Za-z0-9_-]{1,64}$ 全匹配"

# 观测 = 原文 sha256 内容寻址（identity.observation_id）：台账层先保格式，
# 内容一致性（读 bytes 现算比对）由 PR3 执行器在落盘边界做
OBS_ID_RE = re.compile(r"^[0-9a-f]{64}$")

# 平台 Location 白名单（单源：client 与台账写入口共调 is_allowed_location）。
# official_only=True（生产）：仅 https + 官方域 + /simulations*，锚尾白名单字符集；
# official_only=False（stub 注入）：额外放行 http://127.0.0.1[:port]/...（本地回环）。
_REMOTE_LOCATION_RE = re.compile(
    r"^https://api\.worldquantbrain\.com/simulations[A-Za-z0-9/._?&=%-]*$"
)
_LOCAL_LOCATION_RE = re.compile(
    r"^http://(?:127\.0\.0\.1|localhost)(?::[0-9]+)?/simulations[A-Za-z0-9/._?&=%-]*$"
)


def official_only_from_base_url(base_url: str) -> bool:
    """Location 白名单模式随端点推导（client 与台账单源，不许各判各的）：
    官方 https+443 → True（仅官方域）；本地回环（stub 注入）→ False。

    非白名单 base_url（外站/官方域怪端口）不在这判——client 构造即拒，
    这里只回答「白名单该多宽」。
    """
    from urllib.parse import urlparse

    parsed = urlparse(base_url)
    effective_port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return (
        parsed.scheme == "https"
        and parsed.hostname == "api.worldquantbrain.com"
        and effective_port == 443
    )


def is_allowed_location(location: str, *, official_only: bool) -> bool:
    return _REMOTE_LOCATION_RE.fullmatch(location) is not None or (
        not official_only and _LOCAL_LOCATION_RE.fullmatch(location) is not None
    )


def simulation_id_of(location: str) -> str:
    """从 Location 提取 simulation id（与 validate_simulation_location 同一解析——
    搜索式正则会在 `sim.1` 这类含点 id 上截断，台账会落一个与远端不一致的短 id）。"""
    from urllib.parse import urlsplit

    path = urlsplit(location).path
    marker = "/simulations/"
    if not path.startswith(marker):
        raise ValueError(f"Location 必须以 /simulations/<id> 开头：{location!r}")
    sim_id = path[len(marker) :].split("/", 1)[0]
    if not sim_id:
        raise ValueError(f"Location 必须指向单个模拟：{location!r}")
    return sim_id


def validate_simulation_location(location: str, *, official_only: bool) -> None:
    """严格版 Location 校验（loud fail）：/simulations/ 非空 id、拒绝 `..` 与
    百分号编码穿越（%2e%2e 及混合编码）、拒绝集合端点。client 与台账三处
    （写闸/complete 闸/list_inflight 出栈过滤）全调这个——不许各判各的。
    """
    if "%" in location:
        # 任何百分号编码都拒：编码穿越（.%2e/%2f）解码后语义不可控，编码 id
        # 也非平台形态（WQ id 在 [A-Za-z0-9_-] 内，合法 Location 不需要编码）
        raise ValueError("simulation Location 不允许百分号编码")
    from urllib.parse import urlsplit

    parts = urlsplit(location)
    path = parts.path
    if ".." in path.split("/") or path.endswith("/."):
        raise ValueError("simulation Location 不允许路径穿越")
    # 锚定：path 必须恰以 /simulations/<非空id> 起头——/simulationsX/... 的
    # 延续路径里 find() 能找到第二个 /simulations/，非锚定会漏
    marker = "/simulations/"
    if not path.startswith(marker):
        raise ValueError("simulation Location 必须以 /simulations/<id> 开头")
    sim_id = path[len(marker) :].split("/", 1)[0]
    if not sim_id or sim_id in (".", ".."):
        # /simulations/. 经 HTTP 路径归一指向集合端点——不能定位单个模拟
        raise ValueError("simulation Location 必须指向单个模拟（/simulations/<id>）")
    # id 段过远端 ID 域（Location 字符集比 ID 域宽——含 . 的路径放进来会被
    # 提取层截断/拆账，两侧域必须一致）
    if not valid_remote_id(sim_id):
        raise ValueError(
            f"simulation Location 的 id 段不在远端 ID 域 {REMOTE_ID_RULE}：{sim_id!r}"
        )
    if not is_allowed_location(location, official_only=official_only):
        raise ValueError("simulation Location 不在白名单")


# 会变值/歧义的数字形态（bash 代理与 Python 原文扫描共用同一条；check.sh 有互验拷贝）：
# 前导零（八进制/十六进制/二进制字面量）、下划线分隔、小数形态、符号前缀、六十进制。
# 漂移比对抓不到「str(float)==raw 完美往返」（1.0）与 PyYAML 不认的 0o——代理一视同仁
NUMERIC_SHAPE_RE = re.compile(
    r"^(?:"
    r"0[0-9xXoObB].*"  # 前导零：八/十六/二进制字面量（012345/0x1A/0o17）
    r"|[0-9][0-9_]*_.*"  # 下划线分隔（1_000）
    r"|[0-9]+[.][0-9_]*(?:[eE][+-]?[0-9]+)?.*|[.][0-9_]+(?:[eE][+-]?[0-9]+)?.*"
    # 小数形态（1.0/3.14/5./.5/1.5e3/1.e3/.5E-2）；.info 不中
    r"|[+-][0-9].*"  # 符号前缀（+123/-5）
    r"|[0-9]+:[0-9]{1,2}(?::[0-9]{1,2}(?:[.][0-9]*)?|[.][0-9]+)?"
    # 六十进制（1:30/1:30.5；PyYAML 收单位数 1:5——两位锚会漏）
    r")$"
)

# 远端标识占位词：字符域内但语义为空——SQLite 会把 'None' 和真实 ID 当两个值，
# 唯一索引与确认去重因此可拆账
# 远端标识占位词（三方单源：models → schema DDL → dossier/check.sh；
# 'na' 是合法远端 ID（轮 11 决策），不在此列；n/a 含斜杠本就过不了字符域）
REMOTE_ID_PLACEHOLDERS = frozenset(
    {"", "none", "null", "unknown", "todo", "tbd", "fixme"}
)


def require_human_decision(decided_by: str, note: str) -> None:
    """人决议留痕校验（**唯一实现**：谁、依据什么）。

    **三层、共五处调用**，顺序本身就是防线：CLI 早拒（给人看的那一层，1 处）→
    executor **写决议之前**（两臂各 1 处）→ storage 原语（最后一道闸，不信调用方，
    两原语各 1 处）。

    为什么必须在写决议之前：决议一写，改判就该必达；等 storage 事后才拒，留下的就是
    「有决议、无改判」的孤儿文件。更糟的是留痕字段空白会让去重闸（要求非空白字符串）
    **不认这份文件**，重试于是不断写新的（载荷带 evidenced_at，内容寻址哈希每次不同）
    ——拒了一次，垃圾越积越多。（#57 第 8 轮评审 P1；臂二本来就校验了，臂一漏了，
    属同源 sibling 漂移。）
    """
    if not decided_by.strip() or not note.strip():
        raise ValueError(RECLASSIFY_AUDIT_REQUIRED)


def has_control_characters(text: str) -> bool:
    """控制字符判定（共享单源：CLI 确认入口 / Check 分类 / 档案渲染表格共用）。
    覆盖 C0/C1 全集（Cc 类别）——只点名的 \r\n\t\x00 会漏 ESC/VT/FF/BEL 等
    终端控制序列。"""
    import unicodedata

    return any(unicodedata.category(ch) == "Cc" for ch in text)


def valid_remote_id(value: object) -> bool:
    """远端标识的统一收口：真实 str、严格全匹配、非占位词。

    match() 会放过尾换行（$ 在 \n 前匹配）——SQLite 把 'ABC\\n' 与 'ABC' 当两个 ID，
    唯一索引与确认去重会被拆账，所以这里必须 fullmatch。
    """
    return (
        isinstance(value, str)
        and ALPHA_ID_RE.fullmatch(value) is not None
        and value.lower() not in REMOTE_ID_PLACEHOLDERS
    )
