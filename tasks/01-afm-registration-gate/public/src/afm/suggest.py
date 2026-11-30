"""排序建议（issue #14 完成标准 4）：按信息增益×过线概率输出 top-3 下一发候选。

六发实证（issue #11）「选下一发」的显式固化，不是新算法：设计空间图景盘点
（账本聚合 → 未测邻格）→ 排除禁区/已证伪 → 三线预估判读（过/悬/FAIL）→
失败预案即信息增益声明（hypothesis-005/006 的实际动作，逐项对应）。

两个完成标准关键词的落地口径（triage §2 显式设计决策）：
- 「过线概率」= 三线预估 + 判读，不造概率数字——189+3 结果撑不起概率分布，
  六发从未输出过概率数值；
- 「信息增益」= 假设类型绑定的规则化声明：window（补窗口曲线实测点，G11 路线；
  兑现条件与实证见 `_window_candidates` 的同名注释）
  / mixture（验证组件相关假设，G13 路线）/ field（开/封字段族）。

预估永远是预估（intent 红线）：每条预估带锚点出处，无锚如实标「未知/借用」，
不编数字。建议器是只读消费者——不写库、不触网、不登记候选；表达式草案是
私有设计产出（stdout/--out，不自动入库，同 candidates YAML 红线）。
"""

import dataclasses
import math
from typing import TYPE_CHECKING, Any

from . import projection
from .design_space import (
    MARKET_GROUP,
    MEMORY_YIELD_DESIGN_SPACE,
    VEC_AGG_PREFIX,
    AggRow,
    Condition,
    Operand,
    is_atomic_field,
    is_atomic_or_aggregated,
    is_nested_ts_field,
    normalize_expression,
    outer_sort_key,
    parse_expression,
    raw_field_of,
    window_sort_key,
)

if TYPE_CHECKING:
    # 仅注解用——本模块不 import datafields（网络层不进建议器，issue #32 PR1
    # 既定口径）；运行时按结构校验（`_is_field_stats`），不依赖具体类。
    from .datafields import FieldStats

# --- 常量（全部带出处；预估口径的敏感性可由 design project --mix/--window 检验） ---

# 强形态（memory: yield-expression-design-space §1——唯一强信号形态 =
# close 分母 yield 的水平相对化）。op 存裸名（design_space.Component 口径）。
STRONG_DENOMINATOR = "close"
STRONG_OP = "rank"  # ts_rank

# 邻格窗口集合：六发 + 旧仓 close-yield 族实测窗格；21/42 等短窗当年判读
# 「ts_rank 对季度数据失去区分度」（hypothesis-006 §一）不进。
WINDOW_CHOICES = (63, 126, 252)

# 窗口折扣区间 [下界, 上界]：同族换窗后 sharpe 的预估折扣。锚点：G11 实测
# 1.87 / 族 best 2.50 ≈ 0.75（63 窗）、1.62 / 2.18 ≈ 0.74——下界取保守 0.7。
WINDOW_DISCOUNT = (0.7, 1.0)

# 混合 sharpe 上界因子：G13 实测 1.87 = 组件最大 1.62 的 1.155——混合后
# sharpe 可反升（正交源贡献），上界 1.2× 组件最大覆盖之；下界 = 线性加权。
MIX_SHARPE_UPPER_FACTOR = 1.2

# 正交源最低强度：低于此混合判读必 FAIL（弱源拖不动），不构造。
ORTH_SOURCE_MIN_SHARPE = 1.0
# 压线配比扫描：降序取 mix_correlation(w, ρ_ac) < 平台线的最大者
# （主体权重最大 = sharpe 保得最多——六发 0.7+0.3 选型逻辑）。
# 下限 0.60 = 等权稀释器红线（memory: yield-expression-design-space §3：
# 0.5+0.5 是 sharpe 稀释器，压线须不对称配比——再低就趋近等权陷阱）。
WEIGHT_SCAN = (0.95, 0.90, 0.85, 0.80, 0.75, 0.70, 0.65, 0.60)

# SELF_CORR 悬区下界：推演回测误差 0.0244（projection 模块注释），推演值
# 落 [0.68, 0.7) 实际可能超线——六发「差之毫厘」语义，判「悬」不判「过」。
SELF_CORR_NEAR = 0.68

# 判读等级（fail < unknown < near < pass——排序用；kimi 轮 1 P2：初版
# unknown/near 写反与注释矛盾。意图：near（有锚悬区，如 G13 压线）排
# unknown（无锚首测）之前——六发先推有据候选，无锚开族殿后，G1 先例）
_VERDICT_RANK = {"fail": 0, "unknown": 1, "near": 2, "pass": 3}

# 假设类型清单单源（phase-1 选取序 = 六发收敛路径序；order/label 从此派生）
# KINDS 是三路线选取序（类型代表制/阈值分支的驱动）——epsilon 故意不入：
# 它不参与 top-N 竞争（独立字段保底），入内即违反本不变量
KINDS = ("mixture", "window", "field")
_KIND_LABEL_MAP = {
    "mixture": "混合稀释",
    "window": "窗口差异化",
    "field": "字段开族",
    # epsilon 单源注册（sibling S3：原为模块级 mutation 式追加，分裂）
    "epsilon": "epsilon 探索位",
}

# 账本外新字段开族的标准组（issue #32 拍板①：固定标准组 + 显式标注——
# 外部字段无账本 anchor，首测考字段不考 settings，控制变量；取值 = 账本
# 主用组，G13 首过线发原配 industry/INDUSTRY）
EXTERNAL_DEFAULT_GROUP = "industry"
EXTERNAL_DEFAULT_NEUTRALIZATION = "INDUSTRY"

# 开族首测窗口（field 路线两构造点 + 标题共用单源——pr-ready sibling S8：
# 4 处字面量归一，63 = G11 实证最优窗）
FIRST_TEST_WINDOW = 63

# 开族候选的「腿」值域单源（issue #57 缺口三）：成对产出后每条候选必属其一。
# 无分母腿排前——只批一发时先买「字段本身有无信号」那一位
# （memory `single-variable-control`）。
LEG_NO_DENOMINATOR = "no_denominator"
LEG_WITH_DENOMINATOR = "with_denominator"

# 候选来处值域单源（sibling S5-A：verdict 有 _VERDICT_RANK、kind 有 KINDS，
# origin 是第三种判别值，不走裸串）
ORIGIN_LEDGER = "ledger"
ORIGIN_EXTERNAL = "external"

# 「账本外新入场」标注字面量单源（sibling S7：title/注记/render 头注/CLI
# 来源行共用——改措辞只动这一处，头注不再与标题漂移）
EXTERNAL_TAG = "账本外新入场"

# epsilon 形态库（issue #32 PR2 拍板②「维度多样性」的形态维）：强形态外
# 的有据变体，按 (op, 分母) 组织——选择时避开账本已测组合（形态距离的
# 全部实质：与 close 分母 yield 族的差异最大化）。变体出处：zscore 无分母
# = G16 实测 0.32 弱但非零（est_eps 挂分母才 -0.18 翻负）；rank 无分母 =
# 变化率对照位。窗口取族曲线中段 126 / 长端 252（63 是强形态窗，避开）。
EPSILON_FORMS = (("zscore", None, 126), ("rank", None, 252))

# epsilon 槽位 kind 值（注册见 _KIND_LABEL_MAP；KINDS 不含它，理由见上）
EPSILON_KIND = "epsilon"

_LINE_LABEL = {"sharpe": "sharpe", "self_corr": "SELF_CORR", "fitness": "fitness"}


@dataclasses.dataclass(frozen=True)
class _FieldStatsSnapshot:
    """旁注元数据的**内部快照**（issue #92）：校验后从注入对象拷贝三数值。

    为什么多这一层：注入方可以是鸭子类型对象（校验刻意不绑 datafields 类），
    按引用持有会在 suggest() 返回后被外部变异——codex 评审 P2 实测场景：合法
    SimpleNamespace 传入后把 coverage 改成 str，渲染期乘法抛 TypeError。
    入口校验通过后立即拷贝成 frozen 值对象，渲染与调用方的后续行为解耦
    （field_description 是 str 天然按值，本类给三元组补同等语义）。
    """

    coverage: float | None = None
    alpha_count: int | None = None
    user_count: int | None = None


@dataclasses.dataclass
class Suggestion:
    """一条下一发候选：表达式草案 + 假设 + 三线预估 + 判读 + 信息增益。

    line_verdicts 是结构化判读真身（verdict 由它派生）；verdict_lines 只是
    渲染文案（顺序对应 line_verdicts 的键序，但不承载状态——反解析即漂移）。
    """

    kind: str  # window / mixture / field
    title: str
    expression: str
    group: str | None
    neutralization: str | None
    hypothesis: str
    sharpe_est: tuple[float, float] | None  # [下界, 上界]；None = 无锚未知
    self_corr_est: tuple[float, str] | None  # (推演/借代值, 依据文案)；None = 未知
    fitness_est: str  # 文案（≈区间 或 未知）
    line_verdicts: dict[
        str, str
    ]  # 三线状态 {sharpe/self_corr/fitness: pass|near|fail|unknown}
    verdict_lines: list[str]  # 每线明细文案（渲染透明，纯展示）
    info_gain: str  # 失败预案声明（兑现条件见 _window_candidates / _mixture_candidate）
    overlap_note: str  # 与禁区格的重叠提示
    # 候选来处（issue #32 PR1）：ledger = 账本内已见字段（默认，存量构造点
    # 零改动）/ external = datafields 账本外新入场。消费者 = 排序后置
    # （同判读同级时账本内有据者优先）与测试过滤；「账本外新入场」标注
    # 由 title 承载（EXTERNAL_TAG 单源），渲染层不读此字段。
    origin: str = ORIGIN_LEDGER
    # 开族路线的**分子出处原文**（issue #57 PR2）：平台给的 description 与数据集名，
    # **不做任何档位判断**——判据不足时下结论就是误导（有界小实验见
    # `docs/experiments/exp003-field-semantic-judgment/`：纯 description 关键词宽窄
    # 两版都不可靠，会把累计存量与分析师估计值判成流量）。
    # 旁注是**给人判用的线索**，故只呈现一手文本。None = 该字段查不到（不在缓存里）
    # 或本候选不是 field 路线；前者如实渲染「无描述可查」，后者不渲染此行。
    #
    # ⚠️ **必须排在所有既有字段之后**：这两个字段曾经插在 `origin` 之前，第 3 轮
    # 评审 P2 指出——若有调用方用**位置参数**传 `origin`（`Suggestion(…, "external")`），
    # 它会静默写进 `field_description` 而 `origin` 退回默认值，**候选来处判错**。
    # 当时全仓六处构造点都用关键字参数（已 grep 核实，不可触发），但把新字段一律
    # 追加在末尾才**结构性地**消除这一类风险——不靠「以后记得用关键字」。
    field_description: str | None = None
    field_dataset_name: str | None = None
    # 开族候选的成对关系（issue #57 缺口三）：`field_pair_key` = 同一字段两条腿
    # **共享**的键（= 字段名），`field_leg` = 该腿属哪一半（值域见 `LEG_*`）。
    # 两个都只服务**排序**（让两腿相邻、无分母在前），不参与判读/去重/渲染文案。
    # 非 field 路线恒 None ⇒ 排序键退化成原来的 `s.title`，**逐字等价**。
    #
    # ⚠️ 与上面两个旁注字段同理：**必须追加在所有既有字段之后**（位置参数兼容）。
    field_pair_key: str | None = None
    field_leg: str | None = None
    # 开族候选的**平台元数据三元组**（issue #92：coverage/alphaCount/userCount
    # 进旁注）。口径与语义（只呈现不判档、None 的两种「没有」如何渲染）见
    # `suggest()` docstring 的 field_stats 段——canonical 只留那一处。
    # 值必为 `_FieldStatsSnapshot`（入口校验后快照，见该类 docstring）。
    # 同 field_description 的教训：三处产出点一律走 `raw_field_of(field)` 查表
    # （缓存键是平台裸字段名）。⚠️ 追加在所有既有字段之后（位置参数兼容，同上）。
    field_stats: "_FieldStatsSnapshot | None" = None
    # **风险过滤**理由（#134 轮 3）：非空 = 路由把它放进「未推荐节」，但**判读栏
    # 不受影响**（仍如实 `unknown`）。与 `fail` 的区别：`fail` 是结论（线锚在实测上），
    # 本字段是**策略**（值来自借代/推演）。渲染成 `fail_reason` 的一部分。
    # ⚠️ 追加在所有既有字段之后（位置参数兼容，同上）。
    risk_flags: tuple[str, ...] = ()

    @property
    def verdict(self) -> str:
        return _combined_verdict(self.line_verdicts)

    @property
    def sort_key(self) -> tuple[int, float]:
        # 判读优先 → sharpe 下界降序（无锚 -1.0 排后）；输出确定性补 kind/title
        lower = self.sharpe_est[0] if self.sharpe_est else -1.0
        return (_VERDICT_RANK[self.verdict], lower)

    @property
    def fail_reason(self) -> str:
        """未推荐原因（从结构化状态生成——不反解析渲染文案）。

        **两个来源分开写**（#134 轮 3 A-P1）：线 `fail` 是**结论**（锚在账本实测上），
        `risk_flags` 是**策略**（值来自借代/推演、非本候选实测）。混成一句会让操作员
        把估值读成平台给出的失败（轮 2 两条谱系重合点到的那处）——所以理由串里
        **风险项自带参考值**，读的人知道「为什么被拦、值是多少」，可手动发。

        迭代 _LINE_LABEL（键序即声明序）——加第四线只改 _LINE_LABEL 一处
        （boundary 评审 P3：三处字面同步减两处）。
        """
        parts = [
            f"{label} 线预估 FAIL"
            for name, label in _LINE_LABEL.items()
            if self.line_verdicts.get(name) == "fail"
        ]
        parts += list(self.risk_flags)
        return "；".join(parts) if parts else "三线预估 FAIL"


@dataclasses.dataclass
class SuggestResult:
    """建议器输出：top 候选 + 未推荐（FAIL）明细 + epsilon 槽位 + 注记。"""

    top: list[Suggestion]
    # 未推荐候选（两类来源）：判读 `fail`（结论，锚在账本实测上）或带
    # `risk_flags`（风险过滤策略，值来自借代/推演）——`fail_reason` 取原因。
    rejected: list[Suggestion]
    notes: list[str]  # 空态原因、护栏触发记录（如实，不静默吞）
    # epsilon 探索位（issue #32 PR2）：固定 ≤1 条，不进 top-N 排序竞争——
    # 独立字段保底出现（账本非空时——空账本提前返空，第一发设计留给
    # 设计者，G1 先例），正是「保护探索不被利用挤死」的实现形式。None 的
    # 路径：外部输入不全/差集空（无 epsilon 专属注记——field 路线的差集
    # 注记已覆盖该事实）/无映射或全非原子/全撞幂等（后两类与形态库穷尽
    # 同款有专属注记）。
    epsilon: Suggestion | None = None


