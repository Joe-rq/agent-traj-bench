"""SQLite schema 面：七表 DDL、触发器、迁移 SQL 与结构版本。

变化轴是 schema 版本演进（USER_VERSION，v14→v19 链式迁移），与 Store 的业务
方法轴正交——storage.py 管读写与事务，本文件只管「库长什么样」（issue #115
从 storage.py 拆出，纯搬运）。触发器臂的反列举纪律、各迁移的动机见常量处
注释；executescript 不包事务的纪律归 Store.init_schema。
"""

from .models import (
    DECISION_EFFECT_AWAIT_PLATFORM_CONFIRMATION,
    DECISION_EFFECT_BLOCK_RESUBMISSION,
)

# 终态不可变触发器（单源）：DDL 主文与各版迁移共用同一段 WHEN+BODY——
# 「两份维护是已知税」的税在此归零，改约束/加出口只动 _TERMINAL_TRIGGER_TAIL 一处。
# 例外一（v16）：op_error→pending（人决议，现场重拉 check）；
# 例外二（v18，issue #57 缺口二）：no_value→effective_negative（人决议，不触网）。
#
# ⭐ 臂的写法是**反列举**（只列允许改动的列，其余列由构造钉死），不是正列举
# （列「必须相等」的字段清单）。正列举在结构上不可能完备：两轮评审各点出一个
# 尚未钉死的字段（第 1 轮 decision_effect、第 2 轮 outcome_id/checks/metrics…），
# 修法都是「再加一个 AND」——那是补例子，第三届还会回来。反列举把「漏一格」
# 变成不可能：漏列一列 ⇒ 它自动进钉子集合（fail-closed）。
# 完备性由规则层测试兜底（test_terminal_trigger_pins_every_outcomes_column）：
# 允许集合 ∪ 钉子集合必须恰等于 PRAGMA table_info(outcomes)，未归类即测试失败。
_TERMINAL_TRIGGER_NAME = "trg_terminal_outcomes_immutable"

# outcomes 列全集（顺序照 DDL）。改 DDL 加列必须同步这里，否则上面那条契约测试失败。
_OUTCOMES_COLUMNS = (
    "outcome_id",
    "attempt_id",
    "outcome_class",
    "counts_as_success",
    "research_denominator",
    "evidence_origin",
    "decision_effect",
    "simulation_status",
    "check_status",
    "correlation_status",
    "audit_status",
    "metrics",
    "checks",
    "operational_evidence",
    "classified_at",
    "classifier_version",
)

# 臂允许改动的列 = 「允许与 OLD 不同」的列（各自 = 对应 storage 原语 UPDATE 的
# SET 子句列集合 + 目标类 outcome_class；改原语即改这里）。不在此集合的列一律隐含
# 「与 OLD 相等」——不必列举，故不会有漏格。
# 注意两列虽在集合里、却被更强的等式钉死：decision_effect 与 research_denominator
# 不是「可以改成任意值」而是「必须等于某个定值」——它们确实会变（op_error 行是
# excluded/其它效果），故必须进本集合，再由下面的显式等式收紧。
# 臂一（op_error→pending）：reclassify_to_pending 的 SET 子句 + 目标类。
# 臂二（no_value→effective_negative）：reclassify_to_effective_negative 只写两列。
_ARM_PENDING_MUTABLE = frozenset(
    {
        "outcome_class",
        "decision_effect",
        "research_denominator",
        "check_status",
        "correlation_status",
        "checks",
        "metrics",
        "operational_evidence",
    }
)
_ARM_EFFECTIVE_NEGATIVE_MUTABLE = frozenset({"outcome_class", "decision_effect"})

_ARM_INDENT = " " * 11  # 续行对齐 "  AND NOT (" 之后

# 两条改判原语的 UPDATE（单源常量）：臂的「允许改动列」必须与之逐一对应——
# 多一列 = 触发器放行了原语不写的列（约束被放松），少一列 = 合法改判被误拦。
# 这份对应关系由 test_reclassify_arm_allow_sets_match_primitive_updates 机器判定
# （解析本常量的 SET 列名与 _ARM_*_MUTABLE 比对），不靠读注释。
_RECLASSIFY_PENDING_UPDATE = (
    "UPDATE outcomes SET outcome_class = 'pending',"
    " decision_effect = ?, check_status = ?, correlation_status = ?,"
    " checks = ?, metrics = COALESCE(?, metrics),"
    " operational_evidence = 'none', research_denominator = 'included'"
    # 旧错误文本留 incidents（人决议审计行），不再挂在新类下——
    # 跨列 CHECK：非 operational 的该列恒 none
    " WHERE attempt_id = ? AND outcome_class = 'operational_error'"
)
_RECLASSIFY_NEGATIVE_UPDATE = (
    "UPDATE outcomes SET outcome_class = 'effective_negative', decision_effect = ?"
    " WHERE attempt_id = ? AND outcome_class = 'no_value'"
)

# pending 后态必须满足的列值 —— outcomes 表里**每一条对 pending 行生效的**
# 跨列 CHECK 的机器可读副本（不止字面写着 'pending' 的那条：非 op_error 行还受
# 「平台证据 + sim 完成 + 审计过」那条管，evidence_origin 正出自那里）。
# 逐项与 DDL 文本对账由 test_pending_required_matches_ddl_check 机器判定
# （解析整张表的 CHECK 子句求并，两向相等），改了 DDL 不改这里必红。
# 用途：改判后**改不动**的列（被臂钉死的）必须拿 OLD 值去满足这些要求，
# 故须先于决议预检。op_error 恰是唯一豁免这些要求的类（DDL 的 OR 分支），
# 于是能带着 local_executor / not_completed 落账（executor：classify_contract、
# 孤儿补账、resolved_lost、simulation_error…）——不预检就会
# 「决议已写、改判永不可达」，重跑又被去重闸挡住。
# 值一律写成字符串（DDL 字面量原样）；比较时把台账值 str() 归一（counts_as_success 是 INTEGER）。
_PENDING_REQUIRED = {
    "counts_as_success": "0",
    "research_denominator": "included",
    "evidence_origin": "wq_brain",
    "simulation_status": "completed",
    "check_status": "passed",
    "correlation_status": "passed",
    "audit_status": "passed",
    "operational_evidence": "none",
}

# 预检要覆盖的列 = pending 要求 ∩ 钉子集合（派生，不手写）：放行列由臂子句自己
# 钉成下面的定值，钉不到的那几列只能靠 OLD 值自带，于是必须预检。
_PENDING_PRECHECK_COLUMNS = tuple(
    sorted(c for c in _PENDING_REQUIRED if c not in _ARM_PENDING_MUTABLE)
)

# 臂一里「放行但必须等于要求值」的列（派生）：原语自己写这几列，触发器若不钉，
# 写错的后果是 DDL 跨列 CHECK 在**决议已写之后**才炸（第 4 轮 P1 的同族形态）。
# 值取自 _PENDING_REQUIRED，故「臂子句钉什么」与「pending 要求什么」同源。
# 比较一律用 `IS`：臂是**合取**，任一合取项算成 NULL 会让整条 `NOT (…)` 也得 NULL，
# 触发器 WHEN 不是 TRUE 就不触发——等于**把这条臂整个关掉**（比 `_pin_clause` 那个
# 「静默放行一列」更狠）。`=` 在可空列上正是这样算成 NULL 的，故与钉子同一纪律。
_ARM_PENDING_LITERAL_CLAUSE = ("\n" + _ARM_INDENT).join(
    f"AND NEW.{c} IS '{_PENDING_REQUIRED[c]}'"
    for c in sorted(_PENDING_REQUIRED)
    if c in _ARM_PENDING_MUTABLE
)


def _pin_clause(allow: frozenset[str]) -> str:
    """生成「allow 之外全钉死」的 WHERE 子句片段。

    用 `IS` 而不是 `=`：SQLite 里 `NULL = NULL` 得 NULL，而触发器 WHEN 需要 TRUE
    才 ABORT——两侧同为 NULL 的列用 `=` 会**静默放行**（fail-open，已实测）。
    outcomes 的 metrics/checks 可空，正好踩这个坑。`IS` 是 NULL 安全相等。
    """
    pinned = [f"NEW.{c} IS OLD.{c}" for c in _OUTCOMES_COLUMNS if c not in allow]
    return f"\n{_ARM_INDENT}AND ".join(pinned)


