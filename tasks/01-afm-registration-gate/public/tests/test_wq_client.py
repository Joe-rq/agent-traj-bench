"""WQ client 契约测试：本地 stub 全绿，不真实触网。

stub 用 httpx MockTransport（同一代码路径——base_url 注入是 client 的公开能力）。
契约：POST 只打一次、不跟重定向、Location 白名单、429 带 Retry-After、
无 Location 拒、凭据缺失阻断、认证 401 停。
"""

import httpx
import pytest

from afm.wq_client import (
    Credentials,
    NoLocation,
    RateLimited,
    ResponseContractError,
    WQClient,
    WQError,
    validate_location,
)

CREDS = Credentials(email="test@example.com", password="pw")


def make_client(handler, **kwargs) -> WQClient:
    """注入 stub transport 的 client（base_url 指向假 host——同一代码路径）。"""
    client = WQClient(CREDS, base_url="https://api.worldquantbrain.com", **kwargs)
    client._client = httpx.Client(
        base_url=client.base_url,
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    )
    return client


def ok_auth(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/authentication":
        return httpx.Response(201, headers={"set-cookie": "t=session-token; Path=/"})
    return httpx.Response(404)


def test_auth_201_with_session_cookie():
    client = make_client(ok_auth)
    with client:
        client.authenticate()  # 不抛即通过
        assert client._authenticated


def test_auth_401_stops_no_retry():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(401)

    client = make_client(handler)
    with client, pytest.raises(WQError, match="401"):
        client.authenticate()
    assert calls.count("/authentication") == 1  # 认证失败不重试（不锁号）


def test_auth_429_is_rate_limited_not_plain_wqerror():
    """认证端点 429 抛 `RateLimited`，**不是**普通 `WQError`——差别在调用方怎么处置。

    `cmd_pool` 把普通 `WQError` 当「这一条拉不到」逐条继续，而每条都要重新认证：
    等于对着一个正在限流的**认证端点**连打 N 次（2026-09-20 双谱系轮 2 · A 谱系 P1
    点名的放大路径）。`RateLimited` ⊂ `WQError`，故既有 `except WQError` 调用方
    行为不变，只有「按 429 特殊处置」的那些调用方看得见这个区别。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "42"})

    client = make_client(handler)
    with client, pytest.raises(RateLimited) as ei:
        client.authenticate()
    assert ei.value.retry_after == 42
    assert isinstance(ei.value, WQError)  # 子类：老的 except WQError 照旧接得住


def test_missing_credentials_block(tmp_path, monkeypatch):
    """凭据缺失即阻断；隔离真实 .env.local（chdir 临时目录 + 清环境变量）。"""

    monkeypatch.delenv("WQB_EMAIL", raising=False)
    monkeypatch.delenv("WQB_PASSWORD", raising=False)
    monkeypatch.chdir(tmp_path)  # 离开仓根——向上查找的 .env.local 全部落空
    with pytest.raises(WQError, match="凭据缺失"):
        Credentials.from_env()


def test_credentials_from_env_local(tmp_path, monkeypatch):
    """显式加载仓根 .env.local（项目铁律路径）：文件里有的凭据能被读到。
    仓根判定复用 paths.run_root（afm pyproject + .git）。"""
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "afm"\n')
    (tmp_path / ".git").mkdir()
    (tmp_path / ".env.local").write_text(
        "WQB_EMAIL=env@example.com\nWQB_PASSWORD=env-pw\n"
    )
    monkeypatch.delenv("WQB_EMAIL", raising=False)
    monkeypatch.delenv("WQB_PASSWORD", raising=False)
    monkeypatch.chdir(tmp_path)
    creds = Credentials.from_env()
    assert creds.email == "env@example.com"
    assert creds.password == "env-pw"


def test_post_once_with_location():
    posts = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        posts.append(request.method)
        return httpx.Response(
            201,
            headers={"Location": "https://api.worldquantbrain.com/simulations/sim-1"},
        )

    client = make_client(handler)
    with client:
        loc = client.start_simulation({"regular": "rank(x)"})
        assert loc == "https://api.worldquantbrain.com/simulations/sim-1"
        assert posts.count("POST") == 1  # POST 只打一次——这是 client 的核心承诺


def test_post_no_location_never_retried():
    posts = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        posts.append(1)
        return httpx.Response(400, json={"detail": "bad settings"})

    client = make_client(handler)
    with client, pytest.raises(NoLocation, match="不重发"):
        client.start_simulation({"regular": "rank(x)"})
    assert len(posts) == 1  # 无 Location 绝不重发


def test_post_rate_limited_never_retried():
    posts = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        posts.append(1)
        return httpx.Response(429, headers={"Retry-After": "30"})

    client = make_client(handler)
    with client, pytest.raises(RateLimited, match="30"):
        client.start_simulation({"regular": "rank(x)"})
    assert len(posts) == 1  # 429 绝不重发 POST（重发=二次计费）


def test_follow_redirects_disabled():
    client = make_client(ok_auth)
    with client:
        assert client._client.follow_redirects is False


def test_location_whitelist_rejections():
    kw = {"base_origin": "https://api.worldquantbrain.com/", "official_only": True}
    for bad in (
        "http://api.worldquantbrain.com/simulations/x",  # 生产 http 全拒
        "https://evil.example.com/simulations/x",  # host 不在白名单
        "https://api.worldquantbrain.com/alphas/A1",  # 路径不在白名单
        "https://user:pw@api.worldquantbrain.com/simulations/x",  # 内嵌凭据
        "https://api.worldquantbrain.com/simulations/../secrets",  # 穿越尝试
        "https://api.worldquantbrain.com/simulations/x tail",  # 锚尾白名单字符集外
    ):
        with pytest.raises(WQError):
            validate_location(bad, **kw)
    # 合法：官方 host + /simulations*
    ok = "https://api.worldquantbrain.com/simulations/sim-9"
    assert validate_location(ok, **kw) == ok
    # stub 模式：回环 http 放行、官方域照常
    stub = {"base_origin": "http://127.0.0.1:9999/", "official_only": False}
    assert validate_location("http://127.0.0.1:9999/simulations/s-1", **stub)
    with pytest.raises(WQError):
        validate_location("http://127.0.0.1:9999/simulations/s-1", **kw)  # 生产拒 http


def test_poll_completes_with_alpha_id():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        assert request.url.path.startswith("/simulations/")
        return httpx.Response(200, json={"status": "COMPLETE", "alpha": "A10jgdgg"})

    client = make_client(handler)
    with client:
        data = client.poll_simulation(
            "https://api.worldquantbrain.com/simulations/sim-1", poll_interval=0.0
        )
        assert data["alpha"] == "A10jgdgg"


def test_poll_rejects_bad_alpha_id():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        return httpx.Response(200, json={"status": "COMPLETE", "alpha": "bad id!"})

    client = make_client(handler)
    with client, pytest.raises(WQError, match="不是合法的远端标识"):
        client.poll_simulation(
            "https://api.worldquantbrain.com/simulations/sim-1", poll_interval=0.0
        )


def test_check_and_alpha_metrics_whitelist():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        if request.url.path == "/alphas/A10jgdgg/check":
            return httpx.Response(
                200,
                json={
                    "is": {"checks": [{"name": "SELF_CORRELATION", "result": "PASS"}]}
                },
            )
        if request.url.path == "/alphas/A10jgdgg":
            return httpx.Response(
                200,
                json={
                    # 顶层状态键（#96）：与 is 同级——不得漏进 fetch_alpha 的投影
                    "status": "ACTIVE",
                    "stage": "OS",
                    "is": {
                        "sharpe": 1.7,
                        "fitness": 1.08,
                        "turnover": 0.24,
                        "returns": 0.12,
                        "drawdown": 0.096,
                        "margin": 0.003,
                        "secret_field": 42,  # 白名单外——不收
                    },
                },
            )
        return httpx.Response(404)

    client = make_client(handler)
    with client:
        checks = client.fetch_check("A10jgdgg")
        assert checks[0]["name"] == "SELF_CORRELATION"
        metrics = client.fetch_alpha("A10jgdgg")
        assert set(metrics) == {
            "sharpe",
            "fitness",
            "turnover",
            "returns",
            "drawdown",
            "margin",
        }
        assert "secret_field" not in metrics
        # 顶层状态键（payload 里的 status/stage）不进 is 投影——该性质由上方
        # `set(metrics) ==` 的**恰好六键**断言蕴含（#96 读侧）；不再叠一条恒真的重复断言


# ---- 平台状态族（#96 读侧：探针实证 status 在**顶层**，不在 is 里） ----


def alpha_stub(status_code=200, *, json=None, headers=None, alpha_id="AAAA1111"):
    """只认 /alphas/{alpha_id} 的 handler 工厂——auth 分支单源（conftest 规矩：
    同定义复制四份就该收成一处；先例见上面的 `ok_auth`）。每次调用**新建** Response。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        if request.url.path == f"/alphas/{alpha_id}":
            return httpx.Response(status_code, json=json, headers=headers or {})
        return httpx.Response(404)

    return handler


@pytest.mark.parametrize(
    "alpha_id, payload",
    [
        (
            "Wjb8rvJG",
            {
                "status": "ACTIVE",
                "stage": "OS",
                "dateSubmitted": "2026-09-18T01:56:31-04:00",
                "is": {"sharpe": 1.49, "secret_field": 42},
            },
        ),
        ("vRrgbvob", {"status": "UNSUBMITTED", "stage": "IS", "dateSubmitted": None}),
    ],
)
def test_fetch_alpha_status_returns_top_level_fields(alpha_id, payload):
    """status/stage/dateSubmitted 三键如实带回（探针实证：顶层，非 is 内）——
    已提交（dateSubmitted 时间戳）与未提交（null）两形态。"""
    client = make_client(alpha_stub(json=payload, alpha_id=alpha_id))
    with client:
        st = client.fetch_alpha_status(alpha_id)
    assert st == {
        "status": payload["status"],
        "stage": payload["stage"],
        "dateSubmitted": payload["dateSubmitted"],
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "SOME_UNSEEN_STATE", "stage": "IS", "dateSubmitted": None},
        # 双未知档（status 与 stage 都不在实证值域内）——「档位不锁」的完整形态
        {
            "status": "SOME_UNSEEN_STATE",
            "stage": "SOME_NEW_STAGE",
            "dateSubmitted": None,
        },
    ],
)
def test_fetch_alpha_status_value_domain_not_pinned(payload):
    """⚠️ 值域**不写死**：探针只实证 UNSUBMITTED/ACTIVE、IS/OS 两档，未穷举——
    未探到的合法档必须原样放行（「别照猜」的读侧落地）。"""
    client = make_client(alpha_stub(json=payload))
    with client:
        out = client.fetch_alpha_status("AAAA1111")
    assert out["status"] == payload["status"]
    assert out["stage"] == payload["stage"]


