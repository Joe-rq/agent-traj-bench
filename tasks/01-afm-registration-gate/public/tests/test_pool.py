"""issue #135 下半场：平台在池核对层（pool_members · store.observe_pool_members · afm pool）。

分层照 test_submit.py：A 组 storage/schema 原语（自带夹具），B 组 CLI 全流程
（复用 test_pr3_executor 的 Stub 与 test_submit 的驱动）。

**为什么这张表与 submissions 分家**（本文件锁的就是这条边界）：submissions 是
人手记账，认可是前提（触发器强制绑认可因子）、append-only、不可变；本表是平台
事实的缓存，**非认可因子同样成立**（实证 A10jgdgg 是 operational_error 却在池
——那不是漏记账，是结构上没路可记），且可随时重新观测复验。
"""

import sqlite3

import httpx
import pytest
from test_pr3_executor import _patch_wq_client
from test_storage import store, store_with_plan
from test_submit import StatusStub, _drive_to_confirmed

from afm import design_space, paths
from afm.cli.cmd_pool import cmd_pool
from afm.storage import Store

# 夹具注册：pytest 按参数名解析、import 即注册；这里再真实引用一次，
# 免得它们在 ruff 眼里是「未使用」被自动清掉（同 test_submit 的做法；
# store 是 store_with_plan 的依赖）
_FIXTURES = (store, store_with_plan)

# ---- A 组：schema 与 storage 原语 ----


def test_migration_20_21_adds_pool_members(tmp_path):
    """v20 结构库 → init_schema 升到 v21 建表 + 建触发器。

    单列的理由：`test_user_version_guard` 只验「拒开旧/未来版本」与「当前版本
    幂等」，**不验迁移真的跑了**。CREATE 型迁移（19→20、20→21）能靠「旧结构 +
    旧版本号」直接模拟，就该模拟——ALTER 型做不到，那是那边的税（见该测试注释）。
    """
    store = Store(tmp_path / "ledger.db")
    store.init_schema()
    # 退化成 v20 结构：丢掉 v21 才有的表与触发器，版本号一并退回
    store.conn.execute("DROP TRIGGER trg_pool_members_no_regress")
    store.conn.execute("DROP TABLE pool_members")
    store.conn.execute("PRAGMA user_version = 20")
    store.init_schema()
    assert store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pool_members'"
    ).fetchone()
    assert store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger'"
        " AND name='trg_pool_members_no_regress'"
    ).fetchone()
    assert (
        store.conn.execute("PRAGMA user_version").fetchone()[0] == Store._USER_VERSION
    )
    store.close()


def test_migration_21_22_adds_active_delete_guard(tmp_path):
    """v21 结构库 → init_schema 升到 v22 补建 BEFORE DELETE 兜底。

    单列理由同 20→21：CREATE 型迁移能靠「旧结构 + 旧版本号」直接模拟。
    ⚠️ 加触发器**必须**升号——init 在版本相等时直接 return，「IF NOT EXISTS 幂等
    补建」对存量库不会执行（原话见 schema.USER_VERSION 处的轮 19 教训），
    存量库会静默缺这道闸，而本分支的 v21 已经落过库（本机台账）。
    """
    store = Store(tmp_path / "ledger.db")
    store.init_schema()
    store.conn.execute("DROP TRIGGER trg_pool_members_no_active_delete")
    store.conn.execute("PRAGMA user_version = 21")
    store.init_schema()
    assert store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger'"
        " AND name='trg_pool_members_no_active_delete'"
    ).fetchone()
    assert (
        store.conn.execute("PRAGMA user_version").fetchone()[0] == Store._USER_VERSION
    )
    store.close()


def _obs(alpha, status, **over):
    payload = {
        "wq_alpha_id": alpha,
        "platform_status": status,
        "date_submitted": "2026-09-18T02:28:12Z" if status == "ACTIVE" else None,
        "platform_evidence": {"status": status, "stage": "OS"},
    }
    payload.update(over)
    return payload


def _observe(store, *observations, verified_at="2026-09-20T02:00:00Z", source="测试"):
    return store.observe_pool_members(
        list(observations), source=source, verified_at=verified_at
    )


