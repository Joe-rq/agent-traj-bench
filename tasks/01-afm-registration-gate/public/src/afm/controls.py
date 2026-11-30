"""判定装置阳性对照：证明闸会开火（issue #74）。

**为什么有这个模块**：一个从不开火的闸，和没有闸是一回事（rd-verify 原文）。
G18/G21 两次同型事故——预注册判读表只有「降下来 / 没降下来」两格、没有「没测到」
格 ⇒ 实验失效被读成假设被否——说明**「装置存在」不等于「装置会响」**。
memory `vacuous-guard-tests` 讲的是「怎么发现空转」，本模块管「**每轮主动证明它不空转**」。

**它只做三件事**：
1. 装置登记表（`DEVICES`）——每个装置**一对以上**已知输入与**已知期望输出**；
2. 执行并判——**期望值必须有 ≥2 种**，且每条实测都命中期望。
   这是「输出不是恒过也不是恒不过」的机器形态：恒过的装置会在「必须开火」那条上露馅，
   恒不过的会在「必须不响」那条上露馅，常数装置直接在判据三上露馅；
3. 留痕（`state/run/controls/`），钉住**代码指纹**——这次对照的是哪一版装置。

⚠️ **装置本体仍是 `src/afm/` 里那些函数**——本模块只喂输入、只判输出，
**不复刻任何判定逻辑**（铁律七：同样的内容只留一份）。
⚠️ 对照的输入是**校准点**（写死的字面值），不是从常量派生的。于是常量变化有两条路：
- **装置内部读常量**（`_self_corr_status` 读 `SELF_CORR_NEAR` / 平台线，
  `validate_gates` 读 `ALLOWED_IS_METRICS`）⇒ 常量一动对照就红——正是要的：
  **判据变了必须有人看一眼**，不该静默跟随；
- **常量由调用方当参数喂进去**（`_line_status` 的平台线、`_gates_satisfied` 的门槛）
  ⇒ 常量变**它自己不红**。这一路另用断言钉住（`tests/test_firecheck.py` 的
  「校准点用的就是真常量」两条），别把「常量一变就红」当成对本模块全部装置成立。
"""

import hashlib
import json
import pathlib
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from markdown_it import MarkdownIt
from markdown_it.token import Token

from . import executor, paths, safeio, suggest
from .models import SELF_CORRELATION_CHECK
from .storage import now_rfc3339

# 预注册判读表的**失效档槽位名**（#59 拍板 A：文档结构闸）。
# ⚠️ 这是一张**闭合清单**、是**必填槽位名**，不是过滤器——扩充它是一次显式编辑，
# 不是运行时行为（对照 memory `parser-gate-hardening`：黑名单永远有漏网）。
FAILURE_SLOT_NAMES = ("没测到", "试纸失效", "实验失效")

# 「环境不对」白名单（姊妹技能 `check_cards.py:46-52` 同款）：读不了 ≠ 检查不过。
# CLI 把它收成退出码 2，与「对照报红」的 1 分开——两者的行动完全不同
# （前者修路径/权限，后者查判据）。
ENV_ERRORS = (OSError, UnicodeDecodeError)

MISSING_FAILURE_SLOT_ERROR = (
    f"判读表缺失效档槽位（{' / '.join(FAILURE_SLOT_NAMES)}）——"
    "实验失效会被读成假设被否，两者行动含义完全不同"
)

# --- 装置 8：预注册「程序前提」闸（issue #168，2026-09-23 维护者拍板）---

# 它钉的是**痕迹**：前提有没有被写出来、并标了状态。
# ⚠️ **限度如实登记**：前提的**完备性**（该想到哪些前提）机器判不了——
# 那是人 + 对抗评审的活（同装置 7「判据好不好留给人」的已知限度）。
# 实证（一天连犯三次，见 issue #168）：实例 2「写了断言没验」本闸拦得住；
# 实例 3「根本没想到有这个前提」本闸**拦不住**（那次是评审拦下的）。
PREMISE_SECTION_KEYWORD = "前提"

MISSING_PREMISE_SECTION_ERROR = (
    "没定位到「前提」节（要二级至四级标题，如「## 程序前提」）"
    "——找不到就不敢说程序前提齐了"
)
EMPTY_PREMISE_TABLE_ERROR = (
    "「前提」节内没有可逐条对照的表格（只有表头也算没写）"
    "——前提要能逐条列出来，才谈得上标状态"
)

# 装置 7 的两条对照用的合成判读表（对照恒可跑，不依赖任何外部文件）
_DOC_NO_FAILURE_SLOT = (
    "## 判读\n\n| 档 | 判据 |\n|---|---|\n"
    "| 降下来 | 集中度降幅 > 50% |\n| 没降下来 | 集中度变动 < 5% |\n"
)
_DOC_WITH_FAILURE_SLOT = (
    "## 判读\n\n| 档 | 判据 |\n|---|---|\n"
    "| 降下来 | 集中度降幅 > 50% |\n| 没降下来 | 集中度变动 < 5% |\n"
    "| 没测到 | 两腿五个指标逐位相同（G21 同型） |\n"
)

