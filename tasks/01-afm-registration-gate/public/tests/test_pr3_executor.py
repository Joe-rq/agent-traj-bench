"""PR3 执行器测试：run / resume / resolve / 分类 / confirm，全程本地 stub。

规格验收（docs/plan/001「验收」节）逐条对应：
① 中断恢复不重复提交（POST 计数=1）
② 每 attempt 恰好一个分类结果
③ 超授权预算自动停
④ pending 清单（指标+Check+WQ 链接）
⑤ confirm 按 Alpha ID 去重
⑥ 无 Submit 代码路径（grep 护栏）
"""

import contextlib
import errno
import hashlib
import json
import os
import pathlib
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from conftest import run_cli

from afm import candidates, executor, paths, render, safeio
from afm.identity import canonical_json, observation_id
from afm.models import AttemptStatus, SimulationStatus, simulation_id_of
from afm.storage import Store
from afm.wq_client import _SESSION_COOKIE, Credentials, WQClient

CREDS = Credentials(email="test@example.com", password="pw")
STUB_BASE = "http://127.0.0.1:9999"

SETTINGS = {
    "region": "USA",
    "universe": "TOP3000",
    "delay": 1,
    "decay": 4,
    "language": "FASTEXPR",
    "neutralization": "SUBINDUSTRY",
    "truncation": 0.08,
}
ALL_PASS_CHECKS = [
    {"name": "PARENTHETICAL", "result": "PASS", "limit": 1, "value": 1},
    {"name": "SELF_CORRELATION", "result": "PASS", "limit": 0.7, "value": 0.3},
    {"name": "LOW_SHARPE", "result": "PASS", "limit": 1.25, "value": 1.72},
]
GOOD_METRICS = {
    "sharpe": 1.72,
    "fitness": 1.08,
    "turnover": 0.24,
    "returns": 0.13,
    "drawdown": 0.096,
    "margin": 0.0025,
}


class Stub:
    """本地 WQ stub：状态可编程（poll 阶段数、check 结论、指标、拒收开关）。"""

    def __init__(self):
        self.posts = 0
        self.polls = 0
        self.poll_running_first = 0  # 前 N 次 GET 返回 RUNNING（模拟慢模拟/杀进程窗口）
        self.alpha = "ALPHA-test-0001"
        self.checks = list(ALL_PASS_CHECKS)
        self.metrics = dict(GOOD_METRICS)
        self.post_status = 201  # 改成 400/429 模拟平台拒收
        self.sim_status = "COMPLETE"
        self.check_calls = 0
        self.requests = 0  # 总请求数（含认证）：断言「没问平台」要的是它
        self.check_not_ready_first = (
            0  # 前 N 次 check GET 返回未就绪（200 缺 is.checks）
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        # 总计数在**所有**分支之前：check_calls 只数 `/alphas/*/check`，
        # 回归到认证或 metrics 接口时它仍是 0——「没问平台」的断言要的是总请求数
        self.requests += 1
        path = request.url.path
        if path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": f"{_SESSION_COOKIE}=s"})
        if path == "/simulations" and request.method == "POST":
            self.posts += 1
            if self.post_status != 201:
                return httpx.Response(self.post_status)
            return httpx.Response(
                201,
                headers={"Location": f"{STUB_BASE}/simulations/sim-{self.posts}"},
            )
        m = re.fullmatch(r"/simulations/([A-Za-z0-9_-]+)", path)
        if m and request.method == "GET":
            self.polls += 1
            if self.polls <= self.poll_running_first:
                return httpx.Response(200, json={"status": "RUNNING"})
            if self.sim_status == "ERROR":
                return httpx.Response(
                    200, json={"status": "ERROR", "error_code": "INVALID_EXPRESSION"}
                )
            # id 回显 simulation id（真实平台 poll 响应带 id——重放观测内容
            # 因此不同，内容寻址文件名不同，见 issue #8 收口注释）
            return httpx.Response(
                200,
                json={"status": "COMPLETE", "alpha": self.alpha, "id": m.group(1)},
            )
        m = re.fullmatch(r"/alphas/([^/]+)/check", path)
        if m and request.method == "GET":
            self.check_calls += 1
            if self.check_calls <= self.check_not_ready_first:
                # 平台异步计算中的未就绪形态（首航 2026-09-09 真实击中）：
                # 200 缺 is.checks + Retry-After 让等待方即回
                return httpx.Response(200, json={}, headers={"Retry-After": "0.05"})
            return httpx.Response(200, json={"is": {"checks": self.checks}})
        m = re.fullmatch(r"/alphas/([^/]+)", path)
        if m and request.method == "GET":
            return httpx.Response(200, json={"is": self.metrics})
        return httpx.Response(404)

    def client(self) -> WQClient:
        c = WQClient(CREDS, base_url=STUB_BASE)
        c._client = httpx.Client(
            base_url=STUB_BASE,
            transport=httpx.MockTransport(self.handler),
            follow_redirects=False,
        )
        return c


@pytest.fixture
def run_dir(tmp_path, monkeypatch):
    monkeypatch.setenv(paths.ENV_RUN_DIR, str(tmp_path / "run"))
    paths.ensure_dirs()
    with Store(paths.ledger_path(), official_only=False) as store:
        store.init_schema()
    return tmp_path / "run"


def setup_ledger(
    run_dir: pathlib.Path,
    *,
    source: str = "replay",
    max_simulations: int = 1,
    gates: dict | None = None,
    kind: str = "one_shot",
) -> tuple[str, str]:
    """候选 + 授权 + plan 三件套（直连 storage，绕开 CLI 输入面）。
    kind="daily" 时先落父 standing 再走真派生链（register_derived_daily），
    返回的 gid 为派生行 ID。"""
    doc = candidates.build_candidate(
        expression="rank(test_metric / cap)",
        sim_settings=dict(SETTINGS),
        source=source,
        origin_ref="wq_lab.sqlite#simulation_results/t1"
        if source == "replay"
        else None,
    )
    path = candidates.save_candidate(run_dir, doc)
    gid = "GRANT-v1-" + "a" * 64
    pid = "PLAN-v1-" + "b" * 64
    with Store(paths.ledger_path(), official_only=False) as store:
        store.register_candidate(
            doc["candidate_id"],
            source,
            str(path),
            hashlib.sha256(path.read_bytes()).hexdigest(),
            doc["origin_ref"],
        )
        if kind == "daily":
            # daily 唯一入库口 = register_derived_daily：先落父 standing，
            # 再走真派生链（当日窗由 derive_daily_doc 生成并夹父复核期）。
            # 被测点是日额度文案分支，非时窗本身。
            from afm import grants as grants_mod

            standing_gid = "GRANT-v1-" + "c" * 64
            store.register_grant(
                {
                    "grant_id": standing_gid,
                    "scope_region": "USA",
                    "scope_universe": "TOP3000",
                    "scope_delay": 1,
                    "max_simulations": max_simulations,
                    "not_before": None,
                    "not_after": "2099-01-01T00:00:00Z",
                    "authorized_by": "维护者",
                    "intent": "测试常设授权",
                    "file_sha256": "e" * 64,
                    "kind": "standing",
                }
            )
            daily_doc = grants_mod.derive_daily_doc(store.get_grant(standing_gid))
            store.register_derived_daily(
                grants_mod.grant_row_from_doc(daily_doc), standing_gid
            )
            gid = daily_doc["grant_id"]
        else:
            store.register_grant(
                {
                    "grant_id": gid,
                    "scope_region": "USA",
                    "scope_universe": "TOP3000",
                    "scope_delay": 1,
                    "max_simulations": max_simulations,
                    "not_before": None,
                    "not_after": None,
                    "authorized_by": "维护者",
                    "intent": "测试授权",
                    "file_sha256": "f" * 64,
                    "kind": "one_shot",
                }
            )
        store.create_plan(
            {
                "plan_id": pid,
                "grant_id": gid,
                "candidate_id": doc["candidate_id"],
                "sim_settings": json.dumps(
                    __import__(
                        "afm.identity", fromlist=["normalize_settings"]
                    ).normalize_settings(dict(SETTINGS)),
                    sort_keys=True,
                ),
                "gates": json.dumps(
                    gates if gates is not None else {"min_sharpe": 1.0}, sort_keys=True
                ),
            }
        )
    return pid, gid


def _patch_wq_client(monkeypatch, factory):
    """四打（#114 拆包后 + #135 下半场）：`_make_wq_client` 有四个消费绑定——
    cmd_run 直调、`_shared._client_or_none` 内部调、cmd_design 的
    `design fields --refresh` 直调、cmd_pool 的核对直调，分属四模块须各打一处，
    缺一即静默漏网（boundary 审查 B-2；#135 的 cmd_pool 就是这条警告的实例：
    它 import 时把名字绑进自己模块，只打 _shared 对它无效）。
    `cli.cmd_run`/`cli.cmd_plan`/`cli.cmd_triage` 属性被门面 re-export 的同名
    函数遮蔽（`import afm.cli.x as m` 会绑到函数、patch 静默失效），模块对象
    只能经 sys.modules 取（boundary 审查 B-1）。
    """
    for mod in (
        "afm.cli.cmd_run",
        "afm.cli._shared",
        "afm.cli.cmd_design",
        "afm.cli.cmd_pool",
    ):
        monkeypatch.setattr(sys.modules[mod], "_make_wq_client", factory)


def fresh_store() -> Store:
    return Store(paths.ledger_path(), official_only=False)


# ---- ① 完整流程 + POST 恰好一次 ----


def test_run_full_path_to_pending(run_dir):
    pid, gid = setup_ledger(run_dir)
    stub = Stub()
    with fresh_store() as store, stub.client() as client:
        summary = executor.run_plan(store, client, pid)
    assert summary["outcome"] == "pending"
    assert stub.posts == 1  # POST 恰好一次
    assert stub.polls >= 1

    with fresh_store() as store:
        row = store.conn.execute(
            "SELECT a.status, a.wq_alpha_id, o.outcome_class, o.decision_effect"
            " FROM attempts a JOIN outcomes o ON o.attempt_id = a.attempt_id"
        ).fetchone()
        assert row["status"] == "completed"
        assert row["wq_alpha_id"] == "ALPHA-test-0001"
        assert row["outcome_class"] == "pending"
        assert row["decision_effect"] == "await_platform_confirmation"
        assert store.grant_consumed(gid) == 1  # 预算消耗恰好 1
    # 观测文件落盘且内容寻址
    obs_files = list((run_dir / "observations").glob("*.json"))
    assert len(obs_files) == 1
    raw = obs_files[0].read_bytes().rstrip(b"\n")
    assert hashlib.sha256(raw).hexdigest() == obs_files[0].stem


def test_run_tolerates_check_not_yet_ready(run_dir):
    """首航 2026-09-09 真实击中：COMPLETE 后 check 异步未就绪——run 内按
    Retry-After 等待重试，不落 operational_error。"""
    pid, _ = setup_ledger(run_dir)
    stub = Stub()
    stub.check_not_ready_first = 2  # 前两次未就绪（Retry-After 0.05 即回）
    with fresh_store() as store, stub.client() as client:
        summary = executor.run_plan(store, client, pid)
    assert summary["outcome"] == "pending"
    assert stub.check_calls == 3  # 两次未就绪 + 一次就绪


def test_run_post_body_shape(run_dir):
    """POST body = type/settings/regular 三键（参考原同形态），settings 用 plan 快照。"""
    pid, _ = setup_ledger(run_dir)
    bodies = []

    class CaptureStub(Stub):
        def handler(self, request):
            if request.url.path == "/simulations" and request.method == "POST":
                bodies.append(json.loads(request.content))
            return super().handler(request)

    stub = CaptureStub()
    with fresh_store() as store, stub.client() as client:
        executor.run_plan(store, client, pid)
    assert bodies == [
        {
            "type": "REGULAR",
            "settings": json.loads(json.dumps(bodies[0]["settings"])),
            "regular": "rank(test_metric / cap)",
        }
    ]
    assert bodies[0]["settings"]["region"] == "USA"


# ---- ① 杀进程于 submitted：resume 不重发 ----


def test_kill_during_poll_resume_no_repost(run_dir):
    pid, _ = setup_ledger(run_dir)
    stub = Stub()
    stub.poll_running_first = 2  # 前两次 GET 都 RUNNING——轮询窗口内「死机」

    with fresh_store() as store, stub.client() as client:
        # 模拟进程死在轮询中：poll 一直 RUNNING，超过 deadline 抛 WQError
        client.poll_simulation = lambda loc, **kw: (
            (httpx.Response(200, json={"status": "RUNNING"}) and None)
            or _raise_timeout()
        )
        with pytest.raises(Exception, match="轮询时限"):
            executor.run_plan(store, client, pid)

    with fresh_store() as store:
        statuses = {
            r["status"]: r["attempt_id"]
            for r in store.conn.execute("SELECT status, attempt_id FROM attempts")
        }
    assert "submitted" in statuses  # 死在 submitted（有 Location，无重复 POST）

    # 恢复：新进程新 store，resume 续查同一 Location 直到 COMPLETE
    stub.poll_running_first = 0
    stub.polls = 0
    with fresh_store() as store, stub.client() as client:
        results = executor.resume(store, client)
    assert any(r.get("outcome") == "pending" for r in results)
    assert stub.posts == 1  # 完成标准①：全程 POST 计数=1


def _raise_timeout():
    from afm.wq_client import WQError

    raise WQError("轮询时限（0.01s）——保持 submitted，resume 续查")


def test_resume_submitting_residue_goes_ambiguous(run_dir):
    """submitting 残留只许 →ambiguous（人决议），绝不重新 POST。"""
    pid, _ = setup_ledger(run_dir)
    with fresh_store() as store:
        aid = executor.attempt_identity(pid, 1)
        store.create_attempt(aid, pid, executor.idempotency_key(pid, 1))
        store.start_submission(aid)  # 死在 POST 前：状态停在 submitting

    stub = Stub()
    with fresh_store() as store, stub.client() as client:
        results = executor.resume(store, client)
    assert any("ambiguous" in str(r) for r in results)
    with fresh_store() as store:
        assert store.get_attempt(aid)["status"] == "ambiguous"
    assert stub.posts == 0  # resume 从不 POST


# ---- ambiguous 两条决议 ----


def _to_ambiguous(run_dir, pid) -> str:
    with fresh_store() as store:
        aid = executor.attempt_identity(pid, 1)
        store.create_attempt(aid, pid, executor.idempotency_key(pid, 1))
        store.start_submission(aid)
        store.set_attempt_status(
            aid,
            AttemptStatus.AMBIGUOUS,
            expected=AttemptStatus.SUBMITTING,
            error="post_unconfirmed:test",
        )
    return aid


def test_resolve_simulation_id_continues(run_dir):
    pid, _ = setup_ledger(run_dir)
    aid = _to_ambiguous(run_dir, pid)
    stub = Stub()
    with fresh_store() as store, stub.client() as client:
        result = executor.resolve(store, client, aid, simulation_id="sim-human-1")
    assert result["outcome"] == "pending"
    assert stub.posts == 0  # 决议续跑只 GET
    with fresh_store() as store:
        row = store.get_attempt(aid)
        assert row["status"] == "completed"
        assert row["simulation_id"] == "sim-human-1"
        assert row["remote_location"] == f"{STUB_BASE}/simulations/sim-human-1"


def test_resolve_lost_closes_as_operational(run_dir):
    pid, _ = setup_ledger(run_dir)
    aid = _to_ambiguous(run_dir, pid)
    with fresh_store() as store, stub_client_for_lost() as client:
        result = executor.resolve(store, client, aid, lost=True)
    assert result["outcome"] == "operational_error"
    assert result["resolved"] == "lost"
    with fresh_store() as store:
        assert store.get_attempt(aid)["status"] == "failed"
        outcome = store.get_outcome(aid)
        assert outcome["research_denominator"] == "excluded"  # 不进分母
        assert outcome["evidence_origin"] == "local_executor"  # 本地状态推断
        assert outcome["operational_evidence"] == "ambiguous_resolved_lost"


def stub_client_for_lost() -> WQClient:
    """lost 决议不触网——client 不会被用到，给个构造合法的就行。"""
    stub = Stub()
    return stub.client()


# ---- ③ 超预算自动停 ----


def test_budget_exhausted_stops_new_attempt(run_dir):
    pid, gid = setup_ledger(run_dir, max_simulations=1)
    stub = Stub()
    with fresh_store() as store, stub.client() as client:
        summary = executor.run_plan(store, client, pid)  # 消耗 1/1
    assert summary["outcome"] == "pending"  # 首 attempt 真完成（不是只断言不消耗）

    # 同 plan --again：预算耗尽，新 attempt 拒收并原子关账（含 outcome，完成标准②）
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="预算耗尽"),
    ):
        executor.run_plan(store, client, pid, again=True)
    with fresh_store() as store:
        attempts = store.list_attempts(pid)
        assert len(attempts) == 2
        assert attempts[1]["status"] == "failed"  # 门没过即关账，不挂预算
        second = store.get_outcome(attempts[1]["attempt_id"])
        assert second["outcome_class"] == "operational_error"  # 无孤儿
        assert store.grant_consumed(gid) == 1  # 只有第一次真消耗


def test_daily_budget_exhausted_loud_stop(run_dir):
    """issue #14 日预算闸：daily 行超额 loud stop，文案区分日额度语义
    （超限停，等人工追加；不自动滚入次日额度——次日靠新派生行）。"""
    pid, gid = setup_ledger(run_dir, max_simulations=1, kind="daily")
    stub = Stub()
    with fresh_store() as store, stub.client() as client:
        executor.run_plan(store, client, pid)  # 消耗当日 1/1
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="日额度耗尽"),
    ):
        executor.run_plan(store, client, pid, again=True)
    with fresh_store() as store:
        assert store.grant_consumed(gid) == 1  # 超额那发未消耗


def test_plan_already_succeeded_requires_again(run_dir):
    pid, _ = setup_ledger(run_dir, max_simulations=2)
    stub = Stub()
    with fresh_store() as store, stub.client() as client:
        executor.run_plan(store, client, pid)
        with pytest.raises(ValueError, match="--again"):
            executor.run_plan(store, client, pid)


def test_inflight_blocks_new_attempt(run_dir):
    pid, _ = setup_ledger(run_dir)
    with fresh_store() as store:
        aid = executor.attempt_identity(pid, 1)
        store.create_attempt(aid, pid, executor.idempotency_key(pid, 1))
        store.start_submission(aid)
    with (
        fresh_store() as store,
        Stub().client() as client,
        pytest.raises(ValueError, match="在途"),
    ):
        executor.run_plan(store, client, pid)


# ---- 分类决策表三分支 ----


def test_classify_self_correlation_fail_effective_negative(run_dir):
    pid, _ = setup_ledger(run_dir)
    stub = Stub()
    stub.checks = [
        {"name": "PARENTHETICAL", "result": "PASS", "limit": 1, "value": 1},
        {"name": "SELF_CORRELATION", "result": "FAIL", "limit": 0.7, "value": 0.91},
    ]
    with fresh_store() as store, stub.client() as client:
        summary = executor.run_plan(store, client, pid)
    assert summary["outcome"] == "effective_negative"
    with fresh_store() as store:
        outcome = store.get_outcome(executor.attempt_identity(pid, 1))
        assert outcome["decision_effect"] == executor.EFFECTIVE_NEGATIVE_DECISION
        assert outcome["correlation_status"] == "failed"
        assert outcome["research_denominator"] == "included"


def test_classify_other_check_fail_no_value(run_dir):
    pid, _ = setup_ledger(run_dir)
    stub = Stub()
    stub.checks = [
        {"name": "LOW_SHARPE", "result": "FAIL", "limit": 1.25, "value": 0.8},
        {"name": "SELF_CORRELATION", "result": "PASS", "limit": 0.7, "value": 0.3},
    ]
    with fresh_store() as store, stub.client() as client:
        summary = executor.run_plan(store, client, pid)
    assert summary["outcome"] == "no_value"
    with fresh_store() as store:
        outcome = store.get_outcome(executor.attempt_identity(pid, 1))
        assert outcome["decision_effect"] == "none"
        assert outcome["research_denominator"] == "included"


def test_classify_audit_gate_fail_no_value(run_dir):
    """Check 全过但门槛不满足（audit FAILED）→ no_value（分母内）。"""
    pid, _ = setup_ledger(run_dir, gates={"min_sharpe": 3.5})  # 指标只有 1.72
    stub = Stub()
    with fresh_store() as store, stub.client() as client:
        summary = executor.run_plan(store, client, pid)
    assert summary["outcome"] == "no_value"
    with fresh_store() as store:
        outcome = store.get_outcome(executor.attempt_identity(pid, 1))
        # audit 列 = 轨迹完整性恒 passed；门槛不满足只体现在分类 no_value
        assert outcome["audit_status"] == "passed"
        assert outcome["check_status"] == "passed"


def test_classify_idempotent_completed_without_outcome(run_dir):
    """complete 之后分类之前死机：completed 无 outcome 由 resume 补，且只落一次。

    不用 DELETE 模拟（outcomes 是审计事实，触发器禁删——这正是要验的边界）：
    手工编排到 complete_with_observation 为止，分类留给 resume。
    """
    pid, _ = setup_ledger(run_dir)
    aid = executor.attempt_identity(pid, 1)
    stub = Stub()
    with fresh_store() as store:
        store.create_attempt(aid, pid, executor.idempotency_key(pid, 1))
        store.start_submission(aid)
        with stub.client() as client:
            location = client.start_simulation(
                {"type": "REGULAR", "settings": SETTINGS}
            )
        store.set_attempt_status(
            aid,
            AttemptStatus.SUBMITTED,
            expected=AttemptStatus.SUBMITTING,
            remote_location=location,
        )
        with stub.client() as client:
            data = client.poll_simulation(location)
            metrics = client.fetch_alpha(data["alpha"])
        obs_id, obs_path = executor._write_observation(
            run_dir, {"simulation": data, "alpha_metrics": metrics}
        )
        store.complete_with_observation(
            aid,
            obs_id,
            str(obs_path),
            simulation_id=simulation_id_of(location),
            wq_alpha_id=data["alpha"],
        )
        assert store.completed_without_outcome() == [aid]  # 悬而未分类

    stub.polls = 0
    with fresh_store() as store, stub.client() as client:
        results = executor.resume(store, client)
        assert any(r.get("outcome") == "pending" for r in results)
        # 再 resume：已分类的不进补分类清单（completed_without_outcome 为空），
        # 重复落账由 attempt_id UNIQUE 兜底拒（见下）
        results2 = executor.resume(store, client)
        assert not any("pending" in str(r) for r in results2)
        n = store.conn.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0]
        assert n == 1
        with pytest.raises(sqlite3.IntegrityError):
            store.conn.execute(
                "INSERT INTO outcomes (outcome_id, attempt_id, outcome_class,"
                " counts_as_success, research_denominator, evidence_origin,"
                " decision_effect, simulation_status, check_status,"
                " correlation_status, audit_status, classified_at,"
                " classifier_version)"
                " VALUES ('OUT-x', ?, 'pending', 0, 'included', 'wq_brain',"
                " 'await_platform_confirmation', 'completed', 'passed',"
                " 'passed', 'passed', '2026-09-08T00:00:00Z', 't')",
                (aid,),
            )  # 完成标准②：attempt_id UNIQUE 挡第二份分类