_TERMINAL_TRIGGER_TAIL = f"""WHEN OLD.outcome_class IN ('effective_negative','no_value','operational_error')
  AND NOT (OLD.outcome_class IS 'operational_error' AND NEW.outcome_class IS 'pending'
           AND NEW.decision_effect IS '{DECISION_EFFECT_AWAIT_PLATFORM_CONFIRMATION}'
           {_ARM_PENDING_LITERAL_CLAUSE}
           AND {_pin_clause(_ARM_PENDING_MUTABLE)})
  AND NOT (OLD.outcome_class IS 'no_value' AND NEW.outcome_class IS 'effective_negative'
           AND NEW.decision_effect IS '{DECISION_EFFECT_BLOCK_RESUBMISSION}'
           AND {_pin_clause(_ARM_EFFECTIVE_NEGATIVE_MUTABLE)})
BEGIN
  SELECT RAISE(ABORT, '研究终态不可变：仅人决议可 operational_error→pending（reclassify 专用原语）与 no_value→effective_negative（reclassify_negative 专用原语），其余落定即封存');
END;"""

_TERMINAL_TRIGGER_DDL = (
    f"CREATE TRIGGER IF NOT EXISTS {_TERMINAL_TRIGGER_NAME}"
    f"\nBEFORE UPDATE ON outcomes\n{_TERMINAL_TRIGGER_TAIL}"
)
_TERMINAL_TRIGGER_REPLACE = (
    f"CREATE TRIGGER {_TERMINAL_TRIGGER_NAME}"
    f"\nBEFORE UPDATE ON outcomes\n{_TERMINAL_TRIGGER_TAIL}"
)

# 平台 Submit 记账（issue #96 写/落）：人工 Submit 后的下游状态族，append-only，
# 不改任何现有行（intent：ACTIVE 是下游最终指标，不动主指标 ready_to_submit）。
# 两态：submitted（等 check）/ active（check 完成，档案 active 翻 true 的唯一来源）。
# UNIQUE(wq_alpha_id, state) 挡重复；幂等语义（重复=no-op 报在案）在 submit() 原语；
# 回退（active 后再记 submitted）由触发器拒。platform_evidence/verified_at 仅
# --verify 时落（fetch_alpha_status 原文 JSON + 机器取证时间），纯人证为 NULL——
# 「有核验/无核验」在数据层可分，不靠读自由文本猜。人证时间另记 evidenced_at
# （平台状态有时间性，见 memory wq-platform-behavior-map 第 5 条）。
_SUBMISSIONS_DDL = """
CREATE TABLE IF NOT EXISTS submissions (
  submission_id TEXT PRIMARY KEY NOT NULL,
  confirmation_id TEXT NOT NULL REFERENCES confirmations,
  wq_alpha_id TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('submitted','active')),
  submitted_by TEXT NOT NULL CHECK(length(trim(replace(replace(replace(replace(replace(submitted_by,
    char(9), ''), char(10), ''), char(11), ''), char(12), ''), char(13), ''))) > 0),
  evidence TEXT NOT NULL CHECK(length(trim(replace(replace(replace(replace(replace(evidence,
    char(9), ''), char(10), ''), char(11), ''), char(12), ''), char(13), ''))) > 0),
  -- 双谱系轮 1（A-6/B-P2）下沉到 DDL 的核验列防线（Python 闸之外，拦裸 SQL）：
  -- ① 成对出现/成对缺省；② 时间列 Z 形态 GLOB（normalize 后恒单形态，照 grants
  --    not_before/not_after 同款）；③ platform_evidence 非空时必须合法 JSON
  --    （json_valid；'null' 字面量在 SQLite 里合法 JSON——非对象形态由
  --    trg_submissions_insert_binding 之后仍放行、渲染层容错占位兜底）。
  -- ⚠️ 全 Cc 拦截在 SQL 表达不成比例（replace 链要写 32 层）——Cc 权威防线是
  --    Python 层 _text_gate/has_control_characters（CLI 与直调同一套），此处声明。
  evidenced_at TEXT NOT NULL
    CHECK(evidenced_at GLOB '????-??-??T??:??:??Z'),
  platform_evidence TEXT
    CHECK((platform_evidence IS NULL) = (verified_at IS NULL)
          AND (platform_evidence IS NULL OR json_valid(platform_evidence))),
  verified_at TEXT
    CHECK(verified_at IS NULL OR verified_at GLOB '????-??-??T??:??:??Z'),
  recorded_at TEXT NOT NULL,
  UNIQUE (wq_alpha_id, state)
);
-- 绑定（同 trg_confirmations_insert_binding 纪律）：confirmation 必须在案、
-- Alpha 一致、其 outcome 已是 recognized_factor——Submit 是认可因子的下游事件，
-- 非认可因子（如账本 no_value 的平台 ACTIVE 个案）结构上进不来，回填另案。
CREATE TRIGGER IF NOT EXISTS trg_submissions_insert_binding
BEFORE INSERT ON submissions
WHEN NOT EXISTS (
  SELECT 1 FROM confirmations c
  JOIN outcomes o ON o.outcome_id = c.outcome_id
  WHERE c.confirmation_id = NEW.confirmation_id
    AND c.wq_alpha_id = NEW.wq_alpha_id
    AND o.outcome_class = 'recognized_factor')
  OR (NEW.state = 'submitted' AND EXISTS (
      SELECT 1 FROM submissions s
      WHERE s.wq_alpha_id = NEW.wq_alpha_id AND s.state = 'active'))
BEGIN
  SELECT RAISE(ABORT, '提交行绑定不成立（非认可因子 / Alpha 不符）或状态回退（active 后不许再记 submitted）');
END;
CREATE TRIGGER IF NOT EXISTS trg_submissions_no_update
BEFORE UPDATE ON submissions
BEGIN
  SELECT RAISE(ABORT, '提交行是不可变的审计事实，不许改');
END;
CREATE TRIGGER IF NOT EXISTS trg_submissions_no_delete
BEFORE DELETE ON submissions
BEGIN
  SELECT RAISE(ABORT, '提交行是不可变的审计事实，不许删');
END;
"""

# v20→v21（issue #135 下半场）：平台在池核对层。**为什么不并进 submissions**——
# 两者是不同强度的证据，混在一处日后分不清哪条是人确认的：
#   ① submissions 是**人手记账**：认可是前提（触发器强制绑认可因子）、
#      append-only、不可变，一次断言就定死；
#   ② 本表是**平台事实的缓存**：对**非认可因子**同样成立（实证 A10jgdgg 是
#      operational_error 却在池——那不是漏记账，是结构上没路可记），且可随时
#      重新观测复验。
# 设计空间的禁区判据 = submissions ∪ (本表 platform_status='ACTIVE')。
#
# 一行一个 alpha（主键即身份）；重复核验**刷新** last_verified_at 与证据原文，
# first_verified_at 只在初见时写一次（历史不丢）。**单调**：一旦 ACTIVE 不许被
# 后续观测降级——池子只增不减，设计时按最坏避开。两处防线与 submissions 同款
# （upsert 的 WHERE 自守 + 触发器兜裸 SQL）。
_POOL_MEMBERS_DDL = """
CREATE TABLE IF NOT EXISTS pool_members (
  wq_alpha_id TEXT PRIMARY KEY NOT NULL,
  -- 平台 /alphas/{id} 的 status 原文（ACTIVE / UNSUBMITTED / …）。**不设白名单**：
  -- 平台加新取值时这里不该成为第二份真相——判据只认 ACTIVE，别的一律不进禁区
  platform_status TEXT NOT NULL CHECK(length(trim(replace(replace(replace(replace(replace(platform_status,
    char(9), ''), char(10), ''), char(11), ''), char(12), ''), char(13), ''))) > 0),
  -- 平台自己给的提交时间（dateSubmitted 归一成 UTC Z；未提交则 NULL）。单列一栏
  -- 而非埋在 JSON 里：回填 submissions 时它就是 evidenced_at 的来源
  date_submitted TEXT CHECK(date_submitted IS NULL OR date_submitted GLOB '????-??-??T??:??:??Z'),
  -- 平台原始响应——审计留痕，不解析成列（平台加字段不该逼这里加列）
  platform_evidence TEXT NOT NULL CHECK(json_valid(platform_evidence)),
  first_verified_at TEXT NOT NULL CHECK(first_verified_at GLOB '????-??-??T??:??:??Z'),
  last_verified_at TEXT NOT NULL CHECK(last_verified_at GLOB '????-??-??T??:??:??Z'),
  -- 谁核对的（命令名）——与陈旧提示一起回答「这些数是哪来的」
  source TEXT NOT NULL CHECK(length(trim(source)) > 0)
);

-- 裸 SQL 兜底（upsert 那条 UPDATE 自带 WHERE 自守，正常路径不会走到这里）
CREATE TRIGGER IF NOT EXISTS trg_pool_members_no_regress
BEFORE UPDATE ON pool_members
WHEN OLD.platform_status = 'ACTIVE' AND NEW.platform_status <> 'ACTIVE'
BEGIN
  SELECT RAISE(ABORT, '在池是不可逆事实：ACTIVE 不许被后续观测降级（池子只增不减）');
END;
"""

