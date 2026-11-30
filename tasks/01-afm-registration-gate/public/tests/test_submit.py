"""issue #96 写/落：submissions 表 · store.submit · 渲染 active 翻转 · 受闸替换 · CLI。

分层：A 组 storage 原语（复用 test_storage 的夹具与常量）；B 组全流程
（复用 test_pr3_executor 的 Stub 与 _confirm_source，StatusStub 只加状态族）。
--verify 的矛盾矩阵逐行覆盖。
"""

import json
import re
import sqlite3

import httpx
import pytest
from test_pr3_executor import (
    Stub as _BaseStub,
)
from test_pr3_executor import (
    _confirm_source,
    _patch_wq_client,
    fake_repo_root,
    run_dir,
)
from test_storage import OUTCOME, complete, obs, store, store_with_plan

from afm import executor, paths, render
from afm.cli.cmd_run import cmd_submit
from afm.storage import Store

# 夹具注册：pytest 按参数名解析、import 即注册；这里再真实引用一次，
# 免得它们在 ruff 眼里是「未使用」被自动清掉（store 是 store_with_plan 的依赖）
_FIXTURES = (fake_repo_root, run_dir, store, store_with_plan)


@pytest.fixture
def confirmed_store(store_with_plan):
    """已确认认可因子的台账（replay 源——计数为 0 不影响 submit 语义）。"""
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
    store_with_plan.confirm(
        {
            "confirmation_id": "CONF-1",
            "outcome_id": outcome_id,
            "wq_alpha_id": "A10jgdgg",
            "confirmed_by": "tester",
            "feedback": "认可",
            "evidence_ref": obs("ATT-1"),
        }
    )
    yield store_with_plan, "CONF-1"


def _submission(confirmation_id="CONF-1", **over):
    """合法提交载荷——submission_id 由内容现算（storage 复核身份，写死会撞）。"""
    base = {
        "confirmation_id": confirmation_id,
        "wq_alpha_id": "A10jgdgg",
        "state": "submitted",
        "submitted_by": "维护者",
        "evidence": "平台回执 2026-09-18",
        "evidenced_at": "2026-09-18T08:00:00Z",
        "platform_evidence": None,
        "verified_at": None,
    }
    base.update(over)
    base["submission_id"] = executor.submission_identity(
        base["wq_alpha_id"],
        base["state"],
        base["submitted_by"],
        base["evidence"],
        base["evidenced_at"],
    )
    return base


# ---- A 组：storage 原语 ----


def test_submit_records_two_states_append_only(confirmed_store):
    store, _ = confirmed_store
    r1 = store.submit(_submission())
    assert r1["state"] == "submitted"
    assert r1["submission_id"].startswith("SUB-v1-")  # 内容寻址身份
    r2 = store.submit(_submission(state="active", evidenced_at="2026-09-19T08:00:00Z"))
    assert r2["state"] == "active"
    rows = store.list_submissions_by_alpha("A10jgdgg")
    assert [r["state"] for r in rows] == ["submitted", "active"]  # append-only 两行
    # 台账其余行零改动：确认与 outcome 不动
    outcome = store.get_outcome_by_alpha("A10jgdgg")
    assert outcome["outcome_class"] == "recognized_factor"
    assert outcome["counts_as_success"] == 0


def test_submit_idempotent_same_state_returns_incase(confirmed_store):
    """同 (alpha, state) 重复 = no-op 报在案（与 confirm 的 loud fail 有意不同：
    submit 纯追加不晋升，重复最可能是忘了记过——对齐 reclassify 的 already）。"""
    store, _ = confirmed_store
    first = store.submit(_submission())
    # 不同内容同态（身份随内容不同）：在案行不可变，原记录仍成立
    again = store.submit(
        _submission(evidence="另一次所见", evidenced_at="2026-09-20T00:00:00Z")
    )
    assert again["already"]["submission_id"] == first["submission_id"]
    assert again["already"]["evidence"] == "平台回执 2026-09-18"
    assert len(store.list_submissions_by_alpha("A10jgdgg")) == 1