# --- 判读 ---


def _line_status(lo: float | None, hi: float | None, line: float) -> str:
    """区间 vs 平台线的三态（越大越好线）：pass（全区间过）/ near（跨线——悬）/ fail（全区间不过）。

    SELF_CORR 不走这里（越小越好且双阈值悬区语义），见 _self_corr_status。
    """
    if lo is None or hi is None:
        return "unknown"
    if lo >= line:
        return "pass"
    if hi < line:
        return "fail"
    return "near"  # 区间跨线：可能过可能不过——悬


def _self_corr_status(value: float) -> str:
    """**只对「候选本身的实测」**适用——别的来处走 `_self_corr_verdict`（#134）。"""
    if value < SELF_CORR_NEAR:
        return "pass"
    if value < projection.SELF_CORR_PLATFORM_LINE:
        return "near"  # 悬区：回测误差 0.0244 内实际可能超线（本函数只对实测值适用）
    return "fail"


# SELF_CORR 值的**来处**（issue #134）——它是判读的输入，不是文案措辞。
# 只有对候选本身的实测才能给出乐观档；借代与推演都不是对本候选的测量。
SELF_CORR_MEASURED = "measured"  # 对候选本身的实测
SELF_CORR_BORROWED = "borrowed"  # 同族最近窗借代：**别的 alpha** 在其提交时点的读数
SELF_CORR_EXTRAPOLATED = "extrapolated"  # 曲线/混合公式推演（结构假设）


def _self_corr_verdict(value: float, provenance: str) -> str:
    """按**来处**定档：**只有实测**能定档；非实测一律 `unknown`。

    为什么不是「非实测就按值判档」：跨窗借代两次实测两次错，一次差 0.43（借
    0.5042 → 实测 0.9373 FAIL）——**`pass` 就是这么发出去的**（#134）。借代值
    是**别的 alpha** 的读数，推演值是**别的族**的实测点连线，两者都不是**对本
    候选**的测量 ⇒ 两个方向都不许定档。

    保守不推荐是**另一件事**：由 `_self_corr_risk` + `Suggestion.risk_flags` 承担
    （#134 轮 3 拆开）——值过线时拦下候选，但**不写进本函数的返回值**。判读栏要
    诚实、策略归路由；混用过一版（过线判 `fail`），被两条谱系连两轮点到，故拆开。
    """
    if provenance == SELF_CORR_MEASURED:
        return _self_corr_status(value)
    return "unknown"


def _self_corr_risk(value: float, provenance: str) -> str | None:
    """非实测值过平台线 ⇒ 返回**风险过滤**理由（`None` = 不拦）。

    它是**策略**不是结论：`value` 不是对本候选的测量，故不写进 `line_verdicts`
    （那栏要诚实）。路由读本函数的返回值把该候选放进未推荐节——**理由与参考值
    一起渲染**，操作员看得见「为什么被拦、值是多少」，可手动发。
    """
    if provenance == SELF_CORR_MEASURED or value < projection.SELF_CORR_PLATFORM_LINE:
        return None
    src = "族内最近窗借代" if provenance == SELF_CORR_BORROWED else "曲线/混合推演"
    line = projection.SELF_CORR_PLATFORM_LINE
    return f"SELF_CORR 风险过滤（{src}值 {value:.4f} ≥ 平台线 {line}——非本候选实测，不作失败证据）"


def _combined_verdict(lines: dict[str, str]) -> str:
    """整体判读 = 最差非 unknown 线；全 unknown → unknown（无锚首测）。

    缺失线按 unknown 处理（fail-closed，codex 轮 3 P2：不完整字典不得因
    缺线而漏判）；存在 unknown 线时整体封顶 near——平台「过线」= 三线全过
    起步（memory: wq-platform-behavior-map §2），一线无锚不得宣称完整 pass
    （codex 轮 2 P1）。
    """
    statuses = [lines.get(name, "unknown") for name in _LINE_LABEL]
    ranked = [s for s in statuses if s != "unknown"]
    if not ranked:
        return "unknown"
    worst = min(ranked, key=_VERDICT_RANK.__getitem__)
    if worst == "pass" and len(ranked) < len(_LINE_LABEL):
        return "near"  # 有未知/缺失线：不宣称完整过
    return worst


# --- 族与强源 ---


# 外层算子的**代表值**（issue #52 A 切片）：退出值 / 阈值 / 条件常数都**不进键**
# （拍板一第③层），重建时原值不可知，只能用约定代表值——这是拍板 Y 的固有代价，
# 候选的假设说明必须标注「格代表一个形态族，不是实测过的那一条」。
# 取值依据（真库语料）：trade_when 退出值 184/190 是 -1（另 6 条是 0，且 G21 已
# 实测平台把两者当等价物，五个指标逐位相同）；hump 阈值 0.005/0.01 各 9 次
# （另 0.02/0.05 各 1 次），取 0.01；条件常数取 0（中性点，zscore 类条件的零点）。
TRADE_WHEN_EXIT = "-1"
HUMP_THRESHOLD = "0.01"

# 外层算子的**写回模板**（单源）：加算子时改这里，且键集必须与
# `design_space._OUTER_OPS` 一致（守护测试钉住两表同步）。用数据表而非
# `if/else` 链——`else: hump(...)` 式分派会在加第三个算子时静默生成错表达式。
_OUTER_TEMPLATES = {
    "trade_when": f"trade_when({{cond}}, {{body}}, {TRADE_WHEN_EXIT})",
    "hump": f"hump({{body}}, {HUMP_THRESHOLD})",
}


def _condition_rebuildable(cond: Condition) -> bool:
    """条件可否重建：两侧操作数的字段必须是原子/聚合原子（拼回无歧义）。

    与 `_rebuildable` 同一判据源（`is_atomic_or_aggregated`）——不另立一份
    「什么算可拼回」的标准。常数（`field is None`）恒可重建：写回用代表值 0。
    """
    for operand in (cond.left, cond.right):
        if operand.field is None:
            continue
        if not is_atomic_or_aggregated(operand.field):
            return False
    return True


def _operand_text(operand: Operand) -> str:
    """条件的操作数写回。常数按中性代表值 `0` 写（系数/常数不进键）。"""
    if operand.field is None:
        return "0"
    if operand.op is None:
        return operand.field
    return f"ts_{operand.op}({operand.field}, {operand.window})"


def _condition_text(cond: Condition) -> str:
    """条件写回：`左 比较符 右`——与解析端 normalize 后的形态一致，往返才闭环。"""
    return f"{_operand_text(cond.left)} {cond.cmp} {_operand_text(cond.right)}"


def _representative_note(
    outer_ops: tuple[tuple[str, "Condition | None"], ...],
) -> str:
    """外层算子格的**代表值声明**（拍板 Y 的诚实性要求，谱系 A/B 同点 P1）。

    系数/常数/退出值/阈值不进键（拍板一第③层），重建出的候选写回的是**形态代表**
    （退出值 −1 / hump 阈值 0.01 / 条件常数 0），**不是**实测过的那一条：
    实测 `trade_when(returns<0.5, …, 0)` 的格，写回会变成
    `trade_when(returns < 0, …, -1)`——条件常数与退出值都被替换了。

    `_rebuildable` 与 `_component_expression` 的 docstring 都承诺「候选的假设
    说明须标注，不能冒充实测过的那条」——本函数把那条承诺落地。无外层算子时
    返回空串（不添噪声）。
    """
    if not outer_ops:
        return ""
    return (
        "；**外层算子参数是形态代表**（条件系数与退出值/阈值不进键，写回用代表值）"
        "——该具体参数组合未被实测"
    )


def _rebuildable(row: AggRow) -> bool:
    """格子的表达式可否从维度重建：原子字段 + 分母为 None/原子/abs(原子)。

    复合分子（(vwap-close) 等）带运算符结构，重建有拼装歧义——如实排除
    （不猜）。composite 分母同理，仅放行 abs(单原子) 一层（六发分歧度形态）。
    vec_avg(原子) 是聚合原子（issue #32 PR3）——一层包装无拼装歧义，放行。
    字段位的一层嵌套调用（`ts_delta(x,63)`，issue #45 PR-B）同理放行——
    判定与解析器字段位文法共用同一正则（design_space.is_nested_ts_field），
    故拼回去必定读得回；但**只在无分母时**放行：`ts_rank(ts_delta(x,63)/close, W)`
    这个形态解析器并不接受，放行就会生成读不回的候选（往返破坏）。

    外层算子（issue #52 A 切片）：链本身不构成歧义（算子名 + 参数位置固定），
    但**条件里的字段**必须是原子/聚合原子——`(vwap-close)/close > 0` 这种
    带运算结构的操作数拼回去有歧义，如实排除。hump 无此问题（它只有数值阈值，
    且阈值不进键）。**系数/常数不进键**意味着写回的是该形态的**代表**而非原
    表达式（trade_when 退出值写 -1、hump 阈值写 0.01、条件常数写 0）——
    候选的假设说明里必须标注，不能冒充实测过的那条。
    """
    if row.second_field is not None and not is_atomic_field(row.second_field):
        # 双序列的第二字段（issue #52 B-2）必须是原子：复合结构拼回去有歧义。
        # 只查原子性、不重复查 op —— 依 Component 的共现契约，second_field
        # 非空即 op=corr（sibling 审计点出过这条覆盖不对称，处置是写明契约
        # 而非在各消费端加不可达的防御）。
        return False
    for _name, cond in row.outer_ops:
        # 与算子名**解耦**（sibling P2）：任何带条件的算子都要过这道闸。按名字
        # 分派（`if name != "trade_when": continue`）会在加第三个算子时**静默
        # 跳过检查**——那种格会生成读不回的候选。hump 的 cond 是 None，天然跳过。
        if cond is None:
            continue
        if not _condition_rebuildable(cond):
            return False
    if is_nested_ts_field(row.field):
        return row.denominator is None
    if not is_atomic_or_aggregated(row.field):
        return False
    d = row.denominator
    if d is None or is_atomic_field(d):
        return True
    inner = d[len("abs(") : -1] if d.startswith("abs(") and d.endswith(")") else None
    return inner is not None and is_atomic_field(inner)


def _families(
    agg: dict[tuple[Any, ...], AggRow],
) -> dict[tuple[str, str | None, int, str], list[AggRow]]:
    """(field, denominator, direction, outer) → 格列表（窗口/分组/中性化为族内变体）。

    **方向进族键**（issue #45 PR-A）：族级统计量（best sharpe / SELF_CORR 借代 /
    fitness 比）会被窗口路线当作「这个族有多强」的证据用，且锚定格的设置与方向
    原样继承进候选表达式。`-X` 若与 `X` 同族，负号格的实测强度会去抬正号族的
    估计——正是本 issue 要防的「反向信号污染正向格」，只是发生在族层。

    **外层算子同样进族键**（issue #52 A 切片）：`trade_when(cond, X, -1)` 若与裸
    `X` 同族，外层算子格的实测强度会去抬裸族的估计——同一条「真污染」换了个
    维度复发（#52 §二 A 的原话就是「剥壳了事 = 真污染」）。第四位用
    `outer_sort_key` 的字符串折值而非 `outer_ops` 元组本身：字典键只需可哈希与
    确定，折值同时被族序键复用（排序键形状单源）。
    """
    families: dict[tuple[str, str | None, int, str], list[AggRow]] = {}
    for row in agg.values():
        key = (row.field, row.denominator, row.direction, outer_sort_key(row.outer_ops))
        families.setdefault(key, []).append(row)
    return families


def _seen_fields(
    families: dict[tuple[str, str | None, int, str], list[AggRow]],
) -> set[str]:
    """账本已见字段全集（field 路线与 epsilon 共用单源——sibling S5：两处
    内联重算靠注释人肉同步，口径漂移先例 close_fields）。

    字段层面不看方向：字段只要被测过就算「已见」（开族判定的对象是字段，
    不是某一次取哪个符号）。
    """
    return {field for (field, *_) in families}


def _difference(external_fields: list[str], seen_fields: set[str]) -> list[str]:
    """外部池差集（自动算，issue 完成标准逐字）：datafields − 账本已见——
    排序后返回（field 路线与 epsilon 共用；原子过滤各自做——field 路线需
    计数非原子注记，epsilon 直接滤除）。"""
    return sorted(set(external_fields) - seen_fields)


def _unknown_verdicts() -> dict[str, str]:
    """三线全 unknown 的结构化判读（无锚构造点共用——sibling S2：字面量
    三写漂移；返回新 dict 防共享可变）。"""
    return {"sharpe": "unknown", "self_corr": "unknown", "fitness": "unknown"}


def _unknown_verdict_lines(
    sharpe_reason: str, sc_reason: str = "首测无锚"
) -> list[str]:
    """unknown 三线明细文案（语境差异参数化——sharpe 依据各构造点不同）。"""
    return [
        f"sharpe 未知（{sharpe_reason}，不编数字）→ unknown",
        f"SELF_CORR 未知（{sc_reason}）→ unknown",
        "fitness 未知 → unknown",
    ]


def _rows_by_field(agg: dict[tuple[Any, ...], AggRow]) -> dict[str, list[AggRow]]:
    """field → 格列表（一次预计算，field 路线与重叠度查表共用）。"""
    by_field: dict[str, list[AggRow]] = {}
    for row in agg.values():
        by_field.setdefault(row.field, []).append(row)
    return by_field


def _forbidden_cells(by_field: dict[str, list[AggRow]]) -> dict[str, list[AggRow]]:
    """field → 禁区格列表（重叠度提示查表，不逐候选全量扫 agg）。"""
    return {
        field: [r for r in rows if r.annotation == "forbidden"]
        for field, rows in by_field.items()
    }