def test_observe_new_refresh_and_first_stamp(store):
    """重复核验**刷新** last_verified_at 与证据，first_verified_at 只在初见写一次。

    这是本表与 submissions 的关键差别：那边一次断言就定死（append-only 不可变），
    这边是可复验的缓存——但「第一次看见」这个事实仍要留住，否则日后答不出
    「它是什么时候进池的」。
    """
    assert _observe(store, _obs("A10QZ7wd", "ACTIVE")) == {
        "new": 1,
        "refreshed": 0,
        "regressed": [],
        "rejected": [],
    }
    assert _observe(
        store,
        _obs(
            "A10QZ7wd", "ACTIVE", platform_evidence={"status": "ACTIVE", "stage": "OS2"}
        ),
        verified_at="2026-09-25T02:00:00Z",
    ) == {"new": 0, "refreshed": 1, "regressed": [], "rejected": []}
    row = store.list_pool_members()[0]
    assert row["first_verified_at"] == "2026-09-20T02:00:00Z"
    assert row["last_verified_at"] == "2026-09-25T02:00:00Z"
    assert (
        "OS2"
        in store.conn.execute(
            "SELECT platform_evidence FROM pool_members WHERE wq_alpha_id = 'A10QZ7wd'"
        ).fetchone()["platform_evidence"]
    )


def test_observe_refuses_downgrade_and_reports(store):
    """在案 ACTIVE 遇上平台报别的状态：**不写、如实报回**。

    「池子只增不减」是假设，平台若证伪它——那是要给人看的事实，不是可以静默吞掉
    的噪声（判据按最坏避开，所以库里保持 ACTIVE；报回让人去查为什么）。
    """
    _observe(store, _obs("A10jgdgg", "ACTIVE"))
    counts = _observe(store, _obs("A10jgdgg", "UNSUBMITTED"))
    assert counts["regressed"] == ["A10jgdgg（在案 ACTIVE，平台现报 UNSUBMITTED）"]
    assert counts["refreshed"] == 0
    assert store.list_pool_members()[0]["platform_status"] == "ACTIVE"  # 分毫未动
    # 首次就是非 ACTIVE 的行不受影响：那不是回退，是新观测
    assert _observe(store, _obs("58QPgPon", "UNSUBMITTED"))["new"] == 1


def test_migration_22_23_adds_replace_guard(tmp_path):
    """v22 结构库 → init_schema 升到 v23 补建 BEFORE INSERT 兜底。

    ⚠️ 同 21→22 的「加触发器也要升号」：init 在版本相等时直接 return，
    「IF NOT EXISTS 幂等补建」对存量库不会执行（本机台账已是 v22）。
    """
    store = Store(tmp_path / "ledger.db")
    store.init_schema()
    store.conn.execute("DROP TRIGGER trg_pool_members_no_replace_regress")
    store.conn.execute("PRAGMA user_version = 22")
    store.init_schema()
    assert store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger'"
        " AND name='trg_pool_members_no_replace_regress'"
    ).fetchone()
    assert (
        store.conn.execute("PRAGMA user_version").fetchone()[0] == Store._USER_VERSION
    )
    store.close()


def test_migration_23_24_adds_rekey_guard(tmp_path):
    """v23 结构库 → init_schema 升到 v24 补建「主键不许改写」臂。

    ⚠️ 同 21→22 / 22→23 的「加触发器也要升号」：init 在版本相等时直接 return，
    「IF NOT EXISTS 幂等补建」对存量库不会执行（本机台账已是 v23）。
    """
    store = Store(tmp_path / "ledger.db")
    store.init_schema()
    store.conn.execute("DROP TRIGGER trg_pool_members_no_rekey")
    store.conn.execute("PRAGMA user_version = 23")
    store.init_schema()
    assert store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger'"
        " AND name='trg_pool_members_no_rekey'"
    ).fetchone()
    assert (
        store.conn.execute("PRAGMA user_version").fetchone()[0] == Store._USER_VERSION
    )
    store.close()


