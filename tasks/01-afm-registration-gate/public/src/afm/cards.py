"""机制假设卡的结构与解析（issue #73 起从 `skills/afm-hypo/check_cards.py` 上提）。

**只放「卡是什么」**：栏位契约、切卡/切栏正则、`Card` 与 `parse_cards`。
**不放「闸怎么判」**——判「对不对」的九道闸留在 `skills/afm-hypo/check_cards.py`，
判「好不好」留给人 + 对抗评审（三层验证的后两层）。

为什么上提：`afm-triage`（issue #73）与 `afm-hypo`（issue #72）都要读同一批卡。
留着两份解析器就是两份真相（铁律七）——卡的结构一变，两份各漂各的。

⚠️ **行内注释是血泪记录，搬移时逐字保留**：它们记的是这里为什么长这样
（静默错解、残片读取、被证伪的判据），删掉就等于让下一个改它的人重踩一遍。
"""

from __future__ import annotations

import re

# ---- 卡的结构（与 skills/afm-hypo/SKILL.md 的十栏一一对应）----

REQUIRED = [
    "机制",
    "字段清单",
    "字段与时点",
    "预期方向",
    "对立解释",
    "区分性预测",
    "基准与处理组",
    "判据",
    "停止条件",
    "结果如何改变下一轮",
]

DP_KEYS = ["if_focal_true", "if_rival_true", "observation_that_separates"]

CARD_RE = re.compile(r"^##\s*卡\s*(\d+)\s*[·:：]?\s*(.*)$")
# 「像卡标题但级别不对」的探测（`### 卡 2` / `# 卡 2`）——只用来发警告，不放宽 CARD_RE
# 任何以「卡」开头的标题（含 `### 卡 2` / `## 卡片说明`）——`\b` 在中文里不成立，
# 用 `\s*卡` 才拦得住「## 卡片说明」这类静默截断整卡的写法（评审 B 第五轮 P3）
CARDLIKE_RE = re.compile(r"^#+\s*卡")
# 「像栏目标题但格式不符」的探测（`- **对立解释**（标注）：`）——只用来发警告
SECTIONLIKE_RE = re.compile(r"^-\s*\*\*")
SECTION_RE = re.compile(r"^-\s*\*\*(.+?)\*\*\s*[:：]\s*(.*)$")
RIVAL_RE = re.compile(r"^\s+\d+[.、)]\s*\*\*(.+?)\*\*\s*[:：]\s*(.*)$")
DP_RE = re.compile(r"^\s+-\s*`(\w+)`\s*[:：]\s*(.*)$")
FIELD_RE = re.compile(r"`([^`]+)`")
WS_RE = re.compile(r"\s+")
# 从反引号内容里**切出**候选标识符（闸 4b：整段跳过 → 切开逐段判）。
# ⚠️ 这里曾有一个 `_FIELDISH_RE`（整段匹配样式），切开后它成了**死代码**却被注释
# 引作「入闸条件」——评审 P3 指出后已删。
FIELD_TOKEN_RE = re.compile(r"[a-z][a-z0-9_]*")
# 这么长的 snake_case 一定是字段 ID（平台字段名普遍很长），不可能是算子或关键词
OBVIOUS_FIELD_LEN = 12
# 反引号里合法但**不是字段**的标识符（闸 4b 的允许清单）
TOKEN_ALLOWLIST = frozenset(
    {
        *DP_KEYS,
        "vec_avg",  # 平台聚合算子（VECTOR 字段入场用）
        # 以下是字段池的元数据键名（只列 snake_case——camelCase 形态本就切不出，
        # 列在这里是永远到不了判定的死条目，评审 P3 已删）
        "description",
        "coverage",
        "user_count",
        "alpha_count",
        "dataset_name",
        "subcategory_name",
        "date_created",
        "date_coverage",
    }
)