def _selection_key(row: AggRow, *, desc_sharpe: bool = False) -> tuple[Any, ...]:
    """主体/正交源/锚定格选择键：八维全序（None 折空串），同分 tie 不落输入序。

    desc_sharpe=True（主体遍历）：强度降序优先；False（max 选取）：升序键
    供 max() 取最强。best_sharpe=None 的格折 -inf 自然落选（轮 3 双谱系同中
    P1：None 进比较 TypeError 崩整条命令——真实台账 sharpe 缺失格存在，
    _as_float/_best 都显式滤 None，这里不许裸奔）。
    direction 排末位（issue #45 PR-A）：方向只作为最后的确定性 tie-break，
    不让它抢在强度/字段之前——同族同设置下 `+`/`-` 两格的强弱已由 sharpe 决定。

    issue #52 起 op / window 可为 None（裸信号体 / 无窗口）：op 折空串，
    window 走 design_space.window_sort_key（折值规则单源——键的**形状**与本
    键各自维护，但缺失值怎么排是同一个不变量）。
    outer_ops 排最末（issue #52 A 切片），折值同样单源走 design_space.outer_sort_key。
    """
    sharpe = row.best_sharpe if row.best_sharpe is not None else float("-inf")
    if desc_sharpe:
        sharpe = -sharpe
    return (
        sharpe,
        row.field,
        row.denominator or "",
        row.op or "",
        window_sort_key(row.window),
        row.group or "",
        row.neutralization or "",
        row.direction,
        row.second_field or "",
        outer_sort_key(row.outer_ops),
    )


def _best(rows: list[AggRow]) -> float | None:
    """族内 best_sharpe 最大值（None 视为缺失）。"""
    values = [r.best_sharpe for r in rows if r.best_sharpe is not None]
    return max(values) if values else None


def _span_floor(rows: list[AggRow]) -> float | None:
    """外层算子格里实测 sharpe 的**最低下界**（拍板一「格补记分布」的判读面）。

    为什么必须有这条：`best_sharpe` 是「包含该格的所有实测表达式里最高的那一个」，
    而第③层（系数/阈值/退出值不进键）让**同格容纳一整族参数变体**——G20 实测
    四个阈值落同格、best 记 1.75，实际只有其中一个成立、另一个是 −0.22。拿 best
    当强源锚定 = 拿单次极端值代表整格，正是 G20 反例（拍板 Y 选了可重建，就必须
    同时挡住它）。调用方只在它**低于**原下界时采纳（保守单向：只调低不调高）。

    **只取带外层算子的格**——范围限定，不是漏取。同格多值的成因有两条，本条只
    负责其中一条：
      (a) **系数/阈值/退出值不进键**（本条引入）⇒ `k=0.5/0.8/1.0/1.3` 落同格；
      (b) `best_*` 的已知语义近似（多组件表达式的指标属整条表达式，见
          AggRow.best_sharpe 注释）——那是 issue #23 已拍板的既有口径，改它要
          动 23% 结果行的指标归属，属另一次设计，不在本切片范围。
    实测依据：真库 165 格中 28 格有跨度，若按族取 min 会波及 **57 个族**（44%），
    其中多数是 (b)——`est_eps` 族 best 2.50 被压到 0.51，而 0.51 那条是另一条
    多组件表达式的指标，不是该格的参数变体。按 (a) 限定后影响面 = 有跨度的外层
    算子格，与 G20 反例一一对应。

    **残余：外层格内部的 (b) 剔不掉**（谱系 B P2，如实登记，不谎报范围干净）。
    `sharpe_min` 与 `best_sharpe` 一样对**所有**完全解析行更新，含多组件表达式
    ——所以外层格里由多组件行贡献的 min 仍是 (b)。schema 里没有「该 min 来自
    几组件行」的信息，格层面无从剔除。可接受的理由是**保守单向**：它只会把
    下界调得更低，不会给出乐观结论。要彻底分干净，得让 `sharpe_min` 只并单
    组件行而 `best_sharpe` 不并——两者口径就此分叉，属 `best_*` 语义那次设计
    （issue #23 已拍板），不在本切片范围。
    """
    lows = [
        r.sharpe_min
        for r in rows
        if r.outer_ops
        and r.sharpe_min is not None
        and r.best_sharpe is not None
        and r.sharpe_min < r.best_sharpe
    ]
    return min(lows) if lows else None


# --- 三条候选路线 ---


def _self_corr_for_family(
    rows: list[AggRow], window: int
) -> tuple[float, str, str] | None:
    """窗口路线的 SELF_CORR 预估：(值, 依据文案, **来处**)。

    两条路径**都不是对本候选的实测**（一个是别的 alpha 的读数、一个是结构假设
    外推），故来处一并返回——判读由 `_self_corr_verdict` 按它定档（#134）。

    曲线只锚在 est_eps/close 两实测点（projection._WINDOW_POINTS）——别的族
    借它是「结构假设」而非实测外推，文案必须说清（宁可少断言不编数字）。
    """
    measured = [
        (abs(r.window - window), r.self_corr) for r in rows if r.self_corr is not None
    ]
    if measured:
        # 等距 tie 取较大值（最坏情况口径——与 AggRow.self_corr 取 max 同向；
        # 取小值会把判读翻向乐观侧，boundary 评审 P3）
        dist, value = min(measured, key=lambda t: (t[0], -t[1]))
        # 方向警示（#108 拍板 / codex 轮一 P1 收窄）：借代值是「同族最近窗那个
        # alpha **在其提交时点**」的读数。候选若提交，比对池更大、且会与该锚
        # 额外比对——同族近似下实际值**往往**更高。但这是近似不是蕴含（候选与
        # 锚的相关性并不等于锚与池的相关性），故文案用「往往…不保证」，不写
        # 成必然（本项目口径：宁可少断言不编数字）。
        return (
            value,
            (
                f"族内最近窗实测借代（差 {dist} 窗）——**非本候选实测**；参考值："
                "比对集只增不减、同族候选提交后会与该锚额外比对，"
                "实际值往往更高（不保证，以平台值为准）"
            ),
            SELF_CORR_BORROWED,
        )
    value, extrapolated = projection.window_correlation(window)
    if extrapolated:  # WINDOW_CHOICES ⊆ [63,252] 恒不触发；留护栏（集合将来扩时）
        return None
    return (
        value,
        (
            "窗口-相关曲线推演（est_eps/close 族两实测点线性；非该族为借用，结构假设）"
            "——非本候选实测"
        ),
        SELF_CORR_EXTRAPOLATED,
    )


def _fitness_ratio(rows: list[AggRow]) -> float | None:
    """族内 sharpe 过线格的实测 fitness/sharpe 比中位数；无过线格实测 → None。

    口径（codex 轮 1 P2 澄清）：只按 sharpe≥平台线筛，**不滤** fitness/SELF_CORR
    ——falsified 高 sharpe 格（如 G11：1.87 sharpe / SELF_CORR 超线）恰是
    fitness 比的保守样本，滤掉会把估计推向乐观。无过线格 → None → 线 unknown
    （诚实，不拿弱格凑数）。
    """
    ratios = [
        r.best_fitness / r.best_sharpe
        for r in rows
        if r.best_fitness is not None
        and r.best_sharpe is not None
        and r.best_sharpe >= projection.SHARPE_PLATFORM_LINE
    ]
    if not ratios:
        return None
    ratios.sort()
    mid = len(ratios) // 2
    return ratios[mid] if len(ratios) % 2 else (ratios[mid - 1] + ratios[mid]) / 2


def _overlap_note(
    field: str,
    window: int | None,
    forbidden: dict[str, list[AggRow]],
    *,
    op: str | None = None,
    denominator: str | None = None,
    group: str | None = None,
    neutralization: str | None = None,
    direction: int = 1,
    second_field: str | None = None,
    outer_ops: tuple[tuple[str, "Condition | None"], ...] = (),
) -> str:
    """与禁区格（submitted/ACTIVE，SELF_CORR=自己）的重叠提示。

    「必撞」只在同字段同窗同形态（op/分母）**且同设置（分组/中性化）**时
    宣称——设置两维用**值等值**（None==None 裸对裸自然匹配），与
    tested_windows 口径一致（codex 轮 3/5 P2 + kimi 轮 6 P2：`is None or`
    通配语义把裸形态候选误报成与带分组禁区「必撞」——轮 5 自引入，删）。
    window=None（field 开族）只查同字段任意禁区，不进 exact 分支。

    **新维度同等值比较**（三源同点 P1/P2：谱系 A、谱系 B、sibling）：second_field
    （#52 B-2）与 outer_ops（#52 A 切片）也进 exact 过滤。本切片的核心前提正是
    「外层算子进键 ⇒ 不同格 ⇒ 平台 SELF_CORR 对象不同」——不比它就会对外层候选
    误报「必撞」，让设计者以为手上这条白测。

    方向**不进匹配条件**但**进文案**（issue #45 PR-A；轮 3 deepseek P2）：
    `-X` 与 X 在设计空间里是不同格，但取反只翻转相关符号、不改其绝对值——
    **若**平台 SELF_CORR 按 |ρ| 判，取反版仍会被判与已提交雷同。按「避开更多」
    的保守方向照报，但措辞必须区分「同向必撞」与「反向可能撞」——渲染出去
    的是给设计者看的建议，不能把未验证的前提说成事实（轮 2 的处置只落了
    docstring、没进渲染文本，是同一个病的复发）。

    ⚠ 前提未验证：本仓现有证据（`state/memory/20260910-wq-platform-behavior-
    map.md`）**没有**平台用 |ρ| 的实证，上面是假设而非事实。这是 advisory
    文案不是硬过滤——真伪只影响措辞松紧，不影响任何过滤结果；要坐实得等
    一次真发撞线。
    """
    cells = forbidden.get(field)
    if not cells:
        return "无同字段禁区格"
    # issue #52 起 window 可为 None（裸信号体格），None 与 int 直接排序会
    # TypeError——折值规则走 window_sort_key 单源。注意元素仍是**原值**，
    # helper 在这里只当比较器（与另两处「折进键元组」的用法不同，同一个规则）
    windows = sorted({c.window for c in cells}, key=window_sort_key)
    if window is not None and window in windows:
        exact = [
            c
            for c in cells
            if c.window == window
            and (op is None or c.op == op)
            and (denominator is None or c.denominator == denominator)
            and c.group == group
            and c.neutralization == neutralization
            and c.second_field == second_field
            and c.outer_ops == outer_ops
        ]
        if exact:
            if any(c.direction == direction for c in exact):
                return (
                    f"同窗同形态同设置且**同向**的禁区格存在（{window} 窗已提交/"
                    "ACTIVE）——重推必撞 SELF_CORR=自己"
                )
            return (
                f"同窗同形态同设置但**相反方向**的禁区格存在（{window} 窗已提交/"
                "ACTIVE）——取反只翻转相关符号；若平台按 |ρ| 判仍会雷同"
                "（该前提未验证，需实测）"
            )
        return (
            f"同字段禁区格（{_windows_label(windows)}，含同窗异形态/异设置变体）——"
            "SELF_CORR 参照池含同源已提交版"
        )
    return f"同字段禁区格（{_windows_label(windows)}）——SELF_CORR 参照池含同源已提交版"


def _windows_label(windows: list[int | None]) -> str:
    """窗口集合的可读标签。None = 「无窗口」（issue #52 的裸信号体格）——
    直接插值会渲染成 `[None, 63]` 这种只有机器读得懂的形态。"""
    return "、".join("无窗口" if w is None else f"{w} 窗" for w in windows)


def _signed_label(
    direction: int,
    field: str,
    denominator: str | None,
    second_field: str | None = None,
    outer_ops: tuple[tuple[str, "Condition | None"], ...] = (),
) -> str:
    """格标签 `field/分母`（+ 第二字段 + 外层算子），取反格带前导负号（三处共用单源）。

    带分母时负号加括号：`0.95×-fake_neg/close` 会被读成字段名的一部分
    （轮 4 deepseek P3），`-(fake_neg/close)` 无歧义；裸字段不加（`-(x)` 是噪声）。

    第二字段（issue #52 B-2）非空时并进标签：`ts_corr(X,Y,W)` 与
    `ts_rank(X,W)` 的字段位同名，不并就会让**两条不同表达式共用一个标签**
    ——#45 PR-A 修掉「正反两版同题、人无法分辨」之后，同类漏项在新维度上
    复发（sibling 审计：真库已有满足 mixture 主体全部闸的 corr 格）。
    外层算子（issue #52 A 切片）同规并进标签——**条件也并**（含字段与比较符）：
    `trade_when(volume>adv20, X, -1)` 与 `trade_when(adv20>ts_mean(adv20,20), X, -1)`
    是两条不同表达式，只并算子名会让它们共用标签，正是同一个漏项第三次复发。
    op/window 仍不进标签：窗口由 window 路线的 title 另加 `× N 窗`。
    """
    label = f"{field}/{denominator}" if denominator else field
    if second_field:
        label = f"{label}×{second_field}"
    if outer_ops:
        parts = []
        for name, cond in outer_ops:
            parts.append(
                name
                if cond is None
                else f"{name}:{_operand_text(cond.left)}{cond.cmp}{_operand_text(cond.right)}"
            )
        label = f"{label}[{'|'.join(parts)}]"
    if direction >= 0:
        return label
    return f"-({label})" if "/" in label else f"-{label}"


def _component_expression(
    field: str,
    denominator: str | None,
    op: str | None,
    window: int | None,
    group: str | None,
    *,
    direction: int = 1,
    second_field: str | None = None,
    outer_ops: tuple[tuple[str, "Condition | None"], ...] = (),
) -> str:
    """单组件表达式构造（三路线共用单源）。

    group=None → 裸 ts 形态，不伪造分组；group=market → `rank(…)`（issue #52
    拍板二：market 是分组维的一个取值，写回时用简写而非 `group_rank(…, market)`
    ——解析端认简写，往返才闭环）。op=None → 无时序算子的裸信号体
    （`rank(-returns)` 形态；此时 window 必为 None，两者在解析端同生同灭）。

    direction<0 → 前导负号（issue #45 PR-A 建维、#52 扩到信号体）：与解析端
    _parse_signal 的读法闭环——写出来的 `-group_rank(ts_rank(x/close, 63),
    industry)` / `-rank(ts_corr(close, volume, 5))` 都能被本仓解析器读回同一个
    (…, direction=-1) 格。

    外层算子（issue #52 A 切片）逐层包在**负号之内**（`-trade_when(…)` 与
    `trade_when(…, -X, …)` 同格，负号写最外最省歧义）。**写回的是该形态的
    代表，不是原表达式**——系数/常数/退出值/阈值都不进键（拍板一第③层），
    原值不可知，故用约定代表值（退出值 -1、hump 阈值 0.01、条件常数 0）。
    这个取舍是拍板 Y 的固有代价：格代表一个形态族，候选的假设说明须标注。
    """
    denom = f"/{denominator}" if denominator else ""
    if second_field is not None:
        # 双序列（issue #52 B-2）：第一字段带分母、第二字段是配对项不带——
        # 与解析端 _parse_signal 的拆法一致，往返才成立
        inner = f"ts_{op}({field}{denom}, {second_field}, {window})"
    elif op is None:
        # 无算子无窗口：信号体就是字段本身。window 必为 None——Component 的
        # 共现契约（op is None ⟺ window is None），此处不另查。
        inner = f"{field}{denom}"
    else:
        inner = f"ts_{op}({field}{denom}, {window})"
    if group == MARKET_GROUP:
        body = f"rank({inner})"
    elif group:
        body = f"group_rank({inner}, {group})"
    else:
        body = inner
    for name, cond in reversed(outer_ops):
        # 模板查表而非 `if/else` 链（sibling P2）：`else: hump(...)` 式分派会在
        # 加第三个算子时**静默生成错表达式**。查表未命中即 KeyError——loud fail。
        template = _OUTER_TEMPLATES[name]
        body = template.format(
            cond=_condition_text(cond) if cond is not None else "", body=body
        )
    return f"-{body}" if direction < 0 else body