# v21→v22（issue #135 下半场）：补 BEFORE DELETE 兜「整行换掉」那条路。
# **为什么单列一版而不是塞进 v21 那段**：v21 已被本分支迁过的库（本机台账、验证副本）
# 版本戳已是 21，再改 v21 的文本对它们永不生效——与 v18→v19 同一条理由（见下）。
#
# ⚠️ **只有 BEFORE UPDATE 拦不住 `INSERT OR REPLACE`**：REPLACE 的冲突解决是
# 「先删旧行再插新行」，那条隐式 DELETE 只受 DELETE 触发器管 ⇒ 一条
# `INSERT OR REPLACE INTO pool_members`（同 wq_alpha_id）就能把 ACTIVE 行整行换成
# 未提交态，而 no_regress 一声不响。仓库为此付过学费（2026-09-19，#96 双谱系轮 1
# codex A-4：candidates 的 file_sha256 被 REPLACE 静默换掉）——**这就是那条教训在
# 本表的同型**：不可逆防线要 UPDATE / DELETE 两条路各设一道。
# 生效前提是 `PRAGMA recursive_triggers = ON`（Store.conn 惰性初始化处已设）——
# SQLite 规定：REPLACE 的隐式 DELETE **只在 recursive_triggers 打开时**触发 DELETE 触发器。
#
# 只拦 ACTIVE 行：非 ACTIVE 是普通的「平台事实缓存」，该能删能刷（否则陈旧行永远清不掉）；
# 而 ACTIVE 一旦成立即为不可逆事实——池子只增不减，设计时按最坏避开。
_POOL_MEMBERS_DELETE_GUARD = """
CREATE TRIGGER IF NOT EXISTS trg_pool_members_no_active_delete
BEFORE DELETE ON pool_members
WHEN OLD.platform_status = 'ACTIVE'
BEGIN
  SELECT RAISE(ABORT, '在池是不可逆事实：ACTIVE 行不许删（池子只增不减；INSERT OR REPLACE 的隐式 DELETE 同样走这里）');
END;
"""

# v22→v23：把「ACTIVE 不可逆」从**连接级**提到**库级**。
# **为什么还要一道**：上面那条 BEFORE DELETE 够不够，取决于 `PRAGMA recursive_triggers`
# 开没开——那是**连接**设置，不是库的属性。仓内写路径（`Store.conn`）开了，但任何
# 裸 sqlite3 连接（运维直连、日后的工具脚本）都没开，REPLACE 在那条连接上会**静默**
# 把 ACTIVE 行换掉，内存里记的「运维自己开」防不住没读文档的人。
#
# ⭐ 这条 BEFORE INSERT **不依赖 recursive_triggers**：REPLACE 的冲突解决在
# 「先删后插」之前仍要过 BEFORE INSERT，实测（裸连接、pragma 默认 OFF）拦得住，
# 且非 ACTIVE 行照旧可以 REPLACE（该能刷）。判据用 EXISTS 而不是「NEW 是不是 ACTIVE」：
# 拦的是「把已在案的 ACTIVE 换成别的态」，不是「写入一个 ACTIVE」。
_POOL_MEMBERS_INSERT_GUARD = """
CREATE TRIGGER IF NOT EXISTS trg_pool_members_no_replace_regress
BEFORE INSERT ON pool_members
WHEN EXISTS (SELECT 1 FROM pool_members p
              WHERE p.wq_alpha_id = NEW.wq_alpha_id
                AND p.platform_status = 'ACTIVE')
 AND NEW.platform_status <> 'ACTIVE'
BEGIN
  SELECT RAISE(ABORT, '在池是不可逆事实：不许用 REPLACE 把 ACTIVE 行换成别的态（这条不依赖 recursive_triggers）');
END;
"""

# v23→v24：主键即平台对象身份，**不许改写**——堵 `UPDATE OR REPLACE` 换主键顶掉 ACTIVE 行。
# **为什么前两道盖不住**（2026-09-20 双谱系轮 2 · A 谱系 P1，实测复现）：裸连接上
#   `UPDATE OR REPLACE ... SET wq_alpha_id = <另一行> [, platform_status = 非 ACTIVE]`
# 打中另一行时，冲突解决是「删掉被撞的那行」——而被改的那行 OLD 不是 ACTIVE，臂一
# 不成立；BEFORE INSERT 压根不参与 UPDATE；隐式 DELETE 又要 recursive_triggers=ON，
# 臂三也不触发。实测结果：ACTIVE 行**整行消失**，库里只剩一条非 ACTIVE 行。
# 前三道的思路都是「管状态 / 管删除」，这条管的是**身份**——身份不可改写是表自身的
# 形状（一 alpha 一行，主键就是平台 ID），与 ACTIVE 无关，故对全表生效、对任何连接
# 生效、不依赖 recursive_triggers，也不看 NEW/OLD 的状态。
_POOL_MEMBERS_REKEY_GUARD = """
CREATE TRIGGER IF NOT EXISTS trg_pool_members_no_rekey
BEFORE UPDATE ON pool_members
WHEN NEW.wq_alpha_id <> OLD.wq_alpha_id
BEGIN
  SELECT RAISE(ABORT, '主键即平台对象身份，不许改写：UPDATE OR REPLACE 能借换键顶掉另一行（含 ACTIVE 行）');
END;
"""

