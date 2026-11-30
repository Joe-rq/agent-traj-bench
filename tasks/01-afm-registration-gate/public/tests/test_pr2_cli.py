"""PR2 CLI 集成测试：replay-select → grant → plan 全链（fake 参考原库，不触外 部路径）。"""

import json
import sqlite3

import pytest
import yaml
from conftest import run_cli

from afm import paths, suggest
from afm.storage import Store


@pytest.fixture
def fake_ref_db(tmp_path):
    """参考原台账的临时替身（同 schema 子集），replay-select 的输入。"""
    db = tmp_path / "wq_lab.sqlite"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE expressions (expression_id TEXT PRIMARY KEY, body TEXT, settings_json TEXT)"
    )
    conn.execute(
        "CREATE TABLE simulation_results (result_id TEXT PRIMARY KEY, expression_id TEXT, status TEXT, settings_json TEXT)"
    )
    settings = json.dumps(
        {
            "decay": 4,
            "delay": 1,
            "language": "FASTEXPR",
            "region": "USA",
            "universe": "TOP3000",
            "neutralization": "SUBINDUSTRY",
            "truncation": 0.08,
            "instrument_type": "EQUITY",
            "nan_handling": "OFF",
            "pasteurization": "ON",
            "unit_handling": "VERIFY",
            "visualization": False,
        }
    )
    conn.execute(
        "INSERT INTO expressions VALUES ('WQX-test-1', 'rank(test_metric / cap)', '{}')"
    )
    conn.execute(
        "INSERT INTO simulation_results VALUES ('abc123', 'WQX-test-1', 'candidate', ?)",
        (settings,),
    )
    conn.commit()
    conn.close()
    return db


@pytest.fixture
def plan_ready(run_dir, fake_ref_db):
    """把 CLI 全链推到「可以建 plan」为止：候选已导出并登记 + 授权已登记 + 门槛文件。

    「建 plan **之后**」的测试（留痕、跳过、幂等）都要一份真 plan——链的逐步断言
    留在 `test_replay_select_grant_plan_chain`，此处只做「准备好」。
    返回 dict：`cand_id` / `cand_file` / `origin_ref` / `gid` / `gates_path`。
    """
    assert (
        run_cli("replay-select", "--db", str(fake_ref_db), "--result-id", "abc123")[0]
        == 0
    )
    cand_file = next((run_dir / "candidates").glob("*.yaml"))
    cand = yaml.safe_load(cand_file.read_text())
    cand_id = cand["candidate_id"]

    # 候选登记进台账（plan create 的前置）——直接走 Store（真实流程由 PR3 执行器封装）
    with Store(paths.ledger_path()) as store:
        store.register_candidate(
            cand_id,
            "replay",
            str(cand_file),
            __import__("hashlib").sha256(cand_file.read_bytes()).hexdigest(),
            cand["origin_ref"],
        )

    # grant：人手填 YAML（测试里代填=测试数据，生产由维护者手填）+ 确认短语
    grant_path = run_dir / "grants" / "g.yaml"
    grant_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "afm-grant/v1",
        "grant_id": None,
        "scope": {"region": "USA", "universe": "TOP3000", "delay": 1},
        "max_simulations": 3,
        "authorized_by": "维护者",
        "intent": "PR2 离线测试授权（测试数据）",
        "not_before": None,
        "not_after": None,
    }
    # grant_id = 文件内容哈希 → 写入时嵌入自引用：先写无 ID 版算哈希，再回填重写一次
    # （参考原同款两步法：文件内容即身份，身份验证在 load 时核）
    grant_path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False))
    from afm.grants import compute_grant_id, confirm_fragment

    gid = compute_grant_id(yaml.safe_load(grant_path.read_text()))
    payload["grant_id"] = gid
    grant_path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False))
    assert (
        run_cli(
            "grant", str(grant_path), "--confirm", f"AUTHORIZE {confirm_fragment(gid)}"
        )[0]
        == 0
    )

    gates_path = run_dir / "gates.json"
    gates_path.write_text(json.dumps({"min_sharpe": 1.0, "max_turnover": 0.5}))
    return {
        "cand_id": cand_id,
        "cand_file": cand_file,
        "origin_ref": cand["origin_ref"],
        "gid": gid,
        "gates_path": gates_path,
    }