def expand_known_forms(known: set[str]) -> set[str]:
    """已知表达式集合 → 并入各自的**规范形**（issue #52 评审 P1）。

    幂等去重按**文本**判定，而本仓存在语义等价、文本不同的写法：
    `group_rank(X, market)` 与 `rank(X)`（#52 拍板二：同格）；
    `ts_rank(-X, W)` 与 `-ts_rank(X, W)`（拍板④：同格）。登记侧若只存用户
    手写的原文，建议器重建出的规范形会被判成「新表达式」→ 重发等价候选 →
    撞 close_duplicate_alpha 白烧预算（issue #8 实证）。

    **只处理单组件、且无显式权重**（`weight == 1.0`）的表达式。这是**实现
    取舍，不是正确性约束**（评审 B 复核时纠正过初版给的理由）：多组件的规范形
    要复刻 `_weighted_term` 那套权重与连接符写法（取反格的 `-` 顶掉 `+`），
    搬一遍等于把同一组约定复制成第二份、各自演进即静默分叉。收益（覆盖
    「混合式的另一种写法」这一小类漏判）不值这份重复。`0.5*X` 这类带权重的
    单组件同理：去权重是**另一条**表达式，不是它的规范形。

    解析不了的如实跳过（判不了的不猜）。
    """
    out = set(known)
    for expression in known:
        parsed = parse_expression(expression)
        if parsed.unparsed or len(parsed.components) != 1:
            continue
        comp = parsed.components[0]
        if comp.weight != 1.0:
            continue
        out.add(
            normalize_expression(
                _component_expression(
                    comp.field,
                    comp.denominator,
                    comp.op,
                    comp.window,
                    comp.group,
                    direction=comp.direction,
                    second_field=comp.second_field,
                    outer_ops=comp.outer_ops,
                )
            )
        )
    return out


def _window_candidates(
    families: dict[tuple[str, str | None, int, str], list[AggRow]],
    forbidden: dict[str, list[AggRow]],
    notes: list[str],
) -> list[Suggestion]:
    """路线 window：锚定格 × 未测窗口（只动窗口一维，归因干净——G11 纪律）。

    锚定格 = 族内最强可重建 rank 格（设置从它原样继承，不做众数拼接——
    codex 轮 2 P1：众数组合可能从未共同实测）。族内非 rank-op 格不进任何
    口径（codex 轮 1 P1）；「已测」按锚定格的 (group, neutralization) 判定
    ——同窗异设置实测不屏蔽锚定设置的候选（G11：252 窗 industry 禁区锚定
    63 窗，subindustry 版不算 industry 已测）。sharpe/sc/fitness 锚族级取
    （窗口现象是族级的），禁区格参与（证明族强，G11 先例）。

    方向（issue #45 PR-A）：族键含方向 → 族内格同号，锚定格的方向即族方向，
    原样继承进候选表达式（只动窗口一维，不悄悄翻符号）。
    """
    candidates: list[Suggestion] = []
    for (field, denom, direction, _outer), rows in sorted(
        families.items(),
        key=lambda kv: (kv[0][0], kv[0][1] or "", -kv[0][2], kv[0][3]),
    ):
        if denom != STRONG_DENOMINATOR:
            continue
        # 前提（`_self_corr_for_family` 的 `abs(r.window - window)` 依赖它）：
        # `r.op == STRONG_OP` 蕴含窗口必在——解析端 ts_* 形态的 window 是必填
        # （见 design_space._signal_tuple），op=None 的裸信号体格因此天然出局。
        # 这里**不**另加 `r.window is not None`：那是不可达的防御，而不可达的
        # 代码没有测试能证明它有用（#52 反证核验实测：删掉那层，全部测试仍绿）。
        route_rows = [r for r in rows if _rebuildable(r) and r.op == STRONG_OP]
        if not route_rows:
            continue
        family_best = _best(route_rows)
        if family_best is None or family_best < projection.SHARPE_PLATFORM_LINE:
            continue  # 非强源族（rank 形态格内无一格过平台线）
        anchor = max(route_rows, key=_selection_key)  # 锚定格：设置原样继承
        tested_windows = {
            r.window
            for r in route_rows
            if r.group == anchor.group and r.neutralization == anchor.neutralization
        }
        group, neutralization = anchor.group, anchor.neutralization
        # 带方向的族名（issue #45 PR-A）：正反两族并存时标题/假设/信息增益都要
        # 能分辨，否则同一段文案会指向两个不同的族
        family_label = _signed_label(
            direction, field, denom, outer_ops=anchor.outer_ops
        )
        ratio = _fitness_ratio(route_rows)  # 窗口不变量，循环外一次
        for window in WINDOW_CHOICES:
            if window in tested_windows:
                continue
            expression = _component_expression(
                field,
                denom,
                STRONG_OP,
                window,
                group,
                direction=direction,
                outer_ops=anchor.outer_ops,
            )
            lo = family_best * WINDOW_DISCOUNT[0]
            hi = family_best * WINDOW_DISCOUNT[1]
            # 分布补偿（拍板一「格补记分布」）：族内实测到过更低的 sharpe ⇒
            # 下界不得超过它。best 被单次极端值代表时（G20 四阈值同格），这条
            # 把预估从「锚在 1.75」拉回现实，判读随之降级（否则拍板 Y 的
            # 可重建会把 G20 反例原样搬进候选生成）。
            span_floor = _span_floor(route_rows)
            span_note = ""
            if span_floor is not None and span_floor < lo:
                lo = span_floor
                span_note = (
                    f"；**同族实测最低 {span_floor:.2f}**——格内跨度大"
                    "（系数/阈值不进键，best 可能被单次极端值代表整格），下界已按它压回"
                )
            sc = _self_corr_for_family(route_rows, window)
            # 判读按**来处**诚实定档（#134，非实测一律 unknown）；保守不推荐另走
            # 风险过滤（轮 3 拆开）。展示仍是 (值, 文案)。
            sc_est = (sc[0], sc[1]) if sc else None
            sc_risk = _self_corr_risk(sc[0], sc[2]) if sc else None
            line_verdicts = {
                "sharpe": _line_status(lo, hi, projection.SHARPE_PLATFORM_LINE),
                "self_corr": _self_corr_verdict(sc[0], sc[2]) if sc else "unknown",
                "fitness": (
                    _line_status(
                        lo * ratio, hi * ratio, projection.FITNESS_PLATFORM_LINE
                    )
                    if ratio is not None
                    else "unknown"
                ),
            }
            candidates.append(
                Suggestion(
                    kind="window",
                    # 方向进标题与族名（issue #45 PR-A）：rejected 节与幂等排除注记
                    # 只显示标题不显示表达式，同族正反两版会逐字同题、无法分辨
                    title=f"{family_label} × {window} 窗（未测）",
                    expression=expression,
                    group=group,
                    neutralization=neutralization,
                    hypothesis=(
                        f"强源 {family_label} 换窗口差异化（只动窗口一维，归因干净）——"
                        f"族 best sharpe {family_best:.2f} 保底，窗口差异买入正交性"
                        f"{span_note}"
                        f"{_representative_note(anchor.outer_ops)}"
                    ),
                    sharpe_est=(lo, hi),
                    self_corr_est=sc_est,
                    risk_flags=(sc_risk,) if sc_risk else (),
                    fitness_est=(
                        f"≈[{lo * ratio:.2f}, {hi * ratio:.2f}]（族内实测比中位数 {ratio:.2f}）"
                        if ratio is not None
                        else "未知（族内无成对实测）"
                    ),
                    line_verdicts=line_verdicts,
                    verdict_lines=[
                        (
                            f"sharpe ≈[{lo:.2f}, {hi:.2f}]（rank 形态族 best {family_best:.2f} × "
                            f"窗口折扣 {WINDOW_DISCOUNT}——折扣锚：est_eps/close 族 G11 实测 "
                            f"1.87/2.50≈0.75；非该族为借用{span_note}）→ {line_verdicts['sharpe']}"
                        ),
                        f"SELF_CORR ≈{sc[0]:.4f}（{sc[1]}）→ {line_verdicts['self_corr']}"
                        if sc
                        else "SELF_CORR 未知（无锚）→ unknown",
                        (
                            f"fitness {'估算见上（sharpe 区间 × 族内过线格实测比）' if ratio is not None else '未知'}"
                            f" → {line_verdicts['fitness']}"
                        ),
                    ],
                    # 兑现条件与实证（canonical；模块 docstring 只留指针）：
                    # SELF_CORR 平台**只在提交后才有值**——2026-09-19 实测 8 个 alpha：
                    # 4 个未提交（UNSUBMITTED/IS，含用户打开过详情页的）全 PENDING，
                    # 4 个已提交（ACTIVE/OS）全有值。「打开详情页触发懒计算」的旧假定
                    # 由此推翻（#108/#127）。两个方向都别写死：这是 4/4 样本不是平台
                    # 文档保证（codex 轮一 P1），且提交后仍可能延迟出值——**平台侧**等待
                    # 时长无上界，**客户端**单次轮询有超时（fetch_check 默认 300s 即抛
                    # CheckNotReadyError；两者别混，codex 轮二 P2）。
                    # ⚠️ 文案里的「提交」= 平台 Submit Alpha——不是本仓的 simulation POST
                    # （codex 轮二 P1：两者在本仓同名，维护者容易按 POST 路径核对体感）。
                    info_gain=(
                        f"{family_label} {window} 窗候选过线并提交后，其 SELF_CORR "
                        "实测值进窗口-相关曲线（曲线当前只有两点，每点都贵）；"
                        "⚠️ SELF_CORR 平台只在提交后才有值（实测样本：未提交全为 "
                        "PENDING）——不过线提交不了就拿不到，提交后也可能延迟出值，"
                        "该增益不保证兑现，不得读成低相关"
                    ),
                    overlap_note=_overlap_note(
                        field,
                        window,
                        forbidden,
                        op=STRONG_OP,
                        denominator=denom,
                        group=group,
                        neutralization=neutralization,
                        direction=direction,
                        outer_ops=anchor.outer_ops,
                    ),
                )
            )
    if not candidates:
        notes.append(
            "window 路线无候选：强源族（close 分母原子格、族 best≥平台线）的窗口已测尽"
        )
    return candidates


