"""台账约束：唯一性、消耗事件、状态机守卫、事务回滚——预算不双花靠这些守住。"""

import re
import sqlite3

import pytest

from afm import schema as schema_mod
from afm.identity import observation_id
from afm.models import AttemptStatus
from afm.storage import Store

GRANT = {
    "grant_id": "GRANT-v1-aaaa",
    "scope_region": "USA",
    "scope_universe": "TOP3000",
    "scope_delay": 1,
    "max_simulations": 2,
    "authorized_by": "tester",
    "intent": "离线测试授权",
    "file_sha256": "deadbeef",
}

PLAN = {
    "plan_id": "PLAN-v1-bbbb",
    "grant_id": "GRANT-v1-aaaa",
    "candidate_id": "CAND-v1-cccc",
    "sim_settings": "{}",
    "gates": "{}",
}

OUTCOME = {
    "outcome_id": "OUT-1",
    "attempt_id": "ATT-1",
    "outcome_class": "no_value",
    "counts_as_success": 0,
    "research_denominator": "included",
    "evidence_origin": "wq_brain",
    "decision_effect": "none",
    "simulation_status": "completed",
    "check_status": "failed",
    "correlation_status": "not_run",
    "audit_status": "passed",
    "operational_evidence": "none",
    "classifier_version": "clf-v1",
}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "ledger.db")
    s.init_schema()
    yield s
    s.close()


@pytest.fixture
def store_with_plan(store):
    store.register_candidate(
        "CAND-v1-cccc",
        "replay",
        "candidates/c1.yaml",
        "hash1",
        "result:6cdf69de12788e6e",
    )
    store.register_grant(dict(GRANT))
    store.create_plan(dict(PLAN))
    return store


def obs(tag: str) -> str:
    """测试用观测 ID：按内容寻址规则现算 sha256。"""
    return observation_id(tag.encode())


def submit(store, attempt_id, **fields):
    """合法路径：created → submitting（预算门+消耗预占）→ submitted（POST 一次、Location 到手）。"""
    store.start_submission(attempt_id)
    store.set_attempt_status(
        attempt_id,
        AttemptStatus.SUBMITTED,
        expected=AttemptStatus.SUBMITTING,
        remote_location=f"https://api.worldquantbrain.com/simulations/{attempt_id}",
        **fields,
    )


def complete(store, attempt_id, **fields):
    """合法完成路径：submit → complete_with_observation（COMPLETED 与观测同事务）。

    completed ⇒ alpha 已知（平台 COMPLETE 即给 alpha）；非 operational_error 的
    分类还要求观测在场——本 helper 一并落，供「落账成功」类测试直接用。
    """
    fields.setdefault("wq_alpha_id", f"ALPHA{attempt_id}")
    submit(store, attempt_id, **fields)
    store.complete_with_observation(
        attempt_id,
        observation_id(attempt_id.encode()),
        f"obs/{attempt_id}.md",
        wq_alpha_id=fields["wq_alpha_id"],
        simulation_id=fields.get("simulation_id"),
    )


def test_denominator_b_view_sql_semantics():
    """B 口径 SQL（issue #23 拍板）语义直测：included 行 + 有指标的
    operational_error 进分母；无指标/全 null 值的 operational_error 与其它
    excluded 行不进。**两版常量（裸列名/带 o. 前缀）各跑一遍同矩阵**——
    评审 P2：replace 前缀有碰撞窗口，两版显式维护 + 等价测试锁同步。"""
    import sqlite3

    from afm.storage import DENOMINATOR_B_SQL, DENOMINATOR_B_SQL_O

    rows = [
        ("no_value", "included", '{"sharpe": 0.97}'),  # 原分母内 → in
        ("effective_negative", "included", None),  # 原分母内（无指标也 in）→ in
        ("operational_error", "excluded", '{"sharpe": 0.88}'),  # B：有指标 → in
        ("operational_error", "excluded", None),  # 无指标 → out
        ("operational_error", "excluded", "{}"),  # 空对象 → out
        ("operational_error", "excluded", "null"),  # 字面 null 防御 → out
        ("operational_error", "excluded", '{"sharpe": null}'),  # 全 null 值 → out
        ("no_value", "excluded", '{"sharpe": 1.0}'),  # 非 operational 的 excluded → out
    ]
    expected = ["no_value", "effective_negative", "operational_error"]

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE outcomes (outcome_class TEXT, research_denominator TEXT, metrics TEXT)"
    )
    conn.executemany("INSERT INTO outcomes VALUES (?,?,?)", rows)
    got_bare = [
        r[0]
        for r in conn.execute(
            f"SELECT outcome_class FROM outcomes WHERE {DENOMINATOR_B_SQL}"
        )
    ]
    assert got_bare == expected

    conn_o = sqlite3.connect(":memory:")
    conn_o.execute(
        "CREATE TABLE outcomes (outcome_class TEXT, research_denominator TEXT, metrics TEXT)"
    )
    conn_o.executemany(
        "INSERT INTO outcomes (outcome_class, research_denominator, metrics) VALUES (?,?,?)",
        rows,
    )
    got_prefixed = [
        r[0]
        for r in conn_o.execute(
            f"SELECT o.outcome_class FROM outcomes o WHERE {DENOMINATOR_B_SQL_O}"
        )
    ]
    assert got_prefixed == expected