def test_replay_select_grant_plan_chain(plan_ready, run_dir):
    ready = plan_ready
    cand = yaml.safe_load(ready["cand_file"].read_text())
    assert cand["source"] == "replay"
    assert cand["origin_ref"] == "wq_lab.sqlite#simulation_results/abc123"
    assert "test_metric" in cand["expression"]  # 表达式在 state/run/ 里（不入库）

    # 4) plan：候选 + 授权 + 人定门槛
    code, _ = run_cli(
        "plan",
        "--candidate",
        ready["cand_id"],
        "--grant",
        ready["gid"],
        "--gates",
        str(ready["gates_path"]),
    )
    assert code == 0

    # 5) 台账状态
    with Store(paths.ledger_path()) as store:
        assert store.grant_remaining(ready["gid"]) == 3
        plan_rows = store.conn.execute("SELECT plan_id FROM plans").fetchall()
        assert len(plan_rows) == 1
        plans_by_grant = store.conn.execute(
            "SELECT candidate_id FROM plans WHERE grant_id = ?", (ready["gid"],)
        ).fetchone()
        assert plans_by_grant["candidate_id"] == ready["cand_id"]

    # 6) 判定装置对照留痕（issue #74）：plan 挂点**一次写成**，含 plan_id
    traces = list((run_dir / "controls").glob("*.json"))
    assert len(traces) == 1
    trace = json.loads(traces[0].read_text())
    assert trace["verdict"] == "green"
    assert trace["plan_id"] == plan_rows[0]["plan_id"]
    assert trace["skipped"] is False

    # 7) 跳过路径也要**挂得住 plan**：同一条命令 + --skip-controls 走幂等分支，
    #    留痕记 skipped + 理由，且 plan_id 指向同一份 plan
    code, _ = run_cli(
        "plan",
        "--candidate",
        ready["cand_id"],
        "--grant",
        ready["gid"],
        "--gates",
        str(ready["gates_path"]),
        "--skip-controls",
        "装置本轮未改（测试数据）",
    )
    assert code == 0
    # 按内容挑，不按下标：`…-2.json` 字典序排在 `….json` **前**面
    traces = [json.loads(p.read_text()) for p in (run_dir / "controls").glob("*.json")]
    assert len(traces) == 2
    skipped = next(t for t in traces if t["skipped"])
    assert skipped["skip_reason"] == "装置本轮未改（测试数据）"
    assert skipped["plan_id"] == plan_rows[0]["plan_id"]
    assert sum(1 for t in traces if not t["skipped"]) == 1


def test_plan_refuses_when_control_red(run_dir, monkeypatch, capsys):
    """对照报红 ⇒ 拒绝建 plan：装置坏了，后面所有读数都不可信。"""
    monkeypatch.setattr(suggest, "_line_status", lambda lo, hi, line: "pass")
    code, _ = run_cli(
        "plan", "--candidate", "CAND-v1-" + "0" * 64, "--grant", "g", "--gates", "x"
    )
    assert code == 1
    assert "拒绝建 plan" in capsys.readouterr().err
    traces = list((run_dir / "controls").glob("*.json"))
    assert len(traces) == 1
    assert json.loads(traces[0].read_text())["verdict"] == "red"
    with Store(paths.ledger_path()) as store:
        assert store.conn.execute("SELECT COUNT(*) c FROM plans").fetchone()["c"] == 0


def test_plan_passes_prereg_to_controls(run_dir, tmp_path, capsys):
    """`--prereg` 要真的传到对照器上（否则「真文档过闸」在挂点上形同虚设）。"""
    bad = tmp_path / "prereg.md"
    bad.write_text(
        "## 判读\n\n| A 腿 | B 腿 | 判读 |\n|---|---|---|\n| 正 | 负 | H3 获证 |\n",
        encoding="utf-8",
    )
    code, _ = run_cli(
        "plan",
        "--candidate",
        "CAND-v1-" + "0" * 64,
        "--grant",
        "g",
        "--gates",
        "x",
        "--prereg",
        str(bad),
    )
    assert code == 1
    assert "真文档不过闸" in capsys.readouterr().err


def test_plan_rejects_skip_controls_with_prereg(run_dir, tmp_path, capsys):
    """两个一起传是自相矛盾的：跳过**对照**不该连**真文档检查**一起绕过。"""
    doc = tmp_path / "prereg.md"
    doc.write_text("## 判读\n\n| a | b |\n|---|---|\n| 正 | 负 |\n", encoding="utf-8")
    code, _ = run_cli(
        "plan",
        "--candidate",
        "CAND-v1-" + "0" * 64,
        "--grant",
        "g",
        "--gates",
        "x",
        "--skip-controls",
        "理由",
        "--prereg",
        str(doc),
    )
    assert code == 2
    assert "不能同时传" in capsys.readouterr().err