def test_rekey_cannot_displace_another_row(store, tmp_path):
    """`UPDATE OR REPLACE` 换主键顶掉另一行 —— 前三条臂**恰好都不成立**。

    实测复现（2026-09-20 双谱系轮 2 · A 谱系 P1）：裸连接上
      `UPDATE OR REPLACE … SET wq_alpha_id = <另一 ACTIVE 行>, platform_status = 'UNSUBMITTED'`
    把被撞的那条 ACTIVE 行**整行删掉**、换成一条非 ACTIVE 行——库里再也看不见它。
    三条臂逐一落空：臂一看 OLD（被改的那行，非 ACTIVE）不成立；BEFORE INSERT 不参与
    UPDATE；隐式 DELETE 又要 `recursive_triggers=ON`。**这不是「某个输入没覆盖」，
    是「管状态 / 管删除」这个思路本身管不到身份**——故第四臂管身份：主键是平台对象
    标识，改写这个动作本身就该被拒（与状态无关，故对全表、任何连接生效）。
    """
    _observe(store, _obs("A10QZ7wd", "ACTIVE"), _obs("A10jgdgg", "UNSUBMITTED"))
    rekey = (
        "UPDATE OR REPLACE pool_members SET wq_alpha_id = 'A10QZ7wd',"
        " platform_status = 'UNSUBMITTED' WHERE wq_alpha_id = 'A10jgdgg'"
    )
    with pytest.raises(sqlite3.IntegrityError, match="不许改写"), store.atomic() as c:
        c.execute(rekey)
    raw = sqlite3.connect(tmp_path / "ledger.db")
    try:
        assert raw.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
        with pytest.raises(sqlite3.IntegrityError, match="不许改写"):
            raw.execute(rekey)
    finally:
        raw.close()
    # 两行都在，ACTIVE 那条分毫未动——「顶掉」没发生
    assert [
        (r["wq_alpha_id"], r["platform_status"]) for r in store.list_pool_members()
    ] == [("A10QZ7wd", "ACTIVE"), ("A10jgdgg", "UNSUBMITTED")]
    # 只锁**身份**，不锁行：非 ACTIVE 行照旧能刷（陈旧行否则永远清不掉）
    with store.atomic() as conn:
        conn.execute(
            "UPDATE pool_members SET source = '重核' WHERE wq_alpha_id = 'A10jgdgg'"
        )
    assert store.list_pool_members()[1]["source"] == "重核"


def _replace_stmt(alpha: str, status: str) -> str:
    return (
        "INSERT OR REPLACE INTO pool_members (wq_alpha_id, platform_status,"
        " date_submitted, platform_evidence, first_verified_at, last_verified_at,"
        f" source) VALUES ('{alpha}','{status}',NULL,'{{\"status\": \"X\"}}',"
        " '2026-09-20T02:00:00Z','2026-09-20T02:00:00Z','裸 SQL')"
    )


