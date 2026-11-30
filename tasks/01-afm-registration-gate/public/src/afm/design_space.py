"""设计空间账本（issue #14 完成标准 2）：表达式维度解析 + 两源聚合构建。

维度 = 字段×分母×算子×窗口×分组×第二字段×neutralization×方向。
**维度编号一律按「建维历史序」**：direction 第七维（#45 PR-A）、second_field
第八维（#52 B-2）——但 second_field 在维度键**内**排在 group 之后（追加不破坏
既有格的键形，见 _group_key）。散文里的清单只是导读，**维度清单的真相源是
`AggRow` 的字段表**。聚合自本仓台账（ledger.db +
candidates YAML）与旧仓参考原（wq_lab.sqlite，只读 mode=ro&immutable=1）。
标注三类：tested 已测 / falsified 已证伪（有效负证据）/ forbidden 禁区
（submitted/ACTIVE——SELF_CORR=自己，设计时避开）。

解析失败的片段如实标 unparsed（规则判不了的留给人），覆盖率透明进账本头部；
低于 70% 构建警告。复合字段在维度列渲染为稳定短哈希（结构不泄，红线：表达式原文永不入库）。不复制 memory 实证结论正文——账本引用其路径（铁律七）。
"""

import dataclasses
import hashlib
import json
import pathlib
import re
import sqlite3
import sys
from collections.abc import Iterable
from typing import Any

from . import paths
from .models import SELF_CORRELATION_CHECK, OutcomeClass

# 最低解析覆盖率（低于即构建警告——覆盖率不足是构建器短板，不静默吞）
MIN_PARSED_RATIO = 0.70

# 净系数判零的**相对**容差（issue #45 PR-A；轮 2 双谱系同点 + 轮 3 codex 补
# 尺度不变性）：权重是 float，`0.1+0.2-0.3` 这类数学上恒零的组合会留下
# ~5.5e-17 的舍入残渣——直接 `!= 0.0` 判不出零，会把一条近乎无信号的整行
# 实测指标记到一个并不存在的方向上（正是净系数规则要拦的伪造证据路径）。
#
# 用**相对**而非绝对容差：阈值 = _NET_REL_EPS × 该**组**的 Σ|系数|。绝对容差
# 两头都错——系数整体放大时舍入残差同比放大（越过 1e-9 就漏判成非零），整体
# 缩小时真系数被误判成零（`1e-10*X` 单组件行被整行丢掉，而 rank/相关类信号对
# 统一缩放不变，丢的是真信号）。基准取**同组**而非整行（轮 4 deepseek P2）：
# 舍入噪声只由同组系数和决定，按行取会让一个大系数组把同行另一个独立小组的
# 真系数判成零（`1e9*A + 1e-10*B` → B 格静默消失，而 B 压根没被抵消）。
# 量纲无关：噪声 ~1e-16×尺度，取 1e-12 留四个数量级余量，仍远低于真·净系数。
_NET_REL_EPS = 1e-12

# --- 解析器：顶层分组件 + 主形态匹配 ---

# 主形态（六发 + 旧仓 189 结果的主流，group_rank 167/ts_rank 116）：
#   [w*]group_rank(SIGNAL, GROUP)
#   [w*]rank(SIGNAL)                      ≡ group_rank(SIGNAL, market)（issue #52）
#   [w*]SIGNAL                            裸形态（group=None）
# SIGNAL（信号体，issue #52 起统一文法）：
#   ts_OP(FIELD[/DENOM], W) | ts_corr(FIELD[/DENOM], FIELD, W) | FIELD[/DENOM]
# 末支（无算子无窗口）只在包裹内放行——顶层裸复合式（liabilities/assets）仍如实 unparsed。
# 字段位置允许复合表达式（(vwap-close)/vwap，括号内无逗号）；分母按 '/' 拆出。
# 内层文法只在 _BARE_RE / _CORR_RE 两处定义——包裹正则只负责剥壳，inner 交它们验。
_OP = r"(?:rank|zscore|delta|mean|std_dev|decay_linear|sum|backfill|delay|quantile)"
# 双序列算子（issue #52 B-2）：与 _OP 分列——参数个数不同，混进白名单会把
# 「一个逗号」的文法假设打穿（`_BARE_RE` 只认恰好一个逗号）。
_CORR_OP = "corr"
# 分组维的「全市场」取值：`rank(X)` 是 `group_rank(X, market)` 的简写
# （issue #52 拍板二——它是**同一维缺了个取值**，不是新形态）。
MARKET_GROUP = "market"
# 字段位前导负号的**归约条件**（issue #52 评审 P1，谱系 B）：只有对字段
# 奇对称的算子才满足 f(-x) = -f(x)。
#   rank 是「单调递增、差一个截面常数」的**近似**奇（PR-A 已接受该近似：
#     rank(-x) = 1 - rank(x)，中性化后等价）；
#   std_dev 是**偶**算子：std_dev(-x) = std_dev(x) → 负号**消失**、方向不变；
#   quantile 非对称 → 负号不可归约，该片段如实 unparsed（不猜）。
# 不加区分地归 direction 会在偶算子上造出「并不存在的方向格」，而 aggregate
# 的净系数按 direction×weight 求和：`std_dev(-X,W)-std_dev(X,W)`（数学上恒零）
# 会被算成净 −2 → **凭空造出一个格并把整行指标记上去**（正是净系数规则要防的
# 伪造证据路径）；反过来 `std_dev(-X,W)+std_dev(X,W)`（≡2·std_dev）被算成 0、
# 真证据静默丢弃。真库当前 0 命中（69 个字段位负号全是 ts_rank），修的是规则。
_ODD_SIGN_OPS = frozenset(
    {
        "rank",
        "zscore",
        "delta",
        "mean",
        "sum",
        "decay_linear",
        "backfill",
        "delay",
        _CORR_OP,  # corr(-a, b) = corr(a, -b) = -corr(a, b)
    }
)
_EVEN_SIGN_OPS = frozenset({"std_dev"})
_FIELD = r"[A-Za-z_][A-Za-z0-9_]*"
# 无逗号、至多一层括号的表达式（est_eps/close、(vwap-close)/vwap、a/abs(b)）
_FIELD_EXPR = r"[^,()]*(?:\([^,()]*\)[^,()]*)*"
# 字段位的一层嵌套调用（issue #45 PR-B）：`ts_delta(sales/assets,63)`、
# `ts_delta(vec_avg(x),63)`——旧仓未解析片段里占比最大的一类主形态变体。
# 只认恰一层（内层参数用 _FIELD_EXPR，故二层嵌套仍如实 unparsed）。
# 参数非空断言（(?=[^,])，轮 3 双谱系同点）：`_FIELD_EXPR` 首段允许零长，
# 不加断言则 `ts_delta(,63)` 会被当成合法嵌套字段——非嵌套路径的
# `if not field: return None` 拦得住空分子，这条与它对齐。
_NESTED_ARG = rf"(?=\s*[^,\s]){_FIELD_EXPR}"
_NESTED_FIELD = rf"ts_{_OP}\(\s*{_NESTED_ARG}\s*,\s*\d+\s*\)"
# 字段位文法：嵌套优先（顺序有意义——_FIELD_EXPR 匹配不了含逗号的嵌套调用）
_FIELD_POS = rf"(?:{_NESTED_FIELD}|{_FIELD_EXPR})"
_BARE_RE = re.compile(
    rf"^ts_(?P<op>{_OP})\(\s*(?P<field_expr>{_FIELD_POS})"
    rf"\s*,\s*(?P<window>\d+)\s*\)$"
)
_NESTED_FIELD_RE = re.compile(rf"^{_NESTED_FIELD}$")
# 双序列信号体：两个字段位（各自可含一层无逗号括号）+ 窗口。两个位置都用
# _FIELD_EXPR（本身排除逗号），故贪婪回溯不会把逗号切错。
_CORR_RE = re.compile(
    rf"^ts_{_CORR_OP}\(\s*(?P<first>{_FIELD_EXPR})\s*,\s*(?P<second>{_FIELD_EXPR})"
    rf"\s*,\s*(?P<window>\d+)\s*\)$"
)
# 数字字面量**单源**（含前导小数与科学计数法）：`0.5` / `.5` / `1e-3` / `1.05e-3`。
# 三处共用（常量判定、hump 阈值、权重前缀）——三份手写正则必然分叉，而分叉的
# 代价实测过：`_NUMERIC_RE` 认了科学计数法而 `_WEIGHT_PREFIX_RE` 没认，
# `x>1e-3*adv20` 整条 unparsed。
_NUMBER = r"(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?"
# 权重前缀（`0.5*X`）：解析侧两个构造点共用（原先是函数内两处逐字内联）
_WEIGHT_PREFIX_RE = re.compile(rf"^(?P<w>{_NUMBER})\s*\*\s*(?P<rest>.+)$")
# 剥壳（inner 贪婪到深度 0 最后一个逗号 = group 分隔），inner 内容不做任何结构假设
_GROUPED_RE = re.compile(
    rf"^group_rank\(\s*(?P<inner>.+)\s*,\s*(?P<group>{_FIELD})\s*\)$"
)
# 无分组参数的截面排序（issue #52）：initials 只认 `rank(`——`ts_rank(` 不匹配
# （`^rank\(` 要求紧跟左括号），故与 _OP 里的 rank 不冲突。
# `.+` 虽贪婪（会吃到最后一个 `)`），但含顶层 `+`/`-` 的串进不来——它们已先被
# _split_top_level 切开；真进得来的畸形串（如 `rank(a` 这种不以 `)` 收尾的）
# 匹配不上本正则，inner 落空即如实 unparsed（boundary 审计确认无需收紧）。
_MARKET_RANK_RE = re.compile(r"^rank\(\s*(?P<inner>.+)\s*\)$")

# --- 外层算子（issue #52 A 切片：trade_when / hump） ---

