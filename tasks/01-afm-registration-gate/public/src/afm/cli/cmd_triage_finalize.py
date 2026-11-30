"""假设筛选落盘命令族：triage finalize / init-rubric / selftest 与排序视图重建（issue #114 拆自 cli.py）。"""

import argparse
import hashlib
import json
import math
import pathlib
import sys

from .. import paths, safeio
from ..cards import OBVIOUS_FIELD_LEN, bare_field_tokens, iter_field_tokens
from ..storage import now_rfc3339
from ._shared import (
    _card_key,
    _default_triage_dir,
    _guard_out_path,
    _triage_sensitive_paths,
)


def _triage_rank_key(s):
    """**复刻** `suggest.suggest` 的最终排序键（suggest.py:1577-1591）。

    ⚠️ 复刻而非调用：生产不导出 `ranked`（只返回截断的 top/rejected）。
    复刻的代价用「核心断言」兑付——见 `_rebuild_ranked` 的 docstring。
    """
    from .. import suggest

    return (
        -s.sort_key[0],
        -s.sort_key[1],
        suggest._kind_order(s.kind),
        0 if s.origin == suggest.ORIGIN_LEDGER else 1,
        0 if s.title.startswith(suggest.VEC_AGG_PREFIX) else 1,
        s.title,
    )


def _rebuild_ranked(agg, *, external_fields, external_vector_fields, known):
    """重建 `suggest()` 内部的 `ranked` **全量视图**（含被 top-N 截掉的那些）。

    为什么要重建：验收 2 要统计的是「池子里多少候选的顺序由 tie-breaker 决定」，
    而 `suggest()` 只返回截断后的 top/rejected——观测面太小（field 路线全被截在
    top-N 之外，而那正是同分的大头）。

    ⚠️ **与内部实现耦合是已知代价**，用核心断言兑付（见 `_assert_view_matches`）：
    一旦 `suggest()` 的三路线或排序键漂移，断言当场报红 exit 2，而不是安静地
    给出一份按旧规则算出来的比例。
    """
    from .. import suggest

    notes: list[str] = []
    families = suggest._families(agg)
    by_field = suggest._rows_by_field(agg)
    forbidden = suggest._forbidden_cells(by_field)
    pool = (
        suggest._window_candidates(families, forbidden, notes)
        + suggest._mixture_candidate(agg, notes)
        + suggest._field_candidates(
            by_field,
            families,
            forbidden,
            notes,
            external_fields=external_fields,
            external_vector_fields=external_vector_fields,
        )
    )
    if known is not None:
        pool = [
            s for s in pool if suggest.normalize_expression(s.expression) not in known
        ]
    return sorted(pool, key=_triage_rank_key)


def _assert_view_matches(ranked, result) -> str | None:
    """核心断言：重建的视图必须与生产输出的 top **一致**（不然比例是假的）。

    返回 None 表示一致；否则返回一句人话（调用方按 exit 2 处理）。

    ⚠️ **已知限度（如实登记，评审 P2 指出）**：生产只导出截断后的 top/rejected，
    **不导出完整候选池**⇒ 这里比得到的最强形式就是「top 全部命中 + 位置单调 +
    身份（title/verdict/sharpe）一致」。**比不了「池里少了某条非 top 候选」**——
    要根治得让 `suggest` 暴露完整池，那是另一个 PR。
    """
    if len(ranked) < len(result.top):
        return (
            f"重建的候选池（{len(ranked)} 条）比生产的 top（{len(result.top)} 条）还小"
            "——三路线明显漂移"
        )
    pos = {s.title: i for i, s in enumerate(ranked)}
    missing = [s.title for s in result.top if s.title not in pos]
    if missing:
        return (
            f"重建的候选池与生产不一致：top-{len(result.top)} 里 {len(missing)} 条"
            f"不在重建视图里（如 {missing[0][:40]}）——三路线已漂移，比例不可信"
        )
    # 身份比对不只看标题在不在：判读与 sharpe 区间也要对上（同名的两条候选是不同的东西）
    for s in result.top:
        mine = ranked[pos[s.title]]
        if (mine.verdict, mine.sharpe_est) != (s.verdict, s.sharpe_est):
            return (
                f"重建视图里 `{s.title[:40]}` 的身份与生产不符"
                f"（判读/区间：{mine.verdict},{mine.sharpe_est} vs {s.verdict},{s.sharpe_est}）"
            )
    positions = [pos[s.title] for s in result.top]
    if positions != sorted(positions):
        return "重建的排序与生产不一致——排序键已漂移，比例不可信"
    return None