# 装置 8 的两条对照用的合成文档（对照恒可跑，不依赖任何外部文件）。
# ⚠️ 阳性对照测的是「**没有前提节**」——那正是本闸**真正能拦**的失败模式
# （issue #168 实例 2：断言以「事实」身份出现，**连前提都没列出来**）。
# ⛔ 别再配「某行没标状态」的对照：**那条判据已撤**（闭合清单套真文档必假红——
# 正本见 `check_prereg_premises_text` 的 docstring）。配了就等于把它带回来。
# ⛔ 阳性 fixture 里**不许出现「前提」二字**，否则 `_sections_with` 会定位到它。
_DOC_PREMISE_MISSING = (
    "## 一、唯一问题\n\n本设计想验一件事，且默认了几条没写出来的东西。\n\n"
    "## 三、判读\n\n| 档 | 判据 |\n|---|---|\n| 没测到 | 两腿指标逐位相同 |\n"
)
_DOC_PREMISE_OK = (
    "## 程序前提\n\n| # | 前提 | 状态 | 验证方式 / 豁免理由 |\n|---|---|---|---|\n"
    "| P1 | 字段在池 | ✅ **已验证** | 发前实跑解析器 |\n"
    "| P2 | 平台 SELF_CORR 取绝对值 | ⚠️ **未验证** | 豁免：故取同向腿，两种情形都覆盖 |\n"
)


@dataclass(frozen=True)
class Case:
    """一条对照：喂什么、期望什么、期望的是不是「装置开火」。

    `fires=True` = 阳性对照（装置**必须**拒绝/报错/判不过——不开火就是闸坏了）；
    `fires=False` = 阴性对照（装置**必须**不响——乱开火同样是闸坏了）。
    """

    about: str
    feed: Any
    expected: Any
    fires: bool


@dataclass(frozen=True)
class Device:
    """一个判定装置 + 它的对照集。`run(输入) -> 实测输出`。"""

    name: str
    what: str
    run: Callable[[Any], Any]
    cases: tuple[Case, ...]


# --- 装置 7：预注册判读表失效档闸（拍板 A，文档结构闸）---


# 判定闸建在**真 Markdown 解析器**上（issue #74，2026-09-17 维护者拍板）。
#
# 为什么不再手写解析：这个闸问的是一句话的事（「判读表里有没有『没测到』这一格」），
# 手写实现却要**理解任意 Markdown**——而块级形态空间是无界的（围栏长度与 info string、
# HTML 注释与 HTML 块、引用块、缩进代码块、列表项内的围栏…）。连五轮评审每轮都能构造出
# 新反例，且**每次修法都是「为某种输入再加一个分支」**：那不是修类，是打补丁。
# 换成解析器之后，**形态空间归解析器管**，这里只走 AST。
_md = MarkdownIt("commonmark").enable("table")


def _inline_text(token: Token) -> str:
    """一条 `inline` token 的**纯文本**：走 `children`，只取带文本的节点。

    ⛔ **不要用 `token.content`**——那是 inline 的**原始 Markdown**，会同时造出假红与假绿
    （第七轮评审实测）：
    - `[没测到](url)` 以 `[` 开头 ⇒ 认不出档名（**假红**）
    - `没测到<br>` 的尾巴是 `<br>` ⇒ 看着非空其实没有判据（**假绿**）
    走 children 之后，链接的文本、强调的文本、行内代码都自然到手，
    而 `html_inline`（`<br>` 之类）不带文本、不参与——两面都对。
    """
    if not token.children:
        return token.content
    return "".join(
        ch.content for ch in token.children if ch.type in ("text", "code_inline")
    )


def _inline_after(tokens: Sequence[Token], i: int) -> str:
    """`heading_open` 之后紧跟的那条 inline 的纯文本（标题）。"""
    if i + 1 < len(tokens) and tokens[i + 1].type == "inline":
        return _inline_text(tokens[i + 1])
    return ""


def _sections_with(tokens: Sequence[Token], keyword: str = "判读") -> list[list[Token]]:
    """**全部**标题含 `keyword` 的二级至四级节（每节在同级/更高级标题处收束）。

    `keyword`：装置 7 用「判读」、装置 8 用「前提」（见 `PREMISE_SECTION_KEYWORD`）。
    ⭐ 同一份扫描两处用——分头写会在某一处漏掉「节收束」「不取第一个」这些已修的坑。

    ⚠️ **不取第一个**——与「扫全部表」同一条纪律：只取第一个时，
    「前面还有个『判读说明』节、它里面没有表」会直接报红，看不到后面真正的判读节
    （第九轮 P1-b）。**候选遍历只留一种写法：扫全部，任一满足即过。**
    """
    sections: list[list[Token]] = []
    body: list[Token] | None = None
    level = 0
    for i, token in enumerate(tokens):
        top_heading = (
            token.level == 0
            and token.type == "heading_open"
            and token.tag in ("h1", "h2", "h3", "h4")
        )
        if top_heading:
            if body is not None and int(token.tag[1]) <= level:
                sections.append(body)  # 同级或更高级标题 ⇒ 上一节收束
                body = None
            if (
                body is None
                and token.tag in ("h2", "h3", "h4")
                and keyword in _inline_after(tokens, i)
            ):
                body, level = [], int(token.tag[1])
            continue
        if body is not None:
            body.append(token)
    if body is not None:
        sections.append(body)
    return sections