# 本切片支持的外层算子。两者的条件/阈值都**不进键**时也有区别：trade_when
# 带一个条件表达式（结构化进键），hump 带一个数值阈值（不进键，拍板一第③层）。
_OUTER_OPS = ("trade_when", "hump")
# 条件的一层二元比较。**顺序有意义**：`>=` 必须排在 `>` 之前，否则
# `a >= b` 会在 `>` 处误切、右侧剩个 `= b` 解析失败。复合条件
# （`and(...)` / `&&` / `||`）按发车规格 §二如实 unparsed，不猜。
_CMP_OPS = (">=", "<=", "==", "!=", ">", "<")
# 常量（条件的另一侧 / hump 的阈值）。**含科学计数法**（谱系 B P3）：不认
# `1e-3` 会让它走 `_FIELD_EXPR` 落成 `Operand(field="1e-3")`——进键、不可重建，
# 而它其实是个常数。
_NUMERIC_RE = re.compile(rf"^-?{_NUMBER}$")
# 表达式保留字（**不是字段名**）：`_FIELD_EXPR` 吃得下它们，裸信号体分支会把
# `trade_when(c>0, and, -1)` 的 body 吃成 `field="and"`——它是**原子**、因此
# `_rebuildable=True`，会一路进账本与建议器（第二轮复核实测：`suggest` 产出
# `ts_rank(and/close, 63)` 候选，`_seen_fields` 一并被污染）。
_RESERVED_WORDS = frozenset({"and", "or", "not"})
# 无结构裸串的**分段**校验：按运算符切成若干段，每段必须是字段名。
# 覆盖「字段差/和/积」这类既有形态（`beta_30d-beta_360d`、`a*b`、`a-b-c`），
# 同时挡住「像字段名但不是」的串（`a.5`、`a AND b`、`1.05`、`.5e`）。
# **演进史（三轮，每轮都被下一轮证伪）**：黑名单 `^-?\d` → 漏前导小数点
# （`.5e-3*X` 复现方向翻转）→ 首字符判据 → 漏 `a.5`/`a AND b` → 分段判据。
_BARE_SEGMENT_RE = re.compile(rf"^{_FIELD}(?:\s*[-+*]\s*{_FIELD})*$")
# 同上，但**允许数字段**——分母位置可能是「字段−常数」这种缩放
# （`sales_x/sales_y-1`，真库实测 1 条既有表达式）。分子与配对项不适用：
# 那里 `1.05` 必须拒（第三轮的方向翻转就是它造的）。
_BARE_SEGMENT_NUM_RE = re.compile(
    rf"^(?:{_FIELD}|{_NUMBER})(?:\s*[-+*]\s*(?:{_FIELD}|{_NUMBER}))*$"
)


@dataclasses.dataclass(frozen=True)
class Operand:
    """条件的一侧操作数（issue #52 A 切片）。`field is None` = 常数。

    **系数在这一层被抹掉**（拍板一第③层：系数/数值不进键）——`1.05*adv20`
    与 `adv20` 落同一个 Operand，这正是「同格塌缩」的来源，代价由 AggRow 的
    `sharpe_min` + best_sharpe（= 同格实测上界）补偿（拍板一「格补记分布」）。
    ⚠ 不设 `sharpe_max` 字段：同格实测最高即 `best_sharpe`，另立一个是冗余
    （第五轮复核 P3 指出初版 docstring 提到了并不存在的字段）。
    """

    field: str | None  # None = 常数（`x > 0.5` 的右侧）
    op: str | None = None
    window: int | None = None


@dataclasses.dataclass(frozen=True)
class Condition:
    """外层算子的条件（拍板一第②层：字段/算子/窗口进键、系数不进键）。

    比较符**进键**：`x>0.5` 与 `x<0.5` 是两种不同的择时形态，混一格即
    #45 §4 的「真污染」。取反（`-x>0.5`）与带分母的 operand 本切片如实
    不认（语料 0 命中，不猜——见发车规格 §二）。
    """

    left: Operand
    cmp: str
    right: Operand


@dataclasses.dataclass(frozen=True)
class Component:
    """一个可解析的原子信号组件（账本维度键的来源）。

    **共现契约**（解析端保证，消费端可依赖，见 _signal_tuple）：`op is None`
    ⟺ `window is None`（无算子的裸信号体必然无窗口）；`second_field is not
    None` ⟹ `op == _CORR_OP`（第二字段只出自双序列文法）。消费端因此**不
    各自防御**——不可达的防御是没测试能证明其有用的代码；要打破这条契约，
    先改这里。
    """

    op: str | None  # ts_ 算子裸名；None = 无时序算子（issue #52：rank(-returns) 这类）
    field: str  # 分子字段
    denominator: str | None  # 分母（字段名或 abs(字段)，None=无分母）
    window: int | None  # None = 无窗口（issue #52：与 op=None 同时出现）
    group: str | None  # 分组（industry/subindustry/market/None）
    direction: int  # +1 原向 / -1 取反（issue #45 PR-A 建维、#52 扩到信号体内）——第七维
    weight: float  # 顶层权重（无显式权重 = 1.0；仅组件属性，不进聚合键）
    # 双序列算子的第二字段（issue #52 B-2：ts_corr 的第二个参数）。进维度键
    # （拍板一第②层：算子参数属「形态」，与系数/数值不同）。
    second_field: str | None = None
    # 外层算子链（issue #52 A 切片），**从外到内**：`trade_when(cond, X, -1)` →
    # `(("trade_when", Condition(...)),)`；`hump(X, t)` → `(("hump", None),)`。
    # 元组而非集合：`hump(trade_when(...), t)` 与 `trade_when(hump(...), ...)`
    # 是两条不同表达式，序必须保留。退出值/阈值是数值，按拍板一第③层**不进键**。
    # 空元组 = 无外层算子（既有格全部如此，故追加这一维不改变既有格的键值）。
    outer_ops: tuple[tuple[str, "Condition | None"], ...] = ()


@dataclasses.dataclass
class ParsedExpression:
    components: list[Component]  # 解析出的组件（可能为空 = 整条 unparsed）
    unparsed: list[str]  # 未解析开的顶层片段原文（如实保留，不猜）


def _split_top_level(expression: str) -> list[str]:
    """按深度 0 的 + / - 切分顶层（括号/函数内的符号不动）。

    切分符号并入后段（`A-B` → ['A', '-B']）：负号由 _parse_fragment 解析为
    direction=-1（issue #45 PR-A）——符号语义不丢，且因为方向自成一维，
    `-X` 不会静默并入 X 的正向格（原顾虑的消解方式变了，顾虑本身仍成立）。
    """
    parts: list[str] = []
    depth = 0
    start = 0
    for i, ch in enumerate(expression):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and ch in "+-":
            parts.append(expression[start:i])
            # 负号并入后段（符号语义不丢），加号丢弃（对加法无意义）
            start = i if ch == "-" else i + 1
    parts.append(expression[start:])
    return [p.strip() for p in parts if p.strip()]


def _split_denominator(field_expr: str) -> tuple[str, str | None]:
    """字段位按「深度 0 的最后一个 '/'」拆分子/分母。

    rpartition 会切进嵌套分母（a/abs(b/c) 会错切成 a/abs(b + c)），必须按
    括号深度找最外层。单源——单序列与双序列两个信号体共用（#52 B-2 新增
    第二个调用点时抽出来，此前是 _parse_fragment 内联的一段）。
    """
    split_at = -1
    depth = 0
    for i, ch in enumerate(field_expr):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "/" and depth == 0:
            split_at = i
    if split_at != -1:
        return field_expr[:split_at].strip(), field_expr[split_at + 1 :].strip()
    return field_expr, None


def _strip_leading_neg(text: str) -> tuple[str, bool]:
    """剥字段位/信号体的前导负号 → (余下, 是否取反)。

    单源：信号体级与字段位级两处都归 direction（issue #52 拍板④）——
    `rank(-returns)`、`ts_rank(-returns,20)`、`-ts_rank(returns,20)` 三者
    方向相同，负号写在哪一位置不改变这件事。
    """
    if text.startswith("-"):
        return text[1:].strip(), True
    return text, False


def _field_position_ok(value: str, *, allow_number: bool = False) -> bool:
    """字段位是否合法：**无结构的裸串必须是字段名**（白名单），有结构的走既有文法。

    **单源**（第三轮复核 P2）：先前这道闸只写在裸信号体分支里，而
    `_BARE_RE` / `_CORR_RE` 先行匹配、走的是 `_signal_tuple`——形成旁路：
    `ts_rank(and,5)`（保留字）、`ts_rank(1.05,5)`（数字字面量）、
    `ts_rank(foo(),5)`（空参数调用）照样被接受。三个入口共用本判据。

    白名单而非黑名单（第二轮修补的教训：黑名单永远有漏网——`^-?\\d` 漏了前导
    小数点，`.5e-3*X` 于是在第三轮完整复现了 `1e-3*X` 的方向翻转）。判定只在
    **无结构**的串上做：含括号或 `/` 的走既有 `_FIELD_EXPR` 文法（复合字段位），
    不在本闸范围。
    """
    # 空参数调用（**可带前导运算符** `+`/`*`）：`()` / `+()` / `*()` / `foo()`
    # ——合法聚合单元要非空参数。第四轮复核：只认无前导符的形态会漏掉 `+()`
    # （`ts_rank(+(),5)` 的字段位照样成格）。
    if re.fullmatch(rf"[-+*]*(?:{_FIELD})?\(\)", value):
        return False
    if "(" not in value and "/" not in value:
        # 无结构裸串：按 **`_BARE_SEGMENT_RE` 分段**校验（见那里的演进史——
        # 黑名单漏前导小数点、首字符判据漏 `a.5`，分段才闭合）。
        # allow_number：**分母位置**的常数是合法的缩放写法（`a*b/100`，
        # 真库实测 2 条既有表达式），分子与配对项不适用。
        if allow_number and _NUMERIC_RE.match(value):
            return True
        if value in _RESERVED_WORDS:
            return False
        seg_re = _BARE_SEGMENT_NUM_RE if allow_number else _BARE_SEGMENT_RE
        if not seg_re.fullmatch(value):
            return False
        # **逐段**排除保留字（第五轮复核 P3）：整体判等漏掉 `a-and-b` 的中间段
        return all(
            seg.strip() not in _RESERVED_WORDS for seg in re.split(r"[-+*]", value)
        )
    # 含**比较符/逻辑符**的串不可能是字段位（`a=(b)`、`a>b`、`x&y`）——它们
    # 走的是「含括号」的豁免支，不补这道就会成幻影格。真库 0 命中。
    return not re.search(r"[<>=!&|]", value)