@pytest.mark.parametrize(
    "payload",
    [
        {"stage": "IS", "dateSubmitted": None},  # 缺 status
        {"status": "ACTIVE", "dateSubmitted": None},  # 缺 stage
        {
            "status": "ACTIVE",
            "stage": "OS",
        },  # 缺 dateSubmitted 键（值可 null，键不可缺）
    ],
)
def test_fetch_alpha_status_missing_key(payload):
    """**键恒在**（探针实证 4/4 样本）——缺键即契约漂移。match 用本用例**独有文案**
    「缺状态键」：确保它守的是「键必在」这一条，而不是被下游的类型校验顺带接住。"""
    client = make_client(alpha_stub(json=payload))
    with client, pytest.raises(ResponseContractError, match="缺状态键"):
        client.fetch_alpha_status("AAAA1111")


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "", "stage": "IS", "dateSubmitted": None},  # 空串
        {"status": "   ", "stage": "IS", "dateSubmitted": None},  # 纯空白
        {"status": 3, "stage": "IS", "dateSubmitted": None},  # 非字符串
        {"status": None, "stage": "IS", "dateSubmitted": None},  # null（status 不可空）
        {"status": "ACTIVE", "stage": "", "dateSubmitted": None},  # stage 空串
        {"status": "ACTIVE", "stage": "OS", "dateSubmitted": ""},  # 时间戳空串
        {"status": "ACTIVE", "stage": "OS", "dateSubmitted": 123},  # 时间戳非字符串
    ],
)
def test_fetch_alpha_status_bad_value(payload):
    """值形态不符（空串 / 纯空白 / 非字符串 / 不可空键为 null）⇒ 契约漂移。
    ⚠️ **档位值域不锁**（见 value_domain_not_pinned）——这里只测**结构**。"""
    client = make_client(alpha_stub(json=payload))
    with client, pytest.raises(ResponseContractError, match="alpha 响应"):
        client.fetch_alpha_status("AAAA1111")


