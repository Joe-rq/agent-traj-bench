"""判定卡（wq-factor-dossier/v1）读写与校验。

与 factors/wq-v1-reference/check.sh 是同一契约的双实现：check.sh 是定标闸（bash、文本级），
本模块是系统内读写与快判（Python、结构级）。两边规则逐条对齐，test_contract_sync.py 互验。
"""

import pathlib
import re
from datetime import UTC, date, datetime
from typing import Any

import yaml

from .models import (
    ALPHA_ID_RE,
    DECISION_EFFECT_AWAIT_PLATFORM_CONFIRMATION,
    NUMERIC_SHAPE_RE,
    PRIMARY_METRIC,
    RECOGNIZED_EXTRA_FIELDS,
    REQUIRED_FIELDS,
    RFC3339_FORMAT,
    RFC3339_RE,
    SCHEMA_VERSION,
    SCOPE,
    CandidateSource,
    ConfirmationStatus,
    GateStatus,
    OutcomeClass,
    ResearchDenominator,
    SimulationStatus,
    valid_remote_id,
)

# 正文九个固定证据块（与 check.sh required_headings 逐字对齐）
REQUIRED_HEADINGS = [
    "## 一句话结论",
    "## 假设与经济逻辑",
    "## 表达式与数据",
    "## 不可变计划与授权",
    "## WQ 原始观测与指标",
    "## Check、稳健性与相关性",
    "## 分类依据与决策影响",
    "## 人工确认与状态历史",
    "## 来源链",
]

# frontmatter 渲染顺序即必填字段序；recognized 条件字段不参与固定序，按需追加

_RECORD_ID_RE = re.compile(r"^wqv1-[a-z0-9][a-z0-9._-]*$")
_PLACEHOLDER_RE = re.compile(r"^<.*>$")
# 原文扫描的 key 形态：顶格、紧跟冒号（对齐 check.sh meta_count 的 index($0, key ":")==1）
_RAW_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):")
# 平面裸标量行文法（与 check.sh flat_scalar_check 同规则）：
# 「key: value」——键顶格驼蛇、冒号后恰好一个 ASCII 空格、值不含制表符/
# 「: 」/「 #」、不以结构指示符或引号开头
_SCALAR_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*): (.*)$")
_INDICATOR_OR_QUOTE = "[]{}&*!|>?\"'#@`%,-:"

_BOOL_FIELDS = ("counts_as_success", "ready_to_submit", "active")
_ENUM_FIELDS = {
    "outcome_class": {c.value for c in OutcomeClass},
    "candidate_source": {s.value for s in CandidateSource},
    "human_confirmation": {c.value for c in ConfirmationStatus},
    "research_denominator": {d.value for d in ResearchDenominator},
    "check_status": {g.value for g in GateStatus},
    "correlation_status": {g.value for g in GateStatus},
    "audit_status": {g.value for g in GateStatus},
    "simulation_status": {s.value for s in SimulationStatus},
    "evidence_origin": {"wq_brain", "local_executor"},
}

# outcome_class 条件矩阵：逐条翻译 check.sh 的 case 分支
_CLASS_EXPECT: dict[str, dict[str, Any]] = {
    "pending": {
        "counts_as_success": False,
        "ready_to_submit": False,
        "active": False,
        "human_confirmation": "not_confirmed",
        "evidence_origin": "wq_brain",
        "simulation_status": "completed",
        "check_status": "passed",
        "correlation_status": "passed",
        "audit_status": "passed",
        "research_denominator": "included",
        "decision_effect": DECISION_EFFECT_AWAIT_PLATFORM_CONFIRMATION,
        "operational_evidence": "none",
    },
    "recognized_factor": {
        "counts_as_success": True,
        "ready_to_submit": True,
        "human_confirmation": "confirmed",
        "evidence_origin": "wq_brain",
        "simulation_status": "completed",
        "check_status": "passed",
        "correlation_status": "passed",
        "audit_status": "passed",
        "research_denominator": "included",
        "decision_effect": "promote_to_factors",
        "operational_evidence": "none",
    },
    "effective_negative": {
        "counts_as_success": False,
        "ready_to_submit": False,
        "active": False,
        "human_confirmation": "not_confirmed",
        "evidence_origin": "wq_brain",
        "simulation_status": "completed",
        "audit_status": "passed",
        "research_denominator": "included",
        "operational_evidence": "none",
    },
    "no_value": {
        "counts_as_success": False,
        "ready_to_submit": False,
        "active": False,
        "human_confirmation": "not_confirmed",
        "evidence_origin": "wq_brain",
        "simulation_status": "completed",
        "audit_status": "passed",
        "research_denominator": "included",
        "decision_effect": "none",
        "operational_evidence": "none",
    },
    "operational_error": {
        "counts_as_success": False,
        "ready_to_submit": False,
        "active": False,
        "human_confirmation": "not_confirmed",
        "research_denominator": "excluded",
        "decision_effect": "none",
        "audit_status": "passed",
    },
}