def _signal_tuple(
    op: str | None,
    raw_field: str,
    window: int | None,
    second: str | None,
    negated: bool,
) -> tuple[str | None, str, str | None, int | None, str | None, bool] | None:
    """信号体元组组装（三个分支共用）：拆字段位 → 剥前导负号 → 合并两级取反。

    「字段位怎么拆、什么样算非法」的决定只在**这里**写一次——三分支各自内联
    时最可能被漏改的是覆盖最薄的裸分支（只在包裹内可达，漏改打不到既有
    测试），而字段位的非空断言本仓吃过一次（`_NESTED_ARG` 的空参数，双谱系
    同点 P2）。

    字段位前导负号能否折进 direction 取决于算子的**对称性**（见 _ODD_SIGN_OPS
    处的论证）：奇算子折进去、偶算子（std_dev）让负号**消失**、非对称算子
    （quantile）让整个片段如实 unparsed。
    """
    field, denominator = _split_denominator(raw_field.strip())
    field, field_neg = _strip_leading_neg(field)
    if not field:
        return None
    if not _field_position_ok(field):
        return None
    if denominator is not None and not _field_position_ok(
        denominator, allow_number=True
    ):
        return None
    if second is not None and not _field_position_ok(second):
        return None
    if field_neg and op is not None and op not in _ODD_SIGN_OPS:
        # 该算子对字段不是奇对称的 → 负号不可折进 direction（见 _ODD_SIGN_OPS
        # 处的论证）。裸信号体（op=None）是字段本身，取反即取反，归「奇」。
        if op in _EVEN_SIGN_OPS:
            field_neg = False  # std_dev(-x) = std_dev(x)：负号消失、方向不变
        else:
            return None  # 非对称算子（如 quantile）：归约不成立，不猜
    return (op, field, denominator, window, second, negated ^ field_neg)


def _parse_signal(
    text: str, *, allow_bare: bool
) -> tuple[str | None, str, str | None, int | None, str | None, bool] | None:
    """信号体 → (op, 分子, 分母, 窗口, 第二字段, 是否取反)；None = 不认。

    信号体与字段位的**前导**负号都归 direction（issue #52 拍板④）：rank 单调递增，
    `rank(-x)` 与 `-rank(x)` 只差一个截面常数、方向相同，故负号出现在信号体
    内还是包裹外不改变它「取反」的身份——统一一维，`_rebuildable` 才放行
    （留在字段位则 field=`-returns` 非原子，账本脱敏、建议器拒收）。
    **连带**：既有字段位的 `-returns`（`ts_rank(-returns,20)` 形态）随之并入
    `field=returns` + `direction=-1` 格。

    allow_bare：无算子无窗口的裸信号体是否放行。**只在包裹内为真**——顶层
    裸复合式（liabilities/assets）不是一个信号形态，如实 unparsed（#52 §一
    单列的那 33 个片段）。

    双序列的**第二字段不拆分母**（它是配对项不是分母）；第一字段照拆。
    """
    s, negated = _strip_leading_neg(text.strip())
    if not s:
        return None
    c = _CORR_RE.match(s)
    if c:
        # 两个字段位的前导负号都归 direction（issue #52 评审 A-P1-1）：相关系数
        # 对**任一**输入的取反都翻转符号，故 `ts_corr(a,-b,W)` ≡ `-ts_corr(a,b,W)`；
        # 留在 second_field 里则落成非原子的 `-b`（脱敏 + 建议器拒收）。
        first, first_neg = _strip_leading_neg(c.group("first").strip())
        second, second_neg = _strip_leading_neg(c.group("second").strip())
        if not first or not second:
            return None
        # **归一参数顺序**（issue #52 评审 B-P2，A 复核时升级为必修）：corr 对
        # 两参数对称，`ts_corr(a,b,W) ≡ ts_corr(b,a,W)`。不归一，同一信号的两
        # 种写法就落两格（证据拆半、净系数归并不上），而且下游以 `field` 判正交
        # 源时会把它俩当成一对正交信号、生成 `0.95*corr(a,b) + 0.05*corr(b,a)`
        # ——实质是同一个信号自己混合自己，白烧一发预算（issue #8 同款路径）。
        # 在**剥负号之后**比较：这样 `ts_corr(a,-b,W)` 与 `ts_corr(-b,a,W)` 也落
        # 同一格。字典序是任意的，但确定性即可（往返只需稳定）。
        if second < first:
            first, second = second, first
        return _signal_tuple(
            _CORR_OP,
            first,
            int(c.group("window")),
            second,
            negated ^ first_neg ^ second_neg,
        )
    b = _BARE_RE.match(s)
    if b:
        return _signal_tuple(
            b.group("op"), b.group("field_expr"), int(b.group("window")), None, negated
        )
    if allow_bare and re.fullmatch(_FIELD_EXPR, s):
        # `_FIELD_EXPR` 太宽（允许空格、`*`、比较符），裸分支必须自己挡掉两类
        # 伪装成字段的串（第二轮复核 P1-①/P2-①，实测触发）：
        #   数字字面量：`trade_when(c>0, ts_rank(x,5)+1.05, -1)` → `field="1.05"`；
        #     更重的是 `1e-3*X`——`_split_top_level` 先在深度 0 的 `-` 处切，
        #     切成 `1e` 与 `-3*X`，后者剥成 weight=3、**direction=-1**，整条
        #     表达式的实测指标被记到一个**方向相反**的格上，且 `unparsed=[]`
        #     让它计为完全解析（顶层同形态只是 unparsed 兜底）。
        #   保留字：`and`/`or`/`not` 不是字段名（见 _RESERVED_WORDS）。
        # **白名单**判定，不是黑名单（第二轮修补的教训：黑名单永远有漏网——
        # `^-?\d` 漏了前导小数点，`.5e-3*X` 于是在第三轮完整复现了 `1e-3*X`
        # 的方向翻转）。不含结构（无括号、无 `/`）的裸串**就是字段名**：
        # 数字字面量（`1.05` / `.5` / `1e` / `.5e`）、保留字（`and`）、含空格的
        # 畸形串（`a and b`）一次全挡——它们都不是 `_FIELD`。
        # 字段位合法性**不在这一层判**——`_signal_tuple` 已经用同一个判据
        # （`_field_position_ok`）判过 field/denominator/second 三处，这里再挡
        # 一道是冗余的（反证核验自证：挡掉它，四个拒收样例仍全被拒）。
        return _signal_tuple(None, s, None, None, negated)
    return None


def _split_call_args(text: str, name: str) -> list[str] | None:
    """`name(a, b, ...)` → 参数列表；整体不被这一个调用包住则 None。

    与 `_GROUPED_RE` 同一手法（剥壳 + 深度 0 切逗号），但不写死参数个数——
    外层算子的参数数随算子而异（trade_when 3 / hump 2），写死正则会在加第三个
    算子时复制一份文法。
    """
    prefix = f"{name}("
    if not text.startswith(prefix) or not text.endswith(")"):
        return None
    inner = text[len(prefix) : -1]
    depth, args, start = 0, [], 0
    for i, ch in enumerate(inner):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return None  # 右括号先于左括号 → 不是被这一个调用包住
        elif ch == "," and depth == 0:
            args.append(inner[start:i].strip())
            start = i + 1
    if depth != 0:
        return None
    args.append(inner[start:].strip())
    return args


def _find_top_level(text: str, token: str) -> int | None:
    """token 在**深度 0**（不在任何括号内）的首次出现位置；无则 None。

    不判深度会在错误的位置切开：`ts_mean(x, 20) > 0` 的逗号与括号都在
    token 之前，按裸 `str.find` 切出来的左侧会是个畸形串。
    """
    depth = 0
    for i, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and text.startswith(token, i):
            return i
    return None


def _parse_operand(text: str) -> Operand | None:
    """条件的一侧 → Operand（常数 → `field=None`）；不认返回 None（不猜）。

    走 `_parse_signal(allow_bare=True)`：条件里的裸字段（`volume > adv20`）与
    带算子的字段（`adv20 > ts_mean(adv20,20)`）共用同一套文法等闸，不另立
    第二份「什么算字段」的判据。系数前缀（`1.05*adv20`）在这一层抹掉
    （拍板一第③层）。带分母 / 双序列 / 取反的 operand 本切片不认——语料
    0 命中，不猜（发车规格 §二）。
    """
    s = text.strip()
    if not s:
        return None
    if _NUMERIC_RE.match(s):
        return Operand(field=None)
    m = _WEIGHT_PREFIX_RE.match(s)
    if m:
        s = m.group("rest").strip()
    signal = _parse_signal(s, allow_bare=True)
    if signal is None:
        return None
    op, field, denominator, window, second, negated = signal
    if denominator is not None or second is not None or negated:
        return None
    if not is_atomic_or_aggregated(field):
        # 复合 operand（`abs(x)`、`adv20*1.05`）如实不认（三源同点 P1/P2）：
        # 放行会 (a) 把带运算符的串吃成字段名凭空造格、(b) 那些格永不可重建
        # （`_condition_rebuildable` 会拒）、(c) 经 `_families` 各占一族、
        # 经 `_seen_fields` 污染开族判定。语料里条件两侧全是原子字段。
        return None
    return Operand(field=field, op=op, window=window)


def _parse_condition(text: str) -> Condition | None:
    """条件 → Condition（一层二元比较）；复合条件不认（#52 §四「不做递归」）。

    复合条件（`a>1 and b<2`）与多比较符（`a>b>c`）**不在这里挡**——它们被
    `_parse_operand` 的**原子闸**挡住：切出来的残侧（`1 and b<2` / `b>c`）含
    空格或运算符，`_FIELD_EXPR` 吃得下但 `is_atomic_or_aggregated` 不认，
    于是如实 unparsed。此处不再重复一道（重复的闸不可达、没有测试能证明
    它有用——反证核验实测：挡掉它，五个拒收样例仍全被原子闸拒）。

    比较符按 `_CMP_OPS` 的序试（`>=` 先于 `>`）——两字符的必须先命中，
    否则 `a >= b` 会在 `>` 处误切、右侧剩个 `= b`。
    """
    s = text.strip()
    if not s:
        return None
    for cmp_op in _CMP_OPS:
        idx = _find_top_level(s, cmp_op)
        if idx is None:
            continue
        left = _parse_operand(s[:idx])
        right = _parse_operand(s[idx + len(cmp_op) :])
        if left is None or right is None:
            return None
        return Condition(left=left, cmp=cmp_op, right=right)
    return None