def test_fetch_alpha_status_429_rate_limited():
    """429 带 Retry-After ⇒ RateLimited（绝不重发）——与 fetch_alpha 同款。"""
    client = make_client(alpha_stub(429, headers={"Retry-After": "7"}))
    with client, pytest.raises(RateLimited) as exc:
        client.fetch_alpha_status("AAAA1111")
    assert exc.value.retry_after == 7.0


def test_fetch_alpha_status_non_200_is_wq_error():
    client = make_client(alpha_stub(500))
    with client, pytest.raises(WQError, match="alpha 详情异常"):
        client.fetch_alpha_status("AAAA1111")


# ---- check 异步就绪（2026-09-09 首航真实击中：COMPLETE 后 check 未必就绪） ----


def test_check_waits_until_ready():
    """未就绪形态（200 缺 is.checks / 200 空体 / 202）按 Retry-After 或
    poll_interval 等待重试，就绪后正常返回——不是立即 ResponseContractError。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        if request.url.path == "/alphas/A10jgdgg/check":
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(200, json={})  # 200 但缺 is.checks
            if calls["n"] == 2:
                return httpx.Response(200, content=b"")  # 200 空体（网关态）
            if calls["n"] == 3:
                return httpx.Response(
                    202, headers={"Retry-After": "0.05"}
                )  # Accepted：还在算
            return httpx.Response(
                200,
                json={"is": {"checks": [{"name": "LOW_SHARPE", "result": "PASS"}]}},
            )
        return httpx.Response(404)

    client = make_client(handler)
    with client:
        checks = client.fetch_check("A10jgdgg", poll_interval=0.05, max_seconds=5.0)
    assert checks[0]["result"] == "PASS"
    assert calls["n"] == 4  # 三种未就绪形态各吞一次，第四次就绪


def test_check_wait_timeout_still_contract_error():
    """等满时限仍未就绪 → 仍 ResponseContractError（运行故障落账，分母外）——
    等待有限，绝不无限轮询。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        if request.url.path == "/alphas/A10jgdgg/check":
            return httpx.Response(200, json={})  # 恒未就绪
        return httpx.Response(404)

    from afm.wq_client import ResponseContractError

    client = make_client(handler)
    with client, pytest.raises(ResponseContractError, match="check 未就绪"):
        client.fetch_check("A10jgdgg", poll_interval=0.01, max_seconds=0.05)