def test_gates_bad_shape_becomes_operational(run_dir):
    """门槛形态坏（绕过 plan 校验的旧账/契约漂移）：分类收口为 operational_error，
    不留 completed 无 outcome 的死循环行。"""
    pid, _ = setup_ledger(run_dir, gates={"min_excellence": 1.0})
    stub = Stub()
    with fresh_store() as store, stub.client() as client:
        summary = executor.run_plan(store, client, pid)
    assert summary["outcome"] == "operational_error"
    with fresh_store() as store:
        outcome = store.get_outcome(executor.attempt_identity(pid, 1))
        assert outcome["outcome_class"] == "operational_error"
        assert "门槛" in outcome["operational_evidence"]
        assert outcome["evidence_origin"] == "local_executor"


def test_gates_bad_shape_rejected_at_plan_creation(run_dir):
    """plan 入口前置校验：坏门槛在建 plan 时就拒（不烧预算）。"""
    from afm import executor as _ex

    assert _ex.validate_gates({"min_excellence": 1.0}) != []
    assert _ex.validate_gates({"min_sharpe": 1.0}) == []
    assert _ex.validate_gates({"min_sharpe": "1.0"}) != []
    assert _ex.validate_gates({}) != []


# ---- 运行故障：SimulationError / Check 拉取失败 / 平台拒收 ----


def test_simulation_error_terminal(run_dir):
    pid, _ = setup_ledger(run_dir)
    stub = Stub()
    stub.sim_status = "ERROR"
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="ERROR 终态"),
    ):
        executor.run_plan(store, client, pid)
    with fresh_store() as store:
        aid = executor.attempt_identity(pid, 1)
        assert store.get_attempt(aid)["status"] == "failed"
        outcome = store.get_outcome(aid)
        assert outcome["outcome_class"] == "operational_error"
        assert outcome["evidence_origin"] == "wq_brain"
        assert outcome["operational_evidence"] == "simulation_error:INVALID_EXPRESSION"
    assert list((run_dir / "incidents").glob("*.json"))  # payload 落 gitignored 证据


def test_check_fetch_fail_operational(run_dir):
    pid, _ = setup_ledger(run_dir)

    class CheckFailStub(Stub):
        def handler(self, request):
            if re.fullmatch(r"/alphas/([^/]+)/check", request.url.path):
                return httpx.Response(429, headers={"Retry-After": "5"})
            return super().handler(request)

    stub = CheckFailStub()
    with fresh_store() as store, stub.client() as client:
        summary = executor.run_plan(store, client, pid)
    assert summary["outcome"] == "operational_error"
    with fresh_store() as store:
        outcome = store.get_outcome(executor.attempt_identity(pid, 1))
        assert outcome["research_denominator"] == "excluded"
        assert outcome["operational_evidence"] == "check_fetch_failed:RateLimited"


def test_post_rejected_budget_not_refunded(run_dir):
    pid, gid = setup_ledger(run_dir, max_simulations=1)
    stub = Stub()
    stub.post_status = 400
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="拒收"),
    ):
        executor.run_plan(store, client, pid)
    with fresh_store() as store:
        assert store.grant_consumed(gid) == 1  # 预占即消耗，不返还
        outcome = store.get_outcome(executor.attempt_identity(pid, 1))
        assert outcome["outcome_class"] == "operational_error"


def test_post_network_error_ambiguous(run_dir):
    pid, _ = setup_ledger(run_dir)

    class NetErrStub(Stub):
        def handler(self, request):
            if request.url.path == "/simulations" and request.method == "POST":
                raise httpx.ConnectError("boom")
            return super().handler(request)

    stub = NetErrStub()
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="ambiguous"),
    ):
        executor.run_plan(store, client, pid)
    with fresh_store() as store:
        aid = executor.attempt_identity(pid, 1)
        assert store.get_attempt(aid)["status"] == "ambiguous"


# ---- ④⑤ pending 清单与 confirm ----


def _drive_to_pending(run_dir, source="replay"):
    pid, _ = setup_ledger(run_dir, source=source)
    stub = Stub()
    with fresh_store() as store, stub.client() as client:
        executor.run_plan(store, client, pid)
    return pid, stub.alpha


def test_pending_listing_fields(run_dir):
    _drive_to_pending(run_dir)
    with fresh_store() as store:
        rows = store.pending_outcomes()
    assert len(rows) == 1
    row = rows[0]
    assert row["wq_alpha_id"] == "ALPHA-test-0001"
    assert json.loads(row["metrics"])["sharpe"] == 1.72  # 关键指标
    assert len(json.loads(row["checks"])) == 3  # Check 结论
    assert row["candidate_source"] == "replay"


def test_confirm_promotes_and_dedups(run_dir):
    _drive_to_pending(run_dir)
    alpha = "ALPHA-test-0001"
    with fresh_store() as store:
        row = store.pending_outcome_by_alpha(alpha)
        cid = executor.confirmation_identity(
            row["outcome_id"], alpha, "维护者", "指标核实，认可"
        )
        obs_id = row["obs_id"]
        store.confirm(
            {
                "confirmation_id": cid,
                "outcome_id": row["outcome_id"],
                "wq_alpha_id": alpha,
                "confirmed_by": "维护者",
                "feedback": "指标核实，认可",
                "evidence_ref": obs_id,
            }
        )
        # 晋升：replay 恒 0
        outcome = store.get_outcome(row["attempt_id"])
        assert outcome["outcome_class"] == "recognized_factor"
        assert outcome["counts_as_success"] == 0
        assert store.success_count() == 0
        # 完成标准⑤：同 Alpha 重复确认拒
        with pytest.raises(sqlite3.IntegrityError, match="重复确认"):
            store.confirm(
                {
                    "confirmation_id": "CONF-v1-" + "c" * 64,
                    "outcome_id": row["outcome_id"],
                    "wq_alpha_id": alpha,
                    "confirmed_by": "维护者",
                    "feedback": "再来一次",
                    "evidence_ref": obs_id,
                }
            )


def test_confirm_wrong_evidence_rejected(run_dir):
    _drive_to_pending(run_dir)
    alpha = "ALPHA-test-0001"
    with fresh_store() as store:
        row = store.pending_outcome_by_alpha(alpha)
        with pytest.raises(ValueError, match="观测"):
            store.confirm(
                {
                    "confirmation_id": "CONF-v1-" + "d" * 64,
                    "outcome_id": row["outcome_id"],
                    "wq_alpha_id": alpha,
                    "confirmed_by": "维护者",
                    "feedback": "x",
                    "evidence_ref": "0" * 64,  # 不是该 attempt 的观测
                }
            )


# ---- 档案渲染：replay 拒进 factors/，generated 进 factors/ ----


@pytest.fixture
def fake_repo_root(tmp_path, monkeypatch):
    """generated 档案写入隔离的假仓根（render 用 repo_root 定位 factors/）。"""
    (tmp_path / "factors").mkdir()
    monkeypatch.setattr(paths, "repo_root", lambda: tmp_path)
    return tmp_path


def _confirm_source(run_dir, source):
    pid, _ = setup_ledger(run_dir, source=source)
    stub = Stub()
    with fresh_store() as store, stub.client() as client:
        executor.run_plan(store, client, pid)
        row = store.pending_outcome_by_alpha(stub.alpha)
        cid = executor.confirmation_identity(
            row["outcome_id"], stub.alpha, "维护者", "核实认可"
        )
        store.confirm(
            {
                "confirmation_id": cid,
                "outcome_id": row["outcome_id"],
                "wq_alpha_id": stub.alpha,
                "confirmed_by": "维护者",
                "feedback": "核实认可",
                "evidence_ref": row["obs_id"],
            }
        )
        return render.render_confirmed(store, stub.alpha, cid)


def test_render_replay_stays_out_of_factors(run_dir, fake_repo_root, tmp_path):
    path, text, _status = _confirm_source(run_dir, "replay")
    assert run_dir in path.parents  # 落 state/run/dossiers/
    assert "factors" not in str(path)
    assert "counts_as_success: false" in text  # replay 恒 false
    # check.sh：普通闸过、发布门恒拒（管道验证不进 factors/）
    rc_normal = _check_sh(path)
    rc_release = _check_sh(path, release=True)
    assert rc_normal == 0
    assert rc_release != 0


def test_render_generated_into_factors(run_dir, fake_repo_root, tmp_path):
    """generated：默认 staging（state/run/dossiers/），publish=True 才进 factors/。"""
    path, text, _status = _confirm_source(run_dir, "generated")
    assert path.parent.name == "dossiers"  # 先 staging
    assert "counts_as_success: true" in text

    with fresh_store() as store:
        outcome = store.get_outcome_by_alpha("ALPHA-test-0001")
        cid = store.get_confirmation(outcome["outcome_id"])["confirmation_id"]
        # 发布唯一原语：自行跑 check.sh --release，不接受调用方转述的 rc
        pub_path, _ps = render.publish_archive(store, "ALPHA-test-0001", cid)
        assert pub_path.read_text(encoding="utf-8") == text  # 与 staging 逐字节一致
    assert pub_path.parent.name == "factors"
    assert pub_path.name.startswith("001_")
    rc_normal = _check_sh(pub_path)
    rc_release = _check_sh(pub_path, release=True)
    assert rc_normal == 0
    assert rc_release == 0  # generated recognized 可过发布门


def test_archive_gate_runs_through_safeio_staged_write(
    run_dir, fake_repo_root, monkeypatch
):
    """发布闸跑在 `safeio.staged_write` 写出的临时副本上——**写入侧与全仓同源**
    （预置 symlink 不再能把档案正文写到目录外；退出即清）。

    用**哨兵**证调用关系：「不写穿」的行为已由 `tests/test_safeio.py` 的写入侧测试
    覆盖，这里要证的是本处**真的接了**（而不是私藏一份 `write_text`）——
    memory `vacuous-guard-tests`：红的未必是你要的那道闸。
    """
    _confirm_source(run_dir, "generated")
    seen: list[str] = []
    real = safeio.staged_write

    def spy(target, data):
        seen.append(target.name)
        return real(target, data)

    monkeypatch.setattr(safeio, "staged_write", spy)
    with fresh_store() as store:
        outcome = store.get_outcome_by_alpha("ALPHA-test-0001")
        cid = store.get_confirmation(outcome["outcome_id"])["confirmation_id"]
        render.publish_archive(store, "ALPHA-test-0001", cid)
    assert any("gate" in name for name in seen), f"闸副本没走 staged_write：{seen}"
    assert not [p for p in run_dir.rglob("*.gate-*") if not p.is_symlink()], (
        "闸副本退出即清"
    )


def test_render_existing_file_not_overwritten(run_dir, fake_repo_root, tmp_path):
    """档案是经人手的原件：已存在且内容不同 → 报错不覆盖；同内容幂等。"""
    path, _text, _status = _confirm_source(run_dir, "generated")
    with fresh_store() as store:
        outcome = store.get_outcome_by_alpha("ALPHA-test-0001")
        cid = store.get_confirmation(outcome["outcome_id"])["confirmation_id"]
    path.write_text("人工改过的内容", encoding="utf-8")
    with pytest.raises(ValueError, match="不覆盖"), fresh_store() as store:
        render.render_confirmed(store, "ALPHA-test-0001", cid)  # staging 位置


def _check_sh(path: pathlib.Path, *, release: bool = False) -> int:
    import subprocess

    check = (
        pathlib.Path(__file__).resolve().parents[1]
        / "factors"
        / "wq-v1-reference"
        / "check.sh"
    )
    argv = ["bash", str(check)] + (["--release"] if release else []) + [str(path)]
    return subprocess.run(argv, capture_output=True, text=True, check=False).returncode


# ---- ⑥ 无 Submit 代码路径（grep 护栏） ----


def test_no_submit_code_path():
    """完成标准⑥：代码无 Submit 路径——POST 端点只有 /authentication 与
    /simulations（/alphas 一律只读 GET），且不存在平台 Submit 端点字面量。"""
    src_dir = pathlib.Path(__file__).resolve().parents[1] / "src" / "afm"
    allowed_post_paths = {"/authentication", "/simulations"}
    for py in src_dir.glob("*.py"):
        text = py.read_text(encoding="utf-8")
        for m in re.finditer(
            r"\.post\(\s*(?:[\"']([^\"']+)[\"']|([A-Za-z_][A-Za-z0-9_]*))", text
        ):
            endpoint = m.group(1) or m.group(2)
            allowed_refs = allowed_post_paths | {"AUTH_PATH", "SIMULATIONS_PATH"}
            assert endpoint in allowed_refs, (
                f"{py.name}: 非法 POST 端点 {endpoint}（白名单 {sorted(allowed_refs)}）"
            )


# ---- CLI 端到端：run → pending → confirm 全链（命令行面） ----


def test_cli_end_to_end_stub(run_dir, fake_repo_root, monkeypatch, capsys):
    """CLI 全链演练：run 到 pending（④）→ confirm 去重计入（⑤）。"""
    from afm import cli

    pid, _gid = setup_ledger(run_dir)
    stub = Stub()
    # Store 的白名单模式经 AFM_WQ_BASE_URL 推导（与生产同路径）；client 的
    # transport 无法从环境注入——monkeypatch 构造函数换 stub client
    monkeypatch.setenv("AFM_WQ_BASE_URL", STUB_BASE)
    monkeypatch.setenv("WQB_EMAIL", "test@example.com")
    monkeypatch.setenv("WQB_PASSWORD", "pw")
    _patch_wq_client(monkeypatch, stub.client)

    args = cli.build_parser().parse_args(["run", pid])
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert "pending" in out
    assert stub.posts == 1

    # ④ pending 清单：指标 + Check + WQ 链接
    args = cli.build_parser().parse_args(["pending"])
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert "ALPHA-test-0001" in out
    assert "sharpe" in out
    assert "platform.worldquantbrain.com/alpha/ALPHA-test-0001" in out
    assert "Check" in out

    # ⑤ confirm：去重计入 + 档案渲染 + check.sh 普通闸（replay → 不进 factors/）
    args = cli.build_parser().parse_args(
        ["confirm", "ALPHA-test-0001", "--by", "维护者", "--feedback", "指标核实认可"]
    )
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert "已确认" in out
    assert "普通闸：通过" in out
    assert list((fake_repo_root / "factors").glob("*.md")) == []  # replay 不进 factors/
    assert list((run_dir / "dossiers").glob("*.md"))  # 档案在 state/run/dossiers/

    # 重复 confirm 同 alpha：CLI 前置检查给人可读错误（IntegrityError 兜底在
    # test_confirm_promotes_and_dedups 覆盖）
    args = cli.build_parser().parse_args(
        ["confirm", "ALPHA-test-0001", "--by", "维护者", "--feedback", "再确认一次"]
    )
    assert args.func(args) == 1
    assert "不在待确认清单" in capsys.readouterr().err

    # ledger：四类计数 + 预算
    args = cli.build_parser().parse_args(["ledger"])
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert "recognized_factor: 1" in out
    assert "有效因子数（人确认后计入）：0" in out  # replay 恒 0


# ---- codex 第 1 轮修复的回归面 ----


def test_created_residue_reused_and_concurrent_pk_clash(run_dir):
    """P0-1：created 残留被收编复用（不双开）；并发同序号撞 PK loud fail。"""
    pid, _ = setup_ledger(run_dir, max_simulations=2)
    stub = Stub()
    with fresh_store() as store:
        # 进程 A 死在 create 与 start_submission 之间：留下 created 残留
        aid = executor.attempt_identity(pid, 1)
        store.create_attempt(aid, pid, executor.idempotency_key(pid, 1))
    with fresh_store() as store, stub.client() as client:
        summary = executor.run_plan(store, client, pid)  # 收编复用，不开 #2
    assert summary["outcome"] == "pending"
    with fresh_store() as store:
        attempts = store.list_attempts(pid)
        assert len(attempts) == 1  # 没有 second attempt
        assert attempts[0]["attempt_id"] == aid
    assert stub.posts == 1

    # 并发窗口兜底：两进程同算 no=1 → 同 ID 撞 PK（后到者 loud fail；
    # run_plan 的 inflight 先检 + 复用是主路径，PK 是真并发时的最后防线）
    with fresh_store() as store, pytest.raises(sqlite3.IntegrityError):
        store.create_attempt(
            executor.attempt_identity(pid, 1), pid, executor.idempotency_key(pid, 1)
        )


def test_observation_tamper_rejected(run_dir):
    """P0-2：观测文件被改一字节 → 分类拒（hash 不符），不静默采纳本地指标。"""
    pid, _ = setup_ledger(run_dir)
    stub = Stub()
    with fresh_store() as store, stub.client() as client:
        executor.run_plan(store, client, pid)  # pending 落账（观测已验过一次）
        obs = store.get_observation_by_attempt(executor.attempt_identity(pid, 1))
    # 重放场景：删 outcome 会撞触发器（审计事实不可删）——直接对文件动手，
    # 再走一次读回校验（_read_observation 是分类的入口）
    path = pathlib.Path(obs["file_path"])
    path.write_bytes(path.read_bytes().replace(b"1.72", b"9.99"))
    with fresh_store() as store, pytest.raises(ValueError, match="不符"):
        executor._read_observation(store, executor.attempt_identity(pid, 1))


def test_failed_orphan_recovered_by_resume(run_dir):
    """P0-3：failed 无 outcome 的孤儿由 resume 幂等补账（evidence 从 error 列来）。"""
    pid, _ = setup_ledger(run_dir)
    with fresh_store() as store:
        aid = executor.attempt_identity(pid, 1)
        store.create_attempt(aid, pid, executor.idempotency_key(pid, 1))
        store.start_submission(aid)
        # 绕过 fail_with_outcome 的旧路径：裸迁 failed（模拟修复前的崩溃窗口）
        store.set_attempt_status(
            aid,
            AttemptStatus.FAILED,
            expected=AttemptStatus.SUBMITTING,
            error="post_rejected:NoLocation",
        )
        assert store.failed_without_outcome()
    with fresh_store() as store, Stub().client() as client:
        results = executor.resume(store, client)
    assert any("孤儿已补账" in str(r) for r in results)
    with fresh_store() as store:
        outcome = store.get_outcome(aid)
        assert outcome["outcome_class"] == "operational_error"
        # 恢复路径的证据来源一律 local_executor：按 error 文本前缀猜 wq_brain
        # 会让人以命名伪造平台 provenance（codex 轮 2 P1-8）
        assert outcome["evidence_origin"] == "local_executor"
        assert not store.failed_without_outcome()


def test_auth_failure_not_ambiguous(run_dir):
    """P1-1：认证失败（401）不建 attempt、不消耗、不进 ambiguous。"""
    pid, gid = setup_ledger(run_dir)

    class AuthFailStub(Stub):
        def handler(self, request):
            if request.url.path == "/authentication":
                from afm.wq_client import WQError

                raise WQError("WQ 认证失败（401）——检查 .env.local 凭据")
            return super().handler(request)

    with (
        fresh_store() as store,
        AuthFailStub().client() as client,
        pytest.raises(Exception, match="认证失败"),
    ):
        executor.run_plan(store, client, pid)
    with fresh_store() as store:
        assert store.list_attempts(pid) == []  # 无 attempt 无消耗
        assert store.grant_consumed(gid) == 0


def test_effective_negative_blocks_rerun(run_dir):
    """P1-9：effective_negative 后同 plan 重跑被拒（--again 也不能绕）。"""
    pid, _ = setup_ledger(run_dir, max_simulations=3)
    stub = Stub()
    stub.checks = [
        {"name": "PARENTHETICAL", "result": "PASS", "limit": 1, "value": 1},
        {"name": "SELF_CORRELATION", "result": "FAIL", "limit": 0.7, "value": 0.91},
    ]
    with fresh_store() as store, stub.client() as client:
        executor.run_plan(store, client, pid)
    with (
        fresh_store() as store,
        Stub().client() as client,
        pytest.raises(ValueError, match="effective_negative"),
    ):
        executor.run_plan(store, client, pid, again=True)


def test_sim_id_with_dot_location_rejected(run_dir):
    """P1-10：Location id 段含点（sim.1）——提取域与校验域一致，整条拒。"""
    from afm.models import validate_simulation_location

    with pytest.raises(ValueError, match="远端 ID 域"):
        validate_simulation_location(
            "https://api.worldquantbrain.com/simulations/sim.1",
            official_only=True,
        )
    from afm.models import simulation_id_of

    assert (
        simulation_id_of("https://api.worldquantbrain.com/simulations/sim-1") == "sim-1"
    )


def test_infinite_metric_closes_as_operational(run_dir):
    """P1-6：Infinity 指标不过——原子关账 operational_error，不进 pending。

    stub 用原始文本响应（Python json 序列化拒 inf，平台网关却可能吐出
    Infinity 字面量——client 的 json.loads 会读回 float('inf')）。"""

    class InfStub(Stub):
        def handler(self, request):
            m = re.fullmatch(r"/alphas/([^/]+)", request.url.path)
            if m and request.method == "GET":
                return httpx.Response(
                    200, text='{"is": {"sharpe": Infinity, "turnover": 0.24}}'
                )
            return super().handler(request)

    pid, _ = setup_ledger(run_dir)
    stub = InfStub()
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="契约漂移"),
    ):
        executor.run_plan(store, client, pid)
    with fresh_store() as store:
        aid = executor.attempt_identity(pid, 1)
        assert store.get_attempt(aid)["status"] == "failed"
        assert store.get_outcome(aid)["outcome_class"] == "operational_error"


def test_unknown_check_result_not_negative(run_dir):
    """P1-5：result 未知值（None 等）→ operational_error，不当负证据。

    注：PENDING 不在此测——498fcb3 起它在 fetch_check 层属未就绪等待
    （等满 300s 落 operational_error，见 issue #22 的
    test_classify_sc_pending_evidence_carries_shape，短超时注入）；本用例
    测的是等不到 _analyze_checks 拒的真正未知形态。"""
    pid, _ = setup_ledger(run_dir)
    stub = Stub()
    stub.checks = [
        {"name": "PARENTHETICAL", "result": "PASS", "limit": 1, "value": 1},
        {"name": "SELF_CORRELATION", "result": None, "limit": 0.7, "value": 0.3},
    ]
    with fresh_store() as store, stub.client() as client:
        summary = executor.run_plan(store, client, pid)
    assert summary["outcome"] == "operational_error"