def test_submit_binding_and_input_gates(confirmed_store):
    store, _ = confirmed_store
    with pytest.raises(ValueError, match="绑定在案的确认记录"):
        store.submit(_submission(confirmation_id="CONF-nope"))
    # Alpha 不符与确认不存在同走绑定消息（查不到该确认+Alpha 组合）
    with pytest.raises(ValueError, match="绑定在案的确认记录"):
        store.submit(_submission(wq_alpha_id="AWRONGX1"))
    with pytest.raises(ValueError, match="非空白"):
        store.submit(_submission(evidence="  "))
    with pytest.raises(ValueError, match="RFC3339"):
        store.submit(_submission(evidenced_at="昨天"))
    with pytest.raises(ValueError, match="state 只能是"):
        store.submit(_submission(state="paused"))
    # 跳态允许：无 submitted 行直接记 active
    assert store.submit(_submission(state="active"))["state"] == "active"


def test_submit_no_regression_after_active(confirmed_store):
    """active 后再记 submitted：Python 前置拦（人话）+ 裸 SQL 撞触发器（兜底）。"""
    store, _ = confirmed_store
    store.submit(_submission(state="active"))
    with pytest.raises(ValueError, match="不回退"):
        store.submit(_submission())
    with pytest.raises(sqlite3.IntegrityError, match="回退"), store.atomic() as conn:
        conn.execute(
            "INSERT INTO submissions (submission_id, confirmation_id, wq_alpha_id,"
            " state, submitted_by, evidence, evidenced_at, recorded_at)"
            " VALUES ('SUB-raw','CONF-1','A10jgdgg','submitted','t','e','2026-09-18T00:00:00Z','now')"
        )


def test_submissions_immutable_and_raw_binding(confirmed_store):
    store, _ = confirmed_store
    store.submit(_submission())
    with pytest.raises(sqlite3.IntegrityError, match="不许改"), store.atomic() as conn:
        conn.execute(
            "UPDATE submissions SET evidence = '洗记录' WHERE state = 'submitted'"
        )
    with pytest.raises(sqlite3.IntegrityError, match="不许删"), store.atomic() as conn:
        conn.execute("DELETE FROM submissions")
    with pytest.raises(sqlite3.IntegrityError, match="绑定"), store.atomic() as conn:
        conn.execute(
            "INSERT INTO submissions (submission_id, confirmation_id, wq_alpha_id,"
            " state, submitted_by, evidence, evidenced_at, recorded_at)"
            " VALUES ('SUB-r2','CONF-none','A10jgdgg','submitted','t','e','2026-09-18T00:00:00Z','now')"
        )