_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
# 关闭行：同类围栏符（长度≥起始）+ 纯空白结尾——带 info string（如 ```python）是开行
_FENCE_CLOSE_FMT = "{indent}{ch}{{{n},}}[ \t]*$"


def _strip_fences_and_comments(body: str) -> str:
    """正文里的代码围栏与 HTML 注释不算证据：围栏内的标题/被注释掉的块剔除。

    围栏规则与 check.sh 同步：≤3 空格缩进、反引号或波浪号起始，
    关闭围栏必须同字符且长度不短于起始（CommonMark 规则）。
    """
    out, fenced, fence_ch, fence_len, commented = [], False, "", 0, False
    close_re = None
    for line in body.splitlines(keepends=True):
        m = _FENCE_OPEN_RE.match(line)
        if m and not fenced:
            tok = m.group(1)
            fenced, fence_ch, fence_len = True, tok[0], len(tok)
            close_re = re.compile(
                "^ {0,3}" + re.escape(fence_ch) + "{" + str(fence_len) + ",}[ \t]*$"
            )
            continue
        if fenced:
            if close_re.match(line):  # 关闭必须「纯围栏符」，```python 不算
                fenced = False
            continue
        if m:  # 围栏外的开行（不可能到这，保险）
            continue
        if "<!--" in line:
            commented = True
        if not commented:
            out.append(line)
        if commented and "-->" in line:
            commented = False
    return "".join(out)


def _is_concrete(value: Any) -> bool:
    """非占位：对齐 check.sh require_concrete（大小写归一——'None'/'NULL' 也是占位）。"""
    if value is None or isinstance(value, bool):
        return False  # bool：yaml 把 on/yes 强转成 True——ID 字段读到 bool 就是占位/漂移
    text = str(value).strip()
    if (
        text.lower()
        in (
            "",
            "none",
            "null",
            "n/a",
            "na",  # 与台账 operational_evidence 占位词对齐（'na' 在远端 ID 合法，证据字段不合法）
            "unknown",
            "todo",
            "tbd",
            "fixme",
            "~",
            "on",
            "yes",
            "off",
            "no",
            "true",
            "false",  # YAML 1.1 bool 词：强转后系统读 true/false，身份漂移
            ".inf",
            ".nan",  # 浮点特殊值：解析成 float，渲染再写出 "inf"——同卡变身份
        )
    ):
        return False
    if _PLACEHOLDER_RE.match(text):
        return False
    return "待补" not in text and "待定" not in text


def render_frontmatter(fields: dict[str, Any]) -> str:
    """按必填字段序渲染 YAML 判定卡首部；recognized 条件字段按需追加。"""
    missing = [k for k in REQUIRED_FIELDS if k not in fields]
    if missing:
        raise ValueError(f"缺必填字段：{', '.join(missing)}")
    lines = ["---"]
    for key in REQUIRED_FIELDS:
        lines.append(f"{key}: {_format_value(fields[key])}")
    for key in RECOGNIZED_EXTRA_FIELDS:
        if key in fields:
            lines.append(f"{key}: {_format_value(fields[key])}")
    lines.append("---")
    return "\n".join(lines) + "\n"


# 档案正文固定九块（与 check.sh required_sections 逐字对齐；test_contract_sync 校验）
# 由 REQUIRED_HEADINGS 派生（裸段名形态）——段名只有这一份字面表（带前缀），
# 派生消灭第二份拷贝；LEDGER_OWNED_SECTIONS ⊆ 本表由 test_submit 守护测试钉住
ARCHIVE_SECTIONS = tuple(h[3:] for h in REQUIRED_HEADINGS)
# 台账所有的正文段（issue #96 写/落）：重渲染时这些段从台账取新值，其余段
# 人手判断内容优先（模块契约：判定卡=事实改事实须走台账；正文判断归维护者）。
# 数据而非分支——段的归属是合并机制的核心判据，改段名/加台账段只动这里。
LEDGER_OWNED_SECTIONS = frozenset({"人工确认与状态历史"})


