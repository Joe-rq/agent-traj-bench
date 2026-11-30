"""datafields 拉取与缓存测试（issue #32 PR1）：分页/退避契约 + 缓存 roundtrip。

get_page 注入式 stub——网络层不进测试；真实拉取走 CLI 冒烟（人在场，
零额度）。字段名全为假名。
"""

import errno
import json
import os

import pytest

from afm import datafields


def _page(ids, *, total_hint=None):
    body = {
        "count": total_hint if total_hint is not None else len(ids),
        "results": [
            {"id": i, "type": "MATRIX", "dataset": {"id": "fake_ds"}} for i in ids
        ],
    }
    return 200, body


# --- 拉取：分页与退避 ---


def test_fetch_paginates_until_short_batch():
    """满页继续翻、短页收尾（< PAGE_LIMIT 即末页）。"""

    calls = []

    def get_page(offset):
        calls.append(offset)
        if offset == 0:
            return _page([f"f{i}" for i in range(datafields.PAGE_LIMIT)], total_hint=52)
        return _page(["f_tail_a", "f_tail_b"], total_hint=52)

    sleeps = []
    cache = datafields.fetch_datafields(
        get_page, sleep=sleeps.append, now_fn=lambda: "2026-09-13T00:00:00+00:00"
    )
    assert calls == [0, datafields.PAGE_LIMIT]
    assert len(cache.fields) == datafields.PAGE_LIMIT + 2
    assert cache.fetched_at == "2026-09-13T00:00:00+00:00"
    # 翻页间隔（预防性限速）
    assert sleeps == [datafields.THROTTLE_SECONDS]


def test_fetch_429_backoff_then_success():
    """429 退避重试，恢复 200 后继续（probe 实证路径）。"""
    state = {"n": 0}
    sleeps = []

    def get_page(offset):
        state["n"] += 1
        if state["n"] <= 2:
            return 429, {}
        return _page(["f_only"])

    cache = datafields.fetch_datafields(
        get_page, sleep=sleeps.append, now_fn=lambda: "t"
    )
    assert [f.id for f in cache.fields] == ["f_only"]
    assert sleeps == [datafields.RETRY_429_SECONDS] * 2


def test_fetch_429_beyond_limit_raises_loud():
    """连续 429 超上限 loud 停——不死循环、不写半截缓存。"""

    def get_page(_offset):
        return 429, {}

    sleeps = []
    with pytest.raises(RuntimeError, match="429"):
        datafields.fetch_datafields(get_page, sleep=sleeps.append, now_fn=lambda: "t")
    assert len(sleeps) == datafields.MAX_429_RETRIES


def test_fetch_non_200_raises():
    def get_page(_offset):
        return 500, {"detail": "boom"}

    with pytest.raises(RuntimeError, match="status=500"):
        datafields.fetch_datafields(get_page, sleep=lambda _s: None, now_fn=lambda: "t")


def test_fetch_results_not_list_raises():
    def get_page(_offset):
        return 200, {"count": 1, "results": {"not": "a list"}}

    with pytest.raises(RuntimeError, match="契约漂移"):
        datafields.fetch_datafields(get_page, sleep=lambda _s: None, now_fn=lambda: "t")


def test_fetch_zero_fields_refuses_empty_cache():
    """零有效字段拒写——缺 id 的行被行级闸拒（旧「静默滤行后拒空」路径已废）。"""

    def get_page(_offset):
        return 200, {"count": 1, "results": [{"type": "MATRIX"}]}

    with pytest.raises(RuntimeError, match="必填项"):
        datafields.fetch_datafields(get_page, sleep=lambda _s: None, now_fn=lambda: "t")


def test_fetch_row_level_validation_refuses_bad_rows():
    """行级严格校验（codex 轮 1 P1）：缺 id/缺 type/非 dict 任一坏行整体拒。

    旧版静默滤行后行数可与 count 恰好相符——缓存照样窄化，测试还把静默
    行为钉住过（钉的是实现现状不是正确行为）。"""
    import pytest as _pytest

    def get_page(_offset):
        return 200, {
            "count": 3,
            "results": [
                {"id": "f_ok", "type": "MATRIX", "dataset": {"id": "ds"}},
                {"type": "MATRIX"},  # 无 id
                "not-a-dict",
            ],
        }

    with _pytest.raises(RuntimeError, match="必填项"):
        datafields.fetch_datafields(get_page, sleep=lambda _s: None, now_fn=lambda: "t")