class Card:
    """一张卡：标题 + 栏目名 → 行列表。"""

    def __init__(self, number: str, title: str, line_no: int) -> None:
        self.number = number
        self.title = title.strip()
        self.line_no = line_no
        self.sections: dict[str, list[str]] = {}

    @property
    def name(self) -> str:
        return f"卡 {self.number} · {self.title}" if self.title else f"卡 {self.number}"

    def text(self, key: str) -> str:
        return "\n".join(self.sections.get(key, [])).strip()

    def full_text(self) -> str:
        """本卡的全部栏目正文（闸 6 要在卡的范围内比对，不能拿整份文件）。"""
        return "\n".join("\n".join(v) for v in self.sections.values())

    def rivals(self) -> list[tuple[str, str]]:
        """对立解释的 (名, 正文) 列表。"""
        out: list[tuple[str, str]] = []
        for line in self.sections.get("对立解释", []):
            m = RIVAL_RE.match(line)
            if m:
                out.append((m.group(1).strip(), m.group(2).strip()))
        return out

    def predictions(self) -> dict[str, str]:
        """区分性预测的三个键 → 正文（**含缩进续行**）。

        ⚠️ 第二版修的一处**残片读取**：初版只取匹配 `DP_RE` 的那一行，
        **续行全部丢掉**——而观测恰好常写在续行里（「· 对 rival 1：…」），
        于是下游拿到的是个残片（评审 B 第五轮）。
        """
        out: dict[str, str] = {}
        cur: str | None = None
        for line in self.sections.get("区分性预测", []):
            m = DP_RE.match(line)
            if m:
                cur = m.group(1)
                out[cur] = m.group(2).strip()
                continue
            if cur is not None and line.strip() and not line.strip().startswith("- **"):
                out[cur] = (out[cur] + "\n" + line.rstrip()).strip()
        return out

    def fields(self) -> list[str]:
        """字段清单栏里的反引号 token（顺序去重）。"""
        seen: list[str] = []
        for token in FIELD_RE.findall(self.text("字段清单")):
            token = token.strip()
            if token and token not in seen:
                seen.append(token)
        return seen


def card_key(card: dict) -> str:
    """卡的唯一键：`<卡文件 stem>#<卡号>`（**单源**，cli / 渲染 / 落库共用一份）。

    ⚠️ 不是装饰：001 与 002 的卡号**各自从 1 开始**（两张「卡 1」），
    单靠 number 做键会把两批卡对错。`key` 缺位时退回 number（合成坏卡这类单卡产物）。
    ⚠️ 它曾**两份**（`cli._card_key` 与 `triage.render_shortlist.key_of`，注释互相指认
    「同另一个」）——铁律七：同样的内容只留一份。哪天真给其中一份加个回退，
    产物里的键与渲染用的键就会悄悄分叉。
    """
    return str(card.get("key") or card.get("number"))


def parse_cards(text: str) -> tuple[list[Card], list[str]]:
    """按 `## 卡 N · 名称` 切卡、按 `- **栏目**：` 切栏。

    返回 (卡列表, 解析警告)。卡在下个标题处结束（如 001 末尾的「筛选建议」不是卡）。

    ⚠️ 两条**静默错解**已被评审指出（P3-5），这里各堵一道：
    - 同栏目名出现两次**追加而不覆盖**——原先的覆盖语义会把前一条静默吃掉；
    - 非 `##` 的卡标题变体（如 `### 卡 2`）**记警告**——原先它既不匹配 CARD_RE
      也不满足 `startswith("## ")`，会被当成上一张卡的续行，整张卡被吞掉且无任何信号。
    """
    cards: list[Card] = []
    warnings: list[str] = []
    cur: Card | None = None
    key: str | None = None
    for n, line in enumerate(text.splitlines(), start=1):
        m = CARD_RE.match(line)
        if m:
            cur = Card(m.group(1), m.group(2), n)
            cards.append(cur)
            key = None
            continue
        if line.startswith("#"):
            if CARDLIKE_RE.match(line):
                warnings.append(
                    f"第 {n} 行 `{line.strip()[:40]}` 像卡标题但不是 "
                    "`## 卡 N · 名称`——本行起的内容未计入任何卡"
                )
            cur = None
            key = None
            continue
        if cur is None:
            continue
        m = SECTION_RE.match(line)
        if m:
            key = m.group(1).strip()
            cur.sections.setdefault(key, [])
            if m.group(2).strip():
                cur.sections[key].append(m.group(2))
            continue
        if SECTIONLIKE_RE.match(line):
            # 形如 `- **xxx**（标注）：…` 的行——不是合法栏目标题，原先**静默并入上一栏**，
            # 作者只会看到「某栏缺了/串了」而不知原因（评审 P3）。这里改记警告。
            warnings.append(
                f"第 {n} 行 `{line.strip()[:40]}` 像栏目标题但格式不符——"
                "加粗后须**直接**跟冒号（`- **栏目名**：`），标注写进正文首行。本行已并入上一栏"
            )
            # 不 continue：它确实应当是上一栏的内容
        if key is not None and line.strip():
            cur.sections[key].append(line)
    return cards, warnings