def _verdict_sections(tokens: Sequence[Token]) -> list[list[Token]]:
    """判读节（装置 7 的入口，保留原名；实现见 `_sections_with`）。"""
    return _sections_with(tokens, "判读")


def _table_rows(body: Sequence[Token]) -> list[list[str]]:
    """节内**全部**表格的数据行（单元格为 inline 原文）。

    ⚠️ 不是只取第一张：节里若先有一张「变量 / 取值」表，只看第一张会给**假绿**。
    ⛔ 表头行天然分开（`thead`）——表头只写列名，不算档。
    ⛔ 行内 HTML 注释留在单元格文本里——它是**内容**不是块级构造，
    不该把整行判成「认不出的形态」（手写版正是在这里踩过假红）。
    """
    rows: list[list[str]] = []
    row: list[str] | None = None
    in_head = False
    nested = False
    for token in body:
        if token.type == "table_open":
            # ⚠️ 只认**顶层**表格：引用块 / 列表项里的表格虽然也是真表格，但更可能是
            # 「引一段例子」——宁可不认（fail-closed），别把引来的例子当成自己的判读表
            nested = token.level > 0
        elif token.type == "table_close":
            nested = False
        elif token.type == "thead_open":
            in_head = True
        elif token.type == "thead_close":
            in_head = False
        elif token.type == "tr_open":
            row = None if (in_head or nested) else []
        elif token.type == "tr_close":
            if row:
                rows.append(row)
            row = None
        elif token.type == "inline" and row is not None:
            row.append(_inline_text(token))  # 纯文本，不是 inline 原文
    return rows


def check_prereg_verdict_table(path: pathlib.Path) -> tuple[str, ...]:
    """判读表失效档闸（文档路径入口）：返回错误元组（空 = 通过）。

    两类失败要分开（姊妹技能 `check_cards.py` 同款 `_ENV_ERRORS` 白名单）：
    - **内容不对**（文件不在、缺节、缺失效档）⇒ 返回错误元组 = 检查不过；
    - **读不了**（权限/目录/非 UTF-8）⇒ 抛 `ENV_ERRORS` = **环境不对**，
      由 CLI 收成退出码 2。混成同一个码，调用方就分不出「查判据」与「修路径」。
    """
    if not path.exists():
        return (f"预注册文档不存在：{path}",)
    return check_prereg_verdict_text(path.read_text(encoding="utf-8"))


def check_prereg_verdict_text(text: str) -> tuple[str, ...]:
    """判读表失效档闸（文本入口，对照与真检查共用这一份判据）。

    判据（**不规定表格形态**，只查该有的东西在不在）：
    1. 文档含「判读」节；
    2. 节内有 Markdown 表格；
    3. 表中至少一个单元格等于**失效档槽位名**（`没测到` / `试纸失效` / `实验失效`）；
    4. 该行的其它单元格里至少有一个非空（有档无判据 = 没写）。

    ⚠️ **不许把它写成「表头必须叫某两个名字」**：本仓真实的预注册表是
    「两腿组合 → 判读」三列（如 `hypothesis-003`），套一个发明的表头格式
    会**把合格的预注册判成格式错**，报出来的还不是它真正缺的那一格。
    ⚠️ **它钉的是「这一步有没有留下痕迹」，不是「判据写得对不对」**（同 afm-hypo 闸 0）。
    漏掉「没测到」格是**文档结构错**——机器判得了；判据本身好不好，留给人。
    """
    sections = _verdict_sections(_md.parse(text))
    if not sections:
        # ⚠️ 别写「缺判读节」——文档可能确有 `### 判读` 之类，是**没定位到**，
        # 假因会把修的人引到错方向（boundary 评审 F2）
        return (
            (
                "没定位到「判读」节（要二级至四级标题，如「## 预注册判读」）"
                "——找不到就不敢说判读表齐了"
            ),
        )
    # 全部节、全部表都扫完才下结论：某一行/某一节不合格，不该把别处写全的否掉
    incomplete: str | None = None
    saw_table = False
    for body in sections:
        rows = _table_rows(body)
        if not rows:
            continue
        saw_table = True
        verdict = _slot_verdict(rows)
        if verdict is None:
            continue
        if not verdict:
            return ()  # 空元组 = 过
        incomplete = incomplete or verdict[0]
    if not saw_table:
        return ("「判读」节内没有 Markdown 表格（判读表要能逐格对照）",)
    if incomplete is not None:
        return (incomplete,)
    return (MISSING_FAILURE_SLOT_ERROR,)


def _slot_verdict(rows: Sequence[Sequence[str]]) -> tuple[str, ...] | None:
    """失效档判定：`None` = 没有；`()` = 过；否则是错误说明。

    ⚠️ **任一行合格即过**（不是「首行说了算」）：同一个失效档写了两行、
    第一行漏填判据，不该把第二行写对的那行一起否掉。
    ⛔ 表头不算档——解析器已把 `thead` 分开，这里拿到的是**数据行**。
    """
    incomplete: str | None = None
    for row in rows:
        cells = [c.strip() for c in row]
        for i, cell in enumerate(cells):
            label, tail = _slot_cell(cell)
            if label not in FAILURE_SLOT_NAMES:
                continue
            # 同一格里「档名：判据」也算写全——单列表里没有「其它单元格」可看。
            # ⚠️ tail 必须过 `_meaningful`（剥完没剩内容就不算判据）：`没测到：<零宽空格>` 的 tail 非空但**不是判据**
            # （评审 P1 实测的假绿）
            others = [c for j, c in enumerate(cells) if j != i and _meaningful(c)]
            if others or _meaningful(tail):
                return ()
            incomplete = incomplete or label
    if incomplete is not None:
        return (f"失效档「{incomplete}」那一行只有档名、没有判据（有档无判据 = 没写）",)
    return None