def _triage_finalize(args: argparse.Namespace) -> int:
    """校验判据层产物（scores.json）→ 写 manifest + 渲染 shortlist.md。

    ⚠️ **阻断级问题一律不落盘**（类 D）：校验不过时留下一份「自称合格」的名单，
    比什么都不留更坏——下游只看目录不看退出码。所以 problems 非空 ⇒ stderr 逐条
    打印 + exit 1，**产物目录一个字节都不写**。
    """
    import os

    from .. import triage

    scores_path = pathlib.Path(args.scores)
    try:
        payload = json.loads(scores_path.read_text(encoding="utf-8"))
    except paths.ENV_ERRORS as exc:
        print(f"scores.json 读不了：{exc}", file=sys.stderr)
        return 2

    problems: list[str] = []
    # ---- 输入契约：**声明式 schema**（表在 `triage.SCORES_SCHEMA`）----
    # ⛔ 这一段此前是**逐个字段写 isinstance**——每发现一种坏输入就加一个分支，
    # 那是打补丁（评审连报两轮同一类）。换成表之后：**加一个字段 = 加一行声明**。
    # 分工：**结构**不对 ⇒ exit 2（下）；**值**不合理（越界/重复/NaN）⇒ 另算。
    _schema_problems = triage.validate_schema(
        payload, triage.SCORES_SCHEMA, where="scores.json"
    )
    # ⚠️ **先判类型再取键**（评审 A）：顶层是 `[]` / `null` 时 `payload.get` 会直接
    # 抛 AttributeError——schema 报了问题也没用，因为压根走不到那个分支。
    if isinstance(payload, dict):
        for _i, _c in enumerate(payload.get("cards") or []):
            _schema_problems += triage.validate_schema(
                _c, triage.SCORES_CARD_SCHEMA, where=f"scores.json 第 {_i + 1} 张卡"
            )
    if _schema_problems:
        print("scores.json 的输入契约不过：", file=sys.stderr)
        for _p in _schema_problems:
            print(f"  ✗ {_p}", file=sys.stderr)
        return 2
    cards = payload["cards"]

    # ---- 值的合理性（结构之外的）----
    seen_keys: set[str] = set()
    for c in cards:
        for field in ("key", "title", "why"):
            if not c[field].strip():
                print(f"卡缺必填内容 `{field}`：{_card_key(c)}", file=sys.stderr)
                return 2
        # ⚠️ key 唯一性（评审 P1）：重复键会让「逐键相等」退化成集合比较，
        # 于是「少一张卡、另一张重复」也能通过。
        k = _card_key(c)
        if k in seen_keys:
            print(
                f"卡键重复：{k}——001 与 002 的编号各自从 1 开始，"
                "key 必须带卡文件 stem（`<stem>#<卡号>`）",
                file=sys.stderr,
            )
            return 2
        seen_keys.add(k)
        score = c["score"]
        # ⚠️ `NaN` / `±Infinity` **也是 float**（`json.loads` 默认收这三个非标准字面量），
        # 而 NaN 与任何数比较恒为 False ⇒ 排序位置不可预测，还会把**数据错**伪装成
        # 「入围边界同分」这样的**判据错**（评审 P2）。
        if math.isnan(score) or math.isinf(score):
            print(
                f"{_card_key(c)} 的 `score` 是 {score!r}——不是合法分数"
                "（NaN 常见于判据层漏打分；Infinity 常见于把上限当分数）",
                file=sys.stderr,
            )
            return 2
        # ⚠️ 分数范围（评审 P1）：rubric 满分 12，越界值说明判据层没按 rubric 打分。
        if not 0 <= score <= 12:
            print(
                f"{_card_key(c)} 的 `score={score}` 越界（rubric 四维各 0–3、满分 12）",
                file=sys.stderr,
            )
            return 2

    # ---- `judge_exposure`：闭集（issue #150 现象 2）----
    # ⚠️ 缺席（None）**不报**：老产物与没填的 scores 都是缺席——把缺席读成「已暴露」
    # 就是拿没核过当核过了（与本模块其余判据同一条纪律）。
    _exposure = payload.get("judge_exposure")
    if _exposure is not None and str(_exposure) not in triage.JUDGE_EXPOSURE_VALUES:
        print(
            f"scores.json 的 `judge_exposure={_exposure!r}` 不是合法取值——"
            f"只能是 {' / '.join(triage.JUDGE_EXPOSURE_VALUES)}："
            "「独立」的定义是**打分者没看过本批历史分数**，写别的等于没定义",
            file=sys.stderr,
        )
        return 2

    top_n = args.top
    if top_n < 1:
        problems.append(f"--top 必须 ≥1（got {top_n}）——负值会静默丢掉末位卡")
    elif top_n > 3:
        # ⛔ **阻断**（两轮评审同点）：SKILL.md 的「≤3 张入围名单」是**对外契约**——
        # 只警告会让下游拿到「格式上成功、内容违反契约」的产物。要扩大入围面请先改契约。
        print(
            f"--top={top_n} 超过技能承诺的 3 张（SKILL.md 的对外契约是「≤3 张」）——"
            "要实验请先改契约，别让产物替你改",
            file=sys.stderr,
        )
        return 2

    rubric_sha = None
    if args.rubric:
        rubric_path = pathlib.Path(args.rubric)
        try:
            rubric_text = rubric_path.read_text(encoding="utf-8")
        except paths.ENV_ERRORS as exc:
            print(f"rubric 读不了：{exc}", file=sys.stderr)
            return 2
        if "<在此填写" in rubric_text:
            print(
                "rubric 里还留着占位符——rubric 必须先冻结（照 rd-triage 纪律 1b："
                "判据要的输入没给，那一维就会安静地不工作）",
                file=sys.stderr,
            )
            return 1
        # ⚠️ 只查一个固定串不够（评审 P1）：一份空的、或只写着 `TBD` 的 rubric 也能过。
        # 判据要**结构化**——四个维度小节都在，且「本轮仪器」栏真的填了内容。
        import re as _re

        # ⚠️ 按**实际标题**解析 + 要求小节**非空**（评审 A）：原版只查字符串包含，
        # 一行 `### A1 ### A2 ### A3 ### A4`（没有任何判据正文）也能过。
        for _d in ("A1", "A2", "A3", "A4"):
            _m = _re.search(
                rf"^###\s*{_d}\b(.*?)(?=^###|\Z)",
                rubric_text,
                _re.MULTILINE | _re.DOTALL,
            )
            if not _m or len(_m.group(1).strip()) < 20:
                print(
                    f"rubric 的 {_d} 维度小节缺失、或小节里没有判据正文"
                    "（四个维度是判据的骨架）",
                    file=sys.stderr,
                )
                return 1
        m = _re.search(r"\*\*本轮仪器\*\*：(.+)", rubric_text)
        filled = m.group(1).strip() if m else ""
        # ⛔ 光看长度会被 `TBD TBD TBD` 骗过（确认轮 P1）——占位符要**点名拒**。
        _PLACEHOLDER = (
            "tbd",
            "todo",
            "待填",
            "待定",
            "占位",
            "placeholder",
            "n/a",
            "xxx",
        )
        if (
            len(filled) < 10
            or filled.startswith("<")
            or any(p in filled.lower() for p in _PLACEHOLDER)
        ):
            print(
                "rubric 的「本轮仪器」栏没填（或还是占位符/TBD）——判据要的输入没给，"
                "那一维会安静地不工作",
                file=sys.stderr,
            )
            return 1
        rubric_sha = hashlib.sha256(rubric_text.encode("utf-8")).hexdigest()
    else:
        problems.append("未提供 --rubric——rubric 先于打分冻结是本技能的硬要求")

    if not cards:
        problems.append("scores.json 里没有任何卡——「只标不删」要求全部卡都有标注")
    elif not [c for c in cards if not c.get("synthetic")]:
        problems.append(
            "scores 里没有真卡（只有合成坏卡）——没有任何假设被筛选过，"
            "这不是一次成功的筛选"
        )

    # evidence 先读（阳性对照的身份核对要用它的合成坏卡签名；`referenced_fields`
    # 与「只标不删」也要它）——**顺序变了，下面那份读取仍照旧**（同一份内容，幂等）。
    # ⚠️ evidence **只读一次**（确认轮 P3）：身份核对（阳性对照）与后面的 schema 校验、
    # 「只标不删」共用同一份——原来为了给身份核对供数据先读了 `ev0`，全量校验时又读一遍。
    ev = None
    if args.evidence:
        try:
            ev = json.loads(pathlib.Path(args.evidence).read_text(encoding="utf-8"))
        except paths.ENV_ERRORS as exc:
            print(f"evidence.json 读不了：{exc}", file=sys.stderr)
            return 2
        # ---- 输入契约：**同一张 schema 表**（不是又一段 isinstance）----
        # 确认轮 P1 实测：`cards: [null]` 会在下面 `"warnings" in c` 处炸 TypeError。
        # 补法不是「再加一个 if」，而是把**嵌套层**也纳入声明式校验。
        _ev_problems = triage.validate_schema(
            ev, triage.EVIDENCE_SCHEMA, where="evidence.json"
        )
        if isinstance(ev, dict):
            for _i, _ec in enumerate(ev.get("cards") or []):
                _ev_problems += triage.validate_schema(
                    _ec,
                    triage.EVIDENCE_CARD_SCHEMA,
                    where=f"evidence.json 第 {_i + 1} 张卡",
                )
        if _ev_problems:
            print("evidence.json 的输入契约不过：", file=sys.stderr)
            for _p in _ev_problems:
                print(f"  ✗ {_p}", file=sys.stderr)
            return 2

    # ---- 阳性对照：**现算**，不信自报（类 A）----
    # 由来（评审 P1 实测）：原版只读 `payload["control_sank"]` ⇒ 把合成坏卡从 scores 里
    # 删掉、只留一个自报的 `true`，照样得到 ranking_usable=true + problems 空 + exit 0。
    # 核心安全机制被一行输入整体旁路。现在从 cards 里找 synthetic 那条，看它是否**严格垫底**。
    synth = [c for c in cards if c.get("synthetic")]
    others = [float(c["score"]) for c in cards if not c.get("synthetic")]
    control_sank: bool | None
    if len(synth) != 1:
        problems.append(
            f"scores 里有 {len(synth)} 条合成坏卡（应恰好 1 条）⇒ 阳性对照没被打分，"
            "control_sank 不可信、得分不可用于入围"
        )
        control_sank = None
    else:
        # ⚠️ 光有 `synthetic` 标记不够（评审 P1）：把一张**普通低分卡**标成 synthetic
        # 就能顶替真坏卡，而那张卡当然会垫底 ⇒ 阳性对照被旁路。用合成坏卡的**签名**
        # （标题；有 evidence 时以它为准）核对身份。
        canonical = triage.synthetic_bad_card()
        ev_bad = (ev or {}).get("synthetic_bad_card") or {}
        # ⛔ **期望签名只来自 fixture，不来自 evidence**（评审 A）：evidence 是**被比对
        # 的对象**——让它反过来定义期望，就等于「篡改 evidence + 把任意低分卡标成
        # synthetic」可以伪造阳性对照。三个签名一起核：标题**相等**（不是包含）、编号、字段集。
        want_title = canonical.title.strip()
        want_number = str(canonical.number)
        want_fields = {str(f) for f in canonical.fields()}
        got = synth[0]
        got_title = str(got.get("title", "")).strip()
        got_fields = {str(f) for f in (got.get("fields") or [])}
        ident_ok = (
            got_title == want_title
            and str(got.get("number", "")) == want_number
            and (not got_fields or got_fields <= want_fields)
        )
        if not ident_ok:
            problems.append(
                "标记为 synthetic 的那条不是合成坏卡"
                f"（期望 编号={want_number}·标题={want_title[:24]}；"
                f"实测 编号={got.get('number')}·标题={got_title[:24]}）"
                "⇒ 阳性对照没被打分、得分不可用于入围"
            )
            control_sank = None
        else:
            control_sank = bool(others) and float(got["score"]) < min(others)
            # evidence 里的签名只作**对账**（不做期望来源）：不一致时提醒一声，
            # 但判决始终以 fixture 为准。
            if ev_bad and str(ev_bad.get("title", "")).strip() != want_title:
                print(
                    f"  · 注意：evidence 记的合成坏卡标题与 fixture 不符"
                    f"（{str(ev_bad.get('title'))[:32]!r}）——以 fixture 为准"
                )
    reported = payload.get("control_sank")
    control_mismatch = isinstance(reported, bool) and reported is not control_sank

    if not args.evidence:
        # ⚠️ 缺 evidence 时字段真实性核验**静默关闭**（评审 P1）——而幻觉字段是卡最致命的
        # 一种坏，正是本闸存在的理由。⇒ 必传。
        problems.append(
            "未提供 --evidence——字段真实性核验无法进行（幻觉字段是卡最致命的坏），"
            "「只标不删」也无从逐键比对"
        )
    # ⚠️ 这一段的守卫是 `if ev is not None:`——**不是**上面那个 `if not args.evidence:`。
    # （删掉 `if args.evidence:` 块头时，同级缩进的代码会被**上一个分支吞掉**：
    # 实测过一次，结果是「传了 evidence 反而不比对、没传就崩」。）
    if ev is not None:
        # ⚠️ 证据侧的**唯一性**（确认轮 P2）：`[a, a, b]` 与 `[a, b]` 集合相等，
        # 「一卡一证据」不成立却照样过。
        _ev_cards = [c for c in ev.get("cards", []) if "warnings" not in c]
        _ev_keys = [_card_key(c) for c in _ev_cards]
        if len(set(_ev_keys)) != len(_ev_keys):
            problems.append(
                "证据里有重复的卡键——「一卡一证据」不成立（集合比较会吞掉重复）"
            )
        if not _ev_cards:
            problems.append(
                "证据里没有任何卡——没东西可筛，别把「无候选」当成「筛选成功」"
            )
        # ⚠️ **源卡没被改过吗**（确认轮 P1）：evidence 记的是当时的文本读数；
        # 改完卡再跑 finalize，旧证据就是「另一批假设」的读数了。
        _repo = paths.repo_root()
        for _ec in _ev_cards:
            _want = _ec.get("source_sha256")
            _fp = _repo / str(_ec.get("file") or "")
            # ⛔ **fail-closed**（评审 A）：原版「没有哈希就跳过」= 删掉 `source_sha256`
            # 一行就能让「证据绑定源卡」失效。缺哈希 / 文件不在 ⇒ **阻断**。
            if not _want:
                problems.append(
                    f"证据卡 {_card_key(_ec)} 没有 `source_sha256`——无法核验它读的是哪一版文本，"
                    "旧格式证据请重跑 `afm triage evidence`"
                )
                continue
            if not _fp.is_file():
                problems.append(
                    f"证据引用的卡文件不在：{_ec.get('file')}——"
                    "跨机器请在本机重跑 `afm triage evidence`"
                )
                continue
            if hashlib.sha256(_fp.read_bytes()).hexdigest() != _want:
                problems.append(
                    f"卡文件已变：{_ec.get('file')}——证据是上一版文本的读数，"
                    "重跑 `afm triage evidence` 再筛"
                )
        # 「只标不删」比对**逐键相等**（只比数量会让「换了一批同数量的卡」静默通过）
        warned = [c for c in ev.get("cards", []) if "warnings" in c]
        if warned:
            # ⚠️ 解析警告此前只写进 evidence、而 finalize 静默过滤（评审 P1）：
            # 被警告的那些行**未计入任何卡**，于是「少卡入围」不会被拦。
            problems.append(
                f"证据里有 {len(warned)} 处卡的解析警告——那些内容未计入任何卡，"
                "先修卡文件再审（详见 evidence.json 的 warnings 条目）"
            )
        ev_keys = {_card_key(c) for c in ev.get("cards", []) if "warnings" not in c}
        sc_keys = {_card_key(c) for c in cards if not c.get("synthetic")}
        missing = sorted(ev_keys - sc_keys)
        extra = sorted(sc_keys - ev_keys)
        if missing or extra:
            problems.append(
                f"只标不删：证据与 scores 的卡必须**逐键**相等"
                f"（缺 {len(missing)} / 多 {len(extra)}）"
                + (f"；缺：{missing[:3]}" if missing else "")
                + (f"；多：{extra[:3]}" if extra else "")
            )

    ranked = sorted(cards, key=lambda c: (-float(c["score"]), _card_key(c)))
    # ⚠️ **合成坏卡不参与入围**（rubric 明写）：真卡少于 top_n、或坏卡没垫底时，
    # 直接切 `ranked[:top_n]` 会让它进名单（评审 P1）。排序诊断同样只用真卡——
    # 坏卡的存在会让「第 N / N+1 名」的边界语义错位。
    real_ranked = [c for c in ranked if not c.get("synthetic")]
    usability = triage.sort_usability(
        [
            triage.SortEntry(
                score=(float(c["score"]),),
                ties=(_card_key(c),),
                tie_names=("卡号",),
            )
            for c in real_ranked
        ],
        boundary=top_n,
    )
    usable, why = triage.ranking_usable(
        usability, top_n=top_n, control_sank=control_sank
    )

    # ---- instrument 三栏：**全卡**校验（类 G）----
    # 入围卡不过 ⇒ 阻断；淘汰卡不过 ⇒ stderr note（原版只看入围的 3 张 / 17，
    # 与「只标不删」的精神不一致）。
    ref: dict[str, bool] = (ev or {}).get("referenced_fields", {})
    if ev is None:
        # ⚠️ 不传 evidence 时 `ref` 为空 ⇒ **所有** needs token 都落「本批未引用过」。
        # 不说清的话，读产物的人分不出「真有未引用的字段」与「你忘了传 evidence」（评审 P3）。
        print(
            "· 未传 --evidence：`needs` 的字段真实性无法核对（该档全部落「未核对」）",
            file=sys.stderr,
        )
    shortlist = real_ranked[:top_n]
    short_keys = {_card_key(c) for c in shortlist}
    for c in cards:
        if c.get("synthetic"):
            continue
        inst = c.get("instrument") or {}
        raw = {k: inst.get(k) for k in triage.INSTRUMENT_KEYS}
        # 抽取规则**单源**在 cards.iter_field_tokens（切段 / allowlist / 通配前缀 / <6）。
        # ⚠️ 它的入参是**含反引号的 markdown 文本**——别再先 `FIELD_RE.findall` 一遍：
        # 那样传进去的是已剥壳的内容，它内部的 `FIELD_RE` 又匹配不到，**恒返回空**
        # ⇒ 整条「needs 字段核对」判据静默空转（评审后的自查实测到过，已钉测试）。
        needs_tokens = list(iter_field_tokens(str(raw.get("needs") or "")))
        # 「明确不在池」只在**长标识符**上成立（短 token 里算子与真字段机器分不出）；
        # 「没核过」（evidence 里没有）与「不在池」是两档，不许混。
        ghosts = [
            t
            for t in needs_tokens
            if ref.get(t) is False and len(t) >= OBVIOUS_FIELD_LEN
        ]
        unknowns = [t for t in needs_tokens if t not in ref]
        # ⚠️ **反引号外**的长标识符也要被看见（评审 A）：裸写的字段名此前**完全不进核验**。
        # ⛔ 但它是 **note 不是红**：`ref` 里为 True 的（字段**或数据集名**）本就是合法写法
        # （「需要用 fundamental2 这个数据集」不必打反引号）；只有**核不到**的才提醒。
        # 首次拿真实产物跑就撞上了这一条——它报的正是卡里朴素写着的 `fundamental2`。
        _bare = [
            t
            for t in bare_field_tokens(str(raw.get("needs") or ""))
            if ref.get(t) is not True
        ]
        if _bare:
            print(
                f"  · {_card_key(c)}：`needs` 里有反引号外的长标识符 {_bare[:3]}"
                "——若是字段请用反引号写，否则不进真实性核验"
            )
        v = triage.verify_instrument(raw, ghost_fields=ghosts, unknown_fields=unknowns)
        if v.ok:
            continue
        msg = f"{_card_key(c)} 的 instrument 不过关：{'；'.join(v.problems)}"
        if _card_key(c) in short_keys:
            problems.append(msg)
        else:
            print(f"  · 淘汰卡的三栏问题（不阻断）：{msg}")

    # ---- A5 · 前置闸必填句（issue #149）：**写不出即拒跑** ----
    # ⚠️ 闸名闭集**从证据派生**（`checks[].name`）∪ 兜底常量：平台新增一个闸时，
    # 账本里自然出现它——不需要回来改这份代码或 rubric 文档。逐条枚举 = 永远漏一格。
    # ⚠️ 账本段挂在 **evidence 卡**上（不是 scores 卡）：`afm triage evidence` 逐卡写
    # `ledger: [{field, n_cells, annotations, best_sharpe, check_stats}]`。
    _ev_cards_for_gates = ev.get("cards", []) if isinstance(ev, dict) else []
    # ⛔ **折法只在 `triage` 一处**（cleanup 评审）：闸名闭集 / 逐卡撞过的闸 /
    # 「有没有读数」是同一次遍历的三样投影——分开扫会让类型守卫各写各的
    # （收口前实际就是：同一份坏 `check_stats` 在一处 fail-closed、在另一处被放宽）。
    _readings = triage.gate_readings(_ev_cards_for_gates)
    gate_risks = {
        _card_key(c): list(_readings.hits.get(_card_key(c), ())) for c in cards
    }
    # ⚠️ **静默降级守卫**（自查发现）：A5 的闸读数来自 `check_stats`，而它随 issue #149
    # 才进 evidence。拿**旧格式 evidence**（有 `ledger`、无 `check_stats`）跑新 finalize，
    # 闸风险会全空 ⇒ 校验看似通过、实则**没核过**——与本模块其余判据同一条纪律：
    # **不许把「没核过」说成「核过了」**。这里不阻断（旧 evidence 本身不是错），
    # 但必须**说出来**，否则读产物的人分不出「真没撞过闸」与「你没重跑 evidence」。
    if _readings.saw_ledger and not _readings.saw_stats:
        print(
            "· 注意：evidence.json 里没有 `check_stats` 闸读数（旧格式）——"
            "A5 的前置闸校验**本轮没核过**（不是「没撞过闸」）。"
            "重跑 `afm triage evidence` 再筛。",
            file=sys.stderr,
        )
    allowed_fail_lines = set(triage.KNOWN_CHECK_NAMES) | set(_readings.names)
    for c in cards:
        where = _card_key(c)
        fails_on = str(c.get("fails_on") or "").strip()
        evidence = str(c.get("fails_on_evidence") or "").strip()
        # ⛔ 与三栏不同：这三条对**全卡**阻断（不是只对入围卡）——
        # 「只标不删」要求淘汰卡的理由同样落在产物里，而这条正是淘汰理由。
        if not fails_on:
            problems.append(
                f"{where} 缺 `fails_on`——A5 必填句「这一发若失败，最可能死在哪条线？」"
                "**写不出即拒跑**（不知道可以写 UNKNOWN，但不许空着）"
            )
            continue
        if fails_on not in allowed_fail_lines and fails_on != "UNKNOWN":
            problems.append(
                f"{where} 的 `fails_on={fails_on!r}` 不是已知闸名——"
                f"取值只能是平台闸名之一（{sorted(allowed_fail_lines)[:4]}…）或 UNKNOWN"
            )
            continue
        if not evidence:
            problems.append(
                f"{where} 的 `fails_on_evidence` 空着——"
                "必须说清是账本实测 / 字段属性代理 / 还是数据缺口"
            )
            continue
        # ⛔ **机器判得出的那一条**：报的那条线**必须是账本真撞过的**。
        # 由来：`002#8` 六发全撞 `HIGH_TURNOVER`，而风险只写在 `have` 栏的散句里
        # ⇒ 判据层没有一维接它。机判的形态是**收紧**而不是**求全**：
        # ⚠️ 本卡字段常常撞过**多条**闸（实测 `002#8` 撞了 5 条），而必填句问的是
        # 「最可能死在哪条」⇒ 只要 `fails_on` ⊂ 撞过的闸即可，**不要求点全**
        # （要求点全会把「报了一条真撞过的」判成错，那是**过严**——memory `parser-gate-hardening`：
        # 过严只能靠零回归发现，它在本条的设计阶段就抓到了这一次）。
        own_hits = gate_risks.get(where, [])
        if own_hits and fails_on != "UNKNOWN" and fails_on not in own_hits:
            problems.append(
                f"{where} 报 `fails_on={fails_on}`，但本卡字段在账本里撞过的是 "
                f"{own_hits}——最可能死的那条要从**实测撞过的**里挑"
                "（换手风险曾只写在 have 栏，进不了排序）"
            )

    # ---- 产物目录（类 D）----
    # 默认值三级：显式 --out-dir > 与 --evidence 同目录 > 秒级默认目录。
    # ⚠️ 中间那一级是为了修「evidence 与 finalize 各自调 _default_triage_dir()（秒级）
    # ⇒ 默认路径下两份产物必落两个不同目录」——照文档跑就劈叉。
    if args.out_dir:
        out_dir = pathlib.Path(args.out_dir)
    elif args.evidence:
        out_dir = pathlib.Path(args.evidence).parent
    else:
        out_dir = _default_triage_dir()

    # ⚠️ **内容问题先报**（确认轮 P3）：若 rubric 没填 + 目录里又有上轮产物，
    # 原顺序会先喊「产物已存在」，用户得先 rm 再跑一遍才看到真正的问题。
    if problems:
        print(
            "筛选产物**未写入**——校验不过不许落盘（否则会留下一份自称合格的名单）：",
            file=sys.stderr,
        )
        for p in problems:
            print(f"  ✗ {p}", file=sys.stderr)
        return 1

    # ⚠️ 产物**绝不该**落进这几个地方（`cmd_design_next` 早就为同类风险立过先例，
    # 其注释自记 codex 轮 6 P0）；敏感路径单源在 `_triage_sensitive_paths()`。
    protected = [
        scores_path,
        *[pathlib.Path(p) for p in (args.evidence, args.rubric) if p],
        *_triage_sensitive_paths(),
    ]
    guard = _guard_out_path(out_dir, protected)
    if guard:
        print(guard, file=sys.stderr)
        return 2
    # ⚠️ 拒的是**产物文件已存在**，不是「目录已存在」：同一轮里清掉产物重建是正常操作，
    # 而覆盖一份已经被人批注过的 shortlist.md 不是（评审 P2 实测：重跑一次批注无声消失）。
    # ⚠️ 用 **`lexists`（不跟随 symlink）**：`exists()` 对**悬空 symlink** 返回 False
    # ⇒ 放行，随后 `os.replace` 把那个 symlink 静默换成常规文件，「已存在即拒」被绕过
    # （第 3 轮 A 谱系 P2）。名字被占着就是占着，symlink 不例外。
    have = [
        q.name
        for q in (out_dir / "manifest.json", out_dir / "shortlist.md")
        if os.path.lexists(q)
    ]
    if have:
        # 用法/环境问题（换个路径或先删就能跑），不是产物内容问题 ⇒ exit 2 而非 1
        if len(have) == 1:
            # ⚠️ 只写出一份 = **上次跑到一半失败**（两次 replace 之间炸了）。
            # 不分开报的话，用户会以为「这份 manifest 是完整的」（评审 P3）。
            print(
                f"产物不完整：目录里只有 {have[0]}——上次写到一半失败了。"
                "两份都已存在的目录才是「写过就该冻着」，这种情况请先删残留",
                file=sys.stderr,
            )
        else:
            print(
                f"产物已存在：{out_dir / 'manifest.json'}——写过就该冻着"
                "（重跑会静默抹掉人工批注）；换路径或先删",
                file=sys.stderr,
            )
        return 2

    manifest = {
        "built_at": now_rfc3339(),
        "rubric": str(args.rubric) if args.rubric else None,
        "rubric_sha256": rubric_sha,
        "judge": payload.get("judge"),
        "dimensions": payload.get("dimensions"),
        "card_count": len([c for c in cards if not c.get("synthetic")]),
        # ⚠️ 两个口径分开报（`scope-by-consumer`）：上面是 **scores 里**的真卡数，
        # 这是 **evidence 里**的卡数——「只标不删」强制两者相等，但下游要查
        # 「评分覆盖了多少证据」时得有第二档可指。
        # ⚠️ 按**实际卡数**复算，不复制自报值（评审 A）：自报 999 会让产物报出错误的
        # 样本量——而样本量正是排序比例解释所需的口径。
        "evidence_card_count": len(
            [c for c in (ev or {}).get("cards", []) if "warnings" not in c]
        ),
        "evidence_card_count_reported": (ev or {}).get("card_count"),
        "scored_entries": len(cards),  # 含合成坏卡——两个数分开报（scope-by-consumer）
        "shortlist_top_n": top_n,
        "shortlist": [_card_key(c) for c in shortlist],
        "control_sank": control_sank,
        "control_sank_reported": reported,
        "control_sank_reported_mismatch": control_mismatch,
        "sort_usability": usability.as_dict(),
        "ranking_usable": usable,
        "ranking_usable_why": why,
        # ⚠️ **三态，不是两态**（评审 A P1）：`fresh` 与「压根没写」**外观必须不同**。
        # 此前缺席只在渲染时被略过 ⇒ 读产物的人分不出「声明了未暴露」与「没声明」，
        # 而那正是本仓反复出现的那条：**把没核过说成核过了**。
        "judge_exposure": (
            str(_exposure)
            if _exposure in triage.JUDGE_EXPOSURE_VALUES
            else triage.JUDGE_EXPOSURE_UNDECLARED
        ),
        # ⭐ **至少有一条判据显式指出它会撞前置闸**（issue #149 验收的后半句）：
        # 机器不替判据层扣分（那是 rubric 的事），但它必须把「本卡字段在账本里
        # 真撞过哪几条闸」**摆出来**——只报「不阻止」等于没说。
        # ⚠️ 这是产物里**唯一**结构化的闸风险处：`002#8` 那次，风险只写在 have 栏的
        # 散句里，没有任何一处能被下游读到的位置接它。
        "gate_risks": gate_risks,
        "inputs": {
            "scores_sha256": hashlib.sha256(scores_path.read_bytes()).hexdigest(),
            "evidence": str(args.evidence) if args.evidence else None,
            "evidence_sha256": (
                hashlib.sha256(pathlib.Path(args.evidence).read_bytes()).hexdigest()
                if args.evidence
                else None
            ),
        },
        "problems": problems,
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    # ⚠️ 前面的 `exists()` 检查是**提示**（能分出「两份都在」与「只写出一份」两种情形），
    # 但它本身是 check-then-write：并发两个 finalize 会双双通过，写出
    # 「A 的 manifest 配 B 的 shortlist」（评审 P1）⇒ 补一道**原子占名**。
    # ⚠️ 占的是**独立的锁文件**，不是 manifest 本身（确认轮 P2）：直接占 manifest 会在
    # 中途失败时留下一个 **0 字节的 `manifest.json`**，而「已存在即拒」又让重跑必须先手工删。
    _lock = out_dir / ".finalize.lock"
    try:
        _fd = os.open(_lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        os.close(_fd)
    except FileExistsError:
        print(
            f"另一个 finalize 正占着这个目录：{_lock}——并发写会串产物，请等它跑完"
            "（若是上次崩溃留下的残留，删掉它再跑）",
            file=sys.stderr,
        )
        return 2

    # ---- 写产物（类 D）----
    # 两份**先都写进 tmp**，全部就绪后才连续 rename 到目标。原版是「渲染 → 写 → 渲染 → 写」
    # 交替进行，渲染耗时全程都是「manifest 已在、shortlist 没在」的窗口，第二次失败就留下
    # 一个**孤儿 manifest**（其 shortlist 字段指名入围卡，而名单不存在）。
    # ⚠️ **已知限度（如实登记）**：两次 `os.replace` 之间仍有微秒级窗口，理论上仍可能只剩
    # 一份。做到零窗口要目录级 rename，而那要求目标目录**为空**——这个目录同时装着
    # scores.json / rubric.md / 诊断 JSON，腾不空。收窄到这一步，剩下的靠「已存在即拒」兜。
    try:  # ⚠️ 此处**不再** mkdir：上面占锁前已经建过（重复的 mkdir 若失败会让锁残留、
        # 而它不在 finally 清理范围内 ⇒ 下个进程因 lock 仍在而 exit 2，要人工删）
        # ⚠️ **序列化与渲染也在 try 里**（评审 A）：`json.dumps(..., allow_nan=False)`
        # 会在遇到 NaN 时抛异常——原版把它放在 try 之外 ⇒ 锁残留（之后每次跑都被
        # 误判成「另一个 finalize 正占着」，持续 exit 2）。
        manifest_text = (
            json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        )
        shortlist_text = triage.render_shortlist(payload, manifest) + "\n"
        # 两份**先都写进 tmp**、全部就绪后才连续 rename 到目标——嵌套 `with` 保住这个
        # 顺序（两层都退出前两份 tmp 都在）。写入侧防线（不跟随 symlink）见 `safeio`。
        with (
            safeio.staged_write(
                out_dir / "manifest.json", manifest_text.encode("utf-8")
            ) as (tmp_m, _wm),
            safeio.staged_write(
                out_dir / "shortlist.md", shortlist_text.encode("utf-8")
            ) as (tmp_s, _ws),
        ):
            os.replace(tmp_m, out_dir / "manifest.json")
            os.replace(tmp_s, out_dir / "shortlist.md")
    finally:
        # ⚠️ 锁在**成功或失败后都清**：它的语义是「运行期间互斥」，不是「目录已写过」。
        _lock.unlink(missing_ok=True)
    print(
        f"筛选产物已写：{out_dir}（入围 {len(shortlist)} 张；ranking_usable={usable}）"
    )
    if control_mismatch:
        print(
            f"  · 注意：scores 自报 control_sank={reported}，机器现算={control_sank}"
            "——以现算为准（自报字段只作对账）"
        )
    return 0


def _triage_init_rubric(args: argparse.Namespace) -> int:
    """把 rubric 模板拷进项目（**拷贝是产物，模板本身永远留占位符**）。

    ⚠️ 「已存在即拒覆盖」用**原子占名**（`O_CREAT|O_EXCL`），不是 check-then-write：
    评审实测两次并行调用里曾有 1 次**两个进程都宣称拷入成功**。当前两份内容同为模板、
    收敛结果一致，所以毒性低——但模板一旦注入运行期信息（会话/时间戳/参数化），
    这就是「**冻结的 rubric 被静默换掉**」的路径，而它的 sha256 是要进 manifest 的。
    """
    template = paths.repo_root() / "skills" / "afm-triage" / "references" / "rubric.md"
    out = pathlib.Path(args.path)
    guard = _guard_out_path(out, [template, *_triage_sensitive_paths()])
    if guard:
        print(guard, file=sys.stderr)
        return 2
    try:
        text = template.read_text(encoding="utf-8")
    except paths.ENV_ERRORS as exc:
        print(f"rubric 模板读不了：{exc}", file=sys.stderr)
        return 2
    # ⚠️ 「占名原子」与「内容完整」要同时成立（评审 P1）：原版先 `O_EXCL` 建出**空文件**
    # 再写内容——写一半被杀就留下空/半截 rubric，而重跑又因「已存在」被拒，
    # 空文件还可能绕过占位符闸。现在走 `safeio.publish_no_clobber`：目标路径要么
    # 不存在、要么内容完整（防线与实证见那份 docstring）。
    if not safeio.publish_no_clobber(out, text.encode("utf-8")):
        print(
            f"{out} 已存在——rubric 写过就该冻着，拒覆盖（换路径或先删）",
            file=sys.stderr,
        )
        # ⚠️ **exit 2**（确认轮 P2）：这是「目标已存在」的用法/环境冲突，不是内容不过。
        # 自动化调用者要能靠退出码把两者分开（SKILL.md 也是这么承诺的）。
        return 2
    print(
        f"rubric 已拷入：{out}——填完「本轮仪器」栏再打分，填完即冻结（SHA-256 进 manifest）"
    )
    return 0


def _triage_selftest(_args: argparse.Namespace) -> int:
    """框架自检：判据器**两向都要有反应**（恒过/恒不过/常数三种坏形态必须报红）。

    走合成 fixture，**不读运行态** ⇒ 能进 CI（同 `afm-hypo` 先例；`afm-firecheck`
    建在 issue #74 那条分支上，本分支尚无其代码——先例读法见 `state/board.md` 首段）。
    """
    from .. import triage

    fails: list[str] = []

    def check(label: str, got: object, want: object) -> None:
        if got != want:
            fails.append(f"{label}：实测 {got!r}，期望 {want!r}")

    # 1. 前缀族：F-Score 两套必须分开（恒不过/恒过的机器形态都过不了这条）
    idx = triage.family_index(
        ["fscore_bfl_quality", "fscore_bfl_value", "fscore_quality", "fscore_value"]
    )
    check("族：fscore_bfl 套", idx.get("fscore_bfl_quality"), "fscore_bfl")
    check("族：fscore 套", idx.get("fscore_quality"), "fscore")
    check("族：无共享前缀时不出族", triage.family_index(["alpha_one", "beta_two"]), {})

    # 2. 排序可用性：全同分 vs 全异分必须是两个读数
    tied = triage.sort_usability(
        [triage.SortEntry((1,), (i,), ("t",)) for i in range(4)], boundary=2
    )
    spread = triage.sort_usability(
        [triage.SortEntry((i,), (i,), ("t",)) for i in range(4)], boundary=2
    )
    check("同分：元素占比", tied.element_ratio, 1.0)
    check("异分：元素占比", spread.element_ratio, 0.0)

    # 3. ranking_usable 的**四条**判据都要能开火（含两条「没核过」——它们同样判不可用）
    hot = triage.sort_usability(
        [triage.SortEntry((2,), (i,), ("t",)) for i in range(4)], boundary=2
    )
    never = triage.sort_usability(
        [triage.SortEntry((i,), (i,), ("t",)) for i in range(4)]  # 不给 boundary
    )
    check(
        "边界同分 ⇒ 不可用",
        triage.ranking_usable(hot, top_n=2, control_sank=True)[0],
        False,
    )
    check(
        "对照未垫底 ⇒ 不可用",
        triage.ranking_usable(spread, top_n=2, control_sank=False)[0],
        False,
    )
    check(
        "对照未核（没被打分）⇒ 不可用",
        triage.ranking_usable(spread, top_n=2, control_sank=None)[0],
        False,
    )
    check(
        "边界未核（top_n 越界）⇒ 不可用",
        triage.ranking_usable(never, top_n=2, control_sank=True)[0],
        False,
    )
    check(
        "干净 ⇒ 可用",
        triage.ranking_usable(spread, top_n=2, control_sank=True)[0],
        True,
    )

    # 4. instrument 校验：合格 / 不合格 / **未知不等于不存在** 三向
    good = triage.verify_instrument(
        {"needs": "`a`", "have": "噪声 0.3 vs 效应 0.5", "swappable": "换得了"}
    )
    bad = triage.verify_instrument(
        {"needs": "`a`", "have": "很差", "swappable": "无所谓"}, ghost_fields=["ghost"]
    )
    unseen = triage.verify_instrument(
        {"needs": "`a`", "have": "噪声 0.3 vs 效应 0.5", "swappable": "换得了"},
        unknown_fields=["never_referenced"],
    )
    check("三栏合格 ⇒ 绿", good.ok, True)
    check("三栏不合格 ⇒ 红", bad.ok, False)
    check("本批没引用的字段 ⇒ note 不是红", unseen.ok, True)
    check("……且 note 真的写出来了", bool(unseen.notes), True)

    # 5. 合成坏卡必须可解析且「看起来像卡」
    card = triage.synthetic_bad_card()
    check("合成坏卡可解析", card.number, "0")

    if fails:
        print("✗ 自检不通过：")
        for f in fails:
            print(f"  · {f}")
        return 1
    print(
        "✓ afm-triage 自检通过：族 / 排序可用性 / 两条判据 / instrument 两向 / 合成坏卡"
    )
    return 0