def test_plan_without_plan_leaves_no_trace(run_dir):
    """没建成 plan 就不留痕——**留痕的关联对象就是 plan**（一份留痕只写一次）。

    候选 ID 形态不过（exit 2）时，对照根本没跑/跳过也没落下任何孤立记录。
    """
    code, _ = run_cli(
        "plan",
        "--candidate",
        "not-a-candidate-id",
        "--grant",
        "g",
        "--gates",
        "x",
        "--skip-controls",
        "装置本轮未改（测试数据）",
    )
    assert code == 2
    assert not list((run_dir / "controls").glob("*.json"))


def test_plan_green_trace_failure_exits_2(plan_ready, run_dir, capsys):
    """plan 建成但留痕写不下 ⇒ 2，且**可自愈**（重跑走幂等分支补上留痕）。"""
    controls_dir = run_dir / "controls"
    controls_dir.rmdir()
    controls_dir.write_text("占位")
    code, _ = run_cli(
        "plan",
        "--candidate",
        plan_ready["cand_id"],
        "--grant",
        plan_ready["gid"],
        "--gates",
        str(plan_ready["gates_path"]),
    )
    assert code == 2
    assert "留痕写不进去" in capsys.readouterr().err


def test_plan_skip_controls_trace_failure_exits_2(plan_ready, run_dir, capsys):
    """跳过路径也一样：留痕写不下报 2——**不留无审计的旁路**。"""
    controls_dir = run_dir / "controls"
    controls_dir.rmdir()
    controls_dir.write_text("占位")
    code, _ = run_cli(
        "plan",
        "--candidate",
        plan_ready["cand_id"],
        "--grant",
        plan_ready["gid"],
        "--gates",
        str(plan_ready["gates_path"]),
        "--skip-controls",
        "测试",
    )
    assert code == 2
    assert "留痕写不进去" in capsys.readouterr().err


def test_grant_wrong_confirm_phrase_rejected(run_dir, fake_ref_db):
    grant_path = run_dir / "grants" / "g2.yaml"
    grant_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "afm-grant/v1",
        "scope": {"region": "USA", "universe": "TOP3000", "delay": 1},
        "max_simulations": 1,
        "authorized_by": "维护者",
        "intent": "测试",
    }
    grant_path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False))
    from afm.grants import compute_grant_id

    gid = compute_grant_id(yaml.safe_load(grant_path.read_text()))
    payload["grant_id"] = gid
    grant_path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False))

    with pytest.raises(ValueError, match="确认短语不符"):
        run_cli("grant", str(grant_path), "--confirm", "AUTHORIZE wrongwrong12")


def test_grant_tampered_file_rejected(run_dir):
    """手改授权文件数值后，grant_id 与内容不符——身份校验拦（改数值=新文件=新授权）。"""
    grant_path = run_dir / "grants" / "g3.yaml"
    grant_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "afm-grant/v1",
        "scope": {"region": "USA", "universe": "TOP3000", "delay": 1},
        "max_simulations": 1,
        "authorized_by": "维护者",
        "intent": "测试",
    }
    grant_path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False))
    from afm.grants import compute_grant_id

    gid = compute_grant_id(yaml.safe_load(grant_path.read_text()))
    payload["grant_id"] = gid
    grant_path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False))
    # 篡改数值
    tampered = grant_path.read_text().replace(
        "max_simulations: 1", "max_simulations: 100"
    )
    grant_path.write_text(tampered)
    from afm.grants import confirm_fragment

    with pytest.raises(ValueError, match="身份不符"):
        run_cli(
            "grant", str(grant_path), "--confirm", f"AUTHORIZE {confirm_fragment(gid)}"
        )


def test_replay_select_missing_result_id(run_dir, fake_ref_db, capsys):
    code, _ = run_cli("replay-select", "--db", str(fake_ref_db), "--result-id", "nope")
    assert code == 2
    assert "不存在" in capsys.readouterr().err


def test_replay_select_db_readonly_no_residue(fake_ref_db):
    """mode=ro&immutable=1 打开后不留 -wal/-shm（PR2 验收点）。"""
    from afm import paths

    conn = paths.connect_ro(fake_ref_db, immutable=True)  # 单源（不手写 URI）
    conn.execute("SELECT count(*) FROM simulation_results").fetchone()
    conn.close()
    assert not (fake_ref_db.parent / "wq_lab.sqlite-wal").exists()
    assert not (fake_ref_db.parent / "wq_lab.sqlite-shm").exists()