DDL = f"""
CREATE TABLE IF NOT EXISTS candidates (
  candidate_id TEXT PRIMARY KEY NOT NULL,
  source TEXT NOT NULL CHECK(source IN ('replay','generated')),
  file_ref TEXT NOT NULL,
  -- 内容寻址：同一份候选文件只许登记一次——同内容换 ID 重复登记 = 研究分母双计
  file_sha256 TEXT NOT NULL UNIQUE,
  origin_ref TEXT,
  registered_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS grants (
  grant_id TEXT PRIMARY KEY NOT NULL,
  scope_region TEXT NOT NULL CHECK(scope_region='USA'),
  scope_universe TEXT NOT NULL CHECK(scope_universe='TOP3000'),
  scope_delay INTEGER NOT NULL CHECK(scope_delay=1),
  -- typeof 守卫：SQLite 类型亲和让文本 'abc'>0 为真，没有它预算列能落毒
  max_simulations INTEGER NOT NULL CHECK(typeof(max_simulations)='integer' AND max_simulations>0),
  -- 时限只收 UTC Z 形态：DDL 层保外形（GLOB），日历语义在 register_grant 入口验
  -- （GLOB 拦不住 9999-99-99——裸 SQL 兜底接受外形垃圾，窗口比较按字符串自然失败）
  not_before TEXT CHECK(not_before IS NULL OR not_before GLOB '????-??-??T??:??:??Z'),
  not_after TEXT CHECK(not_after IS NULL OR not_after GLOB '????-??-??T??:??:??Z'),
  authorized_by TEXT NOT NULL,
  intent TEXT NOT NULL,
  -- 内容寻址：同一份授权文件只许登记一次——同内容换 grant_id 再登记 = 同一授权领两次额度
  file_sha256 TEXT NOT NULL UNIQUE,
  registered_at TEXT NOT NULL,
  -- 授权形态（issue #14 日预算闸）：one_shot=一次性额度（plan 直接挂）；
  -- standing=日预算常设授权（制度授权，plan 不可直接挂，只许派生）；
  -- daily=standing 派生的当日行（机器生成，额度每日重置靠新行实现）。
  -- 存量库经 ALTER ADD COLUMN 默认 one_shot，既有语义零变化
  kind TEXT NOT NULL DEFAULT 'one_shot'
    CHECK(kind IN ('one_shot','standing','daily'))
);

CREATE TABLE IF NOT EXISTS plans (
  plan_id TEXT PRIMARY KEY NOT NULL,
  grant_id TEXT NOT NULL REFERENCES grants,
  candidate_id TEXT NOT NULL REFERENCES candidates,
  -- 候选来源不在这里冗余存：plan 的 source 永远等于其 candidate 的 source（FK 保证），
  -- 冗余列会让「replay 候选 + generated 计划」这种自相矛盾的行成为可能
  sim_settings TEXT NOT NULL,
  gates TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attempts (
  attempt_id TEXT PRIMARY KEY NOT NULL,
  plan_id TEXT NOT NULL REFERENCES plans,
  attempt_no INTEGER NOT NULL,
  status TEXT NOT NULL CHECK(status IN
    ('created','submitting','submitted','ambiguous','completed','failed')),
  -- 列级身份约束（不依赖状态）：Location 恒非空白（ambiguous 首落 " " 会楔死）；
  -- 远端 ID 恒在字符域内（GLOB 补集匹配"含非法字符"）
  -- typeof/instr 防 BLOB 与 NUL 后缀（length/GLOB 只看 NUL 前内容——
  -- 带内嵌 NUL 的变体可分别过 UNIQUE，拆分远端身份）
  remote_location TEXT CHECK(remote_location IS NULL OR (
        typeof(remote_location) = 'text' AND instr(remote_location, char(0)) = 0
        AND length(trim(replace(replace(replace(replace(replace(remote_location, char(9), ''),
          char(10), ''), char(11), ''), char(12), ''), char(13), ''))) > 0
        AND remote_location NOT GLOB '*[^A-Za-z0-9:/._?&=%-]*')),
  -- 远端 ID：字符域 + 长度 1..64 + 占位词黑名单（与 valid_remote_id 同强——
  -- 裸 SQL 写 'None'/'unknown'/空串会沿确认链计成功或被写一次锁死）
  simulation_id TEXT CHECK(simulation_id IS NULL OR (
        typeof(simulation_id) = 'text' AND instr(simulation_id, char(0)) = 0
        AND simulation_id NOT GLOB '*[^A-Za-z0-9_-]*'
        AND length(CAST(simulation_id AS BLOB)) BETWEEN 1 AND 64
        AND lower(simulation_id) NOT IN
            ('none','null','unknown','n/a','todo','tbd','fixme'))),
  wq_alpha_id TEXT CHECK(wq_alpha_id IS NULL OR (
        typeof(wq_alpha_id) = 'text' AND instr(wq_alpha_id, char(0)) = 0
        AND wq_alpha_id NOT GLOB '*[^A-Za-z0-9_-]*'
        AND length(CAST(wq_alpha_id AS BLOB)) BETWEEN 1 AND 64
        AND lower(wq_alpha_id) NOT IN
            ('none','null','unknown','n/a','todo','tbd','fixme'))),
  -- 预算消耗事件：进入 submitting（预算门通过、即将 POST）即预占，单调不返还
  consumed_at TEXT,
  -- 每次状态迁移落位：卡 submitting 多久、什么时候进的终态，恢复与排查都靠它
  status_entered_at TEXT NOT NULL CHECK(status_entered_at GLOB '????-??-??T??:??:??Z'),
  idempotency_key TEXT NOT NULL UNIQUE,
  error TEXT,
  -- 审计时间戳列 GLOB 兜底（乱时间破坏 list_inflight 排序；NULL 放行——未到达的终态）
  submitted_at TEXT CHECK(submitted_at IS NULL OR submitted_at GLOB '????-??-??T??:??:??Z'),
  completed_at TEXT CHECK(completed_at IS NULL OR completed_at GLOB '????-??-??T??:??:??Z'),
  failed_at TEXT CHECK(failed_at IS NULL OR failed_at GLOB '????-??-??T??:??:??Z'),
  UNIQUE(plan_id, attempt_no),
  -- 严格正整数：类型亲和下文本/浮点会被转穿，typeof 在亲和之后判
  CHECK (typeof(attempt_no) = 'integer' AND attempt_no > 0),
  -- submitted/completed 必须持有非空白 Location，否则恢复只能重发 POST，炸穿 exactly-once
  -- （写一次守卫随后禁止补正，空白 Location 会让远端副作用永久失联）
  -- NULL 必须显式拦：length(NULL) 是 NULL，false OR NULL 仍为 NULL，CHECK 对 NULL 放行。
  -- trim() 默认只去空格不去 TAB/CR/LF——控制空白 Location 一样是失联，全裁
  CHECK (status NOT IN ('submitted','completed')
         OR (remote_location IS NOT NULL
             AND length(trim(replace(replace(replace(replace(replace(remote_location, char(9), ''),
                char(10), ''), char(11), ''), char(12), ''), char(13), ''))) > 0))
  -- sim 完成 = alpha 已知：没落 alpha 的 completed 是渲染不出卡、确认不了的死账
  CHECK (status != 'completed'
         OR (wq_alpha_id IS NOT NULL
             AND length(trim(replace(replace(replace(replace(replace(wq_alpha_id, char(9), ''),
                char(10), ''), char(11), ''), char(12), ''), char(13), ''))) > 0))
);
-- 远端副作用最多归属一个 attempt（部分唯一索引，NULL 不参与）；
-- remote_location 同样唯一：两个 attempt 轮询同一远端任务 = 同一副作用两头记账
CREATE UNIQUE INDEX IF NOT EXISTS idx_attempts_simulation_id
  ON attempts(simulation_id) WHERE simulation_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_attempts_alpha_id
  ON attempts(wq_alpha_id) WHERE wq_alpha_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_attempts_remote_location
  ON attempts(remote_location) WHERE remote_location IS NOT NULL;

CREATE TABLE IF NOT EXISTS observations (
  obs_id TEXT PRIMARY KEY NOT NULL
    CHECK(typeof(obs_id) = 'text' AND instr(obs_id, char(0)) = 0
          AND length(CAST(obs_id AS BLOB)) = 64 AND obs_id NOT GLOB '*[^0-9a-f]*'),
  attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts,
  file_path TEXT NOT NULL,
  captured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outcomes (
  outcome_id TEXT PRIMARY KEY NOT NULL,
  attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts,
  outcome_class TEXT NOT NULL CHECK(outcome_class IN
    ('pending','recognized_factor','effective_negative','no_value','operational_error')),
  counts_as_success INTEGER NOT NULL CHECK(counts_as_success IN (0,1)),
  research_denominator TEXT NOT NULL CHECK(research_denominator IN ('included','excluded')),
  -- 证据来源红线持久化：SQL 层直接管「非 wq_brain 永不进 pending/recognized」
  evidence_origin TEXT NOT NULL CHECK(evidence_origin IN ('wq_brain','local_executor')),
  decision_effect TEXT NOT NULL,
  simulation_status TEXT NOT NULL CHECK(simulation_status IN ('completed','not_completed')),
  check_status TEXT NOT NULL CHECK(check_status IN ('passed','failed','not_run')),
  correlation_status TEXT NOT NULL CHECK(correlation_status IN ('passed','failed','not_run')),
  audit_status TEXT NOT NULL CHECK(audit_status IN ('passed','failed','not_run')),
  metrics TEXT,
  checks TEXT,
  -- 运行证据（判定卡同字段）：operational_error 必须非空白且非 none，其余类恒 none
  operational_evidence TEXT NOT NULL
    CHECK (outcome_class != 'operational_error'
           OR (length(trim(replace(replace(replace(replace(replace(operational_evidence,
             char(9), ''), char(10), ''), char(11), ''), char(12), ''), char(13), ''))) > 0
               AND lower(operational_evidence) NOT IN
                   ('none','null','unknown','n/a','na','todo','tbd','fixme'))),
  classified_at TEXT NOT NULL,
  classifier_version TEXT NOT NULL,
  -- 跨列一致性（与判定卡契约同规则，真相源不接受契约不许的状态）：
  CHECK (outcome_class = 'operational_error' OR operational_evidence = 'none'),
  CHECK (counts_as_success = 0 OR outcome_class = 'recognized_factor'),
  -- 可信研究类（非运行故障）必须平台证据 + sim 完成 + 审计过——
  -- 否则会出现「落了账却永远渲染不成合法 dossier」的脏分母
  CHECK (outcome_class = 'operational_error'
         OR (evidence_origin = 'wq_brain' AND simulation_status = 'completed'
             AND audit_status = 'passed')),
  CHECK (outcome_class != 'pending' OR
         (simulation_status = 'completed' AND check_status = 'passed'
          AND correlation_status = 'passed' AND audit_status = 'passed'
          AND research_denominator = 'included')),
  CHECK (outcome_class NOT IN ('effective_negative','no_value')
         OR research_denominator = 'included'),
  CHECK (outcome_class != 'operational_error' OR research_denominator = 'excluded'),
  -- audit（我方审计轨迹完整）任何分类都必须 passed，与判定卡矩阵同规则
  CHECK (audit_status = 'passed')
);

CREATE TABLE IF NOT EXISTS confirmations (
  confirmation_id TEXT PRIMARY KEY NOT NULL,
  outcome_id TEXT NOT NULL UNIQUE REFERENCES outcomes,  -- 一个 outcome 只许确认一次
  wq_alpha_id TEXT NOT NULL UNIQUE,
  -- 非空白在落行时就拦：一行垃圾确认（纯空白反馈）会靠 UNIQUE + 不可改删
  -- 把整个 outcome 永久楔死（既不能重新合法确认，也不能删）
  confirmed_by TEXT NOT NULL CHECK(length(trim(replace(replace(replace(replace(replace(confirmed_by,
    char(9), ''), char(10), ''), char(11), ''), char(12), ''), char(13), ''))) > 0),
  feedback TEXT NOT NULL CHECK(length(trim(replace(replace(replace(replace(replace(feedback,
    char(9), ''), char(10), ''), char(11), ''), char(12), ''), char(13), ''))) > 0),
  evidence_ref TEXT NOT NULL,
  confirmed_at TEXT NOT NULL
);

-- 确认行落库即验绑定：outcome 必须 pending、Alpha=attempt 落账值、证据=该 attempt
-- 观测、确认人/反馈非空白——错绑确认行进不来（进来就靠 UNIQUE 把 outcome 楔死）
CREATE TRIGGER IF NOT EXISTS trg_confirmations_insert_binding
BEFORE INSERT ON confirmations
WHEN NOT EXISTS (
  SELECT 1 FROM outcomes o
  JOIN attempts a ON a.attempt_id = o.attempt_id
  JOIN observations obs ON obs.attempt_id = o.attempt_id
  WHERE o.outcome_id = NEW.outcome_id
    AND o.outcome_class = 'pending'
    AND a.wq_alpha_id = NEW.wq_alpha_id
    AND obs.obs_id = NEW.evidence_ref
    AND length(trim(replace(replace(replace(replace(replace(NEW.confirmed_by, char(9), ''),
      char(10), ''), char(11), ''), char(12), ''), char(13), ''))) > 0
    AND length(trim(replace(replace(replace(replace(replace(NEW.feedback, char(9), ''),
      char(10), ''), char(11), ''), char(12), ''), char(13), ''))) > 0)
BEGIN
  SELECT RAISE(ABORT, '确认行绑定不成立（outcome 非 pending / Alpha 不符 / 证据不符 / 空白反馈）');
END;
-- 确认落行即自动晋升（按候选来源计 counts）：INSERT 与晋升不许分离——
-- 孤立的合法确认行会把 pending 永久楔死（UNIQUE + 不可改删 + confirm() 再插必撞）
CREATE TRIGGER IF NOT EXISTS trg_confirmations_auto_promote
AFTER INSERT ON confirmations
BEGIN
  UPDATE outcomes SET
    outcome_class = 'recognized_factor',
    counts_as_success = (SELECT CASE WHEN c.source = 'replay' THEN 0 ELSE 1 END
                         FROM plans p JOIN candidates c ON c.candidate_id = p.candidate_id
                         WHERE p.plan_id = (SELECT plan_id FROM attempts a
                                            WHERE a.attempt_id =
                                                  (SELECT attempt_id FROM outcomes o
                                                   WHERE o.outcome_id = NEW.outcome_id))),
    decision_effect = 'promote_to_factors'
  WHERE outcome_id = NEW.outcome_id AND outcome_class = 'pending';
END;
-- 认可只能由人工确认产生（SQL 兜底，绕过 record_outcome/confirm 的直写也拦）：
-- ① 新落账不得直接是 recognized_factor；② 晋升必须从 pending 出发、已有绑定成立的
-- 确认行（Alpha=attempt 落账值、证据=该 attempt 观测、确认人/反馈非空白）、
-- 计数符合候选来源（replay 恒 0）；③ 确认行落定后不可改不可删（审计事实）
CREATE TRIGGER IF NOT EXISTS trg_outcomes_no_direct_recognized
AFTER INSERT ON outcomes
WHEN NEW.outcome_class = 'recognized_factor'
BEGIN
  SELECT RAISE(ABORT, 'recognized_factor 只能由 confirm() 从 pending 晋升');
END;
CREATE TRIGGER IF NOT EXISTS trg_outcomes_promote_requires_confirmation
AFTER UPDATE OF outcome_class ON outcomes
WHEN NEW.outcome_class = 'recognized_factor'
BEGIN
  SELECT CASE WHEN OLD.outcome_class != 'pending' THEN
    RAISE(ABORT, '晋升只能从 pending 出发') END;
  SELECT CASE WHEN NOT EXISTS (
    SELECT 1 FROM attempts a WHERE a.attempt_id = NEW.attempt_id
      AND a.status = 'completed' AND a.consumed_at IS NOT NULL
      AND a.remote_location IS NOT NULL) THEN
    RAISE(ABORT, '晋升要求 attempt 已完成（completed+已消耗+有 Location）') END;
  SELECT CASE WHEN NOT EXISTS (
    SELECT 1 FROM confirmations c
    JOIN attempts a ON a.attempt_id = NEW.attempt_id
    JOIN observations o ON o.attempt_id = NEW.attempt_id
    WHERE c.outcome_id = NEW.outcome_id
      AND c.wq_alpha_id = a.wq_alpha_id
      AND c.evidence_ref = o.obs_id
      AND length(trim(replace(replace(replace(replace(replace(c.confirmed_by, char(9), ''),
        char(10), ''), char(11), ''), char(12), ''), char(13), ''))) > 0
      AND length(trim(replace(replace(replace(replace(replace(c.feedback, char(9), ''),
        char(10), ''), char(11), ''), char(12), ''), char(13), ''))) > 0) THEN
    RAISE(ABORT, '晋升 recognized_factor 必须有绑定成立的确认行（Alpha/证据/非空反馈）') END;
  SELECT CASE WHEN NEW.counts_as_success != (
    SELECT CASE WHEN c.source = 'replay' THEN 0 ELSE 1 END
    FROM plans p JOIN candidates c ON c.candidate_id = p.candidate_id
    WHERE p.plan_id = (SELECT plan_id FROM attempts WHERE attempt_id = NEW.attempt_id)) THEN
    RAISE(ABORT, 'counts_as_success 必须由候选来源决定（replay 恒 0）') END;
  -- 晋升同语句不许夹带私货：recognized 完整矩阵必须同时成立
  -- （两门 passed、included、promote_to_factors、平台来源、sim 完成、审计过）
  SELECT CASE WHEN NEW.check_status != 'passed' OR NEW.correlation_status != 'passed'
    OR NEW.research_denominator != 'included' OR NEW.decision_effect != 'promote_to_factors'
    OR NEW.evidence_origin != 'wq_brain' OR NEW.simulation_status != 'completed'
    OR NEW.audit_status != 'passed' THEN
    RAISE(ABORT, '晋升语句必须满足 recognized 完整矩阵（不许夹带 failed 门/错 decision）') END;
END;
CREATE TRIGGER IF NOT EXISTS trg_confirmations_no_update
BEFORE UPDATE ON confirmations
BEGIN
  SELECT RAISE(ABORT, '确认行是不可变的审计事实，不许改');
END;
CREATE TRIGGER IF NOT EXISTS trg_confirmations_no_delete
BEFORE DELETE ON confirmations
BEGIN
  SELECT RAISE(ABORT, '确认行是不可变的审计事实，不许删');
END;
{_SUBMISSIONS_DDL}{_POOL_MEMBERS_DDL}{_POOL_MEMBERS_DELETE_GUARD}{_POOL_MEMBERS_INSERT_GUARD}{_POOL_MEMBERS_REKEY_GUARD}
-- 认可结局落定即不可变：降级、灌 counts、改门槛都拦（审计链不许自相矛盾）
CREATE TRIGGER IF NOT EXISTS trg_recognized_immutable
BEFORE UPDATE ON outcomes
WHEN OLD.outcome_class = 'recognized_factor'
BEGIN
  SELECT RAISE(ABORT, 'recognized_factor 是不可变终态，不许改');
END;
-- 预算消耗事件单调：已落位的 consumed_at 不许清空或改写，已消耗的 attempt 不许删
-- （裸 SQL 抹掉消耗 = 额度复活 = 双花窗口）
CREATE TRIGGER IF NOT EXISTS trg_consumed_at_monotonic
BEFORE UPDATE OF consumed_at ON attempts
WHEN OLD.consumed_at IS NOT NULL
  AND (NEW.consumed_at IS NULL OR NEW.consumed_at != OLD.consumed_at)
BEGIN
  SELECT RAISE(ABORT, 'consumed_at 是单调事件，不许清空或改写');
END;
CREATE TRIGGER IF NOT EXISTS trg_consumed_attempt_no_delete
BEFORE DELETE ON attempts
WHEN OLD.consumed_at IS NOT NULL
BEGIN
  SELECT RAISE(ABORT, '已消耗预算的 attempt 是审计事实，不许删');
END;
-- 审计表行级删除全禁（负例明文的攻击面：删 no_value 缩分母、抽掉认可证据链）。
-- dev 期重来 = 删库文件重建，不需要行级删除。
CREATE TRIGGER IF NOT EXISTS trg_outcomes_no_delete
BEFORE DELETE ON outcomes
BEGIN
  SELECT RAISE(ABORT, 'outcomes 是审计事实，不许行级删除（重来删库文件）');
END;
CREATE TRIGGER IF NOT EXISTS trg_observations_no_delete
BEFORE DELETE ON observations
BEGIN
  SELECT RAISE(ABORT, 'observations 是审计事实，不许行级删除（重来删库文件）');
END;
-- 登记即不可变：candidates/grants/plans 改数值 = 换内容 ID 重新登记——
-- 裸 UPDATE grants 扩额度、UPDATE candidates 洗 replay→generated 都在此拦
CREATE TRIGGER IF NOT EXISTS trg_candidates_no_update
BEFORE UPDATE ON candidates
BEGIN
  SELECT RAISE(ABORT, 'candidates 登记即不可变：改内容 = 新内容 ID 重新登记');
END;
CREATE TRIGGER IF NOT EXISTS trg_candidates_no_delete
BEFORE DELETE ON candidates
BEGIN
  SELECT RAISE(ABORT, 'candidates 登记即不可变：改内容 = 新内容 ID 重新登记');
END;
CREATE TRIGGER IF NOT EXISTS trg_grants_no_update
BEFORE UPDATE ON grants
BEGIN
  SELECT RAISE(ABORT, 'grants 登记即不可变：改数值 = 新授权文件重新登记');
END;
CREATE TRIGGER IF NOT EXISTS trg_grants_no_delete
BEFORE DELETE ON grants
BEGIN
  SELECT RAISE(ABORT, 'grants 登记即不可变：改数值 = 新授权文件重新登记');
END;
CREATE TRIGGER IF NOT EXISTS trg_plans_no_update
BEFORE UPDATE ON plans
BEGIN
  SELECT RAISE(ABORT, 'plans 是不可变计划，不许改不许删');
END;
CREATE TRIGGER IF NOT EXISTS trg_plans_no_delete
BEFORE DELETE ON plans
BEGIN
  SELECT RAISE(ABORT, 'plans 是不可变计划，不许改不许删');
END;
-- attempts 的身份与远端标识：SQL 层写一次（Python 入口守卫的同构兜底）——
-- 裸改 wq_alpha_id 会让已落定的确认与 attempt 落账值脱钩；NULL→值 的补登不受影响
CREATE TRIGGER IF NOT EXISTS trg_attempts_ids_write_once
BEFORE UPDATE OF attempt_id, attempt_no, idempotency_key, plan_id,
  remote_location, simulation_id, wq_alpha_id ON attempts
WHEN NEW.attempt_id IS NULL OR NEW.attempt_id != OLD.attempt_id
  OR NEW.attempt_no != OLD.attempt_no
  OR NEW.idempotency_key != OLD.idempotency_key
  OR (OLD.plan_id IS NOT NULL AND (NEW.plan_id IS NULL OR NEW.plan_id != OLD.plan_id))
  OR (OLD.remote_location IS NOT NULL AND (NEW.remote_location IS NULL OR NEW.remote_location != OLD.remote_location))
  OR (OLD.simulation_id IS NOT NULL AND (NEW.simulation_id IS NULL OR NEW.simulation_id != OLD.simulation_id))
  OR (OLD.wq_alpha_id IS NOT NULL AND (NEW.wq_alpha_id IS NULL OR NEW.wq_alpha_id != OLD.wq_alpha_id))
BEGIN
  SELECT RAISE(ABORT, 'attempts 的身份/计划/远端标识写一次不可改');
END;
-- 状态机 SQL 兜底：完整迁移对白名单（比秩比较严——裸 SQL 前跳 created→submitting
-- 会绕过 start_submission 的预算门再 POST；同时进提交态必须已消耗，双保险）
CREATE TRIGGER IF NOT EXISTS trg_attempts_status_rank
BEFORE UPDATE OF status ON attempts
WHEN NOT (
    (OLD.status = 'created' AND NEW.status IN ('submitting', 'failed'))
 OR (OLD.status = 'submitting' AND NEW.status IN ('submitted', 'ambiguous', 'failed'))
 OR (OLD.status = 'submitted' AND NEW.status IN ('completed', 'failed'))
 OR (OLD.status = 'ambiguous' AND NEW.status IN ('submitted', 'failed'))
  )
  OR (NEW.status IN ('submitting', 'submitted', 'ambiguous', 'completed')
      AND NEW.consumed_at IS NULL)
  -- created→submitting 必须过预算门+时窗（与 start_submission 同一道判定；
  -- 裸 SQL 绕过 Python 入口的口子在此封死）
  OR (OLD.status = 'created' AND NEW.status = 'submitting' AND (
        (SELECT COUNT(*) FROM attempts a2 JOIN plans p2 ON p2.plan_id = a2.plan_id
         WHERE p2.grant_id = (SELECT p.grant_id FROM plans p
                              WHERE p.plan_id = NEW.plan_id)
           AND a2.consumed_at IS NOT NULL)
        >= (SELECT g.max_simulations FROM grants g
            WHERE g.grant_id = (SELECT p.grant_id FROM plans p
                                WHERE p.plan_id = NEW.plan_id))
     OR NOT EXISTS (SELECT 1 FROM grants g
                    WHERE g.grant_id = (SELECT p.grant_id FROM plans p
                                        WHERE p.plan_id = NEW.plan_id)
                      AND (g.not_before IS NULL
                           OR g.not_before <= strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
                      AND (g.not_after IS NULL
                           OR g.not_after >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now')))))
BEGIN
  SELECT RAISE(ABORT, 'status 非法迁移/未消耗先提交/预算或时窗不过（状态机 SQL 兜底）');
END;
-- 远端标识首落须随对应迁移：Location 只随 →submitted 落；sim/alpha 随
-- →submitted 或 →completed 落——在 created/submitting 上独立预填会造成
-- 账实分裂（旧 Location 被当新提交结果，或真 POST 撞写一次守卫）
CREATE TRIGGER IF NOT EXISTS trg_attempts_remote_first_landing
BEFORE UPDATE OF remote_location, simulation_id, wq_alpha_id ON attempts
WHEN (NEW.remote_location IS NOT NULL AND OLD.remote_location IS NULL
      AND NEW.status NOT IN ('submitted'))
  OR (NEW.simulation_id IS NOT NULL AND OLD.simulation_id IS NULL
      AND NEW.status NOT IN ('submitted','completed'))
  OR (NEW.wq_alpha_id IS NOT NULL AND OLD.wq_alpha_id IS NULL
      AND NEW.status NOT IN ('submitted','completed'))
BEGIN
  SELECT RAISE(ABORT, '远端标识只能随对应状态迁移首次落位（不许在 created/submitting 预填）');
END;
-- 观测行追加后不可改（确认的证据引用不许改向）
CREATE TRIGGER IF NOT EXISTS trg_observations_immutable
BEFORE UPDATE ON observations
BEGIN
  SELECT RAISE(ABORT, 'observations 落行即不可变');
END;
-- attempt 只能以干净 created 落行：裸 INSERT 一个 submitting/submitted 行
-- = 凭空造在途任务（绕预算门、绕轮询契约）
CREATE TRIGGER IF NOT EXISTS trg_attempts_insert_created
BEFORE INSERT ON attempts
WHEN NEW.status != 'created' OR NEW.consumed_at IS NOT NULL
  OR NEW.remote_location IS NOT NULL OR NEW.simulation_id IS NOT NULL
  OR NEW.wq_alpha_id IS NOT NULL
BEGIN
  SELECT RAISE(ABORT, 'attempt 只能以干净 created 落行（在途态/远端标识由后续迁移落）');
END;
-- consumed_at 只许随 created→submitting 首次落位（start_submission 同语句）：
-- 裸 UPDATE 在别的状态上凭空填 consumed_at = 伪造消耗/洗账
CREATE TRIGGER IF NOT EXISTS trg_consumed_at_first_landing
BEFORE UPDATE OF consumed_at ON attempts
WHEN OLD.consumed_at IS NULL AND NEW.consumed_at IS NOT NULL
  AND NOT (OLD.status = 'created' AND NEW.status = 'submitting')
BEGIN
  SELECT RAISE(ABORT, 'consumed_at 只能随 created→submitting 同一语句首次落位');
END;
-- 观测只能落在真正完成的 attempt 上（completed + 已消耗 + 有 Location）：
-- 从 created 伪造观测→pending→确认 的整条裸 SQL 认可链在此断掉
CREATE TRIGGER IF NOT EXISTS trg_observations_insert_completed
BEFORE INSERT ON observations
WHEN NOT EXISTS (
  SELECT 1 FROM attempts a
  WHERE a.attempt_id = NEW.attempt_id
    AND a.status = 'completed' AND a.consumed_at IS NOT NULL
    AND a.remote_location IS NOT NULL)
BEGIN
  SELECT RAISE(ABORT, '观测只能落在 completed 且已消耗、有 Location 的 attempt 上');
END;
-- outcome 落账的生命周期：可信研究类要求 attempt completed + 观测已在；
-- operational_error 允许 completed/failed（规格矩阵）。
-- v15 特例（issue #8）：no_value 允许 failed+error='duplicate_alpha'——重放撞
-- alpha 归属唯一闸的收口（completed 写 alpha 即撞 UNIQUE；观测文件在盘但不进
-- observations 表=completed 专属索引）。该组合出不了认可链（counts=0、仅 pending
-- 可确认、replay 不进 factors），error 值即收口原语的指纹。
CREATE TRIGGER IF NOT EXISTS trg_outcomes_insert_lifecycle
BEFORE INSERT ON outcomes
WHEN (NEW.outcome_class NOT IN ('operational_error', 'no_value') AND NOT EXISTS (
        SELECT 1 FROM attempts a JOIN observations o ON o.attempt_id = a.attempt_id
        WHERE a.attempt_id = NEW.attempt_id
          AND a.status = 'completed' AND a.consumed_at IS NOT NULL
          AND a.remote_location IS NOT NULL))
  OR (NEW.outcome_class = 'no_value' AND NOT EXISTS (
        SELECT 1 FROM attempts a JOIN observations o ON o.attempt_id = a.attempt_id
        WHERE a.attempt_id = NEW.attempt_id
          AND a.status = 'completed' AND a.consumed_at IS NOT NULL
          AND a.remote_location IS NOT NULL)
      AND NOT EXISTS (
        SELECT 1 FROM attempts a
        WHERE a.attempt_id = NEW.attempt_id
          AND a.status = 'failed' AND a.error GLOB 'duplicate_alpha:*;obs=[0-9a-f]*'
          AND a.consumed_at IS NOT NULL
          AND a.remote_location IS NOT NULL))
  OR (NEW.outcome_class = 'operational_error' AND NOT EXISTS (
        SELECT 1 FROM attempts a WHERE a.attempt_id = NEW.attempt_id
          AND a.status IN ('completed','failed')))
BEGIN
  SELECT RAISE(ABORT, 'outcome 生命周期不成立（attempt 未完成/缺观测/状态不符）');
END;
-- pending 是活着却必须无人看守的 outcome：UPDATE 只许 →recognized_factor
-- （auto-promote 语句只改 3 列、矩阵由晋升触发器验）。洗类（pending→operational_error
-- 缩分母/换 no_value）与改 attempt_id 换挂血缘，一条 UPDATE 即可完成且不留审计行——全拒。
-- PR3「人否定」入口落地时扩展白名单（专用原语 + 否定审计行同事务）。
CREATE TRIGGER IF NOT EXISTS trg_pending_outcome_locked
BEFORE UPDATE ON outcomes
WHEN OLD.outcome_class = 'pending'
  AND (NEW.outcome_class != 'recognized_factor' OR NEW.attempt_id != OLD.attempt_id)
BEGIN
  SELECT RAISE(ABORT, 'pending 行只许晋升 recognized_factor（洗类/换挂血缘全拒）');
END;
-- 三类研究终态不可改（pending 保留晋升路径）；recognized 已由不可变触发器锁。
-- 例外一（v16，issue #5 收官）：人决议改判 operational_error→pending——机器把
-- 「check 未就绪」判成运行故障是当时的诚实记录，人核实证据链后可纠正（intent：
-- 维护者是最终定标者）。仅放行此方向且 attempt/计数/分母不动；洗类（→no_value
-- 缩分母等）依旧全拒。列级纪律由 reclassify_to_pending 专用原语控制。
-- 例外二（v18，issue #57 缺口二）：人决议改判 no_value→effective_negative——
-- intent 定义有效负证据的三条判据（证伪假设/封死重复路径/改变下轮预算分配）
-- 分类器只看指标过线判不了，本就只适合人判；no_value 行证据链已完整（check
-- 当场出结论才落账），改判不需重拉取证。仅放行此方向且 attempt/计数/分母不动、
-- decision_effect 钉 block_resubmission。
{_TERMINAL_TRIGGER_DDL}
"""