def test_active_row_cannot_be_replaced_away(store, tmp_path):
    """`INSERT OR REPLACE` 换掉 ACTIVE 行 —— **三道**状态/删除臂，各有各的触发面。

    （**第四道**「主键不许改写」管的是身份不是状态，单列在
    `test_rekey_cannot_displace_another_row`——那条不属于 REPLACE 的任一形态。）

    **为什么单列一条**：REPLACE 的冲突解决是「先删旧行、再插新行」，那条隐式 DELETE
    只受 DELETE 触发器管，**且只在 `PRAGMA recursive_triggers = ON` 时触发**——那是
    **连接**设置不是库属性。2026-09-19 #96 双谱系轮 1（codex A-4）就是被这条路的同型
    打过：candidates 的 file_sha256 被 REPLACE 静默换掉。

    三道各管什么（实测出来的分工，不是推演）：
    1. `trg_pool_members_no_regress`（BEFORE UPDATE）：普通 UPDATE 降级；
    2. `trg_pool_members_no_replace_regress`（BEFORE INSERT，v23）：**换态的 REPLACE**
       ——它先于隐式 DELETE 触发，故 Store 连接与裸连接上都由它先挡；
    3. `trg_pool_members_no_active_delete`（BEFORE DELETE）：显式 DELETE，以及
       **同值 REPLACE**（NEW 也是 ACTIVE ⇒ 臂二不成立，靠这条兜）。
    """
    _observe(store, _obs("A10jgdgg", "ACTIVE"))
    # 换态 REPLACE：臂二先挡
    with (
        pytest.raises(sqlite3.IntegrityError, match="不许用 REPLACE"),
        store.atomic() as conn,
    ):
        conn.execute(_replace_stmt("A10jgdgg", "UNSUBMITTED"))
    # 同值 REPLACE：NEW 也是 ACTIVE ⇒ 臂二不成立，靠 BEFORE DELETE 兜（它仍有活干）
    with pytest.raises(sqlite3.IntegrityError, match="不许删"), store.atomic() as conn:
        conn.execute(_replace_stmt("A10jgdgg", "ACTIVE"))
    with pytest.raises(sqlite3.IntegrityError, match="不许删"), store.atomic() as conn:
        conn.execute("DELETE FROM pool_members WHERE wq_alpha_id = 'A10jgdgg'")
    assert store.list_pool_members()[0]["platform_status"] == "ACTIVE"  # 仍是 ACTIVE
    # 非 ACTIVE 行不受这些闸管：平台事实的缓存该能删能刷（陈旧行否则永远清不掉）
    _observe(store, _obs("58QPgPon", "UNSUBMITTED"))
    with store.atomic() as conn:
        conn.execute("DELETE FROM pool_members WHERE wq_alpha_id = '58QPgPon'")
    assert [r["wq_alpha_id"] for r in store.list_pool_members()] == ["A10jgdgg"]

    # ⭐ **裸连接**（recursive_triggers 默认 OFF）：BEFORE DELETE 那条在这条连接上
    # 根本不触发，挡住 REPLACE 的是 v23 的 BEFORE INSERT。这道防线的意义全在此：
    # 把「ACTIVE 不可逆」从**连接设置**提到**库属性**，运维直连/日后工具脚本也拦得住。
    raw = sqlite3.connect(tmp_path / "ledger.db")
    try:
        assert raw.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
        with pytest.raises(sqlite3.IntegrityError, match="不许用 REPLACE"):
            raw.execute(_replace_stmt("A10jgdgg", "UNSUBMITTED"))
        # ⚠️ **已知边界：裸连接上的「同值」REPLACE 拦不住**（NEW 也是 ACTIVE）——
        # 臂二 WHEN 要求 `NEW.platform_status <> 'ACTIVE'`，臂三在 recursive_triggers=OFF
        # 时不触发。但**在池不可逆并未失守**：platform_status 原样是 ACTIVE；
        # 能变的只有 first_verified_at 这类缓存列。
        # **为什么不加第四道闸**：堵 REPLACE 这一种写法并不真收口——同一次改写换成
        # 普通 UPDATE 一样过闸（臂一只挡降级，见下一句实测）。把边界钉成机器凭证，
        # 读者才不会以为「库属性」这四个字已把裸连接上的 REPLACE 全形态盖住。
        raw.execute(_replace_stmt("A10jgdgg", "ACTIVE"))
        raw.execute(
            "UPDATE pool_members SET first_verified_at = '1999-01-01T00:00:00Z'"
            " WHERE wq_alpha_id = 'A10jgdgg'"
        )
        assert raw.execute(
            "SELECT platform_status, first_verified_at FROM pool_members"
            " WHERE wq_alpha_id = 'A10jgdgg'"
        ).fetchone() == ("ACTIVE", "1999-01-01T00:00:00Z")
    finally:
        raw.close()
    assert store.list_pool_members()[0]["platform_status"] == "ACTIVE"