def _parse_outer(fragment: str) -> tuple[str, Condition | None, str] | None:
    """片段最外层是 trade_when / hump → (算子名, 条件或 None, 内层)；否则 None。

    hump 的阈值**必须是数值**（文法是 `hump(X, 阈值)`）——非数值不认（不猜）。
    trade_when 必须恰 3 参（条件 / body / 退出值），但**退出值不验形态**：
    它不进键（拍板一第③层），且 G21 已实测平台把 `0` 与 `-1` 当等价物。
    """
    for name in _OUTER_OPS:
        args = _split_call_args(fragment, name)
        if args is None:
            continue
        if name == "trade_when":
            if len(args) != 3:
                return None
            cond = _parse_condition(args[0])
            if cond is None:
                return None
            return name, cond, args[1]
        if name == "hump":
            if len(args) != 2 or not _NUMERIC_RE.match(args[1]):
                return None
            return name, None, args[0]
        # 白名单加了算子、这里没实现——**loud fail**（sibling P2）：静默落进
        # 上一个分支会在加第三个算子时生成结构化错误的外层算子链，
        # 而那种格一路进账本、进族、进候选，没有一处会报错。
        raise AssertionError(f"未实现的外层算子：{name}")
    return None


def _parse_fragment(fragment: str, *, allow_bare: bool = False) -> list[Component]:
    """解析单个顶层片段 → 组件列表（外层算子包住多组件时返回多个）。

    返回 list 而非单个 Component（issue #52 A 切片）：`trade_when(cond,
    0.7*A+0.3*B, -1)` 的 body 是一条**复合表达式**，解析出多个组件——外层算子
    是它们的共同属性（与 group 同级）。空列表 = 不认（该片段如实 unparsed）。

    allow_bare：无算子无窗口的裸信号体是否放行。顶层为 False（顶层裸复合式
    `liabilities/assets` 不是信号形态）；**外层算子内为 True**
    （`trade_when(cond, returns, -1)` 的 body 是被包裹的信号，与 `rank(-returns)` 同理）。

    负号解析为 direction=-1 而非丢弃（issue #45 PR-A）：符号自成一维，
    `-X` 与 `X` 落不同格。**两级负号相乘**（issue #52）：片段级与信号体级各
    可能有一个前导负号，`-ts_rank(-returns, 20)` 净方向为正。外层算子的前导
    负号同样归 direction——`trade_when` / `hump` 对本切片认得的形态都是**奇**
    的（取反逐元素成立），与 `rank` 归 direction 同理。

    权重与负号的顺序：**端到端只认 `-W*X`**（负号在权重之前）。`W*-X` 走不到
    这里——_split_top_level 先在深度 0 的 `-` 处切，`0.5*-X` 已成 `['0.5*',
    '-X']` 两段（`0.5*` 无函数调用 → 残件）。下面第二个权重匹配是为 `-W*X`
    服务的（剥掉前导负号后再取权重），不是为 `W*-X` 兜底。

    外层算子在**包裹之外**剥壳、可链式（从外到内收集）。`group_rank(hump(S,t),g)`
    这种「外层算子在包裹内」的形态本切片**不认**（如实 unparsed）——账本口径
    2 条 / 全库 2 条，见发车规格 §一。
    """
    weight = 1.0
    direction = 1
    m = _WEIGHT_PREFIX_RE.match(fragment)
    if m:
        weight = float(m.group("w"))
        fragment = m.group("rest").strip()
    fragment, had_sign = _strip_leading_neg(fragment)
    if had_sign:
        direction = -1
        m = _WEIGHT_PREFIX_RE.match(fragment)  # `-0.5*X`：负号在权重之前
        if m:
            weight = float(m.group("w"))
            fragment = m.group("rest").strip()
    outer: list[tuple[str, Condition | None]] = []
    while True:
        stripped = _parse_outer(fragment)
        if stripped is None:
            break
        name, cond, inner = stripped
        outer.append((name, cond))
        fragment = inner.strip()
    if outer:
        comps: list[Component] = []
        for piece in _split_top_level(fragment):
            piece_comps = _parse_fragment(piece, allow_bare=True)
            if not piece_comps:
                # 任一片段不认 ⇒ **整个片段**不认（双谱系同点 P0：静默丢弃失败
                # 片段会让整条表达式按「完全解析」计入——残件的指标被归因给已
                # 解析的格、`include_metrics` 那道闸被绕过、覆盖率虚增）。
                # 与顶层同规：顶层任一片段失败即进 unparsed。
                return []
            comps.extend(piece_comps)
        return [
            dataclasses.replace(
                comp,
                outer_ops=tuple(outer) + comp.outer_ops,
                direction=comp.direction * direction,
                weight=comp.weight * weight,
            )
            for comp in comps
        ]
    group: str | None = None
    inner = fragment  # 无包裹 → inner 即原文，交给 _parse_signal 判形态
    g = _GROUPED_RE.match(fragment)
    if g:
        inner, group = g.group("inner"), g.group("group")
    else:
        mr = _MARKET_RANK_RE.match(fragment)
        if mr:
            inner, group = mr.group("inner"), MARKET_GROUP
    signal = _parse_signal(inner, allow_bare=allow_bare or group is not None)
    if signal is None:
        return []
    op, field, denominator, window, second_field, negated = signal
    return [
        Component(
            op=op,
            field=field,
            denominator=denominator,
            window=window,
            group=group,
            direction=direction * (-1 if negated else 1),
            weight=weight,
            second_field=second_field,
        )
    ]


def normalize_expression(expression: str) -> str:
    """空白折叠 + 逗号/括号/除号贴靠：`a , b` 与 `a, b` 是同一表达式（统计
    去重与解析共用同一归一化——两处口径必须同步，单源在此）。

    **`/` 在列内**（issue #52 评审 P1）：重建端写 `field/denominator`（无空格），
    而账本原文可能是 `field / denominator`——不折叠它，同一条表达式就会以两种
    文本存在，幂等去重按文本判 → 漏判 → 重发等价候选撞 close_duplicate_alpha
    白烧预算（issue #8 实证）。真库已命中一条（`rank(X / cap)`）。
    """
    normalized = re.sub(r"\s+", " ", expression).strip()
    return re.sub(r"\s*([(),/])\s*", r"\1", normalized)


def parse_expression(expression: str) -> ParsedExpression:
    """表达式 → 组件列表 + unparsed 片段。解析不猜：匹配不了的片段原样保留。"""
    normalized = normalize_expression(expression)
    components: list[Component] = []
    unparsed: list[str] = []
    for fragment in _split_top_level(normalized):
        comps = _parse_fragment(fragment)
        if not comps:
            unparsed.append(fragment)
        else:
            components.extend(comps)
    return ParsedExpression(components=components, unparsed=unparsed)


# --- 两源拉取 ---

# 标注优先级：禁区 > 已证伪 > 已测（同一格多结果，按最严标注——设计时按最坏避开）
_ANNOTATION_RANK = {"forbidden": 2, "falsified": 1, "tested": 0}


@dataclasses.dataclass
class ResultRow:
    """一条真实结果（本仓 outcome 或旧仓 simulation_result）。"""

    expression: str
    neutralization: str | None
    source: str  # ledger / legacy
    status: str  # 本仓 outcome_class（已提交折成 submitted）/ 旧仓 status
    sharpe: float | None
    fitness: float | None
    self_corr: float | None
    # 平台闸读数**原始条目**（本仓 outcomes.checks；旧仓无此列 ⇒ 空元组）。
    # ⚠️ 存原始条目而不是预先折好的统计：折法（按闸名汇总通过/失败）只该有一处，
    # 那是**消费侧**（`triage`）的事——在数据层再折一遍就是第二份「闸怎么算过」。
    checks: tuple[dict[str, Any], ...] = ()


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    """台账里有没有这张表。

    本模块走**只读连接、不迁移库**（`design next` 的「不写库不触网」契约），所以旧
    台账读到的就是缺表的库——直接 JOIN 会撞一句看不懂的 `no such table`。在池判据
    的两路各有自己的代际（`submissions` v20 起、`pool_members` v21 起），故判据留这
    一处通用形态：两路各写一遍就是第二份真相。

    ⚠️ **漏了任一路就是裸 traceback**（不是少一路结果）：v19 台账上 `submissions`
    不存在这件事，是本函数被推广开之前实测踩到的（pr-ready boundary 轮 P2：同一本
    账在 origin/main 跑得动，本改动后崩）。
    """
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _checks_rows(checks_json: str | None) -> tuple[dict[str, Any], ...]:
    """本仓 `outcomes.checks` → 平台闸条目（旧仓没有这一列 ⇒ 空元组）。

    ⚠️ 只**取出来**，不在这里汇总：闸名闭集与通过/失败统计是 triage（A5）的输入，
    折法只该有一处。本函数与 `_self_corr_from_checks` 各自解析一次同一份 JSON——
    两次解析换的是「两处各自的语义不必耦合」，量级可忽略（每行几十字节的 checks）。
    """
    if not checks_json:
        return ()
    try:
        checks = json.loads(checks_json)
    except (json.JSONDecodeError, TypeError):
        return ()
    if not isinstance(checks, list):
        return ()
    return tuple(c for c in checks if isinstance(c, dict))


def _self_corr_from_checks(checks_json: str | None) -> float | None:
    """本仓 outcomes.checks → SELF_CORRELATION 实测值（懒计算未出结论时为 None）。"""
    if not checks_json:
        return None
    try:
        checks = json.loads(checks_json)
    except (json.JSONDecodeError, TypeError):
        return None
    for check in checks:
        if isinstance(check, dict) and check.get("name") == SELF_CORRELATION_CHECK:
            value = check.get("value")
            # bool ⊂ int——True 会被 float() 成 1.0，显式排除
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
            return None
    return None