# v14→v15 迁移（issue #8）：DROP+CREATE 换 trg_outcomes_insert_lifecycle——
# IF NOT EXISTS 对已存在的触发器静默失效，必须显式替换。其余 DDL 不变；
# 数据全保留（这是台账含真实预算记录后的首个真迁移，不再是删库重建）。
_MIGRATION_14_15 = """
DROP TRIGGER IF EXISTS trg_outcomes_insert_lifecycle;
CREATE TRIGGER trg_outcomes_insert_lifecycle
BEFORE INSERT ON outcomes
WHEN (NEW.outcome_class NOT IN ('operational_error', 'no_value') AND NOT EXISTS (
        SELECT 1 FROM attempts a JOIN observations o ON o.attempt_id = a.attempt_id
        WHERE a.attempt_id = NEW.attempt_id
          AND a.status = 'completed' AND a.consumed_at IS NOT NULL
          AND a.remote_location IS NOT NULL))
  OR (NEW.outcome_class = 'no_value' AND NOT EXISTS (
        SELECT 1 FROM attempts a JOIN observations o ON o.attempt_id = a.attempt_id
        WHERE a.attempt_id = NEW.attempt_id
          AND a.status = 'completed' AND a.consumed_at IS NOT NULL
          AND a.remote_location IS NOT NULL)
      AND NOT EXISTS (
        SELECT 1 FROM attempts a
        WHERE a.attempt_id = NEW.attempt_id
          AND a.status = 'failed' AND a.error GLOB 'duplicate_alpha:*;obs=[0-9a-f]*'
          AND a.consumed_at IS NOT NULL
          AND a.remote_location IS NOT NULL))
  OR (NEW.outcome_class = 'operational_error' AND NOT EXISTS (
        SELECT 1 FROM attempts a WHERE a.attempt_id = NEW.attempt_id
          AND a.status IN ('completed','failed')))
BEGIN
  SELECT RAISE(ABORT, 'outcome 生命周期不成立（attempt 未完成/缺观测/状态不符）');
END;
"""