def _mixture_candidate(
    agg: dict[tuple[Any, ...], AggRow],
    notes: list[str],
) -> list[Suggestion]:
    """路线 mixture：最强可稀释源 + 正交源 + 反解压线配比（G13 模式固化）。

    主体按强度降序遍历，取第一个配比可反解且有合格正交源的——最强格
    ρ_ac 过高稀释不动时降级次强（真实账本实测：最强格 0.916 报废整条路线，
    而 0.7512 的 G11 格正是六发混合主体——强度优先但须可稀释，六发选型逻辑）。
    主体须有 SELF_CORR 实测（mix_correlation 的 ρ_ac 不猜）；正交性与主体
    「经济维度不同」无字段元数据可判——假设草案显式写复核要求，留给人。
    """
    pool = [r for r in agg.values() if r.annotation != "forbidden" and _rebuildable(r)]
    # 主体强度下限 = 平台线（kimi 轮 2 P3：弱主体 + 强正交源可凑出 near 进 top，
    # 偏离六发「主体恒强源」选型——G13 主体 G11 sharpe 1.62 过线）
    mains = [
        r
        for r in pool
        if r.best_sharpe is not None
        and r.best_sharpe >= projection.SHARPE_PLATFORM_LINE
        and r.self_corr is not None
    ]
    if not mains:
        notes.append(
            "mixture 路线无候选：无非禁区强格（best_sharpe≥平台线）同时具备 SELF_CORR 实测（ρ_ac 不猜）"
        )
        return []
    # 预扫描全部候选主体建完整不可稀释集（轮 5 双谱系同中 P1：单趟边扫边累积
    # 只拦住比当选主体强的淘汰格——从未被试作主体的高 ρ_ac 格会回头当正交源，
    # 高 ρ_ac 格与参照池高相关恰是最差正交选择；排除集与谁当选解耦）
    undilutable = [
        r
        for r in mains
        if all(
            projection.mix_correlation(w, r.self_corr)
            >= projection.SELF_CORR_PLATFORM_LINE
            for w in WEIGHT_SCAN
        )
    ]
    dilutable = [r for r in mains if r not in undilutable]
    chosen: tuple[AggRow, AggRow, float, float] | None = None
    # 排序键八维全序（None 折空串）：同分 tie 时输入序（SQL 无 ORDER BY）跨构建
    # 可漂移 → 主体选择漂移（codex P2 / kimi P2：初版漏 denominator/op 两维）
    for main in sorted(dilutable, key=lambda r: _selection_key(r, desc_sharpe=True)):
        # 压线配比反解：降序扫描，取推演过线的最大主体权重（sharpe 保得最多）
        # （dilutable 经预扫描必有可行 w——循环内必命中）
        weight: float | None = None
        projected: float | None = None
        for w in WEIGHT_SCAN:
            value = projection.mix_correlation(w, main.self_corr)
            if value < projection.SELF_CORR_PLATFORM_LINE:
                weight, projected = w, value
                break
        orth_pool = [
            r
            for r in pool
            if r.field != main.field
            # 同向才混（issue #45 PR-A 评审 P1）：推演模型是**符号盲**的——
            # ρ_ab/ρ_bc 是先验常量、ρ_ac 取实测最大值（不带符号），公式里
            # 没有任何一项能表达组件的正负。跨方向混合会得到一个无法解释的
            # 推演值（`-A+B` 与 `-A-B` 会算出同一个数）。要跨方向混，先把
            # 符号进模型——那是另一次设计。本限制与 PR-A「方向不共享统计量」
            # 是同一条原则（格/族/锚定格已各自分家，这里是最后一处）。
            and r.direction == main.direction
            and r not in undilutable
            and r.best_sharpe is not None
            and r.best_sharpe >= ORTH_SOURCE_MIN_SHARPE
            # 正交源定义即低相关：实测 SELF_CORR≥线的格与参照池撞线，不能
            # 当正交源（kimi 轮 5：覆盖进不了 mains 的高 ρ_ac 格——sharpe
            # 在 [1.0,1.25) 的高相关格同样是最差正交选择；无实测的格留假设
            # 草案的复核兜底）
            and (
                r.self_corr is None or r.self_corr < projection.SELF_CORR_PLATFORM_LINE
            )
        ]
        if not orth_pool:
            continue  # 该主体无合格正交源——试下一个主体（可能有）
        orth = max(orth_pool, key=_selection_key)
        chosen = (main, orth, weight, projected)
        break
    if chosen is None:
        if not dilutable:
            notes.append(
                f"mixture 路线无候选：{len(mains)} 个候选主体配比扫描 "
                f"{WEIGHT_SCAN[0]}–{WEIGHT_SCAN[-1]} 全部推演超线"
                f"（ρ_ac 最高 {max(r.self_corr for r in mains):.4f}——全部稀释不动）"
            )
        else:
            # 两因并说（kimi 轮 4 P3），零计数省略后半句（kimi 轮 5 P3）
            note = (
                f"mixture 路线无候选：{len(dilutable)} 个可稀释主体"
                f"无合格正交源（字段互异、best_sharpe≥{ORTH_SOURCE_MIN_SHARPE}、"
                f"非淘汰格）"
            )
            if undilutable:
                note += f"；另 {len(undilutable)} 个主体配比扫描全部超线（稀释不动）"
            notes.append(note)
        return []
    main, orth, weight, projected = chosen
    w_orth = round(1.0 - weight, 2)

    # 加权项：求和式里符号归**连接符**（首项用空串、后续项用 `+`），取反格用
    # `-` 顶掉它——`_component_expression` 是独立形态（符号归前缀），两者形状
    # 不同，故各有一个构造点；但「负号写在权重哪一侧」这条约定单源在这里。
    #
    # 两项要求（issue #45 PR-A 评审）：
    # ① 负号提到权重之前（`-0.7*A`，不是 `0.7*-A`）——后者本仓读不回；
    # ② 连接符吃掉符号（`-0.7*A-0.3*B`，不是 `-0.7*A+-0.3*B`）——后者本仓读得回，
    #    但是非规范写法，贴进 WQ 的 Fast Expression 是否接受**本仓无证据可判**
    #    （vault/memory/resources 均无文法依据），不拿无依据的形态去赌。
    def _weighted_term(component: AggRow, w: float, connector: str) -> str:
        sign = "-" if component.direction < 0 else connector
        body = _component_expression(
            component.field,
            component.denominator,
            component.op,
            component.window,
            component.group,
            second_field=component.second_field,
            outer_ops=component.outer_ops,
        )
        return f"{sign}{w}*{body}"

    expression = _weighted_term(main, weight, "") + _weighted_term(orth, w_orth, "+")
    # 下界 = 线性加权（含正交项——hypothesis-006 推演表口径：0.7×1.62+0.3×1.15≈1.48
    # vs 表值 ≈1.4；漏乘正交项会低估到 1.13，codex 轮 1 P1）；上界 = 混合可反升
    # 分布补偿（拍板一「格补记分布」，与 window 路线同规）：组件若在同格内实测到过
    # 更低的 sharpe（系数/阈值不进键 ⇒ best 可能被单次极端值代表），下界的组件项
    # 用**实测下界**而非 best。上界不动——它是乐观侧，调它就成了双向注水。
    #
    # **范围闸必须与 `_span_floor` 一致**（三源同点 P1/P2：谱系 A、谱系 B、sibling）：
    # 只对**有外层算子**的格启用。少了这道门，无外层标的多组件格（成因 (b)，
    # #23 已拍板属另一次设计）会被一并压低——实测裸格 best 2.5 / min 0.51 会把
    # 混合下界从 2.44 压到 0.45，正是 board 上量过、已决定不要的过头补偿。
    main_lo = (
        main.sharpe_min
        if main.outer_ops and main.sharpe_min is not None
        else main.best_sharpe
    )
    orth_lo = (
        orth.sharpe_min
        if orth.outer_ops and orth.sharpe_min is not None
        else orth.best_sharpe
    )
    lo = weight * main_lo + w_orth * orth_lo
    hi = MIX_SHARPE_UPPER_FACTOR * max(main.best_sharpe, orth.best_sharpe)
    # 方向进标题与假设（issue #45 PR-A）：pool 里 now 有取反格，不加符号的话
    # 同字段对的正反两个候选逐字相同、人无法分辨
    main_desc = _signed_label(
        main.direction,
        main.field,
        main.denominator,
        main.second_field,
        outer_ops=main.outer_ops,
    )
    orth_desc = _signed_label(
        orth.direction,
        orth.field,
        orth.denominator,
        orth.second_field,
        outer_ops=orth.outer_ops,
    )
    line_verdicts = {
        "sharpe": _line_status(lo, hi, projection.SHARPE_PLATFORM_LINE),
        # `projected` 是 mix_correlation 公式推演，不是本候选的实测（#134）
        "self_corr": _self_corr_verdict(projected, SELF_CORR_EXTRAPOLATED),
        "fitness": "unknown",  # 混合无成对实测，不编数字
    }
    mix_risk = _self_corr_risk(projected, SELF_CORR_EXTRAPOLATED)
    return [
        Suggestion(
            kind="mixture",
            title=f"{weight:.2f}×{main_desc} + {w_orth:.2f}×{orth_desc}（混合稀释）",
            expression=expression,
            group=main.group,
            neutralization=main.neutralization,
            hypothesis=(
                f"主体（{main_desc}，best sharpe {main.best_sharpe:.2f}、SELF_CORR 实测 "
                f"{main.self_corr:.4f}）+ 正交源（{orth_desc}，best sharpe {orth.best_sharpe:.2f}）"
                f"按 {weight:.2f}+{w_orth:.2f} 压线混合——组件相关假设 ρAB="
                f"{projection.RHO_AB_DEFAULT}/ρBC={projection.RHO_BC_DEFAULT}（hypothesis-006 先验）。"
                "⚠ 正交性与主体经济维度是否不同无字段元数据可判，设计者须复核"
                "（G13c 教训：同族组件稀释效率低）"
                # 代表值声明必须接在**句尾**（第二轮复核 P2-②）：插进 `ρAB=` 与
                # 数值之间会把那半句拦腰截断（实测输出
                # `…ρAB=；**外层算子参数是形态代表**（…）未被实测0.3/ρBC=…`）。
                # 与 window 路线同规——统一在末尾追加。
                f"{_representative_note(main.outer_ops + orth.outer_ops)}"
            ),
            sharpe_est=(lo, hi),
            self_corr_est=(
                projected,
                (
                    f"mix_correlation({weight:.2f}, ρ_ac={main.self_corr:.4f}) 推演"
                    "——非本候选实测"
                ),
            ),
            risk_flags=(mix_risk,) if mix_risk else (),
            fitness_est="未知（混合无成对实测）",
            line_verdicts=line_verdicts,
            verdict_lines=[
                (
                    f"sharpe ≈[{lo:.2f}, {hi:.2f}]（下界线性加权 / 上界 "
                    f"{MIX_SHARPE_UPPER_FACTOR}×组件max——G13 实测 1.87 为组件 max 1.62 的 "
                    f"1.155，混合可反升）→ {line_verdicts['sharpe']}"
                ),
                f"SELF_CORR ≈{projected:.4f}（混合稀释推演，回测误差 0.0244）→ {line_verdicts['self_corr']}",
                "fitness 未知（混合无成对实测；G13 实测比 1.41/1.87≈0.76 供参照）→ unknown",
            ],
            info_gain=(
                "验证组件相关假设：提交且 SELF_CORR 出值后过线 → ρAB/ρBC 先验可信"
                "（可复用配比反解）；"
                "SELF_CORR 超线 → 假设错，正交权重升 0.05 步长重试（hypothesis-006 失败预案）；"
                "⚠️ SELF_CORR 平台只在提交后才有值（未提交全为 PENDING，实测样本）"
                "——不过线提交不了就拿不到，该支不兑现、不得读成低相关"
            ),
            overlap_note="主体/正交源均非禁区格；与已提交参照池的相关由推演覆盖",
        )
    ]


def _field_legs(
    field: str,
    *,
    group: str | None,
    neutralization: str | None,
    title_label: str,
    hypothesis_with: str,
    info_gain: str,
    verdict_reason: str,
    fitness_est: str,
    forbidden: dict[str, list[AggRow]],
    descs: dict[str, str],
    ds_names: dict[str, str | None],
    stats: "dict[str, _FieldStatsSnapshot]",
    origin: str = ORIGIN_LEDGER,
) -> list[Suggestion]:
    """同一字段的**两条腿**（issue #57 缺口三）——三个产出点共用单源。

    已证强形态是 `X/close`（分母做水平相对化）。**只发有分母腿**时，任何
    「分母有没有用」的因果问题都产不出对照——#43 的 G17/G18 两发预算白烧的
    直接原因（无基准，只能得出「试纸失效」）。故成对产出：

    - **无分母在前**（`LEG_NO_DENOMINATOR` 排在 `LEG_WITH_DENOMINATOR` 前）：
      只批一发时先买「该字段**本身**有无信号」那一位（memory
      `single-variable-control`），有信号再花第二发买分母的增量。
    - 两条腿**除分母外全同**（同窗 63 / 同组 / 同 neut / 同 anchor）——真·单变量对照。
    - 排序相邻由 `field_pair_key`（同一字段两腿共享）+ `field_leg` 两个排序键项保证
      （见 `suggest()` 末尾；**不能靠 title 字典序**：`X（…）` 与 `X/close（…）`
      的公共前缀之后是 `（`(U+FF08) vs `/`(0x2F)，`/` 更小 ⇒ 有分母腿恒排前）。

    **副产品如实**：候选池翻倍（`notes` 里注明），去重走既有的 `known_expressions` 闸
    （无分母腿常撞已登记候选，那是**对的**——同一格不该重发）。
    """
    legs: list[Suggestion] = []
    for leg, denominator in (
        (LEG_NO_DENOMINATOR, None),
        (LEG_WITH_DENOMINATOR, STRONG_DENOMINATOR),
    ):
        if leg == LEG_NO_DENOMINATOR:
            title = f"{field}（无分母对照腿·{title_label}，{FIRST_TEST_WINDOW} 窗）"
            hypothesis = (
                f"对照腿：只问字段 {field} **本身**有无信号（不挂 close 分母）——"
                "与同字段的有分母腿构成单变量对照，先发这条买「字段有无信号」那一位"
            )
        else:
            title = (
                f"{field}/{STRONG_DENOMINATOR}（{title_label}，{FIRST_TEST_WINDOW} 窗）"
            )
            hypothesis = hypothesis_with
        legs.append(
            Suggestion(
                kind="field",
                title=title,
                expression=_component_expression(
                    field, denominator, STRONG_OP, FIRST_TEST_WINDOW, group
                ),
                group=group,
                neutralization=neutralization,
                hypothesis=hypothesis,
                sharpe_est=None,
                self_corr_est=None,
                fitness_est=fitness_est,
                line_verdicts=_unknown_verdicts(),
                verdict_lines=_unknown_verdict_lines(verdict_reason),
                info_gain=info_gain,
                overlap_note=_overlap_note(field, None, forbidden),
                origin=origin,
                field_pair_key=field,
                field_leg=leg,
                # 剥包装再查（缓存键是平台裸字段名）——两条腿同源，同一份原文
                field_description=descs.get(raw_field_of(field)),
                field_dataset_name=ds_names.get(raw_field_of(field)),
                # 元数据三元组同走裸字段名查表；查不到（未注入/不在缓存）即 None
                # ⇒ 渲染层整段省掉（None 两种语义见 `suggest()` docstring）
                field_stats=stats.get(raw_field_of(field)),
            )
        )
    return legs