def test_resume_survives_row_failure(run_dir):
    """P1-3：某行 WQError 不中止队列——后续行照常处理。"""
    pid, _ = setup_ledger(run_dir, max_simulations=2)
    with fresh_store() as store:
        aid = executor.attempt_identity(pid, 1)
        store.create_attempt(aid, pid, executor.idempotency_key(pid, 1))
        store.start_submission(aid)
        store.set_attempt_status(
            aid,
            AttemptStatus.SUBMITTED,
            expected=AttemptStatus.SUBMITTING,
            remote_location=f"{STUB_BASE}/simulations/sim-x",
        )
    # 轮询持续超时（WQError）——但这行在 inflight 靠前，不能挡住后面的孤儿补账
    with fresh_store() as store:
        store.create_attempt("ATT-fake-orphan", pid, pid + "#9")
        store.start_submission("ATT-fake-orphan")
        store.set_attempt_status(
            "ATT-fake-orphan",
            AttemptStatus.FAILED,
            expected=AttemptStatus.SUBMITTING,
            error="post_rejected:NoLocation",
        )

    class Poll500Stub(Stub):
        def handler(self, request):
            if request.url.path == "/simulations/sim-x":
                return httpx.Response(500)  # 轮询异常：WQError，不是 ValueError
            return super().handler(request)

    with fresh_store() as store, Poll500Stub().client() as client:
        results = executor.resume(store, client)
    assert any("续查未完成" in str(r) for r in results)  # 首行失败被记下
    assert any("孤儿已补账" in str(r) for r in results)  # 队列没被饿死


def test_lost_resolve_without_credentials(run_dir):
    """P1-2：lost 决议不触网——client=None 也能关账。"""
    pid, _ = setup_ledger(run_dir)
    with fresh_store() as store:
        aid = executor.attempt_identity(pid, 1)
        store.create_attempt(aid, pid, executor.idempotency_key(pid, 1))
        store.start_submission(aid)
        store.set_attempt_status(
            aid,
            AttemptStatus.AMBIGUOUS,
            expected=AttemptStatus.SUBMITTING,
            error="post_unconfirmed:test",
        )
    with fresh_store() as store:
        result = executor.resolve(store, None, aid, lost=True)
    assert result["resolved"] == "lost"


def test_resume_without_credentials_local_rows_advance(run_dir):
    """P1-2：无凭据时 resume 本地行照常推进、网络行跳过。"""
    pid, _ = setup_ledger(run_dir)
    with fresh_store() as store:
        aid = executor.attempt_identity(pid, 1)
        store.create_attempt(aid, pid, executor.idempotency_key(pid, 1))
        store.start_submission(aid)  # 死在 submitting：转 ambiguous 是本地操作
    with fresh_store() as store:
        results = executor.resume(store, None)
    assert any("转 ambiguous" in str(r) for r in results)


def test_render_command_recovers_and_replay_publish_rejected(
    run_dir, fake_repo_root, monkeypatch, capsys
):
    """P3-1：afm render 恢复入口——gate 失败后修档案再重渲染；replay 的
    publish_archive 恒拒（Python 调用者也不能把回放档案塞进 factors/）。"""
    from afm import cli

    monkeypatch.setenv("AFM_WQ_BASE_URL", STUB_BASE)
    monkeypatch.setenv("WQB_EMAIL", "test@example.com")
    monkeypatch.setenv("WQB_PASSWORD", "pw")

    pid, _ = setup_ledger(run_dir, source="replay")
    stub = Stub()
    _patch_wq_client(monkeypatch, stub.client)
    args = cli.build_parser().parse_args(["run", pid])
    assert args.func(args) == 0
    args = cli.build_parser().parse_args(
        ["confirm", "ALPHA-test-0001", "--by", "维护者", "--feedback", "核实认可"]
    )
    assert args.func(args) == 0
    capsys.readouterr()

    # 重渲染入口幂等：已确认档案重跑 render，staging 内容一致
    args = cli.build_parser().parse_args(["render", "ALPHA-test-0001"])
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert "普通闸：通过" in out
    assert list((fake_repo_root / "factors").glob("*.md")) == []

    # replay 的发布原语恒拒（不提供绕过 release+source 的路径）
    with fresh_store() as store:
        outcome = store.get_outcome_by_alpha("ALPHA-test-0001")
        cid = store.get_confirmation(outcome["outcome_id"])["confirmation_id"]
        with pytest.raises(ValueError, match="replay 档案不发布"):
            render.publish_archive(store, "ALPHA-test-0001", cid)


def test_half_file_recovered_by_rerender(run_dir, fake_repo_root, monkeypatch, capsys):
    """P1-6：staging 半文件（进程死于写入中）——重渲染能自愈（tmp+link
    发布让半文件只可能出现在 tmp，正式路径要么完整要么不存在）。"""
    from afm import cli

    monkeypatch.setenv("AFM_WQ_BASE_URL", STUB_BASE)
    monkeypatch.setenv("WQB_EMAIL", "test@example.com")
    monkeypatch.setenv("WQB_PASSWORD", "pw")

    pid, _ = setup_ledger(run_dir, source="generated")
    stub = Stub()
    _patch_wq_client(monkeypatch, stub.client)
    args = cli.build_parser().parse_args(["run", pid])
    assert args.func(args) == 0
    args = cli.build_parser().parse_args(
        ["confirm", "ALPHA-test-0001", "--by", "维护者", "--feedback", "核实认可"]
    )
    assert args.func(args) == 0  # generated：staging + release + 发布 factors/

    # 人为把 staging 撑成「半文件」：重渲染会撞「已存在且内容不同」——
    # 这是刻意的防线（不覆盖人工改动），恢复手段是删掉坏文件再重渲染
    staging = next((run_dir / "dossiers").glob("*.md"))
    good = staging.read_text(encoding="utf-8")
    staging.write_text(good[: len(good) // 2], encoding="utf-8")
    args = cli.build_parser().parse_args(["render", "ALPHA-test-0001"])
    with pytest.raises(ValueError, match="不覆盖"):
        args.func(args)  # 拒绝覆盖（经 main 会转 exit 1，这里直调见 ValueError）
    staging.unlink()
    assert args.func(cli.build_parser().parse_args(["render", "ALPHA-test-0001"])) == 0
    assert staging.read_text(encoding="utf-8") == good  # 自愈回完整内容


# ---- codex 第 3 轮修复的回归面 ----


def test_confirm_rejects_missing_or_tampered_observation(run_dir):
    """P0-1：观测文件缺失/篡改 → confirm 拒（不可逆晋升前验原始证据）。"""
    pid, _ = setup_ledger(run_dir)
    stub = Stub()
    with fresh_store() as store, stub.client() as client:
        executor.run_plan(store, client, pid)
        obs = store.get_observation_by_attempt(executor.attempt_identity(pid, 1))
        # 篡改观测文件
        p = pathlib.Path(obs["file_path"])
        p.write_bytes(p.read_bytes().replace(b"1.72", b"9.99"))
        with pytest.raises(ValueError, match="不符"):
            executor._assert_observation_intact(
                store, executor.attempt_identity(pid, 1)
            )
        # 删除观测文件
        p.unlink()
        with pytest.raises(ValueError, match="缺失"):
            executor._assert_observation_intact(
                store, executor.attempt_identity(pid, 1)
            )


def test_fail_with_outcome_rejects_mismatched_attempt(run_dir):
    """P1-1：CAS 对象 A、outcome 对象 B → 整体拒（不落劈叉账）。"""
    pid, _ = setup_ledger(run_dir)
    with fresh_store() as store:
        a1 = executor.attempt_identity(pid, 1)
        a2 = executor.attempt_identity(pid, 2)
        store.create_attempt(a1, pid, executor.idempotency_key(pid, 1))
        store.create_attempt(a2, pid, executor.idempotency_key(pid, 2))
        store.start_submission(a1)
        with pytest.raises(ValueError, match="不一致"):
            store.fail_with_outcome(
                a1,
                expected=AttemptStatus.SUBMITTING,
                error="x",
                outcome=executor._operational_outcome_dict(
                    a2,  # B 的 outcome 挂 A 的关账
                    simulation_status=SimulationStatus.NOT_COMPLETED,
                    evidence="mismatch_probe",
                    evidence_origin="local_executor",
                ),
            )
        # A 未被关账（事务整体未动）
        assert store.get_attempt(a1)["status"] == "submitting"


def test_huge_int_metrics_do_not_overflow(run_dir):
    """P1-4/P2-2：超大整数不给 math.isfinite 抛 OverflowError；位宽超限
    （canonical_json 的 int→str 4300 位限制会让落盘时才炸）按漂移拒。"""
    assert executor._is_finite_number(10**100) is True  # 位宽内：正常有限
    assert executor._is_finite_number(10**10000) is False  # 超位宽：漂移
    assert executor._is_finite_number(float("inf")) is False
    assert executor._is_finite_number(True) is False
    assert executor._is_finite_number("1.5") is False


def test_check_limit_infinity_closes_not_crashes(run_dir):
    """P1-4：check 的 limit=Infinity → 契约漂移收口（不是 canonical_json 再炸）。"""

    class InfCheckStub(Stub):
        def handler(self, request):
            m = re.fullmatch(r"/alphas/([^/]+)/check", request.url.path)
            if m:
                return httpx.Response(
                    200,
                    text='{"is": {"checks": ['
                    '{"name": "SELF_CORRELATION", "result": "PASS",'
                    ' "limit": Infinity, "value": 0.3}]}}',
                )
            return super().handler(request)

    pid, _ = setup_ledger(run_dir)
    stub = InfCheckStub()
    with fresh_store() as store, stub.client() as client:
        summary = executor.run_plan(store, client, pid)
    assert summary["outcome"] == "operational_error"  # 收口，不是死循环/崩溃


def test_duplicate_key_gates_rejected_on_recovery():
    """P1-5：分类恢复用严格解码——重复键 gates（last-wins 分裂语义）拒。"""
    from afm.identity import strict_json_loads

    with pytest.raises(ValueError, match="重复键"):
        strict_json_loads('{"min_sharpe": 999, "min_sharpe": 1}')
    with pytest.raises(ValueError, match="非法常量"):
        strict_json_loads('{"min_sharpe": NaN}')
    assert strict_json_loads('{"min_sharpe": 1}') == {"min_sharpe": 1}


def test_confirm_rejects_control_characters_in_feedback(
    run_dir, fake_repo_root, monkeypatch
):
    """P1-6：--feedback/--by 含 CR/LF/TAB → 进台账前拒（不产生永卡档案）。"""
    from afm import cli

    monkeypatch.setenv("AFM_WQ_BASE_URL", STUB_BASE)
    monkeypatch.setenv("WQB_EMAIL", "test@example.com")
    monkeypatch.setenv("WQB_PASSWORD", "pw")
    pid, _ = setup_ledger(run_dir)
    stub = Stub()
    _patch_wq_client(monkeypatch, stub.client)
    args = cli.build_parser().parse_args(["run", pid])
    assert args.func(args) == 0
    for bad in ("带\rCR", "带\nLF", "带\tTAB"):
        args = cli.build_parser().parse_args(
            ["confirm", "ALPHA-test-0001", "--by", "维护者", "--feedback", bad]
        )
        assert args.func(args) == 2
    args = cli.build_parser().parse_args(
        ["confirm", "ALPHA-test-0001", "--by", "维\r护者", "--feedback", "正常反馈"]
    )
    assert args.func(args) == 2


def test_record_id_survives_case_collision():
    """P5-P2-2：AbC 与 aBc 压不进同一 record_id（完整哈希防大小写压平）。"""
    ids = {render.record_id_of(a) for a in ("AbC", "aBc", "ABC")}
    assert len(ids) == 3  # 三个不同 Alpha 三个不同身份


# ---- codex 第 4 轮修复的回归面 ----


def test_record_id_leading_underscore_alpha_ok():
    """P4-P1-1：_ABC/-ABC（远端域合法）的 record_id 恒过首字符契约（生产单源）。"""
    import re as _re

    pat = _re.compile(r"^wqv1-[a-z0-9][a-z0-9._-]*$")
    for alpha in ("_ABC", "-ABC", "AbC", "a1"):
        rid = render.record_id_of(alpha)
        assert pat.fullmatch(rid), f"{alpha} → {rid}"


def test_duplicate_key_wq_response_rejected(run_dir):
    """P4-P1-4：平台响应重复键（last-wins 洗单）→ 契约漂移收口。"""

    class DupStub(Stub):
        def handler(self, request):
            m = re.fullmatch(r"/alphas/([^/]+)/check", request.url.path)
            if m:
                return httpx.Response(
                    200,
                    text='{"is": {"checks": ['
                    '{"name": "SELF_CORRELATION", "result": "FAIL",'
                    ' "result": "PASS", "limit": 0.7, "value": 0.91}]}}',
                )
            return super().handler(request)

    pid, _ = setup_ledger(run_dir)
    stub = DupStub()
    with fresh_store() as store, stub.client() as client:
        summary = executor.run_plan(store, client, pid)
    assert summary["outcome"] == "operational_error"  # 不许洗成 pending


def test_check_unknown_field_projected_not_crash(run_dir):
    """P4-P1-3：check 项未知字段（平台演进新增键）→ 投影吸收，不炸持久化。"""

    class ExtraFieldStub(Stub):
        def handler(self, request):
            m = re.fullmatch(r"/alphas/([^/]+)/check", request.url.path)
            if m:
                return httpx.Response(
                    200,
                    text='{"is": {"checks": ['
                    '{"name": "SELF_CORRELATION", "result": "PASS",'
                    ' "limit": 0.7, "value": 0.3, "note": "future-field"}]}}',
                )
            return super().handler(request)

    pid, _ = setup_ledger(run_dir)
    stub = ExtraFieldStub()
    with fresh_store() as store, stub.client() as client:
        summary = executor.run_plan(store, client, pid)
    assert summary["outcome"] == "pending"  # 正常项（未知字段已投影掉）不误伤
    with fresh_store() as store:
        outcome = store.get_outcome(executor.attempt_identity(pid, 1))
        assert '"note"' not in (outcome["checks"] or "")  # 投影后无未知键


def test_feedback_pattern_words_rejected(run_dir, fake_repo_root, monkeypatch):
    """P4-P1-5：--feedback 含 TODO/待补 → 进台账前拒（不产生永卡档案）。"""
    from afm import cli

    monkeypatch.setenv("AFM_WQ_BASE_URL", STUB_BASE)
    monkeypatch.setenv("WQB_EMAIL", "test@example.com")
    monkeypatch.setenv("WQB_PASSWORD", "pw")
    pid, _ = setup_ledger(run_dir)
    stub = Stub()
    _patch_wq_client(monkeypatch, stub.client)
    args = cli.build_parser().parse_args(["run", pid])
    assert args.func(args) == 0
    for bad in ("已核实；TODO 补说明", "结论待补", "结论稍后补充完整"):
        args = cli.build_parser().parse_args(
            ["confirm", "ALPHA-test-0001", "--by", "维护者", "--feedback", bad]
        )
        assert args.func(args) == 2, bad


def test_gate_failure_then_recover_via_render(
    run_dir, fake_repo_root, monkeypatch, capsys
):
    """P4-P3-1：确认后首次发布闸失败（factors 空）→ 修复后 afm render 发布成功。"""
    from afm import cli

    monkeypatch.setenv("AFM_WQ_BASE_URL", STUB_BASE)
    monkeypatch.setenv("WQB_EMAIL", "test@example.com")
    monkeypatch.setenv("WQB_PASSWORD", "pw")
    pid, _ = setup_ledger(run_dir, source="generated")
    stub = Stub()
    _patch_wq_client(monkeypatch, stub.client)
    args = cli.build_parser().parse_args(["run", pid])
    assert args.func(args) == 0

    # 注入首次闸失败：check.sh 恒败 → confirm 返回 1，factors 不落任何文件
    real_run = cli._shared._run_check_sh
    monkeypatch.setattr(
        cli._shared,
        "_run_check_sh",
        lambda path, *, release: (1, ["  ✗ 注入的闸失败"]),
    )
    args = cli.build_parser().parse_args(
        ["confirm", "ALPHA-test-0001", "--by", "维护者", "--feedback", "核实认可"]
    )
    assert args.func(args) == 1
    assert list((fake_repo_root / "factors").glob("*.md")) == []  # 未发布
    capsys.readouterr()

    # 修复（撤销注入）：render 重渲染并发布
    monkeypatch.setattr(cli._shared, "_run_check_sh", real_run)
    args = cli.build_parser().parse_args(["render", "ALPHA-test-0001"])
    assert args.func(args) == 0
    published = list((fake_repo_root / "factors").glob("*.md"))
    assert len(published) == 1  # 发布成功
    out = capsys.readouterr().out
    assert "发布闸（--release）：通过" in out


# ---- codex 第 5 轮修复的回归面 ----


def test_record_id_collision_pair_distinct():
    """P5-P1-1：真实构造的 32-bit 碰撞对——完整哈希下两个 record_id 不同。"""
    a = "AbCDefgHijKlMNopqrst"
    b = "AbCdEFGhIJKlMnopQrst"
    # 前提核验：这对在短哈希下确实同值（sha256 前 8 hex 相同）
    import hashlib

    assert (
        hashlib.sha256(a.encode()).hexdigest()[:8]
        == hashlib.sha256(b.encode()).hexdigest()[:8]
    ), "碰撞对前提失效（sha256 前 8 位不再相同）"
    rid_a, rid_b = render.record_id_of(a), render.record_id_of(b)
    assert rid_a != rid_b  # 完整哈希不撞
    import re as _re

    for rid in (rid_a, rid_b):
        assert _re.fullmatch(r"wqv1-[a-z0-9][a-z0-9._-]*", rid), rid


def test_strict_json_float_overflow_rejected():
    """P5-P1-2：1e999（合法 JSON 数形）溢出为 inf——解析层拒，不是落盘才炸。"""
    from afm.identity import strict_json_loads

    with pytest.raises(ValueError, match="非有限"):
        strict_json_loads('{"min_sharpe": 1e999}')


def test_poll_contract_drift_closes_not_stuck(run_dir):
    """P5-P1-2：poll 响应非法 JSON（重复键）→ 原子关账，不保持 submitted 死循环。"""

    class BadJsonStub(Stub):
        def handler(self, request):
            if re.fullmatch(r"/simulations/([A-Za-z0-9_-]+)", request.url.path):
                return httpx.Response(
                    200, text='{"status": "COMPLETE", "status": "RUNNING"}'
                )
            return super().handler(request)

    pid, _ = setup_ledger(run_dir)
    stub = BadJsonStub()
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="契约漂移"),
    ):
        executor.run_plan(store, client, pid)
    with fresh_store() as store:
        aid = executor.attempt_identity(pid, 1)
        assert store.get_attempt(aid)["status"] == "failed"
        assert store.get_outcome(aid)["outcome_class"] == "operational_error"


def test_invalid_utf8_response_rejected():
    """P5-P2-1：非法 UTF-8 字节 → ResponseContractError（不是替换后当有效）。"""

    class BadUtf8Stub(Stub):
        def handler(self, request):
            m = re.fullmatch(r"/alphas/([^/]+)", request.url.path)
            if m and request.method == "GET":
                return httpx.Response(200, content=b'{"is": {"sharpe": "\xff"}}')
            return super().handler(request)

    pid, _ = setup_ledger(_fresh_run_dir())
    stub = BadUtf8Stub()
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="契约漂移"),
    ):
        executor.run_plan(store, client, pid)


def _fresh_run_dir():
    """BadUtf8 测试的独立 run 目录（env 直设；测试进程内独占，无并发干扰）。"""
    import tempfile

    tmp = pathlib.Path(tempfile.mkdtemp())
    import os as _os

    _os.environ[paths.ENV_RUN_DIR] = str(tmp / "run")
    paths.ensure_dirs()
    with Store(paths.ledger_path(), official_only=False) as store:
        store.init_schema()
    return tmp / "run"


def test_single_instance_lock(run_dir, monkeypatch):
    """P5-P2-2：持锁期间第二实例拒（并发 resume 误收在执行的 POST 被串行化挡住）。"""
    import afm.executor as ex

    with (
        ex._single_instance(paths.run_root()),
        fresh_store() as store,
        Stub().client() as client,
        pytest.raises(ValueError, match="另一 afm 实例"),
    ):
        ex.resume(store, client)
    # 锁释放后可正常进入
    with fresh_store() as store:
        results = ex.resume(store, None)  # 无在途：空结果不抛
    assert results == []


def test_registration_text_gate():
    """P5-P1-3：authorized_by/origin_ref 含 TODO/控制字符——登记时拒。"""
    import tempfile

    tmp = pathlib.Path(tempfile.mkdtemp())
    import os as _os

    old = _os.environ.get(paths.ENV_RUN_DIR)
    _os.environ[paths.ENV_RUN_DIR] = str(tmp / "run")
    try:
        paths.ensure_dirs()
        with Store(paths.ledger_path(), official_only=False) as store:
            store.init_schema()
            base = {
                "grant_id": "GRANT-v1-" + "a" * 64,
                "scope_region": "USA",
                "scope_universe": "TOP3000",
                "scope_delay": 1,
                "max_simulations": 1,
                "not_before": None,
                "not_after": None,
                "intent": "t",
                "file_sha256": "f" * 64,
            }
            # authorized_by：PATTERNS 命中
            with pytest.raises(ValueError, match="负例护栏"):
                store.register_grant({**base, "authorized_by": "TODO 先这样"})
            # intent：控制字符（chr(27)=ESC 终端序列）
            with pytest.raises(ValueError, match="控制字符"):
                store.register_grant(
                    {
                        **base,
                        "authorized_by": "维护者",
                        "intent": "t" + chr(27) + "[31m",
                    }
                )
            # origin_ref：Cc 与 PATTERNS 各一条
            with pytest.raises(ValueError, match="控制字符"):
                store.register_candidate(
                    "CAND-v1-" + "1" * 64, "replay", "f.yaml", "e" * 64, "src" + chr(27)
                )
            with pytest.raises(ValueError, match="负例护栏"):
                store.register_candidate(
                    "CAND-v1-" + "2" * 64, "replay", "f.yaml", "d" * 64, "src#TODO"
                )
    finally:
        if old is None:
            _os.environ.pop(paths.ENV_RUN_DIR, None)
        else:
            _os.environ[paths.ENV_RUN_DIR] = old