def check_prereg_premises(path: pathlib.Path) -> tuple[str, ...]:
    """程序前提闸（文档路径入口）：返回错误元组（空 = 通过）。

    两类失败分开，同 `check_prereg_verdict_table`：
    **内容不对**（文件不在、缺节、缺状态）⇒ 错误元组；**读不了** ⇒ `ENV_ERRORS`。
    """
    if not path.exists():
        return (f"预注册文档不存在：{path}",)
    return check_prereg_premises_text(path.read_text(encoding="utf-8"))


def check_prereg_premises_text(text: str) -> tuple[str, ...]:
    """程序前提闸（文本入口，对照与真检查**共用这一份判据**）。

    判据（**只查该有的东西在不在**；能机器判的全查，判不了的不假装）：
    1. 文档含「前提」节；
    2. 节内有可逐条对照的 Markdown 表格（顶层，至少一条数据行）。

    ⛔ **曾经还想判「每一行有没有标状态」，撤掉了——它会假红，而假红是本闸最坏的失败**：
    第一版把状态写成**闭合清单**（`已验证` / `未验证`），拿本仓**真预注册**一试就红——
    `hypothesis-022` 写的是 `未核实` / `发前已实测` / `元数据已核`，**一个都不在清单里**；
    `hypothesis-023` 是 `✅ **已验证**` + `⚠️ **未验证**`（还顺带暴露了 `_glue` 的
    `S*` / `M*` 两个类别缺口）。⇒ 「状态」的表达是**开放集合**，枚举必漏。
    ⭐ **这正是装置 7 记过的同一个坑**（它的原文：「初版写成『表头必须叫某两个名字』，
    拿本仓真实的预注册试了一次——**合格的预注册被报成格式错，是最坏的一种红**」）。
    ⭐ 教训：**别拿自己发明的清单去套真文档**——清单要么有拍板背书（如
    `FAILURE_SLOT_NAMES` 是 #59 拍板 A 定的），要么别进判据。

    ⚠️ **两条限度如实登记，不许装作没有**：
    - **判不了「每一行有没有标状态」**——见上，留给人 + 对抗评审；
    - **判不了「前提的完备性」**（该想到哪些前提）——issue #168 实例 3 就是
      「根本没想到有这个前提」，本闸**拦不住**，那次是双谱系评审拦下的。
    ⇒ 本闸的真实价值只有一件事：**逼你把前提写出来**（实例 2 缺的正是这个动作）。
    """
    sections = _sections_with(_md.parse(text), PREMISE_SECTION_KEYWORD)
    if not sections:
        return (MISSING_PREMISE_SECTION_ERROR,)
    # 任一节有表即过——同装置 7「扫全部，任一满足即过」的纪律
    for body in sections:
        if _table_rows(body):
            return ()
    return (EMPTY_PREMISE_TABLE_ERROR,)


def _meaningful(text: str) -> str:
    """这段文字里**有内容**的那部分：两端剥掉空白 / 标点 / 不可见字符。

    ⛔ **这是「算不算有内容」的唯一判定**——所有调用点都走它，别再出现第二把尺子。
    曾经有两把（一个剥空白+Cf、一个剥 P/Z+Cf），于是同一类洞在第八轮与第九轮各塌一次
    （先漏 `……`，再漏「其它格只写标点」）：**每多一处表述，就多一个必须同步、而我必然会漏的地方**
    （铁律七「唯一编码」在函数尺度上的落地）。

    ⚠️ 按 **Unicode 类别**剥，不列清单：`P*`（各类标点，含 `：` `。` `…` `-` `_` `*`）/
    `Z*`（分隔符）/ `Cf`（不可见）。**标点是开放集合，枚举必漏**（memory `parser-gate-hardening`）。
    """
    start, end = 0, len(text)
    while start < end and _glue(text[start]):
        start += 1
    while end > start and _glue(text[end - 1]):
        end -= 1
    return text[start:end]


def _glue(ch: str) -> bool:
    """两端要剥掉的「胶水」：空白 / 标点 / 分隔 / 不可见 / **符号（含 emoji）** / **组合标记**。

    ⚠️ **`S*` 与 `M*` 是补进来的两类**（issue #168 装置 8 落地时，对照连抓两次）：

    1. `S*`（符号）：档名与状态格常写成 `⚠️ **未验证**` / `✅ **已验证**`，
       而 `⚠`（`So`）/ `✅`（`So`）落在 `P`/`Z`/`Cf` 之外 ⇒ 整格认不出状态（**假红**）；
       反过来「只写一个 `✅`」的格子会被判「有内容」（**假绿**）。
    2. `M*`（组合标记）：光补 `S*` **还不够**——`⚠️` 是 `⚠`(So) + `️`(**U+FE0F, `Mn`**)，
       剥掉 `⚠` 后**卡在 `U+FE0F` 上**，整格成了 `'️ 未验证'`，照样认不出。
       ⭐ **这是对照抓出来的**：两条阴性/阳性对照同时报「有一行没有状态」，
       才暴露出补丁打了一半。

    ⭐ **两次都是「剥胶水的类别清单漏了一类」，不是某个字符的问题**——
    所以补的是**类别**，不打字符补丁（同 `_meaningful` 的纪律：按 Unicode 类别剥，不列清单）。
    """
    category = unicodedata.category(ch)
    return ch.isspace() or category[:1] in ("P", "Z", "S", "M") or category == "Cf"