def test_pool_active_predicate_pins_triggers(store):
    """DDL 那两处 `'ACTIVE'` 与 Python 常量**同字**——机器凭证，不是注释承诺。

    触发器 WHEN 只收 SQL 字面量；更要紧的是迁移文本**一经发布即冻结**（旧库重跑的
    是当年那份），所以**不能**把常量插值进 DDL——那会让「新库用新值、老库用旧值」
    而无人察觉，比字面量更坏。SQL 层写不了引用，就把那份「单源」钉在测试上：
    断言**装进库里的** sqlite_master 文本（不只是模板），与
    `test_terminal_trigger_pins_decision_effect` 同款。
    """
    from afm import schema as schema_mod
    from afm.storage import POOL_ACTIVE_STATUS

    needle = f"= '{POOL_ACTIVE_STATUS}'"
    # **三道臂一道不许漏**：只顾着新加的那道、漏掉早先的，正是「判据多处定义」的
    # 另一种形态（双谱系轮 2 · A 谱系 P2：v23 新臂当初就漏在循环外）。
    # 第四道（no_rekey）管的是**身份**不是状态，文本里没有状态字面量，故不在此列
    # ——它由 test_migration_23_24_adds_rekey_guard 断言装机。
    for trg, template in (
        ("trg_pool_members_no_regress", schema_mod._POOL_MEMBERS_DDL),
        (
            "trg_pool_members_no_active_delete",
            schema_mod._POOL_MEMBERS_DELETE_GUARD,
        ),
        (
            "trg_pool_members_no_replace_regress",
            schema_mod._POOL_MEMBERS_INSERT_GUARD,
        ),
    ):
        assert needle in template, f"模板 {trg} 没钉常量"
        installed = store.conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = ?", (trg,)
        ).fetchone()[0]
        assert needle in installed, f"装到库里的 {trg} 没钉 {POOL_ACTIVE_STATUS}"


def test_pool_active_sql_variants_agree(store, tmp_path):
    """三条消费路径（裸列名 SQL / 带 `p.` 别名的 SQL / `pool_staleness` 的计数）
    **同解**——判据只有一处定义，这几条都是它的出口。

    出口各写一遍就是第二份真相的入口：别名版漂了（比如写成 `p.status`），禁区判据
    静默少认而计数照旧印——正是本 PR 要治的那种盲态。同 `DENOMINATOR_B_SQL` 的等价测试。
    """
    from afm.storage import POOL_ACTIVE_SQL, POOL_ACTIVE_SQL_P, POOL_ACTIVE_STATUS

    _observe(store, _obs("A10QZ7wd", "ACTIVE"), _obs("A10jgdgg", "UNSUBMITTED"))
    bare = {
        r["wq_alpha_id"]
        for r in store.conn.execute(
            f"SELECT wq_alpha_id FROM pool_members WHERE {POOL_ACTIVE_SQL}"
        )
    }
    aliased = {
        r["wq_alpha_id"]
        for r in store.conn.execute(
            f"SELECT p.wq_alpha_id FROM pool_members p WHERE {POOL_ACTIVE_SQL_P}"
        )
    }
    py = {
        r["wq_alpha_id"]
        for r in store.list_pool_members()
        if r["platform_status"] == POOL_ACTIVE_STATUS
    }
    assert bare == aliased == py == {"A10QZ7wd"}
    # 第三条出口：`design next` 印给人看的那个数，走的是同一句判据
    assert design_space.pool_staleness(tmp_path / "ledger.db")["n_active"] == len(bare)


def test_observe_rejects_bad_row_without_killing_batch(store):
    """一行坏形态不楔死整层：**逐条丢弃并点名**，同批其余照常落库。

    三路评审各自实测到同一形状（微秒级 `dateSubmitted`、证据里带换行）——原实现
    整批回滚 0 行。这不只是浪费 N 次网络 GET：平台若长期这么返回，**每次核对都同样
    失败，这层就永久停更**（换个成因的盲窗，正是本 PR 要治的病）。观测之间彼此独立，
    一行坏值没理由绑架其余各条；坏行必须**点名**，静默少记一条同样是病。
    """
    counts = _observe(
        store,
        _obs("A10QZ7wd", "ACTIVE"),
        _obs("A10jgdgg", "ACTIVE", date_submitted="2026-09-18T22:28:12.123456-04:00"),
        _obs("Wjb8rvJG", "ACTIVE", platform_evidence={"status": "ACTIVE\nBAD"}),
    )
    assert counts["new"] == 1
    assert len(counts["rejected"]) == 2
    assert any("A10jgdgg" in r for r in counts["rejected"])
    assert any("Wjb8rvJG" in r for r in counts["rejected"])
    assert [r["wq_alpha_id"] for r in store.list_pool_members()] == ["A10QZ7wd"]
    # 约束/连接类异常不在逐条容错之列：那是本仓自己的 bug，该响亮上抛
    with pytest.raises(sqlite3.IntegrityError, match="不许删"):
        store.conn.execute("DELETE FROM pool_members WHERE wq_alpha_id = 'A10QZ7wd'")