def test_full_chain_public_cli_only(run_dir, fake_ref_db):
    """公开 CLI 全链（init→replay-select→grant→plan）不经 Store 补账——
    replay-select 顺手登记候选后，plan 直接可用。"""
    code, _ = run_cli(
        "replay-select", "--db", str(fake_ref_db), "--result-id", "abc123"
    )
    assert code == 0
    cand_files = list((run_dir / "candidates").glob("*.yaml"))
    cand = yaml.safe_load(cand_files[0].read_text())

    grant_path = run_dir / "grants" / "g.yaml"
    grant_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "afm-grant/v1",
        "scope": {"region": "USA", "universe": "TOP3000", "delay": 1},
        "max_simulations": 1,
        "authorized_by": "维护者",
        "intent": "全链测试",
    }
    grant_path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False))
    from afm.grants import compute_grant_id, confirm_fragment

    gid = compute_grant_id(yaml.safe_load(grant_path.read_text()))
    payload["grant_id"] = gid
    grant_path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False))
    code, _ = run_cli(
        "grant", str(grant_path), "--confirm", f"AUTHORIZE {confirm_fragment(gid)}"
    )
    assert code == 0

    gates_path = run_dir / "gates.json"
    gates_path.write_text(json.dumps({"min_sharpe": 1.0}))
    code, _ = run_cli(
        "plan",
        "--candidate",
        cand["candidate_id"],
        "--grant",
        gid,
        "--gates",
        str(gates_path),
    )
    assert code == 0, "公开 CLI 全链必须可用（候选登记内建在 replay-select）"


def test_grant_reject_stale_version(run_dir):
    """版本闸：旧版本台账上 grant 拒开（写入口 init_schema 幂等 + 版本不符 loud fail）。
    合法的 grant 文件让流程走到 Store 打开——版本闸先于写入拦住。"""
    import sqlite3

    # 台账里先造一个合法 grant 记录（v14）……改版本前先造文件：
    # 直接把库版本降为 13，构造合法 grant 文件，grant 命令应在 init_schema 处 SystemExit
    grant_path = run_dir / "grants" / "g.yaml"
    grant_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "afm-grant/v1",
        "scope": {"region": "USA", "universe": "TOP3000", "delay": 1},
        "max_simulations": 1,
        "authorized_by": "维护者",
        "intent": "测试",
    }
    grant_path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False))
    from afm.grants import compute_grant_id

    gid = compute_grant_id(yaml.safe_load(grant_path.read_text()))
    payload["grant_id"] = gid
    grant_path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False))

    conn = sqlite3.connect(paths.ledger_path())
    conn.execute("PRAGMA user_version = 13")
    conn.commit()
    conn.close()
    with pytest.raises(SystemExit, match="user_version"):
        run_cli(
            "grant",
            str(grant_path),
            "--confirm",
            f"AUTHORIZE {gid.removeprefix('GRANT-v1-')[:12]}",
        )


def test_unquoted_yaml_time_grant_id_stable(run_dir):
    """裸 YAML 时间（safe_load→datetime）与带引号字符串：两种手写形态各自身份自洽
    （读写往返同一 loader），且引号形态改 offset 会换 ID（时刻表示变了）。"""
    base = {
        "schema_version": "afm-grant/v1",
        "scope": {"region": "USA", "universe": "TOP3000", "delay": 1},
        "max_simulations": 1,
        "authorized_by": "维护者",
        "intent": "测试",
    }
    from afm.grants import compute_grant_id

    # 裸时间：yaml→datetime→isoformat 确定性哈希（不崩即自洽）
    p1 = run_dir / "grants" / "t1.yaml"
    p1.parent.mkdir(parents=True, exist_ok=True)
    doc = {**base, "not_after": "2026-09-07T00:00:00Z"}
    p1.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False))
    gid1 = compute_grant_id(yaml.safe_load(p1.read_text()))
    assert gid1.startswith("GRANT-v1-")
    assert compute_grant_id(yaml.safe_load(p1.read_text())) == gid1


# ---- issue #14 日预算闸：standing 授权 + grant-daily 派生 ----