def _slot_cell(cell: str, names: Sequence[str] = FAILURE_SLOT_NAMES) -> tuple[str, str]:
    """把一个单元格拆成（归一后的**槽位名**, 槽位名之后的**判据**文本）。

    `names` = **已知槽位名的闭合清单**：装置 7 传失效档名（`FAILURE_SLOT_NAMES`）、
    装置 8 传前提状态名（`PREMISE_STATUS_NAMES`）。⭐ **同一份切法两处用**——
    各写一份的话，某一处必然漏掉「槽位名 + 判据写在同一格」这类写法（铁律七）。

    为的是两种自然写法都认：`没测到`（档名独占一格，判据在别格）与
    `**没测到**：两腿读数逐位相同`（档名 + 判据写在同一格）。
    ⛔ **不许退成「单元格里出现过这三个字」**——那样正文里提一句「本发没测到差异」
    就能把整张表洗成合格。

    ⚠️ **判据是按已知槽位名切的**（白名单），**不是按分隔符枚举**：分隔符是开放集合
    （`：` / `。` / `（` / 空格…），枚举必漏（评审实测：`没测到。判据` 曾整格被当档名）；
    槽位名是闭合清单，以它为准一次收住。
    """
    text = _meaningful(cell)
    for name in names:
        if text == name:
            return name, ""
        if text.startswith(name):
            return name, _meaningful(text[len(name) :])
    return text, ""


def _slot_label(cell: str) -> str:
    """只要档名的那一半（测试与旧调用点用）。"""
    return _slot_cell(cell)[0]


def _item(name: str, result: str) -> dict[str, Any]:
    """平台 check 项的最小合法形态（`_analyze_checks` 只认 name/result/limit/value）。"""
    return {"name": name, "result": result, "limit": None, "value": None}