def test_fetch_row_missing_type_refuses():
    """缺 type 的行拒收——type 漂移会让 matrix_ids 静默清空窄化开族池。"""

    def get_page(_offset):
        return 200, {
            "count": 1,
            "results": [{"id": "f_a", "dataset": {"id": "ds"}}],
        }

    with pytest.raises(RuntimeError, match="必填项"):
        datafields.fetch_datafields(get_page, sleep=lambda _s: None, now_fn=lambda: "t")


def test_fetch_duplicate_id_refuses():
    """重复 id 拒收（重叠页/平台重复行——统计失真）。"""

    def get_page(_offset):
        return _page(["f_a", "f_a"], total_hint=2)

    with pytest.raises(RuntimeError, match="重复"):
        datafields.fetch_datafields(get_page, sleep=lambda _s: None, now_fn=lambda: "t")


# --- 缓存 roundtrip ---


def _fake_cache():
    # f_a 带全套富元数据、f_b/f_c 不带——一次覆盖「有」与「无」两种形态，
    # roundtrip 等值断言同时证明 None 与实值都能原样往返
    return datafields.DatafieldsCache(
        fetched_at="2026-09-13T00:00:00+00:00",
        fields=[
            datafields.DataField(
                id="f_a",
                type="MATRIX",
                dataset="ds1",
                description="A fake field.",
                dataset_name="Fake Dataset",
                subcategory_name="Fake Sub",
                coverage=0.44,
                user_count=299,
                alpha_count=438,
                date_created="2026-03-01",
                date_coverage=1.0,
            ),
            datafields.DataField(id="f_b", type="VECTOR", dataset="ds1"),
            datafields.DataField(id="f_c", type="MATRIX", dataset="ds2"),
        ],
    )


def test_cache_roundtrip(tmp_path):
    path = tmp_path / "datafields-cache.json"
    datafields.save_cache(_fake_cache(), path)
    loaded = datafields.load_cache(path)
    assert loaded == _fake_cache()


def test_cache_matrix_ids_filters_type():
    assert _fake_cache().matrix_ids() == ["f_a", "f_c"]


def test_cache_field_stats_map_projects_trio():
    """字段名 → 三元组投影（issue #92）：三数各就各位、缺值落 None。

    与 `description_map` 同族（全类型超集投影）⇒ f_b（VECTOR）也在 map 里，
    值是 FieldStats(None, None, None)——渲染层逐值如实写「无」的前提。
    """
    stats = _fake_cache().field_stats_map()
    assert stats == {
        "f_a": datafields.FieldStats(coverage=0.44, alpha_count=438, user_count=299),
        "f_b": datafields.FieldStats(),
        "f_c": datafields.FieldStats(),
    }


def test_cache_missing_returns_none(tmp_path):
    assert datafields.load_cache(tmp_path / "nope.json") is None


def test_cache_wrong_schema_raises(tmp_path):
    path = tmp_path / "datafields-cache.json"
    path.write_text(
        json.dumps({"schema_version": "something-else", "fields": []}), encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="schema"):
        datafields.load_cache(path)