def test_observe_input_gates(store):
    """入口自检：**直调本方法与 CLI 同一套**，不留绕过口。

    第一道是远端 ID 域——坏值落库会在设计空间 JOIN 时静默失配（那一格永远看不
    见在池），比响亮报错危险得多。
    """
    with pytest.raises(ValueError, match="wq_alpha_id"):
        _observe(store, _obs("  ", "ACTIVE"))
    with pytest.raises(ValueError, match="wq_alpha_id"):
        _observe(store, _obs("A10jgdgg\n", "ACTIVE"))
    with pytest.raises(ValueError, match="platform_status"):
        _observe(store, _obs("A10jgdgg", "  "))
    # 非字符串也要走同一条受控出口：`_text_gate` 内部是 `str(value)`，None 会被它
    # 当成「"None"这个字符串」放行，随后 `.strip()` 抛 AttributeError（评审点名）
    with pytest.raises(ValueError, match="platform_status"):
        _observe(store, _obs("A10jgdgg", None))
    with pytest.raises(ValueError, match="source"):
        _observe(store, _obs("A10jgdgg", "ACTIVE"), source=" ")
    with pytest.raises(ValueError, match="source"):
        _observe(store, _obs("A10jgdgg", "ACTIVE"), source=None)
    with pytest.raises(ValueError, match="verified_at"):
        store.observe_pool_members(
            [_obs("A10jgdgg", "ACTIVE")], source="测试", verified_at=None
        )


def test_date_submitted_normalized_to_utc_z(store):
    """平台给的是带 offset 的时间（-04:00），落库必须归一成 UTC Z。

    混 offset 落库会让日后的字符串比较判错过期——同一纪律见 grants 时限列。
    """
    _observe(
        store, _obs("A10QZ7wd", "ACTIVE", date_submitted="2026-09-10T09:33:36-04:00")
    )
    assert store.list_pool_members()[0]["date_submitted"] == "2026-09-10T13:33:36Z"


def test_pool_staleness_read_only(tmp_path, store_with_plan):
    """design next 的旁注数据源：只读查询，且**把「核过不在池」与「没核过」分开**。"""
    from test_storage import complete

    store = store_with_plan
    db = tmp_path / "ledger.db"
    store.create_attempt("ATT-1", "PLAN-v1-bbbb", "idem-1")
    # 走合法路径落 wq_alpha_id（触发器拒在 created 预填——远端标识只能随状态
    # 迁移首次落位，那是别处的不变式，这里没理由绕）
    complete(store, "ATT-1", wq_alpha_id="A10QZ7wd")

    assert design_space.pool_staleness(db) == {
        "n_verified": 0,
        "n_active": 0,
        "last_at": None,
        "n_unverified": 1,  # 手上有一个 alpha，从没核过
    }
    _observe(store, _obs("A10QZ7wd", "ACTIVE"))
    assert design_space.pool_staleness(db) == {
        "n_verified": 1,
        "n_active": 1,
        "last_at": "2026-09-20T02:00:00Z",
        "n_unverified": 0,
    }


def test_pool_staleness_none_without_layer(tmp_path, store):
    """旧台账（无 pool_members）→ None，让调用方如实说「这一层缺位」而非报 0。"""
    db = tmp_path / "ledger.db"
    store.conn.execute("DROP TABLE pool_members")
    store.conn.commit()
    assert design_space.pool_staleness(db) is None


# ---- B 组：CLI 全流程 ----


class _Args:
    """cmd_pool 直调参数（本命令无选项，占位对象即可）。"""


@pytest.fixture
def pool_run_dir(run_dir):
    """已确认的认可因子 + 一个已落账 alpha（复用 test_submit 的驱动）。"""
    alpha = _drive_to_confirmed(run_dir)
    return alpha