def test_complete_missing_alpha_closes_not_stuck(run_dir):
    """P6-P1-1：COMPLETE 但缺 alpha → 原子关账 operational_error，不卡 submitted。"""

    class NoAlphaStub(Stub):
        def handler(self, request):
            if re.fullmatch(r"/simulations/([A-Za-z0-9_-]+)", request.url.path):
                return httpx.Response(200, text='{"status": "COMPLETE"}')
            return super().handler(request)

    pid, _ = setup_ledger(run_dir)
    stub = NoAlphaStub()
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(
            ValueError, match="契约漂移"
        ),  # client 出口先拦（ResponseContractError），关账后转 ValueError
    ):
        executor.run_plan(store, client, pid)
    with fresh_store() as store:
        aid = executor.attempt_identity(pid, 1)
        assert store.get_attempt(aid)["status"] == "failed"
        outcome = store.get_outcome(aid)
        assert outcome["outcome_class"] == "operational_error"


def test_store_confirm_text_gate():
    """P6-P1-2：直调 Store.confirm 的输入自检全分支——confirmed_by/feedback
    × Cc/PATTERNS，以及非法 alpha 在「outcome 不存在」之前即被拒。"""
    import tempfile

    import afm.storage as st

    tmp = pathlib.Path(tempfile.mkdtemp())
    import os as _os

    old = _os.environ.get(paths.ENV_RUN_DIR)
    _os.environ[paths.ENV_RUN_DIR] = str(tmp / "run")
    try:
        paths.ensure_dirs()
        with st.Store(paths.ledger_path(), official_only=False) as store:
            store.init_schema()

            def _confirm(**overrides):
                payload = {
                    "confirmation_id": "CONF-v1-" + "a" * 64,
                    "outcome_id": "OUT-x",
                    "wq_alpha_id": "ALPHA-x",
                    "confirmed_by": "维护者",
                    "feedback": "认可",
                    "evidence_ref": "0" * 64,
                }
                payload.update(overrides)
                store.confirm(payload)

            # confirmed_by × Cc / feedback × Cc
            with pytest.raises(ValueError, match="控制字符"):
                _confirm(confirmed_by="维" + chr(27) + "护者")
            with pytest.raises(ValueError, match="控制字符"):
                _confirm(feedback="好" + chr(27))
            # confirmed_by × PATTERNS / feedback × PATTERNS
            with pytest.raises(ValueError, match="负例护栏"):
                _confirm(confirmed_by="TODO")
            with pytest.raises(ValueError, match="负例护栏"):
                _confirm(feedback="结论待补")
            # 非法 alpha：远端 ID 域拒（在 outcome 存在性查询之前——输入自检前置）
            with pytest.raises(ValueError, match="wq_alpha_id 必须是真实非占位"):
                _confirm(wq_alpha_id="非法 id!")
    finally:
        if old is None:
            _os.environ.pop(paths.ENV_RUN_DIR, None)
        else:
            _os.environ[paths.ENV_RUN_DIR] = old


def test_incident_retry_never_truncates_existing(run_dir):
    """P6-P1-3：incident 重试不截断已落盘证据（tmp+link no-clobber，幂等比对）。"""
    payload = {
        "status": "ERROR",
        "error_code": "INVALID_EXPRESSION",
        "detail": "x" * 500,
    }
    executor._write_incident(run_dir, "ATT-1", payload)
    first = next(iter((run_dir / "incidents").glob("ATT-1-*.json")))
    before = first.read_bytes()
    executor._write_incident(run_dir, "ATT-1", payload)  # 重试：幂等，不截断
    assert first.read_bytes() == before
    # 内容寻址名不同的另一 payload 不覆盖旧文件
    executor._write_incident(run_dir, "ATT-1", {**payload, "detail": "y"})
    assert len(list((run_dir / "incidents").glob("ATT-1-*.json"))) == 2


def test_deeply_nested_json_closes_not_stuck(run_dir):
    """P7-P1-1：10 万层嵌套 JSON（RecursionError）→ 契约漂移收口，不裸崩。"""

    class DeepJsonStub(Stub):
        def handler(self, request):
            m = re.fullmatch(r"/alphas/([^/]+)/check", request.url.path)
            if m:
                return httpx.Response(200, text="[" * 100000 + "]" * 100000)
            return super().handler(request)

    pid, _ = setup_ledger(run_dir)
    stub = DeepJsonStub()
    with fresh_store() as store, stub.client() as client:
        summary = executor.run_plan(store, client, pid)
    assert summary["outcome"] == "operational_error"  # 收口，不炸不卡


# ---- ① 强化：SIGKILL 真子进程演练（issue #5 完成标准①） ----


class LiveStub:
    """真 HTTP 监听 stub（子进程经网络访问）。

    与进程内 MockTransport 的差异正是这个演练的意义：子进程走完整的
    认证→POST→轮询 HTTP 链路，stub 状态跨进程可见（posts/polls 计数）。
    无锁：客户端是单进程串行链路（auth→POST→轮询），handler 线程不并发
    进入；主线程轮询读计数最坏读到旧值、50ms 后重试，无正确性影响。
    """

    def __init__(self):
        self.posts = 0  # POST /simulations 计数（断言恒 1）
        self.polls = 0  # GET /simulations/<id> 计数（杀点判据）
        self.complete = False  # False→RUNNING；True→COMPLETE+alpha
        stub = self

        class Handler(BaseHTTPRequestHandler):
            alpha_id = "ALPHA-test-0001"

            def _json(self, code, obj, headers=None):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def _read_body(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)

            def do_POST(self):
                self._read_body()
                if self.path == "/authentication":
                    self._json(201, {}, headers={"Set-Cookie": f"{_SESSION_COOKIE}=s"})
                elif self.path == "/simulations":
                    stub.posts += 1
                    self._json(
                        201,
                        {},
                        headers={
                            "Location": f"{stub.base}/simulations/sim-{stub.posts}"
                        },
                    )
                else:
                    self._json(404, {"error": "not found"})

            def do_GET(self):
                # 精确匹配 POST 返回的唯一 Location（posts 恒 1 → 恒 sim-1）：
                # 若恢复请求续查了错误 ID，这里 404 → 测试红（codex 终审 P3 收口）
                if self.path == "/simulations/sim-1":
                    stub.polls += 1
                    complete = stub.complete
                    self._json(
                        200,
                        {"status": "COMPLETE", "alpha": self.alpha_id}
                        if complete
                        else {"status": "RUNNING"},
                    )
                elif self.path == f"/alphas/{self.alpha_id}/check":
                    self._json(200, {"is": {"checks": ALL_PASS_CHECKS}})
                elif self.path == f"/alphas/{self.alpha_id}":
                    self._json(200, {"is": GOOD_METRICS})
                else:
                    self._json(404, {"error": "not found"})

            def log_message(self, *_args):
                pass  # 静音访问日志（默认写 stderr 会污染测试输出）

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"
        # poll_interval 收短：默认 0.5 会让 close() 恒阻塞半秒（实测占测试
        # 时长七成）——0.05 把 shutdown 响应降到 ~50ms
        threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        ).start()

    def wait_first_poll(self, timeout: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout
        while self.polls < 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        return self.polls >= 1

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def test_sigkill_subprocess_resume_no_repost(run_dir, monkeypatch):
    """SIGKILL 真子进程硬杀于 submitted：resume 不重发 POST。

    杀点判据：executor 顺序是 POST → 落库（submitted+Location）→ 轮询，
    stub 收到第一个 GET 时 submitted 必已落库，杀在轮询窗口内安全。
    """
    pid, gid = setup_ledger(run_dir)
    stub = LiveStub()
    try:
        monkeypatch.setenv("AFM_WQ_BASE_URL", stub.base)
        monkeypatch.setenv("WQB_EMAIL", "sigkill-drill@example.com")
        monkeypatch.setenv("WQB_PASSWORD", "pw")
        env = os.environ.copy()  # 子进程继承 AFM_RUN_DIR / base_url / 凭据
        repo_root = pathlib.Path(__file__).resolve().parents[1]

        child = subprocess.Popen(
            [sys.executable, "-m", "afm", "run", pid],
            cwd=repo_root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert stub.wait_first_poll(), "子进程未进入轮询（30s 超时）"
            os.kill(child.pid, signal.SIGKILL)
        finally:
            # 失败路径兜底：子进程若仍活（fail-fast 之外的挂起），先杀再收，
            # 不留孤儿（对已 SIGKILL 未 reap 的僵尸重复 kill 无效果）
            if child.poll() is None:
                child.kill()
            try:
                _out, err = child.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                # 超时异常若逃出会替换/掩盖原始 AssertionError——占位降级，
                # 保住「子进程未进入轮询」等首条诊断信息（DeepSeek 终审 P2）
                err = "(communicate timed out)"
        assert child.returncode == -signal.SIGKILL, f"杀点异常：{err}"

        assert stub.posts == 1  # 死前 POST 恰好一次
        with fresh_store() as store:
            row = store.conn.execute("SELECT status FROM attempts").fetchone()
        assert row["status"] == "submitted"  # 死在 submitted（有 Location）

        stub.complete = True  # 平台侧模拟完成，resume 续查同一 Location
        result = subprocess.run(
            [sys.executable, "-m", "afm", "run", "--resume"],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, result.stderr

        assert stub.posts == 1  # 完成标准①：全程 POST 计数恒 1
        with fresh_store() as store:
            row = store.conn.execute(
                "SELECT a.status, a.wq_alpha_id, o.outcome_class"
                " FROM attempts a JOIN outcomes o ON o.attempt_id = a.attempt_id"
            ).fetchone()
            consumed = store.grant_consumed(gid)
        assert row["status"] == "completed"
        assert row["wq_alpha_id"] == "ALPHA-test-0001"
        assert row["outcome_class"] == "pending"
        assert consumed == 1
    finally:
        stub.close()


# ---- issue #8：replay 重放幂等同 alpha → no_value 收口 ----


def test_duplicate_alpha_second_attempt_no_value(run_dir):
    """平台对同表达式重放幂等返回同 alpha（stub.alpha 恒定）：第二个 attempt
    不撞 UNIQUE 卡死，而是收口 no_value——重复验证无增量证据（进分母、
    预算照耗），审计闸「一个 alpha 一个 attempt 认领」保住。"""
    pid, gid = setup_ledger(run_dir, max_simulations=2)
    stub = Stub()
    with fresh_store() as store, stub.client() as client:
        first = executor.run_plan(store, client, pid)
    assert first["outcome"] == "pending"

    with fresh_store() as store, stub.client() as client:
        second = executor.run_plan(store, client, pid, again=True)
    assert second["outcome"] == "no_value"

    with fresh_store() as store:
        rows = store.conn.execute(
            "SELECT a.attempt_id, a.status, a.error, o.outcome_class,"
            " o.research_denominator, o.operational_evidence"
            " FROM attempts a JOIN outcomes o ON o.attempt_id = a.attempt_id"
            " ORDER BY a.rowid"
        ).fetchall()
    assert rows[0]["outcome_class"] == "pending"
    assert rows[1]["status"] == "failed"
    assert rows[1]["outcome_class"] == "no_value"
    assert rows[1]["error"].startswith(f"duplicate_alpha:{rows[0]['attempt_id']};obs=")
    assert rows[1]["research_denominator"] == "included"  # 无价值进分母
    # 跨列 CHECK：非 operational 的 operational_evidence 恒 none（持有者在 error 列）
    assert rows[1]["operational_evidence"] == "none"
    assert second.get("duplicate_of") == rows[0]["attempt_id"]
    # 观测表行只有第一 attempt（表行 = completed 专属索引）；第二 attempt 的
    # 观测文件在盘（内容寻址、simulation id 不同不撞 PK），台账行不落
    obs = store.conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
    assert obs == 1
    assert len(list((run_dir / "observations").glob("*.json"))) == 2
    assert store.grant_consumed(gid) == 2  # 预算照耗（重放花掉的真实额度）


def test_resume_duplicate_alpha_unstuck(run_dir):
    """存量卡 submitted 的撞闸 attempt：resume 重走幂等 GET 后走持有者检查
    收口 no_value——不裸异常、不重 POST（issue #8 完成标准③）。"""
    pid, _ = setup_ledger(run_dir, max_simulations=2)
    stub = Stub()
    with fresh_store() as store, stub.client() as client:
        executor.run_plan(store, client, pid)  # 第一个 attempt 占住 alpha

    # 构造第二个卡 submitted 的 attempt（死在 poll 之后、completed 落账撞
    # UNIQUE 回滚之前——首航第二跑的真实现场）
    with fresh_store() as store:
        aid = executor.attempt_identity(pid, 2)
        store.create_attempt(aid, pid, executor.idempotency_key(pid, 2))
        store.start_submission(aid)
        store.set_attempt_status(
            aid,
            AttemptStatus.SUBMITTED,
            expected=AttemptStatus.SUBMITTING,
            remote_location=f"{STUB_BASE}/simulations/sim-9",
        )

    with fresh_store() as store, stub.client() as client:
        results = executor.resume(store, client)
    assert any(r.get("outcome") == "no_value" for r in results)
    assert stub.posts == 1  # resume 绝不 POST
    with fresh_store() as store:
        row = store.get_attempt(aid)
    assert row["status"] == "failed"
    assert row["error"].startswith("duplicate_alpha:")
    # 审计链闭合（codex P2）：error 带 obs=<文件名即内容哈希>，可定位并验完整性


# ---- issue #5 收官：人决议改判 operational_error → pending ----


def _setup_operational_error_attempt(run_dir):
    """直构第一跑现场：completed + 观测 + operational_error outcome
    （check 当时未就绪被机器判运行故障）。返回 (attempt_id, plan_id)。
    观测走 _setup_completed_no_outcome 的真内容寻址（reclassify 不读观测，
    但同配方单源——complete_with_observation 签名动时只改一处）。"""
    aid, pid = _setup_completed_no_outcome(run_dir)
    with fresh_store() as store:
        store.record_outcome(
            executor._operational_outcome_dict(
                aid,
                simulation_status=SimulationStatus.COMPLETED,
                evidence="check_fetch_failed:ResponseContractError",
                evidence_origin="wq_brain",
                metrics=dict(GOOD_METRICS),
            )
        )
    return aid, pid


def _setup_pinned_columns_unfit_attempt(run_dir):
    """completed + 观测 + operational_error，但 `simulation_status=not_completed`
    ——钉死列不达标，改判必被 DDL 拒（真库 11 条 op_error 里有 2 条长这样：
    `post_rejected:NoLocation`）。"""
    aid, pid = _setup_completed_no_outcome(run_dir)
    with fresh_store() as store:
        store.record_outcome(
            executor._operational_outcome_dict(
                aid,
                simulation_status=SimulationStatus.NOT_COMPLETED,
                evidence="post_rejected:NoLocation",
                evidence_origin="wq_brain",
                metrics=dict(GOOD_METRICS),
            )
        )
    return aid, pid


def test_reclassify_to_pending_full_chain(run_dir):
    """人决议改判全链：op_error（check 当时未就绪）→ 重拉 check 全过 →
    改判 pending → confirm 走通（replay 计 0）。"""
    aid, _ = _setup_operational_error_attempt(run_dir)
    stub = Stub()  # 新 stub：check 立即可用（平台后来有结论了）
    with fresh_store() as store, stub.client() as client:
        result = executor.reclassify(
            store, client, aid, decided_by="维护者", note="平台核实 check 8 项全 PASS"
        )
    assert result["outcome"] == "pending"

    with fresh_store() as store:
        row = store.conn.execute(
            "SELECT o.outcome_class, o.check_status, o.correlation_status,"
            " o.decision_effect, o.checks IS NOT NULL AS has_checks"
            " FROM outcomes o WHERE o.attempt_id = ?",
            (aid,),
        ).fetchone()
    assert row["outcome_class"] == "pending"
    assert row["check_status"] == "passed"
    assert row["correlation_status"] == "passed"
    assert row["decision_effect"] == "await_platform_confirmation"
    assert row["has_checks"]  # 平台 check 原文进账
    # 决议留痕进 incidents
    inc = list((run_dir / "incidents").glob(f"{aid}-*.json"))
    assert any(b"human_reclassify" in f.read_bytes() for f in inc)

    # confirm 走通（replay 计 0）
    with fresh_store() as store:
        store.confirm(
            {
                "confirmation_id": "CONF-1",
                "outcome_id": store.conn.execute(
                    "SELECT outcome_id FROM outcomes WHERE attempt_id = ?", (aid,)
                ).fetchone()["outcome_id"],
                "wq_alpha_id": "ALPHA-test-0001",
                "confirmed_by": "维护者",
                "feedback": "平台核实通过",
                "evidence_ref": store.conn.execute(
                    "SELECT obs_id FROM observations WHERE attempt_id = ?", (aid,)
                ).fetchone()["obs_id"],
            }
        )
        row = store.conn.execute(
            "SELECT o.outcome_class, o.counts_as_success"
            " FROM outcomes o WHERE o.attempt_id = ?",
            (aid,),
        ).fetchone()
    assert row["outcome_class"] == "recognized_factor"
    assert row["counts_as_success"] == 0  # replay 恒 0


def test_reclassify_rejects_when_check_still_pending(run_dir):
    """check 现在仍无结论（PENDING 超时）→ 拒改判：没有证据就不能改。"""
    aid, _ = _setup_operational_error_attempt(run_dir)
    stub = Stub()
    stub.check_not_ready_first = 99  # 重拉也拉不到结论
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(Exception, match="check 未就绪|没有证据"),
    ):
        executor.reclassify(
            store,
            client,
            aid,
            decided_by="维护者",
            note="拉不到就不许改",
            fetch_timeout=0.2,
        )


def test_reclassify_rejects_blank_note(run_dir):
    """留痕字段空白 ⇒ 拒改判，且**先拒在写决议之前**（第 8 轮评审 P1）。

    臂二（reclassify_negative）一开始就在函数头校验 --by/--note，臂一漏了这一步：
    它要等 storage 原语在**决议写完**之后才拒 ⇒ 孤儿决议。而且留痕字段空白会让
    去重闸（要求非空白字符串）不认这份文件，重试还会不断写新的（载荷带
    evidenced_at，内容寻址哈希每次都不同）——拒绝了一次，垃圾却越积越多。
    故这里与臂二对称地断言「incidents 为空」。
    """
    aid, _ = _setup_operational_error_attempt(run_dir)
    stub = Stub()
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="留痕"),
    ):
        executor.reclassify(store, client, aid, decided_by="  ", note="")
    assert not list((run_dir / "incidents").glob(f"{aid}-*.json")), (
        "留痕字段不过就不该留下决议文件（否则是孤儿决议）"
    )
    with fresh_store() as store:
        cls = store.conn.execute(
            "SELECT outcome_class FROM outcomes WHERE attempt_id = ?", (aid,)
        ).fetchone()["outcome_class"]
    assert cls == "operational_error"  # 台账未被触碰


def test_reclassify_incident_failure_recovers(run_dir, monkeypatch):
    """codex P2：决议文件写失败（磁盘满等）→ 改判不发生（台账仍 op_error）；
    恢复后重跑 → 改判成功；再重跑 → 幂等返回不重复。"""

    orig = executor._write_incident

    def boom(*_a, **_k):
        raise OSError("disk full")

    aid, _ = _setup_operational_error_attempt(run_dir)
    stub = Stub()
    monkeypatch.setattr(executor, "_write_incident", boom)
    with fresh_store() as store, stub.client() as client, pytest.raises(OSError):
        executor.reclassify(
            store, client, aid, decided_by="维护者", note="第一次，盘满"
        )
    with fresh_store() as store:
        cls = store.conn.execute(
            "SELECT outcome_class FROM outcomes WHERE attempt_id = ?", (aid,)
        ).fetchone()["outcome_class"]
    assert cls == "operational_error"  # 审计失败 → 改判未发生

    monkeypatch.setattr(executor, "_write_incident", orig)
    with fresh_store() as store, stub.client() as client:
        executor.reclassify(store, client, aid, decided_by="维护者", note="恢复后重跑")
        again = executor.reclassify(
            store, client, aid, decided_by="维护者", note="恢复后重跑"
        )
    assert again.get("already") is True  # 幂等：不重复改判不重复取证
    inc = list((run_dir / "incidents").glob(f"{aid}-*.json"))
    assert len(inc) == 1


# ---- issue #57 缺口二：人决议改判 no_value → effective_negative ----

REPO = pathlib.Path(__file__).resolve().parents[1]
CLASSIFIER_VERSION = executor.CLASSIFIER_VERSION
_outcome_identity = executor.outcome_identity


def _setup_no_value_attempt(run_dir):
    """直构 completed + 观测 + no_value outcome（check 出结论但门槛不过——
    正是 #43 G17 的现场：intent 三判据全满足却被分类器记 no_value，
    无价值率被口径性高估）。"""
    aid, pid = _setup_completed_no_outcome(run_dir)
    with fresh_store() as store:
        store.record_outcome(
            {
                "outcome_id": _outcome_identity(aid, "no_value"),
                "attempt_id": aid,
                "outcome_class": "no_value",
                "counts_as_success": 0,
                "research_denominator": "included",
                "evidence_origin": "wq_brain",
                "decision_effect": "none",
                "simulation_status": "completed",
                "check_status": "failed",
                "correlation_status": "passed",
                "audit_status": "passed",
                "metrics": canonical_json(dict(GOOD_METRICS)),
                "checks": None,
                "classifier_version": CLASSIFIER_VERSION,
                "operational_evidence": "none",
            }
        )
    return aid, pid


def test_reclassify_negative_full_chain(run_dir):
    """人决议补判全链：no_value → effective_negative；不触网（无 client 参）；
    decision_effect=block_resubmission；决议留痕 incidents；计数/分母不动。"""
    aid, _ = _setup_no_value_attempt(run_dir)
    with fresh_store() as store:
        result = executor.reclassify_negative(
            store,
            aid,
            decided_by="维护者",
            note="G17 型：证伪强形态可迁移假设，intent 三判据满足",
        )
    assert result["outcome"] == "effective_negative"

    with fresh_store() as store:
        row = store.conn.execute(
            "SELECT o.outcome_class, o.decision_effect, o.counts_as_success,"
            " o.research_denominator"
            " FROM outcomes o WHERE o.attempt_id = ?",
            (aid,),
        ).fetchone()
    assert row["outcome_class"] == "effective_negative"
    assert row["decision_effect"] == "block_resubmission"
    assert row["counts_as_success"] == 0
    assert row["research_denominator"] == "included"
    inc = list((run_dir / "incidents").glob(f"{aid}-*.json"))
    assert any(
        b"human_reclassify" in f.read_bytes() and b"no_value" in f.read_bytes()
        for f in inc
    )


def test_reclassify_negative_idempotent(run_dir):
    aid, _ = _setup_no_value_attempt(run_dir)
    with fresh_store() as store:
        executor.reclassify_negative(store, aid, decided_by="维护者", note="第一次")
        again = executor.reclassify_negative(
            store, aid, decided_by="维护者", note="第二次"
        )
    assert again.get("already") is True
    inc = list((run_dir / "incidents").glob(f"{aid}-*.json"))
    assert len(inc) == 1  # 幂等重跑不写第二份决议


