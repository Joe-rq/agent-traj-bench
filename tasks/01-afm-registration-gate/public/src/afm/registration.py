"""候选登记的**判据层**（issue #176 PR1）——CLI 编排在 `cli/cmd_candidate.py`。

为什么单独一个模块：这一层是**纯判据**（切 token / 核字段真实性 / 读台账建去重索引 /
判等价），那边是编排与报告。分开的理由与 `cards.py` 从 `check_cards.py` 上提同源——
**判据要有唯一住处，CLI 只是它的一个入口**；顺带也让 600 行硬上限不必靠豁免绕开
（`scripts/check-structure.sh` 的 `LINE_HARD`，新文件进豁免名单是坏味道）。

⛔ 本模块**不 print、不 argparse、不写盘**——输出纪律与退出码归 CLI 层。
"""

import dataclasses
import pathlib
import re
import sqlite3

from . import candidates, design_space, identity, paths, suggest

# 数字字面量的**单源**在 `design_space._NUMBER`（`0.5` / `.5` / `1e-3` / `1.05e-3`）——
# 这里借它把数值剥掉再切 token。不剥的话 `1e-3*X` 会切出一个 token `e`，
# 落进「字段池查无此 token」的桶里 ⇒ **合法表达式被误拒**（本仓自己就写过
# `x>1e-3*adv20` 这个形态；两谱系评审同点）。
# ⚠️ 前置 `(?<![A-Za-z0-9_])` 不能省：字段名里有数字（`pv13_1l_scibr`），
# 裸剥会把 `pv13_1l_scibr` 剁成 `pv_l_scibr` —— 反而造出幻觉字段。
_NUMBER_STRIP_RE = re.compile(rf"(?<![A-Za-z0-9_]){design_space._NUMBER}")