# 短标识符的下限：6–11 字符的 token 里，算子、关键词与真字段长得一样，机器分不出
SHORT_TOKEN_MIN = 6


def bare_field_tokens(text: str) -> list[str]:
    """**反引号之外**看起来像字段 ID 的长标识符。

    ⚠️ 由来（评审 A）：`iter_field_tokens` 只扫反引号内容 ⇒ `needs` 里**裸写**的
    字段名（`"needs": "ghost_field_xxx"`）完全不进核验，幻觉字段就这么漏过去了。
    这里只**报出来**（落 note）不判红：中文正文里出现长英文词是常见的，
    机器分不出那是字段还是叙述。
    """
    stripped = FIELD_RE.sub(" ", text)  # 去掉反引号内容，只留外面的
    return [t for t in FIELD_TOKEN_RE.findall(stripped) if len(t) >= OBVIOUS_FIELD_LEN]


def iter_field_tokens(text: str):
    """扫一段 markdown 里**疑似字段 ID** 的反引号 token（单源，afm-hypo 与 afm-triage 共用）。

    ⚠️ **入参是含反引号的 markdown 文本**（本函数自己会切 span）——
    传「已经剥掉反引号的内容」会**恒返回空**（内部的 `FIELD_RE` 匹配不到）。
    这条契约在 2026-09-17 的单源化里被踩过一次：调用方先 `FIELD_RE.findall` 再喂进来，
    于是「needs 字段核对」整条判据静默空转。**改调用方式时先读这一行。**

    判据（每一条都有来历，见 `skills/afm-hypo/check_cards.py` 的闸 4b 注释）：
    - 反引号 span 按非标识符字符**切开**逐段判——整段跳过会漏掉复合表达式里的字段
    - `TOKEN_ALLOWLIST` 里的是算子与元数据键，不是字段 ⇒ 跳过
    - **尾下划线**（`forward_price_{10..1080}` / `accumulated_*`）是**通配前缀**，
      一个 token 表达一族字段，不是幻觉 ⇒ 跳过
    - `< SHORT_TOKEN_MIN` 的整个丢弃（`rank` 这类算子与关键词都长这样，判不了）
    - `SHORT_TOKEN_MIN ≤ len < OBVIOUS_FIELD_LEN` 的**留给调用方**按需处理：
      闸 4b 落 note（可见不报红），triage 直接不收（落「未核对」而不是「不存在」）

    ⚠️ 本次单源化的由来（issue #73 评审 P2）：同一套抽取规则曾**各写一份**
    （闸 4b / `evidence` 的 `referenced_fields` / `finalize` 的 `needs` 核对），
    于是**同一个 token 在三处得到「红 / note / 静默」三种结论**。
    """
    for span in FIELD_RE.findall(text):
        for tok in FIELD_TOKEN_RE.findall(span):
            if tok in TOKEN_ALLOWLIST or tok.endswith("_"):
                continue
            if len(tok) < SHORT_TOKEN_MIN:
                continue
            yield tok