def render_archive(fields: dict[str, Any], title: str, sections: dict[str, str]) -> str:
    """完整档案 = 判定卡 + 一级标题 + 九个固定正文块（check.sh 两侧同构）。"""
    missing = [s for s in ARCHIVE_SECTIONS if not str(sections.get(s, "")).strip()]
    if missing:
        raise ValueError(f"档案正文缺块或为空：{', '.join(missing)}")
    text = render_frontmatter(fields) + f"\n# {title}\n"
    for name in ARCHIVE_SECTIONS:
        text += f"\n## {name}\n\n{str(sections[name]).strip()}\n"
    return text


def _format_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        raise ValueError(
            "判定卡字段值不允许 None——渲染成 'None' 字符串会被 YAML 读成具体值"
        )
    text = str(value)
    # 手写标量渲染与 check.sh 的朴素文本解析对齐；特殊字符会产出坏 YAML——渲染侧早发现
    if (
        ": " in text
        or text[:1] == "#"
        or " #" in text
        or "\n" in text
        or "\r" in text
        or "\t" in text
        or text != text.strip()
        or text[:1] in _INDICATOR_OR_QUOTE
    ):
        raise ValueError(f"判定卡字段值含 YAML 特殊字符/结构指示符，拒绝渲染：{text!r}")
    return text


def _coerce(fields: dict[str, Any]) -> dict[str, Any]:
    """YAML 会把完整时间标量解析成 datetime——统一转回 RFC3339 字符串再校验/比对。

    带时区的保真归一为 UTC Z 形态（astimezone，不是贴 Z 标签——贴标签会把 +08:00
    的时刻静默平移 8 小时还谎称 UTC）。亚秒与裸日期不升级：两边正则都只收秒级，
    这里若截断/补午夜就会造成「dossier 收、定标闸拒」的分叉——两边同样拒绝才对。
    """
    out = dict(fields)
    for key, value in out.items():
        if not isinstance(value, (datetime, date)):
            continue
        if key != "evidence_captured_at":
            # 身份/引用字段不改写（isoformat 也算改写——空格分隔/单位数日期会被
            # 静默补零变 T 形态，bash 读原文、系统读改写值=同卡两个身份）。
            # 对象原样保留，由 validate_text 的漂移网按 isinstance 拒
            continue
        if isinstance(value, date) and not isinstance(value, datetime):
            out[key] = value  # 裸日期：不升级，秒级正则拒（与 check.sh 同拒）
            continue
        if value.microsecond:
            continue  # 亚秒：留原样，str(datetime) 不匹配秒级正则，校验拒
        if value.tzinfo:
            try:
                out[key] = value.astimezone(UTC).strftime(RFC3339_FORMAT)
            except OverflowError as exc:  # 9999-12-31 末尾负 offset → UTC 年溢出
                raise ValueError("时间归一 UTC 溢出（该时刻不可表示）") from exc
        else:
            out[key] = value.isoformat()  # 无时区：缺 offset，校验拒
    return out


def parse(text: str) -> tuple[dict[str, Any], str]:
    """解析判定卡：返回 (frontmatter dict, 正文)。结构不合法抛 ValueError。

    边界行只剥换行符后精确等于 ---（对齐 check.sh awk 的 $0=="---"）——
    带尾空格或 CR（CRLF 文件）都不收，两边同拒。
    畸形 YAML（未闭合列表等）也归一为 ValueError——调用方只该见一种拒绝。
    """
    if "\r" in text:
        raise ValueError("判定卡不允许 CR（CRLF/CR-only 文件先归一为 LF 再来）")
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].removesuffix("\n") != "---":
        raise ValueError("文件必须以 --- 开头")
    for i in range(1, len(lines)):
        if lines[i].removesuffix("\n") == "---":
            try:
                meta = yaml.safe_load("".join(lines[1:i]))
            except yaml.YAMLError as exc:
                raise ValueError(f"frontmatter 不是合法 YAML：{exc}") from exc
            if not isinstance(meta, dict):
                raise ValueError("判定卡不是 YAML 字典")
            # 平面标量文法（与 check.sh flat_scalar_check 同拒）：
            # 值不得是列表/字典——畸形或嵌套 YAML 不许从任何一侧漏过。
            # 锚点/块标量等 yaml 会静默吃掉的写法由 validate_text 的原文文法拦
            nested = [k for k, v in meta.items() if isinstance(v, (list, dict))]
            if nested:
                raise ValueError(f"frontmatter 只允许平面标量，嵌套字段：{nested}")
            # YAML 类型词键（on/yes/no→bool）：PyYAML 解析成 {True: ...}，bash 读到
            # 的是字符串键——消费者 fields.get("on") 永远拿不到，按结构非法拒
            if not all(isinstance(k, str) for k in meta):
                raise ValueError("frontmatter 键必须是字符串（YAML 类型词键被强转）")
            # yaml 静默取后值——重复键在 parse 层就拒，直调 parse 的消费者同规则
            raw_keys = [
                ln.split(":", 1)[0]
                for ln in lines[1:i]
                if _RAW_KEY_RE.match(ln.removesuffix("\n"))
            ]
            dupes = sorted({k for k in raw_keys if raw_keys.count(k) > 1})
            if dupes:
                raise ValueError(f"重复键（YAML 会静默取后值）：{dupes}")
            return _coerce(meta), "".join(lines[i + 1 :])
    raise ValueError("判定卡缺少闭合 ---")