# 标识符：**一条正则取两样**——`group(2)` 非空即「紧跟 `(`」，也就是函数名。
# 判据只有一条：**FastExpr 里字段从不被调用**（`ts_rank(X, 63)`、`abs(b)`、
# `vec_avg(x)` 都是调用；`X`、`industry`、`vwap` 都不是）。这条判据让本层
# **不必在仓里存第二份算子白名单**（正本是 `design_space._OP`），也就没有
# 「平台新算子没进白名单 ⇒ 合法表达式被误拒」这一类假阴性。
#
# ⚠️ 与 `cards.FIELD_TOKEN_RE` 看似同族、实为**不同问题**：那套从卡文的反引号
# 里抽字段（`TOKEN_ALLOWLIST` + 长度阈值），输入是散文；这套从表达式原文抽，
# 输入是代码——代码有「调用」这个语法信号，散文没有。不合并，各有各的正本。
_IDENT_CALL_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(\s*\()?")

# 未知 token 的**上报上限**：够定位一次字段拼写错，又不至于把误指到的文档
# （笔记/二进制）里的词成片倒进终端。超限就**只报计数**——"超过 5 个陌生词"
# 本身就是「这不是一条表达式」的信号，逐个列出反而成了私有内容的出口
# （两谱系评审共识；`candidates.load_candidate` 为同一不变式做过同款加固）。
UNKNOWN_REPORT_MAX = 5


def split_identifiers(expression: str) -> tuple[list[str], list[str]]:
    """切 (字段位 token, 函数名 token)。

    先剥数字字面量（见 `_NUMBER_STRIP_RE` 的两条理由），再按「紧跟 `(`」
    一条判据分流。一次 `finditer` 取两样，不切片（切片是 O(n²)：每个 token
    复制一次尾巴，1M 字符的输入会卡几十秒）。
    """
    fields: list[str] = []
    calls: list[str] = []
    for match in _IDENT_CALL_RE.finditer(_NUMBER_STRIP_RE.sub(" ", expression)):
        (calls if match.group(2) else fields).append(match.group(1))
    return fields, calls


def check_fields(
    expression: str, by_id: dict
) -> tuple[list[str], list[str], list[str], int]:
    """字段核验 → (不在池的 token, 在池的字段, 其中的 GROUP 型, 字段位 token 数)。

    `and` / `or` / `not` 先剔——它们是表达式保留字、不是字段名
    （正本 `design_space._RESERVED_WORDS`）；不剔会把合法的复合条件写法
    误报成幻觉字段。

    ⚠️ 报「不在池的 token」时**必须限长**（上限归 `UNKNOWN_REPORT_MAX`）：
    `--expr-file` 误指到一篇笔记/二进制时，那份文本里全部不在字段池的 ASCII 词
    都会被列出来——错误消息成了私有内容的出口（`candidates.load_candidate`
    为同一不变式专门做过「只报行列号、不回显 YAML 片段」的加固）。
    """
    fields, _calls = split_identifiers(expression)
    fields = [t for t in fields if t not in design_space._RESERVED_WORDS]
    unknown = sorted({t for t in fields if t not in by_id})
    known = sorted({t for t in fields if t in by_id})
    groups = [t for t in known if by_id[t].type == "GROUP"]
    return unknown, known, groups, len(fields)


@dataclasses.dataclass(frozen=True)
class Registered:
    """一条已登记候选的去重投影（**不含表达式原文**——消息里只回 id）。"""

    candidate_id: str
    #: `identity.normalize_expression` 的结果：**算 candidate_id 的那份**归一化
    id_norm: str


def registered_expressions(
    db_path: pathlib.Path,
) -> tuple[dict[tuple[str, str], Registered], int]:
    """已登记候选的去重索引：→ ({(归一化表达式, settings 键): Registered}, 读不回的条数)。

    与 `design_space.collect_known_expressions` 读**同一张表、同一套宽松身份纪律**
    （身份算法可能已演进 ⇒ `verify_identity=False`；文件哈希不符即跳过）——那份
    只回 set（建议器够用），这里多要两样：candidate_id（撞车时指着说「撞的是哪
    一条」）与 **identity 归一化形**（见下）。

    ⚠️ **仓里有两份 `normalize_expression`**，本函数**两份都要**，缺一不可：
    - `design_space` 版（逗号/括号/除号贴靠）= 去重与解析的口径；
    - `identity` 版（只折空白）= 算 `candidate_id` 的口径。
    两者**不等价**：`ts_rank(x , 63)` 与 `ts_rank(x, 63)` 在 ds 版下是同一条，
    在 identity 版下**不是**——于是同一条表达式会有两个 candidate_id。
    评审（codex）实证：只查 ds 版会让「换个空白写法再登记一次」直接穿透，
    白白多出一条等价候选。本函数把两份都带出来，判定在 `collision()` 做。

    ⚠️ settings 进键：同一表达式换 settings 是**合法的新实验**，不重复。

    ⚠️ 连接走 **`paths.connect_ro`**（只读，与 `collect_known_expressions` 同款）：
    本函数只读，不该持有可写连接——CLI 的 `--dry-run` 承诺「只核不写」，可写
    连接上任何一条语句（含 `init_schema` 的迁移）都会把那个承诺变成假的。
    `ORDER BY candidate_id` 只为让上报的撞车对象**确定**（无序 SELECT 会让
    同一份台账在不同轮次报出不同的 id）。

    ⚠️ 返回值第二项是**读不回的条数**：那几条不进索引 ⇒ 去重覆盖有洞。
    调用方必须在报告里说出来（静默跳过 = 去重保护悄悄缩水）。
    """
    out: dict[tuple[str, str], Registered] = {}
    conn = paths.connect_ro(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT candidate_id, file_ref, file_sha256 FROM candidates"
            " ORDER BY candidate_id"
        ).fetchall()
    finally:
        conn.close()
    skipped = 0
    for row in rows:
        try:
            path = pathlib.Path(row["file_ref"])
            doc = candidates.load_candidate(path, verify_identity=False)
            # 哈希校验走 candidates 的公开单一入口（与登记时写进台账的算法同源）
            if candidates.candidate_file_sha256(path) != row["file_sha256"]:
                raise ValueError("文件内容与登记时哈希不符")
            key = (
                design_space.normalize_expression(doc["expression"]),
                identity.canonical_json(
                    identity.normalize_settings(doc["sim_settings"])
                ),
            )
            entry = Registered(
                candidate_id=row["candidate_id"],
                id_norm=identity.normalize_expression(doc["expression"]),
            )
        except (OSError, ValueError, KeyError, TypeError):
            skipped += 1
            continue
        out.setdefault(key, entry)
    return out, skipped


@dataclasses.dataclass(frozen=True)
class Verdict:
    """一次等价判定的结果。`candidate_id is None` = 放行。"""

    candidate_id: str | None
    why: str
    #: 是否命中**同一个 (表达式, settings)**——报告里要如实区分「同一条（落盘幂等）」
    #: 与「压根没登记过」
    exact: bool


def collision(
    expression: str,
    settings: dict,
    registered: dict[tuple[str, str], Registered],
) -> Verdict:
    """等价撞车判定：→ `Verdict`（`candidate_id is None` 即放行）。

    三条路，按「先具体后抽象」排：
    ① 同 (ds 归一化形, settings) 命中，且 **identity 归一化形不同** ——
       **同一条表达式换了空白写法**（`x , 63` vs `x,63`）：ds 版认它是同一条、
       id 版认它是两条 ⇒ 会多出一条等价候选。**拒**。
    ② 同 (ds 归一化形, settings) 命中且 identity 形也相同 —— 同一个
       `candidate_id`，落盘会幂等。**放行**（不在这里拦，让台账去幂等）。
    ③ 未命中 ⇒ 查**规范形双向**：已登记的 101/104 条出自生成器（写的就是规范形），
       而新表达式是人/Skill 写的自然文本——只查一向恰好漏掉最常见的那一向。

    ⚠️ 规范形那一支只覆盖「单组件 · 无显式权重」+ 本地解析器认得的形态
    （`suggest.expand_known_forms` 的实现取舍）——多组件 / 带权重 / 未覆盖形态
    **不在其内**。报告里必须写出这条覆盖限度，别让它长得像全量闸。

    ⚠️ **本判定的性质是 advisory，不是硬闸**：判定用的是一次读，写落在
    `Store.register_candidate` 自己的事务里，两者之间没有共同锁。串行使用（常态）
    下它就是硬闸；两个登记进程并发、且提交的是等价而文本不同的一对时，两边都
    可能读到旧集合而双放行（文本逐字相同时无妨——内容寻址让第二次落成幂等）。
    调用方**不宣称它拦得住并发**——当硬闸读会高估覆盖。
    """
    known_ds = {key[0] for key in registered}
    settings_key = identity.canonical_json(identity.normalize_settings(settings))
    norm = design_space.normalize_expression(expression)
    id_norm = identity.normalize_expression(expression)

    entry = registered.get((norm, settings_key))
    if entry is not None:
        if entry.id_norm != id_norm:
            return Verdict(
                entry.candidate_id,
                "同一表达式换了空白写法（会算出另一个 candidate_id）",
                exact=False,
            )
        return Verdict(None, "同一条，落盘幂等", exact=True)
    expanded = suggest.expand_known_forms(known_ds)
    if norm in expanded:
        # ⚠️ 这里**只有找到真·规范形撞车才算撞**：`norm in expanded` 也包含
        # 「新式的文本恰好等于某条已登记的 norm」——那一种是**同一表达式换
        # settings**（上面 `entry` 为 None 正是因为 settings 键不同），不该拒。
        # 逐条扫完一无所获就返回 None 让流程继续。
        hit = _locate_canonical_collision(norm, registered)
        if hit:
            return Verdict(hit, "与已登记候选规范形相同", exact=False)
        # 原文命中、非规范形撞车 ⇒ 同一表达式换 settings 的合法新实验
        return Verdict(None, "同一条，换 settings 的新实验", exact=True)
    mirrors = _canonical_forms(norm) & known_ds
    if mirrors:
        return Verdict(
            _id_of_ds_norm(registered, min(mirrors)),
            "与已登记候选规范形相同",
            exact=False,
        )
    return Verdict(None, "未命中", exact=False)


def expanded_coverage(expression: str) -> set[str]:
    """表达式的**规范形**（不含自身）；解析不了即空集（判不了的不猜）。

    单源在 `suggest.expand_known_forms`——它同时是建议器判「这条是不是新的」的
    口径；重复核验与它同源，才不会出现「建议器认得、登记口认不得」的分叉。
    """
    return suggest.expand_known_forms({expression}) - {expression}


_canonical_forms = expanded_coverage  # 旧名，保留给本模块内的短调用


def _id_of_ds_norm(registered: dict[tuple[str, str], Registered], ds_norm: str) -> str:
    """按 ds 归一化形查一条已登记候选的 candidate_id（撞车路径专用，O(n)）。"""
    for (existing, _settings), entry in registered.items():
        if existing == ds_norm:
            return entry.candidate_id
    return "（未定位到来源，见 state/run/candidates/）"


def _locate_canonical_collision(
    norm: str, registered: dict[tuple[str, str], Registered]
) -> str | None:
    """找出「谁的规范形 = norm」的那条已登记候选，回它的 candidate_id；没有则 None。

    只报 ID 不回显表达式：撞车消息也要守私有边界。逐条展开是**只在撞车路径**
    上走的一次 O(n) 扫描（n = 已登记候选数），不在主路径上。
    """
    for (existing, _settings), entry in registered.items():
        if existing == norm:  # 原文命中：换 settings 的合法实验，不是规范形撞车
            continue
        if norm in _canonical_forms(existing):
            return entry.candidate_id
    return None