def _field_candidates(
    by_field: dict[str, list[AggRow]],
    families: dict[tuple[str, str | None, int, str], list[AggRow]],
    forbidden: dict[str, list[AggRow]],
    notes: list[str],
    *,
    external_fields: list[str] | None = None,
    external_vector_fields: list[str] | None = None,
    field_descriptions: dict[str, str] | None = None,
    field_dataset_names: dict[str, str | None] | None = None,
    # 实参来自 suggest() 的快照（_FieldStatsSnapshot）；注解写注入契约的
    # 结构形态即可，duck 校验已在入口做过
    field_stats: "dict[str, FieldStats] | None" = None,
) -> list[Suggestion]:
    """路线 field：已证强形态 × 未测字段（开族首测）。

    账本内：已见但未以 close 分母 rank 形态测过的原子字段（设置从该字段
    最强实测格继承）。账本外（issue #32 PR1）：datafields MATRIX 全量 −
    账本已用（差集自动算），判读同样 unknown 不编数字；设置无 anchor 可
    继承——固定标准组（拍板①：首测考字段不考 settings，控制变量）。
    VECTOR（issue #32 PR3）：以 vec_avg(字段) 聚合原子入场（MATRIX 运算
    前须先聚合到截面），首个先验 anl4_buy（analyst4 评级维度）——同池
    同规则无排序特权，title 标注「VECTOR 聚合」。
    无 close 族实测 = 无 sharpe/fitness 锚——预估如实「未知」，判读 unknown；
    该路线的价值是信息增益（开/封族），排序自然殿后（六发 G1 先例）。
    """
    seen_fields = _seen_fields(families)
    # 「已开族」只由可重建 rank 格判定（codex 轮 2 P1：字段仅测过 close+zscore
    # 时未真正开过强形态族——field 路线须仍能推荐它）
    # 方向不进「已开族」判定（issue #45 PR-A）：字段只要以 close 分母 rank 形态
    # 测过（无论哪个符号），就不算「未开族」——本路线问的是「这个字段有没有
    # 承载过强形态」，不是「用哪个符号测过」。
    # **后果显式承认**（deepseek 评审 P3）：字段只有负向 close 族格时，本路线
    # 不再开它，而正向族无格 → 正向不产候选。这是对的——正向没有任何实测证据，
    # 不凭「同字段的负向结果」去推正向；负向那半由 window 路线按自己的族产出。
    close_fields = {
        field
        for (field, d, _dir, outer), rows in families.items()
        # `not outer`（谱系 A P1）：本路线生成的是**裸**候选（不带外层算子），
        # 故「这个字段的 close 强族已开过」只该由**裸族**证明。不滤外层算子时，
        # 一个 `trade_when(c, group_rank(ts_rank(x/close,63),industry), -1)` 格
        # 会把 `x` 判成「已开过 close/rank 强族」，裸的 `x/close` 永远开不了族
        # ——而两者按 `_dim_key` 明确是不同格。
        if d == STRONG_DENOMINATOR
        and not outer
        and any(r.op == STRONG_OP and _rebuildable(r) for r in rows)
    }
    # 旁注投影（issue #57 PR2）：三处产出点**共用同一份取值**——账本内、外部 MATRIX、
    # 外部 VECTOR 各产一次候选，**逐点赋值否则必有一种 pool 静默漏标注**。
    # 查不到即 None（账本内字段常不在缓存里）⇒ 渲染层如实写「无描述可查」。
    #
    # ⚠️ **三处一律走 `raw_field_of(field)`**：缓存键是平台**裸**字段名，而候选字段
    # 可能是聚合包装形 `vec_avg(x)`——VECTOR 池产出的恒是包装形，**账本内也会**（存过
    # `vec_avg(x)` 实测行、又未开 close+rank 族时走本函数第一段）。用包装名查必然 miss，
    # 且 miss 的表现是「无描述可查」这种**看起来完全正常**的输出（不报错、不空转）。
    # 三处写成同一行是**故意的**：第一版只有 VECTOR 那处剥了包装，另外两处没有——
    # 评审据此报 P1，且我自己的注释还只警告了 VECTOR（声称「共用同一份取值」而实际不是）。
    descs = field_descriptions or {}
    ds_names = field_dataset_names or {}
    # 元数据三元组（issue #92）与 descs/ds_names 同一份纪律：三处产出点共用
    # 同一取值，查不到（未注入/字段不在缓存）即 None ⇒ 渲染层整段不出现。
    stats = field_stats or {}
    candidates: list[Suggestion] = []
    for field in sorted(seen_fields - close_fields):
        rows = by_field[field]
        # 新表达式分母恒为 close——可重建性只取决于字段单元合法性（原子或
        # 聚合原子；kimi P3：旧格分母复合不挡新格；pr-ready：原 is_atomic_field
        # 把账本 vec_avg(x) 行挡在此处，外部双查又挡另一头——两头 unreachable）
        if not is_atomic_or_aggregated(field):
            continue
        # 设置从该字段最强实测格继承（codex 轮 3 P1：group/neut 各自取众数
        # 可拼出从未共同实测的组合——与 window 路线轮 2 修法同根）
        anchor = max(rows, key=_selection_key)
        group, neutralization = anchor.group, anchor.neutralization
        # 方向不继承（issue #45 PR-A）：本路线的假设是「**已证强的形态**迁移到
        # 新字段」——强形态的定义是 close 分母 yield 的水平相对化（正向）。
        # 从别的字段继承一个负号不是证据支持的推断；设置（group/neut）照旧继承。
        candidates += _field_legs(
            field,
            group=group,
            neutralization=neutralization,
            title_label="开族首测",
            hypothesis_with=(
                f"已证强形态（close 分母 yield 水平相对化）迁移到新字段 {field}"
                "——首测无锚，预算买的是「该字段族是否承载同源信号」"
            ),
            info_gain=(
                f"开/封 {field} 族：过线 → 强形态再添一源（设计空间扩容）；"
                "不过线 → 封族（同质量分母家族先例，负证据进账本）"
            ),
            verdict_reason="字段无 close 族实测",
            fitness_est="未知（新族首测无锚）",
            forbidden=forbidden,
            descs=descs,
            ds_names=ds_names,
            stats=stats,
        )
    n_external = 0
    if external_fields is not None:
        # 差集自动算（issue 完成标准逐字）：datafields 全量 − 账本已用——
        # 已用含仅见过非 close 形态的字段（seen_fields 全集，非仅 close_fields）。
        # is not None 而非真值判定：[] =「外部池启用但差集为空」（tri-state
        # 不塌成 bi-state，boundary 审计 P3-1）
        difference = _difference(external_fields, seen_fields)
        n_non_atomic = sum(1 for f in difference if not is_atomic_field(f))
        for field in difference:
            if not is_atomic_field(field):
                continue
            n_external += 1
            candidates += _field_legs(
                field,
                group=EXTERNAL_DEFAULT_GROUP,
                neutralization=EXTERNAL_DEFAULT_NEUTRALIZATION,
                title_label=f"{EXTERNAL_TAG}·开族首测",
                hypothesis_with=(
                    f"{EXTERNAL_TAG}字段 {field} 首测已证强形态（close 分母 yield "
                    "水平相对化）——无任何本系统实测史，预算买的是「全新字段族"
                    "是否承载同源信号」"
                ),
                info_gain=(
                    f"开/封 {field} 族：过线 → 设计空间从账本内扩到该字段所属"
                    "数据集；不过线 → 封该字段（负证据进账本，同类数据集降权依据）"
                ),
                verdict_reason="账本外字段无实测史",
                fitness_est=f"未知（{EXTERNAL_TAG}，首测无锚）",
                forbidden=forbidden,
                descs=descs,
                ds_names=ds_names,
                stats=stats,
                origin=ORIGIN_EXTERNAL,
            )
        # 注记三分支如实（sibling P1 / boundary P3-2：n_external==0 不等于
        # 差集为空——差集非空但全非原子时「均在视野内」是假话）
        if n_external:
            note = (
                f"field 路线{EXTERNAL_TAG} {n_external} 个字段已并入开族池"
                "（判读全 unknown 不编数字；同判读下排序后置于账本内有据候选）"
            )
            if n_non_atomic:
                note += f"；另有 {n_non_atomic} 个非原子结构未入场（带运算符的复合结构，聚合语法不覆盖）"
            notes.append(note)
        elif n_non_atomic:
            notes.append(
                f"field 路线差集 {len(difference)} 个字段全为非原子结构，未入场"
                "（带运算符的复合结构，聚合语法不覆盖）"
            )
        else:
            notes.append("field 路线外部池差集为空：datafields 字段均已在本账本视野内")
    n_vector = 0
    if external_vector_fields is not None:
        # VECTOR 聚合入场（issue #32 PR3）：vec_avg(字段) 聚合原子——MATRIX
        # 运算前须先聚合到截面；表达式构造过解析器校验（测试钉 roundtrip）。
        # 判读 unknown（无锚不编数字）；同池同规则无排序特权（首个先验
        # anl4_buy 只是背景论证，不设特权位）
        # 差集双查（原始名与包装名，set 去重 + 跳过 MATRIX 池交集——同字段
        # 双池会产出前提矛盾的裸/聚合两条候选；包装名用 VEC_AGG_PREFIX 单源）：
        # 账本曾以 vec_avg(f) 形态入账的行，其 seen 键是包装名
        matrix_pool = set(external_fields or ())
        vec_difference = sorted(
            {
                f
                for f in external_vector_fields
                if f not in seen_fields
                and f not in matrix_pool
                and f"{VEC_AGG_PREFIX}{f})" not in seen_fields
            }
        )
        n_vec_non_atomic = sum(1 for f in vec_difference if not is_atomic_field(f))
        for raw_field in vec_difference:
            if not is_atomic_field(raw_field):
                continue  # 内层必须纯原子（嵌套聚合/复合结构不猜）
            field = f"{VEC_AGG_PREFIX}{raw_field})"
            n_vector += 1
            candidates += _field_legs(
                field,
                group=EXTERNAL_DEFAULT_GROUP,
                neutralization=EXTERNAL_DEFAULT_NEUTRALIZATION,
                title_label=f"{EXTERNAL_TAG}·VECTOR 聚合·开族首测",
                hypothesis_with=(
                    f"{EXTERNAL_TAG} VECTOR 字段 {raw_field} 经 vec_avg 聚合到"
                    "截面后首测已证强形态（close 分母 yield 水平相对化）——"
                    "聚合算子是新形态维，预算买的是「评级类向量字段聚合后"
                    "是否承载同源信号」（先验：broker 行为维度与估计数值"
                    "维度部分独立，issue #30 备选未打）"
                ),
                info_gain=(
                    f"开/封「{raw_field} 聚合形态」：过线 → VECTOR 聚合成为"
                    "强形态的第二入口（anl4 评级维度扩容）；不过线 → 封该"
                    "聚合形态（负证据进账本，聚合算子维度的降权依据）"
                ),
                verdict_reason="该聚合形态无实测史",
                fitness_est=f"未知（{EXTERNAL_TAG} VECTOR 聚合，首测无锚）",
                forbidden=forbidden,
                descs=descs,
                ds_names=ds_names,
                stats=stats,
                origin=ORIGIN_EXTERNAL,
            )
        if n_vector:
            note = (
                f"field 路线{EXTERNAL_TAG} VECTOR 聚合 {n_vector} 个字段已并入"
                "开族池（vec_avg 包装，判读全 unknown 不编数字）"
            )
            if n_vec_non_atomic:
                note += f"；另有 {n_vec_non_atomic} 个非原子结构未入场"
            notes.append(note)
        elif n_vec_non_atomic:
            notes.append(
                f"field 路线 VECTOR 差集 {len(vec_difference)} 个字段全为非原子结构，未入场"
            )
        else:
            # tri-state 不塌缩（PR1 boundary 纪律）；空因分两可：账本已见
            # 或与 MATRIX 池交集跳过（deepseek 轮 1 P3——交集字段不在账本，
            # 「已在视野内」是假话）
            notes.append(
                "field 路线 VECTOR 差集为空：VECTOR 字段均已在账本视野内"
                "或与 MATRIX 池交集跳过"
            )
    if not candidates:
        notes.append(
            "field 路线无候选：账本已见可重建字段均已测过 close 分母形态"
            "（外部池如有差集空注记见上）"
        )
    else:
        # 成对产出的**代价如实注明**（issue #57 缺口三）：池子相对单腿翻倍，
        # 而这是本仓唯一的「真·单变量对照」来源——#43 的 G17/G18 就是因为要对照
        # 只能手造无分母腿（并在假设草案里声明偏离）才白烧两发预算。
        # 排序规则**不变**（field 仍按原层级排），只保证同字段两腿相邻、无分母在前。
        n_fields = len({s.field_pair_key for s in candidates})
        notes.append(
            f"field 路线成对产出：{n_fields} 个字段 × 2 条腿 = {len(candidates)} 条候选"
            "（同一字段两腿除分母外全同；**无分母腿排在前面**——只批一发时先买"
            "「字段本身有无信号」那一位，memory single-variable-control）"
        )
        # ⚠️ **top-N 仍按「腿」计数**（第 1 轮评审 A 谱系 P2 点出，判定为**拍板形态的
        # 直接后果、不改行为**，但必须让人看得见）：同字段两腿各占一个位子，故
        # `top_n=3` 在「只有 field 路线有候选」时会是「a 两腿 + b 一腿」。
        # 有锚的 window/mixture 候选在 verdict 那层就排在 field（恒 unknown）之前，
        # **不会被挤掉**——真正被「挤」的只有别的 field 字段。issue 原文说「信息增益
        # 排序需相应调整」但没给方案；按腿计数正是让「对照」在 top-N 里可见的前提
        # （只显示一条腿就失去成对的意义），故保持，并把事实写在这里。
        notes.append(
            "top-N 按**腿**计数：同一字段的两条腿各占一个位子（无分母腿在前）。"
            "判读更高的 window/mixture 候选仍排在 field 之前，不受影响"
        )
    return candidates


def _epsilon_candidate(
    agg: dict[tuple[Any, ...], AggRow],
    seen_fields: set[str],
    external_fields: list[str],
    external_datasets: dict[str, str],
    forbidden: dict[str, list[AggRow]],
    known: set[str] | None,
    notes: list[str],
) -> Suggestion | None:
    """epsilon 探索位（issue #32 PR2 拍板②「维度多样性」）。

    两维联合距离最大化，全确定性排序（无随机——比种子更强的可复现）：
    - 数据集维：字段所属数据集 ∉ 账本已测数据集（未触优先，距离二值）；
    - 形态维：EPSILON_FORMS 逐个避开账本已测 (op, 分母) 组合——与
      close 分母 yield 强形态族的差异最大化即本维的全部实质。
    幂等撞车顺延下一字段（差集内逐试，G13 幽灵同防线）；差集空/全撞
    返回 None（notes 如实）。
    """
    difference = _difference(external_fields, seen_fields)
    # 原子闸（sibling P1/boundary P2-1 双中：与 field 路线同一条——非原子串
    # 不得从 epsilon 侧入场，否则与「另有 N 个非原子未入场」注记自相矛盾）
    with_ds = [f for f in difference if f in external_datasets and is_atomic_field(f)]
    if not with_ds:
        if difference:
            notes.append(
                "epsilon 槽位未生成：差集字段均无数据集映射或均非原子"
                "（维度多样性无从打分）"
            )
        return None
    tested_datasets = {
        external_datasets[f] for f in seen_fields if f in external_datasets
    }
    # 全量口径（与 tested_windows 锚定口径/close_fields 可重建口径不同）：
    # 把 forbidden/不可重建/复合格全算「已测」——保守方向（避开更多），
    # 一条弱证据格即屏蔽该形态是本槽位的设计取舍，勿「顺手统一」口径
    tested_forms = {(row.op, row.denominator) for row in agg.values()}
    # 形态序 = 避让优先（未测组合在前，双谱系轮 1 codex P2-2/deepseek P3-2
    # 统一解：形态 × 字段双层确定性顺延——首选形态全字段撞幂等时降试次选
    # 形态，保底位不在「另一形态可行」时消失；候选文案按形态是否已测如实）
    forms = sorted(EPSILON_FORMS, key=lambda fw: (fw[0], fw[1]) in tested_forms)
    # 数据集未触优先（0/1），同分字典序——确定性
    ranked = sorted(
        with_ds,
        key=lambda f: (0 if external_datasets[f] not in tested_datasets else 1, f),
    )
    for op, denom, window in forms:
        form_tested = (op, denom) in tested_forms
        for field in ranked:
            expression = _component_expression(field, denom, op, window, None)
            if known is not None and normalize_expression(expression) in known:
                continue  # 幽灵顺延（差集内逐试）
            dataset = external_datasets[field]
            ds_note = (
                "未触数据集" if dataset not in tested_datasets else "已测数据集的新字段"
            )
            if form_tested:
                form_note = (
                    "形态库避让序全撞已测组合，退用已测变体（形态维距离让位于字段维）"
                )
                sc_reason = "形态与已测族同形，借代亦无锚"
            else:
                form_note = "强形态外变体，与已测族的相关距离最大化"
                sc_reason = "形态远离已测族，无借代依据"
            return Suggestion(
                kind=EPSILON_KIND,
                title=(
                    f"{field} 裸 {op} {window} 窗（{EXTERNAL_TAG}·{ds_note} {dataset}）"
                ),
                expression=expression,
                group=None,
                neutralization=EXTERNAL_DEFAULT_NEUTRALIZATION,
                hypothesis=(
                    f"epsilon 探索位：{ds_note}（{dataset}）× 裸 ts_{op} 无分母"
                    f" {window} 窗——{form_note}；预算买的是「非 yield 形态在"
                    "该数据集是否承载信号」"
                ),
                sharpe_est=None,
                self_corr_est=None,
                fitness_est=f"未知（{EXTERNAL_TAG}，探索位无锚）",
                line_verdicts=_unknown_verdicts(),
                verdict_lines=_unknown_verdict_lines("探索位无锚", sc_reason),
                info_gain=(
                    f"开/封「{dataset} 数据集 × 非 yield 形态」：过线 → 探索方向"
                    "扩容（强形态外的第二信号族候选）；不过线 → 该数据集降权"
                    "（负证据进账本，与事件情绪降权同判据）"
                ),
                overlap_note=_overlap_note(
                    field,
                    window,
                    forbidden,
                    group=None,
                    neutralization=EXTERNAL_DEFAULT_NEUTRALIZATION,
                ),
                origin=ORIGIN_EXTERNAL,
            )
    # 全形态全字段撞幂等才到这（codex 轮 2 残留 P2：原 exhausted_note 分支
    # 在 None 路径上说「已降用已测变体构造」——但此处根本没构造出候选，
    # 文案自相矛盾；形态是否已测的如实标注由成功路径的候选文案承担，
    # None 路径只说事实本身）
    notes.append(
        f"epsilon 槽位未生成：差集字段在全部 {len(forms)} 种形态下均撞"
        "已登记候选（幂等保护，重发=白烧）"
    )
    return None