def test_migration_19_20_creates_submissions(tmp_path):
    """v19 存量库升级：submissions 表与触发器补建、版本章盖到当前版本。
    最小 v19 桩（confirmations 表在——trg_submissions_insert_binding 建立时
    要求被引用表存在；触发体校验延迟到触发时），照 16→17 真结构迁移测试写法。

    版本断言用 `Store._USER_VERSION`（不是字面量 20）：这条链会随新迁移继续往
    前走（v21 的 pool_members 就是下一站），钉死字面量会让每次加迁移都回来改
    这里——本测试要证的是「v19 库升得动且补建了 submissions」，不是链条到哪为止。"""
    db = tmp_path / "ledger.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE confirmations (stub TEXT);
        PRAGMA user_version = 19;
        """
    )
    conn.commit()
    conn.close()
    s = Store(db)
    s.init_schema()
    tables = {
        r["name"]
        for r in s.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert "submissions" in tables
    assert s.conn.execute("PRAGMA user_version").fetchone()[0] == Store._USER_VERSION
    s.close()


# ---- B 组夹具：stub + 全流程（复用 test_pr3_executor） ----


def _sub_payload(cid: str, alpha: str, state: str = "submitted", **over):
    """B 组全流程用合法提交载荷（身份现算）。"""
    base = {
        "confirmation_id": cid,
        "wq_alpha_id": alpha,
        "state": state,
        "submitted_by": "维护者",
        "evidence": "平台显示 ACTIVE" if state == "active" else "平台回执：Submit 完成",
        "evidenced_at": "2026-09-19T08:00:00Z"
        if state == "active"
        else "2026-09-18T08:00:00Z",
        "platform_evidence": None,
        "verified_at": None,
    }
    base.update(over)
    base["submission_id"] = executor.submission_identity(
        base["wq_alpha_id"],
        base["state"],
        base["submitted_by"],
        base["evidence"],
        base["evidenced_at"],
    )
    return base


class StatusStub(_BaseStub):
    """/alphas/{id} 顶层状态族（fetch_alpha_status 可用）——继承
    test_pr3_executor.Stub 的认证/POST/poll/check 分支，只覆写 alpha 详情。"""

    def __init__(self):
        super().__init__()
        self.status = "UNSUBMITTED"
        self.stage = "IS"
        self.date_submitted = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        m = re.fullmatch(r"/alphas/([^/]+)", request.url.path)
        if m and request.method == "GET":
            self.requests += 1  # 拦截分支自记（其余分支由基类 handler 记）
            return httpx.Response(
                200,
                json={
                    "is": self.metrics,
                    "status": self.status,
                    "stage": self.stage,
                    "dateSubmitted": self.date_submitted,
                },
            )
        return super().handler(request)


def fresh_store() -> Store:
    return Store(paths.ledger_path(), official_only=False)


def _drive_to_confirmed(run_dir, source="generated"):
    """全流程到已确认（复用 test_pr3_executor._confirm_source 的 setup+run+confirm）。"""
    _confirm_source(run_dir, source)
    return "ALPHA-test-0001"


class _Args:
    """cmd_submit 直调参数（避开 argparse 组装；parser 注册面另有测试覆盖）。"""

    def __init__(self, alpha_id, **over):
        self.alpha_id = alpha_id
        self.by = over.get("by", "维护者")
        self.evidence = over.get("evidence", "平台回执：Submit 完成")
        self.state = over.get("state", "submitted")
        self.evidenced_at = over.get("evidenced_at")
        self.verify = over.get("verify", False)


# ---- B 组：渲染与受闸替换 ----


def test_merge_semantics(run_dir, fake_repo_root):
    """人手保留合并单源语义：未编辑=与 fresh 逐字节一致；编辑=判断段保留、
    判定卡与状态历史段取新渲染（模块契约：改事实须走台账）。"""
    alpha = _drive_to_confirmed(run_dir)
    with fresh_store() as store:
        outcome = store.get_outcome_by_alpha(alpha)
        cid = store.get_confirmation(outcome["outcome_id"])["confirmation_id"]
        _p, fresh0, _s = render.render_confirmed(store, alpha, cid)  # active:false
        store.submit(_sub_payload(cid, alpha, state="active"))
        _p, fresh1, _s = render.render_confirmed(store, alpha, cid)  # active:true
    assert "active: true" in fresh1
    # 未编辑：合并 ≡ 新渲染（其余段不随记账变）
    assert render._merge_preserving_human(fresh0, fresh1) == fresh1
    # 编辑：假设与经济逻辑段被维护者改写——合并保留之，其余按新渲染
    edited = fresh0.replace(
        "此处不改写平台证据，只引用。",
        "维护者手写：该因子捕捉养老金资产回报的横截面异象，与动量族正交。",
    )
    merged = render._merge_preserving_human(edited, fresh1)
    assert "维护者手写：该因子捕捉养老金资产回报的横截面异象" in merged
    assert "active: true" in merged
    assert "记 active" in merged
    # 判定卡=事实：编辑过 frontmatter（违规）不保留——整块取新渲染
    tampered = fresh0.replace("counts_as_success: true", "counts_as_success: false")
    merged2 = render._merge_preserving_human(tampered, fresh1)
    assert "counts_as_success: true" in merged2


def test_render_active_anchor_and_flip(run_dir, fake_repo_root):
    """无记账 active 恒 false 且无 Submit 段（存量字节不变锚）；active 记账翻转。"""
    alpha = _drive_to_confirmed(run_dir)
    with fresh_store() as store:
        outcome = store.get_outcome_by_alpha(alpha)
        cid = store.get_confirmation(outcome["outcome_id"])["confirmation_id"]
        _p, text0, _s = render.render_confirmed(store, alpha, cid)
        assert "active: false" in text0
        assert "平台 Submit 记账" not in text0
        store.submit(_sub_payload(cid, alpha, state="submitted"))
        _p, text1, _s = render.render_confirmed(store, alpha, cid)
        assert "active: false" in text1  # submitted 不翻
        assert "平台 Submit 记账" in text1
        assert "记 submitted" in text1
        store.submit(
            _sub_payload(
                cid,
                alpha,
                state="active",
                platform_evidence=canonical_status_json(),
                verified_at="2026-09-19T09:00:00Z",
            )
        )
        _p, text2, _s = render.render_confirmed(store, alpha, cid)
        assert "active: true" in text2
        assert "记 active" in text2
        assert "平台核验 status=ACTIVE@2026-09-19T09:00:00Z" in text2


def canonical_status_json() -> str:
    from afm.identity import canonical_json

    return canonical_json(
        {
            "status": "ACTIVE",
            "stage": "IS",
            "dateSubmitted": "2026-09-18T22:00:00-04:00",
        }
    )


def test_publish_gated_replace_on_ledger_advance(run_dir, fake_repo_root):
    """受闸替换（D1 拍板）：首发 active:false → 记 active → 重发布换字节；
    同字节幂等；人工改坏现存文件 → loud fail 不自动替换。"""
    alpha = _drive_to_confirmed(run_dir)
    with fresh_store() as store:
        outcome = store.get_outcome_by_alpha(alpha)
        cid = store.get_confirmation(outcome["outcome_id"])["confirmation_id"]
        pub_path, msg = render.publish_archive(store, alpha, cid)
        assert "档案已发布" in msg
        assert "active: false" in pub_path.read_text(encoding="utf-8")
        store.submit(_sub_payload(cid, alpha, state="active"))
        pub_path2, msg2 = render.publish_archive(store, alpha, cid)
        assert pub_path2 == pub_path  # 同编号（编号一变引用就断）
        assert "受闸替换" in msg2
        replaced = pub_path.read_text(encoding="utf-8")
        assert "active: true" in replaced
        _p3, msg3 = render.publish_archive(store, alpha, cid)
        assert "幂等" in msg3  # 字节相同走幂等
        # 人工改坏（破坏必填字段行）→ 现存字节过不了闸 → loud fail
        pub_path.write_text(
            replaced.replace("active: true", "active: broken"), encoding="utf-8"
        )
        with pytest.raises(ValueError, match="人工核对 git"):
            render.publish_archive(store, alpha, cid)


def test_staging_advance_preserves_hand_edits(run_dir, fake_repo_root):
    """staging 层合并的集成锚（与 factors 层的
    test_publish_replace_preserves_hand_edits 各钉一级——变异核验实测：
    直调合并函数的单元测试钉不住「staging 真的用了合并结果」）：
    replay 档案永久住在 staging，维护者手编后重渲染不吞。"""
    alpha = _drive_to_confirmed(run_dir, source="replay")
    hand_written = "维护者手写：回放验证的判断性论述。"
    with fresh_store() as store:
        outcome = store.get_outcome_by_alpha(alpha)
        cid = store.get_confirmation(outcome["outcome_id"])["confirmation_id"]
        path, text0, _s = render.render_confirmed(store, alpha, cid)
        path.write_text(
            text0.replace("此处不改写平台证据，只引用。", hand_written),
            encoding="utf-8",
        )
        store.submit(_sub_payload(cid, alpha, state="active"))
        _p, text1, _s = render.render_confirmed(store, alpha, cid)
    assert hand_written in text1  # 手写判断内容未被吞
    assert "active: true" in text1  # 台账事实已前移


def test_publish_replace_preserves_hand_edits(run_dir, fake_repo_root):
    """受闸替换的集成锚（memory vacuous-guard-tests：直调合并函数的单元测试
    钉不住「发布真的用了合并结果」）：发布后维护者手写判断段（仍过闸的合法
    编辑）→ 记 active 重发布 → 手写内容保留且 active 翻 true。"""
    alpha = _drive_to_confirmed(run_dir)
    hand_written = "维护者手写：该因子捕捉横截面异象，与动量族正交。"
    with fresh_store() as store:
        outcome = store.get_outcome_by_alpha(alpha)
        cid = store.get_confirmation(outcome["outcome_id"])["confirmation_id"]
        pub_path, _msg = render.publish_archive(store, alpha, cid)
        edited = pub_path.read_text(encoding="utf-8").replace(
            "此处不改写平台证据，只引用。", hand_written
        )
        pub_path.write_text(edited, encoding="utf-8")
        store.submit(_sub_payload(cid, alpha, state="active"))
        _p, msg = render.publish_archive(store, alpha, cid)
        assert "受闸替换" in msg
        final = pub_path.read_text(encoding="utf-8")
        assert hand_written in final  # 手写判断内容未被吞
        assert "active: true" in final  # 台账事实已前移
        assert "记 active" in final


# ---- B 组：CLI（cmd_submit）----


def test_cmd_submit_offline_records_and_active_republishes(run_dir, fake_repo_root):
    alpha = _drive_to_confirmed(run_dir)
    assert cmd_submit(_Args(alpha)) == 0
    with fresh_store() as store:
        rows = store.list_submissions_by_alpha(alpha)
        assert [r["state"] for r in rows] == ["submitted"]
        assert rows[0]["platform_evidence"] is None  # 纯人证：核验列为 NULL
    assert cmd_submit(_Args(alpha)) == 0  # 幂等 no-op
    with fresh_store() as store:
        assert len(store.list_submissions_by_alpha(alpha)) == 1
    # active：翻档案（generated → 发布进 factors/）
    assert cmd_submit(_Args(alpha, state="active")) == 0
    published = sorted((fake_repo_root / "factors").glob("001_*.md"))
    assert len(published) == 1
    assert "active: true" in published[0].read_text(encoding="utf-8")


def test_cmd_submit_rejects_unconfirmed_and_gated_text(run_dir):
    assert cmd_submit(_Args("ANOTCONF")) == 1  # 非认可因子
    alpha = _drive_to_confirmed(run_dir)
    assert cmd_submit(_Args(alpha, evidence="待补")) == 2  # PATTERNS 负例
    assert cmd_submit(_Args(alpha, evidenced_at="not-a-time")) == 2  # RFC3339
    assert cmd_submit(_Args(alpha, by="")) == 2
    with fresh_store() as store:
        assert store.list_submissions_by_alpha(alpha) == []  # 拒绝时分毫未动账


def test_cmd_submit_verify_matrix(run_dir, monkeypatch, fake_repo_root):
    alpha = _drive_to_confirmed(run_dir)
    stub = StatusStub()
    _patch_wq_client(monkeypatch, stub.client)

    # 矛盾①：声称 submitted，平台 UNSUBMITTED 且无 dateSubmitted → 拒、零动账。
    # 请求计数兑现「只问一次平台」：认证 + 状态 GET 共 2 次，拒绝后不再重试
    stub.status, stub.date_submitted = "UNSUBMITTED", None
    assert cmd_submit(_Args(alpha, verify=True)) == 1
    assert stub.requests == 2
    with fresh_store() as store:
        assert store.list_submissions_by_alpha(alpha) == []

    # 通过：声称 submitted，平台 ACTIVE → 放行 + 提示（人证为准）
    stub.status, stub.date_submitted = "ACTIVE", "2026-09-18T22:00:00-04:00"
    assert cmd_submit(_Args(alpha, verify=True)) == 0
    with fresh_store() as store:
        row = store.get_submission(alpha, "submitted")
        pe = json.loads(row["platform_evidence"])
        assert pe["status"] == "ACTIVE"  # 平台原文入账
        assert row["verified_at"] is not None  # 机器取证时间留痕

    # 矛盾②：声称 active，平台 UNSUBMITTED → 拒（已记 submitted 不受影响）
    stub.status, stub.date_submitted = "UNSUBMITTED", None
    assert cmd_submit(_Args(alpha, verify=True, state="active")) == 1
    with fresh_store() as store:
        assert [r["state"] for r in store.list_submissions_by_alpha(alpha)] == [
            "submitted"
        ]

    # 未实证档位：不误拒（值域不锁），按人证放行
    stub.status, stub.date_submitted = "SOMETHING_NEW", None
    assert cmd_submit(_Args(alpha, state="active", verify=True)) == 0


def test_cmd_submit_verify_contradiction_matrix_edge(run_dir, monkeypatch):
    """submitted + UNSUBMITTED 但 dateSubmitted 非 null（提交过、档位回退的未实证
    组合）：dateSubmitted 是提交事实的硬证据——放行。"""
    alpha = _drive_to_confirmed(run_dir)
    stub = StatusStub()
    stub.status, stub.date_submitted = "UNSUBMITTED", "2026-09-18T22:00:00-04:00"
    _patch_wq_client(monkeypatch, stub.client)
    assert cmd_submit(_Args(alpha, verify=True)) == 0


# ---- pr-ready 三视角整改的守护测试 ----


def test_section_ownership_constants_pinned():
    """sibling-P1：段名字面量的守护测试——LEDGER_OWNED ⊆ ARCHIVE（漏改会让
    合并把台账段当人手段保留、静默吞 Submit 记账史）；ARCHIVE_SECTIONS 与
    check.sh 的 REQUIRED_HEADINGS 同源（由派生保证，断言派生前提成立）。"""
    from afm.dossier import ARCHIVE_SECTIONS, LEDGER_OWNED_SECTIONS, REQUIRED_HEADINGS

    assert all(h.startswith("## ") for h in REQUIRED_HEADINGS)  # 派生前提
    assert LEDGER_OWNED_SECTIONS <= set(ARCHIVE_SECTIONS)
    assert "人工确认与状态历史" in LEDGER_OWNED_SECTIONS  # 状态历史段归台账


def test_merge_structural_assert_rejects_out_of_spec(run_dir, fake_repo_root):
    """boundary-P2-1：追加段/围栏内列 0 标题/重复段名（都过得了 check.sh 双闸）
    会被合并静默吞——结构断言一律 loud fail 拒合并。"""
    alpha = _drive_to_confirmed(run_dir)
    with fresh_store() as store:
        outcome = store.get_outcome_by_alpha(alpha)
        cid = store.get_confirmation(outcome["outcome_id"])["confirmation_id"]
        _p, fresh0, _s = render.render_confirmed(store, alpha, cid)
    # a) 追加第十段
    with pytest.raises(ValueError, match="额外段"):
        render._merge_preserving_human(fresh0 + "\n## 附注\n\n手写补充。\n", fresh0)
    # b) 围栏内列 0 的 ## （split 不感知围栏，切出野段名）
    fenced = fresh0.replace(
        "此处不改写平台证据，只引用。",
        "示例如下：\n\n```\n## 伪标题（围栏内）\n```\n",
    )
    with pytest.raises(ValueError, match="超出九段规范"):
        render._merge_preserving_human(fenced, fresh0)
    # c) 重复段名（dict last-wins 会吞前份）
    head, sep, rest = fresh0.partition("## 来源链")
    duplicated = head + sep + rest + "\n## 来源链\n\n重复段。\n"
    with pytest.raises(ValueError, match="重复段"):
        render._merge_preserving_human(duplicated, fresh0)


def test_submit_platform_evidence_pairing_gates(confirmed_store):
    """boundary-P2-2：核验列配对校验——坏行不可改删，落库前拦（渲染层
    json.loads/pe.get 的前置）。"""
    store, _ = confirmed_store
    with pytest.raises(ValueError, match="成对"):
        store.submit(
            _submission(platform_evidence='{"status": "ACTIVE"}', verified_at=None)
        )
    with pytest.raises(ValueError, match="成对"):
        store.submit(
            _submission(
                platform_evidence=None,
                verified_at="2026-09-19T08:00:00Z",
            )
        )
    with pytest.raises(ValueError, match="合法 JSON"):
        store.submit(
            _submission(
                platform_evidence="not-json",
                verified_at="2026-09-19T08:00:00Z",
            )
        )
    with pytest.raises(ValueError, match="JSON 对象"):
        store.submit(
            _submission(
                platform_evidence="null",
                verified_at="2026-09-19T08:00:00Z",
            )
        )
    with pytest.raises(ValueError, match="status 为非空字符串"):
        store.submit(
            _submission(
                platform_evidence='{"stage": "IS"}',
                verified_at="2026-09-19T08:00:00Z",
            )
        )
    # 轮 3 双谱系同点 P3：{"status": null} 的 str(None)="None" truthy 旧实现放行
    with pytest.raises(ValueError, match="status 为非空字符串"):
        store.submit(
            _submission(
                platform_evidence='{"status": null}',
                verified_at="2026-09-19T08:00:00Z",
            )
        )
    # 合法配对照常落账
    assert (
        store.submit(
            _submission(
                platform_evidence='{"status": "ACTIVE", "dateSubmitted": null}',
                verified_at="2026-09-19T08:00:00Z",
            )
        )["state"]
        == "submitted"
    )


def test_cmd_submit_evidenced_at_empty_string_and_regression_wrap(
    run_dir, fake_repo_root
):
    """boundary-P3-1 + P3-5：--evidenced-at '' 显式 rc 2（不静默取现在）；
    active 后 CLI 记 submitted（事务内回退 ValueError）→ rc 1 干净报错不裸 traceback。"""
    alpha = _drive_to_confirmed(run_dir)
    assert cmd_submit(_Args(alpha, evidenced_at="")) == 2
    assert cmd_submit(_Args(alpha, state="active")) == 0
    assert cmd_submit(_Args(alpha)) == 1  # 回退：store.submit 拒 → 包一层 rc 1
    with fresh_store() as store:
        assert [r["state"] for r in store.list_submissions_by_alpha(alpha)] == [
            "active"
        ]


# ---- 双谱系轮 1 整改的守护测试 ----


def test_submit_rejects_mismatched_identity(confirmed_store):
    """A-3：submission_id 必须与内容哈希一致（storage 最后一道闸重算）。"""
    store, _ = confirmed_store
    with pytest.raises(ValueError, match="身份与内容必须一致"):
        forged = _submission()
        forged["submission_id"] = "SUB-v1-" + "f" * 64  # 构造后覆写（助手会现算真身份）
        store.submit(forged)


def test_insert_or_replace_cannot_bypass_immutable_triggers(confirmed_store):
    """A-4：REPLACE 的隐式 DELETE 在 recursive_triggers=ON 下撞 no_delete
    触发器——append-only 审计表不可被整行静默替换（实证修复前可绕过）。"""
    store, _ = confirmed_store
    store.submit(_submission())
    real_id = store.get_submission("A10jgdgg", "submitted")["submission_id"]
    with pytest.raises(sqlite3.IntegrityError, match="不许删"), store.atomic() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO submissions (submission_id, confirmation_id,"
            " wq_alpha_id, state, submitted_by, evidence, evidenced_at,"
            " platform_evidence, verified_at, recorded_at)"
            " SELECT submission_id, confirmation_id, wq_alpha_id, 'active',"
            " submitted_by, evidence, evidenced_at, NULL, NULL, recorded_at"
            " FROM submissions WHERE submission_id = ?",
            (real_id,),
        )


def test_submit_platform_status_cc_gated(confirmed_store):
    """A-5：平台状态值含控制字符（"AB\nCD".strip() 非空可过结构校验）——
    入账前拦（会拼进 CLI 输出与档案正文，Cc 闸会拒整份档案）。Cc 检查在
    JSON 解析之后：文本层用 json.dumps 产合法转义（\\n），拦的是解析出的值。"""
    import json as _json

    store, _ = confirmed_store
    with pytest.raises(ValueError, match="控制字符"):
        store.submit(
            _submission(
                platform_evidence=_json.dumps({"status": "AB\nCD"}),
                verified_at="2026-09-19T08:00:00Z",
            )
        )


def test_submission_history_tolerates_corrupt_platform_evidence(confirmed_store):
    """B-P1-1：坏 platform_evidence 行（raw SQL 旁路可造、不可改删）——渲染层
    容错占位（INVALID_JSON 可见于档案），不炸该 Alpha 的渲染。"""
    from afm import render as render_mod

    store, _ = confirmed_store
    store.submit(
        _submission(
            platform_evidence='{"status": "ACTIVE"}',
            verified_at="2026-09-19T08:00:00Z",
        )
    )
    # 坏行不可造（触发器拦改删）也不必修——直测读侧契约：读出的行坏成什么样都不炸
    rows = store.list_submissions_by_alpha("A10jgdgg")
    rows[0]["platform_evidence"] = "not-json"  # 模拟旁路落库的坏行
    text = render_mod._submission_history(rows)
    assert "status=INVALID_JSON@" in text  # 损坏可见，不抛
    rows[0]["platform_evidence"] = "null"
    text2 = render_mod._submission_history(rows)
    assert "status=INVALID_JSON@" in text2  # 非 dict JSON 同样占位


def test_submissions_ddl_constraints(confirmed_store):
    """A-6/B-P2：DDL 层核验列防线（Python 闸之外拦裸 SQL）——时间 GLOB、
    核验列成对、json_valid。"""
    store, _ = confirmed_store
    base = (
        "INSERT INTO submissions (submission_id, confirmation_id, wq_alpha_id,"
        " state, submitted_by, evidence, evidenced_at, platform_evidence,"
        " verified_at, recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?)"
    )
    good_tail = (
        "CONF-1",
        "A10jgdgg",
        "active",
        "t",
        "e",
        "2026-09-19T00:00:00Z",
        None,
        None,
        "2026-09-19T00:00:00Z",
    )
    with pytest.raises(sqlite3.IntegrityError, match="GLOB"), store.atomic() as conn:
        conn.execute(
            base,
            ("SUB-v1-" + "1" * 64, *good_tail[:4], "e", "bad-time", None, None, "now"),
        )
    with pytest.raises(sqlite3.IntegrityError), store.atomic() as conn:
        conn.execute(
            base,
            (
                "SUB-v1-" + "2" * 64,
                "CONF-1",
                "A10jgdgg",
                "active",
                "t",
                "e",
                "2026-09-19T00:00:00Z",
                None,
                "2026-09-19T00:00:00Z",  # 只给 verified_at
                "now",
            ),
        )
    with pytest.raises(sqlite3.IntegrityError), store.atomic() as conn:
        conn.execute(
            base,
            (
                "SUB-v1-" + "3" * 64,
                "CONF-1",
                "A10jgdgg",
                "active",
                "t",
                "e",
                "2026-09-19T00:00:00Z",
                "not-json",
                "2026-09-19T00:00:00Z",
                "now",
            ),
        )


def test_publish_idempotent_path_still_gates_broken_existing(run_dir, fake_repo_root):
    """双谱系轮 2 A-P1：幂等早退不得绕过发布闸——手编正文塞负例词（台账未变），
    重发布必须 loud fail 而不是谎报幂等。"""
    alpha = _drive_to_confirmed(run_dir)
    with fresh_store() as store:
        outcome = store.get_outcome_by_alpha(alpha)
        cid = store.get_confirmation(outcome["outcome_id"])["confirmation_id"]
        pub_path, _msg = render.publish_archive(store, alpha, cid)
        pub_path.write_text(
            pub_path.read_text(encoding="utf-8").replace(
                "此处不改写平台证据，只引用。",
                "此处不改写平台证据，只引用。TODO 标记。",
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="未过档案闸"):
            render.publish_archive(store, alpha, cid)  # 台账未变——走幂等早退路径


def test_cli_parser_registers_submit():
    """parser 面：子命令注册 + 参数默认（state=submitted）。"""
    from afm.cli import build_parser

    p = build_parser()
    ns = p.parse_args(["submit", "AX1", "--by", "t", "--evidence", "e"])
    assert ns.state == "submitted"
    assert not ns.verify
    assert ns.evidenced_at is None
    assert ns.func is cmd_submit