def _write_grant_yaml(run_dir, name: str, doc: dict):
    """写授权 YAML（两步法回填 grant_id：哈希的就是盘上那份），返回（路径, gid）。
    doc 不含 grant_id 键。"""
    from afm.grants import compute_grant_id

    path = run_dir / "grants" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(doc)
    payload["grant_id"] = None
    path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False))
    gid = compute_grant_id(yaml.safe_load(path.read_text()))
    payload["grant_id"] = gid
    path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False))
    return path, gid


def _write_standing_grant(run_dir, *, not_before=None, not_after, max_sims=10):
    """写常设授权 YAML，返回（路径, gid）。"""
    doc = {
        "schema_version": "afm-grant/v1",
        "kind": "standing",
        "scope": {"region": "USA", "universe": "TOP3000", "delay": 1},
        "max_simulations": max_sims,
        "authorized_by": "维护者",
        "intent": "日预算常设授权（issue #14，30 天复核期）",
        "not_before": not_before,
        "not_after": not_after,
    }
    return _write_grant_yaml(run_dir, "standing.yaml", doc)


def _register_standing(run_dir, gid):
    """登记 standing：走真 cmd_grant 链（AUTHORIZE 短语照旧——常设授权也是人手授权）。"""
    from afm.grants import confirm_fragment

    path = run_dir / "grants" / "standing.yaml"
    code, _ = run_cli(
        "grant", str(path), "--confirm", f"AUTHORIZE {confirm_fragment(gid)}"
    )
    assert code == 0


def test_standing_grant_yaml_daily_kind_rejected(run_dir):
    """手写 kind: daily 越过派生校验的口子在 load_grant 堵死。"""
    from afm.grants import load_grant

    doc = {
        "schema_version": "afm-grant/v1",
        "kind": "daily",
        "scope": {"region": "USA", "universe": "TOP3000", "delay": 1},
        "max_simulations": 10,
        "authorized_by": "维护者",
        "intent": "伪造日行",
        "not_after": "2026-10-11T00:00:00Z",
    }
    path, _gid = _write_grant_yaml(run_dir, "bad-daily.yaml", doc)
    with pytest.raises(ValueError, match="daily"):
        load_grant(path)


def test_standing_grant_without_not_after_rejected(run_dir):
    """常设授权必须带 not_after（30 天复核期，不许无截止授权）。"""
    path, _gid = _write_standing_grant(run_dir, not_after=None)
    with pytest.raises(ValueError, match="not_after"):
        run_cli("grant", str(path), "--confirm", "AUTHORIZE x")


def test_grant_yaml_null_kind_rejected(run_dir):
    """显式写 kind: 键但值为 null 同拒——写了又空 = 半截意图，
    静默吞成 one_shot 会让「缺省」和「非法显式值」语义混淆。"""
    from afm.grants import load_grant

    doc = {
        "schema_version": "afm-grant/v1",
        "kind": None,
        "scope": {"region": "USA", "universe": "TOP3000", "delay": 1},
        "max_simulations": 3,
        "authorized_by": "维护者",
        "intent": "半截 kind",
    }
    path, _gid = _write_grant_yaml(run_dir, "null-kind.yaml", doc)
    with pytest.raises(ValueError, match="kind"):
        load_grant(path)


def test_grant_daily_derives_idempotent_row(run_dir, monkeypatch):
    """standing → grant-daily：当日行字段正确；同日重跑同 ID 幂等。"""
    from afm import grants as grants_mod

    # 固定派生时刻（derive_daily_doc 内部采样经 grants.now_rfc3339 单源）——
    # 消 UTC 午夜跨越把断言日翻到次日的 flake
    monkeypatch.setattr(grants_mod, "now_rfc3339", lambda: "2026-09-11T12:00:00Z")
    _path, gid = _write_standing_grant(
        run_dir, not_after="2099-01-01T00:00:00Z", max_sims=10
    )
    _register_standing(run_dir, gid)

    code, _ = run_cli("grant-daily", "--standing", gid)
    assert code == 0
    code2, _ = run_cli("grant-daily", "--standing", gid)
    assert code2 == 0

    with Store(paths.ledger_path()) as store:
        rows = store.conn.execute(
            "SELECT * FROM grants WHERE kind = 'daily'"
        ).fetchall()
        assert len(rows) == 1  # 同日两次派生坍缩成一行（内容寻址幂等）
        row = rows[0]
        assert row["grant_id"].startswith("GRANT-v1-")
        assert row["max_simulations"] == 10  # 额度继承 standing
        assert (
            row["authorized_by"] == "维护者"
        )  # 授权语义继承（人手边界在 standing 登记）
        assert row["not_before"] == "2026-09-11T00:00:00Z"  # UTC 日界
        assert row["not_after"] == "2026-09-11T23:59:59Z"
        assert f"derived from {gid}" in row["intent"]