def test_cmd_pool_records_and_reports_gap(pool_run_dir, monkeypatch, capsys):
    """端到端：拉到 ACTIVE ⇒ 落核对层 + 报「在池但账本无记账」的差集。

    这正是 10 天盲窗的形状——平台在池、账本无路可记，而设计器只看账本。
    """
    alpha = pool_run_dir
    stub = StatusStub()
    stub.status = "ACTIVE"
    stub.stage = "OS"
    stub.date_submitted = "2026-09-18T01:56:31-04:00"
    _patch_wq_client(monkeypatch, stub.client)

    assert cmd_pool(_Args()) == 0
    out = capsys.readouterr().out
    assert "差集 1 条" in out and alpha in out
    assert "afm submit" in out  # 回填指引随差集一起给

    with Store(paths.ledger_path(), official_only=False) as store:
        pool = store.list_pool_members()
    assert [(r["wq_alpha_id"], r["platform_status"]) for r in pool] == [
        (alpha, "ACTIVE")
    ]
    assert pool[0]["date_submitted"] == "2026-09-18T05:56:31Z"  # -04:00 已归一
    assert pool[0]["source"] == "afm pool"
    # 核对层 ≠ 记账层：submissions 一个字节没动（两条路的边界）
    assert store.get_submission(alpha, "active") is None