# v15→v16 迁移（issue #5 收官）：DROP+CREATE 换 trg_terminal_outcomes_immutable
# ——加人决议改判唯一出口（operational_error→pending）。WHEN 与 DDL 主文逐字一致
# （test_migration_trigger_when_matches_ddl 锁等价）。
_MIGRATION_15_16 = """
DROP TRIGGER IF EXISTS trg_terminal_outcomes_immutable;
CREATE TRIGGER trg_terminal_outcomes_immutable
BEFORE UPDATE ON outcomes
WHEN OLD.outcome_class IN ('effective_negative','no_value','operational_error')
  AND NOT (OLD.outcome_class IS 'operational_error' AND NEW.outcome_class IS 'pending'
           AND NEW.attempt_id = OLD.attempt_id
           AND NEW.counts_as_success = OLD.counts_as_success
           AND NEW.research_denominator = 'included')
BEGIN
  SELECT RAISE(ABORT, '研究终态不可变：仅人决议可 operational_error→pending（reclassify 专用原语），其余落定即封存');
END;
"""

# v16→v17 迁移（issue #14 日预算闸）：grants 加 kind 列。ALTER ADD COLUMN 带
# CHECK 合法（默认值满足约束）；存量行全落 one_shot，既有语义零变化。列追加在
# 表尾，与 DDL 主文列序一致。
_MIGRATION_16_17 = """
ALTER TABLE grants ADD COLUMN kind TEXT NOT NULL DEFAULT 'one_shot'
  CHECK(kind IN ('one_shot','standing','daily'));
"""