# --- 主入口 ---


def _is_plain_number(x: Any, *, allow_float: bool) -> bool:
    """数值闸（issue #92 入口校验用）：**精确内置** int/float 或 None。

    - **type() 精确判定（不用 isinstance）**：int/float 子类可覆写
      `__str__`/`__format__`/`bit_length`——`BadInt(1)` 过 isinstance 但在渲染
      `str()` 时炸（codex 轮三 P2）。受理值的渲染行为必须固定，exotic 类型
      loud 拒；bool 是 int 子类，由 type() 精确判定自然排除（与 datafields
      `_opt_num` 同口径的净效果）。
    - **float 须 isfinite**：`json.loads` 默认接受 NaN/Infinity 字面量，损坏的
      手工缓存可携带 nan 穿过解析层，渲染成「覆盖率：nan%」这种看着像数据的
      坏输出；入口 loud 拒（解析层「类型不符落 None」的口径在 datafields，
      本闸是 suggest 的防御，与其分开）。
    - **coverage 位的大 int 拒**：`f"{huge_int:.1f}"` 转浮点抛 OverflowError
      （codex 评审 P2：`10**400` 会从渲染层崩出来）——loud 拒成 ValueError
      才是「输入错误」的口径。
    - **计数位 int 限 bit_length ≤ 64**：Python ≥3.11 对 int→str 有 4300 位
      上限（`sys.get_int_max_str_digits`），`alpha_count=10**5000` 过了校验
      会在渲染 `str()` 处崩成 ValueError（codex 轮二 P2）——真实计数量级
      永远到不了 2^64，这是防崩溃闸不是域闸。用 bit_length 判，不 str()
      （str 本身就有位数上限，不能拿它当判据）。
    """
    if type(x) is int:
        if x.bit_length() > 64:
            return False
        if not allow_float:
            return True
        try:
            return math.isfinite(float(x))
        except OverflowError:
            return False
    return allow_float and type(x) is float and math.isfinite(x)


def _is_field_stats(v: Any) -> bool:
    """FieldStats 的结构校验（issue #92）：三属性齐全、数值或 None。

    刻意不 import datafields 判型——网络层不进建议器（模块头既定口径），
    结构一致即同一份投影口径（`DatafieldsCache.field_stats_map()` 是唯一来源）。
    数值口径见 `_is_plain_number`。
    """
    if not all(hasattr(v, a) for a in ("coverage", "alpha_count", "user_count")):
        return False
    c, a, u = v.coverage, v.alpha_count, v.user_count
    return (
        (c is None or _is_plain_number(c, allow_float=True))
        and (a is None or _is_plain_number(a, allow_float=False))
        and (u is None or _is_plain_number(u, allow_float=False))
    )


def suggest(
    agg: dict[tuple[Any, ...], AggRow],
    *,
    top_n: int = 3,
    known_expressions: set[str] | None = None,
    external_fields: list[str] | None = None,
    external_datasets: dict[str, str] | None = None,
    external_vector_fields: list[str] | None = None,
    field_descriptions: dict[str, str] | None = None,
    field_dataset_names: dict[str, str | None] | None = None,
    field_stats: "dict[str, FieldStats] | None" = None,
) -> SuggestResult:
    """账本聚合 → 排序建议（纯函数，只读消费者）。top_n 为输出候选上限（≥1）。

    known_expressions：已登记候选的归一化表达式集合（design_space.
    normalize_expression 口径）。命中者不入池——重发已存在 simulation 会撞
    平台幂等白烧预算（G13 幽灵：建议器曾把已确认因子 A10QZ7wd 的原配逐字
    重组装成 top1，issue #14 实效验证第一发现）。None = 不检查。

    external_fields：datafields 缓存的 MATRIX 字段名列表（issue #32 PR1）。
    纯字段名——建议器不 import 网络层模块（datafields），类型过滤在装配层
    完成。None = 无缓存（外部池不启用，行为与 PR1 前完全一致）。

    external_datasets：字段名 → 数据集 id 映射（issue #32 PR2）。
    epsilon 槽位的维度多样性打分用；与 external_fields 同时提供才生成。

    external_vector_fields：datafields 缓存的 VECTOR 字段名列表
    （issue #32 PR3）。以 vec_avg(字段) 聚合原子进 field 开族池——
    MATRIX 运算前须先聚合到截面；判读 unknown。None = 不启用。
    VECTOR 字段不参与 epsilon 维度打分（epsilon 只吃 external_fields
    的 MATRIX 差集）。

    field_descriptions / field_dataset_names：字段名 → 平台描述原文 / 数据集名
    （issue #57 PR2 开族语义旁注）。**只呈现、不判档**——开族路线把已证强形态套到
    任意字段上，而分子能不能解释为「可被价格标定的流量」分类器判不了；本仓做过一次
    有界小实验（`docs/experiments/exp003-field-semantic-judgment/`）：纯 description
    关键词宽窄两版都不可靠（会把 `accumulated_oci_net_of_tax_value` 这种累计存量、
    `anl4_ebit_mean` 这种分析师估计值判成流量）⇒ 机器只把一手文本摆到候选旁，判由人做。
    两份都**不参与排序、不拦发车**（纯展示，`sort_key` 与去重都不读）。

    field_stats：字段名 → 平台元数据三元组（issue #92，datafields.FieldStats
    的投影 `field_stats_map()`）。与 description 进**同一旁注装置**、同一
    「只呈现不判档」口径——**不设阈值、不过滤、不参与排序**（理由见 issue #92
    第四节：判据过严零回归四连 + hypothesis-003 误伤教训 + 无证据表明
    coverage/alphaCount 预测什么）。运行时按结构校验（`_is_field_stats`），
    本模块不 import datafields；**校验通过后三元组立即快照成
    `_FieldStatsSnapshot`**（frozen，见该类 docstring——注入对象后续被外部
    变异不影响输出）。None = 未注入 ⇒ 旁注的元数据段**整段不出现**，
    输出与注入前逐字一致（验收硬约束：无缓存时行为不变）。

    `None` = **不注入原文**（装配层没给缓存时走这条）；⚠️ 它**不等于「输出与 PR2 前
    一样」**——field 候选无论有没有注入都会渲染那一行，查不到时如实写「无描述可查」
    （第 2 轮评审 P3：第一版注释写成「行为与 PR2 前完全一致」，与代码和判据都不符）。
    """
    if not isinstance(top_n, int) or isinstance(top_n, bool) or top_n < 1:
        # 入口校验而非只靠 CLI 护栏——纯函数的直接调用者同受保护（codex 轮 2 P2）
        raise ValueError(f"top_n 必须是 ≥1 的整数（got {top_n!r}）")
    if external_fields is not None and (
        not isinstance(external_fields, list)
        or any(not isinstance(f, str) for f in external_fields)
    ):
        # 同 top_n 的入口校验纪律（boundary 审计 P3-9：传字符串会被 set() 拆成
        # 单字符垃圾候选静默入池）
        raise ValueError(
            f"external_fields 必须是 str 列表或 None（got {external_fields!r}）"
        )
    if external_datasets is not None and (
        not isinstance(external_datasets, dict)
        or any(
            not isinstance(k, str) or not k or not isinstance(v, str) or not v
            for k, v in external_datasets.items()
        )
    ):
        # 同 external_fields 的入口校验纪律（dict 形态）
        raise ValueError(
            f"external_datasets 必须是 dict[str, str] 或 None（got {external_datasets!r}）"
        )
    if external_vector_fields is not None and (
        not isinstance(external_vector_fields, list)
        or any(not isinstance(f, str) for f in external_vector_fields)
    ):
        # 同 external_fields 的入口校验纪律
        raise ValueError(
            f"external_vector_fields 必须是 str 列表或 None（got {external_vector_fields!r}）"
        )
    # 旁注两份都是「字段名 → 文本」的窄投影（issue #57 PR2）。同名同形纪律：
    # 键必须是非空 str（空键等同错表，查不到却看着像查到了）。
    # 两份的**值域不同且是故意的**：description 缺失在投影层已被滤掉（查不到即
    # 无此键，渲染成「无描述可查」），而 dataset.name 是可缺元数据 ⇒ 值允许 None，
    # 渲染层据此**省掉整个「数据集：」段**（不是渲染一个空标签，也不是编一个假名字
    # ——第一版注释写成「如实说『无数据集名』」，与代码和判据都不符，第 1 轮评审 P3）。
    if field_descriptions is not None and (
        not isinstance(field_descriptions, dict)
        or any(
            not isinstance(k, str) or not k or not isinstance(v, str)
            for k, v in field_descriptions.items()
        )
    ):
        raise ValueError(
            f"field_descriptions 必须是 dict[str, str] 或 None"
            f"（got {field_descriptions!r}）"
        )
    if field_dataset_names is not None and (
        not isinstance(field_dataset_names, dict)
        or any(
            not isinstance(k, str)
            or not k
            or (v is not None and not isinstance(v, str))
            for k, v in field_dataset_names.items()
        )
    ):
        raise ValueError(
            f"field_dataset_names 必须是 dict[str, str | None] 或 None"
            f"（got {field_dataset_names!r}）"
        )
    # 元数据三元组（issue #92）与上面两份旁注同一条入口校验纪律（键非空 str；
    # 值按结构校验——duck 的原因见 `_is_field_stats` docstring）。
    if field_stats is not None and (
        not isinstance(field_stats, dict)
        or any(
            not isinstance(k, str) or not k or not _is_field_stats(v)
            for k, v in field_stats.items()
        )
    ):
        raise ValueError(
            f"field_stats 必须是 dict[str, FieldStats-like] 或 None"
            f"（got {field_stats!r}）"
        )
    # 快照（codex 评审 P2）：注入方可以是鸭子类型对象，按引用持有会在 suggest()
    # 返回后被外部变异（覆盖改成 str ⇒ 渲染期乘法 TypeError）。校验通过后立即
    # 拷贝成内部 frozen 值对象，下游与调用方的后续行为解耦。coverage 统一转
    # float（校验已保证可安全转换）——渲染路径单一化，注解与运行时一致。
    if field_stats is not None:
        field_stats = {
            k: _FieldStatsSnapshot(
                None if v.coverage is None else float(v.coverage),
                v.alpha_count,
                v.user_count,
            )
            for k, v in field_stats.items()
        }
    notes: list[str] = []
    if not agg:
        return SuggestResult(
            top=[],
            rejected=[],
            notes=["账本为空——无聚合格可派生候选（先跑 design ledger 检查数据源）"],
        )
    families = _families(agg)
    by_field = _rows_by_field(agg)
    forbidden = _forbidden_cells(by_field)
    # 函数顶初始化（concurrency P3-4：原惰性求值引用 if 块内变量，重构即爆）
    known: set[str] | None = None
    pool = (
        _window_candidates(families, forbidden, notes)
        + _mixture_candidate(agg, notes)
        + _field_candidates(
            by_field,
            families,
            forbidden,
            notes,
            external_fields=external_fields,
            external_vector_fields=external_vector_fields,
            field_descriptions=field_descriptions,
            field_dataset_names=field_dataset_names,
            field_stats=field_stats,
        )
    )
    if known_expressions is not None:
        # 表达式级幂等去重（非组件级——组件格是合法素材：G11 主体格换正交源
        # 是新候选；重的是「完整表达式这个组合已经用掉」）。三路线只做维度
        # 组合、不生成「同表达式调 settings」类候选，故近乎零错杀。
        # 重绑定新集合（调用方不被就地污染）；元素归一化——传任意空白形态
        # 都命中（实现自宽容）。epsilon 幂等与 pool 用同一份（口径单源）。
        known = {normalize_expression(e) for e in known_expressions}
        ghosts = [s for s in pool if normalize_expression(s.expression) in known]
        shown = ghosts[:top_n]  # 明细与 top 同限（rejected 同款折计数纪律）
        for g in shown:
            notes.append(
                f"已排除［{_KIND_LABEL_MAP.get(g.kind, g.kind)}］{g.title}"
                "——与已登记候选表达式幂等冲突（重发=白烧预算，issue #8 实证）"
            )
        if len(ghosts) > len(shown):
            notes.append(
                f"另有 {len(ghosts) - len(shown)} 条幂等冲突候选略（明细限 top-{top_n}）"
            )
        # 谓词直滤（双谱系同点：`not in ghosts` 依赖 __eq__ 值等语义——未来
        # 相等规则变化会误删；重复使用同一命中判定，O(n) 而非 O(n²)）
        pool = [s for s in pool if normalize_expression(s.expression) not in known]
    # 判读降序（pass 前）→ sharpe 下界降序 → 类型稳定序 → 账本内优先 →
    # title 升序（确定性输出）。origin 层级（issue #32 PR1）：同判读同级时
    # 账本内有据候选排前——外部 unknown 字段字典序不该挤掉账本内邻格候选
    ranked = sorted(pool, key=_candidate_order_key)
    # 「不推荐」两个来源：判读 `fail`（结论）与 `risk_flags`（风险过滤策略）。
    # 路由把它俩一起排除出 top，但**渲染措辞不同**（见 `fail_reason`）。
    non_fail = [s for s in ranked if s.verdict != "fail" and not s.risk_flags]
    if top_n < len(KINDS):
        # 小上限给全局最优（codex 轮 2 P1：top_n=1 不该被类型顺序绑架——
        # window pass 优于 mixture near 时必须选 window）。聚合可见性例外
        # （双谱系轮 1 同中 P1：新形态维在小上限也须可见——仅当前 top 全为
        # 纯 MATRIX 开族且池中有聚合候选时，末位让给全局序最前的聚合候选）
        top = non_fail[:top_n]
        if top and all(
            s.kind == "field" and not s.title.startswith(VEC_AGG_PREFIX) for s in top
        ):
            agg_best = next(
                (s for s in non_fail[top_n:] if s.title.startswith(VEC_AGG_PREFIX)),
                None,
            )
            if agg_best is not None:
                top = top[: top_n - 1] + [agg_best]
    else:
        # top-N 跨假设类型去重：各类型代表（该型最优）+ 聚合形态保底位 +
        # 不足补位——入列后按全局排序重排（多样性决定「谁入选」，全局序
        # 决定「谁在前」）。聚合保底（issue #32 PR3 实测发现）：真库几十个
        # 账本内 field 候选把 1385 个 vec_avg 全挤出 top-N——新形态维必须
        # 在建议里可见（与类型代表制同精神），否则聚合语法形同虚设
        picked: list[Suggestion] = []
        for kind in KINDS:
            rep = next((s for s in non_fail if s.kind == kind), None)
            if rep is not None:
                picked.append(rep)
        has_agg = any(
            s.kind == "field" and s.title.startswith(VEC_AGG_PREFIX) for s in picked
        )
        agg_rep = (
            next(
                (
                    s
                    for s in non_fail
                    if s.kind == "field"
                    and s.title.startswith(VEC_AGG_PREFIX)
                    and s not in picked
                ),
                None,
            )
            if not has_agg
            # field 代表已是聚合形态 → 新形态维已在场，不再另抓第二个 vec
            # 顶掉它（deepseek 轮 1 P2：那是「又一个同类字段」不是保底）
            else None
        )
        if agg_rep is not None:
            # 保位纳入 top_n 预算（pr-ready 四路同中 P1：缺省 top=3 × 三类
            # 代表齐全是常态——原 append 第 4 位被 picked[:top_n] 截掉，
            # 「必须可见」承诺失效）。预算不够时聚合位占末位、顶替 KINDS
            # 序末位（field）代表（信息增益：新形态维 > 又一个同类字段开族，
            # 与 epsilon 保底同精神；依赖 KINDS 声明序 field 居末——重排
            # KINDS 须同步此处）
            picked.append(agg_rep)
            if len(picked) > top_n:
                picked = picked[: top_n - 1] + [agg_rep]
        for s in non_fail:
            if len(picked) >= top_n:
                break
            if s not in picked:
                picked.append(s)
        order = {id(s): i for i, s in enumerate(non_fail)}
        top = sorted(picked[:top_n], key=lambda s: order[id(s)])
    # 非 FAIL 溢出也折计数（kimi 轮 2 P3：只数 FAIL 的透明性不对称）
    hidden = len(non_fail) - len(top)
    if hidden > 0:
        notes.append(f"另有 {hidden} 条非 FAIL 候选未列出（输出限 top-{top_n}）")
    # 未推荐明细（FAIL 与风险过滤两类）与 top 同限
    # （codex 轮 1 P0：未推荐节无界与「输出恒 ≤ top-N」冲突；
    # 溢出折计数——透明与有界并存）
    rejected = [s for s in ranked if s.verdict == "fail" or s.risk_flags]
    if len(rejected) > top_n:
        notes.append(
            f"另有 {len(rejected) - top_n} 条未推荐候选略（明细限 top-{top_n}）"
        )
        rejected = rejected[:top_n]
    if not top and not rejected:
        notes.append("无候选生成（三路线皆空，见上方注记）")
    epsilon = None
    if external_fields is not None and external_datasets is not None:
        # epsilon 独立于 pool 排序（不竞争 top-N）——保底探索位；known 已在
        # 函数顶初始化、此处直接传（与 pool 过滤同一份归一化集合）；seen
        # 走 _seen_fields 单源（与 field 路线同口径）
        epsilon = _epsilon_candidate(
            agg,
            _seen_fields(families),
            external_fields,
            external_datasets,
            forbidden,
            known,
            notes,
        )
    return SuggestResult(top=top, rejected=rejected, notes=notes, epsilon=epsilon)