def collect_from_ledger(db_path: pathlib.Path) -> list[ResultRow]:
    """本仓：attempts → plans → candidates（file_ref 绝对路径的 YAML）+ outcomes。

    分母口径 = B 视图（issue #23 拍板）：included 行 + 携带实测指标的
    operational_error（storage.DENOMINATOR_B_SQL 单源——建议器看的世界 =
    ledger 摘要看的世界）。单个候选文件缺失/损坏 → 该行如实跳过 + stderr
    汇总（gitignored 运行时数据的重建场景，单个文件不该绑架整库账本）。

    **在池信号一并读入**（issue #135）：**两源并取**——submissions（人手记账）
    ∪ pool_members（`platform_status='ACTIVE'` 的平台核对，v21 起）。任一命中 ⇒
    该行 status 折成 `"submitted"` ⇒ `_annotate` 标 forbidden。修复前此处两源
    都不读，**在池的因子在设计器眼里与没测过的一样**——「同字段禁区格」这条回避
    判据在自相关共用池下静默失效（实证：Wjb8rvJG 已 ACTIVE，设计器仍对同字段
    同窗报「无同字段禁区格」）。

    两源**缺一不可**：submissions 只收认可因子（触发器强制），实证有 3/4 的池
    成员不在这条路上（`A10jgdgg` 是 operational_error 却在池——它不是漏记账，
    是结构上没路可记）；pool_members 则是平台事实的缓存，要靠 `afm pool` 核对
    才有数据。两源都空 = 退回修复前的盲态，故 `afm design next` 会打陈旧提示。
    """
    from .candidates import load_candidate
    from .storage import DENOMINATOR_B_SQL_O, POOL_ACTIVE_SQL_P

    conn = paths.connect_ro(db_path)
    conn.row_factory = sqlite3.Row
    # 在池判据的两路各有代际（submissions v20 起、pool_members v21 起），而本函数
    # 走只读连接、**不迁移库**（design next 的「不写库不触网」契约）——旧台账直接
    # JOIN 会撞一句看不懂的 `no such table`（**两路都得防**，只防 pool 那一路时
    # v19 账直接崩）。这里如实降级成「少一路数据 + stderr 点名后果」：与本函数对
    # 候选文件缺失的处置同族（运行时数据缺口不该绑架整库账本），且**明说盲态**
    # ——这正是 #135 要治的病，不能静默回去。
    has_submissions = _has_table(conn, "submissions")
    has_pool_layer = _has_table(conn, "pool_members")
    if not (has_submissions and has_pool_layer):
        missing = [
            name
            for name, ok in (
                ("submissions", has_submissions),
                ("pool_members", has_pool_layer),
            )
            if not ok
        ]
        print(
            f"警告：台账缺 {'、'.join(missing)} 表（建库早于该表）——本次「在池判据」"
            "的可用来源随之减少，这些路上的在池因子会漏判。"
            "跑一次 afm init 迁移后重试。",
            file=sys.stderr,
        )
    # 片段拼装而非整句二分：两路各自按**表代际**开关——写两个完整 SQL 各写一遍
    # 就是第二份真相。缺表那一路退化成常量 0（`0 OR EXISTS(…)` 与单臂同解），
    # 而不是留下一个引用不存在表的片段。
    # 「在池」谓词取 storage 的单源常量（带 p. 别名的版本）：判据在这一处定义，
    # 禁区 SQL / 差集报告 / 单调判断三处引用同一句，改一处即全改。
    submissions_arm = (
        "EXISTS (SELECT 1 FROM submissions s WHERE s.wq_alpha_id = a.wq_alpha_id)"
        if has_submissions
        else "0"
    )
    pool_arm = (
        f" OR EXISTS (SELECT 1 FROM pool_members p"
        f" WHERE p.wq_alpha_id = a.wq_alpha_id AND {POOL_ACTIVE_SQL_P})"
        if has_pool_layer
        else ""
    )
    try:
        rows = conn.execute(
            """SELECT a.attempt_id, o.outcome_class, o.metrics, o.checks,
                      c.file_ref, c.file_sha256,"""
            + f" {submissions_arm}"
            + pool_arm
            + """ AS submitted
               FROM attempts a
               JOIN plans p ON p.plan_id = a.plan_id
               JOIN candidates c ON c.candidate_id = p.candidate_id
               JOIN outcomes o ON o.attempt_id = a.attempt_id
               WHERE """
            + DENOMINATOR_B_SQL_O
        ).fetchall()
    finally:
        conn.close()
    results: list[ResultRow] = []
    skipped: list[str] = []
    docs: dict[str, dict] = {}  # file_ref → 候选文档（同候选多 attempt 只读盘一次）
    for row in rows:
        # SQL 已按 B 口径过滤（含带指标的 operational_error——其组件格标注
        # 走 tested：运行故障不构成证伪证据）。
        # 表达式只在 candidates YAML（gitignored，私有）：file_ref 即绝对路径。
        # verify_identity=False：账本是只读消费者，跳过按现行归一化的身份复算
        # （算法演进会让存量文件失锚）；但登记时的 file_sha256 必须匹配——
        # 它与归一化算法无关，手改文件内容（保留文件名）在这里被拒。
        doc = docs.get(row["file_ref"])
        if doc is None:
            try:
                cand_path = pathlib.Path(row["file_ref"])
                doc = load_candidate(cand_path, verify_identity=False)
                actual = hashlib.sha256(cand_path.read_bytes()).hexdigest()
                if actual != row["file_sha256"]:
                    raise ValueError(
                        "文件内容与登记时哈希不符（手改过的候选文件，拒入账本）"
                    )
            except (OSError, ValueError) as exc:
                skipped.append(f"{row['file_ref']}（{exc}）")
                continue
            docs[row["file_ref"]] = doc
        settings = doc.get("sim_settings", {})
        try:
            metrics = json.loads(row["metrics"]) if row["metrics"] else {}
        except json.JSONDecodeError:
            metrics = {}  # metrics 经 canonical JSON 写入恒合法——坏值如实降级不炸
        results.append(
            ResultRow(
                expression=doc["expression"],
                neutralization=settings.get("neutralization"),
                source="ledger",
                # submissions 两态（submitted / active）**折叠为单标记**：对
                # 「在不在自相关池里」无差别——提交即入池，禁区标注按最坏避开。
                # 词面取旧仓同名 status（「已提交」）——一个词一个意思，两边不
                # 各造一套。真实两态仍完整留在 submissions 表与档案渲染里。
                status="submitted" if row["submitted"] else row["outcome_class"],
                sharpe=metrics.get("sharpe"),
                fitness=metrics.get("fitness"),
                self_corr=_self_corr_from_checks(row["checks"]),
                checks=_checks_rows(row["checks"]),
            )
        )
    if skipped:
        print(
            f"警告：{len(skipped)} 行候选文件缺失/损坏，已跳过（不进账本）：",
            file=sys.stderr,
        )
        for entry in skipped:
            print(f"  {entry}", file=sys.stderr)
    return results


def pool_staleness(db_path: pathlib.Path) -> dict[str, Any] | None:
    """平台核对层的陈旧度（design next 的旁注）——只读，台账无这一层则 None。

    **为什么要打这个旁注**：核对是**按需**命令（design next 不触网是它的立身
    之本），于是「没人想起来跑」就是这层的固有失效模式——实测盲窗 10 天，池里
    3 个成员在设计器眼里不存在。数摆出来，盲窗自己会现形，不必靠谁想起来。

    `n_unverified` 是「手上已知 alpha 里从没核过的条数」——它不等于「不在池的
    条数」：核过而不在池的行也留在表里，正是为了把这两件事分开。
    """
    conn = paths.connect_ro(db_path)
    conn.row_factory = sqlite3.Row
    from .storage import KNOWN_ALPHAS_SQL, POOL_ACTIVE_SQL

    try:
        if not _has_table(conn, "pool_members"):
            return None
        row = conn.execute(
            f"SELECT COUNT(*) AS n, SUM({POOL_ACTIVE_SQL}) AS n_active,"
            "       MAX(last_verified_at) AS last_at FROM pool_members"
        ).fetchone()
        unverified = conn.execute(
            "SELECT COUNT(*) AS n FROM (" + KNOWN_ALPHAS_SQL + ") k"
            " WHERE NOT EXISTS (SELECT 1 FROM pool_members p"
            "                    WHERE p.wq_alpha_id = k.wq_alpha_id)"
        ).fetchone()
    finally:
        conn.close()
    return {
        "n_verified": row["n"],
        "n_active": row["n_active"] or 0,
        "last_at": row["last_at"],
        "n_unverified": unverified["n"],
    }