# v19→v20 迁移（issue #96 写/落）：submissions 表 + 触发器。全部 CREATE IF NOT
# EXISTS 幂等（新表新触发器，无 DROP 替换需求），与 _SUBMISSIONS_DDL 单源同文
# ——别名而非第二份拷贝（唯一编码：同样的内容只留一份）。
_MIGRATION_19_20 = _SUBMISSIONS_DDL

# v20→v21 迁移（issue #135 下半场）：pool_members 表 + 单调触发器。同 19→20
# 的形态——全 CREATE IF NOT EXISTS 幂等，无 DROP 替换需求，故与 DDL 主文单源
# 同文（别名而非第二份拷贝）。
_MIGRATION_20_21 = _POOL_MEMBERS_DDL

# v21→v22 迁移（issue #135 下半场）：补 pool_members 的 BEFORE DELETE 兜底（见
# _POOL_MEMBERS_DELETE_GUARD 处的来由）。同 19→20 / 20→21 形态——单条
# CREATE TRIGGER IF NOT EXISTS，幂等，故与 DDL 主文单源同文（别名而非第二份拷贝）。
# **为什么不是把这条触发器加进 _MIGRATION_20_21**：v21 已被本分支迁过的库版本戳已是
# 21，改 v20→v21 那段对它们永不生效——只有往前加一版才追得上（同 _TERMINAL_TRIGGER_DROP
# 处记的那条理由）。
_MIGRATION_21_22 = _POOL_MEMBERS_DELETE_GUARD