# ⚠️ 装置 7 的对照输入是**合成文档**（恒可跑，不依赖任何外部文件）；「拿真文档过一遍
# 闸」是 `run_all(prereg=...)` 的**真检查**，不是对照——真文档会过还是会红，开跑前并不知道。
DEVICES: tuple[Device, ...] = (
    Device(
        name="line_status",
        what="三线判读（越大越好线）：区间 vs 平台线 → pass / near / fail / unknown",
        run=lambda feed: suggest._line_status(*feed),
        cases=(
            Case("全区间不过线", (1.0, 1.2, 1.25), "fail", fires=True),
            Case("区间跨线（悬）", (1.2, 1.3, 1.25), "near", fires=True),
            Case(
                "两界皆缺（无锚，fail-closed）",
                (None, None, 1.25),
                "unknown",
                fires=True,
            ),
            Case("全区间过线", (1.3, 1.5, 1.25), "pass", fires=False),
        ),
    ),
    Device(
        name="self_corr_status",
        what="SELF_CORR 双阈值判读（越小越好）：pass / near 悬区 / fail",
        run=suggest._self_corr_status,
        cases=(
            Case("超平台线", 0.90, "fail", fires=True),
            Case("落悬区（推演误差内可能超线）", 0.69, "near", fires=True),
            Case("远低于悬区", 0.50, "pass", fires=False),
        ),
    ),
    Device(
        name="combined_verdict",
        what="整体判读 = 最差非 unknown 线；有缺线不得宣称完整过（封顶 near）",
        run=suggest._combined_verdict,
        cases=(
            Case(
                "三线含 fail",
                {"sharpe": "fail", "self_corr": "fail", "fitness": "fail"},
                "fail",
                fires=True,
            ),
            Case(
                "缺一线（不得宣称完整过）",
                {"sharpe": "pass", "fitness": "pass"},
                "near",
                fires=True,
            ),
            Case(
                "三线全过",
                {"sharpe": "pass", "self_corr": "pass", "fitness": "pass"},
                "pass",
                fires=False,
            ),
        ),
    ),
    Device(
        name="validate_gates",
        what="门槛形态闸：键形态 / 指标白名单 / 有限数值——有违规即非空错误表",
        run=lambda feed: bool(executor.validate_gates(feed)),
        cases=(
            Case("指标不在 is 白名单", {"max_bogus": 1.0}, True, fires=True),
            Case("键形态非法（缺 min_/max_）", {"sharpe": 1.25}, True, fires=True),
            Case("合法门槛", {"min_sharpe": 1.25}, False, fires=False),
        ),
    ),
    Device(
        name="gates_satisfied",
        what="门槛满足闸：指标缺失按不过处理（保守），越界不过",
        run=lambda feed: executor._gates_satisfied(*feed),
        cases=(
            Case("平台没给该指标", ({"min_sharpe": 1.25}, {}), False, fires=True),
            Case(
                "实测越界", ({"min_sharpe": 1.25}, {"sharpe": 1.0}), False, fires=True
            ),
            Case(
                "实测满足", ({"min_sharpe": 1.25}, {"sharpe": 1.4}), True, fires=False
            ),
        ),
    ),
    Device(
        name="check_items",
        what="三门之 check 门与相关性门（classify 三门口打到纯函数层）",
        run=lambda feed: tuple(executor._analyze_checks(feed)),
        cases=(
            Case(
                "非 sc 项 FAIL",
                [_item("LOW_SHARPE", "FAIL"), _item("HIGH_TURNOVER", "PASS")],
                ("failed", "not_run"),
                fires=True,
            ),
            Case(
                # check 门是**全项**与（含 sc 项），相关性门单独摘出 sc——所以
                # sc FAIL 时两门同红。初版把 check 门写成 passed，被对照当场抓出。
                "SELF_CORRELATION FAIL（两门同红，sc 单独可见）",
                [
                    _item("LOW_SHARPE", "PASS"),
                    _item(SELF_CORRELATION_CHECK, "FAIL"),
                ],
                ("failed", "failed"),
                fires=True,
            ),
            Case(
                "全项 PASS",
                [_item("LOW_SHARPE", "PASS"), _item(SELF_CORRELATION_CHECK, "PASS")],
                ("passed", "passed"),
                fires=False,
            ),
        ),
    ),
    Device(
        name="prereg_verdict_table",
        what="预注册判读表失效档闸（文档级）：缺「没测到/试纸失效/实验失效」即报错",
        run=check_prereg_verdict_text,
        cases=(
            Case(
                "缺失效档的判读表（G18/G21 同型）",
                _DOC_NO_FAILURE_SLOT,
                (MISSING_FAILURE_SLOT_ERROR,),
                fires=True,
            ),
            Case("含失效档的判读表", _DOC_WITH_FAILURE_SLOT, (), fires=False),
        ),
    ),
    Device(
        name="prereg_premise_section",
        what=(
            "预注册程序前提闸（文档级）：缺「前提」节 / 节内无可逐条对照的表 "
            "—— 任一即报错（issue #168）"
        ),
        run=check_prereg_premises_text,
        cases=(
            Case(
                "没有前提节（issue #168 实例 2 同型：断言以「事实」身份出现）",
                _DOC_PREMISE_MISSING,
                (MISSING_PREMISE_SECTION_ERROR,),
                fires=True,
            ),
            Case("合规的前提表（含未验证带豁免）", _DOC_PREMISE_OK, (), fires=False),
        ),
    ),
)


# --- 执行与判 ---


def _evaluate(device: Device) -> dict[str, Any]:
    """跑一个装置的对照集。

    三条判据（任一不成立 ⇒ 该装置 red）：
    1. **判得对**：每条实测 == 期望；
    2. **两向都有**：至少一条 `fires=True` 且至少一条 `fires=False`
       ——只测「会开火」不测「不会乱开火」的对照，挡不住恒不过的闸；
    3. **不是常数**：期望值 ≥2 种（恒过/恒不过/常数装置的机器形态）。
    """
    cases = []
    errors: list[str] = []
    for case in device.cases:
        # 装置抛异常一律记「不符期望」——**故意不把异常当开火**：对照写错
        # （喂了错参数、装置签名变了）会抛异常，那种情况必须报红而不是被
        # 当成「闸响了」。宁可假红，不可假绿。
        try:
            actual = device.run(case.feed)
            raised = None
        except Exception as exc:  # noqa: BLE001 —— 装置抛什么都记 red，不挑类型
            actual, raised = None, f"{type(exc).__name__}: {exc}"
        ok = raised is None and actual == case.expected
        cases.append(
            {
                "about": case.about,
                "fires": case.fires,
                "feed": repr(case.feed),
                "expected": repr(case.expected),
                "actual": raised if raised is not None else repr(actual),
                "ok": ok,
            }
        )
        if not ok:
            errors.append(
                f"{case.about}：期望 {case.expected!r} 实测 "
                f"{raised if raised is not None else actual!r}"
            )
    if not any(c.fires for c in device.cases):
        errors.append("缺阳性对照（没有一条期望装置开火）")
    if not any(not c.fires for c in device.cases):
        errors.append("缺阴性对照（没有一条期望装置不响）")
    distinct = len({repr(c.expected) for c in device.cases})
    if distinct < 2:
        errors.append(f"对照期望值只有 {distinct} 种——恒过/恒不过装置不会被发现")
    return {
        "name": device.name,
        "what": device.what,
        "status": "red" if errors else "green",
        "errors": errors,
        "cases": cases,
    }