def test_check_429_not_waited():
    """429 限流 ≠ 未就绪：维持 PR3 拍板（限流为运行故障）立即 RateLimited，不等待。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        if request.url.path == "/alphas/A10jgdgg/check":
            calls["n"] += 1
            return httpx.Response(429, headers={"Retry-After": "0.05"})
        return httpx.Response(404)

    from afm.wq_client import RateLimited

    client = make_client(handler)
    with client, pytest.raises(RateLimited):
        client.fetch_check("A10jgdgg", poll_interval=0.05, max_seconds=5.0)
    assert calls["n"] == 1  # 429 不重试


def test_check_retry_after_beats_poll_interval():
    """Retry-After 优先于 poll_interval：服务端说 0.02s 就 0.02s 后回，
    不是等满 poll_interval=5s（用时断言，若用了 poll_interval 会 >5s）。"""
    import time

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        if request.url.path == "/alphas/A10jgdgg/check":
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(200, json={}, headers={"Retry-After": "0.02"})
            return httpx.Response(200, json={"is": {"checks": []}})
        return httpx.Response(404)

    client = make_client(handler)
    start = time.monotonic()
    with client:
        client.fetch_check("A10jgdgg", poll_interval=5.0, max_seconds=10.0)
    assert calls["n"] == 2
    assert time.monotonic() - start < 1.0  # 用了 Retry-After（0.02s）而非 5s


def test_check_no_get_after_deadline():
    """Retry-After 超剩余时限被截断睡满后，GET 前闸门直接抛——绝不在
    服务端要求的重试时刻之前提前再 GET（codex 终审 P2 场景）。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        if request.url.path == "/alphas/A10jgdgg/check":
            calls["n"] += 1
            # 恒未就绪 + 巨大 Retry-After（服务端要求 60s 后再来）
            return httpx.Response(200, json={}, headers={"Retry-After": "60"})
        return httpx.Response(404)

    from afm.wq_client import ResponseContractError

    client = make_client(handler)
    with client, pytest.raises(ResponseContractError, match="check 未就绪"):
        client.fetch_check("A10jgdgg", poll_interval=0.01, max_seconds=0.1)
    assert calls["n"] == 1  # 第一次 GET 后睡到线即抛，没有第二次 GET


def test_check_bad_body_no_wait():
    """有内容但解析失败 = 契约漂移：立即抛 ResponseContractError，零等待单次请求。"""
    import time as _time

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        if request.url.path == "/alphas/A10jgdgg/check":
            return httpx.Response(200, text="[" * 100000 + "]" * 100000)
        return httpx.Response(404)

    from afm.wq_client import ResponseContractError

    client = make_client(handler)
    start = _time.monotonic()
    with client, pytest.raises(ResponseContractError):
        client.fetch_check("A10jgdgg", poll_interval=5.0, max_seconds=10.0)
    assert _time.monotonic() - start < 1.0  # 没有进入等待循环