def collect_known_expressions(db_path: pathlib.Path) -> set[str]:
    """全量已登记候选的归一化表达式集合（幂等去重用，不看结局分母）。

    与 collect_from_ledger 的口径差：那边只取 research_denominator='included'
    （operational_error 分母外）——但 operational_error 恰是 POST 过的（平台
    有记录，重发同表达式撞幂等）。建议器的「已存在」判定必须覆盖全部登记
    候选（G13 幽灵修复的补充：分母外行同样是幽灵来源）。读盘纪律同款
    （宽松身份 + 哈希校验）；文件缺失/损坏如实跳过（stderr 不刷屏——只记条数）。
    """
    from .candidates import load_candidate

    conn = paths.connect_ro(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT file_ref, file_sha256 FROM candidates").fetchall()
    finally:
        conn.close()
    known: set[str] = set()
    skipped = 0
    for row in rows:
        try:
            cand_path = pathlib.Path(row["file_ref"])
            doc = load_candidate(cand_path, verify_identity=False)
            if hashlib.sha256(cand_path.read_bytes()).hexdigest() != row["file_sha256"]:
                raise ValueError("文件内容与登记时哈希不符")
            # expression 提取与归一化也在防线内：合法 YAML 但缺键/非字符串
            # 同属损坏文件（codex 评审 P2——try 外抛 KeyError 会中止整条命令）
            known.add(normalize_expression(doc["expression"]))
        except (OSError, ValueError, KeyError, TypeError):
            skipped += 1
            continue
    if skipped:
        print(
            f"警告：{skipped} 个候选文件缺失/损坏，未入幂等去重集（重发不受保护）",
            file=sys.stderr,
        )
    return known


def collect_from_legacy(db_path: pathlib.Path) -> list[ResultRow]:
    """旧仓参考原：只读快照打开（mode=ro&immutable=1，issue #1 起纪律）。"""
    conn = paths.connect_ro(db_path, immutable=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """SELECT e.body AS body, r.status AS status, r.sharpe, r.fitness,
                      r.self_corr, r.settings_json
               FROM simulation_results r
               JOIN expressions e ON e.expression_id = r.expression_id"""
        ).fetchall()
    finally:
        conn.close()
    results: list[ResultRow] = []
    for row in rows:
        if not row["body"]:
            # 旧库 `expressions.body` 允许 NULL（codex P2）：脏行**如实跳过**，
            # 不让 `normalize_expression(None)` 抛 TypeError 把整条
            # `design ledger` / `design next` 打崩。
            print(
                f"（跳过旧仓无 body 的结果行：status={row['status']}）",
                file=sys.stderr,
            )
            continue
        try:
            settings = json.loads(row["settings_json"]) if row["settings_json"] else {}
        except json.JSONDecodeError:
            settings = {}
        results.append(
            ResultRow(
                expression=row["body"],
                neutralization=settings.get("neutralization"),
                source="legacy",
                status=row["status"] or "",
                sharpe=row["sharpe"],
                fitness=row["fitness"],
                self_corr=row["self_corr"],
            )
        )
    return results


def _annotate(source: str, status: str) -> str:
    # 注：本仓 outcome_class 无 submitted 值（四终态）——本仓的 `submitted` 由
    # collect_from_ledger 依 submissions 记账折算而来（issue #135 已落地，原
    # 「待台账有提交信号后同步」的挂账到此为止）。
    if status in ("submitted", "ACTIVE"):
        return "forbidden"  # SELF_CORR=自己 / ALREADY_SUBMITTED——设计时避开
    if source == "ledger" and status == OutcomeClass.EFFECTIVE_NEGATIVE:
        return "falsified"  # 有效负证据：证伪假设、封死重复路径
    return "tested"


# --- 聚合与渲染 ---


@dataclasses.dataclass
class AggRow:
    """账本一行：一个维度键的聚合（多次实测折叠，最严标注）。"""

    field: str
    denominator: str | None
    op: str | None  # None = 无时序算子（issue #52）
    window: int | None  # None = 无窗口（issue #52）
    group: str | None
    neutralization: str | None
    direction: int  # +1 原向 / -1 取反——第七维（issue #45 PR-A）
    n_tested: int
    # 注意语义（轮 3 codex P1 受理为已知近似，不改语义只挑明）：best_* 是
    # 「**包含**该格的所有实测表达式里最高的那一个」——多组件表达式的指标
    # 属整条表达式，不是该格单独的信号强度。改语义会抽掉 109 条全解析结果行
    # 里 25 条的指标归属（≈23%），且与 issue #23「sharpe/fitness 两形态都
    # 保守可用照并」的既有拍板冲突——那是另一次设计，不在本 issue 范围。
    best_sharpe: float | None
    best_fitness: float | None
    self_corr: float | None  # 该格实测 SELF_CORR 的最大值（设计按最坏情况看）
    annotation: str
    # 双序列算子的第二字段（issue #52 B-2）——维度追加在既有维度之后，与
    # _group_key 同序。带默认值，故只能排在同为默认值的 sources 之前。
    second_field: str | None = None
    # 外层算子链（issue #52 A 切片）——同样追加在既有维度之后（既有格该位恒为
    # `()`，键值不变），与 _group_key 同序。
    outer_ops: tuple[tuple[str, "Condition | None"], ...] = ()
    # 格内 sharpe 的**下界**（拍板一「格补记分布」）：第③层（系数/数值不进键）
    # 的代价补偿。G20 实测反例——四个 k 落同格时 `best_sharpe` 只记 max（1.75，
    # 看起来是好族），实际它只在 k 恰好 1.0 时成立。`best_sharpe - sharpe_min`
    # 即「同格内实测差异」的下界，判读据此降级（suggest 的分布闸）。
    # 与 best_sharpe **同规更新**（同一道 include_metrics 闸，残件行不并）。
    sharpe_min: float | None = None
    sources: set[str] = dataclasses.field(default_factory=set)
    # 平台闸读数的**原始条目**（issue #149）——该格全部实测行（含残件行）的 checks 拼接。
    # ⚠️ 与 best_* 的语义差别是**刻意的**：best_* 是「指标」，指标会被未解析残件污染；
    # 闸读数是「跑没跑过、结果如何」的**事实记录**，不存在失真问题。折法在 `triage`。
    checks: tuple[dict[str, Any], ...] = ()


def _operand_sort_key(operand: Operand) -> str:
    """条件操作数的排序折值（纯字符串——见 outer_sort_key 的论证）。"""
    if operand.field is None:
        return "const"
    window = "" if operand.window is None else f",{operand.window}"
    return f"{operand.op or ''}({operand.field}{window})"


def outer_sort_key(outer_ops: tuple[tuple[str, "Condition | None"], ...]) -> str:
    r"""外层算子链的排序折值：序列化为确定性字符串（空链折 **""**）。

    排序键只承载**次序**、不承载语义（与 window_sort_key 同规）。折成**字符串**
    而非嵌套元组：链里有 `None`（hump 无条件）而窗口折值是 `int`——两者落在
    元组同一位就是 `str` 与 `int` 相比、`TypeError`。这正是 #45 那次
    `sorted({None, 63})` 的同型坑（issue #52 B-2 修过一处），换了个维度复发。

    **单源**：`dim_sort_key` 与 `suggest._selection_key` 两条排序键共用。
    """
    parts: list[str] = []
    for name, cond in outer_ops:
        if cond is None:
            parts.append(name)
            continue
        parts.append(
            f"{name}:{_operand_sort_key(cond.left)}{cond.cmp}{_operand_sort_key(cond.right)}"
        )
    return "|".join(parts)


def _group_key(comp: Component) -> tuple[Any, ...]:
    """行内净系数归并的组键 = 去掉 neutralization 与 direction 的维度前缀。

    与 _dim_key 同源（同序同字段），加维度时两处必须一起改——故收成一个
    构造点，别在两处内联同一个六元组。second_field 排末位（issue #52 B-2
    新增维度，追加在既有维度之后——不改既有格的键形状）；outer_ops 追加在
    它之后（issue #52 A 切片，同规：既有格该位恒为 `()`，键值不变）。
    """
    return (
        comp.field,
        comp.denominator,
        comp.op,
        comp.window,
        comp.group,
        comp.second_field,
        comp.outer_ops,
    )


def _dim_key(
    comp: Component, neutralization: str | None, direction: int
) -> tuple[Any, ...]:
    """维度键八元组唯一在此构造（aggregate 入 dict 的 key；加维度只改这一处）。

    direction **必填**（不取缺省）：它由调用方按行内净系数定，净符号可能与
    任一单个 comp 的符号都不同（`0.7*X-0.3*X` 净 +0.4 是正号格）。留个
    「缺省取 comp.direction」的分支只会多一条走不到的路径。
    """
    return (*_group_key(comp), neutralization, direction)


def window_sort_key(window: int | None) -> int:
    r"""窗口的排序折值：None（无窗口，issue #52 的裸信号体格）折 **-1**。

    窗口按文法是非负整数（`\d+`，0 可达——boundary 审计点出初版 docstring
    写「恒为正整数」不准），-1 与之不冲突（0 > -1，「无窗口」仍排在 0 之前）。
    排序键只承载**次序**、不承载语义。**折值规则单源**：两条排序键（design_space.dim_sort_key /
    suggest._selection_key）与 suggest._overlap_note 的显示集合三处同用。

    与「两处排序键形态不同、各自维护」并不矛盾——各自维护的是**键的形状**，
    而「缺失值怎么排」是同一个不变量。本 diff 里这一处曾要落三遍，其中
    _overlap_note 那份是靠守护测试才逮到的（`sorted({None, 63})` 抛
    TypeError），不是靠代码结构。
    """
    return -1 if window is None else window


def dim_sort_key(row: AggRow) -> tuple[Any, ...]:
    """维度排序键唯一在此构造（render_ledger 消费；加维度只改这一处）。

    str|None 维度统一 None 折空串——裸形态（denominator=None）与已归一化
    字符串可比，排序不崩不猜。**op 同理**（issue #52 起可为 None）。window
    保持数值序（不折字符串序），缺失值走 window_sort_key（折值规则单源）。
    direction 排末位（与 _dim_key 同序；int 可比，负数在前）。
    second_field 排最末（issue #52 B-2；维度追加在既有维度之后）；outer_ops
    再追加在其后（issue #52 A 切片，折值规则单源走 outer_sort_key）。
    suggest 的族序键是 3 元组（field, denominator, direction），与此键
    形态不同、各自维护（sibling 评审 P3：docstring 如实，不谎报共用）。
    """
    return (
        row.op or "",
        row.field,
        row.denominator or "",
        window_sort_key(row.window),
        row.group or "",
        row.neutralization or "",
        row.direction,
        row.second_field or "",
        outer_sort_key(row.outer_ops),
    )


# 已证伪家族实证结论的引用路径（账本与建议器两个 renderer 共用同一引用，
# 改名两处必同步的隐患单源化——铁律七：引用不复制）
MEMORY_YIELD_DESIGN_SPACE = "state/memory/20260910-yield-expression-design-space.md"


def collect_two_sources(
    legacy_db: str | None,
    *,
    missing_note: str,
) -> tuple[list[ResultRow], list[str]] | None:
    """两源拉取组装件（design ledger / design next 共用——口径单源）。

    建议器看的世界必须等于账本记录的世界：将来 collect 层加过滤只改这一处，
    不会出现「账本一份口径、建议器另一份口径」的静默分叉。返回
    (结果行, 数据源描述列表)；台账缺失返回 None（调用方给 CLI 文案与退出码）。
    missing_note：旧库未提供时的注记文案（两命令语义不同，由调用方定）。
    """
    db = paths.ledger_path()
    if not db.exists():
        return None
    rows = collect_from_ledger(db)
    sources_desc = [f"本仓 ledger.db 结果 {len(rows)} 行"]
    if legacy_db:
        legacy_path = pathlib.Path(legacy_db)
        if not legacy_path.exists():
            raise FileNotFoundError(f"参考原库不存在：{legacy_path}")
        legacy_rows = collect_from_legacy(legacy_path)
        rows.extend(legacy_rows)
        sources_desc.append(f"旧仓 {legacy_path.name} 结果 {len(legacy_rows)} 行")
    else:
        sources_desc.append(missing_note)
    return rows, sources_desc


@dataclasses.dataclass
class BuildStats:
    n_rows: int  # 结果行总数
    n_expressions: int  # 唯一表达式数（空白归一化后）
    n_fully_parsed: int  # 完全解析（有组件且无 unparsed 残件）的表达式数
    n_unparsed_fragments: int  # unparsed 片段总数
    unparsed_examples: list[
        str
    ]  # 形态签名（函数名链）——原文不入库（表达式永不入库红线）

    @property
    def parsed_ratio(self) -> float:
        return self.n_fully_parsed / self.n_expressions if self.n_expressions else 1.0


def _fragment_signature(fragment: str) -> str:
    """片段 → 形态签名：函数名链（如 trade_when>group_rank>ts_rank）。

    只保留函数名不保留字段——unparsed 示例会进入库的账本档案，
    表达式原文（含私有字段组合）永不入库（与 candidates YAML 同一红线）。
    """
    names: list[str] = []
    for m in re.finditer(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", fragment):
        if m.group(1) not in names:
            names.append(m.group(1))
    return ">".join(names) if names else "(非函数形态)"


def aggregate(
    rows: Iterable[ResultRow],
) -> tuple[dict[tuple[Any, ...], AggRow], BuildStats]:
    """结果行 → 维度聚合 + 解析覆盖统计。"""
    agg: dict[tuple[Any, ...], AggRow] = {}
    n_rows = 0
    expressions: set[str] = set()
    n_fully_parsed = (
        0  # 完全解析（无 unparsed 残件）——覆盖率分子（deepseek P2：部分解析不算覆盖）
    )
    n_unparsed_fragments = 0
    unparsed_examples: list[str] = []
    parsed_cache: dict[str, ParsedExpression] = {}  # 同表达式多结果行只解析一次
    for row in rows:
        n_rows += 1
        # 去重/缓存键用归一化形态（normalize_expression 单源）——同表达式不同空白/贴靠
        # 不许计两次（deepseek P2）
        normalized = normalize_expression(row.expression)
        is_new_expression = normalized not in expressions
        expressions.add(normalized)
        parsed = parsed_cache.get(normalized)
        if parsed is None:
            parsed = parse_expression(normalized)
            parsed_cache[normalized] = parsed
        # 每一行都并入聚合（同表达式多结果行 status 可能不同——逐行取最严标注，
        # 表达式集合只用于覆盖统计，不在数据面去重）
        if is_new_expression:
            if parsed.components and not parsed.unparsed:
                n_fully_parsed += 1
            if parsed.unparsed:
                n_unparsed_fragments += len(parsed.unparsed)
                if len(unparsed_examples) < 5:
                    # 只收形态签名（函数名链），原文永不入示例——示例会进
                    # 入库的账本档案，表达式原文是 gitignored 私有（红线）
                    unparsed_examples.extend(
                        _fragment_signature(f)
                        for f in parsed.unparsed[: 5 - len(unparsed_examples)]
                    )
        annotation = _annotate(row.source, row.status)
        # 残件行（有 unparsed 片段）的实测指标是「整条表达式含未解析部分」的
        # 结果，并入已解析组件的 best_* 会失真——维度照记（n_tested 计，格子
        # 在），指标不并（deepseek P1）
        include_metrics = not parsed.unparsed
        # 行内同 6 维组件的净系数 → 一格一方向（issue #45 PR-A）。
        #
        # 此前靠 7 维键去重 + `weight == 0` 跳过（deepseek P2：`a+a` 不许一格计
        # 两次）。负号成为维度后这不够：`0.7*X-0.3*X` 实际等于 `0.4*X`（正号），
        # 却会被记成正负两格；`2*X-X` 实际等于 `X`，其整行实测 sharpe 会被记到
        # `-X` 格上——拿一条根本没测过该方向的记录当证据，正是本 issue 要防的
        # 污染。故按 direction×weight 求净系数：净零不记格（零权重是它的特例，
        # 原跳过规则被这条吸收），净非零按净符号定方向。
        # 一趟算完每组的 (首分量, 净系数, Σ|系数|)——三样同键同序，分三张字典
        # 分三趟遍历会让「判零」这个谓词出现两个副本（`cells_this_row` 一处、
        # 落格一处），副本各自演进就是静默分叉（评审轮 5 双谱系同点 P3 已经为
        # 第二个使用点单补过一条护栏测试）。收成一张表后谓词只写一次。
        groups: dict[tuple[Any, ...], tuple[Component, float, float]] = {}
        for comp in parsed.components:
            group6 = _group_key(comp)
            contribution = comp.direction * comp.weight
            rep, coeff, scale = groups.get(group6, (comp, 0.0, 0.0))
            groups[group6] = (rep, coeff + contribution, scale + abs(contribution))
        # 判零基准**按组**取而非按整行（轮 4 deepseek P2）：舍入噪声只由同组
        # 的系数和决定——按行取会让一个大系数组把同行另一个独立小组的真系数
        # 判成零（`1e9*A + 1e-10*B` → B 格静默消失，而 B 根本没被抵消）。
        # 单组行两口径等价，故既有尺度测试不受影响。
        live = {
            group6: (rep, 1 if coeff > 0 else -1)
            for group6, (rep, coeff, scale) in groups.items()
            if abs(coeff) > _NET_REL_EPS * scale
        }
        cells_this_row = len(live)
        # B 口径纳入的 operational_error 混合行：其 SELF_CORR 是整条混合表达式
        # 与参照池的相关，归因到单组件格会污染正交池判定/曲线借代（issue #23
        # 实测：0.75 的混合 sc 记上正交格，ρ 过滤误杀合格源）。**只压多组件行**
        # ——单组件行的 sc 归属本就准确，一并丢会反向漏过滤相关源（kimi 评审
        # P2：非保守方向）。指标（sharpe/fitness）两形态都保守可用照并。
        #
        # 「多组件」按净系数后仍在的格数计（不是解析出的分量个数）：抵消掉的分量
        # 不构成混合，`X-X+Y` 与 `Y` 同判。
        row_self_corr = (
            None
            if row.source == "ledger"
            and row.status == "operational_error"
            and cells_this_row > 1
            else _as_float(row.self_corr)
        )
        for comp, net_direction in live.values():
            key = _dim_key(comp, row.neutralization, net_direction)
            entry = agg.get(key)
            if entry is None:
                entry = AggRow(
                    field=comp.field,
                    denominator=comp.denominator,
                    op=comp.op,
                    window=comp.window,
                    group=comp.group,
                    neutralization=row.neutralization,
                    direction=net_direction,
                    n_tested=0,
                    best_sharpe=None,
                    best_fitness=None,
                    self_corr=None,
                    annotation=annotation,
                    second_field=comp.second_field,
                    outer_ops=comp.outer_ops,
                )
                agg[key] = entry
            entry.n_tested += 1
            if include_metrics:
                sharpe = _as_float(row.sharpe)
                fitness = _as_float(row.fitness)
                self_corr = row_self_corr
                if sharpe is not None:
                    entry.best_sharpe = (
                        sharpe
                        if entry.best_sharpe is None
                        else max(entry.best_sharpe, sharpe)
                    )
                    # 分布下界与上界同规更新（拍板一「格补记分布」）——同一道
                    # include_metrics 闸，残件行两界都不并
                    entry.sharpe_min = (
                        sharpe
                        if entry.sharpe_min is None
                        else min(entry.sharpe_min, sharpe)
                    )
                if fitness is not None:
                    entry.best_fitness = (
                        fitness
                        if entry.best_fitness is None
                        else max(entry.best_fitness, fitness)
                    )
                if self_corr is not None:
                    entry.self_corr = (
                        self_corr
                        if entry.self_corr is None
                        else max(entry.self_corr, self_corr)
                    )
            # ⚠️ 闸读数**同规并入**（issue #149）：残件行的实测指标不进 best_*，
            # 但「平台跑过这几道闸、结果是 PASS/FAIL」是**读数本身**、不是被污染的指标
            # ——A5 要判的正是「这一格有没有撞过闸」，把残件行的闸读数丢掉就是漏掉证据。
            if row.checks:
                entry.checks += row.checks
            if _ANNOTATION_RANK[annotation] > _ANNOTATION_RANK[entry.annotation]:
                entry.annotation = annotation
            entry.sources.add(row.source)
    stats = BuildStats(
        n_rows=n_rows,
        n_expressions=len(expressions),
        n_fully_parsed=n_fully_parsed,
        n_unparsed_fragments=n_unparsed_fragments,
        unparsed_examples=unparsed_examples,
    )
    return agg, stats


def _as_float(value: Any) -> float | None:
    """数值清洗：只认有限 int/float（bool/NaN/inf 排除），其余（字符串等
    SQLite 动态类型混入）如实降级 None——max()/格式化不被炸（deepseek 谱系
    评审 P2）；NaN 不挡会经 best_sharpe 传导把建议器判读毒化成 near
    （pr-ready concurrency 评审 P3，与 projection 的 loud 拒态度统一）。"""
    import math

    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    ):
        return float(value)
    return None


def _fmt(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def _op_cell(op: str | None) -> str:
    """算子列渲染：None = 无时序算子（issue #52 的裸信号体）。

    渲染成「—」而非 `ts_None`——后者会被读成一个真算子名。注意与分组列的
    分工：`rank(X)` 这个「全市场排序」落在**分组**列（market），不在本列。
    """
    return "—" if op is None else f"ts_{op}"


_FIELD_RE = re.compile(_FIELD)

# VECTOR 聚合算子（issue #32 PR3）：MATRIX 运算前须先聚合到截面——语法
# 通用，首个先验 anl4_buy（analyst4 评级维度：broker 行为与估计数值部分
# 独立，issue #30 备选未打）。_FIELD_EXPR 已兼容一层无逗号括号（abs 先例）。
VEC_AGG_PREFIX = "vec_avg("


def is_atomic_field(value: str) -> bool:
    """原子字段判定（解析器文法知识单源）：_cell 脱敏与 suggest 重建共用。

    原子 = 纯字段名（无运算符/括号结构）；复合结构（vec_avg(x)*y、abs(子式)、
    (vwap-close)）带结构信息——渲染时脱敏（原文红线），建议器重建时排除。
    """
    return bool(_FIELD_RE.fullmatch(value))


def is_aggregated_field(value: str) -> bool:
    """聚合原子判定：vec_avg(原子字段) 恰一层——嵌套/复合/空参不认（不猜）。"""
    if not value.startswith(VEC_AGG_PREFIX) or not value.endswith(")"):
        return False
    return is_atomic_field(value[len(VEC_AGG_PREFIX) : -1])


def is_atomic_or_aggregated(value: str) -> bool:
    """字段位置合法单元：纯原子 或 vec_avg(纯原子)（suggest 开族闸共用）。"""
    return is_atomic_field(value) or is_aggregated_field(value)


def raw_field_of(value: str) -> str:
    """剥掉 `vec_avg(...)` 包装取平台**原始**字段名；非聚合形原样返回。

    `is_aggregated_field` 的逆向（同源单源：不是聚合形就不动，不猜）。**查表类
    消费者需要它**——缓存（`description_map` / `dataset_map` / `dataset_name_map`）
    的键是平台裸字段名，而候选字段可能是聚合包装形（账本里存过 `vec_avg(x)` 的
    实测行、VECTOR 池产出的也是包装形）。

    ⚠️ 少了这一步的表现是**静默 miss**：查不到 ⇒ 渲染成「无描述可查」这种看起来
    完全正常的输出，不报错、不空转（issue #57 PR2 评审抓到：注释里警告了 VECTOR
    要用裸名，账本内那条路却同样用包装名查）。
    """
    if is_aggregated_field(value):
        return value[len(VEC_AGG_PREFIX) : -1]
    return value


def is_nested_ts_field(value: str) -> bool:
    """字段位一层嵌套调用判定（`ts_delta(x,63)` 形态，issue #45 PR-B）。

    与 _BARE_RE 的字段位文法**同一个正则**（_NESTED_FIELD 单源）——这不是巧合
    而是往返保证：只要本判定为真，`ts_OP(<该字段>, W)` 必定能被解析器读回，
    故建议器可以放心把它拼成候选表达式（suggest._rebuildable 用）。

    注意与 is_atomic_or_aggregated 的分工：那个是「开族闸」（field 路线开族 +
    _cell 明文渲染），本判定**只管可否重建**——嵌套字段在账本里仍脱敏
    （composite-<hash>），也不开族（issue #45 拍板③：账本仍脱敏）。
    """
    return bool(_NESTED_FIELD_RE.fullmatch(value))


def _cell(value: str | None) -> str:
    """维度列渲染：原子/聚合原子照常，复合结构串脱敏为稳定短哈希。

    复合字段（vec_avg(x)*vec_avg(y)、abs(子式)、(vwap-close)）带运算符
    结构，与算子/窗口/分组组合可重建表达式——原文红线（codex 谱系 A 评审
    P0）。同复合式同哈希（格子在表内仍可区分、跨构建可追踪），结构不泄。
    vec_avg(x) 聚合原子（issue #32 PR3）是合法字段单元非复合结构——保
    字段身份，不脱敏（pr-ready sibling S12）。
    """
    if value is None:
        return "—"
    if is_atomic_or_aggregated(value):
        return value
    digest = hashlib.sha256(value.encode()).hexdigest()[:8]
    return f"composite-{digest}"


def _operand_cell(operand: Operand) -> str:
    """条件操作数渲染：字段名逐个过 `_cell`（原子明文、复合脱敏），算子明文。

    与维度列的脱敏规则**同一判据**（`_cell`）——条件里的复合操作数
    （`(vwap-close)/close > 0`）带运算结构，与复合字段同规脱敏；原子字段名
    是平台公开元数据，与 `field` 列同理明文。
    """
    if operand.field is None:
        return "常数"  # 原值不进键（拍板一第③层），此处只知道「是常数」
    if operand.op is None:
        return _cell(operand.field)
    return f"ts_{operand.op}({_cell(operand.field)},{operand.window})"


def _outer_cell(outer_ops: tuple[tuple[str, "Condition | None"], ...]) -> str:
    """外层算子列渲染：链式用 `>` 连接（与未解析片段的函数名链同风格）。

    hump 只显示算子名——阈值是数值、不进键（拍板一第③层），账本里没有它。
    """
    if not outer_ops:
        return "—"
    parts: list[str] = []
    for name, cond in outer_ops:
        if cond is None:
            parts.append(name)
        else:
            parts.append(
                f"{name}({_operand_cell(cond.left)}{cond.cmp}{_operand_cell(cond.right)})"
            )
    return ">".join(parts)


def _fmt_span(row: AggRow) -> str:
    """格内 sharpe **跨度**（拍板一「格补记分布」的渲染面）。

    只在有跨度时显示 `下界~上界`——它要回答的问题是「这一格的 best 是不是
    被单次极端值代表的」（G20 反例：四个 k 落同格、best 记 1.75，实际只在
    k=1.0 成立）。无跨度（单值或未测指标）显示 `—`：那与「没有差异」同形，
    但两者的区别是「测了几次」——同行的实测次数列已给出。
    """
    lo, hi = row.sharpe_min, row.best_sharpe
    if lo is None or hi is None or lo >= hi:
        return "—"
    return f"{_fmt(lo)}~{_fmt(hi)}"


def render_ledger(
    agg: dict[tuple[Any, ...], AggRow],
    stats: BuildStats,
    *,
    built_at: str,
    sources_desc: str,
) -> str:
    """渲染账本 markdown（研究结论级档案：头部透明 + 维度矩阵 + 清单）。"""
    lines: list[str] = []
    lines.append("# 设计空间账本——USA/TOP3000/Delay-1 表达式设计空间")
    lines.append("")
    lines.append(f"> 构建：{built_at} ｜ 数据源：{sources_desc}")
    coverage = (
        f"解析覆盖 {stats.n_fully_parsed}/{stats.n_expressions}"
        f"（{(stats.parsed_ratio * 100):.1f}%，完全解析口径——部分解析行计入未解析节）"
        if stats.n_expressions
        else "解析覆盖 —（无数据）"  # 空台账不显示 0/0（100.0%）的自满覆盖率
    )
    lines.append(
        f"> 结果行 {stats.n_rows} · 唯一表达式 {stats.n_expressions}（空白归一化） · {coverage}"
    )
    lines.append(
        "> 标注：已测（有真实结果）/ 已证伪（有效负证据，封死重复路径）/ "
        "禁区（submitted/ACTIVE——SELF_CORR=自己，设计时避开）"
    )
    lines.append(
        "> 方向：`+` 原向 / `-` 取反（issue #45 PR-A 建第七维、#52 扩到信号体"
        "内部）——`-X` 与 `X` 既不同格也不同族，不互相借代统计量"
    )
    lines.append(
        "> 分组 `market` = 全市场截面排序（`rank(X)`，issue #52 拍板二：它是"
        "**分组维的一个取值**，不是独立形态）；算子列为「—」= 无时序算子"
        "（`rank(-returns)` 这类裸信号体）"
    )
    lines.append(
        "> 外层算子（issue #52 A 切片）：`trade_when(条件)` / `hump`——**进维度键**，"
        "不剥壳（剥壳会让 `trade_when(c,X,-1)` 与裸 `X` 落同格，即真污染）。"
        "条件里的**字段/算子/窗口进键**，**系数/常数/退出值/阈值不进键**——故"
        "`volume > 1.05*adv20` 与 `volume > adv20` 同格；代价由「sharpe 跨度」列补偿"
    )
    lines.append(
        "> 「sharpe 跨度」= 同格内实测 sharpe 的下界~上界（仅在有跨度时显示）。"
        "它回答的是「这一格的 best 是不是被单次极端值代表的」——G20 反例：四个阈值"
        "落同格、best 记 1.75，实际只在其中一个成立"
    )
    lines.append(
        "> 「最好 sharpe / fitness」= **包含该格的所有实测表达式**里最高的那一个；"
        "多组件表达式的指标属整条表达式，不等于该格单独的信号强度。**方向格同理**"
        "：`-` 格的 best_* 也来自包含它的整条表达式，不代表该方向单独测过"
        "（已知近似，见 AggRow.best_sharpe 注释）"
    )
    lines.append(
        "> 已证伪家族的实证结论（质量分母、换分母毁信号、等权混合稀释等）见 "
        f"`{MEMORY_YIELD_DESIGN_SPACE}`（引用不复制）"
    )
    lines.append(
        "> 推演模型参数假设见 `src/afm/projection.py` 模块注释（hypothesis-006 出处）"
    )
    lines.append(
        "> 本仓候选读取走宽松模式（身份复算跳过——归一化算法演进使存量文件失锚，"
        "见 candidates.load_candidate；结构校验全跑）"
    )
    lines.append("")
    # 按标注分节：禁区清单置前（设计时第一道避让），已证伪次之，已测矩阵殿后
    for annotation, title in (
        ("forbidden", "## 禁区（submitted/ACTIVE——设计时避开）"),
        ("falsified", "## 已证伪（有效负证据）"),
        ("tested", "## 已测（真实结果聚合）"),
    ):
        rows = sorted(
            (r for r in agg.values() if r.annotation == annotation),
            key=dim_sort_key,  # 输出确定性：不依赖 dict 插入序（deepseek P2）
        )
        lines.append(title)
        lines.append("")
        if not rows:  # 空节也显式「（无）」——「没有」与「渲染丢了」必须可区分
            lines.append("（无）")
            lines.append("")
            continue
        lines.append(
            "| 字段 | 分母 | 算子 | 第二字段 | 外层算子 | 窗口 | 分组 | neutralization | 方向 | "
            "实测次数 | 最好 sharpe | sharpe 跨度 | 最好 fitness | SELF_CORR 实测 | 来源 |"
        )
        lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
        for r in rows:
            lines.append(
                f"| {_cell(r.field)} | {_cell(r.denominator)} | {_op_cell(r.op)} | "
                f"{_cell(r.second_field)} | {_outer_cell(r.outer_ops)} | "
                f"{'—' if r.window is None else r.window} | "
                f"{r.group or '—'} | {r.neutralization or '—'} | "
                f"{'-' if r.direction < 0 else '+'} | {r.n_tested} | "
                f"{_fmt(r.best_sharpe)} | {_fmt_span(r)} | {_fmt(r.best_fitness)} | "
                f"{_fmt(r.self_corr, 4)} | "
                f"{'+'.join(sorted(r.sources))} |"
            )
        lines.append("")
    if stats.unparsed_examples:
        lines.append("## 未解析片段形态（如实标注，规则判不了的留给人）")
        lines.append("")
        lines.append("> 只记函数名链签名——片段原文是私有表达式，永不入库")
        lines.append("")
        for signature in stats.unparsed_examples:
            lines.append(f"- `{signature}`")
        lines.append(
            f"- 共 {stats.n_unparsed_fragments} 个片段未解析"
            f"（表达式级覆盖率 {(stats.parsed_ratio * 100):.1f}%）"
        )
        lines.append("")
    return "\n".join(lines)