def code_fingerprint(root: pathlib.Path | None = None) -> str:
    """判定装置所在代码的聚合指纹（`src/afm/**/*.py`，按相对路径排序逐个 sha256 再聚合）。

    留痕用：钉住「这次对照的是哪一版装置」——装置改了而对照没重跑，是可查的。
    ⚠️ #114 起 cli/ 是子包：必须**递归**扫（旧 `glob("*.py")` 只扫顶层，拆包后整个
    CLI 层退出指纹——双谱系同中 P0/P2）；键用相对路径（裸文件名会让
    `cli/__init__.py` 与顶层 `__init__.py` 撞键）。拆包当次指纹值跳变属预期。
    """
    pkg = (root or paths.repo_root()) / "src" / "afm"
    digest = hashlib.sha256()
    for path in sorted(pkg.rglob("*.py")):
        digest.update(path.relative_to(pkg).as_posix().encode("utf-8"))
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return f"sha256:{digest.hexdigest()}"


def run_all(
    *,
    device_list: Iterable[Device] | None = None,
    prereg: pathlib.Path | None = None,
) -> dict[str, Any]:
    """跑全部装置的对照，返回留痕字典。

    `prereg` 非空时**另外**把这份真文档过一遍**两道文档级真检查**——
    那是**真检查**，不是对照（真文档会过还是会红，开跑前并不知道），
    结果记在 `prereg_check`：装置 7（判读表失效档）+ 装置 8（程序前提）。
    ⚠️ 两道**共用同一个外壳**（顶层键仍是 `path` / `ok` / `errors`，装置 8 的错误
    并入 `errors`）——调用点 `cmd_plan.py` 据 `check["ok"]` / `check["path"]` 分支，
    改结构就要同步改它（记忆 `callsite-contract-blindspot`）。任一不过 ⇒ red。
    """
    results = [
        _evaluate(d) for d in (device_list if device_list is not None else DEVICES)
    ]
    prereg_check = None
    red = any(r["status"] == "red" for r in results)
    if prereg is not None:
        errors = (*check_prereg_verdict_table(prereg), *check_prereg_premises(prereg))
        prereg_check = {"path": str(prereg), "ok": not errors, "errors": list(errors)}
        red = red or bool(errors)
    return _trace(
        verdict="red" if red else "green",
        devices=results,
        prereg_check=prereg_check,
    )


def skipped_run(reason: str) -> dict[str, Any]:
    """`--skip-controls` 的留痕：跳过**本身**必须可见（不是静默放行）。"""
    return _trace(verdict="skipped", skipped=True, skip_reason=reason)