def test_reclassify_negative_rejects_blank_note(run_dir):
    aid, _ = _setup_no_value_attempt(run_dir)
    with (
        fresh_store() as store,
        pytest.raises(ValueError, match="留痕"),
    ):
        executor.reclassify_negative(store, aid, decided_by="  ", note="")
    with fresh_store() as store:
        cls = store.conn.execute(
            "SELECT outcome_class FROM outcomes WHERE attempt_id = ?", (aid,)
        ).fetchone()["outcome_class"]
    assert cls == "no_value"  # 拒改判且不留 orphan 决议
    assert not list((run_dir / "incidents").glob(f"{aid}-*.json"))


def test_reclassify_negative_rejects_other_classes(run_dir):
    """只有 no_value 可补判：operational_error 行仍走老路（拒）。"""
    aid, _ = _setup_operational_error_attempt(run_dir)
    with (
        fresh_store() as store,
        pytest.raises(ValueError, match="只可从 no_value"),
    ):
        executor.reclassify_negative(store, aid, decided_by="维护者", note="不应到这步")


def test_reclassify_negative_incident_failure_recovers(run_dir, monkeypatch):
    """审计先于落库：决议写失败 → 改判未发生；恢复重跑 → 成功；再跑幂等。"""
    orig = executor._write_incident

    def boom(*_a, **_k):
        raise OSError("disk full")

    aid, _ = _setup_no_value_attempt(run_dir)
    monkeypatch.setattr(executor, "_write_incident", boom)
    with fresh_store() as store, pytest.raises(OSError):
        executor.reclassify_negative(store, aid, decided_by="维护者", note="盘满")
    with fresh_store() as store:
        cls = store.conn.execute(
            "SELECT outcome_class FROM outcomes WHERE attempt_id = ?", (aid,)
        ).fetchone()["outcome_class"]
    assert cls == "no_value"

    monkeypatch.setattr(executor, "_write_incident", orig)
    with fresh_store() as store:
        executor.reclassify_negative(store, aid, decided_by="维护者", note="恢复")
        again = executor.reclassify_negative(
            store, aid, decided_by="维护者", note="恢复"
        )
    assert again.get("already") is True
    assert len(list((run_dir / "incidents").glob(f"{aid}-*.json"))) == 1


def test_reclassify_negative_unfulfilled_decision_not_duplicated(run_dir):
    """codex 评审 P2：决议已写、台账未改（进程死于中间）→ 重跑只兑现、
    不写第二份决议（载荷含 evidenced_at，内容寻址对重跑去不了重）。

    另一半是 codex 第 9 轮 P2：重跑兑现时**报的是在案决议的撰写人**，不是本次
    执行者——两人先后上手（甲的决议没兑现，乙重跑）时，报乙就是审计归因误导。
    故本测试让重跑者与决议人不同名。
    """
    aid, _ = _setup_no_value_attempt(run_dir)

    # 造「未兑现决议」现场：直接写一份决议 incident（模拟上次进程死于
    # incident 与台账 UPDATE 之间），台账仍 no_value
    executor._write_incident(
        run_dir,
        aid,
        {
            "event": "human_reclassify",
            "from": "no_value",
            "to": "effective_negative",
            "decided_by": "甲（写下决议者）",
            "note": "第一次决议（未兑现）",
            "evidenced_at": "2026-09-17T00:00:00Z",
        },
    )
    with fresh_store() as store:
        cls = store.conn.execute(
            "SELECT outcome_class FROM outcomes WHERE attempt_id = ?", (aid,)
        ).fetchone()["outcome_class"]
    assert cls == "no_value"  # 未兑现

    with fresh_store() as store:
        result = executor.reclassify_negative(
            store, aid, decided_by="乙（重跑兑现者）", note="重跑兑现"
        )
    assert result["outcome"] == "effective_negative"
    assert not result.get("already")  # 走的是兑现不是幂等早退
    assert result["reclassified_by"] == "甲（写下决议者）"  # 在案的那位，不是乙
    assert result["decision_reused"] is True
    inc = list((run_dir / "incidents").glob(f"{aid}-*.json"))
    assert len(inc) == 1  # 只有最初那份决议，重跑未追加
    assert b"evidenced_at" in inc[0].read_bytes()
    assert "甲（写下决议者）" in inc[0].read_text(encoding="utf-8")  # 与上面对得起来
    assert "乙（重跑兑现者）" not in inc[0].read_text(encoding="utf-8")


def test_reclassify_already_reports_the_recorded_decider_not_the_caller(run_dir):
    """幂等早退（台账已在目标类）也不报本次执行者为决议人（第 10 轮 A/B 同时报）。

    这是第 9 轮那条 P2 的**同源未修面**：上轮只把「兑现」那一个出口改对，
    `already` 出口照样把本次 `--by` 填进 `reclassified_by`。现在归因只在
    `_reclassify_report` 里定一次，两个出口无从各写各的。

    第二种形态更要紧：台账落在目标类**可能压根没有决议**（分类器直接落的），
    那时报任何名字都是编的 ⇒ 只能是 None。
    """
    aid, _ = _setup_no_value_attempt(run_dir)
    with fresh_store() as store:
        executor.reclassify_negative(store, aid, decided_by="甲", note="补判")
    with fresh_store() as store:
        again = executor.reclassify_negative(
            store, aid, decided_by="乙", note="再来一次"
        )
    assert again["already"] is True
    assert again["reclassified_by"] == "甲"  # 在案那位，不是乙
    assert again["decision_reused"] is False  # 本次没兑现任何东西（台账本来就在目标类）

    # 无在案决议的同一状态（分类器直接落 effective_negative 的等价态：删掉决议文件
    # 只保留台账状态）⇒ 归因只能是 None，绝不能退回本次执行者
    for f in (run_dir / "incidents").glob(f"{aid}-*.json"):
        f.unlink()
    with fresh_store() as store:
        again = executor.reclassify_negative(
            store, aid, decided_by="丙", note="再来一次"
        )
    assert again["already"] is True
    assert again["reclassified_by"] is None


def test_reclassify_fulfills_a_recorded_decision_without_asking_the_platform(run_dir):
    """复述路径（第 10 轮 A 谱系 P1）：在案决议自带证据，重跑兑现**不重取证**。

    原先的顺序是「先 fetch_check 再查旧决议」，于是两个后果：平台此刻卡在
    PENDING（或重算不过）时，一条**已经成立**的人决议永远兑现不了——「决议一写
    ⇒ 改判必可达」被外部依赖打穿；以及重拉回来的新证据与决议载荷不一致时，
    台账证据与审计行对不上且无人说明。人决议的依据是**写下那一刻**的平台原文。
    """
    aid, _ = _setup_operational_error_attempt(run_dir)
    payload = {
        "event": "human_reclassify",
        "from": "operational_error",
        "old_operational_evidence": "check_fetch_failed:ResponseContractError",
        "to": "pending",
        "decided_by": "甲",
        "note": "平台核实 8 项 check 全过",
        "alpha_id": "ALPHA-test-0001",
        "evidenced_at": "2026-09-17T00:00:00Z",
        "check_recomputed": "passed",
        "correlation_recomputed": "passed",
        "check_payload": list(ALL_PASS_CHECKS),
    }
    executor._write_incident(run_dir, aid, payload)  # 模拟上次进程死于决议与台账之间

    stub = Stub()
    with fresh_store() as store, stub.client() as client:
        result = executor.reclassify(
            store, client, aid, decided_by="乙", note="重跑兑现"
        )

    assert stub.check_calls == 0, "在案决议在手时不该再取一次 check"
    assert stub.requests == 0, "…也不该碰平台任何接口（含认证/metrics）"
    assert result["outcome"] == "pending"
    assert result["reclassified_by"] == "甲"
    assert result["decision_reused"] is True
    with fresh_store() as store:
        row = store.conn.execute(
            "SELECT checks, check_status, correlation_status FROM outcomes"
            " WHERE attempt_id = ?",
            (aid,),
        ).fetchone()
    # 台账证据 = 决议载荷（逐字同源），不是这次另拉一份
    assert row["checks"] == canonical_json(list(ALL_PASS_CHECKS))
    assert row["check_status"] == "passed"
    assert row["correlation_status"] == "passed"
    assert len(list((run_dir / "incidents").glob(f"{aid}-*.json"))) == 1


def test_in_lock_decision_wins_over_the_evidence_this_process_fetched(
    run_dir, monkeypatch
):
    """第 11 轮 A 谱系 P1：锁外那次查只是**省一次取证的优化**，判据在锁内。

    失败场景（评审原话）：A 写完决议、落账前崩溃；B 早已查到「无决议」后再拿锁。
    若拿锁外那次当准，B 会用**自己**拉来的平台原文兑现 **A** 的决议——台账证据
    与决议载荷对不上，且无人说明对不上。本测试模拟的正是「查」与「拿锁」之间
    那一瞬：锁外查出 None（并已取证），而在案决议紧接着出现了。

    ⚠️ 断言必须含 `check_calls == 1`：否则「没取证」被当成「判据生效」，测试
    会在**根本没走到那条路**的情况下变绿（前十轮反复栽的「测了但测不到」）。
    """
    aid, _ = _setup_operational_error_attempt(run_dir)
    # A 的决议：平台原文与 B 本次将拉到的**不同**（只有记进台账的那一份能分辨谁赢）
    a_checks = [dict(c, limit=c["limit"] + 1) for c in ALL_PASS_CHECKS]
    payload_a = {
        "event": "human_reclassify",
        "from": "operational_error",
        "old_operational_evidence": "check_fetch_failed:ResponseContractError",
        "to": "pending",
        "decided_by": "甲",
        "note": "A 的决议",
        "alpha_id": "ALPHA-test-0001",
        "evidenced_at": "2026-09-17T00:00:00Z",
        "check_recomputed": "passed",
        "correlation_recomputed": "passed",
        "check_payload": a_checks,
    }
    real = executor._recorded_reclassify_decision
    calls = {"n": 0}

    def racing(root, attempt_id, from_class, to_class):
        calls["n"] += 1
        if calls["n"] == 1:  # 锁外那一查：查到的是「还没有」，A 恰在此刻写完并崩
            executor._write_incident(run_dir, aid, payload_a)
            return None
        return real(root, attempt_id, from_class, to_class)

    monkeypatch.setattr(executor, "_recorded_reclassify_decision", racing)
    stub = Stub()  # B 拉到的 check 是这一份（与 A 的不同）
    with fresh_store() as store, stub.client() as client:
        result = executor.reclassify(store, client, aid, decided_by="乙", note="B 重跑")

    assert stub.check_calls == 1, "B 确实取过一次证（否则本测试没测到该测的东西）"
    assert result["reclassified_by"] == "甲"  # 决议人是在案那位
    assert result["decision_reused"] is True  # 本次只兑现，没写第二份决议
    with fresh_store() as store:
        row = store.conn.execute(
            "SELECT checks, check_status FROM outcomes WHERE attempt_id = ?", (aid,)
        ).fetchone()
    assert row["checks"] == canonical_json(a_checks), (
        "台账证据必须是**在案决议**里那份，不是本次拉回来的"
    )
    assert len(list((run_dir / "incidents").glob(f"{aid}-*.json"))) == 1


def test_reclassify_offline_fulfills_a_decision_that_landed_before_the_lock(
    run_dir, monkeypatch
):
    """第 12 轮 A 谱系 P2 的前半：缺凭据的闸原先在**锁外**——离线进程只要锁外查到
    「无决议」就在拿锁之前失败，而那一刻决议可能刚被另一个进程写下、且本该能离线
    兑现（「决议一写 ⇒ 改判必可达」又一次被非权威判定打穿）。

    这里模拟的正是那一瞬：本进程无凭据，**决议在它拿锁之前落地**。
    """
    aid, _ = _setup_operational_error_attempt(run_dir)
    payload = {
        "event": "human_reclassify",
        "from": "operational_error",
        "old_operational_evidence": "check_fetch_failed:ResponseContractError",
        "to": "pending",
        "decided_by": "甲",
        "note": "别人刚写完的决议",
        "alpha_id": "ALPHA-test-0001",
        "evidenced_at": "2026-09-17T00:00:00Z",
        "check_recomputed": "passed",
        "correlation_recomputed": "passed",
        "check_payload": list(ALL_PASS_CHECKS),
    }
    real = executor._single_instance

    @contextlib.contextmanager
    def racing(root):
        executor._write_incident(run_dir, aid, payload)  # 就在拿锁前，别人写完了
        with real(root):
            yield

    monkeypatch.setattr(executor, "_single_instance", racing)
    with fresh_store() as store:
        result = executor.reclassify(store, None, aid, decided_by="乙", note="离线兑现")
    assert result["outcome"] == "pending"
    assert result["reclassified_by"] == "甲"  # 在案那位，不是本次执行者
    assert result["decision_reused"] is True
    with fresh_store() as store:
        assert store.get_outcome(aid)["outcome_class"] == "pending"
    assert len(list((run_dir / "incidents").glob(f"{aid}-*.json"))) == 1


def test_reclassify_already_in_lock_reports_idempotent_not_rowcount_zero(
    run_dir, monkeypatch
):
    """第 12 轮 A 谱系 P2 的后半：别人**刚做完**同一条改判时，本进程的旧快照仍说
    「operational_error」——锁内那条干跑会命中 0 行。旧行为报「改判不可能达成
    （rowcount=0）」，而实情是**已经改好了**；现在锁内先判「已在目标类」，幂等返回。
    """
    aid, _ = _setup_operational_error_attempt(run_dir)
    payload = {
        "event": "human_reclassify",
        "from": "operational_error",
        "old_operational_evidence": "check_fetch_failed:ResponseContractError",
        "to": "pending",
        "decided_by": "甲",
        "note": "先我一步",
        "alpha_id": "ALPHA-test-0001",
        "evidenced_at": "2026-09-17T00:00:00Z",
        "check_recomputed": "passed",
        "correlation_recomputed": "passed",
        "check_payload": list(ALL_PASS_CHECKS),
    }
    real = executor._single_instance
    box: dict[str, Store] = {}

    @contextlib.contextmanager
    def racing(root):
        # 另一个进程在「本进程读完快照」与「本进程拿锁」之间做完了整条改判
        executor._write_incident(run_dir, aid, payload)
        box["store"].reclassify_to_pending(
            aid,
            decided_by="甲",
            note="先我一步",
            updates=executor._pending_updates_from_decision(payload),
        )
        with real(root):
            yield

    monkeypatch.setattr(executor, "_single_instance", racing)
    stub = Stub()
    with fresh_store() as store, stub.client() as client:
        box["store"] = store
        result = executor.reclassify(
            store, client, aid, decided_by="乙", note="我来晚了"
        )
    assert result["already"] is True  # 幂等，不是「改判不可能达成」
    assert result["reclassified_by"] == "甲"
    with fresh_store() as store:
        row = store.get_outcome(aid)
    assert row["outcome_class"] == "pending"
    assert len(list((run_dir / "incidents").glob(f"{aid}-*.json"))) == 1


def test_reclassify_negative_snapshot_says_no_outcome_but_row_is_ready(
    run_dir, monkeypatch
):
    """第 13 轮 A 谱系 P2：锁外那句「无 outcome」是**旧快照的结论**，不该由它拒。

    臂二不触网，故整段在锁内——锁外读到「无 outcome」而锁内那一行已经可改判时，
    旧写法报「attempt 无 outcome（先跑 run/resume 完成分类）」：**一个当时已不成立的
    事实**，且白拒一次（本可以当场判成）。这里模拟「另一个进程刚分类完」。
    """
    aid, _ = _setup_completed_no_outcome(run_dir)  # 锁外读到：还没有 outcome
    real = executor._single_instance
    box: dict[str, Store] = {}

    @contextlib.contextmanager
    def racing(root):
        box["store"].record_outcome(
            {
                "outcome_id": executor.outcome_identity(aid, "no_value"),
                "attempt_id": aid,
                "outcome_class": "no_value",
                "counts_as_success": 0,
                "research_denominator": "included",
                "evidence_origin": "wq_brain",
                "decision_effect": "none",
                "simulation_status": "completed",
                "check_status": "failed",
                "correlation_status": "passed",
                "audit_status": "passed",
                "metrics": canonical_json(dict(GOOD_METRICS)),
                "checks": None,
                "classifier_version": CLASSIFIER_VERSION,
                "operational_evidence": "none",
            }
        )
        with real(root):
            yield

    monkeypatch.setattr(executor, "_single_instance", racing)
    with fresh_store() as store:
        box["store"] = store
        result = executor.reclassify_negative(
            store, aid, decided_by="维护者", note="补判"
        )
    assert result["outcome"] == "effective_negative"  # 按锁内那一行判，不是按旧快照拒
    with fresh_store() as store:
        assert (
            store.get_outcome(aid)["outcome_class"]
            == executor.OutcomeClass.EFFECTIVE_NEGATIVE
        )
    assert len(list((run_dir / "incidents").glob(f"{aid}-*.json"))) == 1


def test_reclassify_does_not_report_a_stale_no_outcome_as_fact(run_dir, monkeypatch):
    """第 13 轮 A 谱系 P2（臂一）：锁外读到「无 outcome」时，别把旧快照当事实报出来。

    臂一要现取平台原文，锁内确认需要而本次没取到时只能让人重跑——**这没变**；
    变的是**报什么**：旧写法断言「attempt 无 outcome」，而那一刻 outcome 已经在了
    （另一个进程刚分类完）。判据锁的就是这个诊断本身（评审 P2 说的正是「报了一个
    不成立的事实」），故断言落在文案上，并接一段「重跑即恢复」的正证。

    ⚠️ 只断文案还不够（第 14 轮 A 谱系 P3）：**若把锁外那次拒绝改写成同一句文案，
    这条判据照样绿**。故加「异常是否**穿过锁区**」的判据（第 15 轮 A 谱系 P3：只记
    「曾经拿到锁」骗得过「拿锁后又到锁外抛」的形态，记异常穿锁才骗不过）。
    文案管「报什么」，穿锁管「谁在报」。
    """
    aid, _ = _setup_completed_no_outcome(run_dir)
    real = executor._single_instance
    box: dict[str, Store] = {}
    calls = {"n": 0, "raised_while_holding_lock": False}

    @contextlib.contextmanager
    def racing(root):
        calls["n"] += 1
        if calls["n"] == 1:  # 只在有竞态的那一跑注入（第二跑是正证：重跑即恢复）
            box["store"].record_outcome(
                executor._operational_outcome_dict(
                    aid,
                    simulation_status=SimulationStatus.COMPLETED,
                    evidence="check_fetch_failed:ResponseContractError",
                    evidence_origin="wq_brain",
                    metrics=dict(GOOD_METRICS),
                )
            )
        with real(root):
            try:
                yield
            except BaseException:
                # 异常**穿过锁区**才算「结论产生在锁内」：拿锁后又在锁外抛的形态
                # 骗不过这条（只记「曾经拿到锁」则骗得过）
                calls["raised_while_holding_lock"] = True
                raise

    monkeypatch.setattr(executor, "_single_instance", racing)
    stub = Stub()
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="重跑本命令"),
    ):
        box["store"] = store
        executor.reclassify(store, client, aid, decided_by="维护者", note="第一跑")
    assert calls["raised_while_holding_lock"], (
        "异常必须是在持锁期间抛出的（锁外拒绝不会穿过锁区）"
    )
    assert not list((run_dir / "incidents").glob(f"{aid}-*"))  # 没写孤儿决议
    with fresh_store() as store:
        # 台账未改判（锁内那支 loud fail 发生在写决议与改台账之前）
        assert (
            store.get_outcome(aid)["outcome_class"]
            == executor.OutcomeClass.OPERATIONAL_ERROR
        )
    # 重跑即恢复：不再有竞态时走正常取证路径，一次到位
    stub2 = Stub()
    with fresh_store() as store, stub2.client() as client:
        result = executor.reclassify(
            store, client, aid, decided_by="维护者", note="重跑"
        )
    assert result["outcome"] == "pending"
    assert len(list((run_dir / "incidents").glob(f"{aid}-*.json"))) == 1


def test_reclassify_does_not_return_stale_already_after_a_late_promotion(
    run_dir, monkeypatch
):
    """第 13 轮 A 谱系 P2 的另一半：锁外读到「已是 pending」就返回 `already=True`，
    会被随后的**晋升**（pending → recognized_factor，confirm 触发）打脸——结论失真。

    这里模拟「确认在锁外那次读之后、拿锁之前落地」：结论必须取锁内所见
    （报「只可从 operational_error 改判（当前 recognized_factor）」），
    而不是回一句「已是 pending」。
    """
    aid, _ = _setup_operational_error_attempt(run_dir)
    stub = Stub()
    with fresh_store() as store, stub.client() as client:  # 先把它改判成 pending
        executor.reclassify(store, client, aid, decided_by="甲", note="先改判")
    real = executor._single_instance
    box: dict[str, Store] = {}

    @contextlib.contextmanager
    def racing(root):
        pending = box["store"].pending_outcome_by_alpha(stub.alpha)
        box["store"].confirm(
            {
                "confirmation_id": executor.confirmation_identity(
                    pending["outcome_id"], stub.alpha, "维护者", "核实认可"
                ),
                "outcome_id": pending["outcome_id"],
                "wq_alpha_id": stub.alpha,
                "confirmed_by": "维护者",
                "feedback": "核实认可",
                "evidence_ref": pending["obs_id"],
            }
        )
        with real(root):
            yield

    monkeypatch.setattr(executor, "_single_instance", racing)
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="只可从 operational_error 改判"),
    ):
        box["store"] = store
        executor.reclassify(store, client, aid, decided_by="乙", note="再来一次")


def test_reclassify_unsatisfiable_precheck_reports_its_reason_inside_the_lock(
    run_dir, monkeypatch
):
    """第 14 轮 A 谱系 P2 的可达那一半：钉死列真不达标的行。

    旧写法在**锁外**跑预检并 `raise`——那是拿一份没有权威性的读到结论。现在预检在
    锁外只当「要不要取证」的门（挂就不问平台），真实原因（DDL 契约 + 下一步指引）
    由锁内重跑预检报出。判据三层：文案仍是**预检的原因**（没退化成人人重跑）、
    平台**一次都没问**（门生效）、异常**穿过锁区**（**结论确实产生在锁内**——这一条
    才是与旧写法可区分的那个点：锁外 raise 根本到不了锁）。
    """
    aid, _ = _setup_pinned_columns_unfit_attempt(run_dir)
    real = executor._single_instance
    calls = {"raised_while_holding_lock": False}

    @contextlib.contextmanager
    def counting(root):
        with real(root):
            try:
                yield
            except BaseException:
                calls["raised_while_holding_lock"] = True
                raise

    monkeypatch.setattr(executor, "_single_instance", counting)
    stub = Stub()
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="DDL 契约"),
    ):
        executor.reclassify(store, client, aid, decided_by="维护者", note="试着改判")
    assert calls["raised_while_holding_lock"], (
        "结论必须在锁内产生（锁外预检 raise 到不了锁）"
    )
    assert stub.requests == 0, "预检挂了 ⇒ 平台一次都不该问（门生效）"
    assert not list((run_dir / "incidents").glob(f"{aid}-*"))  # 没写孤儿决议
    with fresh_store() as store:  # 台账未动
        assert (
            store.get_outcome(aid)["outcome_class"]
            == executor.OutcomeClass.OPERATIONAL_ERROR
        )


