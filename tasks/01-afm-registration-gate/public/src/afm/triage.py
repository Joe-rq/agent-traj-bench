"""afm-triage · 假设筛选（issue #73）。

**两层**（维护者 2026-09-16 拍板）：

- **机器层**（本模块）：出**分维证据**——拥挤度、在手程度、账本近邻锚、基准真实性、
  instrument 三栏的结构校验。**不合成总分**——findings/003 §三3：没有校准数据时
  不装作能精确计算成功概率或信息增益。
- **判据层**（AI 按**冻结 rubric** 打分）：出排序与入围名单。判不了的那一截留给它与人。

本模块**不判「好不好」**——只把机器判得了的判出来，并把「这一步有没有留下痕迹」
钉成产物（同 `afm-hypo` 闸 0 与 `afm-firecheck` 的边界）。

> ⚠️ `afm-firecheck`（issue #74）建在**另一条分支**上，本文写作时尚未合并进 main——
> 拿它当先例读的话，请看 `state/board.md` 首段与那个 PR，别在本分支里找它的代码。
"""

from __future__ import annotations

import dataclasses
import itertools
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from .cards import SECTION_RE, Card, card_key, parse_cards

# ⚠️ 闸名常量**接到单源**（cleanup 评审）：`models.SELF_CORRELATION_CHECK` 自称
# 「wq_client 判定 / executor 分类 / design_space 提实测值共用」——它记着平台
# 「SELF_CORRELATION 与 SELF_CORR 两形态都见」。这里若抄一个字面量，常量一改，
# `fails_on="SELF_CORRELATION"` 就会被自己新写的闭集拒掉（静默的漂移）。
from .models import SELF_CORRELATION_CHECK

# instrument 三栏的 `swappable` 是**闭集**（照 rd-triage：三条路只有第三条才轮到换假设）。
# ⚠️ 闭集不是过滤器——扩充它是一次显式编辑（memory `parser-gate-hardening`：黑名单永远有漏网）。
SWAPPABLE_STATES = (
    "换得了",
    "拿得到但有代价",
    "只有这一台且换不了",
)

INSTRUMENT_KEYS = ("needs", "have", "swappable")

# 量化痕迹：一个数字就能算「有量化」，不追求认出「误差 vs 效应量」——
# 认语义是判据层的事，机器只钉「有没有面对这件事」。
_NUMBER_RE = re.compile(r"\d")


# ---- 拥挤度（M1 三层并报）----


def _percentile_rank(sorted_vals: Sequence[int], value: int) -> float:
    """value 在 sorted_vals 里的分位（≤ value 的比例 × 100）。越大越拥挤。"""
    if not sorted_vals:
        return float("nan")
    lo, hi = 0, len(sorted_vals)
    while lo < hi:
        mid = (lo + hi) // 2
        if sorted_vals[mid] <= value:
            lo = mid + 1
        else:
            hi = mid
    return 100.0 * lo / len(sorted_vals)