def _trace(
    *,
    verdict: str,
    devices: Sequence[dict[str, Any]] = (),
    skipped: bool = False,
    skip_reason: str | None = None,
    prereg_check: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """留痕字典的**唯一**构造点——两个构造器共用它，键集不会漂移。"""
    return {
        "run_at": now_rfc3339(),
        "code_fingerprint": code_fingerprint(),
        "verdict": verdict,
        "skipped": skipped,
        "skip_reason": skip_reason,
        "plan_id": None,
        "prereg_check": prereg_check,
        "devices": list(devices),
    }


def write_trace(
    run: dict[str, Any],
    *,
    root: pathlib.Path | None = None,
    plan_id: str | None = None,
) -> pathlib.Path:
    """写留痕 `state/run/controls/<YYYYMMDD-HHMMSS>.json`（**一次写成，不重写**）。

    调用点约定：`plan_id` 在**建 plan 之后**才知道，所以「一份留痕只写一次」
    是在调用方保证的（对照跑过、plan 却没建成的那几条路径不留痕——留痕的关联
    对象就是 plan）——换来的是一条纪律：**这里没有重写路径**，也就不存在
    「首写成功、回头改同一个文件」那个 `executor.py:642` 写明的截断窗口。

    两条纪律（**不能因为「本地单人 CLI」就省**——`afm controls` 实测 0.07 s 一次，
    `for c in …; do afm plan …; done` 一秒内跑好几次是常态）：

    - **占名要原子**：名字精度只到秒，同秒第二次跑若直接写会**静默覆盖**先写者
      （实测：同秒四条命令只落一份，前三次连痕迹都没有）⇒ 撞名退到 `-2`/`-3`。
    - **写内容要原子、且不跟随 symlink**：先写全 tmp 再链接，读者永远看不到半截
      JSON。防线（`O_EXCL|O_NOFOLLOW` + 发布后两条判据）收在
      `safeio.publish_no_clobber`——issue #100 之前这里是 4 份拷贝里的一份。
    """
    if plan_id is not None:
        run["plan_id"] = plan_id
    text = json.dumps(run, ensure_ascii=False, indent=2, sort_keys=True)
    # run_at 是 RFC3339 秒级（storage.now_rfc3339）：20260916T145118Z → 20260916-145118
    stamp = run["run_at"].removesuffix("Z").replace("-", "").replace(":", "")
    directory = paths.controls_dir(root)
    data = text.encode("utf-8")
    # ⚠️ 每轮重写 tmp（旧实现写一次、试 99 个名）：最坏 99 次写同样几 KB 的 JSON，
    # 可忽略；换来的是每次尝试都是**新随机名 + 新 inode**，安全面更宽。
    for suffix in ("", *(f"-{n}" for n in range(2, 100))):
        candidate = directory / f"{stamp.replace('T', '-')}{suffix}.json"
        if safeio.publish_no_clobber(candidate, data):
            return candidate
    raise OSError(f"同一秒内留痕超过 99 份：{directory}——目录是不该清一清了？")


def render(run: dict[str, Any]) -> str:
    """终端逐装置一行；红时逐条列出不符。"""
    if run["skipped"]:
        return f"判定装置对照：已跳过（{run['skip_reason']}）"
    lines = [
        f"判定装置对照：{len(run['devices'])} 个装置 · 代码指纹 {run['code_fingerprint']}"
    ]
    for dev in run["devices"]:
        mark = "✅" if dev["status"] == "green" else "❌"
        kinds = "".join("+" if c["fires"] else "-" for c in dev["cases"])
        lines.append(f"  {mark} {dev['name']:<22} {len(dev['cases'])} 条对照 [{kinds}]")
        for err in dev["errors"]:
            lines.append(f"       {err}")
    check = run.get("prereg_check")
    if check is None:
        lines.append(
            "  ⚠️  未传 --prereg：真预注册文档没跑"
            "（装置 7 判读表 / 装置 8 程序前提，两道文档闸都只跑了各自的对照）"
        )
    elif check["ok"]:
        lines.append(f"  ✅ 真文档过闸：{check['path']}")
    else:
        lines.append(f"  ❌ 真文档不过闸：{check['path']}")
        lines.extend(f"       {e}" for e in check["errors"])
    lines.append(f"结论：{run['verdict']}")
    return "\n".join(lines)


# --- 框架自己的阳性对照（--selftest）---
#
# ⚠️ 这里测的是**框架**会不会开火，不是装置对不对。用合成假装置**故意造出**
# 恒过 / 恒不过 / 常数三种坏形态，框架必须报红；再用一个正常假装置确认框架
# 不会乱报红（**只测坏例的话，「见谁都报红」的框架会满分通过**——afm-hypo 先例）。


def _fake(name: str, run: Callable[[Any], Any], cases: tuple[Case, ...]) -> Device:
    return Device(name=name, what="合成假装置（selftest 专用）", run=run, cases=cases)


_SHAPE_CASES = (
    Case("必须开火", "x", "fire", fires=True),
    Case("必须不响", "x", "quiet", fires=False),
)

_SELFTEST_SHAPES: tuple[tuple[str, Device, str], ...] = (
    (
        "恒过装置（永远返回不响值）",
        _fake("always_pass", lambda _f: "quiet", _SHAPE_CASES),
        "red",
    ),
    (
        "恒不过装置（永远返回开火值）",
        _fake("always_fail", lambda _f: "fire", _SHAPE_CASES),
        "red",
    ),
    (
        "常数装置（两向期望值相同——恒过/恒不过的机器形态）",
        _fake(
            "constant",
            lambda _f: "quiet",
            (
                Case("必须不响", "x", "quiet", fires=False),
                Case("也必须不响", "y", "quiet", fires=False),
            ),
        ),
        "red",
    ),
    (
        "正常装置（两向都对）",
        _fake(
            "well_formed",
            lambda f: "fire" if f == "x" else "quiet",
            (
                Case("必须开火", "x", "fire", fires=True),
                Case("必须不响", "y", "quiet", fires=False),
            ),
        ),
        "green",
    ),
)

_SELFTEST_DOCS: tuple[tuple[str, str, bool], ...] = (
    (
        "缺失效档的判读表",
        "## 判读\n\n| 档 | 判据 |\n|---|---|\n| 降下来 | 集中度降 >50% |\n| 没降下来 | 集中度不动 |\n",
        True,
    ),
    (
        "真实表格形态 + 失效档（判据不许耦合表头名）",
        (
            "## 预注册判读\n\n| A 腿 | B 腿 | 判读 |\n|---|---|---|\n"
            "| 正 | 负 | H3 获证 |\n| 逐位相同 | 逐位相同 | **没测到**：实验失效 |\n"
        ),
        False,
    ),
    (
        "含失效档的判读表",
        (
            "## 判读\n\n| 档 | 判据 |\n|---|---|\n| 降下来 | 集中度降 >50% |\n"
            "| 没降下来 | 集中度不动 |\n| 没测到 | 两腿读数逐位相同 |\n"
        ),
        False,
    ),
    (
        "无判读节",
        "## 别的节\n\n正文。\n",
        True,
    ),
    (
        "有失效档但判据为空",
        "## 判读\n\n| 档 | 判据 |\n|---|---|\n| 没测到 |  |\n",
        True,
    ),
)


def run_selftest(tmpdir: pathlib.Path) -> tuple[bool, list[str]]:
    """框架自己的阳性对照。返回 (是否全过, 失败说明)。

    ⚠️ 走**合成 fixture**，不读 gitignored 运行态——所以它能进 CI（afm-hypo 先例）。
    """
    failures: list[str] = []
    for label, device, expected in _SELFTEST_SHAPES:
        verdict = run_all(device_list=(device,))["verdict"]
        if verdict != expected:
            failures.append(f"{label}：框架报 {verdict}，期望 {expected}")
    for index, (label, text, should_fail) in enumerate(_SELFTEST_DOCS):
        doc = tmpdir / f"prereg-{index}.md"
        doc.write_text(text, encoding="utf-8")
        got = bool(check_prereg_verdict_table(doc))
        if got != should_fail:
            failures.append(
                f"判读表闸「{label}」：报 {'红' if got else '绿'}，期望"
                f" {'红' if should_fail else '绿'}"
            )
    return (not failures, failures)