def test_base_url_whitelist_blocks_credential_leak():
    """构造即验：Basic 凭据不发往非白名单 origin（官方 https 或本地回环之外全拒）。"""
    for bad in (
        "https://evil.example.com",
        "http://api.worldquantbrain.com",  # 官方域降级 http——拒
        "https://api.worldquantbrain.com.evil.com",
        "ftp://api.worldquantbrain.com",
    ):
        with pytest.raises(WQError, match="base_url 不在白名单"):
            WQClient(CREDS, base_url=bad)


def test_base_url_loopback_stub_allowed():
    client = WQClient(CREDS, base_url="http://127.0.0.1:9999")
    with client:
        assert client._official_only is False


def test_strict_location_rejects_collection_and_traversal():
    """严格版单源：集合端点 /simulations、/../ 穿越、%2e%2e 编码穿越、/simulationsX
    延续——client 层全拒（与台账三处调用点同一函数）。"""
    kw = {"base_origin": "https://api.worldquantbrain.com/", "official_only": True}
    for bad in (
        "https://api.worldquantbrain.com/simulations",  # 集合端点
        "https://api.worldquantbrain.com/simulations/../secrets",
        "https://api.worldquantbrain.com/simulations/%2e%2e/secrets",
        "https://api.worldquantbrain.com/simulationsX",
    ):
        with pytest.raises(WQError):
            validate_location(bad, **kw)


def test_error_payload_not_in_exception():
    """ERROR 终态异常只带枚举错误码——message 里夹带的私有表达式不进异常字符串。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        return httpx.Response(
            200,
            json={
                "status": "ERROR",
                "error_code": "x" * 40,
                "message": "Invalid expression: rank(secret_expression_here)",
            },
        )

    client = make_client(handler)
    with client, pytest.raises(WQError) as exc_info:
        client.poll_simulation(
            "https://api.worldquantbrain.com/simulations/sim-err", poll_interval=0.0
        )
    text = str(exc_info.value)
    assert "secret_expression" not in text
    assert "unknown" in text  # 非枚举码归一为 unknown


def test_encoded_and_continuation_paths_rejected():
    """编码穿越（.%2e）与延续路径（/simulationsX）——两类绕过全拒。"""
    kw = {"base_origin": "https://api.worldquantbrain.com/", "official_only": True}
    for bad in (
        "https://api.worldquantbrain.com/simulations/.%2e/alphas/A1",
        "https://api.worldquantbrain.com/simulationsX/simulations/x",
        "https://api.worldquantbrain.com/simulations/%2e%2e/secrets",
    ):
        with pytest.raises(WQError):
            validate_location(bad, **kw)


def test_poll_multi_round_running_then_complete():
    """非终态 200（RUNNING）必须继续轮询——第一次 GET 就误判终态的回归测试。"""
    gets = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        gets.append(1)
        if len(gets) == 1:
            return httpx.Response(200, json={"status": "RUNNING"})
        return httpx.Response(200, json={"status": "COMPLETE", "alpha": "A10jgdgg"})

    client = make_client(handler)
    with client:
        data = client.poll_simulation(
            "https://api.worldquantbrain.com/simulations/sim-mr", poll_interval=0.0
        )
        assert data["alpha"] == "A10jgdgg"
        assert len(gets) == 2  # 第二次 GET 必须发生（轮 10 回归：RUNNING 被误判终态）


def test_poll_running_with_retry_after_waits_then_completes():
    """非终态 200 带 Retry-After：等待后继续轮询（双重 sleep 回归测试）。"""
    gets = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        gets.append(1)
        if len(gets) == 1:
            # ⚠️ 这里必须是小数秒。本测试的等待是**真实墙钟**——poll_simulation
            # 硬编码 time.sleep，没留注入点（对照 datafields.py 的 sleep= 参数），
            # 且 Retry-After 优先于 poll_interval，传 poll_interval=0.0 也旁路不掉。
            # 曾写 "60"：一个测试吃掉全量 pytest 的 58%，CI 核时里约四分之一是空等。
            # 详见 docs/research/findings/006_ci-core-hours-diagnosis.md
            # 注：不可改 "0"——`wait > 0` 为假会掉进 poll_interval 分支，
            # 「非终态 200 尊重 Retry-After」这条路径就测不到了。
            return httpx.Response(
                200, json={"status": "RUNNING"}, headers={"Retry-After": "1"}
            )
        return httpx.Response(200, json={"status": "COMPLETE", "alpha": "A10jgdgg"})

    client = make_client(handler)
    with client:
        data = client.poll_simulation(
            "https://api.worldquantbrain.com/simulations/sim-ra",
            poll_interval=0.0,
            max_seconds=120,
        )
        assert data["alpha"] == "A10jgdgg"
        assert len(gets) == 2


def test_check_waits_self_correlation_pending():
    """第三跑真实击中：check 列表已到但 SELF_CORRELATION=PENDING（平台相关性
    异步计算）——项级未就绪须等待重拉，不是立即返回让上层当契约漂移。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        if request.url.path == "/alphas/A10jgdgg/check":
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "is": {
                            "checks": [
                                {
                                    "name": "LOW_SHARPE",
                                    "result": "PASS",
                                    "limit": 1.25,
                                    "value": 1.88,
                                },
                                {"name": "SELF_CORRELATION", "result": "PENDING"},
                            ]
                        }
                    },
                    headers={"Retry-After": "0.05"},
                )
            return httpx.Response(
                200,
                json={
                    "is": {
                        "checks": [
                            {
                                "name": "LOW_SHARPE",
                                "result": "PASS",
                                "limit": 1.25,
                                "value": 1.88,
                            },
                            {
                                "name": "SELF_CORRELATION",
                                "result": "PASS",
                                "limit": 0.7,
                                "value": 0.3,
                            },
                        ]
                    }
                },
            )
        return httpx.Response(404)

    client = make_client(handler)
    with client:
        checks = client.fetch_check("A10jgdgg", poll_interval=0.05, max_seconds=5.0)
    assert {c["name"]: c["result"] for c in checks}["SELF_CORRELATION"] == "PASS"
    assert calls["n"] == 2