def test_schema_creates_seven_tables(store):
    tables = {
        r["name"]
        for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {
        "candidates",
        "grants",
        "plans",
        "attempts",
        "observations",
        "outcomes",
        "confirmations",
    } <= tables


def test_register_candidate_idempotent(store):
    assert store.register_candidate("CAND-v1-c1", "replay", "f", "h", None) is True
    assert store.register_candidate("CAND-v1-c1", "replay", "f", "h", None) is False


def test_grant_scope_check_rejects_other_scope(store):
    bad = dict(GRANT, scope_universe="TOP2000")
    with pytest.raises(sqlite3.IntegrityError):
        store.register_grant(bad)


def test_attempt_no_increments_and_uniqueness(store_with_plan):
    assert store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1") == 1
    assert store_with_plan.create_attempt("ATT-2", "PLAN-v1-bbbb", "idem-2") == 2
    with pytest.raises(sqlite3.IntegrityError):  # idempotency_key 重复
        store_with_plan.create_attempt("ATT-3", "PLAN-v1-bbbb", "idem-1")


def test_remote_side_effect_belongs_to_one_attempt(store_with_plan):
    """部分唯一索引：同一 simulation_id 不能记到两个 attempt 名下。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.create_attempt("ATT-2", "PLAN-v1-bbbb", "idem-2")
    submit(store_with_plan, "ATT-1", simulation_id="SIM-1")
    with pytest.raises(sqlite3.IntegrityError):
        submit(store_with_plan, "ATT-2", simulation_id="SIM-1")


def test_consumption_is_an_event_not_a_state(store_with_plan):
    """消耗单调不返还：预占即消耗，failed 不返还；created→failed（未进提交流）不计。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.create_attempt("ATT-2", "PLAN-v1-bbbb", "idem-2")
    assert store_with_plan.grant_remaining("GRANT-v1-aaaa") == 2  # created 不计
    submit(store_with_plan, "ATT-1")
    assert store_with_plan.grant_consumed("GRANT-v1-aaaa") == 1  # 进 submitting 即预占
    store_with_plan.set_attempt_status(
        "ATT-1",
        AttemptStatus.FAILED,
        expected=AttemptStatus.SUBMITTED,
        error="平台声明永久失败",
    )
    assert store_with_plan.grant_consumed("GRANT-v1-aaaa") == 1  # failed 不返还
    store_with_plan.set_attempt_status(
        "ATT-2", AttemptStatus.FAILED, expected=AttemptStatus.CREATED, error="计划失效"
    )
    assert store_with_plan.grant_consumed("GRANT-v1-aaaa") == 1  # 未进提交流，未消耗


def test_submitting_to_failed_keeps_consumption(store_with_plan):
    """预占即消耗：submitting→failed（POST 未确认发出）不返还——多计比少计安全。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.start_submission("ATT-1")
    assert store_with_plan.grant_consumed("GRANT-v1-aaaa") == 1
    store_with_plan.set_attempt_status(
        "ATT-1",
        AttemptStatus.FAILED,
        expected=AttemptStatus.SUBMITTING,
        error="POST 未发出",
    )
    assert store_with_plan.grant_consumed("GRANT-v1-aaaa") == 1


def test_budget_gate_blocks_overdraw(store_with_plan):
    """完成标准③：预算门折进 start_submission 同一事务，额度耗尽拒新提交。"""
    for i in (1, 2):
        store_with_plan.create_attempt(f"ATT-{i}", "PLAN-v1-bbbb", f"idem-{i}")
        submit(store_with_plan, f"ATT-{i}")
    store_with_plan.create_attempt("ATT-3", "PLAN-v1-bbbb", "idem-3")
    with pytest.raises(ValueError, match="预算耗尽"):
        store_with_plan.start_submission("ATT-3")


def test_start_submission_rejects_wrong_state(store_with_plan):
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    submit(store_with_plan, "ATT-1")
    with pytest.raises(ValueError, match="不允许的 attempt 迁移"):
        store_with_plan.start_submission("ATT-1")
    with pytest.raises(ValueError, match="不存在"):
        store_with_plan.start_submission("ATT-none")


def test_set_attempt_status_refuses_submitting(store_with_plan):
    """created→submitting 必须走带预算门的 start_submission，通用入口拒绝此目标。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    with pytest.raises(ValueError, match="start_submission"):
        store_with_plan.set_attempt_status(
            "ATT-1", AttemptStatus.SUBMITTING, expected=AttemptStatus.CREATED
        )


def test_ambiguous_consumes_once_even_after_resolve(store_with_plan):
    """ambiguous 已消耗；补登续跑（ambiguous→submitted）不重复计。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.start_submission("ATT-1")
    store_with_plan.set_attempt_status(
        "ATT-1", AttemptStatus.AMBIGUOUS, expected=AttemptStatus.SUBMITTING
    )
    assert store_with_plan.grant_consumed("GRANT-v1-aaaa") == 1
    store_with_plan.set_attempt_status(
        "ATT-1",
        AttemptStatus.SUBMITTED,
        expected=AttemptStatus.AMBIGUOUS,
        remote_location="https://api.worldquantbrain.com/simulations/y",
        simulation_id="SIM-9",
    )
    assert store_with_plan.grant_consumed("GRANT-v1-aaaa") == 1


def test_invalid_transitions_rejected(store_with_plan):
    """状态机集中守卫：跳态与终态迁移都拒。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    with pytest.raises(ValueError, match="合法前态"):
        store_with_plan.set_attempt_status(
            "ATT-1",
            AttemptStatus.SUBMITTED,  # 跳过 submitting
            expected=AttemptStatus.CREATED,
            remote_location="https://api.worldquantbrain.com/simulations/x",
        )
    submit(store_with_plan, "ATT-1", wq_alpha_id="ALPHAATT-1")
    store_with_plan.complete_with_observation(
        "ATT-1", obs("ATT-1"), "obs/1.md", wq_alpha_id="ALPHAATT-1"
    )
    with pytest.raises(ValueError, match="没有迁移能进入状态"):
        store_with_plan.set_attempt_status(
            "ATT-1", AttemptStatus.CREATED, expected=AttemptStatus.COMPLETED
        )


def test_submitted_requires_location(store_with_plan):
    """Location 不变量：submitted/completed 必须持有 remote_location（DDL CHECK）。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.start_submission("ATT-1")
    with pytest.raises(sqlite3.IntegrityError):
        store_with_plan.set_attempt_status(
            "ATT-1", AttemptStatus.SUBMITTED, expected=AttemptStatus.SUBMITTING
        )


def test_grant_remaining_none_for_missing(store):
    assert store.grant_remaining("GRANT-v1-none") is None


def test_outcome_unique_per_attempt(store_with_plan):
    """完成标准②：每个 attempt 恰好一个分类结果。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    complete(store_with_plan, "ATT-1")
    store_with_plan.record_outcome(dict(OUTCOME))
    with pytest.raises(sqlite3.IntegrityError):
        store_with_plan.record_outcome(dict(OUTCOME, outcome_id="OUT-2"))


def test_outcome_requires_matching_attempt_state(store_with_plan):
    """分类挂在错误状态的 attempt 上必拒——堵死「终态 completed 却永远落不了账」的楔死路径。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    with pytest.raises(ValueError, match="只能落在"):
        store_with_plan.record_outcome(dict(OUTCOME))  # created 挂 no_value：凭空造分母
    submit(store_with_plan, "ATT-1")
    with pytest.raises(ValueError, match="只能落在"):
        store_with_plan.record_outcome(dict(OUTCOME))  # submitted（轮询未完）不许落账
    # operational_error 允许从 failed 落（POST/轮询/决议丢失等运行故障）
    store_with_plan.set_attempt_status(
        "ATT-1",
        AttemptStatus.FAILED,
        expected=AttemptStatus.SUBMITTED,
        error="平台声明永久失败",
    )
    store_with_plan.record_outcome(
        dict(
            OUTCOME,
            outcome_class="operational_error",
            research_denominator="excluded",
            evidence_origin="local_executor",
            simulation_status="not_completed",
            check_status="not_run",
            correlation_status="not_run",
            operational_evidence="认证失败 401",
        )
    )


def test_observation_requires_completed_attempt(store_with_plan):
    """观测来自完成的 sim：非 completed 的 attempt 落观测必拒。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    with pytest.raises(ValueError, match="已完成"):
        store_with_plan.record_observation(obs("1"), "ATT-1", "observations/x.json")
    # 手动走完终态（complete() helper 会自动落一条观测，这里要自己落验证合法路径）
    submit(store_with_plan, "ATT-1")
    store_with_plan.complete_with_observation(
        "ATT-1", obs("1"), "observations/x.json", wq_alpha_id="ALPHAATT-1"
    )


def test_counts_as_success_only_for_recognized(store_with_plan):
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    complete(store_with_plan, "ATT-1")
    # Python 入口先拦（初始落账计数必须 0）
    with pytest.raises(ValueError, match="counts_as_success"):
        store_with_plan.record_outcome(
            dict(OUTCOME, outcome_class="no_value", counts_as_success=1)
        )
    # DDL CHECK 兜底仍在：绕过入口的裸 SQL 照样 IntegrityError
    with pytest.raises(sqlite3.IntegrityError), store_with_plan.atomic() as conn:
        conn.execute(
            "INSERT INTO outcomes (outcome_id, attempt_id, outcome_class, counts_as_success,"
            " research_denominator, evidence_origin, decision_effect, simulation_status,"
            " check_status, correlation_status, audit_status, classified_at, classifier_version)"
            " VALUES ('OUT-C','ATT-1','no_value',1,'included','wq_brain','none',"
            " 'completed','failed','not_run','passed','now','clf-v1')"
        )


def test_outcome_cross_column_checks(store_with_plan):
    """跨列一致性下沉 SQL 层：pending 必须全过；operational_error 必须排除出分母。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.create_attempt("ATT-2", "PLAN-v1-bbbb", "idem-2")
    complete(store_with_plan, "ATT-1")
    complete(store_with_plan, "ATT-2")
    with pytest.raises(sqlite3.IntegrityError):
        store_with_plan.record_outcome(
            dict(
                OUTCOME,
                outcome_class="pending",
                check_status="failed",
                decision_effect="await_platform_confirmation",
            )
        )
    with pytest.raises(sqlite3.IntegrityError):
        store_with_plan.record_outcome(
            dict(
                OUTCOME,
                outcome_id="OUT-2",
                attempt_id="ATT-2",
                outcome_class="operational_error",
                research_denominator="included",
                simulation_status="not_completed",
                check_status="not_run",
                correlation_status="not_run",
                operational_evidence="运行故障证据",  # 让负例穿过入口、在 DDL 撞分母 CHECK
            )
        )


def test_confirmation_dedup_by_alpha(store_with_plan):
    """完成标准⑤：同一 Alpha 重复确认不新增成果。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    # confirm 校验「确认的 Alpha 必须等于该 attempt 落账的 wq_alpha_id」：落账侧带同值
    complete(store_with_plan, "ATT-1", wq_alpha_id="A10jgdgg")
    store_with_plan.record_outcome(
        dict(
            OUTCOME,
            outcome_class="pending",
            decision_effect="await_platform_confirmation",
            check_status="passed",
            correlation_status="passed",
        )
    )
    conf = {
        "confirmation_id": "CONF-1",
        "outcome_id": "OUT-1",
        "wq_alpha_id": "A10jgdgg",
        "confirmed_by": "tester",
        "feedback": "认可",
        # 必须指向该 attempt 落账的真实观测（complete() helper 落的 obs_id）
        "evidence_ref": obs("ATT-1"),
    }
    store_with_plan.confirm(conf)
    with pytest.raises(sqlite3.IntegrityError):
        store_with_plan.confirm(dict(conf, confirmation_id="CONF-2"))


def test_atomic_rolls_back_on_error(store):
    with pytest.raises(sqlite3.OperationalError), store.atomic() as conn:
        conn.execute(
            "INSERT INTO candidates (candidate_id, source, file_ref, file_sha256, registered_at)"
            " VALUES ('CAND-v1-x', 'replay', 'f', 'h', 'now')"
        )
        conn.execute("INSERT INTO nope VALUES (1)")
    row = store.conn.execute("SELECT COUNT(*) AS n FROM candidates").fetchone()
    assert row["n"] == 0


def test_remote_identifiers_write_once(store_with_plan):
    """远端标识一次落、不可改（审计链不断）；同值重放算补登同一事实，放行。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    submit(store_with_plan, "ATT-1", simulation_id="SIM-1", wq_alpha_id="ALPHAATT-1")
    with pytest.raises(ValueError, match="写一次不可改"):
        store_with_plan.complete_with_observation(
            "ATT-1",
            obs("WO"),
            "obs/wo.md",
            simulation_id="SIM-2",
            wq_alpha_id="ALPHAATT-1",
        )
    store_with_plan.complete_with_observation(
        "ATT-1", obs("WO"), "obs/wo.md", simulation_id="SIM-1", wq_alpha_id="ALPHAATT-1"
    )


def test_list_inflight(store_with_plan):
    """resume 抓手：在途三态（submitting/submitted/ambiguous）可查，终态不在列。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.create_attempt("ATT-2", "PLAN-v1-bbbb", "idem-2")
    store_with_plan.start_submission("ATT-1")
    assert {r["attempt_id"] for r in store_with_plan.list_inflight()} == {"ATT-1"}
    submit(store_with_plan, "ATT-2")
    store_with_plan.set_attempt_status(
        "ATT-1", AttemptStatus.AMBIGUOUS, expected=AttemptStatus.SUBMITTING
    )
    store_with_plan.complete_with_observation(
        "ATT-2", obs("ATT-2"), "obs/att2.md", wq_alpha_id="ALPHAATT-2"
    )
    inflight = {r["attempt_id"]: r["status"] for r in store_with_plan.list_inflight()}
    assert inflight == {"ATT-1": "ambiguous"}


def test_user_version_alias_pins_schema_constant():
    """issue #115 拆分后版本单源钉死：Store._USER_VERSION（init_schema 分支读）
    必须与 schema.USER_VERSION（DDL 面正本）相等。别名是纯搬运的兼容垫——
    任何一侧被单独改动（含未来迁移测试 monkeypatch schema 常量）都会静默
    测错版本，分叉在此当场报红。"""
    assert Store._USER_VERSION == schema_mod.USER_VERSION


def test_user_version_alias_is_binding_not_literal():
    """别名形态守护（AST 级）：_USER_VERSION 右侧必须是裸名 USER_VERSION。
    值相等测试抓不住「schema 保持 19、这里写回字面量 19」的静默双源——
    写成字面量即造出第二份真相，改 schema 版本时这里静默落后。"""
    import ast
    import inspect

    hits = [
        stmt.value
        for stmt in ast.walk(ast.parse(inspect.getsource(Store)))
        if isinstance(stmt, ast.Assign)
        and [getattr(t, "id", None) for t in stmt.targets] == ["_USER_VERSION"]
    ]
    assert len(hits) == 1, f"Store 应恰有一处 _USER_VERSION 赋值，实际 {len(hits)}"
    assert isinstance(hits[0], ast.Name) and hits[0].id == "USER_VERSION", (
        "_USER_VERSION 必须绑定 schema.USER_VERSION（裸名），写字面量即造第二份真相"
    )


def test_user_version_guard(store):
    """DDL 演进发现机制：版本严格相等——旧 dev 库（1）或未来版本都拒开账。
    合法迁移链（14→17）不在本测试模拟：「新结构+旧版本号」对触发器型迁移
    （DROP+CREATE，幂等）可模拟，对 ALTER 型（16→17 加 kind 列）会撞
    duplicate column——真结构迁移由 test_migration_16_17_adds_kind_preserving_rows
    覆盖（v16 结构建库 → 升级 → 数据保留）。"""
    # _MIN_UNSIMULATABLE：ALTER 型迁移进链后（v16→v17），「新结构+旧版本号」
    # 模拟对 ≥ 此版本的 stale 全部失效——下次再加 ALTER 迁移时此界同步上移，
    # 且新迁移段须配一个真结构 fixture 测试（照 16→17 的写法）
    _min_unsimulatable = 14
    for stale in list(range(1, _min_unsimulatable)) + [Store._USER_VERSION + 1]:
        store.conn.execute(f"PRAGMA user_version = {stale}")
        with pytest.raises(SystemExit, match="user_version"):
            store.init_schema()
    # 当前版本幂等：再次 init 直接返回，不重建
    store.conn.execute(f"PRAGMA user_version = {Store._USER_VERSION}")
    store.init_schema()


def test_max_simulations_strict_int(store):
    """严格整型双拦：入口拒 'abc'/'2000'/2.0/True（亲和会在 typeof 之前转成 integer），
    裸 SQL 的非整数照样撞 DDL typeof 守卫。"""
    for bad in ("abc", "2000", 2.0, True):
        with pytest.raises(ValueError, match="整数字面量"):
            store.register_grant(
                dict(GRANT, grant_id=f"GRANT-v1-bad-{bad!r}", max_simulations=bad)
            )
    with pytest.raises(sqlite3.IntegrityError), store.atomic() as conn:
        conn.execute(
            "INSERT INTO grants (grant_id, scope_region, scope_universe, scope_delay,"
            " max_simulations, authorized_by, intent, file_sha256, registered_at)"
            " VALUES ('GRANT-v1-raw','USA','TOP3000',1,'abc','t','i','h2','now')"
        )


def test_grant_time_normalized_to_utc(store):
    """grant 时限归一为 UTC Z 形态落库（混 offset 的字符串比较会判错过期）；裸文本拒收。"""
    store.register_grant(dict(GRANT, not_after="2026-09-06T08:00:00+08:00"))
    row = store.conn.execute(
        "SELECT not_after FROM grants WHERE grant_id = 'GRANT-v1-aaaa'"
    ).fetchone()
    assert row["not_after"] == "2026-09-06T00:00:00Z"
    with pytest.raises(ValueError, match="RFC3339"):
        store.register_grant(dict(GRANT, grant_id="GRANT-v1-bad2", not_after="明天"))


def test_grant_window_gates_submission(store):
    """授权时窗折进预算门同一事务：未生效/已过期都拒，且报错可区分。
    grants 登记即不可变，用预置的不同窗口 grant 测，不裸 UPDATE。"""
    store.register_candidate("CAND-v1-w", "replay", "w.yaml", "hw", None)
    store.register_grant(
        dict(
            GRANT,
            grant_id="GRANT-v1-future",
            file_sha256="h-f",
            not_before="2999-01-01T00:00:00Z",
        )
    )
    store.register_grant(
        dict(
            GRANT,
            grant_id="GRANT-v1-past",
            file_sha256="h-p",
            not_after="2000-01-01T00:00:00Z",
        )
    )
    for gid, pid in (
        ("GRANT-v1-future", "PLAN-v1-future"),
        ("GRANT-v1-past", "PLAN-v1-past"),
    ):
        store.create_plan(
            dict(PLAN, plan_id=pid, grant_id=gid, candidate_id="CAND-v1-w")
        )
    store.create_attempt("ATT-F", "PLAN-v1-future", "idem-f")
    store.create_attempt("ATT-P", "PLAN-v1-past", "idem-p")
    with pytest.raises(ValueError, match="授权未生效"):
        store.start_submission("ATT-F")
    with pytest.raises(ValueError, match="授权已过期"):
        store.start_submission("ATT-P")


def test_expected_status_is_true_cas(store_with_plan):
    """人工决议带一手状态：陈旧快照（expected 与库不符）必拒，防旧决议覆盖新状态。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.start_submission("ATT-1")
    store_with_plan.set_attempt_status(
        "ATT-1", AttemptStatus.AMBIGUOUS, expected=AttemptStatus.SUBMITTING
    )
    # A 先补登为 submitted；B 拿着旧快照 ambiguous 执行 --lost → 必须拒
    store_with_plan.set_attempt_status(
        "ATT-1",
        AttemptStatus.SUBMITTED,
        expected=AttemptStatus.AMBIGUOUS,
        remote_location="https://api.worldquantbrain.com/simulations/z",
    )
    with pytest.raises(ValueError, match="一手状态已变"):
        store_with_plan.set_attempt_status(
            "ATT-1",
            AttemptStatus.FAILED,
            expected=AttemptStatus.AMBIGUOUS,
            error="误判丢失",
        )


def test_blank_location_rejected(store_with_plan):
    """空白 Location = 远端副作用永久失联（写一次守卫随后禁止补正）：入口与 DDL 双拦。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.start_submission("ATT-1")
    with pytest.raises(ValueError, match="空白"):
        store_with_plan.set_attempt_status(
            "ATT-1",
            AttemptStatus.SUBMITTED,
            expected=AttemptStatus.SUBMITTING,
            remote_location="   ",
        )


def test_same_id_different_content_loud_fails(store, store_with_plan):
    """幂等只认「完全一致」：同 ID 不同内容是身份碰撞，loud fail 而非静默 False。"""
    # candidate：同 ID 换 provenance（replay→generated 洗身份）
    with pytest.raises(ValueError, match="身份碰撞"):
        store_with_plan.register_candidate(
            "CAND-v1-cccc", "generated", "candidates/c1.yaml", "hash1", None
        )
    # grant：同 ID 换额度（100 vs 2）
    with pytest.raises(ValueError, match="身份碰撞"):
        store_with_plan.register_grant(dict(GRANT, max_simulations=100))
    # plan：同 ID 换授权
    with pytest.raises(ValueError, match="身份碰撞"):
        store_with_plan.create_plan(dict(PLAN, grant_id="GRANT-v1-other"))
    # 完全一致的重放仍是幂等 False，不报错
    assert store_with_plan.register_grant(dict(GRANT)) is False


def test_confirm_binds_facts_and_promotes_atomically(store_with_plan):
    """确认绑定事实链（Alpha=attempt 落账值、证据=该 attempt 观测、仅 pending 可确认），
    晋升同事务：replay 确认 counts_as_success 恒 0（generated 走 generated 流程见下）。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    complete(store_with_plan, "ATT-1", wq_alpha_id="A10jgdgg")
    outcome_id = store_with_plan.record_outcome(
        dict(
            OUTCOME,
            outcome_class="pending",
            decision_effect="await_platform_confirmation",
            check_status="passed",
            correlation_status="passed",
        )
    )
    conf = {
        "confirmation_id": "CONF-1",
        "outcome_id": outcome_id,
        "wq_alpha_id": "A10jgdgg",
        "confirmed_by": "tester",
        "feedback": "认可",
        "evidence_ref": obs("ATT-1"),
    }
    # 绑定校验：错 Alpha / 错证据 / 空反馈 / 非 pending 全拒
    with pytest.raises(ValueError, match="Alpha ID"):
        store_with_plan.confirm(dict(conf, wq_alpha_id="AWRONG"))
    with pytest.raises(ValueError, match="观测"):
        store_with_plan.confirm(dict(conf, evidence_ref=obs("other")))
    with pytest.raises(ValueError, match="非空白"):
        store_with_plan.confirm(dict(conf, feedback="  "))
    store_with_plan.confirm(conf)
    row = store_with_plan.conn.execute(
        "SELECT outcome_class, counts_as_success, decision_effect FROM outcomes"
        " WHERE outcome_id = ?",
        (outcome_id,),
    ).fetchone()
    # 候选是 replay：晋升为 recognized_factor 但 counts_as_success 恒 0
    assert row["outcome_class"] == "recognized_factor"
    assert row["counts_as_success"] == 0
    assert row["decision_effect"] == "promote_to_factors"
    assert store_with_plan.success_count() == 0
    # 已晋升（非 pending）再确认 = 重复确认，UNIQUE 兜底巨响不新增成果
    with pytest.raises(sqlite3.IntegrityError, match="重复确认"):
        store_with_plan.confirm(dict(conf, confirmation_id="CONF-2"))
    # 从未确认过的非 pending outcome 也不许确认（张冠李戴）
    store_with_plan.create_attempt("ATT-2", "PLAN-v1-bbbb", "idem-2")
    complete(store_with_plan, "ATT-2", wq_alpha_id="A2xxxxxx")
    out2 = store_with_plan.record_outcome(
        dict(OUTCOME, outcome_id="OUT-2", attempt_id="ATT-2")
    )
    with pytest.raises(ValueError, match="只能确认 pending"):
        store_with_plan.confirm(
            dict(
                conf,
                confirmation_id="CONF-3",
                outcome_id=out2,
                wq_alpha_id="A2xxxxxx",
                evidence_ref=obs("ATT-2"),
            )
        )


def test_confirm_generated_counts_as_success(store, tmp_path):
    """generated 候选确认后才计 1——「人确认后计入」由存储层强制，不靠调用方自觉。"""
    store.register_candidate("CAND-v1-gen", "generated", "c.yaml", "h2", None)
    store.register_grant(dict(GRANT, grant_id="GRANT-v1-g2"))
    store.create_plan(
        dict(
            PLAN,
            plan_id="PLAN-v1-g2",
            grant_id="GRANT-v1-g2",
            candidate_id="CAND-v1-gen",
        )
    )
    store.create_attempt("ATT-G", "PLAN-v1-g2", "idem-g")
    store.start_submission("ATT-G")
    store.set_attempt_status(
        "ATT-G",
        AttemptStatus.SUBMITTED,
        expected=AttemptStatus.SUBMITTING,
        remote_location="https://api.worldquantbrain.com/simulations/g",
        wq_alpha_id="AGEN1",
    )
    store.complete_with_observation("ATT-G", obs("G"), "obs/g.md", wq_alpha_id="AGEN1")
    outcome_id = store.record_outcome(
        dict(
            OUTCOME,
            outcome_id="OUT-G",
            attempt_id="ATT-G",
            outcome_class="pending",
            decision_effect="await_platform_confirmation",
            check_status="passed",
            correlation_status="passed",
        )
    )
    store.confirm(
        {
            "confirmation_id": "CONF-G",
            "outcome_id": outcome_id,
            "wq_alpha_id": "AGEN1",
            "confirmed_by": "tester",
            "feedback": "认可",
            "evidence_ref": obs("G"),
        }
    )
    assert store.success_count() == 1


def test_record_outcome_cannot_mint_recognition(store_with_plan):
    """认可不是分类器判得出来的：直接落 recognized / 计数 1 双拒；裸 SQL 也被触发器拦。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    complete(store_with_plan, "ATT-1", wq_alpha_id="A10jgdgg")
    with pytest.raises(ValueError, match="confirm()"):
        store_with_plan.record_outcome(
            dict(OUTCOME, outcome_class="recognized_factor", counts_as_success=0)
        )
    with pytest.raises(ValueError, match="counts_as_success"):
        store_with_plan.record_outcome(dict(OUTCOME, counts_as_success=1))
    # 绕过 record_outcome 的裸 SQL 直写：触发器 abort（能规则判的绝不留给人判）
    with (
        pytest.raises(sqlite3.IntegrityError, match="晋升"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "INSERT INTO outcomes (outcome_id, attempt_id, outcome_class, counts_as_success,"
            " research_denominator, evidence_origin, decision_effect, simulation_status,"
            " check_status, correlation_status, audit_status, operational_evidence,"
            " classified_at, classifier_version)"
            " VALUES ('OUT-X','ATT-1','recognized_factor',1,'included','wq_brain',"
            " 'promote_to_factors','completed','passed','passed','passed','none','now','clf-x')"
        )
    # 裸 UPDATE 把 pending 改成 recognized：无确认行必被触发器拦
    store_with_plan.record_outcome(
        dict(
            OUTCOME,
            outcome_class="pending",
            decision_effect="await_platform_confirmation",
            check_status="passed",
            correlation_status="passed",
        )
    )
    with (
        pytest.raises(sqlite3.IntegrityError, match="绑定成立的确认行"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "UPDATE outcomes SET outcome_class='recognized_factor', counts_as_success=1"
            " WHERE outcome_id='OUT-1'"
        )
    assert store_with_plan.success_count() == 0


def test_empty_alpha_id_rejected_everywhere(store_with_plan):
    """空串/空白 Alpha 过不了写入口与确认链（字符域正则三处共用）。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.start_submission("ATT-1")
    with pytest.raises(ValueError, match="wq_alpha_id 必须是真实非占位"):
        store_with_plan.set_attempt_status(
            "ATT-1",
            AttemptStatus.SUBMITTED,
            expected=AttemptStatus.SUBMITTING,
            remote_location="https://api.worldquantbrain.com/simulations/x",
            wq_alpha_id="",
        )
    with pytest.raises(ValueError, match="simulation_id 必须是真实非占位"):
        store_with_plan.set_attempt_status(
            "ATT-1",
            AttemptStatus.SUBMITTED,
            expected=AttemptStatus.SUBMITTING,
            remote_location="https://api.worldquantbrain.com/simulations/x",
            simulation_id="SIM 1",
        )


def test_cas_expected_is_required(store_with_plan):
    """expected 必传：漏传退化成宽泛 IN 匹配会让陈旧快照覆盖新状态。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    with pytest.raises(TypeError):
        store_with_plan.set_attempt_status(
            "ATT-1", AttemptStatus.SUBMITTED, remote_location="https://x"
        )


def test_same_content_cannot_register_twice(store, store_with_plan):
    """内容寻址：同一份文件换 ID 再登记 = 同一授权领两次额度 / 分母双计，UNIQUE 拦。"""
    with pytest.raises(sqlite3.IntegrityError, match="file_sha256"):
        store_with_plan.register_grant(dict(GRANT, grant_id="GRANT-v1-other"))
    with pytest.raises(sqlite3.IntegrityError, match="file_sha256"):
        store_with_plan.register_candidate(
            "CAND-v1-other", "replay", "candidates/c1.yaml", "hash1", None
        )


def test_remote_location_belongs_to_one_attempt(store_with_plan):
    """Location 唯一：两个 attempt 轮询同一远端任务 = 同一副作用两头记账。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.create_attempt("ATT-2", "PLAN-v1-bbbb", "idem-2")
    submit(store_with_plan, "ATT-1")
    store_with_plan.start_submission("ATT-2")
    with pytest.raises(sqlite3.IntegrityError, match="remote_location"):
        store_with_plan.set_attempt_status(
            "ATT-2",
            AttemptStatus.SUBMITTED,
            expected=AttemptStatus.SUBMITTING,
            remote_location="https://api.worldquantbrain.com/simulations/ATT-1",
        )


def test_credible_classes_require_platform_evidence(store_with_plan):
    """分类矩阵下沉：可信研究类必须 wq_brain + sim 完成 + 审计过——
    落了账却渲染不成合法 dossier 的脏分母进不来。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    complete(store_with_plan, "ATT-1")
    with pytest.raises(sqlite3.IntegrityError):
        store_with_plan.record_outcome(dict(OUTCOME, evidence_origin="local_executor"))
    with pytest.raises(sqlite3.IntegrityError):
        store_with_plan.record_outcome(dict(OUTCOME, simulation_status="not_completed"))


def test_promotion_requires_binding_confirmation(store_with_plan):
    """裸 SQL 伪造确认行再晋升：绑定不成立（空反馈/错 Alpha）触发器照样 abort。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    complete(store_with_plan, "ATT-1", wq_alpha_id="A10jgdgg")
    store_with_plan.record_outcome(
        dict(
            OUTCOME,
            outcome_class="pending",
            decision_effect="await_platform_confirmation",
            check_status="passed",
            correlation_status="passed",
        )
    )
    base_conf = {
        "confirmation_id": "CONF-X",
        "outcome_id": "OUT-1",
        "wq_alpha_id": "A10jgdgg",
        "confirmed_by": "tester",
        "feedback": "认可",
        "evidence_ref": obs("ATT-1"),
    }
    # 空白反馈：落行时就被 confirmations CHECK 拦（楔死防线前移到 INSERT）
    with (
        pytest.raises(sqlite3.IntegrityError, match="绑定不成立"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "INSERT INTO confirmations (confirmation_id, outcome_id, wq_alpha_id,"
            " confirmed_by, feedback, evidence_ref, confirmed_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                base_conf["confirmation_id"],
                base_conf["outcome_id"],
                base_conf["wq_alpha_id"],
                base_conf["confirmed_by"],
                "  ",
                base_conf["evidence_ref"],
                "2026-09-05T00:00:00Z",
            ),
        )
    # 错 Alpha：绑定触发器在 INSERT 就拦（错绑确认行进不来，不再楔死 outcome）
    with (
        pytest.raises(sqlite3.IntegrityError, match="绑定不成立"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "INSERT INTO confirmations (confirmation_id, outcome_id, wq_alpha_id,"
            " confirmed_by, feedback, evidence_ref, confirmed_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                base_conf["confirmation_id"],
                base_conf["outcome_id"],
                "AWRONG",
                base_conf["confirmed_by"],
                base_conf["feedback"],
                base_conf["evidence_ref"],
                "2026-09-05T00:00:00Z",
            ),
        )
    with (
        pytest.raises(sqlite3.IntegrityError, match="绑定成立"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "UPDATE outcomes SET outcome_class='recognized_factor',"
            " counts_as_success=1 WHERE outcome_id='OUT-1'"
        )


def test_confirmation_rows_immutable(store_with_plan):
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    complete(store_with_plan, "ATT-1", wq_alpha_id="A10jgdgg")
    store_with_plan.record_outcome(
        dict(
            OUTCOME,
            outcome_class="pending",
            decision_effect="await_platform_confirmation",
            check_status="passed",
            correlation_status="passed",
        )
    )
    store_with_plan.confirm(
        {
            "confirmation_id": "CONF-1",
            "outcome_id": "OUT-1",
            "wq_alpha_id": "A10jgdgg",
            "confirmed_by": "tester",
            "feedback": "认可",
            "evidence_ref": obs("ATT-1"),
        }
    )
    with (
        pytest.raises(sqlite3.IntegrityError, match="不许改"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute("UPDATE confirmations SET feedback='篡改'")
    with (
        pytest.raises(sqlite3.IntegrityError, match="不许删"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute("DELETE FROM confirmations")


def test_v0_db_with_stale_tables_refuses_stamping(tmp_path):
    """无版本戳但已有 afm 表：不许 IF NOT EXISTS 保旧结构直接盖章。"""
    raw = Store(tmp_path / "raw.db")  # 不走 fixture 的 init_schema，造 v0 脏库
    try:
        raw.conn.execute(
            "CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, whatever TEXT)"
        )
        with pytest.raises(SystemExit, match="无版本戳但已有表"):
            raw.init_schema()
    finally:
        raw.close()


def test_remote_id_rejects_newline_and_placeholder(store_with_plan):
    """fullmatch 收口：尾换行（match 会放行、SQLite 拆账）与 None/NULL 占位词都拒。

    占位词拼进 Location 时会被 id 段校验先拦（PR3 起提取域与校验域一致），
    两种文案等价拒收。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.start_submission("ATT-1")
    for bad in ("A10jgdgg\n", "None", "NULL", "unknown"):
        with pytest.raises(ValueError, match="真实非占位|远端 ID 域"):
            store_with_plan.set_attempt_status(
                "ATT-1",
                AttemptStatus.SUBMITTED,
                expected=AttemptStatus.SUBMITTING,
                remote_location=f"https://api.worldquantbrain.com/simulations/{bad.strip() or 'x'}",
                wq_alpha_id=bad,
            )


def test_consumed_at_is_monotonic_in_sql(store_with_plan):
    """消耗事件 SQL 层不可抹：清空/改写 consumed_at、删除已消耗 attempt 都 abort
    （裸 SQL 抹掉消耗 = 额度复活 = 双花窗口）。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    submit(store_with_plan, "ATT-1", wq_alpha_id="ALPHAATT-1")
    with (
        pytest.raises(sqlite3.IntegrityError, match="单调"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "UPDATE attempts SET consumed_at = NULL WHERE attempt_id = 'ATT-1'"
        )
    with (
        pytest.raises(sqlite3.IntegrityError, match="单调"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "UPDATE attempts SET consumed_at = '1999-01-01T00:00:00Z'"
            " WHERE attempt_id = 'ATT-1'"
        )
    with (
        pytest.raises(sqlite3.IntegrityError, match="不许删"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute("DELETE FROM attempts WHERE attempt_id = 'ATT-1'")


def test_recognized_outcome_immutable(store_with_plan):
    """认可结局不可变：降级、replay 灌 counts=1，裸 SQL 全 abort。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    complete(store_with_plan, "ATT-1", wq_alpha_id="A10jgdgg")
    store_with_plan.record_outcome(
        dict(
            OUTCOME,
            outcome_class="pending",
            decision_effect="await_platform_confirmation",
            check_status="passed",
            correlation_status="passed",
        )
    )
    store_with_plan.confirm(
        {
            "confirmation_id": "CONF-1",
            "outcome_id": "OUT-1",
            "wq_alpha_id": "A10jgdgg",
            "confirmed_by": "tester",
            "feedback": "认可",
            "evidence_ref": obs("ATT-1"),
        }
    )
    with (
        pytest.raises(sqlite3.IntegrityError, match="不可变终态"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "UPDATE outcomes SET outcome_class='no_value', counts_as_success=0"
            " WHERE outcome_id='OUT-1'"
        )
    with (
        pytest.raises(sqlite3.IntegrityError, match="不可变终态"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute("UPDATE outcomes SET counts_as_success=1 WHERE outcome_id='OUT-1'")


def test_operational_error_requires_audit_passed(store_with_plan):
    """audit（我方审计轨迹）任何分类都必须 passed——与判定卡矩阵同规则。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.start_submission("ATT-1")
    store_with_plan.set_attempt_status(
        "ATT-1",
        AttemptStatus.FAILED,
        expected=AttemptStatus.SUBMITTING,
        error="认证失败",
    )
    with pytest.raises(sqlite3.IntegrityError, match="audit_status"):
        store_with_plan.record_outcome(
            dict(
                OUTCOME,
                outcome_class="operational_error",
                research_denominator="excluded",
                evidence_origin="local_executor",
                simulation_status="not_completed",
                check_status="not_run",
                correlation_status="not_run",
                audit_status="failed",
                operational_evidence="http 401",
            )
        )


def test_completed_requires_alpha_at_ddl_level(store_with_plan):
    """completed ⇒ alpha 已知（DDL CHECK 兜底：绕过 Python 入口的裸 SQL 也拦）。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.start_submission("ATT-1")
    store_with_plan.set_attempt_status(
        "ATT-1",
        AttemptStatus.SUBMITTED,
        expected=AttemptStatus.SUBMITTING,
        remote_location="https://api.worldquantbrain.com/simulations/a1",
    )
    with pytest.raises(ValueError, match="wq_alpha_id"):
        store_with_plan.complete_with_observation(
            "ATT-1", obs("A"), "obs/a.md", wq_alpha_id=None
        )
    # DDL 兜底：绕过 Python 入口的裸 SQL 照样撞 CHECK
    with pytest.raises(sqlite3.IntegrityError), store_with_plan.atomic() as conn:
        conn.execute("UPDATE attempts SET status='completed' WHERE attempt_id='ATT-1'")


def test_registration_tables_immutable(store_with_plan):
    """登记即不可变：candidates/grants/plans 裸 UPDATE/DELETE 全 abort——
    改数值 = 新内容 ID 重新登记（裸 UPDATE grants 扩额度 = 额度复活）。"""
    for table, sql in (
        ("candidates", "UPDATE candidates SET source='generated'"),
        ("grants", "UPDATE grants SET max_simulations=100"),
        ("plans", "UPDATE plans SET gates='{}'"),
    ):
        with (
            pytest.raises(sqlite3.IntegrityError, match="不可变"),
            store_with_plan.atomic() as conn,
        ):
            conn.execute(sql)
        with (
            pytest.raises(sqlite3.IntegrityError, match="不可变|不许删"),
            store_with_plan.atomic() as conn,
        ):
            conn.execute(f"DELETE FROM {table}")


def test_attempt_ids_write_once_in_sql(store_with_plan):
    """attempts 的计划/远端标识 SQL 层写一次：裸改 wq_alpha_id 会让确认与落账脱钩。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    submit(store_with_plan, "ATT-1", wq_alpha_id="A10jgdgg", simulation_id="SIM-1")
    with (
        pytest.raises(sqlite3.IntegrityError, match="写一次"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute("UPDATE attempts SET wq_alpha_id='AHACK' WHERE attempt_id='ATT-1'")
    with (
        pytest.raises(sqlite3.IntegrityError, match="写一次"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute("UPDATE attempts SET simulation_id=NULL WHERE attempt_id='ATT-1'")
    # NULL→值 的补登不受影响（ambiguous 决议路径补登 sim id）
    store_with_plan.create_attempt("ATT-2", "PLAN-v1-bbbb", "idem-2")
    store_with_plan.start_submission("ATT-2")
    store_with_plan.set_attempt_status(
        "ATT-2", AttemptStatus.AMBIGUOUS, expected=AttemptStatus.SUBMITTING
    )
    store_with_plan.set_attempt_status(
        "ATT-2",
        AttemptStatus.SUBMITTED,
        expected=AttemptStatus.AMBIGUOUS,
        remote_location="https://api.worldquantbrain.com/simulations/a2",
        simulation_id="SIM-2",
    )  # NULL→SIM-2 补登：不触发写一次


def test_observations_immutable(store_with_plan):
    """观测行落定即不可改（确认的证据引用不许改向）。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    complete(store_with_plan, "ATT-1", wq_alpha_id="A10jgdgg")
    with (
        pytest.raises(sqlite3.IntegrityError, match="不可变"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute("UPDATE observations SET obs_id='ONEW' WHERE attempt_id='ATT-1'")


def test_terminal_outcomes_sealed(store_with_plan):
    """研究终态封存：no_value 原地改 operational_error（缩分母）被拦。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    complete(store_with_plan, "ATT-1", wq_alpha_id="A10jgdgg")
    store_with_plan.record_outcome(dict(OUTCOME))
    with (
        pytest.raises(sqlite3.IntegrityError, match="终态不可变"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "UPDATE outcomes SET outcome_class='operational_error',"
            " research_denominator='excluded', simulation_status='not_completed',"
            " check_status='not_run', correlation_status='not_run',"
            " evidence_origin='local_executor' WHERE outcome_id='OUT-1'"
        )


def test_promotion_must_carry_full_matrix(store_with_plan):
    """晋升同语句不许夹带私货：合法确认后带 failed 门的晋升被触发器拦。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    complete(store_with_plan, "ATT-1", wq_alpha_id="A10jgdgg")
    store_with_plan.record_outcome(
        dict(
            OUTCOME,
            outcome_class="pending",
            decision_effect="await_platform_confirmation",
            check_status="passed",
            correlation_status="passed",
        )
    )
    store_with_plan.confirm(
        {
            "confirmation_id": "CONF-1",
            "outcome_id": "OUT-1",
            "wq_alpha_id": "A10jgdgg",
            "confirmed_by": "tester",
            "feedback": "认可",
            "evidence_ref": obs("ATT-1"),
        }
    )
    # 重置回 pending 以便测试带私货的晋升（确认行已在，触发器只查绑定与矩阵）
    with store_with_plan.atomic() as conn:
        conn.execute("DROP TRIGGER trg_recognized_immutable")
        conn.execute("DROP TRIGGER trg_terminal_outcomes_immutable")
        conn.execute(
            "UPDATE outcomes SET outcome_class='pending', counts_as_success=0,"
            " decision_effect='await_platform_confirmation'"
            " WHERE outcome_id='OUT-1'"
        )
        # 从 DDL 原文截取重建（照抄副本会在 DDL 演进时静默漂移）
        import re as _re

        for name in ("trg_recognized_immutable", "trg_terminal_outcomes_immutable"):
            m = _re.search(
                rf"CREATE TRIGGER IF NOT EXISTS {name}.*?END;",
                schema_mod.DDL,
                _re.DOTALL,
            )
            assert m, name
            conn.execute(m.group(0))
    # 候选是 replay（counts 须 0）——避开来源检查，专测夹带 failed 门
    with (
        pytest.raises(sqlite3.IntegrityError, match="完整矩阵"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "UPDATE outcomes SET outcome_class='recognized_factor', counts_as_success=0,"
            " check_status='failed' WHERE outcome_id='OUT-1'"
        )


def test_confirmation_blank_check_at_insert(store_with_plan):
    """纯空白反馈在 INSERT 就被 CHECK 拦：楔死防线前移（UNIQUE+不可改删的行进不来）。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    complete(store_with_plan, "ATT-1", wq_alpha_id="A10jgdgg")
    store_with_plan.record_outcome(
        dict(
            OUTCOME,
            outcome_class="pending",
            decision_effect="await_platform_confirmation",
            check_status="passed",
            correlation_status="passed",
        )
    )
    with (
        pytest.raises(sqlite3.IntegrityError, match="绑定不成立"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "INSERT INTO confirmations (confirmation_id, outcome_id, wq_alpha_id,"
            " confirmed_by, feedback, evidence_ref, confirmed_at)"
            " VALUES ('CONF-B','OUT-1','A10jgdgg',char(9),'认可',?,'now')",
            (obs("ATT-1"),),
        )


def test_status_rank_guard_in_sql(store_with_plan):
    """状态秩 SQL 兜底：裸 UPDATE 把 submitting 回退成 created（→ 重 POST 双花）、
    终态出边、submitted→ambiguous 全拦；ambiguous→submitted 补登放行。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.start_submission("ATT-1")
    with (
        pytest.raises(sqlite3.IntegrityError, match="非法迁移"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute("UPDATE attempts SET status='created' WHERE attempt_id='ATT-1'")
    store_with_plan.set_attempt_status(
        "ATT-1", AttemptStatus.AMBIGUOUS, expected=AttemptStatus.SUBMITTING
    )
    # ambiguous→submitted 人工补登：同秩但放行
    store_with_plan.set_attempt_status(
        "ATT-1",
        AttemptStatus.SUBMITTED,
        expected=AttemptStatus.AMBIGUOUS,
        remote_location="https://api.worldquantbrain.com/simulations/rank",
    )
    with (
        pytest.raises(sqlite3.IntegrityError, match="非法迁移"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute("UPDATE attempts SET status='submitting' WHERE attempt_id='ATT-1'")
    store_with_plan.set_attempt_status(
        "ATT-1",
        AttemptStatus.FAILED,
        expected=AttemptStatus.SUBMITTED,
        error="平台永久失败",
    )
    with (
        pytest.raises(sqlite3.IntegrityError, match="非法迁移"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute("UPDATE attempts SET status='submitted' WHERE attempt_id='ATT-1'")


def test_completion_entry_and_resume_link(store_with_plan):
    """完成唯一入口 + resolve→complete 全链：补登过 sim id 的 attempt 只传 alpha 也能
    合法完成（省略 = 保留已有值，不再误诊写一次冲突）；同值重放幂等；异值拒。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.start_submission("ATT-1")
    store_with_plan.set_attempt_status(
        "ATT-1", AttemptStatus.AMBIGUOUS, expected=AttemptStatus.SUBMITTING
    )
    store_with_plan.set_attempt_status(
        "ATT-1",
        AttemptStatus.SUBMITTED,
        expected=AttemptStatus.AMBIGUOUS,
        remote_location="https://api.worldquantbrain.com/simulations/resume",
        simulation_id="SIM-9",
    )
    # resolve 补登过 sim id：完成只传 alpha——省略 sim 不触发误诊
    store_with_plan.complete_with_observation(
        "ATT-1", obs("R"), "obs/r.md", wq_alpha_id="ALPHA9"
    )
    row = store_with_plan.conn.execute(
        "SELECT status, simulation_id, wq_alpha_id FROM attempts WHERE attempt_id='ATT-1'"
    ).fetchone()
    assert row["status"] == "completed"
    assert row["simulation_id"] == "SIM-9"  # 省略 = 保留
    # 同值重放：attempt 已 completed → 报「不在 submitted 态」（不静默、不双落观测）
    with pytest.raises(ValueError, match="不在 submitted 态"):
        store_with_plan.complete_with_observation(
            "ATT-1", obs("R2"), "obs/r2.md", wq_alpha_id="ALPHA9"
        )


def test_attempt_identity_write_once_and_no_rank(store_with_plan):
    """attempt_id/attempt_no/idempotency_key 裸 SQL 不可改（改 key 释放逻辑身份 →
    重复创建再 POST）；attempt_no 严格正整（typeof 亲和后判）。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    with (
        pytest.raises(sqlite3.IntegrityError, match="写一次"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "UPDATE attempts SET idempotency_key='idem-hack' WHERE attempt_id='ATT-1'"
        )
    with (
        pytest.raises(sqlite3.IntegrityError, match="写一次"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute("UPDATE attempts SET attempt_no=9 WHERE attempt_id='ATT-1'")
    with pytest.raises(sqlite3.IntegrityError), store_with_plan.atomic() as conn:
        conn.execute(
            "INSERT INTO attempts (attempt_id, plan_id, attempt_no, status, idempotency_key,"
            " status_entered_at) VALUES ('ATT-N','PLAN-v1-bbbb','2x','created','k2','now')"
        )  # 文本 '2x' 穿不进 typeof 正整 CHECK


def test_obs_id_must_be_sha256(store_with_plan):
    """obs_id 必须是原文 sha256：自造 ID 会让认可链引用一个换得了内容的"证据"。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.start_submission("ATT-1")
    store_with_plan.set_attempt_status(
        "ATT-1",
        AttemptStatus.SUBMITTED,
        expected=AttemptStatus.SUBMITTING,
        remote_location="https://api.worldquantbrain.com/simulations/o1",
    )
    with pytest.raises(ValueError, match="sha256"):
        store_with_plan.complete_with_observation(
            "ATT-1", "OBS-FAKE", "obs/x.md", wq_alpha_id="ALPHA1"
        )
    with pytest.raises(ValueError, match="sha256"):
        store_with_plan.record_observation("not-hex", "ATT-1", "obs/x.md")


def test_raw_sql_cannot_forge_lifecycle(store_with_plan):
    """裸 SQL 生命周期伪造全链断：INSERT 非 created 行、非 created 态填 consumed_at、
    created attempt 上落观测/认可链——逐环 abort。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    with (
        pytest.raises(sqlite3.IntegrityError, match="干净 created"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "INSERT INTO attempts (attempt_id, plan_id, attempt_no, status, idempotency_key,"
            " status_entered_at, consumed_at)"
            " VALUES ('ATT-F','PLAN-v1-bbbb',2,'submitting','kx','now','now')"
        )
    store_with_plan.start_submission("ATT-1")  # 合法：created→submitting 首落 consumed
    store_with_plan.set_attempt_status(
        "ATT-1",
        AttemptStatus.SUBMITTED,
        expected=AttemptStatus.SUBMITTING,
        remote_location="https://api.worldquantbrain.com/simulations/f1",
    )
    # 非 created 态上凭空填 consumed_at：ATT-2 已有消耗（start_submission 落），
    # 改值被单调触发器拦；「无消耗的非 created 态」本身已被状态+INSERT 触发器封成不可达
    store_with_plan.create_attempt("ATT-2", "PLAN-v1-bbbb", "idem-2")
    store_with_plan.start_submission("ATT-2")
    store_with_plan.set_attempt_status(
        "ATT-2", AttemptStatus.AMBIGUOUS, expected=AttemptStatus.SUBMITTING
    )
    with (
        pytest.raises(sqlite3.IntegrityError, match="单调"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "UPDATE attempts SET consumed_at='1999-01-01T00:00:00Z' WHERE attempt_id='ATT-2'"
        )
    # created（未提交）attempt 上裸插观测：生命周期触发器拦
    store_with_plan.create_attempt("ATT-3", "PLAN-v1-bbbb", "idem-3")
    with (
        pytest.raises(sqlite3.IntegrityError, match="completed 且已消耗"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "INSERT INTO observations (obs_id, attempt_id, file_path, captured_at)"
            " VALUES (?,'ATT-3','obs/x.md','now')",
            (obs("ATT-3"),),
        )


def test_raw_sql_cannot_forge_recognition_chain(store_with_plan):
    """从 created attempt 伪造完整认可链（观测→pending→确认→晋升）——环环 abort。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    oid = obs("ATT-1")
    # 观测落不进（attempt 未完成）
    with (
        pytest.raises(sqlite3.IntegrityError, match="completed 且已消耗"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "INSERT INTO observations (obs_id, attempt_id, file_path, captured_at)"
            " VALUES (?,'ATT-1','obs/x.md','now')",
            (oid,),
        )
    # 裸 INSERT outcome（可信研究类）：attempt 未完成/缺观测 → 生命周期触发器拦
    with (
        pytest.raises(sqlite3.IntegrityError, match="生命周期"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "INSERT INTO outcomes (outcome_id, attempt_id, outcome_class, counts_as_success,"
            " research_denominator, evidence_origin, decision_effect, simulation_status,"
            " check_status, correlation_status, audit_status, operational_evidence,"
            " classified_at, classifier_version)"
            " VALUES ('OUT-F','ATT-1','pending',0,'included','wq_brain',"
            " 'await_platform_confirmation','completed','passed','passed','passed','none','now','clf')"
        )


def test_operational_evidence_column_enforced(store_with_plan):
    """outcomes.operational_evidence：运行故障必须给非 none 证据；其余类恒 none。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.start_submission("ATT-1")
    store_with_plan.set_attempt_status(
        "ATT-1",
        AttemptStatus.FAILED,
        expected=AttemptStatus.SUBMITTING,
        error="认证失败",
    )
    # 不给证据（none）：入口先拦（比 DDL 早）；裸 SQL 才到 DDL CHECK
    with pytest.raises(ValueError, match="运行证据"):
        store_with_plan.record_outcome(
            dict(
                OUTCOME,
                outcome_class="operational_error",
                research_denominator="excluded",
                evidence_origin="local_executor",
                simulation_status="not_completed",
                check_status="not_run",
                correlation_status="not_run",
                operational_evidence="none",
            )
        )
    with (
        pytest.raises(sqlite3.IntegrityError, match="operational_evidence"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "INSERT INTO outcomes (outcome_id, attempt_id, outcome_class, counts_as_success,"
            " research_denominator, evidence_origin, decision_effect, simulation_status,"
            " check_status, correlation_status, audit_status, operational_evidence,"
            " classified_at, classifier_version)"
            " VALUES ('OUT-E','ATT-1','operational_error',0,'excluded','local_executor','none',"
            " 'not_completed','not_run','not_run','passed','None','now','clf-v1')"
        )
    store_with_plan.record_outcome(
        dict(
            OUTCOME,
            outcome_class="operational_error",
            research_denominator="excluded",
            evidence_origin="local_executor",
            simulation_status="not_completed",
            check_status="not_run",
            correlation_status="not_run",
            operational_evidence="认证失败 401，重试三次无响应",
        )
    )


def test_null_primary_keys_rejected(store_with_plan):
    """SQLite rowid 表的 TEXT 主键可为 NULL：无身份确认行会破坏 exactly-once——
    显式 NOT NULL 后裸 SQL/入口都拦。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    complete(store_with_plan, "ATT-1", wq_alpha_id="A10jgdgg")
    store_with_plan.record_outcome(
        dict(
            OUTCOME,
            outcome_class="pending",
            decision_effect="await_platform_confirmation",
            check_status="passed",
            correlation_status="passed",
        )
    )
    with (
        pytest.raises(sqlite3.IntegrityError, match="NOT NULL"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "INSERT INTO confirmations (confirmation_id, outcome_id, wq_alpha_id,"
            " confirmed_by, feedback, evidence_ref, confirmed_at)"
            " VALUES (NULL,'OUT-1','A10jgdgg','t','认可',?,'now')",
            (obs("ATT-1"),),
        )


def test_raw_sql_budget_window_in_status_trigger(store_with_plan):
    """created→submitting 的裸 SQL 也要过预算+时窗（与 start_submission 同判定）。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    # 额度耗尽路径：两条 attempt 已消耗，第三条裸 UPDATE 进 submitting → 拦
    store_with_plan.create_attempt("ATT-2", "PLAN-v1-bbbb", "idem-2")
    submit(store_with_plan, "ATT-2", wq_alpha_id="ALPHAATT-2")
    store_with_plan.create_attempt("ATT-3", "PLAN-v1-bbbb", "idem-3")
    # ATT-1 还在 created——先合法消耗 ATT-1（额度 2 用满）
    submit(store_with_plan, "ATT-1", wq_alpha_id="ALPHAATT-1")
    with (
        pytest.raises(sqlite3.IntegrityError, match="预算或时窗"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "UPDATE attempts SET status='submitting', consumed_at='2026-09-06T00:00:00Z',"
            " status_entered_at='2026-09-06T00:00:00Z' WHERE attempt_id='ATT-3'"
        )


def test_column_level_identity_checks(store_with_plan):
    """列级身份：空白 Location（ambiguous 首落会楔死）、字符域外远端 ID、
    非 64hex 的 obs_id——裸 SQL 全拦；created 落行不得预填远端字段。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    with (
        pytest.raises(
            sqlite3.IntegrityError, match="远端标识只能随对应|remote_location"
        ),
        store_with_plan.atomic() as conn,
    ):
        conn.execute("UPDATE attempts SET remote_location=' ' WHERE attempt_id='ATT-1'")
    with (
        pytest.raises(sqlite3.IntegrityError, match="远端标识只能随对应|wq_alpha_id"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "UPDATE attempts SET wq_alpha_id='bad id!' WHERE attempt_id='ATT-1'"
        )
    # obs_id 格式 CHECK 在已完成 attempt 上验（未完成先撞生命周期触发器）
    submit(store_with_plan, "ATT-1", wq_alpha_id="ALPHAATT-1")
    store_with_plan.complete_with_observation(
        "ATT-1", observation_id(b"raw-x"), "obs/x.md", wq_alpha_id="ALPHAATT-1"
    )
    with (
        pytest.raises(sqlite3.IntegrityError, match="obs_id"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "INSERT INTO observations (obs_id, attempt_id, file_path, captured_at)"
            " VALUES ('ZZZfake','ATT-1','x','now')"
        )
    with (
        pytest.raises(sqlite3.IntegrityError, match="干净 created"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "INSERT INTO attempts (attempt_id, plan_id, attempt_no, status, idempotency_key,"
            " status_entered_at, remote_location)"
            " VALUES ('ATT-P','PLAN-v1-bbbb',9,'created','kp','now','https://x/y')"
        )


def test_remote_id_placeholders_blocked_in_sql(store_with_plan):
    """远端 ID 列 CHECK 补强：占位词（None/unknown/todo）与空串裸 SQL 也写不进
    （否则沿确认链计成功，或被写一次锁死无法补正）。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    for col, bad in (
        ("wq_alpha_id", "None"),
        ("wq_alpha_id", "unknown"),
        ("simulation_id", "todo"),
        ("simulation_id", ""),
    ):
        with pytest.raises(sqlite3.IntegrityError), store_with_plan.atomic() as conn:
            conn.execute(
                f"UPDATE attempts SET {col}=? WHERE attempt_id='ATT-1'", (bad,)
            )


def test_trigger_clock_not_trustworthy_input(store_with_plan):
    """时窗触发器用 SQLite 当前时间：伪造历史 status_entered_at 绕不过过期授权。"""
    store_with_plan.register_grant(
        dict(
            GRANT,
            grant_id="GRANT-v1-exp",
            file_sha256="h-exp",
            not_after="2000-01-01T00:00:00Z",
        )
    )
    store_with_plan.create_plan(
        dict(
            PLAN,
            plan_id="PLAN-v1-exp",
            grant_id="GRANT-v1-exp",
            candidate_id="CAND-v1-cccc",
        )
    )
    store_with_plan.create_attempt("ATT-E", "PLAN-v1-exp", "idem-e")
    with (
        pytest.raises(sqlite3.IntegrityError, match="预算或时窗"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "UPDATE attempts SET status='submitting', consumed_at='1999-01-01T00:00:00Z',"
            " status_entered_at='1999-01-01T00:00:00Z' WHERE attempt_id='ATT-E'"  # 伪造历史时间
        )


def test_remote_prefill_on_created_blocked(store_with_plan):
    """UPDATE 预填（INSERT 之外的另一条路）：created/submitting 态上落远端标识全拒——
    首落只能随对应迁移（→submitted 落 Location/sim/alpha，→completed 可补 sim/alpha）。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    with (
        pytest.raises(sqlite3.IntegrityError, match="首落|随对应"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "UPDATE attempts SET remote_location='https://api.worldquantbrain.com/simulations/pre',"
            " simulation_id='SIMPRE', wq_alpha_id='ALPHAPRE' WHERE attempt_id='ATT-1'"
        )
    store_with_plan.start_submission("ATT-1")  # submitting 态同样不许预填
    with (
        pytest.raises(sqlite3.IntegrityError, match="首落|随对应"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "UPDATE attempts SET wq_alpha_id='ALPHAPRE' WHERE attempt_id='ATT-1'"
        )


def test_na_is_valid_remote_id(store_with_plan):
    """'na' 符合契约正则——不是占位词（三方对齐：python/check.sh/DDL 都收）。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.start_submission("ATT-1")
    store_with_plan.set_attempt_status(
        "ATT-1",
        AttemptStatus.SUBMITTED,
        expected=AttemptStatus.SUBMITTING,
        remote_location="https://api.worldquantbrain.com/simulations/na1",
        wq_alpha_id="na",  # 合法 ID：若 DDL 仍拒，预算已消耗的 attempt 会楔死
    )


def test_nul_and_blob_bypass_blocked(store_with_plan):
    """NUL 后缀拆 UNIQUE / BLOB 绕字符域：typeof+instr+字节长度三层拦。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    with pytest.raises(sqlite3.IntegrityError), store_with_plan.atomic() as conn:
        conn.execute(
            "UPDATE attempts SET wq_alpha_id=? WHERE attempt_id='ATT-1'",
            ("A\x00!",),
        )
    with pytest.raises(sqlite3.IntegrityError), store_with_plan.atomic() as conn:
        conn.execute(
            "UPDATE attempts SET simulation_id=CAST(x'4142' AS BLOB) WHERE attempt_id='ATT-1'"
        )


def test_confirmation_auto_promotes_and_orphan_impossible(store_with_plan):
    """确认 INSERT 即自动晋升：孤立确认行（楔死 pending）在结构上不存在——
    INSERT 与晋升同一语句原子完成。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    complete(store_with_plan, "ATT-1", wq_alpha_id="A10jgdgg")
    store_with_plan.record_outcome(
        dict(
            OUTCOME,
            outcome_class="pending",
            decision_effect="await_platform_confirmation",
            check_status="passed",
            correlation_status="passed",
        )
    )
    store_with_plan.confirm(
        {
            "confirmation_id": "CONF-1",
            "outcome_id": "OUT-1",
            "wq_alpha_id": "A10jgdgg",
            "confirmed_by": "tester",
            "feedback": "认可",
            "evidence_ref": observation_id(b"ATT-1"),
        }
    )
    row = store_with_plan.conn.execute(
        "SELECT outcome_class, counts_as_success FROM outcomes WHERE outcome_id='OUT-1'"
    ).fetchone()
    assert row["outcome_class"] == "recognized_factor"
    assert row["counts_as_success"] == 0  # replay 候选
    # 孤立确认：裸 SQL 只插确认不晋升——不可能（AFTER 触发器同语句晋升）
    store_with_plan.create_attempt("ATT-2", "PLAN-v1-bbbb", "idem-2")
    complete(store_with_plan, "ATT-2", wq_alpha_id="A2xxxxxx")
    store_with_plan.record_outcome(
        dict(
            OUTCOME,
            outcome_id="OUT-2",
            attempt_id="ATT-2",
            outcome_class="pending",
            decision_effect="await_platform_confirmation",
            check_status="passed",
            correlation_status="passed",
        )
    )
    store_with_plan.conn.execute(
        "DROP TRIGGER trg_confirmations_auto_promote"
    )  # 模拟"只插不晋升"
    with store_with_plan.atomic() as conn:
        conn.execute(
            "INSERT INTO confirmations (confirmation_id, outcome_id, wq_alpha_id,"
            " confirmed_by, feedback, evidence_ref, confirmed_at)"
            " VALUES ('CONF-2','OUT-2','A2xxxxxx','t','认可',?,'now')",
            (observation_id(b"ATT-2"),),
        )
    row2 = store_with_plan.conn.execute(
        "SELECT outcome_class FROM outcomes WHERE outcome_id='OUT-2'"
    ).fetchone()
    assert (
        row2["outcome_class"] == "pending"
    )  # 没有自动晋升 → 孤立（反证触发器的必要性）


def test_pending_outcome_cannot_be_laundered(store_with_plan):
    """pending 行 UPDATE 只许晋升：洗类（→operational_error 缩分母/→no_value）
    与换挂 attempt_id 全拒——一条 UPDATE 洗掉待确认件且不留审计的路封死。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    complete(store_with_plan, "ATT-1", wq_alpha_id="A10jgdgg")
    store_with_plan.create_attempt("ATT-2", "PLAN-v1-bbbb", "idem-2")
    complete(store_with_plan, "ATT-2", wq_alpha_id="A2xxxxxx")
    store_with_plan.record_outcome(
        dict(
            OUTCOME,
            outcome_class="pending",
            decision_effect="await_platform_confirmation",
            check_status="passed",
            correlation_status="passed",
        )
    )
    store_with_plan.record_outcome(
        dict(
            OUTCOME,
            outcome_id="OUT-2",
            attempt_id="ATT-2",
            outcome_class="pending",
            decision_effect="await_platform_confirmation",
            check_status="passed",
            correlation_status="passed",
        )
    )
    # 洗类：pending → operational_error（全 CHECK 可满足）——拒
    with (
        pytest.raises(sqlite3.IntegrityError, match="pending 行只许晋升"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "UPDATE outcomes SET outcome_class='operational_error',"
            " research_denominator='excluded', evidence_origin='local_executor',"
            " simulation_status='not_completed', check_status='not_run',"
            " correlation_status='not_run', operational_evidence='洗掉的'"
            " WHERE outcome_id='OUT-1'"
        )
    # 洗类：pending → no_value——拒
    with (
        pytest.raises(sqlite3.IntegrityError, match="pending 行只许晋升"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute(
            "UPDATE outcomes SET outcome_class='no_value', decision_effect='none'"
            " WHERE outcome_id='OUT-1'"
        )
    # 换挂血缘：改 attempt_id——拒
    with (
        pytest.raises(sqlite3.IntegrityError, match="pending 行只许晋升"),
        store_with_plan.atomic() as conn,
    ):
        conn.execute("UPDATE outcomes SET attempt_id='ATT-2' WHERE outcome_id='OUT-1'")
    # 合法路径不受影响：confirm（auto-promote 只改 3 列）
    store_with_plan.confirm(
        {
            "confirmation_id": "CONF-1",
            "outcome_id": "OUT-1",
            "wq_alpha_id": "A10jgdgg",
            "confirmed_by": "tester",
            "feedback": "认可",
            "evidence_ref": observation_id(b"ATT-1"),
        }
    )
    row = store_with_plan.conn.execute(
        "SELECT outcome_class FROM outcomes WHERE outcome_id='OUT-1'"
    ).fetchone()
    assert row["outcome_class"] == "recognized_factor"


def test_inverted_grant_window_rejected(store):
    """倒置时窗（not_before > not_after）登记即拒——运行期的报错会误导排查。"""
    with pytest.raises(ValueError, match="时窗倒置"):
        store.register_grant(
            dict(
                GRANT,
                grant_id="GRANT-v1-inv",
                file_sha256="h-inv",
                not_before="2027-01-01T00:00:00Z",
                not_after="2026-01-01T00:00:00Z",
            )
        )


def test_location_whitelist_depth(store_with_plan):
    """纵深第二层：client 拦过一次，台账写入口再拦（resume 的 GET 直接用此值）。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    store_with_plan.start_submission("ATT-1")
    for bad in (
        "https://evil.example.com/simulations/x",
        "http://api.worldquantbrain.com/simulations/x",
        "https://api.worldquantbrain.com/alphas/A1",
        "https://api.worldquantbrain.com/simulations/../secrets",
    ):
        with pytest.raises(ValueError, match="白名单"):
            store_with_plan.set_attempt_status(
                "ATT-1",
                AttemptStatus.SUBMITTED,
                expected=AttemptStatus.SUBMITTING,
                remote_location=bad,
            )
    ok = "https://api.worldquantbrain.com/simulations/sim-1"
    store_with_plan.set_attempt_status(
        "ATT-1",
        AttemptStatus.SUBMITTED,
        expected=AttemptStatus.SUBMITTING,
        remote_location=ok,
    )
    assert (
        store_with_plan.conn.execute(
            "SELECT remote_location FROM attempts WHERE attempt_id='ATT-1'"
        ).fetchone()["remote_location"]
        == ok
    )


def test_column_check_direct_hit(store_with_plan):
    """列级占位词 CHECK 的直接命中（经合法路径到 submitted，再同语句 UPDATE 标识列）——
    此前测试全被首落触发器先行拦截，CHECK 层零覆盖。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    submit(store_with_plan, "ATT-1", wq_alpha_id="A10jgdgg")
    # 首落触发器不管 wq_alpha_id（已有值）——占位词由列 CHECK 拦
    with pytest.raises(sqlite3.IntegrityError), store_with_plan.atomic() as conn:
        conn.execute("UPDATE attempts SET wq_alpha_id='None' WHERE attempt_id='ATT-1'")
    with pytest.raises(sqlite3.IntegrityError), store_with_plan.atomic() as conn:
        conn.execute("UPDATE attempts SET simulation_id='' WHERE attempt_id='ATT-1'")


def test_audit_timestamp_format_gated(store_with_plan):
    """审计时间戳列 GLOB 兜底（展示字段不设防的声明作废——乱时间会破坏
    list_inflight 排序）：裸 SQL 写垃圾时间拒。"""
    store_with_plan.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    with pytest.raises(sqlite3.IntegrityError), store_with_plan.atomic() as conn:
        conn.execute(
            "UPDATE attempts SET status_entered_at='昨天' WHERE attempt_id='ATT-1'"
        )


def test_migration_trigger_when_matches_ddl():
    """触发器文本的单源与等价：v14→v15 迁移仍自带一份 WHEN（历史段，与主文
    逐字比对锁等价）；trg_terminal_outcomes_immutable 自 v18 起与 DDL 主文
    **共用 _TERMINAL_TRIGGER_TAIL**——两份维护税归零，此处的断言改为
    「主文/迁移用的替换语句都真的内嵌了那段单源文本」（防插值事故，而非等价）。"""

    def when_of(text: str, trg: str = "trg_outcomes_insert_lifecycle") -> str:
        m = re.search(rf"{trg}.*?WHEN (.*?)BEGIN", text, re.DOTALL)
        assert m, "触发器定义不在文本中"
        return re.sub(r"\s+", " ", m.group(1)).strip()

    assert when_of(schema_mod.DDL) == when_of(schema_mod._MIGRATION_14_15)
    assert schema_mod._TERMINAL_TRIGGER_DDL in schema_mod.DDL
    assert schema_mod._TERMINAL_TRIGGER_REPLACE.endswith(
        schema_mod._TERMINAL_TRIGGER_TAIL
    )


def test_terminal_trigger_pins_decision_effect(store):
    """触发器 WHEN 里钉的 decision_effect 字面值与 models 常量同源
    （codex 评审 P1：臂二只钉目标类不够——裸 SQL 可改类不携决策效果，
    留下 decision_effect='none' 的 effective_negative 行）。SQL 层只能写字面量，
    此断言就是那份「单源」的机器凭证。

    臂一那条是补的（minimax 第 5 轮 P3-4）：删掉它不会让任何别的测试变红——
    storage 层仍会兜底，但「裸 SQL 也拦得住」的最后一道闸就此静默削弱。故两条臂
    各钉一条，谁少谁红；断言的是 sqlite_master 里**装好的**那份，不只是模板文本
    （模板与落库文本漂移时，前者绿后者红）。"""
    from afm.models import (
        DECISION_EFFECT_AWAIT_PLATFORM_CONFIRMATION,
        DECISION_EFFECT_BLOCK_RESUBMISSION,
    )

    installed = store.conn.execute(
        "SELECT sql FROM sqlite_master WHERE name=?",
        (schema_mod._TERMINAL_TRIGGER_NAME,),
    ).fetchone()[0]
    for effect in (
        DECISION_EFFECT_AWAIT_PLATFORM_CONFIRMATION,
        DECISION_EFFECT_BLOCK_RESUBMISSION,
    ):
        needle = f"NEW.decision_effect IS '{effect}'"
        assert needle in schema_mod._TERMINAL_TRIGGER_TAIL
        assert needle in installed, f"装到库里的触发器没钉 {effect}"


def test_terminal_trigger_uses_no_null_unsafe_comparison():
    """整条臂里不许出现 `列 = 字面量` 这类 NULL 不安全比较（机械规则，防回归）。

    臂是**合取**：任一合取项算成 NULL，整条 `NOT (…)` 也得 NULL，而触发器 WHEN 不是
    TRUE 就不触发——**整条臂被静默关掉**（比钉子漏一列更狠）。`=` 在可空列上正是这样
    算成 NULL 的；`IS` 是 NULL 安全相等（NULL IS 'x' 得 FALSE ⇒ 臂不成立 ⇒ ABORT）。
    实测出处：本提交的定值子句最初写成 `=`，加一条可空列的要求进 `_PENDING_REQUIRED`
    就能把臂一关掉——变异测试照出来的，不是推演。
    """
    tail = schema_mod._TERMINAL_TRIGGER_TAIL
    when = tail[: tail.index("BEGIN")]
    assert not re.findall(r"\b(?:NEW|OLD)\.\w+\s*=", when), (
        "臂里出现 NULL 不安全比较（应用 IS）"
    )


def test_terminal_trigger_arms_cover_every_outcomes_column(store):
    """臂的完备性是「构造保证」而非「列举周全」的机器凭证（fail-closed）。

    断言三条：① `_OUTCOMES_COLUMNS` 与真实 schema 逐字逐序一致；② 每条臂的
    「允许改动列」是列的子集；③ 允许集合之外的每一列都恰在 `_pin_clause` 生成的
    钉子集合里、集合内的列都不在。给 outcomes 加列而未归类 ⇒ 本测试红。

    这是 codex 两轮评审同族 finding 的收口：只要臂还在用**正列举**（列出「必须
    相等的字段」），它就结构上不可能完备——第 1 轮点出 decision_effect、
    第 2 轮点出 outcome_id/checks/metrics，修法都是「再加一个 AND」，属补例子。
    改为反列举后，漏归类的方向变成「钉子更强」（拒绝）而不是「约束更松」（放行）。
    """
    cols = [r[1] for r in store.conn.execute("PRAGMA table_info(outcomes)")]
    assert cols == list(schema_mod._OUTCOMES_COLUMNS), "加列必须同步 _OUTCOMES_COLUMNS"
    for allow in (
        schema_mod._ARM_PENDING_MUTABLE,
        schema_mod._ARM_EFFECTIVE_NEGATIVE_MUTABLE,
    ):
        assert allow <= set(cols)
        pin = schema_mod._pin_clause(allow)
        for col in cols:
            if col in allow:
                assert f"NEW.{col} IS OLD.{col}" not in pin
            else:
                assert f"NEW.{col} IS OLD.{col}" in pin, (
                    f"{col} 未归类：既不在允许集合也没被钉"
                )
        assert pin in schema_mod._TERMINAL_TRIGGER_TAIL  # 防插值事故


def test_reclassify_arm_allow_sets_match_primitive_updates():
    """臂的「允许改动列」= 原语 UPDATE 真正写的列（机器判，不靠读注释）。

    这是上一条契约测试缺的另一半：那边验「允许 ∪ 钉子 = 全部列」（不漏格），
    这边验「允许 = 原语 SET 的列」（不多不少）。缺了这半，臂可能在**另一个方向**
    出错——允许集合里多写一列，触发器就放行了一条原语并不写的改动路径。
    两边都机器判之后，「臂与原语」这对耦合才算真的钉住。
    """

    def set_columns(sql: str) -> set[str]:
        # 取 SET 与 WHERE 之间的赋值目标列名；COALESCE(?, metrics) 里没有 `=`，
        # 故不会被误当成一列
        body = sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
        return {m.group(1) for m in re.finditer(r"(?:^|,)\s*(\w+)\s*=", body)}

    assert set_columns(schema_mod._RECLASSIFY_PENDING_UPDATE) == set(
        schema_mod._ARM_PENDING_MUTABLE
    )
    assert set_columns(schema_mod._RECLASSIFY_NEGATIVE_UPDATE) == set(
        schema_mod._ARM_EFFECTIVE_NEGATIVE_MUTABLE
    )


def test_pending_required_matches_ddl_check():
    """`_PENDING_REQUIRED` = outcomes 表里对 pending 行生效的跨列 CHECK 之并
    （从 DDL 文本解析回来，两向相等；codex 第 4 轮 P1）。

    P1 的形态：臂一预检只验了「completed + 观测行在」，而 pending 后态另有多项
    DDL 要求。op_error 恰是唯一豁免这些要求的类，于是能带着
    `evidence_origin=local_executor`（executor: classify_contract / 孤儿补账 /
    resolved_lost）或 `simulation_status=not_completed`（simulation_error /
    poll_contract）落账；改判时 UPDATE 必被 DDL 拒——而决议已写，孤儿就此留下。
    修法不能是「再加一个 if」：漏检的那一项会换一列再来（本 PR 已经栽过一轮）。
    故把「pending 要求什么」变成 DDL 的机器可读副本 + 本条对账，预检从副本派生。

    解析规则（表内每条 CHECK 三段式）：丢弃 `outcome_class` 自身的比较（它是判据
    不是要求）；跳过以 `outcome_class != 'operational_error'` 起头的子句（那条只管
    op_error 分支，对 pending 不生效）；其余子句里的 `列 = 字面量` 全部收下。
    """
    start = schema_mod.DDL.index("CREATE TABLE IF NOT EXISTS outcomes (")
    body = schema_mod.DDL[
        start : schema_mod.DDL.index("CREATE TABLE IF NOT EXISTS confirmations")
    ]
    required: dict[str, str] = {}
    for seg in body.split("CHECK (")[1:]:
        seg = seg.split("),")[0]  # 到本 CHECK 结束（DDL 里逐行 4 空格缩进）
        if re.match(r"outcome_class\s*!=\s*'operational_error'", seg):
            continue  # 只管 op_error 分支：对 pending 行不生效
        for col, quoted, num in re.findall(r"(\w+)\s*=\s*(?:'([^']*)'|(\d+))", seg):
            if col == "outcome_class":
                continue  # 判据列，不是对 pending 的要求
            required[col] = quoted or num
    assert required == schema_mod._PENDING_REQUIRED, (
        "DDL 对 pending 行的要求与 _PENDING_REQUIRED 不一致"
    )


def test_pending_required_columns_are_pinned_by_arm_or_prechecked():
    """pending 的每项要求都各有归属：钉子列（改判后改不动）由预检覆盖，
    放行列（原语自己写）由臂子句钉成要求值。两者合起来 = 后态必然合规。

    这是上一条的另一半：那边保证「要求清单与 DDL 同源」，这边保证「清单里每一项
    都真有人在管」——覆盖集合由 _ARM_PENDING_MUTABLE 派生，不是手写清单，
    故挪动某列在允许/钉子两侧的归属时，覆盖自动跟着走（fail-closed）。
    """
    allow = schema_mod._ARM_PENDING_MUTABLE
    assert (
        set(schema_mod._PENDING_PRECHECK_COLUMNS)
        == set(schema_mod._PENDING_REQUIRED) - allow
    )
    # 定值从**最终的触发器文本**里解析回来（不读生成它的那个 dict——解析成品
    # 才有牙齿：子句没插进去、缩进走样、f-string 拼错都会在此红）
    arm1 = schema_mod._TERMINAL_TRIGGER_TAIL.split(
        "AND NOT (OLD.outcome_class IS 'no_value'"
    )[0]
    arm1_literals = dict(re.findall(r"NEW\.(\w+) IS '([^']*)'", arm1))
    for col, want in schema_mod._PENDING_REQUIRED.items():
        if col in allow:
            assert arm1_literals.get(col) == want, (
                f"{col} 在放行列却未被臂一钉成 {want}"
            )
        else:
            assert col in schema_mod._PENDING_PRECHECK_COLUMNS


@pytest.mark.parametrize(
    ("origin", "sim", "reclassifiable"),
    [
        # 四种 op_error 现场都在 executor 里真实可达（见 _PENDING_REQUIRED 注释）：
        # 达标的是 check 合约错误，其余三种分别来自 classify_contract / 孤儿补账 /
        # simulation_error·resolved_lost。
        ("wq_brain", "completed", True),
        ("local_executor", "completed", False),
        ("wq_brain", "not_completed", False),
        ("local_executor", "not_completed", False),
    ],
)
def test_precheck_reclassify_to_pending_rejects_rows_whose_pinned_cols_violate_pending(
    store_with_plan, origin, sim, reclassifiable
):
    """预检按派生集合逐列拦：证据来源 / 仿真状态不达标的 op_error 行不可改判。

    拦在下手之前是关键：原语是先写决议再 UPDATE，UPDATE 撞 DDL 就等于留下
    「决议已写、改判永不可达」，重跑还会被去重闸判成已有决议。
    """
    from afm.identity import observation_id

    s = store_with_plan
    s.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-pre")
    submit(s, "ATT-1")
    s.complete_with_observation(
        "ATT-1",
        observation_id(b"pre-1"),
        "obs/pre1.md",
        wq_alpha_id="ALPHApre1",
        simulation_id="SIMpre1",
    )
    s.record_outcome(
        {
            **OUTCOME,
            "outcome_id": "OUT-pre1",
            "attempt_id": "ATT-1",
            "outcome_class": "operational_error",
            "research_denominator": "excluded",
            "evidence_origin": origin,
            "simulation_status": sim,
            "operational_evidence": "simulation_error:INTERNAL_ERROR",
        }
    )
    updates = {
        "decision_effect": "await_platform_confirmation",
        "check_status": "passed",
        "correlation_status": "passed",
        "checks": "{}",
        "metrics": None,
    }
    if reclassifiable:
        s.precheck_reclassify_to_pending("ATT-1")  # 达标：静默通过
        s.reclassify_to_pending(
            "ATT-1", decided_by="维护者", note="核实通过", updates=updates
        )
        return
    with pytest.raises(ValueError, match="不满足 DDL 契约"):
        s.precheck_reclassify_to_pending("ATT-1")
    # 原语自身也必须拦（executor 直调也不能绕出孤儿决议）
    with pytest.raises(ValueError, match="不满足 DDL 契约"):
        s.reclassify_to_pending(
            "ATT-1", decided_by="维护者", note="试图改判", updates=updates
        )
    assert (
        s.conn.execute(
            "SELECT outcome_class FROM outcomes WHERE attempt_id='ATT-1'"
        ).fetchone()[0]
        == "operational_error"
    )


def test_precheck_verdict_equals_the_database_verdict_on_every_row_shape(tmp_path):
    """差分对照：**预检的裁决必须逐格等于数据库自己的裁决**（不经过常量、不经过解析器）。

    上一条测试把「pending 要求什么」与 DDL 文本对账，但它信的是那条解析规则——
    解析规则少收一条要求时，`_PENDING_REQUIRED` 跟着少收，两边「一致」，照样绿。
    本测试换个方向：真造行、真跑两条路，用**数据库自己的反应**当判据。
    - 预检放行而数据库拒（DDL CHECK 或触发器 ABORT）⇒ **fail-open**，正是第 4 轮 P1：
      此时决议已经写下了，改判永不可达、重跑还被去重闸挡住。
    - 预检拦下而数据库其实会放行 ⇒ **误拦**（方向安全，但同样是缺陷）。

    行形状取「合法 op_error 行能取到的叉积」：证据来源 × 仿真状态 × 两个可空证据列
    有无值（后者顺带压 `IS` 的 NULL 安全——`=` 版本会在此格放行）。
    """
    s = Store(tmp_path / "ledger.db")
    s.init_schema()
    s.register_candidate("CAND-v1-cccc", "replay", "c/c1.yaml", "hash1", None)
    s.register_grant(dict(GRANT, max_simulations=64, file_sha256="beefdiff"))
    s.create_plan(dict(PLAN))
    updates = {
        "decision_effect": "await_platform_confirmation",
        "check_status": "passed",
        "correlation_status": "passed",
        "checks": "{}",
        "metrics": None,
    }
    params = (
        updates["decision_effect"],
        updates["check_status"],
        updates["correlation_status"],
        updates["checks"],
        updates["metrics"],
    )
    cases = 0
    for origin in ("wq_brain", "local_executor"):
        for sim in ("completed", "not_completed"):
            for evidence_cols in (None, "{}"):
                i = cases
                cases += 1
                aid = f"ATT-{i}"
                s.create_attempt(aid, "PLAN-v1-bbbb", f"idem-diff{i}")
                submit(s, aid)
                s.complete_with_observation(
                    aid,
                    observation_id(f"diff-{i}".encode()),
                    f"obs/diff{i}.md",
                    wq_alpha_id=f"ALPHAdiff{i}",
                    simulation_id=f"SIMdiff{i}",
                )
                s.record_outcome(
                    {
                        **OUTCOME,
                        "outcome_id": f"OUT-diff{i}",
                        "attempt_id": aid,
                        "outcome_class": "operational_error",
                        "research_denominator": "excluded",
                        "evidence_origin": origin,
                        "simulation_status": sim,
                        "metrics": evidence_cols,
                        "checks": evidence_cols,
                        "operational_evidence": "simulation_error:INTERNAL_ERROR",
                    }
                )
                label = f"{origin}/{sim}/证据列={evidence_cols}"
                try:
                    s.precheck_reclassify_to_pending(aid)
                except ValueError:
                    pre_ok = False
                else:
                    pre_ok = True
                if pre_ok:
                    try:
                        s.reclassify_to_pending(
                            aid, decided_by="维护者", note="差分", updates=updates
                        )
                    except sqlite3.IntegrityError as exc:
                        raise AssertionError(
                            f"{label}：预检放行但数据库拒（fail-open）——{exc}"
                        ) from exc
                    continue
                # 预检拦下了：直接打原语 SQL，量数据库自己的裁决（触发器按臂放行这条
                # UPDATE，故这里只可能撞 DDL 跨列 CHECK）
                with pytest.raises(sqlite3.IntegrityError):
                    s.conn.execute(
                        schema_mod._RECLASSIFY_PENDING_UPDATE, (*params, aid)
                    )
    assert cases == 8
    s.close()


def test_reclassify_primitive_refuses_loudly_without_touching_the_ledger(
    store_with_plan,
):
    """改判原语对**任何**输入都只抛 ValueError，绝不抛 IntegrityError（第 5 轮 P1）。

    差别不在措辞：IntegrityError 说明语句真打到库上了——而「干跑」与原语跑的是同
    一句语句，拦不住它就说明可达性证明漏了。改判是「决议已写、台账未动」的补做，
    台账必须原样不动，改判方向还能重试或换判据。
    """
    from afm.identity import observation_id

    s = store_with_plan
    s.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-loud")
    submit(s, "ATT-1")
    s.complete_with_observation(
        "ATT-1",
        observation_id(b"loud-1"),
        "obs/loud1.md",
        wq_alpha_id="ALPHAloud1",
        simulation_id="SIMloud1",
    )
    s.record_outcome(
        {
            **OUTCOME,
            "outcome_id": "OUT-loud1",
            "attempt_id": "ATT-1",
            "outcome_class": "operational_error",
            "research_denominator": "excluded",
            "evidence_origin": "wq_brain",
            "operational_evidence": "check_fetch_failed:ResponseContractError",
        }
    )
    good = {
        "decision_effect": "await_platform_confirmation",
        "check_status": "passed",
        "correlation_status": "passed",
        "checks": "{}",
        "metrics": None,
    }
    # 每条坏载荷都撞在不同层：臂的定值子句 / DDL 跨列 CHECK / 原语自己的复验
    for bad in (
        good | {"check_status": "failed"},
        good | {"correlation_status": "not_run"},
        good | {"decision_effect": "none"},
        good | {"research_denominator": "excluded"},  # 不在 allowed 集合内
    ):
        with pytest.raises(ValueError):
            s.reclassify_to_pending(
                "ATT-1", decided_by="维护者", note="坏载荷", updates=bad
            )
    assert (
        s.conn.execute(
            "SELECT outcome_class, check_status, decision_effect FROM outcomes"
            " WHERE attempt_id='ATT-1'"
        ).fetchone()[:]
        == ("operational_error", "failed", "none")  # 夹具原值，一个字段都没动
    )
    s.reclassify_to_pending("ATT-1", decided_by="维护者", note="合规", updates=good)
    assert (
        s.conn.execute(
            "SELECT outcome_class FROM outcomes WHERE attempt_id='ATT-1'"
        ).fetchone()[0]
        == "pending"
    )


def test_reachability_dry_run_leaves_no_trace_on_the_ledger(store_with_plan):
    """干跑必须无副作用：它在 SAVEPOINT 里真跑了一次改判 UPDATE（否则不算证明），
    回滚不干净就会把台账提前改成 pending——真执行时 CAS 反而会失败。
    """
    from afm.identity import observation_id

    s = store_with_plan
    s.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-dry")
    submit(s, "ATT-1")
    s.complete_with_observation(
        "ATT-1",
        observation_id(b"dry-1"),
        "obs/dry1.md",
        wq_alpha_id="ALPHAdry1",
        simulation_id="SIMdry1",
    )
    s.record_outcome(
        {
            **OUTCOME,
            "outcome_id": "OUT-dry1",
            "attempt_id": "ATT-1",
            "outcome_class": "operational_error",
            "research_denominator": "excluded",
            "evidence_origin": "wq_brain",
            "operational_evidence": "check_fetch_failed:ResponseContractError",
        }
    )
    before = s.conn.execute(
        "SELECT * FROM outcomes WHERE attempt_id='ATT-1'"
    ).fetchone()[:]
    s.assert_reclassify_to_pending_reachable(
        "ATT-1",
        updates={
            "decision_effect": "await_platform_confirmation",
            "check_status": "passed",
            "correlation_status": "passed",
            "checks": "{}",
            "metrics": None,
        },
    )
    assert (
        s.conn.execute("SELECT * FROM outcomes WHERE attempt_id='ATT-1'").fetchone()[:]
        == before
    ), "干跑留下了痕迹：SAVEPOINT 回滚不干净"
    assert not s.conn.in_transaction, "干跑后留着半开事务"


@pytest.mark.parametrize(
    ("row_class", "arm"),
    [("no_value", "pending"), ("effective_negative", "negative")],
)
def test_reachability_dry_run_requires_the_reclassify_to_hit_a_row(
    store_with_plan, row_class, arm
):
    """干跑断 rowcount==1：SQL 合法 ≠ 这次改判可达（第 6 轮评审 P1）。

    改判原语的 WHERE 是 CAS（带旧类）。行不在、或已不在可改判的类上时 UPDATE 命中
    0 行——数据库**当然不会**报约束错，只看「没抛异常」就把它判成「跑通」，那证明的
    只是「这句 SQL 合法」，不是「这次改判真能达成」。放过去就等于 executor 先写决议、
    再撞真跑的 CAS 拒绝，又回到「决议已写、改判未达」的老路（重跑还会被去重闸判成
    已有决议）。这里拿 no_value / effective_negative 行去撞臂一的干跑：0 行必须 loud fail。
    """
    from afm.identity import observation_id

    s = store_with_plan
    s.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-dry2")
    submit(s, "ATT-1")
    s.complete_with_observation(
        "ATT-1",
        observation_id(b"dry-2"),
        "obs/dry2.md",
        wq_alpha_id="ALPHAdry2",
        simulation_id="SIMdry2",
    )
    s.record_outcome(
        {
            **OUTCOME,
            "outcome_id": "OUT-dry2",
            "attempt_id": "ATT-1",
            "outcome_class": row_class,
            "operational_evidence": "none",
        }
    )
    before = s.conn.execute(
        "SELECT * FROM outcomes WHERE attempt_id='ATT-1'"
    ).fetchone()[:]
    with pytest.raises(ValueError, match="没有命中"):
        if arm == "pending":
            s.assert_reclassify_to_pending_reachable(
                "ATT-1",
                updates={
                    "decision_effect": "await_platform_confirmation",
                    "check_status": "passed",
                    "correlation_status": "passed",
                    "checks": "{}",
                    "metrics": None,
                },
            )
        else:
            s.assert_reclassify_to_effective_negative_reachable("ATT-1")
    assert (
        s.conn.execute("SELECT * FROM outcomes WHERE attempt_id='ATT-1'").fetchone()[:]
        == before
    ), "拒了也要回滚干净（finally 同样覆盖异常路径）"
    assert not s.conn.in_transaction


def test_terminal_trigger_pins_all_evidence_columns_null_safe(store_with_plan):
    """臂只放行目标类与决策效果，其余列（含可空的 metrics/checks）一律钉死。

    两个要点各钉一条：
    ① 钉子必须用 `IS` 而不是 `=`——SQLite 里 NULL = NULL 得 NULL，触发器 WHEN
       要 TRUE 才 ABORT，两侧同为 NULL 的列用 `=` 会**静默放行**（fail-open）。
       这里把 NULL 的 checks 改成非 NULL 值：`=` 版本会放行，`IS` 版本必拒。
    ② 臂一不是只钉 counts/分母：evidence_origin、classified_at 这类证据与台账
       元列同样不可改（第 2 轮评审点的正是「只钉了被点名的那几个字段」）。
    """
    s = store_with_plan
    for i in (1, 2):
        s.create_attempt(f"ATT-{i}", "PLAN-v1-bbbb", f"idem-p{i}")
        submit(s, f"ATT-{i}")
        s.complete_with_observation(
            f"ATT-{i}",
            observation_id(f"pin-{i}".encode()),
            f"obs/p{i}.md",
            wq_alpha_id=f"ALPHAp{i}",
            simulation_id=f"SIMp{i}",
        )
        s.record_outcome(
            dict(
                OUTCOME,
                outcome_id=f"OUT-p{i}",
                attempt_id=f"ATT-{i}",
                outcome_class="no_value",
                operational_evidence="none",
            )
        )

    def upd(aid, sets):
        s.conn.execute(f"UPDATE outcomes SET {sets} WHERE attempt_id = '{aid}'")

    # 前置确认：夹具行的 checks 确为 NULL（① 的前提，否则这条测试没有牙齿）
    assert (
        s.conn.execute(
            "SELECT checks FROM outcomes WHERE attempt_id='ATT-1'"
        ).fetchone()["checks"]
        is None
    )

    # ① 可空列 NULL→值：钉子必须是 NULL 安全相等
    with pytest.raises(sqlite3.IntegrityError, match="人决议|不可变"):
        upd(
            "ATT-1",
            "outcome_class='effective_negative', decision_effect='block_resubmission',"
            " checks='{}'",
        )
    with pytest.raises(sqlite3.IntegrityError, match="人决议|不可变"):
        upd(
            "ATT-1",
            "outcome_class='effective_negative', decision_effect='block_resubmission',"
            " classifier_version='clf-v2'",
        )
    # 合法路径仍在（NULL→NULL 未被误拦）
    upd(
        "ATT-1",
        "outcome_class='effective_negative', decision_effect='block_resubmission'",
    )

    # ② 臂一：改 evidence_origin / classified_at 同样拒
    with pytest.raises(sqlite3.IntegrityError, match="人决议|不可变"):
        upd(
            "ATT-2",
            "outcome_class='pending', decision_effect='await_platform_confirmation',"
            " check_status='passed', correlation_status='passed',"
            " research_denominator='included', operational_evidence='none',"
            " evidence_origin='local_executor'",
        )
    with pytest.raises(sqlite3.IntegrityError, match="人决议|不可变"):
        upd(
            "ATT-2",
            "outcome_class='pending', decision_effect='await_platform_confirmation',"
            " check_status='passed', correlation_status='passed',"
            " research_denominator='included', operational_evidence='none',"
            " classified_at='2020-01-01T00:00:00Z'",
        )


# v18 时代的臂文本（历史快照，照 cfd4007）：正列举「必须相等的字段」。
# 留一份原始文本在测试里，才能证明 v18→v19 迁移换掉的是真东西——
# 用 v19 的文本去「验旧行为」是自证，验不出任何东西。
_V18_TRIGGER = """
CREATE TRIGGER trg_terminal_outcomes_immutable
BEFORE UPDATE ON outcomes
WHEN OLD.outcome_class IN ('effective_negative','no_value','operational_error')
  AND NOT (OLD.outcome_class = 'operational_error' AND NEW.outcome_class = 'pending'
           AND NEW.attempt_id = OLD.attempt_id
           AND NEW.counts_as_success = OLD.counts_as_success
           AND NEW.research_denominator = 'included')
  AND NOT (OLD.outcome_class = 'no_value' AND NEW.outcome_class = 'effective_negative'
           AND NEW.attempt_id = OLD.attempt_id
           AND NEW.counts_as_success = OLD.counts_as_success
           AND NEW.research_denominator = OLD.research_denominator
           AND NEW.decision_effect = 'block_resubmission')
BEGIN
  SELECT RAISE(ABORT, '研究终态不可变');
END;
"""


def test_migration_18_19_closes_v18_pin_gap(tmp_path):
    """v18→v19 端到端：旧臂只钉被点名的字段 ⇒ 偷改 checks 能过；迁移后同一手
    必拒。本测试的价值在「先证明旧写法真有洞」——否则断言只是复述新文本。"""
    db = tmp_path / "ledger.db"
    s = Store(db)
    s.init_schema()
    for i in (1, 2):
        s.register_candidate(f"CAND-{i}", "replay", f"c/{i}.yaml", f"h{i}", None)
        s.register_grant(dict(GRANT, grant_id=f"GRANT-{i}", file_sha256=f"beef{i}"))
        s.create_plan(
            dict(
                PLAN,
                plan_id=f"PLAN-{i}",
                grant_id=f"GRANT-{i}",
                candidate_id=f"CAND-{i}",
            )
        )
        s.create_attempt(f"ATT-{i}", f"PLAN-{i}", f"idem-m{i}")
        submit(s, f"ATT-{i}")
        s.complete_with_observation(
            f"ATT-{i}",
            observation_id(f"mig19-{i}".encode()),
            f"obs/m{i}.md",
            wq_alpha_id=f"ALPHAm{i}",
            simulation_id=f"SIMm{i}",
        )
        s.record_outcome(
            dict(
                OUTCOME,
                outcome_id=f"OUT-m{i}",
                attempt_id=f"ATT-{i}",
                operational_evidence="none",
            )
        )
    # 降级到 v18 现场：换成旧臂文本 + 版本章 18
    s.conn.execute("DROP TRIGGER trg_terminal_outcomes_immutable")
    s.conn.executescript(_V18_TRIGGER)
    s.conn.execute("PRAGMA user_version = 18")

    # v18 行为直验：偷改 checks 与台账元列都被放行（臂的正列举漏掉了它们）
    s.conn.execute(
        "UPDATE outcomes SET outcome_class='effective_negative',"
        " decision_effect='block_resubmission', checks='{\"tampered\":1}'"
        " WHERE attempt_id='ATT-1'"
    )
    assert (
        s.conn.execute(
            "SELECT checks FROM outcomes WHERE attempt_id='ATT-1'"
        ).fetchone()["checks"]
        == '{"tampered":1}'
    )

    # 迁移 → v19：同一手被拒
    s.close()
    s = Store(db)
    s.init_schema()
    assert s.conn.execute("PRAGMA user_version").fetchone()[0] == Store._USER_VERSION
    assert (
        "NEW.checks IS OLD.checks"
        in s.conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='trg_terminal_outcomes_immutable'"
        ).fetchone()[0]
    )
    with pytest.raises(sqlite3.IntegrityError, match="人决议|不可变"):
        s.conn.execute(
            "UPDATE outcomes SET outcome_class='effective_negative',"
            " decision_effect='block_resubmission', checks='{\"tampered\":1}'"
            " WHERE attempt_id='ATT-2'"
        )
    s.close()


def test_reclassify_trigger_arbitration(store_with_plan):
    """v16 改判触发器仲裁：仅 operational_error→pending 放行；no_value 起手拒、
    op→no_value（洗类缩分母）拒、op→pending 但偷改 attempt_id/counts/分母拒。"""
    from afm.identity import observation_id

    s = store_with_plan
    for i in (1, 2):
        s.create_attempt(f"ATT-{i}", "PLAN-v1-bbbb", f"idem-{i}")
        submit(s, f"ATT-{i}")
        s.complete_with_observation(
            f"ATT-{i}",
            observation_id(f"recl-{i}".encode()),
            f"obs/x{i}.md",
            wq_alpha_id=f"ALPHAr{i}",
            simulation_id=f"SIMr{i}",
        )
        s.record_outcome(
            dict(
                OUTCOME,
                outcome_id=f"OUT-r{i}",
                attempt_id=f"ATT-{i}",
                outcome_class="operational_error",
                research_denominator="excluded",
                operational_evidence="check_fetch_failed:ResponseContractError",
            )
        )

    def upd(aid, sets):
        s.conn.execute(f"UPDATE outcomes SET {sets} WHERE attempt_id = '{aid}'")

    # 合法：op→pending（分母→included、三门 passed、运行证据归还 none）
    upd(
        "ATT-1",
        "outcome_class='pending', check_status='passed', correlation_status='passed',"
        " research_denominator='included', operational_evidence='none',"
        " decision_effect='await_platform_confirmation'",
    )
    # ATT-2 保持 op：四个非法分支逐一（失败不落库，可连续测）
    with pytest.raises(sqlite3.IntegrityError, match="人决议|不可变"):
        upd("ATT-2", "outcome_class='no_value'")
    with pytest.raises(sqlite3.IntegrityError, match="人决议|不可变"):
        upd("ATT-2", "attempt_id='ATT-1', outcome_class='pending'")
    with pytest.raises(sqlite3.IntegrityError, match="人决议|不可变"):
        upd("ATT-2", "counts_as_success=1, outcome_class='pending'")
    with pytest.raises(sqlite3.IntegrityError, match="人决议|不可变"):
        upd("ATT-2", "outcome_class='pending', research_denominator='excluded'")


def test_reclassify_negative_trigger_arbitration(store_with_plan):
    """v18 改判触发器第二出口：仅 no_value→effective_negative 放行（且计数/
    分母/attempt 不动）；no_value→pending（洗回活口）拒、→recognized 拒、
    effective_negative→no_value（反向洗类）拒。"""
    from afm.identity import observation_id

    s = store_with_plan
    for i in (1, 2):
        s.create_attempt(f"ATT-{i}", "PLAN-v1-bbbb", f"idem-{i}")
        submit(s, f"ATT-{i}")
        s.complete_with_observation(
            f"ATT-{i}",
            observation_id(f"recl-n{i}".encode()),
            f"obs/n{i}.md",
            wq_alpha_id=f"ALPHAn{i}",
            simulation_id=f"SIMn{i}",
        )
        s.record_outcome(
            dict(
                OUTCOME,
                outcome_id=f"OUT-n{i}",
                attempt_id=f"ATT-{i}",
                outcome_class="no_value",
                research_denominator="included",
                operational_evidence="none",
            )
        )

    def upd(aid, sets):
        s.conn.execute(f"UPDATE outcomes SET {sets} WHERE attempt_id = '{aid}'")

    # 合法：no_value→effective_negative（专用原语钉 decision_effect）
    upd(
        "ATT-1",
        "outcome_class='effective_negative', decision_effect='block_resubmission'",
    )
    row = s.conn.execute(
        "SELECT outcome_class, decision_effect FROM outcomes WHERE attempt_id='ATT-1'"
    ).fetchone()
    assert row["outcome_class"] == "effective_negative"
    assert row["decision_effect"] == "block_resubmission"
    # 反向洗类：effective_negative（已是终态）→ no_value 拒
    with pytest.raises(sqlite3.IntegrityError, match="人决议|不可变"):
        upd("ATT-1", "outcome_class='no_value', decision_effect='none'")
    # 非法三分支（ATT-2 保持 no_value；失败不落库，可连续测）
    with pytest.raises(sqlite3.IntegrityError, match="人决议|不可变"):
        upd(
            "ATT-2",
            "outcome_class='pending', check_status='passed',"
            " correlation_status='passed', decision_effect='await_platform_confirmation'",
        )
    with pytest.raises(sqlite3.IntegrityError, match="人决议|不可变"):
        upd("ATT-2", "outcome_class='recognized_factor'")
    with pytest.raises(sqlite3.IntegrityError, match="人决议|不可变"):
        upd(
            "ATT-2",
            "counts_as_success=1, outcome_class='effective_negative',"
            " decision_effect='block_resubmission'",
        )
    with pytest.raises(sqlite3.IntegrityError, match="人决议|不可变"):
        upd(
            "ATT-2",
            "outcome_class='effective_negative',"
            " research_denominator='excluded', decision_effect='block_resubmission'",
        )
    # 臂二钉决策效果（codex 评审 P1）：改类不携 block_resubmission 拒
    with pytest.raises(sqlite3.IntegrityError, match="人决议|不可变"):
        upd("ATT-2", "outcome_class='effective_negative', decision_effect='none'")


# ---- issue #14 日预算闸：grants.kind 列 ----


def test_grant_kind_defaults_one_shot(store):
    """存量登记路径（不带 kind 键）默认 one_shot——既有语义零变化。"""
    store.register_grant(dict(GRANT))
    assert store.get_grant("GRANT-v1-aaaa")["kind"] == "one_shot"


def test_grant_kind_roundtrip_and_values(store):
    """kind 登记往返（daily 入库走 register_derived_daily 专口，另有测试）；
    越界值入口 loud fail（不等 DDL CHECK 抛裸错）。"""
    store.register_grant(
        dict(
            GRANT,
            grant_id="GRANT-v1-st",
            kind="standing",
            file_sha256="aa",
            not_after="2099-01-01T00:00:00Z",  # standing 强制复核期（Store 层同拦）
        )
    )
    assert store.get_grant("GRANT-v1-st")["kind"] == "standing"
    store.register_grant(dict(GRANT, file_sha256="cc"))  # 缺 kind 键 = 缺省
    assert store.get_grant("GRANT-v1-aaaa")["kind"] == "one_shot"
    with pytest.raises(ValueError, match="kind"):
        store.register_grant(dict(GRANT, grant_id="GRANT-v1-bad", kind="perpetual"))


def test_grant_kind_diff_rejected(store):
    """同 grant_id 改 kind 重登记 = 身份碰撞，幂等路径拒绝。"""
    store.register_grant(dict(GRANT, kind="standing", not_after="2099-01-01T00:00:00Z"))
    with pytest.raises(ValueError, match="身份碰撞"):
        store.register_grant(dict(GRANT, kind="one_shot"))


def test_grant_kind_check_rejects_raw_sql(store):
    """DDL CHECK 兜底：绕过 register_grant 入口校验的裸 SQL 写入同拦。"""
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute(
            "INSERT INTO grants (grant_id, scope_region, scope_universe, scope_delay,"
            " max_simulations, authorized_by, intent, file_sha256, registered_at, kind)"
            " VALUES ('GRANT-v1-raw','USA','TOP3000',1,1,'t','i','f',"
            " '2026-09-11T00:00:00Z','hedge')"
        )


def test_create_plan_rejects_standing_grant(store):
    """制度不变量在 Store 层封死（issue #14）：直连 Store（executor/自主循环
    不走 CLI）也不许把 standing 当一次性额度挂 plan。锚全句——CLI/Store 两道
    闸共享文案常量，后缀漂移此处报警。"""
    store.register_grant(
        dict(
            GRANT,
            grant_id="GRANT-v1-st",
            kind="standing",
            file_sha256="aa",
            not_after="2099-01-01T00:00:00Z",
        )
    )
    with pytest.raises(
        ValueError, match="常设授权不可直接挂 plan.*grant-daily 派生当日行"
    ):
        store.create_plan(dict(PLAN, grant_id="GRANT-v1-st"))


def test_register_grant_rejects_standing_without_not_after(store):
    """30 天复核期 Store 层第二道闸：直连 register_grant 落无截止 standing 同拒
    （与 load_grant 同款不变量——防直连调用方绕开 YAML 层开无限派生口子）。"""
    with pytest.raises(ValueError, match="常设授权必须写 not_after"):
        store.register_grant(
            dict(GRANT, grant_id="GRANT-v1-st", kind="standing", file_sha256="aa")
        )


def test_register_grant_rejects_daily(store):
    """daily 唯一入库口 = register_derived_daily：直连伪造日额度（自定义
    额度/时窗）在 register_grant 入口封死。"""
    with pytest.raises(ValueError, match="不许直接登记"):
        store.register_grant(
            dict(
                GRANT,
                grant_id="GRANT-v1-fake",
                kind="daily",
                not_before="2026-09-11T00:00:00Z",
                not_after="2026-09-11T23:59:59Z",
            )
        )


def test_register_derived_daily_inheritance_checks(store):
    """派生专用入口复核继承一致性：额度/授权人不符、窗越父复核期同拒。"""
    from afm import grants as grants_mod

    store.register_grant(
        dict(
            GRANT,
            grant_id="GRANT-v1-st",
            kind="standing",
            max_simulations=10,
            file_sha256="aa",
            not_after="2099-01-01T00:00:00Z",
        )
    )
    standing = store.get_grant("GRANT-v1-st")
    doc = grants_mod.derive_daily_doc(standing)
    row = grants_mod.grant_row_from_doc(dict(doc))

    # 真派生载荷可入库
    assert store.register_derived_daily(dict(row), "GRANT-v1-st") is True
    # 伪造：改额度 → 拒
    bad = dict(row, grant_id="GRANT-v1-x1", file_sha256="x1", max_simulations=99)
    with pytest.raises(ValueError, match="与父授权不符"):
        store.register_derived_daily(bad, "GRANT-v1-st")
    # 伪造：窗越父复核期 → 拒
    bad = dict(
        row,
        grant_id="GRANT-v1-x2",
        file_sha256="x2",
        not_after="2099-12-31T23:59:59Z",
    )
    with pytest.raises(ValueError, match="越父授权复核期"):
        store.register_derived_daily(bad, "GRANT-v1-st")
    # 父授权不存在/非 standing → 拒
    with pytest.raises(ValueError, match="不为 standing"):
        store.register_derived_daily(dict(row), "GRANT-v1-nope")


def test_create_plan_rejects_unregistered_grant(store):
    """plan 挂未登记授权 loud fail（不再静默落行）。"""
    with pytest.raises(ValueError, match="授权未登记"):
        store.create_plan(dict(PLAN, grant_id="GRANT-v1-missing"))


def test_migration_16_17_adds_kind_preserving_rows(tmp_path):
    """v16 存量库升级：ALTER ADD COLUMN 后数据保留、存量行落 one_shot。"""
    db = tmp_path / "ledger.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE grants (
          grant_id TEXT PRIMARY KEY NOT NULL,
          scope_region TEXT NOT NULL CHECK(scope_region='USA'),
          scope_universe TEXT NOT NULL CHECK(scope_universe='TOP3000'),
          scope_delay INTEGER NOT NULL CHECK(scope_delay=1),
          max_simulations INTEGER NOT NULL
            CHECK(typeof(max_simulations)='integer' AND max_simulations>0),
          not_before TEXT CHECK(not_before IS NULL
            OR not_before GLOB '????-??-??T??:??:??Z'),
          not_after TEXT CHECK(not_after IS NULL
            OR not_after GLOB '????-??-??T??:??:??Z'),
          authorized_by TEXT NOT NULL,
          intent TEXT NOT NULL,
          file_sha256 TEXT NOT NULL UNIQUE,
          registered_at TEXT NOT NULL
        );
        INSERT INTO grants VALUES (
          'GRANT-v1-old','USA','TOP3000',1,3,NULL,NULL,'tester','旧授权',
          'cafe','2026-09-01T00:00:00Z');
        -- v17→v18 迁移建 outcomes 触发器（ON 子句要求表在；触发器体
        -- 校验延迟到触发时）——最小存量库补表桩即可走完整迁移链
        CREATE TABLE outcomes (dummy TEXT);
        PRAGMA user_version = 16;
        """
    )
    conn.commit()
    conn.close()
    s = Store(db)
    s.init_schema()
    row = s.get_grant("GRANT-v1-old")
    assert row["kind"] == "one_shot"  # 存量行默认形态，既有语义零变化
    assert s.conn.execute("PRAGMA user_version").fetchone()[0] == Store._USER_VERSION
    s.close()


def test_migration_17_18_restores_trigger_with_v18_behavior(tmp_path):
    """v17→v18 端到端：真 schema 库降级到 17（drop 新触发器）→ 重开 Store
    走迁移 → 新出口实际放行、旧洗类路径仍拒。补 test_migration_16_17 的
    桩夹具只验「迁移不报错」的缺口（boundary 评审 P2-3）。"""
    db = tmp_path / "ledger.db"
    s = Store(db)
    s.init_schema()
    s.close()
    conn = sqlite3.connect(db)
    conn.execute("DROP TRIGGER trg_terminal_outcomes_immutable")
    conn.execute("PRAGMA user_version = 17")
    conn.commit()
    conn.close()

    s = Store(db)
    s.init_schema()
    assert s.conn.execute("PRAGMA user_version").fetchone()[0] == Store._USER_VERSION
    trig = s.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger'"
        " AND name='trg_terminal_outcomes_immutable'"
    ).fetchone()
    assert trig is not None  # 迁移重建触发器

    def upd(sets):
        s.conn.execute(f"UPDATE outcomes SET {sets} WHERE attempt_id='ATT-m'")

    # 造一行真 no_value outcome（走既有夹具单源）
    s.register_candidate("CAND-m", "replay", "c/m.yaml", "h", None)
    s.register_grant(dict(GRANT, grant_id="GRANT-m", file_sha256="beef"))
    s.create_plan(
        dict(PLAN, plan_id="PLAN-m", grant_id="GRANT-m", candidate_id="CAND-m")
    )
    s.create_attempt("ATT-m", "PLAN-m", "idem-m")
    submit(s, "ATT-m")
    s.complete_with_observation(
        "ATT-m",
        observation_id(b"mig"),
        "obs/m.md",
        wq_alpha_id="ALPHAmig",
        simulation_id="SIMmig",
    )
    s.record_outcome(
        dict(
            OUTCOME, outcome_id="OUT-m", attempt_id="ATT-m", operational_evidence="none"
        )
    )
    # v18 行为直验：no_value→effective_negative 放行（v17 触发器下本不可能），
    # effective_negative→no_value 反向洗类仍拒
    upd("outcome_class='effective_negative', decision_effect='block_resubmission'")
    row = s.conn.execute(
        "SELECT outcome_class FROM outcomes WHERE attempt_id='ATT-m'"
    ).fetchone()
    assert row["outcome_class"] == "effective_negative"
    with pytest.raises(sqlite3.IntegrityError, match="人决议|不可变"):
        upd("outcome_class='no_value', decision_effect='none'")
    s.close()