def test_reclassify_no_client_reports_the_real_reason_not_missing_credentials(
    run_dir, monkeypatch
):
    """第 15 轮 A 谱系 P2：钉死列不达标 + 没有凭据时，别报「补凭据后重跑」。

    补凭据救不了它（钉死列在终态下不可变，有凭据也过不了预检）——报那句等于让人
    照做一遍、再得同一句话。判据：报的是**预检的原因**（且文案里不许出现「补凭据」）、
    异常穿过锁区、一次都没写决议、台账未动。旧写法（凭据分支不跑预检）在此必红。
    """
    aid, _ = _setup_pinned_columns_unfit_attempt(run_dir)
    real = executor._single_instance
    calls = {"raised_while_holding_lock": False}

    @contextlib.contextmanager
    def counting(root):
        with real(root):
            try:
                yield
            except BaseException:
                calls["raised_while_holding_lock"] = True
                raise

    monkeypatch.setattr(executor, "_single_instance", counting)
    with (
        fresh_store() as store,
        pytest.raises(ValueError, match="DDL 契约") as excinfo,
    ):
        executor.reclassify(store, None, aid, decided_by="维护者", note="没有凭据")
    assert "补凭据" not in str(excinfo.value), "补凭据救不了钉死列——别把人支去白跑"
    assert calls["raised_while_holding_lock"]
    assert not list((run_dir / "incidents").glob(f"{aid}-*"))  # 没写孤儿决议
    with fresh_store() as store:  # 台账未动
        assert (
            store.get_outcome(aid)["outcome_class"]
            == executor.OutcomeClass.OPERATIONAL_ERROR
        )


def test_reclassify_negative_already_in_lock_reports_idempotent(run_dir, monkeypatch):
    """同上一族，臂二（fix one, audit all）：旧快照说「no_value」而别人刚判成
    effective_negative ⇒ 锁内干跑命中 0 行；现在锁内判「已在目标类」幂等返回。"""
    aid, _ = _setup_no_value_attempt(run_dir)
    real = executor._single_instance
    box: dict[str, Store] = {}

    @contextlib.contextmanager
    def racing(root):
        box["store"].reclassify_to_effective_negative(
            aid,
            decided_by="甲",
            note="先我一步",
            decision_effect=executor.EFFECTIVE_NEGATIVE_DECISION,
        )
        executor._write_incident(
            run_dir,
            aid,
            {
                "event": "human_reclassify",
                "from": "no_value",
                "to": "effective_negative",
                "decided_by": "甲",
                "note": "先我一步",
                "evidenced_at": "2026-09-17T00:00:00Z",
            },
        )
        with real(root):
            yield

    monkeypatch.setattr(executor, "_single_instance", racing)
    with fresh_store() as store:
        box["store"] = store
        result = executor.reclassify_negative(
            store, aid, decided_by="乙", note="我来晚了"
        )
    assert result["already"] is True
    assert result["reclassified_by"] == "甲"
    with fresh_store() as store:
        assert (
            store.get_outcome(aid)["outcome_class"]
            == executor.OutcomeClass.EFFECTIVE_NEGATIVE
        )
    assert len(list((run_dir / "incidents").glob(f"{aid}-*.json"))) == 1


def test_reclassify_fulfills_a_recorded_decision_with_no_client(run_dir):
    """第 11 轮 A 谱系 P1：凭据缺失不该挡住**在案决议**的兑现（executor 层）。

    在案决议自带全部平台原文（check_payload/两项门结论），故它不依赖平台
    当时可用——也就不该依赖这次进程有没有凭据。同 `resolve --lost` 的先例。
    """
    aid, _ = _setup_operational_error_attempt(run_dir)
    payload = {
        "event": "human_reclassify",
        "from": "operational_error",
        "old_operational_evidence": "check_fetch_failed:ResponseContractError",
        "to": "pending",
        "decided_by": "甲",
        "note": "平台核实全过",
        "alpha_id": "ALPHA-test-0001",
        "evidenced_at": "2026-09-17T00:00:00Z",
        "check_recomputed": "passed",
        "correlation_recomputed": "passed",
        "check_payload": list(ALL_PASS_CHECKS),
    }
    executor._write_incident(run_dir, aid, payload)
    with fresh_store() as store:
        result = executor.reclassify(
            store, None, aid, decided_by="乙", note="无凭据离线兑现"
        )
    assert result["outcome"] == "pending"
    assert result["reclassified_by"] == "甲"
    with fresh_store() as store:
        assert store.get_outcome(aid)["outcome_class"] == "pending"


def test_reclassify_without_client_and_without_recorded_decision_fails_loud(run_dir):
    """反向：无在案决议又无凭据 ⇒ loud fail 说清缺什么（而不是静静改判）。"""
    aid, _ = _setup_operational_error_attempt(run_dir)
    with (
        fresh_store() as store,
        pytest.raises(ValueError, match="没有可用的平台客户端"),
    ):
        executor.reclassify(store, None, aid, decided_by="乙", note="x")
    assert not list((run_dir / "incidents").glob(f"{aid}-*"))  # 无孤儿决议
    with fresh_store() as store:
        assert store.get_outcome(aid)["outcome_class"] == "operational_error"


def test_reclassify_cli_fulfills_a_recorded_decision_without_credentials(
    run_dir, monkeypatch, capsys
):
    """第 11 轮 A 谱系 P1 的 CLI 面：原先无条件 `_make_wq_client()`——没有凭据的
    人在进入 executor **之前**就失败了，而这条决议本可以脱离平台兑现。"""
    from afm.wq_client import WQError

    aid, _ = _setup_operational_error_attempt(run_dir)
    executor._write_incident(
        run_dir,
        aid,
        {
            "event": "human_reclassify",
            "from": "operational_error",
            "old_operational_evidence": "check_fetch_failed:ResponseContractError",
            "to": "pending",
            "decided_by": "甲",
            "note": "平台核实全过",
            "alpha_id": "ALPHA-test-0001",
            "evidenced_at": "2026-09-17T00:00:00Z",
            "check_recomputed": "passed",
            "correlation_recomputed": "passed",
            "check_payload": list(ALL_PASS_CHECKS),
        },
    )

    def no_credentials():
        raise WQError("凭据缺失")

    _patch_wq_client(monkeypatch, no_credentials)
    code, _ = run_cli("attempt", "reclassify", aid, "--by", "乙", "--note", "离线兑现")
    assert code == 0
    out = capsys.readouterr().out
    assert "沿用此前已写的决议，决议人 甲" in out  # 归因仍在案那位
    with fresh_store() as store:
        assert store.get_outcome(aid)["outcome_class"] == "pending"


def test_pending_replay_reports_a_missing_field_instead_of_keyerror(run_dir):
    """在案决议缺复述字段时 loud fail 出可读诊断（不是 KeyError）。

    这条决议不是本通道写下的（或文件被改过）——`_write_reclassify_decision_once`
    永远带全三项。宁可报「缺什么」，也不要让人对着 KeyError 猜。
    """
    aid, _ = _setup_operational_error_attempt(run_dir)
    executor._write_incident(
        run_dir,
        aid,
        {
            "event": "human_reclassify",
            "from": "operational_error",
            "to": "pending",
            "decided_by": "甲",
            "note": "无 check_payload 的残缺记录",
            "evidenced_at": "2026-09-17T00:00:00Z",
        },
    )
    stub = Stub()
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="缺复述所需的字段"),
    ):
        executor.reclassify(store, client, aid, decided_by="乙", note="重跑")
    assert stub.check_calls == 0
    assert stub.requests == 0  # 诊断是本地判出来的，没为它去问平台


def _raw_incident(run_dir, name: str, text: str):
    d = run_dir / "incidents"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(text, encoding="utf-8")


_HUMAN_RECLASSIFY_DOC = {
    "event": "human_reclassify",
    "from": "no_value",
    "to": "effective_negative",
    "decided_by": "维护者",
    "note": "G17 型",
    "evidenced_at": "2026-09-17T00:00:00Z",
}


def _seed_bad_incidents(run_dir, aid: str):
    """给 aid 铺四份「看着像、都不算」的决议文件（各案例独立 id，互不干扰）：

    ① 跨 attempt：id 为 `{aid}-1` 的那份有效决议，名字以 `{aid}-` 开头——
       旧的 `glob(f"{aid}-*.json")` 会把别人的决议算成本 attempt 的。
    ② 载荷残缺：名字与哈希都对，缺 decided_by/note。
    ③ 名字与内容不符：哈希自校验该拦下。
    ④ 来源类不符（`from: recognized_factor`）：名字哈希都对、字段也齐，
       但身份三元组的 from 对不上——只查 to 的写法会认下它（fail-open）。
    """
    good = executor.canonical_json(_HUMAN_RECLASSIFY_DOC)
    foreign = f"{aid}-1"
    _raw_incident(run_dir, executor._incident_name(foreign, good), good)
    partial = executor.canonical_json(
        {"event": "human_reclassify", "from": "no_value", "to": "effective_negative"}
    )
    _raw_incident(run_dir, executor._incident_name(aid, partial), partial)
    _raw_incident(run_dir, f"{aid}-{'c' * 16}.json", good)
    wrong_from = executor.canonical_json(
        _HUMAN_RECLASSIFY_DOC | {"from": "recognized_factor"}
    )
    _raw_incident(run_dir, executor._incident_name(aid, wrong_from), wrong_from)


def test_recorded_reclassify_decision_requires_intact_record(run_dir):
    """评审 P1/P2：去重闸只认「本 attempt 的、完整且未被改过的」决议。

    每条案例用独立 id，分别验：别人的决议不算我的、残缺载荷不算决议、
    名字与内容不符不算决议、来源类不符不算决议、完好记录才算。
    """
    for aid in ("ATT-a", "ATT-b", "ATT-c", "ATT-d"):
        _seed_bad_incidents(run_dir, aid)
        assert (
            executor._recorded_reclassify_decision(
                run_dir, aid, "no_value", "effective_negative"
            )
            is None
        )
        # 同向之外的方向同样不认（去重键含 to_class）
        assert (
            executor._recorded_reclassify_decision(
                run_dir, aid, "operational_error", "pending"
            )
            is None
        )

    aid_ok = "ATT-ok"
    good = executor.canonical_json(_HUMAN_RECLASSIFY_DOC)
    _raw_incident(run_dir, executor._incident_name(aid_ok, good), good)
    assert executor._recorded_reclassify_decision(
        run_dir, aid_ok, "no_value", "effective_negative"
    )
    assert (
        executor._recorded_reclassify_decision(
            run_dir, aid_ok, "operational_error", "pending"
        )
        is None
    )

    # 端到端：铺满四份坏文件后改判照常兑现，并写下自己的那份决议
    aid_nv, _ = _setup_no_value_attempt(run_dir)
    _seed_bad_incidents(run_dir, aid_nv)
    with fresh_store() as store:
        result = executor.reclassify_negative(
            store, aid_nv, decided_by="维护者", note="补判"
        )
    assert result["outcome"] == "effective_negative"
    assert executor._recorded_reclassify_decision(
        run_dir, aid_nv, "no_value", "effective_negative"
    )


def test_recorded_reclassify_decision_handles_glob_metachar_attempt_id(run_dir):
    """id 里带 glob 元字符也不再漏判（旧写法把它插值进 glob 模式，`*?[` 会变形）。"""
    aid = "ATT-we*ird[1]"
    assert executor._incident_belongs(f"{aid}-{'a' * 16}.json", aid)
    assert not executor._incident_belongs(f"{aid}-{'a' * 15}.json", aid)
    assert not executor._incident_belongs(f"{aid}-{'z' * 16}.json", aid)
    executor._write_incident(run_dir, aid, dict(_HUMAN_RECLASSIFY_DOC))
    assert executor._recorded_reclassify_decision(
        run_dir, aid, "no_value", "effective_negative"
    )


def test_recorded_reclassify_decision_requires_canonical_string_fields(run_dir):
    """去重闸只认「写入侧原样写下的、人决议字段真是字符串」的记录。

    ① 字段类型：`str(["x"]).strip()` 非空，于是列表/对象形态的 decided_by/note
       也能骗过闸门，台账照改——留下「有改判、无可靠人决议」的审计。
    ② 非规范 JSON：摘要从**规范化**文本算，缩进/空白变体与紧凑原文同一个名字，
       只比摘要就等于放过了「文件不是写入侧写下的那一份」。名字哈希对得上、
       字段也对得上，仅靠原文重序列化才拦得住。
    （重复键不必单列：解析后取末值，规范化文本随之改变，①之外的哈希自校验已拦。）
    """
    aid = "ATT-nonstr"
    text = executor.canonical_json(
        _HUMAN_RECLASSIFY_DOC | {"decided_by": ["维护者"], "note": {"r": "x"}}
    )
    _raw_incident(run_dir, executor._incident_name(aid, text), text)
    assert (
        executor._recorded_reclassify_decision(
            run_dir, aid, "no_value", "effective_negative"
        )
        is None
    )

    aid2 = "ATT-noncanon"
    good = executor.canonical_json(_HUMAN_RECLASSIFY_DOC)
    pretty = json.dumps(
        _HUMAN_RECLASSIFY_DOC, sort_keys=True, indent=2, ensure_ascii=False
    )
    assert pretty != good and json.loads(pretty) == json.loads(good)
    _raw_incident(run_dir, executor._incident_name(aid2, good), pretty)
    assert (
        executor._recorded_reclassify_decision(
            run_dir, aid2, "no_value", "effective_negative"
        )
        is None
    )

    # 同一份载荷按写入侧口径写下才是有效决议（对照，防上面两条把好记录也误杀）
    aid3 = "ATT-canon"
    _raw_incident(run_dir, executor._incident_name(aid3, good), good)
    assert executor._recorded_reclassify_decision(
        run_dir, aid3, "no_value", "effective_negative"
    )


@pytest.mark.parametrize("bad_id", ["../outside", "sub/dir", "/etc/afm-escape"])
def test_write_incident_refuses_attempt_id_escaping_incidents_dir(tmp_path, bad_id):
    """incident 落点必须恰在 incidents/ 内（结构性判据，不枚举坏字符）。

    storage 未约束 attempt_id 格式：`../outside` 写穿目录、`/etc/x` 因 pathlib
    的绝对路径替换语义直接改写挂载点、`a/b` 落到子目录——去重扫描只看顶层，
    永远找不到，于是「决议已写、改判未达」的重跑会不断产生新的外部文件。
    """
    root = tmp_path / "run"
    with pytest.raises(ValueError, match="incidents/ 之外"):
        executor._write_incident(root, bad_id, {"event": "human_reclassify"})
    assert not list(tmp_path.rglob("*.json"))  # 一个字节也没落盘


def test_write_incident_never_writes_through_a_symlink(run_dir, monkeypatch):
    """预置 symlink 不能把审计写到目录外，也不能让写入路径**跳过**发布（第 5/6 轮 P1）。

    三处入口各验一条，**每一条都必须命中「拒绝 symlink 本身」**——第 5 轮那版里
    ① 用的外部内容是别的文本，于是它命中的其实是逐字节比对，而不是 symlink 防线
    （第 6 轮两个谱系都点了这条：测试绿 ≠ 测到了要测的东西）。
    ① 落点被 symlink 占住、**外部目标内容恰等于 canonical payload** → 拒。这是最容易
       溜过去的形态：那时 `path.exists()`/`read_bytes()` 跟随 symlink 直接 return，
       `os.link` 根本不执行，审计文件就留在 incidents/ 之外（落点现在走 no-follow 出口）。
    ② 落点被 symlink 占住、内容不同 → 同一出口拒（不靠逐字节比对兜底）。
    ③ **临时名**被 symlink 占住 → `O_CREAT|O_EXCL|O_NOFOLLOW` 当场失败；旧写法
       `tmp.write_bytes(data)` 会顺着 symlink 把审计写到外部文件里。临时名本来随机
       （预置不可行），这里固定随机源把它变成可复现的攻击面。
    """
    incident_dir = run_dir / "incidents"
    incident_dir.mkdir(parents=True, exist_ok=True)

    # ① 外部目标内容 = 该 attempt 的 canonical payload（旧实现会在这一步静默 return）
    aid_same = "ATT-symlink-same"
    payload_same = dict(_HUMAN_RECLASSIFY_DOC)
    data_same = executor.canonical_json(payload_same)
    outside_same = run_dir.parent / "outside-same.json"
    outside_same.write_text(data_same, encoding="utf-8")
    link_same = incident_dir / executor._incident_name(aid_same, data_same)
    link_same.symlink_to(outside_same)
    with pytest.raises(ValueError, match="拒绝跟随 symlink"):
        executor._write_incident(run_dir, aid_same, payload_same)
    assert outside_same.read_text(encoding="utf-8") == data_same
    assert link_same.is_symlink()  # 没被顶掉成普通文件
    assert not [p for p in incident_dir.iterdir() if not p.is_symlink()], (
        "落点仍是 symlink 时不该真写出任何文件"
    )

    # ② 内容不同：同一出口拒
    outside = run_dir.parent / "outside.json"
    outside.write_text("外部文件原文", encoding="utf-8")
    aid = "ATT-symlink"
    payload = dict(_HUMAN_RECLASSIFY_DOC, note="第二个")
    link = incident_dir / executor._incident_name(aid, executor.canonical_json(payload))
    link.symlink_to(outside)
    with pytest.raises(ValueError, match="拒绝跟随 symlink"):
        executor._write_incident(run_dir, aid, payload)
    assert outside.read_text(encoding="utf-8") == "外部文件原文"

    monkeypatch.setattr(os, "urandom", lambda n: b"\x00" * n)
    outside2 = run_dir.parent / "outside2.json"
    outside2.write_text("外部文件原文2", encoding="utf-8")
    aid2 = "ATT-symlink-tmp"
    payload2 = dict(_HUMAN_RECLASSIFY_DOC, note="第二个")
    name2 = executor._incident_name(aid2, executor.canonical_json(payload2))
    tmp = incident_dir / f".{name2}.tmp-{os.getpid()}-{'00' * 4}"
    tmp.symlink_to(outside2)
    with pytest.raises(OSError) as excinfo:
        executor._write_incident(run_dir, aid2, payload2)
    # 实测是 O_EXCL 开火（symlink 也算「已存在」⇒ EEXIST），O_NOFOLLOW 在这个场景
    # 轮不到出手——第 7 轮评审 P2 点破的正是这一点：这条断言原先只写泛化 OSError，
    # 于是它到底测没测到 no-follow 根本看不出来。这里按事实断 EEXIST，并把
    # **这条测试真正拦得住的回归**写清楚：退回 `tmp.write_bytes(data)` 会跟随这个
    # symlink 把内容写进外部文件（下面的字节断言就是照妖镜）。
    assert excinfo.value.errno == errno.EEXIST
    assert outside2.read_text(encoding="utf-8") == "外部文件原文2"  # 没被写穿


def test_write_incident_refuses_a_published_symlink(run_dir, monkeypatch):
    """发布物**必须是常规文件**（第 17 轮：CI 在 Linux 上抓到的假阴性）。

    `os.link(symlink, dst)` 的行为**依平台而不同**——CI（Linux）实测**不跟随**源
    ⇒ 发布物是「那个 symlink 的硬链接」，读它跟随到底、拿到的是**外部文件的内容**；
    本机 macOS 实测**跟随**源 ⇒ 发布物是外部文件的硬链接。

    Linux 那条路上，`os.lstat(发布物)` 给的是 symlink 的 inode，而刚 unlink 的临时名
    释放的 inode 常被新 symlink **复用** ⇒ 与 `fstat(fd)` 相等 ⇒ 只比 inode 的核对
    会**放行**（CI 现场：written=223450 / symlink=223450 / outside=223449）。故加一条
    与平台无关的判据：发布物必须是常规文件。本判据断言**拒绝理由**（而不只是「拒绝了」）
    ——旧写法在 inode 不复用的平台上也会拒，只断「拒」就抓不住它。
    """
    incident_dir = run_dir / "incidents"
    incident_dir.mkdir(parents=True, exist_ok=True)
    outside = run_dir.parent / "outside-swapped.json"
    outside.write_text("外部内容", encoding="utf-8")

    def link_as_symlink(src, dst, **kw):
        # Linux 上 os.link 对 symlink 源的实况：发布物是 symlink 本身
        os.symlink(outside, dst)

    monkeypatch.setattr(executor.os, "link", link_as_symlink)
    with pytest.raises(ValueError, match="不是常规文件"):
        executor._write_incident(run_dir, "ATT-swap", dict(_HUMAN_RECLASSIFY_DOC))
    assert list(incident_dir.iterdir()) == [], "撤掉异常发布物 + 清掉临时名"
    assert outside.read_text(encoding="utf-8") == "外部内容"  # 外部文件一个字节没动


def test_write_incident_refuses_a_published_entry_that_is_not_the_inode_it_wrote(
    run_dir, monkeypatch
):
    """发布物必须是我们**写入的那个 inode**（第 7 轮评审 P1）——上一条的**另一半**。

    这条覆盖 macOS 那条路：`os.link` 跟随源 symlink ⇒ 发布物是**外部文件的常规硬链接**
    （类型检查放行，只有 inode 核对能拦）。两条判据缺一不可，故两条腿都显式构造，
    不依赖 `os.link` 在本机的行为（第 17 轮：平台相关的实况必须显式模拟，不能靠碰运气）。
    """
    incident_dir = run_dir / "incidents"
    incident_dir.mkdir(parents=True, exist_ok=True)
    outside = run_dir.parent / "outside-swapped.json"
    outside.write_text("外部内容", encoding="utf-8")
    real_link = os.link

    def swap_then_link(src, dst, **kw):
        pathlib.Path(src).unlink()  # 攻击者赢下这个窗口：临时名 → symlink
        pathlib.Path(src).symlink_to(outside)
        # macOS 上 os.link 跟随源 ⇒ 发布物是它指向的那个文件的硬链接
        return real_link(outside, dst, **kw)

    monkeypatch.setattr(executor.os, "link", swap_then_link)
    with pytest.raises(ValueError, match="不是本次写入的 inode"):
        executor._write_incident(run_dir, "ATT-swap", dict(_HUMAN_RECLASSIFY_DOC))
    assert list(incident_dir.iterdir()) == [], "撤掉异常发布物 + 清掉临时名"
    assert outside.read_text(encoding="utf-8") == "外部内容"  # 外部文件一个字节没动