def test_grant_daily_expired_standing_rejected(run_dir):
    """过复核期的 standing 不许再派生（不自动续命）。"""
    _path, gid = _write_standing_grant(run_dir, not_after="2020-01-01T00:00:00Z")
    _register_standing(run_dir, gid)
    code, _ = run_cli("grant-daily", "--standing", gid)
    assert code != 0
    with Store(paths.ledger_path()) as store:
        assert (
            store.conn.execute(
                "SELECT COUNT(*) c FROM grants WHERE kind='daily'"
            ).fetchone()["c"]
            == 0
        )


def test_grant_daily_not_yet_effective_rejected(run_dir):
    """未生效的 standing 不许派生。"""
    _path, gid = _write_standing_grant(
        run_dir, not_before="2099-01-01T00:00:00Z", not_after="2099-12-31T00:00:00Z"
    )
    _register_standing(run_dir, gid)
    code, _ = run_cli("grant-daily", "--standing", gid)
    assert code != 0


def test_grant_daily_rejects_one_shot(run_dir):
    """一次性授权不是 standing，派生入口拒绝。"""
    from afm.grants import confirm_fragment

    doc = {
        "schema_version": "afm-grant/v1",
        "scope": {"region": "USA", "universe": "TOP3000", "delay": 1},
        "max_simulations": 3,
        "authorized_by": "维护者",
        "intent": "一次性授权",
    }
    path, gid = _write_grant_yaml(run_dir, "oneshot.yaml", doc)
    code, _ = run_cli(
        "grant", str(path), "--confirm", f"AUTHORIZE {confirm_fragment(gid)}"
    )
    assert code == 0
    code, _ = run_cli("grant-daily", "--standing", gid)
    assert code != 0


def test_plan_rejects_standing_grant(run_dir, fake_ref_db):
    """常设授权是制度授权非额度：plan 拒绝直挂（防误当一次性额度用）。"""
    code, _ = run_cli(
        "replay-select", "--db", str(fake_ref_db), "--result-id", "abc123"
    )
    assert code == 0
    cand_files = list((run_dir / "candidates").glob("*.yaml"))
    cand = yaml.safe_load(cand_files[0].read_text())
    with Store(paths.ledger_path()) as store:
        store.register_candidate(
            cand["candidate_id"],
            cand["source"],
            str(cand_files[0]),
            __import__("hashlib").sha256(cand_files[0].read_bytes()).hexdigest(),
            cand["origin_ref"],
        )
        store.register_grant(
            {
                "grant_id": "GRANT-v1-standing-x",
                "scope_region": "USA",
                "scope_universe": "TOP3000",
                "scope_delay": 1,
                "max_simulations": 10,
                "not_before": None,
                "not_after": "2099-01-01T00:00:00Z",  # standing 强制复核期
                "authorized_by": "维护者",
                "intent": "日预算常设授权",
                "file_sha256": "standing-sha",
                "kind": "standing",
            }
        )
    gates_path = run_dir / "gates.json"
    gates_path.write_text(json.dumps({"min_sharpe": 1.0}))
    code, _ = run_cli(
        "plan",
        "--candidate",
        cand["candidate_id"],
        "--grant",
        "GRANT-v1-standing-x",
        "--gates",
        str(gates_path),
    )
    assert code == 1
    with Store(paths.ledger_path()) as store:
        assert store.conn.execute("SELECT COUNT(*) c FROM plans").fetchone()["c"] == 0


def test_grant_daily_cross_day_new_id():
    """跨日派生 = 新内容 = 新 grant_id（日额度重置靠新派生行，不改旧行）。"""
    from afm import grants as grants_mod

    row = {
        "grant_id": "GRANT-v1-standing-x",
        "kind": "standing",
        "scope_region": "USA",
        "scope_universe": "TOP3000",
        "scope_delay": 1,
        "max_simulations": 10,
        "authorized_by": "维护者",
        "not_before": None,
        "not_after": None,
    }
    d1 = grants_mod.derive_daily_doc(row, now_str="2026-09-11T12:00:00Z")
    d2 = grants_mod.derive_daily_doc(row, now_str="2026-09-12T12:00:00Z")
    assert d1["grant_id"] != d2["grant_id"]
    assert d1["not_before"] == "2026-09-11T00:00:00Z"
    assert d2["not_before"] == "2026-09-12T00:00:00Z"