def validate_card(fields: dict[str, Any], release: bool = False) -> list[str]:
    """结构级校验，返回违规列表（空 = 通过）。与 check.sh 规则逐条对齐。"""
    errors: list[str] = []

    for key in REQUIRED_FIELDS:
        if key not in fields or fields[key] is None or str(fields[key]).strip() == "":
            errors.append(f"字段 {key} 必须存在且非空")

    if errors:
        return errors  # 必填都缺，后面的条件判断会连锁报错，先只报必填

    def expect(key: str, expected: Any, label: str | None = None) -> None:
        if fields.get(key) != expected:
            errors.append(
                f"{label or key} 必须是 {expected!r}，实际是 {fields.get(key)!r}"
            )

    expect("schema_version", SCHEMA_VERSION)
    expect("primary_metric", PRIMARY_METRIC)
    expect("region", SCOPE["region"])
    expect("universe", SCOPE["universe"])
    expect("delay", SCOPE["delay"])

    if not _RECORD_ID_RE.fullmatch(str(fields["record_id"])):
        errors.append("record_id 必须匹配 wqv1-[a-z0-9._-]+")
    if not RFC3339_RE.match(str(fields["evidence_captured_at"])):
        errors.append("evidence_captured_at 必须是带时区的 RFC3339 秒级时间")
    else:
        try:  # 外形对了还要日历真实存在且 UTC 可表示（2026-02-31 / 25:61 /
            # +24:00 / 年 0 / 0001-01-01+23:59 下溢 / 9999-12-31-23:59 上溢都拒）
            dt = datetime.fromisoformat(str(fields["evidence_captured_at"]))
            if dt.tzinfo is not None:
                dt.astimezone(UTC)
        except (ValueError, OverflowError):
            errors.append("evidence_captured_at 不是真实存在的日历时间")
    alpha = fields["wq_alpha_id"]
    if isinstance(alpha, int) and not isinstance(alpha, bool):
        alpha = str(alpha)  # 纯数字 ID：yaml 强转成 int，字符域本身合法
    is_operational = str(fields["outcome_class"]) == "operational_error"
    # 运行故障可能根本没有 alpha（认证失败/限流）：占位表示合法——
    # 但必须落在字符域内（bash 全局正则拒 <missing> 之类，两边同规则）
    placeholder_ok = (
        is_operational and str(alpha).strip() and ALPHA_ID_RE.fullmatch(str(alpha))
    )
    if not valid_remote_id(alpha) and not placeholder_ok:
        errors.append(
            "wq_alpha_id 必须匹配 ^[A-Za-z0-9_-]{1,64}$ 且非占位词（None/NULL/尾换行都拒；"
            "operational_error 允许字符域内的占位表示）"
        )

    for key in _BOOL_FIELDS:
        if not isinstance(fields[key], bool):
            errors.append(f"{key} 只能是 true/false")
    for key, allowed in _ENUM_FIELDS.items():
        if str(fields[key]) not in allowed:
            errors.append(f"{key} 不在合法值域 {sorted(allowed)}")

    for key in ("plan_id", "grant_id", "attempt_id"):
        if not _is_concrete(fields[key]):
            errors.append(f"{key} 必须是稳定、非占位的值")
    # 身份/引用字段首字符不得为数字：数字开头会被 YAML 数字强转（012345→5349），
    # bash 读原文、系统读强转值——同卡两个身份（系统自造 ID 均字母前缀，无副作用）
    # 会变值的数字形态由原文-强转漂移比对拦（见 validate_text）；
    # 纯十进制（12345）无漂移，放行——与 bash 代理正则同一口径

    outcome = str(fields["outcome_class"])
    source = str(fields["candidate_source"])

    if fields.get("active") is True and outcome != OutcomeClass.RECOGNIZED_FACTOR:
        errors.append("active: true 只能属于 recognized_factor，且不改变主指标")

    expect_map = dict(_CLASS_EXPECT.get(outcome, {}))
    if outcome == OutcomeClass.RECOGNIZED_FACTOR and source == CandidateSource.REPLAY:
        # replay 豁免：recognized_factor 的 counts_as_success 对 generated 要求 true，
        # 对 replay 恒 false（回放确认是管道验证结论，不是新挖出的因子；发布门照样恒拒）
        expect_map["counts_as_success"] = False
    for key, expected in expect_map.items():
        expect(key, expected, f"{outcome}.{key}")

    if outcome in (
        OutcomeClass.PENDING,
        OutcomeClass.RECOGNIZED_FACTOR,
        OutcomeClass.EFFECTIVE_NEGATIVE,
        OutcomeClass.NO_VALUE,
    ):
        for key in ("wq_alpha_id", "raw_observation_ref"):
            if not _is_concrete(fields[key]):
                errors.append(f"{outcome} 的 {key} 必须是稳定、非占位的值")

    if outcome == OutcomeClass.EFFECTIVE_NEGATIVE and (
        not _is_concrete(fields["decision_effect"])
        or fields["decision_effect"] == "promote_to_factors"
    ):
        errors.append(
            "effective_negative 必须给出可执行 decision_effect，且不能是 promote_to_factors"
        )

    if outcome == OutcomeClass.OPERATIONAL_ERROR:
        if str(fields["evidence_origin"]) not in ("wq_brain", "local_executor"):
            errors.append(
                "operational_error.evidence_origin 只能是 wq_brain/local_executor"
            )
        if not _is_concrete(fields["operational_evidence"]):
            errors.append("operational_error 必须给出运行证据 operational_evidence")

    if outcome == OutcomeClass.RECOGNIZED_FACTOR:
        for key in RECOGNIZED_EXTRA_FIELDS:
            if key not in fields or not _is_concrete(fields[key]):
                errors.append(f"认可必须有唯一且具体的 {key}")
        if fields.get("confirmed_alpha_id") != fields.get("wq_alpha_id"):
            errors.append("确认的 Alpha ID 必须与 wq_alpha_id 一致")
        if fields.get("confirmed_evidence_ref") != fields.get("raw_observation_ref"):
            errors.append("确认的证据版本必须与 raw_observation_ref 一致")

    # replay 规则：回放验证管道，不计为新挖出的因子
    if source == CandidateSource.REPLAY and fields.get("counts_as_success") is True:
        errors.append("candidate_source=replay 的记录 counts_as_success 必须为 false")

    if release:
        if outcome != OutcomeClass.RECOGNIZED_FACTOR:
            errors.append(f"发布门只放行 recognized_factor；当前为 {outcome}")
        if source == CandidateSource.REPLAY:
            errors.append(
                "发布门拒绝 replay 记录进入 factors/（回放是管道验证，不是新因子）"
            )

    return errors