def test_recorded_decision_does_not_follow_a_symlinked_incident(run_dir):
    """去重闸也不跟随 symlink：落点是 symlink 的记录不当有效决议用（第 6 轮 P1 的另一半）。

    写入侧拒了 symlink，读取侧若还认它，就会出现「台账没改、通道却报 already」——
    改判被一个目录外的文件静默占住，而那个文件还能被随时删改（审计链两头一起断）。
    载荷本身是完整且哈希自洽的合法决议，唯一不对的是它**不在 incidents/ 里**。
    """
    incident_dir = run_dir / "incidents"
    incident_dir.mkdir(parents=True, exist_ok=True)
    aid = "ATT-dedup-symlink"
    payload = dict(_HUMAN_RECLASSIFY_DOC)
    doc_text = executor.canonical_json(payload)
    outside = run_dir.parent / "outside-decision.json"
    outside.write_text(doc_text, encoding="utf-8")
    (incident_dir / executor._incident_name(aid, doc_text)).symlink_to(outside)

    assert (
        executor._recorded_reclassify_decision(
            run_dir, aid, "no_value", "effective_negative"
        )
        is None  # 不是有效决议 ⇒ 无人在案（旧版是 bool，见返回类型改名）
    )


def test_write_incident_leaves_no_temp_file_when_the_write_fails(run_dir, monkeypatch):
    """写入阶段失败也不能留下 .tmp-* 垃圾（第 6 轮两个谱系都点了这条）。

    旧版 finally 只挂在 `os.link` 上，覆盖不到 fdopen/写入/flush——磁盘满时每次
    失败积一个垃圾文件，而磁盘满正是最不该再添乱的时候。
    """
    incident_dir = run_dir / "incidents"
    incident_dir.mkdir(parents=True, exist_ok=True)

    class _NoSpace:
        def __init__(self, fh):
            self._fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._fh.close()
            return False

        def write(self, _data):
            raise OSError(28, "No space left on device")

    real_fdopen = os.fdopen
    monkeypatch.setattr(
        executor.os,
        "fdopen",
        lambda fd, *a, **kw: _NoSpace(real_fdopen(fd, *a, **kw)),
    )
    with pytest.raises(OSError, match="No space left"):
        executor._write_incident(run_dir, "ATT-enospc", dict(_HUMAN_RECLASSIFY_DOC))
    assert list(incident_dir.iterdir()) == [], "写入失败后不该留下临时文件"


def test_write_incident_closes_the_fd_when_fstat_fails(run_dir, monkeypatch):
    """open 成功但 fstat 失败：fd 要关、临时名要清（第 8 轮 A 谱系 P2）。

    `os.fstat` 原先落在清理 try 之外——它一抛，fd 归不了还留个 .tmp-*。
    此刻 fd 仍归我方（fdopen 尚未接手），所以它该和 fdopen 的失败走同一条路。
    """
    incident_dir = run_dir / "incidents"
    incident_dir.mkdir(parents=True, exist_ok=True)
    real_open, real_fstat = os.open, os.fstat
    opened: list[int] = []

    def tracking_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def exploding_fstat(fd):
        if opened and fd == opened[-1]:
            raise OSError(5, "Input/output error")
        return real_fstat(fd)

    monkeypatch.setattr(executor.os, "open", tracking_open)
    monkeypatch.setattr(executor.os, "fstat", exploding_fstat)
    with pytest.raises(OSError, match="Input/output error"):
        executor._write_incident(run_dir, "ATT-fstat", dict(_HUMAN_RECLASSIFY_DOC))
    assert list(incident_dir.iterdir()) == [], "fstat 失败后不该留下临时文件"
    with pytest.raises(OSError) as exc:
        real_fstat(opened[-1])  # 泄漏的 fd 会在这里活着——EBADF 才说明真关了
    assert exc.value.errno == errno.EBADF


@pytest.mark.parametrize(
    ("origin", "sim_status"),
    [("local_executor", "completed"), ("wq_brain", "not_completed")],
)
def test_reclassify_rejects_row_that_cannot_become_pending_before_writing_decision(
    run_dir, origin, sim_status
):
    """改判前置不过时，**先拒、不写决议**（codex 第 4 轮 P1）。

    op_error 是唯一豁免 pending 契约的类，于是能带着 local_executor（check 合约
    错误 / 孤儿补账 / resolved_lost）或 not_completed（simulation_error /
    poll_contract）落账；这类行改判后必然撞 DDL。若先写决议再撞库，就留下
    「决议已写、改判永不可达」，重跑还被去重闸判成已有决议——该通道永久卡死。
    """
    aid, _ = _setup_completed_no_outcome(run_dir)
    with fresh_store() as store:
        store.record_outcome(
            executor._operational_outcome_dict(
                aid,
                simulation_status=SimulationStatus(sim_status),
                evidence="simulation_error:INTERNAL_ERROR",
                evidence_origin=origin,
            )
        )
    stub = Stub()
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="不满足 DDL 契约"),
    ):
        executor.reclassify(store, client, aid, decided_by="维护者", note="试图改判")
    assert not list(
        (run_dir / "incidents").glob("*.json")
    )  # 无孤儿决议（本测试的要点）
    assert stub.check_calls == 0, "前置不过就不该白等一次平台取证"
    assert stub.requests == 0, "…也不该碰平台任何接口（含认证/metrics）"
    with fresh_store() as store:
        cls = store.conn.execute(
            "SELECT outcome_class FROM outcomes WHERE attempt_id = ?", (aid,)
        ).fetchone()["outcome_class"]
    assert cls == "operational_error"  # 台账未被触碰


@pytest.mark.parametrize("arm", ["pending", "effective_negative"])
def test_decision_is_written_only_after_the_database_admits_the_reclassify(
    run_dir, monkeypatch, arm
):
    """顺序钉：**干跑（可达性证明）必须先于写决议**，两条臂同规。

    评审连四轮都在「决议已写、改判未达」这一族上找洞（孤儿决议 + 重跑被去重闸挡住
    ⇒ 通道永久卡死）。人话判据（钉死列/完成态/观测/分母）谁都可能漏一格，故最后一
    道闸交给数据库自己：决议一写就该必达。让干跑失败 ⇒ incidents/ 必须为空。
    """
    from afm.storage import Store

    if arm == "pending":
        aid, _ = _setup_operational_error_attempt(run_dir)
        call = lambda store, client: executor.reclassify(
            store, client, aid, decided_by="维护者", note="干跑注入"
        )
    else:
        aid, _ = _setup_no_value_attempt(run_dir)
        call = lambda store, client: executor.reclassify_negative(
            store, aid, decided_by="维护者", note="干跑注入"
        )

    def refuse(self, attempt_id, **_kwargs):
        raise ValueError("干跑失败（测试注入）")

    monkeypatch.setattr(
        Store,
        "assert_reclassify_to_effective_negative_reachable"
        if arm == "effective_negative"
        else "assert_reclassify_to_pending_reachable",
        refuse,
    )
    stub = Stub()
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="干跑失败"),
    ):
        call(store, client)
    assert not list((run_dir / "incidents").glob("*.json"))  # 决议未落，无孤儿


def test_reclassify_negative_holds_single_instance_lock(run_dir):
    """评审 P2：「查旧决议 → 写决议 → 改台账」三段在同一把单实例锁里。

    自持 flock 时改判必须 loud fail（否则并发两进程各写一份决议、只兑现一份）。
    锁按 open-file-description 生效，故同进程内另开一次也会挡住——这正是本测试
    能在单进程里验锁的原因；释放后同一命令正常跑通。
    """
    aid, _ = _setup_no_value_attempt(run_dir)
    with (
        executor._single_instance(run_dir),
        fresh_store() as store,
        pytest.raises(ValueError, match="另一 afm 实例"),
    ):
        executor.reclassify_negative(store, aid, decided_by="维护者", note="并发")
    assert not list((run_dir / "incidents").glob("*.json"))  # 被拒时未留下任何决议
    with fresh_store() as store:
        result = executor.reclassify_negative(
            store, aid, decided_by="维护者", note="重试"
        )
    assert result["outcome"] == "effective_negative"


def test_reclassify_negative_rejects_duplicate_alpha_without_orphan(run_dir):
    """P1 修复钉：duplicate_alpha 的 failed attempt（无观测行）也能落 no_value——
    改判必须先过台账前置预检再写决议，否则 incidents/ 留下从未兑现的孤儿决议
    且重试累积（payload 带 evidenced_at，内容寻址哈希不同）。"""
    pid, _gid = setup_ledger(run_dir)
    with fresh_store() as store:
        store.create_attempt("ATT-dup", pid, "idem-dup")
        store.start_submission("ATT-dup")
        store.set_attempt_status(
            "ATT-dup",
            AttemptStatus.SUBMITTED,
            expected=AttemptStatus.SUBMITTING,
            remote_location="https://api.worldquantbrain.com/simulations/ATT-dup",
        )
        oid = observation_id(b"dup-obs")
        store.close_duplicate_alpha(
            "ATT-dup",
            expected=AttemptStatus.SUBMITTED,
            holder="ALPHA-holder",
            obs_id=oid,
            outcome={
                "outcome_id": _outcome_identity("ATT-dup", "no_value"),
                "attempt_id": "ATT-dup",
                "outcome_class": "no_value",
                "counts_as_success": 0,
                "research_denominator": "included",
                "evidence_origin": "wq_brain",
                "decision_effect": "none",
                "simulation_status": "completed",
                "check_status": "not_run",
                "correlation_status": "not_run",
                "audit_status": "passed",
                "metrics": None,
                "checks": None,
                "classifier_version": CLASSIFIER_VERSION,
            },
        )
    with (
        fresh_store() as store,
        pytest.raises(ValueError, match="观测行在"),
    ):
        executor.reclassify_negative(
            store, "ATT-dup", decided_by="维护者", note="不应留孤儿决议"
        )
    # 前置预检先于决议：incidents/ 无该 attempt 的任何决议文件
    assert not list((run_dir / "incidents").glob("ATT-dup-*.json"))
    with fresh_store() as store:
        cls = store.conn.execute(
            "SELECT outcome_class FROM outcomes WHERE attempt_id = 'ATT-dup'"
        ).fetchone()["outcome_class"]
    assert cls == "no_value"  # 拒改判且 outcome 不动


def test_reclassify_cli_pending_end_to_end(run_dir, monkeypatch):
    """CLI `--to pending` 端到端（第三轮评审 P0 回归钉）。

    加 `--to` 分支时把 `client` 位置参数漏掉了（`store, args.attempt_id, ...`），
    `args.attempt_id` 落到 `client` 形参上、`attempt_id` 无值 ⇒ **op_error→pending
    改判路径整条抛 TypeError**。766 条测试全绿也没拦住：既有 CLI 测试只验 argparse
    （`--to bogus` 被拒 + `--help` 文案），真正调用 `args.func(args)` 的路径没人走。
    本测试补的正是那一格：走真 CLI 入口 + 真 stub 平台，断言改判落地。
    """
    from afm import cli

    aid, _ = _setup_operational_error_attempt(run_dir)
    stub = Stub()
    _patch_wq_client(monkeypatch, stub.client)

    args = cli.build_parser().parse_args(
        [
            "attempt",
            "reclassify",
            aid,
            "--to",
            "pending",
            "--by",
            "维护者",
            "--note",
            "核实通过",
        ]
    )
    assert args.func(args) == 0
    with fresh_store() as store:
        row = store.conn.execute(
            "SELECT outcome_class, decision_effect FROM outcomes WHERE attempt_id = ?",
            (aid,),
        ).fetchone()
    assert row["outcome_class"] == "pending"
    assert row["decision_effect"] == "await_platform_confirmation"
    assert stub.check_calls >= 1  # 真走了平台取证（而非绕过 client）


def test_reclassify_cli_effective_negative_end_to_end(run_dir):
    """CLI `--to effective_negative` 端到端：不触网（凭据缺失也必须能跑通）。

    反向钉住「negative 路径不构造 WQ 客户端」：若哪天有人把 `_make_wq_client`
    提到分支外，本测试会在无凭据环境下失败。
    """
    from afm import cli

    aid, _ = _setup_no_value_attempt(run_dir)
    args = cli.build_parser().parse_args(
        [
            "attempt",
            "reclassify",
            aid,
            "--to",
            "effective_negative",
            "--by",
            "维护者",
            "--note",
            "G17 型：三判据满足",
        ]
    )
    assert args.func(args) == 0
    with fresh_store() as store:
        row = store.conn.execute(
            "SELECT outcome_class, decision_effect FROM outcomes WHERE attempt_id = ?",
            (aid,),
        ).fetchone()
    assert row["outcome_class"] == "effective_negative"
    assert row["decision_effect"] == "block_resubmission"


def test_reclassify_cli_reports_the_decider_on_record_not_the_one_rerunning(
    run_dir, capsys
):
    """重跑兑现时 CLI 报的是**在案决议的撰写人**，不是本次执行者（codex 第 9 轮 P2）。

    两人先后上手（甲的决议没兑现、乙重跑）时报乙，就是把别人的决议记到乙头上——
    维护者据此追责会追错人。同一次里也不该再说「本次决议已入 incidents」：没写。
    """
    from afm import cli

    aid, _ = _setup_no_value_attempt(run_dir)
    executor._write_incident(
        run_dir,
        aid,
        {
            "event": "human_reclassify",
            "from": "no_value",
            "to": "effective_negative",
            "decided_by": "甲",
            "note": "第一次决议（未兑现）",
            "evidenced_at": "2026-09-17T00:00:00Z",
        },
    )
    args = cli.build_parser().parse_args(
        [
            "attempt",
            "reclassify",
            aid,
            "--to",
            "effective_negative",
            "--by",
            "乙",
            "--note",
            "重跑兑现",
        ]
    )
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert "决议人 甲" in out
    assert "乙" not in out
    assert "本次未新增留痕" in out


def test_reclassify_cli_to_flag_parsing():
    """CLI：--to 默认 pending；有效选项两值；无效值被 argparse 拒（不进 store）。"""
    base = [sys.executable, "-m", "afm", "attempt", "reclassify", "ATT-x"]
    env = {**os.environ, "PYTHONPATH": str(REPO / "src")}

    def run(*extra):
        return subprocess.run(
            check=False,
            args=[*base, *extra],
            cwd=REPO,
            capture_output=True,
            text=True,
            env=env,
        )

    bad = run("--to", "bogus", "--by", "维护者", "--note", "n")
    assert bad.returncode == 2
    assert "invalid choice" in bad.stderr
    help_out = run("--help")
    assert help_out.returncode == 0
    assert "effective_negative" in help_out.stdout
    # 空白留痕在 CLI 这一层早拒（三处调用里的第一处）：退出码 2、文案来自唯一实现
    blank = run("--by", "  ", "--note", "")
    assert blank.returncode == 2
    assert "人决议必须留痕" in blank.stderr


# ---- issue #22：check 补档（拍板 B+：维持分类 + 增强取证） ----


def _setup_completed_no_outcome(run_dir, *, gates: dict | None = None):
    """直构 completed + 有效观测、无 outcome 的 attempt（classify_attempt
    的输入态；观测带真实指标——classify 会读它落账）。gates 透传
    setup_ledger（默认 min_sharpe=1.0，GOOD_METRICS 全过）。"""
    pid, _ = setup_ledger(run_dir, gates=gates)
    aid = executor.attempt_identity(pid, 1)
    with fresh_store() as store:
        store.create_attempt(aid, pid, executor.idempotency_key(pid, 1))
        store.start_submission(aid)
        store.set_attempt_status(
            aid,
            AttemptStatus.SUBMITTED,
            expected=AttemptStatus.SUBMITTING,
            remote_location=f"{STUB_BASE}/simulations/sim-1",
        )
        obs_doc = canonical_json(
            {
                # 贴近生产观测形态（poll 响应 + 指标）：classify 现契约只查
                # alpha_metrics，但 fixture 不缺键——防未来生产形态变化静默通过
                "simulation": {
                    "id": "sim-1",
                    "status": "COMPLETE",
                    "alpha": "ALPHA-test-0001",
                },
                "alpha_metrics": dict(GOOD_METRICS),
            }
        )
        obs_id = observation_id(obs_doc.encode("utf-8"))  # 内容寻址：classify 会校验
        obs_path = run_dir / "observations" / f"{obs_id}.json"
        obs_path.parent.mkdir(parents=True, exist_ok=True)
        obs_path.write_bytes(obs_doc.encode("utf-8") + b"\n")  # 尾换行不参与身份
        store.complete_with_observation(
            aid,
            obs_id,
            str(obs_path),
            wq_alpha_id="ALPHA-test-0001",
            simulation_id="sim-1",
        )
    return aid, pid


def test_classify_sc_pending_evidence_carries_shape(run_dir):
    """issue #22 两发形态复现 + issue #26 取证即回：SELF_CORRELATION 恒
    PENDING——分类维持 operational_error（拍板 B+：pending=三门全过纪律
    不动），evidence 带 self_corr_pending 形态——可辨别懒计算队列，非契约
    真故障。#26 起不再等满 300s：单次 GET 取证即回当场落账。"""
    aid, _ = _setup_completed_no_outcome(run_dir)
    stub = Stub()
    stub.checks = [
        {"name": "LOW_SHARPE", "result": "PASS"},
        {"name": "SELF_CORRELATION", "result": "PENDING"},
    ]
    with fresh_store() as store, stub.client() as client:
        result = executor.classify_attempt(store, client, aid, run_dir, fetch_timeout=6)
    assert result["outcome"] == "operational_error"
    # fetch_timeout=6 下等满会 sleep 后二次 GET（poll_interval=5）；1 次 GET
    # 才证明 #26 取证即回（原为等满超时才落账）
    assert stub.check_calls == 1
    with fresh_store() as store:
        outcome = store.get_outcome(aid)
        assert (
            outcome["operational_evidence"]
            == "check_fetch_failed:CheckNotReadyError:self_corr_pending"
        )
        assert outcome["research_denominator"] == "excluded"
        # 指标照带（#23 B 视图的分母口径不受影响）
        assert json.loads(outcome["metrics"])["sharpe"] == GOOD_METRICS["sharpe"]


# ---- issue #26：classify 先取证再分流（sc PENDING 不绑架整包） ----


def test_classify_sc_pending_with_other_fail_collects_no_value(run_dir):
    """issue #26 主形态（两发当晚实况 KPOzNwA8/883JVzvm）：sc PENDING +
    LOW_SHARPE/LOW_FITNESS FAIL——注定不过线，当场收案 no_value：checks
    原文（含 sc PENDING 项）进账、INCLUDED；取证即回不等满 300s。"""
    aid, _ = _setup_completed_no_outcome(run_dir)
    stub = Stub()
    stub.checks = [
        {"name": "LOW_SHARPE", "result": "FAIL", "limit": 1.25, "value": 0.54},
        {"name": "LOW_FITNESS", "result": "FAIL", "limit": 1.0, "value": 0.31},
        {"name": "SELF_CORRELATION", "result": "PENDING"},
    ]
    with fresh_store() as store, stub.client() as client:
        result = executor.classify_attempt(store, client, aid, run_dir, fetch_timeout=6)
    assert result["outcome"] == "no_value"
    # fetch_timeout=6 下等满会二次 GET；1 次 GET 证明取证即回不等满 300s
    assert stub.check_calls == 1
    with fresh_store() as store:
        outcome = store.get_outcome(aid)
        assert outcome["outcome_class"] == "no_value"
        assert outcome["research_denominator"] == "included"
        assert outcome["decision_effect"] == "none"
        # checks 原文进账：FAIL 项 + sc PENDING 项都在
        checks = json.loads(outcome["checks"])
        assert {c["name"]: c["result"] for c in checks} == {
            "LOW_SHARPE": "FAIL",
            "LOW_FITNESS": "FAIL",
            "SELF_CORRELATION": "PENDING",
        }
        assert outcome["check_status"] == "failed"  # 其余项重算
        assert outcome["correlation_status"] == "not_run"  # sc 无结论
        # 指标照带（#23 B 视图分母）；no_value 行非运行故障，evidence 恒占位
        # 'none'（DDL CHECK：非 operational_error 行不许带真运行证据）
        assert json.loads(outcome["metrics"])["sharpe"] == GOOD_METRICS["sharpe"]
        assert outcome["operational_evidence"] == "none"


def test_classify_sc_pending_rest_pass_gates_fail_collects_no_value(run_dir):
    """#26 分流边界：sc PENDING + 其余 check 全过但本地 gates 不过——同样
    注定过不了线，决策表 no_value 分支（含 not gates_ok）自然接管收案，
    不进 operational_error 排队。"""
    aid, _ = _setup_completed_no_outcome(
        run_dir,
        gates={"min_sharpe": 2.0},  # GOOD_METRICS 1.72 < 2.0 → 不过
    )
    stub = Stub()
    stub.checks = [
        {"name": "LOW_SHARPE", "result": "PASS", "limit": 1.25, "value": 1.72},
        {"name": "SELF_CORRELATION", "result": "PENDING"},
    ]
    with fresh_store() as store, stub.client() as client:
        result = executor.classify_attempt(
            store, client, aid, run_dir, fetch_timeout=0.2
        )
    assert result["outcome"] == "no_value"
    with fresh_store() as store:
        outcome = store.get_outcome(aid)
        assert outcome["research_denominator"] == "included"
        assert outcome["check_status"] == "passed"
        assert outcome["correlation_status"] == "not_run"


def test_classify_sc_pending_only_item_stays_operational(run_dir):
    """#26 分流边界：checks 只有 sc 一项且 PENDING——其余无项可算
    （not_run），全无线索可收案，照旧 operational_error 排队
    （evidence 带 self_corr_pending 形态，等 reclassify 人决议恢复）。"""
    aid, _ = _setup_completed_no_outcome(run_dir)
    stub = Stub()
    stub.checks = [{"name": "SELF_CORRELATION", "result": "PENDING"}]
    with fresh_store() as store, stub.client() as client:
        result = executor.classify_attempt(
            store, client, aid, run_dir, fetch_timeout=0.2
        )
    assert result["outcome"] == "operational_error"
    with fresh_store() as store:
        outcome = store.get_outcome(aid)
        assert (
            outcome["operational_evidence"]
            == "check_fetch_failed:CheckNotReadyError:self_corr_pending"
        )


def test_classify_sc_pending_other_contract_drift_stays_operational(run_dir):
    """#26 分流红线：sc PENDING + 其余项契约漂移（未知 result）——不可信
    输入不洗成 no_value，照 check_contract 形态落 operational_error
    （与全量路径的漂移收口同形）。"""
    aid, _ = _setup_completed_no_outcome(run_dir)
    stub = Stub()
    stub.checks = [
        {"name": "LOW_SHARPE", "result": "WEIRD"},
        {"name": "SELF_CORRELATION", "result": "PENDING"},
    ]
    with fresh_store() as store, stub.client() as client:
        result = executor.classify_attempt(
            store, client, aid, run_dir, fetch_timeout=0.2
        )
    assert result["outcome"] == "operational_error"
    with fresh_store() as store:
        outcome = store.get_outcome(aid)
        assert outcome["operational_evidence"].startswith("check_contract:")