def test_cmd_pool_stops_batch_on_rate_limit(run_dir, monkeypatch, capsys):
    """429 是**账号级**信号：提前停下，不降级成「单条失败」继续打。

    仓内正例：datafields 按 Retry-After 退避 + 上限 loud 停；wq_client 自己也写着
    「调用方应停下等待」。把它当单条失败吞掉 = 剩下的 N 条背靠背再打（有锁号风险），
    且失败被记成「这条拉不到」——诊断方向都错了。
    """
    from test_storage import GRANT, PLAN, complete

    with Store(paths.ledger_path(), official_only=False) as store:
        store.register_candidate(
            "CAND-v1-cccc", "replay", "candidates/c1.yaml", "hash1", "result:c1"
        )
        store.register_grant(dict(GRANT))
        store.create_plan(dict(PLAN))
        for i, alpha in enumerate(("A10QZ7wd", "A10jgdgg"), 1):
            store.create_attempt(f"ATT-{i}", PLAN["plan_id"], f"idem-{i}")
            complete(store, f"ATT-{i}", wq_alpha_id=alpha)

    class _Throttled(StatusStub):
        """每条 /alphas/{id} 都回 429 + Retry-After——装配继承，只覆写这一支。

        自记 `alpha_gets` 而不是复用 `requests`：后者连鉴权那支也算，数不出
        「打了几条 alpha」。"""

        def __init__(self):
            super().__init__()
            self.alpha_gets = 0

        def handler(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/alphas/"):
                self.alpha_gets += 1
                return httpx.Response(429, headers={"Retry-After": "30"})
            return super().handler(request)

    stub = _Throttled()
    _patch_wq_client(monkeypatch, stub.client)
    assert cmd_pool(_Args()) == 1
    out = capsys.readouterr().out
    assert "平台限流" in out and "30" in out
    assert stub.alpha_gets == 1  # 两个 alpha 只打了一条：没有背靠背重打
    # 首条就 429 ⇒ 一条观测都没落：不能报「核对层已更新」（那是在说没发生的事）
    assert "核对层未动" in out and "核对层已更新" not in out


def test_cmd_pool_stops_batch_when_auth_is_rate_limited(run_dir, monkeypatch, capsys):
    """**认证端点**回 429 也要提前停批——不是「这一条拉不到」。

    最坏的放大形态：认证被限流 ⇒ 每条 alpha 的 `_ensure_auth` 都重发认证 POST，
    对着正在限流的端点连打 N 次（2026-09-20 双谱系轮 2 · A 谱系 P1）。改法在
    `wq_client.authenticate`：429 抛 `RateLimited`（⊂ WQError），这里那条既有的
    `except RateLimited` 就接住了。

    **两个 alpha 是刻意的**（改前实测的对照）：改前本测试红在「平台限流」那条断言上，
    实际输出是 `⚠️ 2 条拉取失败：A10QZ7wd（WQError: WQ 认证异常（status=429））· A10jgdgg（…）`
    ——认证被限流，却逐条记成「这两条拉不到」，且认证 POST 打满 2 次。
    """
    from test_storage import GRANT, PLAN, complete

    with Store(paths.ledger_path(), official_only=False) as store:
        store.register_candidate(
            "CAND-v1-cccc", "replay", "candidates/c1.yaml", "hash1", "result:c1"
        )
        store.register_grant(dict(GRANT))
        store.create_plan(dict(PLAN))
        for i, alpha in enumerate(("A10QZ7wd", "A10jgdgg"), 1):
            store.create_attempt(f"ATT-{i}", PLAN["plan_id"], f"idem-{i}")
            complete(store, f"ATT-{i}", wq_alpha_id=alpha)

    class _AuthThrottled(StatusStub):
        """认证端点恒 429——装配继承，只覆写这一支（同 _Throttled 的写法）。"""

        def __init__(self):
            super().__init__()
            self.auth_posts = 0

        def handler(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/authentication":
                self.auth_posts += 1
                return httpx.Response(429, headers={"Retry-After": "60"})
            return super().handler(request)

    stub = _AuthThrottled()
    _patch_wq_client(monkeypatch, stub.client)
    assert cmd_pool(_Args()) == 1
    out = capsys.readouterr().out
    assert "平台限流" in out and "60" in out
    assert stub.auth_posts == 1  # 关键：两个 alpha，只认证了一次
    assert "核对层未动" in out


def test_cmd_pool_reports_rejected_rows(pool_run_dir, monkeypatch, capsys):
    """形态不符的行**点名报回**、不拖垮整批——但也不是静默少记一条。

    静默少记正是本 PR 要治的病（设计器看不见池里的东西）；这里换个成因，处置相同：
    照实说、非零退出。
    """
    alpha = pool_run_dir
    stub = StatusStub()
    stub.status = "ACTIVE"
    stub.date_submitted = "2026-09-18T22:28:12.123456-04:00"  # 微秒：平台形态漂移
    _patch_wq_client(monkeypatch, stub.client)

    assert cmd_pool(_Args()) == 1
    out = capsys.readouterr().out
    # 点名到 alpha + 说清原因（「哪条、为什么」缺一就还得人来猜）
    assert "形态不符" in out and alpha in out and "秒级" in out
    # 拿到了观测但一行没写成 ⇒ 领头那句必须是「未动」。「已更新：新增 0」把没发生的
    # 事说成发生了——**判据是「写成几行」不是「拿到几条」**（轮 3 · A 谱系 P2）
    assert "核对层未动" in out and "核对层已更新" not in out
    with Store(paths.ledger_path(), official_only=False) as store:
        assert store.list_pool_members() == []


def test_cmd_pool_no_gap_when_unsubmitted(pool_run_dir, monkeypatch, capsys):
    """不在池（UNSUBMITTED）也落一行，但**不报差集**——把「核过不在池」与
    「没核过」分开，差集才不会把没核过的当成不在池。"""
    stub = StatusStub()  # 默认 UNSUBMITTED / IS
    _patch_wq_client(monkeypatch, stub.client)

    assert cmd_pool(_Args()) == 0
    out = capsys.readouterr().out
    assert "差集为空" in out and "平台 ACTIVE 0 个" in out

    with Store(paths.ledger_path(), official_only=False) as store:
        assert store.list_pool_members()[0]["platform_status"] == "UNSUBMITTED"
        # 核过 ⇒ 不再算「未核对」
        assert design_space.pool_staleness(paths.ledger_path())["n_unverified"] == 0


def test_cmd_pool_single_failure_does_not_abort(pool_run_dir, monkeypatch, capsys):
    """单条拉取失败不拖垮整批：已拿到的照常落库，失败的报回、非零退出。

    「永不停摆」在核对层的落法——一条挂了不该让整轮白跑（下次核对会重试漏的那些）。
    """

    class _Flaky(StatusStub):
        """每条 /alphas/{id} 都抛连接错——只覆写 handler，装配继承（同
        test_submit 的 StatusStub 给自己加分支的写法，不重造 client）。"""

        def handler(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/alphas/"):
                raise httpx.ConnectError("模拟网络故障")
            return super().handler(request)

    _patch_wq_client(monkeypatch, _Flaky().client)
    assert cmd_pool(_Args()) == 1
    err = capsys.readouterr().err
    assert "拉取失败" in err