def test_check_pending_timeout_contract_error():
    """SELF_CORRELATION 恒 PENDING：等满时限仍抛（等待有限）——issue #22 起
    异常为 CheckNotReadyError，shape 结构化标 SELF_CORR_PENDING 供调用方
    分流（message 文案不变，对旧 match 断言兼容）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        if request.url.path == "/alphas/A10jgdgg/check":
            return httpx.Response(
                200,
                json={
                    "is": {
                        "checks": [{"name": "SELF_CORRELATION", "result": "PENDING"}]
                    }
                },
                headers={"Retry-After": "0.02"},
            )
        return httpx.Response(404)

    from afm.wq_client import CheckNotReadyError, ResponseContractError

    client = make_client(handler)
    with client, pytest.raises(ResponseContractError, match="check 未就绪") as exc_info:
        client.fetch_check("A10jgdgg", poll_interval=0.01, max_seconds=0.1)
    assert isinstance(exc_info.value, CheckNotReadyError)
    assert exc_info.value.shape == CheckNotReadyError.SELF_CORR_PENDING


def test_check_allow_self_corr_pending_returns_immediately():
    """issue #22：allow_self_corr_pending=True——check 列表已到但 sc 项 PENDING
    （懒计算队列）时直接返回 checks 不等待，reclassify 取证用。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        if request.url.path == "/alphas/A10jgdgg/check":
            return httpx.Response(
                200,
                json={
                    "is": {
                        "checks": [
                            {"name": "LOW_SHARPE", "result": "PASS"},
                            {"name": "SELF_CORRELATION", "result": "PENDING"},
                        ]
                    }
                },
            )
        return httpx.Response(404)

    client = make_client(handler)
    with client:
        checks = client.fetch_check(
            "A10jgdgg",
            poll_interval=0.01,
            max_seconds=0.1,
            allow_self_corr_pending=True,
        )
    results = {c["name"]: c["result"] for c in checks}
    assert results["LOW_SHARPE"] == "PASS"
    assert results["SELF_CORRELATION"] == "PENDING"


def test_no_location_carries_rejection_detail():
    """第五跑真实击中：平台 400 拒收的响应体原因必须随 NoLocation 走
    （否则拒收原因不进台账，诊断只能猜）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/authentication":
            return httpx.Response(201, headers={"set-cookie": "t=s"})
        return httpx.Response(
            400, json={"detail": "Simulation error: unknown field xyz"}
        )

    client = make_client(handler)
    with client, pytest.raises(NoLocation, match="unknown field xyz"):
        client.start_simulation({"regular": "rank(x)"})