def test_reclassify_rejects_no_value_collected_under_issue26(run_dir):
    """#26 防倒退：分流收案的 no_value 行不可经 reclassify 洗回 pending——
    「只可从 operational_error 改判」守卫覆盖本形态（no_value 是可信终态，
    分母内，不在人决议恢复通道）。"""
    aid, _ = _setup_completed_no_outcome(run_dir)
    stub = Stub()
    stub.checks = [
        {"name": "LOW_SHARPE", "result": "FAIL", "limit": 1.25, "value": 0.54},
        {"name": "SELF_CORRELATION", "result": "PENDING"},
    ]
    with fresh_store() as store, stub.client() as client:
        executor.classify_attempt(store, client, aid, run_dir, fetch_timeout=0.2)
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="只可从 operational_error 改判"),
    ):
        executor.reclassify(
            store, client, aid, decided_by="维护者", note="x", fetch_timeout=0.2
        )


def test_classify_sc_pending_structured_limit_stays_operational(run_dir):
    """boundary B1（次级形态）：sc PENDING 项自身 limit 是结构化值（可夹带
    平台私有表达式）——剔 sc 重算的分流路径不得让 sc 项豁免「只收有限数值
    标量」规则，照 check_contract 收口、checks 不入账。"""
    aid, _ = _setup_completed_no_outcome(run_dir)
    stub = Stub()
    stub.checks = [
        {"name": "LOW_SHARPE", "result": "PASS", "limit": 1.25, "value": 1.72},
        {"name": "SELF_CORRELATION", "result": "PENDING", "limit": {"a": 1}},
    ]
    with fresh_store() as store, stub.client() as client:
        result = executor.classify_attempt(
            store, client, aid, run_dir, fetch_timeout=0.2
        )
    assert result["outcome"] == "operational_error"
    with fresh_store() as store:
        outcome = store.get_outcome(aid)
        assert outcome["operational_evidence"].startswith("check_contract:")
        assert outcome["checks"] is None  # 坏 checks 不入账


def test_classify_sc_pending_overflow_limit_rejected_at_parse(run_dir):
    """boundary B1 核验（inf 主形态为误报，此测试钉住真防线）：sc PENDING
    项 limit=1e999——JSON 合法数形溢出，parse_constant 管不到，但
    identity.strict_json_loads 的 parse_float=_finite_float 在解析层即拒
    （既有纵深防线），到不了分类。端到端钉住：非有限值进不了落账、attempt
    不卡死。结构化值（dict/list）形态穿得过解析层，由
    test_classify_sc_pending_structured_limit_stays_operational 钉。"""
    aid, _ = _setup_completed_no_outcome(run_dir)

    class RawOverflowStub(Stub):
        # json= 参数构造不出 1e999（httpx 序列化 inf 成 Infinity 常量，会被
        # parse_constant 拒）——必须原文构造数字字面量
        def handler(self, request):
            if re.fullmatch(r"/alphas/([^/]+)/check", request.url.path):
                self.check_calls += 1
                return httpx.Response(
                    200,
                    content=(
                        b'{"is":{"checks":['
                        b'{"name":"LOW_SHARPE","result":"PASS","limit":1.25,'
                        b'"value":1.72},'
                        b'{"name":"SELF_CORRELATION","result":"PENDING",'
                        b'"limit":1e999}]}}'
                    ),
                )
            return super().handler(request)

    stub = RawOverflowStub()
    with fresh_store() as store, stub.client() as client:
        result = executor.classify_attempt(
            store, client, aid, run_dir, fetch_timeout=0.2
        )
    assert result["outcome"] == "operational_error"
    with fresh_store() as store:
        outcome = store.get_outcome(aid)
        assert (
            outcome["operational_evidence"]
            == "check_fetch_failed:ResponseContractError"
        )
        assert outcome["checks"] is None


def _assert_duplicate_self_corr_rejected(run_dir, checks):
    aid, _ = _setup_completed_no_outcome(run_dir)
    stub = Stub()
    stub.checks = checks
    with fresh_store() as store, stub.client() as client:
        result = executor.classify_attempt(
            store, client, aid, run_dir, fetch_timeout=0.2
        )
    assert result["outcome"] == "operational_error"
    with fresh_store() as store:
        outcome = store.get_outcome(aid)
        assert "重名" in outcome["operational_evidence"]


def test_classify_duplicate_self_corr_pending_first_rejected(run_dir):
    """boundary B2 主形态：重名双 SELF_CORRELATION（#1 PENDING + #2 FAIL）——
    重名护栏若只看剔 sc 后的 rest 就漏掉，同数据两分类、#2 的真实 FAIL
    否定证据被洗进 no_value。修复后一律 check_contract 重名拒。"""
    _assert_duplicate_self_corr_rejected(
        run_dir,
        [
            {"name": "SELF_CORRELATION", "result": "PENDING"},
            {
                "name": "SELF_CORRELATION",
                "result": "FAIL",
                "limit": 0.7,
                "value": 0.9,
            },
        ],
    )


def test_classify_duplicate_self_corr_fail_first_rejected(run_dir):
    """boundary B2 反序（FAIL 在前）：原先走全量路径已拒——钉住不回退。"""
    _assert_duplicate_self_corr_rejected(
        run_dir,
        [
            {
                "name": "SELF_CORRELATION",
                "result": "FAIL",
                "limit": 0.7,
                "value": 0.9,
            },
            {"name": "SELF_CORRELATION", "result": "PENDING"},
        ],
    )


def test_reclassify_duplicate_self_corr_reports_drift_with_sc_hint(run_dir):
    """B2 的 reclassify 侧：重名双 sc 且首个 PENDING——快速拒照旧带「等 sc」
    指引，但并列报出重名漂移（漂移报不顶替指引，两者都在）。"""
    aid, _ = _setup_operational_error_attempt(run_dir)
    stub = Stub()
    stub.checks = [
        {"name": "SELF_CORRELATION", "result": "PENDING"},
        {"name": "SELF_CORRELATION", "result": "FAIL", "limit": 0.7, "value": 0.9},
    ]
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="懒计算队列.*重名"),
    ):
        executor.reclassify(
            store, client, aid, decided_by="维护者", note="x", fetch_timeout=0.2
        )


def test_classify_other_not_ready_evidence_carries_shape(run_dir):
    """其余未就绪形态（202 恒未出结论）等满——同样落 operational_error，
    evidence 带 accepted_202 形态（issue #5 语义不动，形态可辨别）。"""
    aid, _ = _setup_completed_no_outcome(run_dir)

    class Always202Stub(Stub):
        def handler(self, request):
            if re.fullmatch(r"/alphas/([^/]+)/check", request.url.path):
                return httpx.Response(202, headers={"Retry-After": "0.02"})
            return super().handler(request)

    stub = Always202Stub()
    with fresh_store() as store, stub.client() as client:
        result = executor.classify_attempt(
            store, client, aid, run_dir, fetch_timeout=0.2
        )
    assert result["outcome"] == "operational_error"
    with fresh_store() as store:
        outcome = store.get_outcome(aid)
        assert (
            outcome["operational_evidence"]
            == "check_fetch_failed:CheckNotReadyError:accepted_202"
        )


def test_reclassify_sc_pending_fast_rejects(run_dir):
    """issue #22（拍板 B+）：sc 仍在懒计算队列——取证即回不等满 300s，
    sc 无结论不改判；错误信息带其余项重算状态（帮判断是否只差 sc）。"""
    aid, _ = _setup_operational_error_attempt(run_dir)
    stub = Stub()
    stub.checks = [
        {"name": "PARENTHETICAL", "result": "PASS", "limit": 1, "value": 1},
        {"name": "LOW_SHARPE", "result": "PASS", "limit": 1.25, "value": 1.72},
        {"name": "SELF_CORRELATION", "result": "PENDING"},
    ]
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="懒计算队列") as exc_info,
    ):
        executor.reclassify(
            store, client, aid, decided_by="维护者", note="x", fetch_timeout=1
        )
    assert "passed" in str(exc_info.value)  # 其余项状态随错误信息走
    # 指引不得指向已证伪的动作（#127）：旧文案「维护者网页触发后等 sc 出结论」
    # 已被 2026-09-19 实证推翻——平台只在提交后计算 sc，未提交的 alpha
    # 等多久都不会出值。不断这条，指引被改回去测试照样绿。
    msg = str(exc_info.value)
    assert "平台只在提交后计算 sc" in msg
    assert "网页触发" not in msg
    assert stub.check_calls == 1  # 取证即回：单次 GET，无等待轮询
    assert not list((run_dir / "incidents").glob(f"{aid}-*"))  # 拒不写决议
    with fresh_store() as store:
        outcome = store.get_outcome(aid)
        assert outcome["outcome_class"] == "operational_error"  # 改判未发生


def test_reclassify_sc_pending_other_fail_also_rejects(run_dir):
    """sc PENDING 且其余项有 FAIL——同样拒（sc 无结论是首要拒因，
    其余项 FAIL 状态也进信息）。"""
    aid, _ = _setup_operational_error_attempt(run_dir)
    stub = Stub()
    stub.checks = [
        {"name": "LOW_SHARPE", "result": "FAIL", "limit": 1.25, "value": 0.9},
        {"name": "SELF_CORRELATION", "result": "PENDING"},
    ]
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="懒计算队列.*failed"),
    ):
        executor.reclassify(store, client, aid, decided_by="维护者", note="x")


def test_reclassify_sc_fail_still_rejected(run_dir):
    """sc 出 FAIL：不在本通道（effective_negative 归位另开 issue）——仍拒。"""
    aid, _ = _setup_operational_error_attempt(run_dir)
    stub = Stub()
    stub.checks = [
        {"name": "PARENTHETICAL", "result": "PASS", "limit": 1, "value": 1},
        {"name": "SELF_CORRELATION", "result": "FAIL", "limit": 0.7, "value": 0.9},
    ]
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="未全过|没有证据"),
    ):
        executor.reclassify(store, client, aid, decided_by="维护者", note="x")


def test_classify_empty_checks_closes_operational(run_dir):
    """boundary 审计 P1（预先存在，随 issue #22 修）：checks 空列表 → 决策表
    else 归 operational_error，但落账 dict 缺 operational_evidence 会在
    storage 插入时炸 ValueError——attempt 永卡 completed 无 outcome、resume
    每轮重炸的死循环。修复后带 checks_incomplete 证据正常收口。"""
    aid, _ = _setup_completed_no_outcome(run_dir)
    stub = Stub()
    stub.checks = []
    with fresh_store() as store, stub.client() as client:
        result = executor.classify_attempt(
            store, client, aid, run_dir, fetch_timeout=0.2
        )
    assert result["outcome"] == "operational_error"
    with fresh_store() as store:
        outcome = store.get_outcome(aid)
        assert outcome["operational_evidence"].startswith("checks_incomplete:")
        assert outcome["check_status"] == "not_run"


def test_classify_missing_self_corr_closes_operational(run_dir):
    """同上 P1 的第二形态：checks 缺 SELF_CORRELATION 项且其余全 PASS、
    gates 过——not_run 归 operational_error，同样必须带证据收口不炸。"""
    aid, _ = _setup_completed_no_outcome(run_dir)
    stub = Stub()
    stub.checks = [
        {"name": "PARENTHETICAL", "result": "PASS", "limit": 1, "value": 1},
        {"name": "LOW_SHARPE", "result": "PASS", "limit": 1.25, "value": 1.72},
    ]
    with fresh_store() as store, stub.client() as client:
        result = executor.classify_attempt(
            store, client, aid, run_dir, fetch_timeout=0.2
        )
    assert result["outcome"] == "operational_error"
    with fresh_store() as store:
        outcome = store.get_outcome(aid)
        assert outcome["operational_evidence"].startswith("checks_incomplete:")
        assert outcome["correlation_status"] == "not_run"


def test_reclassify_unclassified_attempt_rejected_early(run_dir):
    """concurrency P3-1：对无 outcome 的行错跑 reclassify——fetch 前早拒，
    不发 GET、不写误导性 incident（from: operational_error）。"""
    aid, _ = _setup_completed_no_outcome(run_dir)
    stub = Stub()
    with (
        fresh_store() as store,
        stub.client() as client,
        pytest.raises(ValueError, match="无 outcome"),
    ):
        executor.reclassify(
            store, client, aid, decided_by="维护者", note="x", fetch_timeout=1
        )
    assert stub.check_calls == 0  # 早拒：未发取证 GET
    assert stub.requests == 0  # …也没碰平台任何接口
    assert not list((run_dir / "incidents").glob(f"{aid}-*"))  # 未写 incident


# --- issue #100：同源 symlink 加固（调用点各一条防真空守卫）---


def test_archive_publish_never_writes_through_a_symlinked_temp_name(
    tmp_path, monkeypatch
):
    """临时名被预置 symlink ⇒ 不写穿——证明本处的**写入侧**也走 `safeio`（第 1 轮 P2）。

    上一条 patch 的是 `os.link`，只压到**发布侧**。本条压写入侧：固定随机源把
    临时名变成**可复现的攻击面**，字节断言是照妖镜。
    """
    target = tmp_path / "factors" / "001_wq-alpha-TEST.md"
    target.parent.mkdir(parents=True)
    outside = tmp_path / "outside.md"
    outside.write_text("外部文件原文", encoding="utf-8")
    monkeypatch.setattr(os, "urandom", lambda n: b"\x00" * n)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}-{'00' * 4}")
    tmp.symlink_to(outside)

    with pytest.raises(OSError) as excinfo:
        render._atomic_write_or_compare(target, "档案正文")
    assert excinfo.value.errno == errno.EEXIST  # O_EXCL 开火，不是顺着 symlink 写
    assert outside.read_text(encoding="utf-8") == "外部文件原文"
    assert not target.exists()


def test_archive_publish_does_not_reuse_a_symlink_with_matching_content(tmp_path):
    """内容**恰好相等**的 symlink 也拒——幂等快路径不许跟随（第 1 轮评审 P1）。

    旧实现 `target.exists()` 与 `target.read_bytes()` 都**跟随 symlink**：外部文件内容
    恰好等于待发布内容时，函数**直接 return**、`publish_archive` 报成功，而 `factors/`
    里留下的仍是那个指向仓外的 symlink——**档案没有真的落地**。

    这正是 `safeio.read_no_follow` docstring 里记着的那类漏法（「临时文件加过之后，最终
    落点的 `exists`/`read_bytes` 立刻成了同一个洞」），只是这次发生在 render 这条通道上
    ——同一个配方**每一半都各有一份拷贝**。
    """
    target = tmp_path / "factors" / "001_wq-alpha-TEST.md"
    target.parent.mkdir(parents=True)
    outside = tmp_path / "outside.md"
    outside.write_text("档案正文", encoding="utf-8")
    target.symlink_to(outside)

    with pytest.raises(ValueError, match="拒绝跟随 symlink"):
        render._atomic_write_or_compare(target, "档案正文")
    assert outside.read_text(encoding="utf-8") == "档案正文"  # 外部文件没被动
    assert target.is_symlink()  # 也没被顶掉成常规文件


def test_archive_publish_refuses_a_swapped_publish(tmp_path, monkeypatch):
    """档案发布的**发布物**被掉包 ⇒ loud fail——证明 render 真的走 `safeio`（issue #100）。

    本处原先是独立的一份旧手法。**回退它不会让 `tests/test_safeio.py` 变红**（判据在
    那边仍被覆盖，只是这条通道不再经过它），故调用点各有一条自己的守卫
    （memory `vacuous-guard-tests`）。
    """
    target = tmp_path / "factors" / "001_wq-alpha-TEST.md"
    outside = tmp_path / "outside.md"
    outside.write_text("外部内容", encoding="utf-8")

    def link_as_symlink(src, dst, **kw):
        os.symlink(outside, dst)  # Linux 上 os.link 对 symlink 源的实况

    monkeypatch.setattr(safeio.os, "link", link_as_symlink)
    with pytest.raises(ValueError, match="不是常规文件"):
        render._atomic_write_or_compare(target, "档案正文")
    assert outside.read_text(encoding="utf-8") == "外部内容"  # 外部文件没被写穿
    assert not target.exists(), "撤掉异常发布物"


def test_single_instance_refuses_a_symlinked_lock(run_dir):
    """`.afm.lock` 被预置成 symlink ⇒ 拒，**而不是**顺着它把外部文件截断（issue #100）。

    `open("w")` 会跟随 symlink 并**截断**目标——不可逆，是本条通道里后果最重的一处
    同源洞。判据只有 `O_NOFOLLOW` 一条（不能加 `O_EXCL`，见下一条）。
    """
    outside = run_dir.parent / "outside-lock.txt"
    outside.write_text("外部原文", encoding="utf-8")
    (run_dir / ".afm.lock").symlink_to(outside)

    with (
        pytest.raises(ValueError, match="拒绝跟随 symlink"),
        executor._single_instance(run_dir),
    ):
        pytest.fail("预置 symlink 时不该进得去")
    assert outside.read_text(encoding="utf-8") == "外部原文"  # 一个字节没被截断


def test_single_instance_can_take_the_lock_again(run_dir):
    """锁必须**可重复打开**——防把 `O_NOFOLLOW` 误写成 `O_EXCL`（第二次 run 会直接崩）。

    反向守护：上一条只证明「symlink 被拒」，而写成 `O_EXCL` 时预置 symlink 同样被拒
    （`EEXIST`）⇒ 上一条照样绿，正常路径的第二次 `run` 却崩了。
    """
    with executor._single_instance(run_dir):
        pass
    with executor._single_instance(run_dir):
        pass
    assert (run_dir / ".afm.lock").is_file()


def test_write_observation_refuses_a_symlinked_target(run_dir):
    """观测落点是 symlink ⇒ loud fail，**不是**静默采纳外部文件（第 3 轮评审）。

    `observations/` 是**证据链**——`publish_archive` 要先 `_assert_observation_intact`
    才放行发布。旧写法读侧 `path.exists()` / `path.read_bytes()` 跟随 symlink：落点指向
    仓外、内容 hash **恰好相符**时直接成功返回，观测根本没落进 `observations/`，
    而下游拿到的「原始证据」是仓外的那个文件。

    本处是 issue **未点名**的第六处：它与 `_write_incident` 逐字同构（内容寻址 +
    同内容幂等 + 不同内容 loud fail），却被「`os.replace` 家族豁免」漏在外面——
    那条豁免理由只覆盖**发布侧**，而洞在**写入侧/读取侧**。
    """
    doc = {"event": "observation", "metrics": {"sharpe": 1.0}}
    payload = executor.canonical_json(doc).encode("utf-8")
    obs_id = observation_id(payload)
    obs_dir = run_dir / "observations"
    obs_dir.mkdir(parents=True, exist_ok=True)
    outside = run_dir.parent / "outside-obs.json"
    outside.write_bytes(payload + b"\n")  # 内容恰好相符：最容易溜过去的形态
    (obs_dir / f"{obs_id}.json").symlink_to(outside)

    with pytest.raises(ValueError, match="拒绝跟随 symlink"):
        executor._write_observation(run_dir, doc)
    assert outside.read_bytes() == payload + b"\n"  # 外部文件一个字节没动


def test_save_candidate_refuses_a_symlinked_target(run_dir):
    """候选落点是 symlink ⇒ loud fail（契约 = **内容寻址 + 幂等**，文件名即身份；
    静默采纳外部内容等于这条不变式根本没被守住）。"""
    doc = candidates.build_candidate(
        expression="rank(test_metric / cap)",
        sim_settings=dict(SETTINGS),
        source="generated",
        origin_ref=None,
    )
    real = candidates.save_candidate(run_dir, doc)  # 先真写一次拿到真实字节
    data = real.read_bytes()
    real.unlink()
    outside = run_dir.parent / "outside-cand.yaml"
    outside.write_bytes(data)  # 内容恰好相符
    real.symlink_to(outside)

    with pytest.raises(ValueError, match="拒绝跟随 symlink"):
        candidates.save_candidate(run_dir, doc)
    assert real.is_symlink()  # 没被顶掉成常规文件
    assert outside.read_bytes() == data


def test_write_observation_never_writes_through_a_symlinked_temp_name(
    run_dir, monkeypatch
):
    """观测落点的**写入侧**不写穿——上面的守卫只压到**读取侧**（第 3 轮 A 谱系 P3）。

    ⚠️ 这是**复发**：第 1 轮 A 就报过「守卫只压一侧」的 P2，我在 3 处补了写入侧、
    在新增的 2 处又只写了读取侧。⇒ 已按元反思加**结构判据**
    （`tests/test_no_raw_tmp_write.py`）：新落点忘记接 `safeio` 会直接红，不靠逐处补测试。
    """
    doc = {"event": "observation", "metrics": {"sharpe": 1.0}}
    payload = executor.canonical_json(doc).encode("utf-8")
    obs_id = observation_id(payload)
    obs_dir = run_dir / "observations"
    obs_dir.mkdir(parents=True, exist_ok=True)
    outside = run_dir.parent / "outside-obs-tmp.json"
    outside.write_bytes("外部文件原文".encode())
    monkeypatch.setattr(os, "urandom", lambda n: b"\x00" * n)
    tmp = obs_dir / f".{obs_id}.json.tmp-{os.getpid()}-{'00' * 4}"
    tmp.symlink_to(outside)

    with pytest.raises(OSError) as excinfo:
        executor._write_observation(run_dir, doc)
    assert excinfo.value.errno == errno.EEXIST  # O_EXCL 开火，不是顺着 symlink 写
    assert outside.read_bytes() == "外部文件原文".encode()


def test_save_candidate_never_writes_through_a_symlinked_temp_name(
    run_dir, monkeypatch
):
    """候选落点的**写入侧**不写穿（同上：只压读取侧不算数）。"""
    doc = candidates.build_candidate(
        expression="rank(test_metric / cap)",
        sim_settings=dict(SETTINGS),
        source="generated",
        origin_ref=None,
    )
    path = run_dir / "candidates" / f"{doc['candidate_id']}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    outside = run_dir.parent / "outside-cand-tmp.yaml"
    outside.write_text("外部文件原文", encoding="utf-8")
    monkeypatch.setattr(os, "urandom", lambda n: b"\x00" * n)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{'00' * 4}")
    tmp.symlink_to(outside)

    with pytest.raises(OSError) as excinfo:
        candidates.save_candidate(run_dir, doc)
    assert excinfo.value.errno == errno.EEXIST  # O_EXCL 开火，不是顺着 symlink 写
    assert outside.read_text(encoding="utf-8") == "外部文件原文"