# v22→v23 迁移：补 pool_members 的 BEFORE INSERT 兜底——把「ACTIVE 不可逆」从连接级
# 提到库级（见 _POOL_MEMBERS_INSERT_GUARD 处的来由：BEFORE DELETE 那条要靠
# `PRAGMA recursive_triggers`，而那是连接设置，裸连接没有）。
# 单开一版的理由同上一段：改旧段对已迁到 22 的库永不生效。
_MIGRATION_22_23 = _POOL_MEMBERS_INSERT_GUARD

# v23→v24 迁移：补 pool_members 的 BEFORE UPDATE「主键不许改写」臂——堵
# `UPDATE OR REPLACE` 换键顶掉 ACTIVE 行那条路（见 _POOL_MEMBERS_REKEY_GUARD 处的实测）。
# 单开一版的理由同上一段：改旧段对已迁到 23 的库永不生效。
_MIGRATION_23_24 = _POOL_MEMBERS_REKEY_GUARD

# v17→v18 迁移（issue #57 缺口二）：DROP+CREATE 换 trg_terminal_outcomes_immutable
# ——加人决议改判第二出口（no_value→effective_negative）。触发器文本不再自带一份：
# 与 DDL 主文共用 _TERMINAL_TRIGGER_TAIL（单源，见该常量处注释）。
# v18→v19 迁移：同一条 DROP+CREATE，换的是臂的写法（正列举→反列举 + NULL 安全 IS）。
# 为什么不改 v17→v18 那一段的文本：已被本分支迁到 v18 的库（试跑者、验证副本）
# 版本戳已是 18，再改旧段对它们永不生效——只有往前加一版才追得上。
_TERMINAL_TRIGGER_DROP = f"DROP TRIGGER IF EXISTS {_TERMINAL_TRIGGER_NAME}"

# 台账结构版本。v14：v13 基础上补审计时间戳列 GLOB CHECK（乱时间破坏排序）。
# 教训（轮 19 Kimi 抓回）：加触发器也要升号——init 在版本相等时直接 return，
# "IF NOT EXISTS 幂等补建"不会执行，存量库静默缺新触发器。
# 演进 DDL 必须递增此号——IF NOT EXISTS 对存量库的 CHECK/触发器修改静默失效。
# v17：v16 基础上 grants 加 kind 列（issue #14 日预算闸）。
# v18：人决议改判第二出口 no_value→effective_negative（issue #57 缺口二）。
# v19：终态触发器改判臂换成反列举写法（完备性由构造保证），见 _TERMINAL_TRIGGER_TAIL。
# v20：submissions 表（issue #96 写/落）——平台 Submit 记账，两态 append-only。
# v21：pool_members 表（issue #135 下半场）——平台在池核对层 + 单调触发器。
# v22：同上——补 BEFORE DELETE（`INSERT OR REPLACE` 的隐式 DELETE 能整行换掉 ACTIVE 行，
#      而 BEFORE UPDATE 管不着它；同 2026-09-19 #96 那条教训）。
# v23：同上——补 BEFORE INSERT：把这条不可逆从**连接级**（recursive_triggers）提到
#      **库级**，裸 sqlite3 连接上的 REPLACE 也拦得住（实测，见该触发器处）。
# v24：同上——补 BEFORE UPDATE「主键不许改写」：`UPDATE OR REPLACE` 换键能顶掉
#      另一行（含 ACTIVE 行），而前三臂都不成立（实测复现，见该触发器处）。
USER_VERSION = 24