def test_cache_empty_fields_raises(tmp_path):
    path = tmp_path / "datafields-cache.json"
    payload = {
        "schema_version": datafields.SCHEMA_VERSION,
        "fetched_at": "t",
        "scope": datafields.SCOPE_PARAMS,
        "fields": [],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    # match 用「缺失/为空」锚定本分支——泛词 "fields" 会错配 scope 分支
    # 消息尾部的命令串（deepseek 轮 2 抓的测试意图漂移）
    with pytest.raises(RuntimeError, match="缺失/为空"):
        datafields.load_cache(path)


def test_type_and_dataset_counts():
    cache = _fake_cache()
    assert cache.type_counts() == {"MATRIX": 2, "VECTOR": 1}
    assert cache.dataset_counts() == {"ds1": 2, "ds2": 1}


# --- 真实装配闭包 ---


class _StubResp:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class _StubInner:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def get(self, path, params=None):
        self.calls.append((path, params))
        return self.responses.pop(0)


def test_wq_get_page_assembles_params():
    """真实装配：路径/scope/limit/offset 逐字进查询参数。"""
    inner = _StubInner([_StubResp(200, {"results": []})])
    client = type("C", (), {"_client": inner})()
    status, _body = datafields.wq_get_page(client, 50)
    assert status == 200
    path, params = inner.calls[0]
    assert path == "/data-fields"
    assert params == {
        **datafields.SCOPE_PARAMS,
        "limit": datafields.PAGE_LIMIT,
        "offset": 50,
    }


# --- 防半截三护栏（pr-ready 三路审计 P1/P2：短页启发式区分不了「到头」与「平台打嗝」） ---


def test_fetch_missing_results_key_raises():
    """中段缺 results 键 loud 抛——200+坏体不得静默当末页收尾写半截缓存。"""

    def get_page(_offset):
        return 200, {"count": 10}

    with pytest.raises(RuntimeError, match="缺 results 键"):
        datafields.fetch_datafields(get_page, sleep=lambda _s: None, now_fn=lambda: "t")


def test_fetch_body_not_dict_raises():
    """200+数组体 loud 抛（body.get 会 AttributeError 的契约面统一收口）。"""

    def get_page(_offset):
        return 200, ["not", "a", "dict"]

    with pytest.raises(RuntimeError, match="非 JSON 对象"):
        datafields.fetch_datafields(get_page, sleep=lambda _s: None, now_fn=lambda: "t")


def test_fetch_first_page_requires_count():
    """首页缺有效 count 拒拉——终检失去锚点，fail-closed 不静默降级。"""

    def get_page(_offset):
        return 200, {"results": [{"id": "f_a", "type": "MATRIX"}]}

    with pytest.raises(RuntimeError, match="缺有效 count"):
        datafields.fetch_datafields(get_page, sleep=lambda _s: None, now_fn=lambda: "t")


def test_fetch_count_mismatch_refuses_half_cache():
    """count 终检：短页早断（rows < count）→ 疑似半截拒写。"""

    def get_page(_offset):
        return _page(["f_a", "f_b"], total_hint=100)

    with pytest.raises(RuntimeError, match="半截"):
        datafields.fetch_datafields(get_page, sleep=lambda _s: None, now_fn=lambda: "t")


def test_fetch_page_cap_raises_on_offset_drift():
    """页数帽：平台无视 offset 恒回满页 → 超 ceil(count/limit)+2 loud 拒（不无限翻）。"""
    calls = {"n": 0}

    def get_page(_offset):
        calls["n"] += 1
        return _page([f"f{i}" for i in range(datafields.PAGE_LIMIT)], total_hint=100)

    # count=100 → cap = 2+2 = 4 页；第 5 页超帽
    with pytest.raises(RuntimeError, match="翻页超上限"):
        datafields.fetch_datafields(get_page, sleep=lambda _s: None, now_fn=lambda: "t")
    assert calls["n"] == 5


def test_fetch_exact_multiple_terminates_cleanly():
    """整倍数结尾：count=100，2 满页（PAGE_LIMIT=50）后第 3 页空 results（有键）→ 安全收尾过终检。"""
    state = {"offset": -1}

    def get_page(offset):
        state["offset"] = offset
        if offset < 100:
            return _page(
                [f"f{offset + i}" for i in range(datafields.PAGE_LIMIT)],
                total_hint=100,
            )
        return _page([], total_hint=100)

    cache = datafields.fetch_datafields(
        get_page, sleep=lambda _s: None, now_fn=lambda: "t"
    )
    assert len(cache.fields) == 100
    assert state["offset"] == 100  # 越界请求恰一次


def test_fetch_offset_steps_by_actual_batch_size():
    """服务器单页超发（60 > limit）→ offset 按实收步进，不重不漏。"""
    calls = []

    def get_page(offset):
        calls.append(offset)
        if offset == 0:
            # 超发页 60 条 + 次页 40 条 = 100 = count（名字按 offset 区分防撞查重）
            return _page([f"f{offset + i}" for i in range(60)], total_hint=100)
        return _page([f"f{offset + i}" for i in range(40)], total_hint=100)

    cache = datafields.fetch_datafields(
        get_page, sleep=lambda _s: None, now_fn=lambda: "t"
    )
    assert calls == [0, 60]
    assert len(cache.fields) == 100


# --- wq_get_page：200 解析失败 loud（审计 P1：吞异常=中段坏页静默截断） ---


class _BadJsonResp:
    status_code = 200

    def json(self):
        raise ValueError("Expecting value")


def test_wq_get_page_200_invalid_json_raises():
    inner = _StubInner([_BadJsonResp()])
    client = type("C", (), {"_client": inner})()
    with pytest.raises(RuntimeError, match="非合法 JSON"):
        datafields.wq_get_page(client, 0)


# --- load_cache：坏形态统一 RuntimeError（CLI 只捕它——裸抛会砸 traceback） ---


def test_load_cache_corrupt_json_raises_runtime_error(tmp_path):
    path = tmp_path / "datafields-cache.json"
    path.write_text('{"schema_version": "afm-datafields', encoding="utf-8")
    with pytest.raises(RuntimeError, match="重刷"):
        datafields.load_cache(path)


def test_load_cache_non_dict_raises(tmp_path):
    path = tmp_path / "datafields-cache.json"
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(RuntimeError, match="非 JSON 对象"):
        datafields.load_cache(path)


def test_load_cache_filtered_empty_raises(tmp_path):
    """fields 非空但全无有效 id → 过滤后零字段拒（绕过「拒空」契约=开族池静默缺块）。"""
    path = tmp_path / "datafields-cache.json"
    payload = {
        "schema_version": datafields.SCHEMA_VERSION,
        "fetched_at": "t",
        "scope": datafields.SCOPE_PARAMS,
        "fields": [{"no_id": 1}],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(RuntimeError, match="必填项"):
        datafields.load_cache(path)


def test_load_cache_missing_fetched_at_raises(tmp_path):
    path = tmp_path / "datafields-cache.json"
    payload = {
        "schema_version": datafields.SCHEMA_VERSION,
        "scope": datafields.SCOPE_PARAMS,
        "fields": [{"id": "f_a", "type": "MATRIX", "dataset": {"id": "ds"}}],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(RuntimeError, match="fetched_at"):
        datafields.load_cache(path)


# --- 双谱系轮 1 补充防线（codex/deepseek-flash） ---


def test_load_cache_scope_mismatch_refuses(tmp_path):
    """scope 错配拒载——换 region 后旧缓存不得被静默使用（codex P1）。"""
    path = tmp_path / "datafields-cache.json"
    payload = {
        "schema_version": datafields.SCHEMA_VERSION,
        "fetched_at": "t",
        "scope": {"region": "CHN"},
        "fields": [{"id": "f_a", "type": "MATRIX", "dataset": {"id": "ds"}}],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(RuntimeError, match="scope"):
        datafields.load_cache(path)


def test_load_cache_duplicate_id_refuses(tmp_path):
    """手写缓存重复 id 拒载（与 fetch 同一条查重闸）。"""
    path = tmp_path / "datafields-cache.json"
    row = {"id": "f_a", "type": "MATRIX", "dataset": {"id": "ds"}}
    payload = {
        "schema_version": datafields.SCHEMA_VERSION,
        "fetched_at": "t",
        "scope": datafields.SCOPE_PARAMS,
        "fields": [row, dict(row)],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(RuntimeError, match="重复"):
        datafields.load_cache(path)


def test_load_cache_row_level_validation_refuses(tmp_path):
    """load 行级闸与 fetch 同构：缺 type 的行拒载（不留第二套口径）。"""
    path = tmp_path / "datafields-cache.json"
    payload = {
        "schema_version": datafields.SCHEMA_VERSION,
        "fetched_at": "t",
        "scope": datafields.SCOPE_PARAMS,
        "fields": [{"id": "f_a", "dataset": {"id": "ds"}}],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(RuntimeError, match="必填项"):
        datafields.load_cache(path)


def test_wq_get_page_network_error_converted():
    """httpx 网络异常转 RuntimeError（一句话收口，codex 轮 1 P1）。"""
    import httpx

    class _BoomInner:
        def get(self, _path, params=None):
            raise httpx.ConnectError("connection refused")

    client = type("C", (), {"_client": _BoomInner()})()
    with pytest.raises(RuntimeError, match="请求失败"):
        datafields.wq_get_page(client, 0)


# --- 轮 2 复核补：覆盖缺口与页帽边界（codex P3 / deepseek P2） ---


def test_fetch_non_dict_row_branch_covered():
    """非 dict 行独立覆盖（轮 2 复核：旧用例在缺 id 行即抛，此分支走不到）。"""

    def get_page(_offset):
        return 200, {
            "count": 1,
            "results": ["not-a-dict"],
        }

    with pytest.raises(RuntimeError, match="非 JSON 对象"):
        datafields.fetch_datafields(get_page, sleep=lambda _s: None, now_fn=lambda: "t")


def test_fetch_page_cap_clamps_huge_count():
    """超大 count 的绝对帽：cap 钳到 MAX_PAGES（200），201 满页即拒。"""
    calls = {"n": 0}

    def get_page(_offset):
        calls["n"] += 1
        return _page(
            [f"f{calls['n']}_{i}" for i in range(datafields.PAGE_LIMIT)],
            total_hint=10_000_000,
        )

    with pytest.raises(RuntimeError, match="翻页超上限"):
        datafields.fetch_datafields(get_page, sleep=lambda _s: None, now_fn=lambda: "t")
    assert calls["n"] == datafields.MAX_PAGES + 1


def test_fetch_full_pages_then_empty_page_beats_cap():
    """deepseek 轮 2 P2：恰好 N 满页 + 1 空页收尾（整倍数撞帽形态）不得误拒。"""
    calls = {"n": 0}

    def get_page(_offset):
        calls["n"] += 1
        if calls["n"] <= datafields.MAX_PAGES:
            return _page(
                [f"f{calls['n']}_{i}" for i in range(datafields.PAGE_LIMIT)],
                total_hint=datafields.MAX_PAGES * datafields.PAGE_LIMIT,
            )
        return _page([], total_hint=datafields.MAX_PAGES * datafields.PAGE_LIMIT)

    cache = datafields.fetch_datafields(
        get_page, sleep=lambda _s: None, now_fn=lambda: "t"
    )
    assert len(cache.fields) == datafields.MAX_PAGES * datafields.PAGE_LIMIT


def test_vector_ids_projection():
    """vector_ids 与 matrix_ids 对称投影（pr-ready sibling S9：原零测试）。"""
    assert _fake_cache().vector_ids() == ["f_b"]


# --- 富元数据（issue #72 PR1：平台行里 9 个被丢弃的键，留 8 个不用 themes）---


def _rich_row(**over):
    row = {
        "id": "f_rich",
        "type": "MATRIX",
        "dataset": {"id": "ds1", "name": "Fake Dataset"},
        "description": "Total amount of accrued liabilities.",
        "subcategory": {"id": "sub-x", "name": "Footnotes"},
        "coverage": 0.44,
        "userCount": 299,
        "alphaCount": 438,
        "dateCreated": "2026-03-01",
        "dateCoverage": 1.0,
    }
    row.update(over)
    return row


def test_fetch_keeps_rich_metadata():
    """描述/分类/覆盖率/拥挤度随行收下——机制卡靠这几栏判语义与拥挤度。"""

    def get_page(offset):
        return 200, {"count": 1, "results": [_rich_row()]}

    cache = datafields.fetch_datafields(get_page, sleep=lambda _s: None)
    f = cache.fields[0]
    assert f.description == "Total amount of accrued liabilities."
    assert f.dataset_name == "Fake Dataset"
    assert f.subcategory_name == "Footnotes"
    assert f.coverage == 0.44
    assert f.user_count == 299
    assert f.alpha_count == 438
    assert f.date_created == "2026-03-01"
    assert f.date_coverage == 1.0


def test_fetch_absent_rich_keys_do_not_refuse_row():
    """可选键缺失落 None，不拒行。

    对着干的负例是「缺 dateCoverage 即拒行」——平台只给约 76% 的字段这个值，
    那样会把两成多的行整片砍掉，正是本模块既有的窄化闸要防的事。
    """

    def get_page(offset):
        return _page(["f_bare"])  # 只有 id/type/dataset.id

    f = datafields.fetch_datafields(get_page, sleep=lambda _s: None).fields[0]
    assert f.id == "f_bare"
    assert f.description is None
    assert f.dataset_name is None
    assert f.subcategory_name is None
    assert f.coverage is None
    assert f.user_count is None
    assert f.alpha_count is None
    assert f.date_created is None
    assert f.date_coverage is None


@pytest.mark.parametrize(
    ("key", "bad", "attr"),
    [
        ("description", 123, "description"),  # 数字不是描述
        ("description", "", "description"),  # 空串等同缺失
        ("coverage", "0.44", "coverage"),  # 字符串不是数值
        ("userCount", 299.5, "user_count"),  # 计数不该是小数
        ("alphaCount", True, "alpha_count"),  # ⚠️ bool 是 int 子类——不排会当 1 收下
        ("dateCreated", ["2026-03-01"], "date_created"),
        ("dateCoverage", False, "date_coverage"),
    ],
)
def test_rich_metadata_type_mismatch_falls_to_none(key, bad, attr):
    """类型不符一律落 None——只丢一个形容词，不丢这一行。

    ⚠️ 两条断言缺一不可：只查「行保住了」的话，bool 当 int 收下这类
    静默污染照样能过（反证核验抓到的空转，2026-09-16）。
    """

    def get_page(offset):
        return 200, {"count": 1, "results": [_rich_row(**{key: bad})]}

    f = datafields.fetch_datafields(get_page, sleep=lambda _s: None).fields[0]
    assert f.id == "f_rich"  # 行保住了
    assert getattr(f, attr) is None  # 而且脏值没被收下


def test_rich_metadata_roundtrip_is_lossless(tmp_path):
    """富元数据经 save→load 原样往返（None 也往返）。"""
    cache = datafields.DatafieldsCache(
        fetched_at="t",
        fields=[
            datafields.DataField(
                id="f_a",
                type="MATRIX",
                dataset="ds1",
                description="d",
                dataset_name="dn",
                subcategory_name="sn",
                coverage=0.5,
                user_count=1,
                alpha_count=2,
                date_created="2026-01-01",
                date_coverage=0.75,
            ),
            datafields.DataField(id="f_b", type="MATRIX", dataset="ds1"),
        ],
    )
    path = tmp_path / "datafields-cache.json"
    assert datafields.load_cache(datafields.save_cache(cache, path)) == cache


def test_by_id_projection():
    """by_id 按字段名取对象（issue #72：机制卡核对字段真实性走它）。"""
    by_id = _fake_cache().by_id()
    assert set(by_id) == {"f_a", "f_b", "f_c"}
    assert by_id["f_a"].description == "A fake field."


def test_load_cache_all_none_rich_metadata_refuses(tmp_path):
    """整列全空即拒收——可选键落 None 不许掩盖全局契约漂移（#72 评审 P2）。

    对着干的负例是「平台把 alphaCount 改名了，缓存带着一整列 None 静默通过」：
    下游据此算出的「中位 86 / 这批字段冷门」与事实脱钩，而且没有任何信号。
    """
    cache = datafields.DatafieldsCache(
        fetched_at="t",
        fields=[datafields.DataField(id="f_a", type="MATRIX", dataset="ds1")],
    )
    path = tmp_path / "datafields-cache.json"
    datafields.save_cache(cache, path)
    with pytest.raises(RuntimeError, match="契约漂移"):
        datafields.load_cache(path)


def test_load_cache_partial_rich_metadata_passes(tmp_path):
    """字段之间有无不一（有的带全套、有的只有三键）不算漂移——照旧放行。

    与上一条的粒度差别是本检查的全部要点：**按行**判 → 少个形容词是可选键；
    **按列**判 → 整列全空才是契约漂移。判据是逐键的，所以「只要有一个字段带值」
    指的是**每个键各自**至少有一个值，不是「整个缓存凑够一个值」。
    """
    rich = datafields.DataField(
        id="f_b",
        type="MATRIX",
        dataset="ds1",
        description="d",
        dataset_name="dn",
        subcategory_name="sn",
        coverage=0.5,
        user_count=1,
        alpha_count=7,
        date_created="2026-01-01",
    )
    cache = datafields.DatafieldsCache(
        fetched_at="t",
        fields=[datafields.DataField(id="f_a", type="MATRIX", dataset="ds1"), rich],
    )
    path = tmp_path / "datafields-cache.json"
    datafields.save_cache(cache, path)
    loaded = datafields.load_cache(path)
    assert loaded is not None
    assert loaded.by_id()["f_b"].alpha_count == 7
    assert loaded.by_id()["f_a"].alpha_count is None  # 单个字段缺键仍落 None，不拒行


def test_save_cache_never_writes_through_a_symlinked_temp_name(tmp_path, monkeypatch):
    """缓存落点的**写入侧**不跟随 symlink——它与全仓共用 `safeio` 的写入部件
    （`replace_atomic` 只是发布语义不同，**写入侧逐字同款**；第 3 轮评审的结论）。"""
    path = tmp_path / "datafields.json"
    outside = tmp_path / "outside.json"
    outside.write_text("外部文件原文", encoding="utf-8")
    monkeypatch.setattr(os, "urandom", lambda n: b"\x00" * n)
    tmp = tmp_path / f".{path.name}.tmp-{os.getpid()}-{'00' * 4}"
    tmp.symlink_to(outside)

    with pytest.raises(OSError) as excinfo:
        datafields.save_cache(_fake_cache(), path)
    assert excinfo.value.errno == errno.EEXIST  # O_EXCL 开火，不是顺着 symlink 写
    assert outside.read_text(encoding="utf-8") == "外部文件原文"