def validate_text(text: str) -> list[str]:
    """文本级校验：frontmatter 结构、字段计数与字面值、字面护栏、正文九块。

    check.sh 校验的是原文文本，validate_card 校验的是 YAML 强转后的值——YAML 1.1 的
    on/yes/01/1.0/亚秒时间/带引号或行内注释的标量会被强转放过，这里按原文再拦一道
    （镜像 check.sh 的朴素解析），保证两边对同一份文本同收同拒。
    """
    try:
        fields, body = parse(text)
    except ValueError as exc:
        return [str(exc)]

    # 原文扫描：边界与 parse 同一套规则；key 必须顶格紧跟冒号（对齐 check.sh meta_count）
    errors: list[str] = []
    raw: dict[str, tuple[int, str]] = {}
    for line in text.splitlines()[1:]:
        if line == "---":
            break
        # 平面裸标量文法（对齐 check.sh flat_scalar_check）：非空行必须整体匹配
        # 「key: value」——锚点 &a / 块标量 | / 引号 / 制表符 / 行内注释，
        # yaml 会静默吃掉其中大半，只有原文文法两边同拦
        if "\t" in line:  # 整行任何 tab 都拒（含值内嵌 tab），镜像 check.sh
            errors.append("frontmatter 不允许制表符")
        m = _SCALAR_LINE_RE.match(line)
        if line.strip() and not m:
            errors.append(
                "frontmatter 行必须是「key: value」（键顶格、冒号后恰好一个空格、无制表符）"
            )
        elif m:
            value = m.group(2)
            if not value:
                # 空值键没有合法语义（必填有"不能为空"兜底，非必填空值也拒——
                # 注意 "" in str 恒 True，不拆出来会误报成指示符问题）
                errors.append("frontmatter 值为空（键存在但无值）")
            elif value[:1] in _INDICATOR_OR_QUOTE:
                errors.append("frontmatter 值不得以结构指示符/引号/注释符开头")
            if ": " in value:
                errors.append("frontmatter 值内不允许「: 」")
            if " #" in value:
                errors.append("frontmatter 值内不允许行内注释")
            if value != value.strip():
                errors.append("frontmatter 值不允许首尾空白")
        match = _RAW_KEY_RE.match(line)
        if match:
            key = match.group(1)
            count, first_value = raw.get(key, (0, ""))
            raw[key] = (
                count + 1,
                first_value if count else line.split(":", 1)[1].strip(),
            )
    for key in REQUIRED_FIELDS:
        count = raw.get(key, (0, ""))[0]
        if count != 1:
            errors.append(f"字段 {key} 必须恰好出现一次，实际 {count} 次")
    for key, (count, _) in raw.items():
        if count > 1:
            errors.append(f"字段 {key} 出现 {count} 次（重复字段）")
    # 字面值护栏（仅在该字段原文恰出现一次时判；计数错误已另行报告）：
    # check.sh 按原文字符串精确比较，引号包裹/行内注释都会让它拒——这里同规则
    _literal_expect: dict[str, tuple[str, ...]] = {"delay": ("1",)}
    for key in _BOOL_FIELDS:
        _literal_expect[key] = ("true", "false")
    for key, allowed_literals in _literal_expect.items():
        if raw.get(key, (0, ""))[0] == 1 and raw[key][1] not in allowed_literals:
            errors.append(f"{key} 只能是 {'/'.join(allowed_literals)}")
    # yaml 数字强转会变值（012345→5349 八进制 / 0x1A→26 / 1_000→1000）：身份与引用
    # 字段的原文与强转后必须逐字一致，否则 bash 读 "012345"、系统读 5349——同卡两个身份。
    # bool/时间/delay 不比（语义强转本来就换表示）
    identity_fields = [
        k
        for k in (*REQUIRED_FIELDS, *RECOGNIZED_EXTRA_FIELDS)
        if k not in (*_BOOL_FIELDS, "evidence_captured_at", "delay")
    ]
    # 时间形态（与 check.sh 同一条；含空格分隔/单位数日期/裸日期——裸日期渲染时
    # str(date) 补零变 2026-09-05，同卡两个身份）
    _TIME_SHAPE_RE = re.compile(r"^[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}([Tt ]|[0-9:]|$)")
    for key in identity_fields:
        if raw.get(key, (0, ""))[0] == 1:
            raw_val = raw[key][1]
            coerced = fields.get(key)
            # 数字形态代理（models.NUMERIC_SHAPE_RE 单源，check.sh 互验拷贝）：
            # 漂移比对抓不到「str(float)==raw 完美往返」（1.0/3.14）与 PyYAML
            # 不认的 0o/0b 前缀——代理正则一视同仁
            if NUMERIC_SHAPE_RE.search(raw_val):
                errors.append(f"{key} 是会变值/歧义的数字形态（YAML 强转身份漂移）")
                continue
            if _TIME_SHAPE_RE.match(raw_val):
                errors.append(f"{key} 是时间形态（YAML 时间强转身份漂移）")
                continue
            if isinstance(coerced, (datetime, date)):
                # yaml 把时间形态解析成 datetime/date（裸日期是 date，不是 datetime
                # 子类）：身份字段吃时间强转 = bash 与系统两个身份——按漂移拒
                errors.append(f"{key} 原文 {raw_val!r} 被 YAML 时间强转，身份漂移")
            elif (
                isinstance(coerced, (int, float))
                and not isinstance(coerced, bool)
                and str(coerced) != raw_val
            ):
                errors.append(
                    f"{key} 原文 {raw_val!r} 被 YAML 数字强转为 {coerced!r}，身份漂移"
                )
    fixed_literals = {
        "schema_version": SCHEMA_VERSION,
        "primary_metric": PRIMARY_METRIC,
        "region": SCOPE["region"],
        "universe": SCOPE["universe"],
    }
    for key, literal in fixed_literals.items():
        if raw.get(key, (0, ""))[0] == 1 and raw[key][1] != literal:
            errors.append(f"{key} 必须是 {literal}")

    body_lines = set(_strip_fences_and_comments(body).splitlines())
    for heading in REQUIRED_HEADINGS:
        if heading not in body_lines:
            errors.append(f"缺少固定正文块：{heading}")

    errors.extend(pattern_guard_violations(text))
    errors.extend(validate_card(fields))
    return errors