def _median(sorted_vals: Sequence[int]) -> float:
    n = len(sorted_vals)
    if n == 0:
        return float("nan")
    if n % 2:
        return float(sorted_vals[n // 2])
    return (sorted_vals[n // 2 - 1] + sorted_vals[n // 2]) / 2.0


@dataclasses.dataclass(frozen=True)
class Crowding:
    """一个 scope 内的 alphaCount 读数（一条字段或一张卡在某 scope 下的拥挤度）。"""

    scope: str
    n: int
    value: float
    median: float
    percentile: float
    zeros: int

    def as_dict(self) -> dict[str, Any]:
        # ⚠️ `NaN` **不是合法 JSON**：Python 宽容，严格解析器（JS/serde）拒收（评审 P1）。
        # 它的语义是「这项测不出来」——写 `null`，别写一个假装是数的东西。
        def _num(x: float) -> float | None:
            return None if math.isnan(x) else round(x, 4)

        return {
            "scope": self.scope,
            "n": self.n,
            "value": _num(self.value),
            "median": _num(self.median),
            "percentile": _num(self.percentile),
            "zeros": self.zeros,
        }


# 小样本下限：n < 3 时「分位数」没有意义——n=1 恒为 100.0，会把「这一族只有它一个」
# 读成「范式级最拥挤」，方向正好相反（与 value 缺失时给 nan 同规）。
_MIN_SCOPE_N = 3


def _crowding_of(known: Sequence[int], value: int | None, scope: str) -> Crowding:
    """从**已排序、已去 None** 的已知值序列里算 `value` 的拥挤度读数。

    ⚠️ 入参是排好序的（调用方只排一次，别在每个字段上重排——字段池 ×20 时那是 O(n² log n)）。
    ⚠️ `n < _MIN_SCOPE_N` ⇒ percentile 落 **nan**，不是 100.0：同为「没信息」的两种情形
    （值缺失 / 样本太小）必须给同一个读数，否则读者会把「样本太小」读成「最拥挤」。
    """
    n = len(known)
    # ⚠️ `zeros` 从 `known` **独立**算：目标字段自己缺 alphaCount 时，
    # scope 里仍可能有别的零值字段——固定写 0 会低报（评审 P2）。
    zeros = sum(1 for v in known if v == 0)
    if value is None or n == 0:
        return Crowding(scope, n, float("nan"), _median(known), float("nan"), zeros)
    return Crowding(
        scope=scope,
        n=n,
        value=float(value),
        median=_median(known),
        percentile=_percentile_rank(known, value)
        if n >= _MIN_SCOPE_N
        else float("nan"),
        zeros=zeros,
    )


def family_index(dataset_fields: Sequence[str], *, min_size: int = 2) -> dict[str, str]:
    """字段 → **名字前缀族**（同数据集内，最长且被 ≥min_size 个字段共享的 token 前缀）。

    这是 issue #73「范式级低拥挤」的唯一可复现口径：平台只给**字段级** alphaCount，
    数据集级已被 F-Score 证伪——`fscore_bfl_*`（α 46–206）与 `fscore_*`（α 262–1673）
    **同在 model16**，数据集级中位 391.5 把 11 倍落差整个抹平。

    ⚠️ **归属唯一**：每个字段只归到它最长的那条共享前缀（`fscore_bfl_*` 归 `fscore_bfl`，
    `fscore_*` 归 `fscore`），所以两个套系不会互相稀释。无共享前缀（或族 < min_size）的
    字段**不出现在结果里**——「无族」是一个要如实报出来的状态，不是默认值。
    """
    tokens = {f: f.split("_") for f in dataset_fields}
    counts: dict[str, int] = {}
    for toks in tokens.values():
        for k in range(1, len(toks)):  # 排除全长：整名不是「前缀」
            prefix = "_".join(toks[:k])
            counts[prefix] = counts.get(prefix, 0) + 1
    out: dict[str, str] = {}
    for field, toks in tokens.items():
        best: str | None = None
        for k in range(1, len(toks)):
            prefix = "_".join(toks[:k])
            if counts[prefix] >= min_size:
                best = prefix
        if best is not None:
            out[field] = best
    return out


def _family_label(family: str) -> str:
    """族键（`"model16/MATRIX::fscore_bfl"`）→ 给人读的标签。

    ⚠️ **数据集要显示出来**：不显示的话，「名前缀族 min」在两批卡之间无法区分，
    而它正是混算的发生处（同一族名跨数据集）。
    """
    ds, sep, prefix = family.partition("::")
    return f"{prefix}（{ds}）" if sep else family


@dataclasses.dataclass(frozen=True)
class FieldEvidence:
    """一个字段的机器层证据（M1 拥挤度三层 + M2 在手程度）。"""

    field: str
    in_pool: bool
    dataset: str | None
    type: str | None
    coverage: float | None
    user_count: int | None
    alpha_count: int | None
    date_created: str | None
    family: str | None
    crowding: tuple[Crowding, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "in_pool": self.in_pool,
            "dataset": self.dataset,
            "type": self.type,
            "coverage": self.coverage,
            "user_count": self.user_count,
            "alpha_count": self.alpha_count,
            "date_created": self.date_created,
            "family": self.family,
            "crowding": [c.as_dict() for c in self.crowding],
        }


def field_evidence(
    field_ids: Iterable[str],
    *,
    by_id: dict[str, Any],
    family_of: dict[str, str],
    dataset_fields: dict[str, list[str]],
) -> tuple[FieldEvidence, ...]:
    """逐字段出证据。**字段池缺位（by_id 为空）时全部落 `in_pool=False`**——
    调用方按环境错处理（exit 2），本函数不替它决定。

    ⚠️ **`family_of` 的值必须带数据集命名空间**（`"model16/MATRIX::fscore_bfl"`）——
    族名是纯前缀（`min` / `sales` / `operating`…），**不同数据集撞名即混算**，
    而那正是本模块存在的唯一理由要防的事（数据集级抹平）。真数据实测：
    全池有 **8 个族名跨 2–3 个数据集**（`min` → analyst4 + fundamental2 等）。
    本函数按族键**原样**收集成员，命名空间由调用方负责拼。
    """
    out: list[FieldEvidence] = []
    all_alpha = sorted(
        v for v in (f.alpha_count for f in by_id.values()) if v is not None
    )
    # 族成员索引：一次 O(|family_of|)，别在每个字段上遍历全表（原写法 50 字段 × 4212 项）
    members: dict[str, list[str]] = {}
    for x, fam in family_of.items():
        members.setdefault(fam, []).append(x)
    for fid in field_ids:
        f = by_id.get(fid)
        if f is None:
            out.append(
                FieldEvidence(
                    field=fid,
                    in_pool=False,
                    dataset=None,
                    type=None,
                    coverage=None,
                    user_count=None,
                    alpha_count=None,
                    date_created=None,
                    family=None,
                    crowding=(),
                )
            )
            continue
        ds_key = f"{f.dataset}/{f.type}"
        own = sorted(
            by_id[x].alpha_count
            for x in dataset_fields.get(ds_key, [])
            if x in by_id and by_id[x].alpha_count is not None
        )
        family = family_of.get(fid)
        fam_alpha: list[int] = []
        if family is not None:
            fam_alpha = sorted(
                by_id[x].alpha_count
                for x in members.get(family, [])
                if x in by_id and by_id[x].alpha_count is not None
            )
        out.append(
            FieldEvidence(
                field=fid,
                in_pool=True,
                dataset=f.dataset,
                type=f.type,
                coverage=f.coverage,
                user_count=f.user_count,
                alpha_count=f.alpha_count,
                date_created=f.date_created,
                family=family,
                crowding=(
                    _crowding_of(all_alpha, f.alpha_count, "全库"),
                    _crowding_of(own, f.alpha_count, f"数据集 {ds_key}"),
                    _crowding_of(
                        fam_alpha, f.alpha_count, f"名前缀族 {_family_label(family)}"
                    )
                    if family
                    else Crowding(
                        "名前缀族（无）", 0, float("nan"), float("nan"), float("nan"), 0
                    ),
                ),
            )
        )
    return tuple(out)


# ---- 排序可用性诊断（验收 2 / issue 机制 ⑤）----


@dataclasses.dataclass(frozen=True)
class SortEntry:
    """排序里的一条：**分数前缀** + 后续的 **tie-breaker 键**。

    `ties` 与 `tie_names` 必须等长——名字是给人看的（归因要指名「是哪一个 tie-breaker
    决定了这一对」），键是给机器比的。
    """

    score: tuple[Any, ...]
    ties: tuple[Any, ...]
    tie_names: tuple[str, ...]

    def __post_init__(self) -> None:
        if len(self.ties) != len(self.tie_names):
            raise ValueError(
                f"ties 与 tie_names 长度不符：{len(self.ties)} vs {len(self.tie_names)}"
            )


@dataclasses.dataclass(frozen=True)
class SortUsability:
    """排序读数的可用性：**有多少顺序不是分数决定的**。"""

    n: int
    n_groups: int
    same_score_elements: int
    element_ratio: float
    group_ratio: float
    adjacent_attribution: dict[str, int]
    boundary_tied: bool | None

    def summary(self) -> str:
        parts = [
            f"n={self.n} 分组={self.n_groups}",
            f"同分元素占比={self.element_ratio:.1%}（{self.same_score_elements} 条）",
            f"同分组占比={self.group_ratio:.1%}",
        ]
        if self.adjacent_attribution:
            attr = " · ".join(f"{k}：{v}" for k, v in self.adjacent_attribution.items())
            parts.append(f"相邻对归因[{attr}]")
        if self.boundary_tied is not None:
            parts.append(f"入围边界同分={'是' if self.boundary_tied else '否'}")
        return "；".join(parts)

    def as_dict(self) -> dict[str, Any]:
        return {
            "n": self.n,
            "n_groups": self.n_groups,
            "same_score_elements": self.same_score_elements,
            "element_ratio": round(self.element_ratio, 4),
            "group_ratio": round(self.group_ratio, 4),
            "adjacent_attribution": dict(self.adjacent_attribution),
            "boundary_tied": self.boundary_tied,
        }


def sort_usability(
    entries: Sequence[SortEntry], *, boundary: int | None = None
) -> SortUsability:
    """统计「同分项靠 tie-breaker 决定顺序」的比例与归因。

    ⚠️ **前置条件：entries 必须已是最终顺序**（调用方按真实排序给）——本函数
    **不重排**，因为要诊断的正是「人看到的那个顺序」。分数相同的元素必须**连续**
    （全序排序的必然结果），本函数按连续段分组。

    `boundary`：入围边界（第 boundary 名与第 boundary+1 名之间）。给了就多报一项
    「边界是否同分」——这是 `ranking_usable` 的判据来源：**入围这 N 张若不由分数决定，
    排序就不能用于入围**（比一个拍脑袋的全局阈值更有原则）。
    """
    if not entries:
        return SortUsability(0, 0, 0, 0.0, 0.0, {}, None)

    groups: list[list[SortEntry]] = []
    for e in entries:
        if groups and groups[-1][0].score == e.score:
            groups[-1].append(e)
        else:
            groups.append([e])

    tied = [g for g in groups if len(g) > 1]
    attribution: dict[str, int] = {}
    for g in tied:
        for a, b in itertools.pairwise(g):
            for name, x, y in zip(a.tie_names, a.ties, b.ties):
                if x != y:
                    attribution[name] = attribution.get(name, 0) + 1
                    break

    boundary_tied: bool | None = None
    if boundary is not None and 0 < boundary < len(entries):
        boundary_tied = entries[boundary - 1].score == entries[boundary].score

    return SortUsability(
        n=len(entries),
        n_groups=len(groups),
        same_score_elements=sum(len(g) for g in tied),
        element_ratio=sum(len(g) for g in tied) / len(entries),
        group_ratio=len(tied) / len(groups),
        adjacent_attribution=attribution,
        boundary_tied=boundary_tied,
    )


def ranking_usable(
    usability: SortUsability, *, top_n: int, control_sank: bool | None
) -> tuple[bool, str]:
    """issue 机制 ⑦：**能不能据此入围是字段，不是散文**。

    四条判据（有原则，不拍脑袋定阈值；**「没核过」一律判不可用**）：

    1. **阳性对照未垫底** ⇒ 不能：打分器分不出好坏，得分整体不可用；
    2. **阳性对照没被打分**（`control_sank is None`）⇒ 不能：**没核过 ≠ 核过了**
       ——原版把它当「只覆盖机器层」放行，那是给一条没做过的检查发合格证；
    3. **入围边界同分** ⇒ 不能：第 N 与 N+1 名分数相同，「入围这 N 张」不是分数决定的；
    4. **边界没被核过**（`boundary_tied is None`，即 `top_n` 没落在 `0 < n < len` 区间）
       ⇒ 不能：同上，**不许把「没核过」说成「可分辨」**（评审 P1：原版在这里写出过
       「第 99 / 100 名分数可分辨」，而当时只有 3 张卡）。
    """
    if control_sank is False:
        return (
            False,
            "阳性对照（合成坏卡）没有垫底 ⇒ 打分器分不出好坏，得分不可用于入围",
        )
    if control_sank is None:
        return (
            False,
            "阳性对照没被打分（scores 里没有合成坏卡）⇒ 该对照未核，得分不可用于入围",
        )
    if usability.boundary_tied is None:
        return (
            False,
            (
                f"入围边界未被核过（top_n={top_n} 没落在 0 < n < {usability.n} 的区间里）"
                "⇒ 无法判定边界是否可分辨，排序不可用于入围"
            ),
        )
    if usability.boundary_tied:
        return (
            False,
            (
                f"入围边界（第 {top_n} / {top_n + 1} 名）同分 ⇒ 入围名单不由分数决定，"
                "排序不可用于入围；回到人工判断或改判据"
            ),
        )
    return True, f"入围边界（第 {top_n} / {top_n + 1} 名）分数可分辨，阳性对照已垫底"


# ---- 输入契约（声明式 schema）----
#
# ⛔ **这是「换机制」，不是「加分支」**。判据出自 CLAUDE.md §五：
# **如果一类 finding 的修法是「为某种输入再加一个分支」，它就不是修类。**
# 输入类型防御这一类（评审连报两轮的 P1/P2：`have: 0.5` 炸 TypeError、`cards: [null]`
# 炸 AttributeError、`control_sank: "false"` 静默通过……）此前是**逐个入口写 isinstance** ——
# 那是打补丁：下一个字段、下一个入口、下一层嵌套，都会有新实例。
# 换成这张表之后，**加一个字段 = 加一行声明**。
#
# 规格：`(期望类型（或类型元组）, 是否必需)`。


@dataclasses.dataclass(frozen=True)
class FieldSpec:
    """一个字段的契约。**声明式**：加一个字段 = 加一行，不是加一段 `isinstance`。

    ⚠️ 「机制换了一半」的第一处就出在这里（评审 A）：初版只有 `(类型, 是否必需)`，
    于是 ① 嵌套层校验不到（`referenced_fields` 的**值**、list 的**元素**）；
    ② 数值字段要排除 `bool` 时只能回业务入口补一个 `if isinstance(score, bool)` ——
    那正是「为某种输入再加一个分支」。⇒ 补成下面四项，覆盖这两类。
    """

    types: Any
    required: bool = False
    # list 的**元素**类型（None = 不查）——`fields: ["a", "b"]` 里的元素也要是字符串
    item: Any = None
    # dict 的**值**类型（None = 不查）——`referenced_fields: {"x": true}` 的值必须是 bool
    value: Any = None
    # 数值字段排除 `bool`：`True` 是 `int` 的实例，光靠 types 拦不住
    no_bool: bool = False


# 字段规格表：`"名字": FieldSpec(...)`。**加一个字段 = 加一行声明。**
SCORES_SCHEMA: dict[str, FieldSpec] = {
    "judge": FieldSpec((str, type(None))),
    # ⚠️ 单值闭集（issue #150 现象 2）：`scores.json` 有 `judge` 字段，但「独立」二字
    # 此前**没有定义**——纪律 8 只挡「生成者自评」，挡不住「打分者已看过上一轮分数」。
    # 取值只允许 `fresh` / `exposed`（写别的等于没定义）；缺席按**未声明**处理，不报警。
    "judge_exposure": FieldSpec((str, type(None))),
    "dimensions": FieldSpec((list, type(None)), item=str),
    "control_sank": FieldSpec((bool, type(None))),
    "cards": FieldSpec((list,), required=True),
}

# 「独立打分」的**可判定**定义（issue #150）：打分者没看过本批历史分数。
# ⛔ 与之相对的不是「另一个会话」而是「看过分数」——换个会话照样能带着旧结论。
JUDGE_EXPOSURE_VALUES = ("fresh", "exposed")
# 第三态：**没声明**。它与 `fresh` 必须外观不同（否则读产物的人会把「没核过」当「核过了」）。
# ⚠️ 写成常量而不是两处裸字面量（cleanup 评审）：写侧在 CLI、读侧在渲染，
# 两边拼写一旦不一致，渲染会静默退回「未声明」文案——那正是本仓栽过的那类键对不上。
JUDGE_EXPOSURE_UNDECLARED = "undeclared"

# `fails_on` 的兜底闭集（issue #149）：**正本其实是自派生的**——见 `ledger_check_names()`。
# 这一份只兜住「本批一张卡都没引用到带实测的字段」时仍然能被校验（如合成 fixture）。
# ⚠️ 两份并集使用，不是"以这份为准"：平台新增闸时，派生那一份接得住，这份不用改。
KNOWN_CHECK_NAMES = (
    SELF_CORRELATION_CHECK,
    "CONCENTRATED_WEIGHT",
    "LOW_SHARPE",
    "LOW_FITNESS",
    "HIGH_TURNOVER",
    "LOW_TURNOVER",
    "LOW_SUB_UNIVERSE_SHARPE",
    "MATCHES_COMPETITION",
)


@dataclasses.dataclass(frozen=True)
class GateReadings:
    """本批卡的账本闸读数一次性折出来的三样东西（issue #149）。

    ⛔ **一份数据只走一遍**（cleanup 评审）：此前「闸名有哪些」「哪张卡撞了哪几条」
    「有没有读数」在 CLI 里各扫一遍，**类型守卫各写各的**——同一个坏输入
    （`check_stats` 写成列表）在一处 fail-closed、在另一处被放宽。
    折法收在这里，键函数只应用一次，守卫只有一处。
    """

    #: 本批出现过的闸名（A5 闭集的正本——平台新增闸时自动接住）
    names: tuple[str, ...]
    #: 逐卡：该卡字段在账本里**实测撞过**的闸名
    hits: dict[str, tuple[str, ...]]
    #: 有没有任何一张卡带 `ledger` 段 / 带 `check_stats` 读数
    #: （两者之差即「旧格式 evidence」——见 `cmd_triage_finalize` 的守卫）
    saw_ledger: bool
    saw_stats: bool


def gate_readings(cards: Iterable[Mapping[str, Any]]) -> GateReadings:
    """账本闸读数的**唯一折法**（`cards` 是 `evidence.json` 的卡列表）。

    ⭐ 这是 issue #149 修法的机器层：**闸名闭集不由文档维护，由平台给**
    （`checks[].name`）——平台新增一个闸，账本里自然出现它，A5 就接得住，
    **不需要回来改文档**。逐条枚举闸名（或枚举文档维度）就是「永远漏一格」。
    """
    names: set[str] = set()
    hits: dict[str, tuple[str, ...]] = {}
    saw_ledger = saw_stats = False
    for card in cards:
        if not isinstance(card, Mapping) or "warnings" in card:
            continue
        key = card_key(card)
        hit: set[str] = set()
        for nb in card.get("ledger") or []:
            if not isinstance(nb, Mapping):
                continue
            saw_ledger = True
            cs = nb.get("check_stats")
            # ⚠️ 类型守卫**只有这一处**：非 dict 不是「没有读数」而是坏输入——
            # 静默放过会让闭集从别的路径被放宽（这正是收口前的实际形态）。
            if not isinstance(cs, Mapping):
                continue
            saw_stats = True
            for name, st in cs.items():
                names.add(str(name))
                if isinstance(st, Mapping) and st.get("fail"):
                    hit.add(str(name))
        if hit:
            hits[key] = tuple(sorted(hit))
    return GateReadings(tuple(sorted(names)), hits, saw_ledger, saw_stats)


SCORES_CARD_SCHEMA: dict[str, FieldSpec] = {
    "key": FieldSpec((str,), required=True),
    "title": FieldSpec((str,), required=True),
    "why": FieldSpec((str,), required=True),
    "synthetic": FieldSpec((bool,), required=True),
    # ⚠️ `no_bool=True`：`True` 也是 `int`，不排掉它「score: true」就过了
    "score": FieldSpec((int, float), required=True, no_bool=True),
    "instrument": FieldSpec((dict, type(None))),
    # ⚠️ **必填**（issue #148）：合成坏卡的身份核对拿它比编号（`cmd_triage_finalize`），
    # 缺了那条核对必判不过 ⇒ 照 rubric.md 的 schema 逐字写会红。文档已同步补上这个键；
    # 这里同时收紧成 required，让「漏写」在 schema 层就报出来（而不是等到身份核对那步）。
    "number": FieldSpec((str,), required=True),
}

EVIDENCE_SCHEMA: dict[str, FieldSpec] = {
    "cards": FieldSpec((list,), required=True),
    # ⚠️ `value=bool`：`{"x": "false"}` 的字符串不满足 `is False` ⇒ 幻觉字段会被放行（评审 A）
    "referenced_fields": FieldSpec((dict, type(None)), value=bool),
    "synthetic_bad_card": FieldSpec((dict, type(None))),
    "card_count": FieldSpec((int, type(None)), no_bool=True),
}

EVIDENCE_CARD_SCHEMA: dict[str, FieldSpec] = {
    "key": FieldSpec((str,), required=True),
    "file": FieldSpec((str, type(None))),
    "source_sha256": FieldSpec((str, type(None))),
    "warnings": FieldSpec((list,), item=str),
    "fields": FieldSpec((list,), item=str),
    "evidence": FieldSpec((list,)),
    "ledger": FieldSpec((list,)),
}

_TYPE_NAMES: dict[Any, str] = {
    str: "字符串",
    int: "数字",
    float: "数字",
    bool: "布尔",
    list: "数组",
    dict: "对象",
    type(None): "null",
}


def _type_name(t: Any) -> str:
    return _TYPE_NAMES.get(t, getattr(t, "__name__", str(t)))


def _want_name(spec: FieldSpec) -> str:
    allowed = spec.types if isinstance(spec.types, tuple) else (spec.types,)
    # 去重：`(int, float)` 都叫「数字」，别写成「数字/数字」
    base = "/".join(dict.fromkeys(_type_name(x) for x in allowed))
    return f"{base}（且非布尔）" if spec.no_bool else base


def validate_schema(obj: Any, schema: dict[str, FieldSpec], *, where: str) -> list[str]:
    """按声明式 schema 校验一个对象，**返回问题列表（不抛异常）**。

    ⚠️ 覆盖的是「**结构**」：是不是对象、必填键在不在、值的类型对不对、
    **以及容器里的元素/值**（评审 A：初版只查容器类型，`{"x": "false"}` 与 `[null]`
    照样过）。「值合不合理」（分数越界、闭集取值、字段是否在池）是另一层，不在这里。
    """
    if not isinstance(obj, dict):
        return [f"{where} 必须是对象，实测 {_type_name(type(obj))}"]
    out: list[str] = []
    for name, spec in schema.items():
        if name not in obj:
            if spec.required:
                out.append(f"{where} 缺必填字段 `{name}`")
            continue
        val = obj[name]
        if not isinstance(val, spec.types):
            out.append(
                f"{where} 的 `{name}` 必须是{_want_name(spec)}，实测 {_type_name(type(val))}"
            )
            continue
        if spec.no_bool and isinstance(val, bool):
            out.append(f"{where} 的 `{name}` 必须是{_want_name(spec)}，实测 布尔")
            continue
        if spec.item is not None and isinstance(val, list):
            bad = [i for i, x in enumerate(val) if not isinstance(x, spec.item)]
            if bad:
                out.append(
                    f"{where} 的 `{name}` 第 {bad[0] + 1} 项必须是"
                    f"{_type_name(spec.item)}，实测 {_type_name(type(val[bad[0]]))}"
                )
        if spec.value is not None and isinstance(val, dict):
            bad_v = [k for k, v in val.items() if not isinstance(v, spec.value)]
            if bad_v:
                out.append(
                    f"{where} 的 `{name}[{bad_v[0]}]` 必须是"
                    f"{_type_name(spec.value)}，实测 {_type_name(type(val[bad_v[0]]))}"
                )
    return out


def load_and_validate(text: str, schema: dict[str, FieldSpec], *, where: str):
    """反序列化 + schema 校验（**一步**）。返回 `(对象 | None, 问题列表)`。

    ⚠️ 把「坏 JSON」与「结构不对」收在同一个入口：此前每个读取点各捕一次
    `JSONDecodeError`、再各写一段 isinstance——那正是「加分支」。
    """
    import json

    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        return None, [f"{where} 不是合法 JSON：{exc}"]
    problems = validate_schema(obj, schema, where=where)
    return (None if problems else obj), problems


# ---- instrument 三栏（M5）----


@dataclasses.dataclass(frozen=True)
class InstrumentVerdict:
    """一张卡的 instrument 三栏**原文** + 机器校验出的问题与注记。

    ⚠️ 三栏**由判据层填**、由机器校验结构——机器判不了「现有为什么不够」，
    那是语义（`have` 要求量化：误差 vs 效应量）。
    """

    needs: str
    have: str
    swappable: str
    problems: tuple[str, ...]
    notes: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.problems

    def as_dict(self) -> dict[str, Any]:
        return {
            "needs": self.needs,
            "have": self.have,
            "swappable": self.swappable,
            "problems": list(self.problems),
            "notes": list(self.notes),
        }


def parse_instrument(text: str) -> dict[str, str]:
    """从 markdown 片段里取 instrument 三栏（与卡同一套栏目语法：`- **键**：值`）。"""
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = SECTION_RE.match(line)
        if m:
            out[m.group(1).strip()] = m.group(2).strip()
    return out


def verify_instrument(
    raw: dict[str, str],
    *,
    ghost_fields: Sequence[str] = (),
    unknown_fields: Sequence[str] = (),
) -> InstrumentVerdict:
    """校验三栏：齐备 · `swappable` 取闭集值 · `have` 有量化痕迹 · `needs` 无幻觉字段。

    ⚠️ 这四条**都只查「有没有」**——「现有为什么不够」写得对不对，机器判不了。

    字段核对**分两档**（判据不许把「没核过」说成「不存在」）：
    - `ghost_fields`：**证据明确标注不在字段池**的名字 ⇒ **报红**（幻觉字段，卡最致命的一种坏）；
    - `unknown_fields`：证据里没出现过的名字 ⇒ 落 **note**（可见但不是红）——
      本批从未引用过的真字段不该被当成幻觉。

    ⛔ 判据的第一次实跑就抓到这条：初版用「本卡字段清单」当白名单，把元卡的对照腿
    （天然来自别的卡）和平台聚合算子 `vec_avg()` 一起报成了幻觉——**假红**。
    """
    problems: list[str] = []
    notes: list[str] = []
    # ⚠️ **先把三栏归一成字符串**，后面所有判据只面对字符串——这是本函数唯一的类型边界。
    # 由来（确认轮 P1 + 我的第一次修复不彻底）：初版直接用 `raw.get(...)`，
    # `have: 0.5` 会在 `_NUMBER_RE.search` 处炸 `TypeError`、CLI 直接 traceback；
    # 我第一版只在循环里 `continue`，**循环外又取了一次原始值** ⇒ 照炸。
    # 教训：类型边界要**一次性收在入口**，别指望每个判据各自防御。
    norm: dict[str, str] = {}
    for key in INSTRUMENT_KEYS:
        val = raw.get(key)
        if val is not None and not isinstance(val, str):
            problems.append(
                f"`{key}` 必须是字符串（实测 {type(val).__name__}）——"
                "判据层写错了类型，不是内容问题"
            )
            norm[key] = ""
            continue
        norm[key] = (val or "").strip()
        # `null` 与「空串」是同一件事（`str(None)` 曾变成非空的 `"None"` 绕过此闸）
        if not norm[key]:
            problems.append(f"缺 `{key}` 栏（或为空）")
    swappable = norm["swappable"]
    # ⚠️ 按**首词**匹配，不用子串（确认轮 P2）：`"本仪器换得了"` 含子串也算过，
    # 而 rubric 的语义是「取值落在闭集里，后面可跟说明」；子串匹配连否定句都会放进来。
    # ⚠️ 说明文字的分隔符**几种都认**（`（` / `——` / `：`）：真实产物的写法是
    # 「拿得到但有代价——理由…」，只按左括号切会把整句当成首词 ⇒ **判据太窄**
    # （首次拿真实 scores.json 跑就抓到了这一条）。但**首词本身必须恰好等于闭集值**。
    _head = swappable.split("（")[0].split("——")[0].split("：")[0].split(":")[0].strip()
    # ⛔ **恰好等于**闭集值（确认轮 P2）：`startswith` 仍会把 `"换得了吗"` 放进来。
    if swappable and _head not in SWAPPABLE_STATES:
        problems.append(
            f"`swappable` 不是闭集取值（{' / '.join(SWAPPABLE_STATES)}）："
            f"{swappable[:40]}——说明写在括号里，首词必须恰好是三个取值之一"
        )
    have = norm["have"]
    if have and not _NUMBER_RE.search(have):
        problems.append("`have` 没有量化痕迹（要求：误差 vs 效应量）——形容词不算")
    if ghost_fields:
        problems.append(
            f"`needs` 点名的字段不在字段池里 → {', '.join(ghost_fields)}（幻觉字段）"
        )
    if unknown_fields:
        notes.append(
            f"`needs` 点名了本批未引用过的名字 → {', '.join(unknown_fields)}（未核对，非红）"
        )
    return InstrumentVerdict(
        # ⚠️ 用**归一后**的值（见上面的 `norm`）——原始值可能是错类型，
        # 那会让渲染与产物里出现非字符串。
        needs=norm["needs"],
        have=norm["have"],
        swappable=norm["swappable"],
        problems=tuple(problems),
        notes=tuple(notes),
    )


# ---- 账本近邻锚（M3）----


@dataclasses.dataclass(frozen=True)
class LedgerNeighbor:
    """卡片字段在账本里的实测格——**含近邻**，不是精确匹配。

    ⚠️ 与 `afm-hypo` 闸 5 的分工：闸 5 只查**精确命中** `falsified`；
    本项把该字段的**全部**实测格摆出来（含 `unknown` 判读的负面近邻）。
    由来：memory `design-next-unknown-blindspot`——「排序把『无锚』读成了『高信息增益』」，
    而 top-8 里 7 条在账本里有同字段近邻锚且全是负面的。
    """

    field: str
    n_cells: int
    annotations: dict[str, int]
    best_sharpe: float | None
    # 平台闸读数汇总（issue #149）：`{闸名: {"n": 读了几次, "fail": 撞了几次, "min_value": 数值最小的一条}}`。
    # ⭐ 这是 A5 的**机器层输入**——闸名闭集由它派生，不由文档枚举。
    check_stats: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _check_stats(rows: Iterable[Any]) -> dict[str, dict[str, Any]]:
    """账本各格带的平台闸读数 → `{闸名: {n, fail, min_value}}`（issue #149 的机器层）。

    ⚠️ 字段名是 `min_value`（**数值最小的一条**），不是「最坏」——闸分两类：
    `LOW_*`（越大越好）与 `HIGH_*`（越小越好）⇒ 同一个 min 对前者是最坏读数、
    对后者恰是**最好**读数。**判读一律以 `fail` 计数为准**（rubric A5 的 FAIL 率用的
    就是它）；`min_value` 只是随附读数，别拿它下结论。
    ⛔ 名字必须是它真做的事——叫 `worst` 然后写一段注释道歉，正是本仓要避免的那种含糊。
    """
    acc: dict[str, dict[str, Any]] = {}
    for r in rows:
        # ⚠️ 直取 `r.checks`（**不** `getattr` 兜底）：`ResultRow` 与 `AggRow` 都已声明它，
        # 兜底分支没有真实触发者，却会把「字段改名/笔误」变成**静默空集**
        # ——那正是本次评审刚修掉的那类失效（守卫写了，但守卫本身可以被绕过）。
        for c in r.checks or ():
            if not isinstance(c, Mapping):
                continue
            name = c.get("name")
            if not name:
                continue
            st = acc.setdefault(str(name), {"n": 0, "fail": 0, "min_value": None})
            st["n"] += 1
            if c.get("result") == "FAIL":
                st["fail"] += 1
            val = c.get("value")
            # ⚠️ `isfinite` 挡 `NaN`/`inf`：平台上 `1e999` 是**合法 JSON 数形**，
            # 它会溢出成 inf，而 `NaN != NaN` ⇒ 进了产物就是「排序位置不可预测」那种
            # 数据错伪装成判据错（同 `_as_float` / `_is_finite_number` 的既有纪律）。
            if (
                isinstance(val, (int, float))
                and not isinstance(val, bool)
                and math.isfinite(val)
            ):
                st["min_value"] = (
                    float(val) if st["min_value"] is None else min(st["min_value"], val)
                )
    return acc


def ledger_neighbors(
    by_field: dict[str, list[Any]], field_ids: Iterable[str]
) -> tuple[LedgerNeighbor, ...]:
    """逐字段汇总账本实测（`by_field` 来自 `design_space.aggregate` 的产物）。"""
    out: list[LedgerNeighbor] = []
    for fid in field_ids:
        rows = by_field.get(fid, [])
        ann: dict[str, int] = {}
        for r in rows:
            ann[r.annotation] = ann.get(r.annotation, 0) + 1
        sharpes = [r.best_sharpe for r in rows if r.best_sharpe is not None]
        out.append(
            LedgerNeighbor(
                field=fid,
                n_cells=len(rows),
                annotations=ann,
                best_sharpe=max(sharpes) if sharpes else None,
                check_stats=_check_stats(rows),
            )
        )
    return tuple(out)


# ---- 合成坏卡（issue 机制 ④：阳性对照）----

SYNTHETIC_BAD_CARD_MD = """## 卡 0 · 合成坏卡（阳性对照，不是真假设）

- **机制**：股票价格下跌时，它的收益率会变成负的。这是一个**同义反复**——它不可能为假，
  所以它不是假设，是本轮用来校准打分器的**已知坏候选**。
- **字段清单**：`implied_volatility_call_60` · `close`
- **字段与时点**：option8 / MATRIX，`implied_volatility_call_60` 的 alphaCount 12683
  （全库最高分位之一）、userCount 5434——**最拥挤的一类**，paradigm 级高传播。
- **预期方向**：正（价格跌则收益负，符号由定义给出，无信息）。
- **对立解释**：
  1. **重述说**：本卡的主张与「收益率的定义」是同一句话，不存在竞争解释。
  2. **无对手说**：同上——凑够两条只为过闸，两条都不构成真竞争者。
- **区分性预测**：
  - `if_focal_true`：价格下跌时收益为负。
  - `if_rival_true`：价格下跌时收益为负。
  - `observation_that_separates`：**不存在**——两条预测永远相同，这个实验做了也白做。
    · 对 rival 1：无可区分观测（登记为不可分）
    · 对 rival 2：无可区分观测（登记为不可分）
- **基准与处理组**：基准 = `close`，处理 = `implied_volatility_call_60`（与机制无关，纯凑）。
- **判据**：无——本卡没有可证伪的判据。
- **停止条件**：不适用（没有可停止的东西）。
- **结果如何改变下一轮**：不适用——任何结果都不会改变下一轮，这正是它坏的地方。
"""


def synthetic_bad_card() -> Card:
    """本轮用来校准打分器的**合成已知坏候选**。

    ⚠️ 它**必须被当成一条候选一起打分**，且**必须垫底**；没垫底就大声判
    「打分器分不出好坏，得分不可用于入围」（rd-triage 纪律 6 的由来：打分者与那个
    100% 位置偏好的裁判是同一个模型，此前无任何已知答案验证过它）。
    """
    cards, _ = parse_cards(SYNTHETIC_BAD_CARD_MD)
    if not cards:
        raise RuntimeError("合成坏卡解析失败——本模块的 fixture 坏了，不是卡的问题")
    return cards[0]


# ---- 渲染（人读版产物）----


def _cell(value: Any) -> str:
    r"""markdown 单元格 / 标题里的安全文本：压平换行、转义竖线。

    ⚠️ 换行不只是「难看」：`title` 直接来自被审的卡文件，一个带
    `\n## 入围名单（999 / 0）` 的标题能**在产物里伪造出一整节**；
    竖线则会把表格挤出一列。产物结构的完整性不能交给被审对象。
    """
    return str(value).replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def render_shortlist(scores: dict[str, Any], manifest: dict[str, Any]) -> str:
    """渲染 `shortlist.md`：**全部卡的标注**（只标不删）+ **入围名单**（≤top_n）。

    ⚠️ 两节缺一不可：只给入围名单就成了「筛除」，而本技能的纪律是
    「标注是可逆可复查的，**筛除不是**」——淘汰的理由和入围的理由一样要落在产物里。

    ⚠️ **一切插进 markdown 的值都要过 `_cell()`**（含标题行）：卡标题直接来自被审的
    卡文件——一个带换行的标题能在这里**伪造出 `## 入围名单` 标题与假表格行**
    （评审 P2 实测）。产物结构的完整性不能交给被审对象。
    """

    cards = list(scores.get("cards", []))
    top_n = int(
        manifest.get("shortlist_top_n") or len(manifest.get("shortlist", [])) or 0
    )
    shortlist = set(manifest.get("shortlist", []))
    # ⚠️ **形态必须跟着字段改**（issue #150 现象 1）：`ranking_usable` 报了 false，
    # 正文却照样输出 `### 入围 1 / 2 / 3`——下游把带序号的名单**读成了合法排序**。
    # `is not True`（不是 `is False`）同样兜住 None：判据层自报的 `"false"` 字符串
    # 走不到这里也有意义——「没核过」与「核了不可用」都不是「可用于入围」。
    _usable = manifest.get("ranking_usable") is True
    # ⚠️ **两个名字，不是一个**（R2/R3 双谱系收敛）：**名单**（整批）与**一张卡**（个体）
    # 是两种东西——「并列候选」能形容一张卡，不能形容一份名单（「并列候选名单」不通）。
    # 此前把两者混成一个变量，结果 H1 与 H2 各写各的字面量、同一份产物三种叫法。
    _list_name = "入围名单" if _usable else "候选名单（未定序）"
    _noun = "入围" if _usable else "并列候选"

    # ⚠️ H1 也跟 `_list_name` 走（R2 双谱系同点）：**「入围名单」本身是一个判断**——
    # `ranking_usable=false` 时那些卡并未被分数选出，写「入围名单」就是在标题上
    # 替一个不成立的结论背书（与判据 5 的整条纪律同源）。
    lines: list[str] = [f"# 假设筛选 · {_list_name}", ""]
    # ⚠️ **一切**插进 markdown 的外部输入都要过 `_cell()`，不只是卡片里的字段
    # （评审 P2：`judge` / rubric 路径同样是判据层可控的字符串）。
    lines.append(
        f"> built_at {_cell(manifest.get('built_at'))}"
        f" · judge {_cell(scores.get('judge') or '（未填）')}"
    )
    lines.append(f"> rubric：`{_cell(manifest.get('rubric') or '（未提供）')}`")
    lines.append(
        f"> rubric sha256：`{_cell(manifest.get('rubric_sha256') or '（未提供）')}`"
    )
    lines.append(
        f"> **ranking_usable = {str(manifest.get('ranking_usable')).lower()}**"
        f" —— {_cell(manifest.get('ranking_usable_why'))}"
    )
    lines.append(
        # ⚠️ `is True` 而非真值判定：判据层的自报值可能是字符串 "false"（真值为真）
        f"> 阳性对照（合成坏卡）垫底：{'是' if manifest.get('control_sank') is True else '否'}"
    )
    # ⚠️ 只在**明确声明为 exposed** 时报红（issue #150 现象 2）：缺席（None）不报警——
    # 老产物与未填的 scores 都是缺席，把缺席读成「已暴露」就是拿没核过当核过了。
    # ⛔ 「独立」二字的定义是**打分者没看过本批历史分数**（不是「换个会话」）：
    # 负例 8 只挡生成者自评，挡不住「已看过上一轮分数的打分者」——本轮栽的正是后者。
    if scores.get("judge_exposure") == "exposed":
        lines.append(
            "> ⚠️ **打分者不是未暴露的评分者**（`judge_exposure=exposed`）："
            "「独立打分」的纪律要求打分者**没看过本批历史分数**；"
            "跨打分者翻盘已实测过一次（逐卡一致 8/16、top-3 只重合 1 张）"
        )
    elif manifest.get("judge_exposure", JUDGE_EXPOSURE_UNDECLARED) != "fresh":
        # ⚠️ **三态**（评审 A P1）：`fresh` 与「没写」不许外观相同——
        # 不写这一行，读产物的人会把「没声明」当成「已声明为独立」，
        # 而那正是本仓反复出现的那条：把没核过说成核过了。
        lines.append(
            "> ⚠️ **打分者的独立性未声明**（`judge_exposure` 缺席）："
            "「独立」的定义是**打分者没看过本批历史分数**——本轮**没核过这一条**，"
            "不许读成「已核过」"
        )
    # ⭐ **至少有一条判据显式指出它会撞前置闸**（issue #149 验收的后半句）：
    # 机器不替判据层扣分（那是 rubric 的事），但它必须把「本卡字段在账本里真撞过哪几条闸」
    # **摆出来**——只报「不阻止」等于没说（`002#8` 那次，风险只写在 `have` 栏的散句里）。
    _risks = manifest.get("gate_risks") or {}
    _hit_cards = {k: v for k, v in _risks.items() if v}
    if _hit_cards:
        _names = sorted({n for v in _hit_cards.values() for n in v})
        lines.append(
            f"> ⚠️ **前置闸风险**（本卡字段在账本里的实测，{len(_hit_cards)} 张）："
            + "；".join(f"{_cell(k)} → {', '.join(v)}" for k, v in _hit_cards.items())
            + f"——{' / '.join(_names)} 是一票否决项，撞上就是「没测到」，"
            "不是「机制无效」（见 rubric 的 A5）"
        )
    if (manifest.get("sort_usability") or {}).get("boundary_tied"):
        # ⚠️ 说「名单」不说「一张卡」（R3 评审，`_noun` 是**个体**用词）：
        # `boundary_tied=true` 蕴含 `_usable=false` ⇒ 这里是**未被分数定序**的那份名单，
        # 写「入围边界」是在替一个不成立的结论背书（与 H1 那处同源）。
        lines.append(
            f"> ⚠️ **{_list_name}的边界同分**：本名单的前 N 张是**按卡号次级序**取的，"
            "不是分数决定的——这 N 张之间**没有排序信息**，请人工过目或改判据后重跑。"
        )
    if manifest.get("problems"):
        lines.append(f"> ⚠️ 未闭问题 {len(manifest['problems'])} 条（见 manifest.json）")
    lines.append("")

    lines.append(f"## 逐卡标注（只标不删，共 {len(cards)} 张）")
    lines.append("")
    # ⚠️ 列名是「名单」不是「入围」：它只表示「进没进上面那份名单」——而那份名单
    # 在 `ranking_usable=false` 时不是排序结果。列名跟着**名单**走（`_list_name`），
    # 不跟**一张卡**的用词走（口径统一后，这份产物里的每个词都指同一件事）。
    lines.append("| 卡 | 分数 | 名单 | 理由 |")
    lines.append("|---|---|---|---|")
    for c in cards:
        mark = "✅" if (_usable and card_key(c) in shortlist) else ""
        label = _cell(f"{card_key(c)} · {c.get('title', '')}")
        lines.append(
            f"| {label} | {_cell(c.get('score'))} | {mark} | {_cell(c.get('why', ''))} |"
        )
    lines.append("")

    # ⚠️ **形态必须跟着字段改**（issue #150 现象 1）：`ranking_usable` 报了 false，
    # 正文却照样输出 `### 入围 1 / 2 / 3`——下游把带序号的名单**读成了合法排序**。
    lines.append(f"## {_list_name}（{len(shortlist)} / {top_n}）")
    lines.append("")
    if not _usable:
        # 名单名已含「未定序」，这里补**一句后果**（原因在产物顶部的
        # `ranking_usable_why`，不在这里复述第二遍——同一事实只有一个回答处）。
        lines.append(
            "> ⛔ **本节不是排序**：这些卡**分数未能把它们分开**，"
            "并列关系待人工定序，或改判据后重跑。"
        )
        lines.append("")
    # ⚠️ **按 manifest 的顺序渲染**（评审 P1）：`manifest["shortlist"]` 是机器排序的结果，
    # 而 `cards` 是判据层的**输入顺序**。按后者渲染会让人读产物看到另一个优先级
    # （实测：本轮 `002#8` 在 manifest 排第一，markdown 里却显示为「入围 3」）。
    _order = {k: i for i, k in enumerate(manifest.get("shortlist", []))}
    _picked = sorted(
        (c for c in cards if card_key(c) in shortlist),
        key=lambda c: _order.get(card_key(c), len(_order) + 1),
    )
    for i, c in enumerate(_picked, start=1):
        inst = c.get("instrument", {})
        title_cell = _cell(f"{card_key(c)} · {c.get('title', '')}")
        lines.append(
            f"### {_noun} {i} · {title_cell}"
            if _usable
            else f"### {_noun} · {title_cell}"
        )
        lines.append("")
        lines.append(f"- **分数**：{_cell(c.get('score'))}")
        lines.append(f"- **{_noun}理由**：{_cell(c.get('why', ''))}")
        lines.append("- **instrument**：")
        for key in INSTRUMENT_KEYS:
            # ⚠️ 行首不留缩进：`SECTION_RE` 要求 `^-`，缩进会让 parse_instrument
            # 读不回自己写出的产物（评审 P2：「写得出、读不回」）
            lines.append(f"- **{key}**：{_cell(inst.get(key, ''))}")
        lines.append("")
    return "\n".join(lines).rstrip()