def _kind_order(kind: str) -> int:
    """同分同锚时的稳定序（KINDS 声明序 = 六发收敛路径 mixture > window > field）。"""
    return KINDS.index(kind) if kind in KINDS else len(KINDS)


def _candidate_order_key(s: Suggestion) -> tuple:
    """候选的最终排序键（`suggest()` 输出序的唯一来源）。

    抽成命名函数是为了**可单测**：这套键的层级关系（尤其「`_kind_order` 必须排在
    成对键之前」）原先只能靠构造真实候选间接观察，而真实候选的 kind 与 verdict 是
    耦合的（window 路线必从强源族派生 ⇒ 必有锚）⇒ 测不到 kind 相同而 verdict 不同
    之外的组合。第 1 轮评审据此推过一条「跨 kind 会被字段名前缀搅乱」的 P2——**结论
    不成立**（`_kind_order` 在前，且 verdict 更在它前面），但当时**判据抓不住它**：
    改判据前实测「删掉 `_kind_order`」竟不红（verdict 先分开了）。故抽出来直接单测。

    层级：判读 → sharpe 下界 → **kind**（`_kind_order`）→ 账本内优先 → 聚合形态优先
    → **成对键**（`field_pair_key or title`）→ 无分母腿优先 → title。
    """
    return (
        -s.sort_key[0],
        -s.sort_key[1],
        _kind_order(s.kind),
        0 if s.origin == ORIGIN_LEDGER else 1,
        # 聚合形态优先于纯 MATRIX 开族（issue #32 PR3 实测发现：2782 个
        # 外部 MATRIX 字段按字典序全排在 1385 个 vec_avg 候选前——新形态维
        # （聚合算子）在 top-N 永不可见，PR3 形同虚设。信息增益原则：开新
        # 维度 > 又一个同类字段，与 top-N 类型代表制同精神）
        0 if s.title.startswith(VEC_AGG_PREFIX) else 1,
        # 成对相邻 + 无分母在前（issue #57 缺口三）：
        # 第一项让同字段两腿**共享同一个键**（非 field 候选取 `s.title`，而 title
        # 在候选间本就唯一 ⇒ 对它们**逐字等价**于改动前）；第二项只在同键内区分
        # 两条腿。**不能靠 title 字典序**：`X（…）` 与 `X/close（…）` 在公共前缀
        # 之后是 `（`(U+FF08) vs `/`(0x2F)，`/` 更小 ⇒ 有分母腿恒排前（与要求相反）。
        #
        # ⚠️ 上面那句「逐字等价」的**成立条件**是排在更前面的 `_kind_order(s.kind)`
        # ——它对不同 kind 返回不同值 ⇒ 本项只在 **kind 相同**的候选之间参与比较。
        # 少了 `_kind_order`（或让它对多 kind 返回同值），field 的裸字段名（`"X"`）
        # 就会与别的路线的完整 title（`"X/close × 126 窗（未测）"`）直接比，而
        # `"X"` 是它的前缀 ⇒ 顺序反转。由 `test_pairing_does_not_reorder_across_kinds`
        # 直接钉住这层依赖（构造 verdict 相同、kind 不同的两个候选）。
        s.field_pair_key or s.title,
        0 if s.field_leg == LEG_NO_DENOMINATOR else 1,
        s.title,
    )


# --- 渲染 ---


def _kind_label(kind: str) -> str:
    return _KIND_LABEL_MAP.get(kind, kind)


def _field_note_lines(s: Suggestion) -> list[str]:
    """开族候选的**字段原文旁注**（issue #57 PR2）——只呈现，不判档。

    只在 field 路线渲染（`kind == "field"`）：别的路线的候选不回答「这个分子
    能不能解释为流量」这个问题，渲染一行空话只会稀释真正有信息的那几行。

    查不到就如实说查不到（账本内字段常不在缓存里）。**不给档位、不给形容词**
    ——判据不足时下结论就是误导，这一点有实测支撑（见 `suggest()` 的
    field_descriptions 段与 `docs/experiments/exp003-field-semantic-judgment/`）。
    """
    if s.kind != "field":
        return []
    desc = (s.field_description or "").strip()
    parts = [f"字段原文：{desc}" if desc else "字段原文：无描述可查"]
    # 描述与数据集名取自两处（字段行 / dataset.name），后者是可缺元数据
    # ⇒ 各自如实渲染，不因缺一个就把整行省掉
    if dataset := (s.field_dataset_name or "").strip():
        parts.append(f"数据集：{dataset}")
    # 元数据三元组（issue #92）：口径与 None 语义见 `suggest()` docstring 的
    # field_stats 段（canonical 只留那一处）。覆盖率是 0..1 小数 ⇒ 渲染成
    # 百分比（44.0%）给人读。
    if s.field_stats is not None:
        st = s.field_stats
        cov = f"{st.coverage * 100:.1f}%" if st.coverage is not None else "无"
        ac = str(st.alpha_count) if st.alpha_count is not None else "无"
        uc = str(st.user_count) if st.user_count is not None else "无"
        parts.append(f"覆盖率：{cov} ｜ alphaCount：{ac} ｜ userCount：{uc}")
    return ["- " + " ｜ ".join(parts)]


def _suggestion_body_lines(s: Suggestion) -> list[str]:
    """单条候选的正文行（settings/假设/三线/判读/明细/增益/重叠）——
    top 主循环与 epsilon 节共用单源（sibling S4：8 行同构重复，主循环加行
    epsilon 节静默落后）；三线文案从 est 派生（不写死「全未知」——未来
    epsilon 带锚即自动如实）。"""
    sharpe = (
        f"[{s.sharpe_est[0]:.2f}, {s.sharpe_est[1]:.2f}]" if s.sharpe_est else "未知"
    )
    sc = s.self_corr_est
    sc_text = f"≈{sc[0]:.4f}（{sc[1]}）" if sc else "未知"
    settings_line = (
        f"- settings：分组 `{s.group or '—'}` · neutralization "
        f"`{s.neutralization or '—'}`；其余对齐最近已测 candidate"
        "（`state/run/candidates/`，不复制具体值）"
    )
    lines = [
        settings_line,
        f"- 假设：{s.hypothesis}",
        f"- 预期三线：sharpe {sharpe} ｜ SELF_CORR {sc_text} ｜ fitness {s.fitness_est}",
        f"- 判读：**{s.verdict}**",
    ]
    lines += [f"  - {vl}" for vl in s.verdict_lines]
    lines += _field_note_lines(s)
    lines.append(f"- 信息增益（失败预案）：{s.info_gain}")
    lines.append(f"- 重叠度：{s.overlap_note}")
    return lines


def _epsilon_section(epsilon: Suggestion | None) -> list[str]:
    """epsilon 探索位独立节（保底出现、不参与 top-N 排序竞争——渲染同款行）。"""
    if epsilon is None:
        return []
    lines = [f"## {_kind_label(EPSILON_KIND)}（保底 · 不参与排序竞争）", ""]
    lines.append(f"### ［{_kind_label(epsilon.kind)}］{epsilon.title}")
    lines.append("")
    lines.append("```")
    lines.append(epsilon.expression)
    lines.append("```")
    lines += _suggestion_body_lines(epsilon)
    lines.append("")
    return lines


def _rejected_section(rejected: list[Suggestion]) -> list[str]:
    """已评估未推荐节（空态与正常态同一渲染——透明不因空态丢明细）。"""
    if not rejected:
        return []
    lines = ["## 已评估未推荐（FAIL 与风险过滤，透明不静默）", ""]
    lines += [
        f"- ［{_kind_label(s.kind)}］{s.title}——{s.fail_reason}" for s in rejected
    ]
    lines.append("")
    return lines


def render_suggestions(
    result: SuggestResult,
    *,
    top_n: int,
    built_at: str,
    sources_desc: str,
) -> str:
    """渲染建议 markdown（stdout/--out；不自动入库——草案是私有设计产出）。"""
    lines: list[str] = []
    lines.append(f"# 下一发排序建议（top-{top_n}）")
    lines.append("")
    lines.append(f"> 生成：{built_at} ｜ 数据源：{sources_desc}")
    lines.append(
        "> 判读：过 / 悬 / FAIL——三线预估永远是预估（锚点见各行括号出处），不冒充实测"
    )
    lines.append(f"> 已证伪家族实证结论见 `{MEMORY_YIELD_DESIGN_SPACE}`（引用不复制）")
    lines.append(
        f"> {EXTERNAL_TAG}字段以候选标题「{EXTERNAL_TAG}」标注（issue #32；"
        "VECTOR 聚合以 vec_avg 标注；epsilon 探索位以独立节标注）；"
        "未探形态仍留给设计者（同 memory §5）"
    )
    lines.append("")
    if not result.top:
        lines.append("## top-N 无候选（如实；epsilon 探索位如有见下方独立节）")
        lines.append("")
        lines += [f"- {note}" for note in result.notes]
        lines.append("")
        lines += _epsilon_section(result.epsilon)
        lines += _rejected_section(result.rejected)
        return "\n".join(lines)
    for i, s in enumerate(result.top, 1):
        lines.append(f"## {i}. ［{_kind_label(s.kind)}］{s.title}")
        lines.append("")
        lines.append("```")
        lines.append(s.expression)
        lines.append("```")
        lines += _suggestion_body_lines(s)
        lines.append("")
    lines += _epsilon_section(result.epsilon)
    lines += _rejected_section(result.rejected)
    if result.notes:
        lines.append("## 路线注记（护栏/空态如实）")
        lines.append("")
        lines += [f"- {note}" for note in result.notes]
        lines.append("")
    return "\n".join(lines)