_NEGATIVES = (
    pathlib.Path(__file__).resolve().parents[2]
    / "factors"
    / "wq-v1-reference"
    / "negatives.md"
)


# negatives.md 用 grep -E 的 POSIX 字符类（[[:space:]] 等）——BSD grep 把 \t 当字面 t、
# Python re 又不认 POSIX 类，双方言都不安全；翻译成显式 ASCII 域，两侧语义一致
_POSIX_TO_PYTHON = [
    # grep 逐行 + C locale 语义同构：正类补全 ASCII 空白（space \t \v \f \r），
    # 否定类排掉 \n（grep 的 . 与字符类都不跨行）——不补则 VT/FF 两侧分叉
    ("[^<[:space:]]", "[^< \t\v\f\r\n]"),
    ("[^[:alnum:]_]", "[^A-Za-z0-9_\n]"),
    ("[[:space:]]", "[ \t\v\f\r]"),
]


def _load_patterns() -> list[tuple[str, str]]:
    try:
        neg_text = _NEGATIVES.read_text()
    except OSError as exc:
        raise ValueError(f"找不到负例护栏文件 {_NEGATIVES}：{exc}") from exc
    # 与 check.sh fence() 同语义：所有 PATTERNS 块都收（第二块不是静默忽略）
    inside, patterns = False, []
    for line in neg_text.splitlines():
        if line == "```PATTERNS":
            inside = True
            continue
        if inside and line == "```":
            inside = False
            continue
        if not inside or not line.strip() or line.lstrip().startswith("#"):
            continue
        # check.sh 的 fence 不要求 tab（无 tab 整行当模式）；这里静默跳过会让
        # Python 护栏悄悄少一条——loud fail，让维护者把 negatives.md 写对
        if "\t" not in line:
            raise ValueError(f"negatives.md PATTERNS 行缺「模式\\t说明」分隔：{line!r}")
        raw = line.split("\t", 1)[0]
        py = raw
        for posix, python in _POSIX_TO_PYTHON:
            py = py.replace(posix, python)
        # 翻译表只认三种写法：出现新 POSIX 类时 Python 会以 nested set 的
        # 错误语义静默跑——当场拦，先补 _POSIX_TO_PYTHON
        if "[[:" in py:
            raise ValueError(f"PATTERN 含未翻译的 POSIX 字符类：{raw!r}")
        patterns.append((raw, py))
    return patterns


def pattern_guard_violations(text: str) -> list[str]:
    """字面护栏（negatives.md 的 PATTERNS 段）——与 check.sh 同一份模式、同一全文匹配。

    check.sh 对整个文件跑 PATTERNS（正文 TODO/疑似凭据等由它拦）；不在这里复刻，
    fast-path 就会比定标闸松。返回「原模式 → 命中」列表，note 不进（展示层的事）。
    """
    hits = []
    data = text.encode("utf-8")
    for raw, py in _load_patterns():
        # 与 LC_ALL=C grep -E 完全同构：按字节匹配（grep 的 . 记 1 字节，中文每字
        # 3 字节；Python 记 1 字符——间距类模式 .{0,40} 两侧会差出 2/3 距离）
        # + re.M（^/$ 按行界）
        if re.search(py.encode("utf-8"), data, re.MULTILINE):
            hits.append(f"字面护栏命中：{raw}")
    return hits
