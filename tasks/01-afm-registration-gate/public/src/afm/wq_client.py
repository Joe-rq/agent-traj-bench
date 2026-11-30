"""WorldQuant BRAIN 薄 client：认证、模拟提交、轮询、Check、alpha 详情。

不用 wqb SDK——POST 安全语义必须握在自己手里：
- POST 只打一次（max_tries=1 语义：超时/连接错误不重试，宁可 ambiguous 停下问人）；
- 不跟重定向（30x 带 Location 是边界情况，跟了会把 POST 变 GET）；
- Location 白名单（https + 官方 host + /simulations* + 禁凭据/穿越）；
- 凭据缺失即阻断（不静默降级）。

base_url 可注入（AFM_WQ_BASE_URL）：测试指向本地 stub，离线契约与真实调用同一代码路径。
"""

import os
import time
from dataclasses import dataclass
from typing import Any, Self
from urllib.parse import urljoin, urlparse

import httpx

from .models import (
    official_only_from_base_url,
    self_corr_pending,
    valid_remote_id,
    validate_simulation_location,
)

# 平台端点（AFM_WQ_BASE_URL 覆盖；stub 测试注入 http://127.0.0.1:port）
OFFICIAL_BASE_URL = "https://api.worldquantbrain.com"
AUTH_PATH = "/authentication"
SIMULATIONS_PATH = "/simulations"

# check 拉取的默认等待上限（秒）：classify / reclassify 的 fetch_timeout 默认
# 值同源引用（issue #22 收敛三处 300.0 字面量）
CHECK_FETCH_TIMEOUT = 300.0

# 白名单 host：生产钉官方域；stub 注入时按 base_url 的 host 放行（tests 只打本地）
_OFFICIAL_HOST = "api.worldquantbrain.com"
# 认证响应里的会话 cookie 名（参考原同款；stub 同契约）
_SESSION_COOKIE = "t"

# 平台 ERROR 错误码枚举（异常文本只放行这些；未知码一律 unknown——
# message 等自由文本可能夹带私有表达式）
_ERROR_CODES = frozenset({"INVALID_EXPRESSION", "RATE_LIMITED", "INTERNAL", "TIMEOUT"})

# IS 指标白名单（参考原同款——平台返回的其余键不收）
ALLOWED_IS_METRICS = frozenset(
    {"sharpe", "fitness", "turnover", "returns", "drawdown", "margin"}
)

# 平台状态族白名单（#96 读侧）：**（键, 可空）** —— 顶层三键，校验规格**随身声明**
# （加第四键只改这里一处）。探针实证（2026-09-19，四个 alpha）：`status` ∈ {UNSUBMITTED, ACTIVE} ·
# `stage` ∈ {IS, OS} · `dateSubmitted` = 时间戳或 null（**键恒在**——4/4 样本皆有该键，未提交时值为 null）。
# `grade` 探针也见到、本次不收（评级维度，与「状态记录」无关；要用时单独确认）。
# ⚠️ **档位值域不锁**（status/stage 只校验非空非空白字符串）：探针样本未穷举平台值域，锁死会在
# 未探到的合法档上误拒；且「档位 → 业务语义」的映射属**领域层**（消费侧），client 只管结构与白名单。
# ⚠️ 与 IS 指标**分开返回**（`fetch_alpha_status`）：状态是分类值不是数值——混进
# `fetch_alpha` 的返回会撞 `executor._validate_metrics` 的「全有限数值」承诺，而 executor
# 对契约漂移是 `fail_with_outcome` **原子关账**（不是简单报错）⇒ 每个新 alpha 的账会被杀掉；
# 存量观测的 `alpha_metrics` 也永远是扁平形态（内容寻址不可变）。
# tuple of (键, 可空) 而非 frozenset（与 `ALLOWED_IS_METRICS` 不同）：那组在 executor 做**成员判定**
# （集合语义）；本组既做**投影**（顺序即返回键序）又携带校验规格——语义不同，别互相「对齐」。
ALLOWED_ALPHA_STATUS_FIELDS = (
    ("status", False),
    ("stage", False),
    ("dateSubmitted", True),  # 未提交形态：值为 null
)


class WQError(RuntimeError):
    """WQ 交互失败（可重试的限流/网络错误除外——那些由调用方按状态分派）。"""


class RateLimited(WQError):
    """429：带 Retry-After。调用方应停下等待，绝不重发 POST。"""

    def __init__(self, retry_after: float | None):
        self.retry_after = retry_after
        super().__init__(f"WQ 限流 429（Retry-After={retry_after}）")


class ResponseContractError(WQError):
    """响应体契约漂移（非法/重复键 JSON、NaN/Infinity/1e999 溢出、非法 UTF-8、
    缺必需结构、超体量上限）——确定性错误：调用方重试无意义，应原子关账为
    运行故障，绝不保持 submitted 死循环。"""


class CheckNotReadyError(ResponseContractError):
    """check 端点在等待窗内始终未就绪（issue #22 两发实测）。

    shape 标明最后形态（值域即下列类属性，单源），供调用方分辨：
    SELF_CORR_PENDING：平台只在**提交后**才算 SELF_CORR——未提交者恒 PENDING
    （不是排队等待，见 #127），已提交者等待时长亦无上界（G4 先例）——
    拍板 B+ 下分类**仍落 operational_error**（pending=三门全过纪律
    不动），仅 evidence 带 shape 可辨别；其余形态为确定性未就绪。
    message 文案与原 ResponseContractError 兼容
    （match="check 未就绪" 不受影响）。
    """

    SELF_CORR_PENDING = "self_corr_pending"
    EMPTY_BODY = "empty_body"
    ACCEPTED_202 = "accepted_202"
    MISSING_CHECKS = "missing_checks"

    def __init__(self, max_seconds: float, alpha_id: str, shape: str):
        self.shape = shape
        desc = _NOT_READY_SHAPES.get(shape, shape)
        super().__init__(
            f"WQ check 未就绪：等满 {max_seconds}s"
            f"（alpha={alpha_id}，最后形态：{desc}）"
        )


# check 未就绪形态 → 中文描述（message 渲染边界；issue #22）
_NOT_READY_SHAPES = {
    CheckNotReadyError.SELF_CORR_PENDING: "SELF_CORRELATION=PENDING（相关性计算中）",
    CheckNotReadyError.EMPTY_BODY: "200 空体（网关/异步未就绪）",
    CheckNotReadyError.ACCEPTED_202: "202 Accepted（计算中）",
    CheckNotReadyError.MISSING_CHECKS: "200 缺 is.checks[]",
}


# 响应体上限（字节）：异常网关吐数百 MB 会在校验前 OOM；真实 WQ 响应远小于此
MAX_RESPONSE_BYTES = 10 * 1024 * 1024


class NoLocation(WQError):
    """POST 响应无 Location——提交被平台拒绝（4xx/5xx），或契约不符。"""

    def __init__(self, status_code: int | None, detail: str = ""):
        self.status_code = status_code
        # 平台拒收原因（响应体摘要）随异常走——第五跑真实击中：拒收不留
        # 响应体，诊断只能猜。体量截断（响应体可能大且含无关噪声）
        self.detail = detail[:500]
        suffix = f"：{self.detail}" if self.detail else ""
        super().__init__(
            f"WQ 模拟提交无 Location（status={status_code}）——不重发{suffix}"
        )


class SimulationError(WQError):
    """模拟 ERROR 终态：payload 挂在异常属性上（不进字符串），供调用方
    写入 gitignored observation 留证——异常文本继续只含枚举错误码。"""

    def __init__(self, error_code: str, payload: dict[str, Any]):
        self.error_code = error_code
        self.payload = payload
        super().__init__(f"WQ 模拟终态 ERROR（error_code={error_code}）")


@dataclass
class Credentials:
    email: str
    password: str

    @classmethod
    def from_env(cls) -> "Credentials":
        """凭据从 .env.local（python-dotenv）注入；缺失即阻断——不静默降级。"""
        try:
            from dotenv import load_dotenv

            # 项目铁律：凭据住仓根 .env.local（不是 .env）——复用 paths.run_root
            # 的仓根判定（afm pyproject + .git），不继续向仓外祖先搜索；
            # 不走 run_root()——它受 AFM_RUN_DIR 覆盖影响，凭据路径必须独立
            from . import paths as _paths

            try:
                env_file = _paths.repo_root() / ".env.local"
            except SystemExit:
                env_file = None  # 仓外运行（测试）：只认环境变量
            if env_file and env_file.exists():
                load_dotenv(env_file)
        except ImportError:
            pass  # 无 dotenv 时直接读环境（CI/测试注入路径）
        email = os.getenv("WQB_EMAIL")
        password = os.getenv("WQB_PASSWORD")
        if not email or not password:
            raise WQError(
                "WQB_EMAIL / WQB_PASSWORD 未设置——凭据缺失即阻断（.env.local，永不入库）"
            )
        return cls(email=email, password=password)


def validate_location(location: str, *, base_origin: str, official_only: bool) -> str:
    """Location 白名单（models.is_allowed_location 单源，client 是第一层）。

    urljoin 按 client 实际 base 解析相对 Location；锚尾字符集 + 禁凭据 + 禁穿越。
    official_only 由 client 的 base 决定：生产（官方 https 域）http 全拒，
    stub 注入（http 本地回环）放行回环。
    """
    candidate = urljoin(base_origin, location.strip())
    parsed = urlparse(candidate)
    if parsed.scheme not in ("https", "http"):
        raise WQError(f"simulation Location scheme 不允许：{parsed.scheme}")
    if parsed.username or parsed.password:
        raise WQError("simulation Location 不允许内嵌凭据")
    # 严格版单源（/simulations/<id> 非空、拒穿越/编码穿越/集合端点、白名单字符集）——
    # 与台账三处调用点同一函数，不许各判各的
    try:
        validate_simulation_location(candidate, official_only=official_only)
    except ValueError as exc:
        raise WQError(str(exc)) from exc
    return candidate


def _validate_alpha_id(alpha_id: Any) -> str:
    """alpha id 字符域 + 占位词（models.valid_remote_id 单源，与台账同一条规则）。

    异常文本不回显原值——alpha 字段可能是嵌套对象/数组，回显会把
    私有表达式带进异常字符串（凭据/表达式边界）。
    """
    if not valid_remote_id(alpha_id):
        kind = type(alpha_id).__name__
        # COMPLETE 响应缺/坏 alpha 是确定性契约漂移：普通 WQError 会让调用方
        # 保持 submitted 重试同一个必炸响应，永不落账
        raise ResponseContractError(f"alpha id 不是合法的远端标识（收到 {kind} 类型）")
    return alpha_id


class WQClient:
    """会话式 client：认证一次（cookie 会话），四能力复用同一连接池。"""

    def __init__(
        self,
        credentials: Credentials,
        base_url: str | None = None,
        *,
        timeout: float = 30.0,
    ):
        self._credentials = credentials
        self.base_url = (
            base_url or os.getenv("AFM_WQ_BASE_URL") or OFFICIAL_BASE_URL
        ).rstrip("/")
        parsed = urlparse(self.base_url)
        # base_url 白名单（构造即验，Basic 凭据不发给非白名单 origin）：
        # 官方 https origin，或本地回环（stub 注入测试路径）
        is_official_https = (
            parsed.scheme == "https" and parsed.hostname == _OFFICIAL_HOST
        )
        is_loopback_http = parsed.scheme == "http" and parsed.hostname in (
            "127.0.0.1",
            "localhost",
        )
        # 官方域 + 非 443 端口（:8443）：既非生产白名单也非 stub——
        # 若放行，请求会发向生产平台（真实 POST！）而 official_only 误判 False
        if is_official_https and parsed.port not in (None, 443):
            raise WQError(f"WQ base_url 官方域只接受 443 端口：{self.base_url}")
        if not (is_official_https or is_loopback_http):
            raise WQError(
                f"WQ base_url 不在白名单（官方 https 或本地回环 stub）：{self.base_url}"
            )
        if is_official_https:
            # 归一化：去掉显式 :443——否则相对 Location 解析后带 :443，
            # 过不了 Location 白名单正则（POST 已成功却无法返回 Location）
            self.base_url = OFFICIAL_BASE_URL
        self._client = httpx.Client(
            base_url=self.base_url, timeout=timeout, follow_redirects=False
        )
        self._base_origin = self.base_url + "/"
        # official_only 按 scheme/host/port 推导（models 单源；字符串全等会让
        # https://官方域:443 这类等价写法误开 stub 白名单）
        self._official_only = official_only_from_base_url(self.base_url)
        self._authenticated = False

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ---- 认证 ----

    def authenticate(self) -> None:
        """Basic 认证换会话 cookie。401 停下（凭据错），绝不重试到锁号。

        429 单独抛 `RateLimited`（它是 `WQError` 的子类，既有 `except WQError`
        调用方行为不变）：认证端点是**账号级**的，把它混进普通 `WQError` 会让
        调用方当「这一次调用失败」逐条继续——而每条都要重新认证，等于对着一个
        正在限流的端点连打 N 次（2026-09-20 双谱系轮 2 · A 谱系 P1 点名的放大路径）。
        """
        resp = self._client.post(
            AUTH_PATH,
            auth=(self._credentials.email, self._credentials.password),
        )
        if resp.status_code == 401:
            raise WQError("WQ 认证失败（401）——检查 .env.local 凭据")
        if resp.status_code == 429:
            raise RateLimited(_retry_after(resp.headers))
        if resp.status_code != 201:
            raise WQError(f"WQ 认证异常（status={resp.status_code}）")
        if _SESSION_COOKIE not in self._client.cookies:
            raise WQError("WQ 认证响应无会话 cookie——契约不符")
        self._authenticated = True

    def _ensure_auth(self) -> None:
        if not self._authenticated:
            self.authenticate()

    # ---- 能力一：模拟提交（POST 只打一次） ----

    def start_simulation(self, target: dict[str, Any]) -> str:
        """POST 一次，返回白名单校验后的 Location。

        429 → RateLimited（绝不重发）；无 Location → NoLocation（绝不重发）；
        网络异常原样上抛——调用方进入 ambiguous 决议，不在这层重试。
        """
        self._ensure_auth()
        resp = self._client.post(SIMULATIONS_PATH, json=target)
        if resp.status_code == 429:
            raise RateLimited(_retry_after(resp.headers))
        if resp.status_code != 201:
            # 201 之外（含 30x 重定向）无副作用承诺——一律按提交被拒，绝不重发。
            # 拒收原因（响应体文本）进异常——operational_evidence 沿异常链落账
            raise NoLocation(resp.status_code, _rejection_detail(resp))
        location = resp.headers.get("Location")
        if not location:
            raise NoLocation(resp.status_code, _rejection_detail(resp))
        return validate_location(
            location, base_origin=self._base_origin, official_only=self._official_only
        )

    # ---- 能力二：轮询（GET 可重试） ----

    def poll_simulation(
        self, location: str, *, poll_interval: float = 3.0, max_seconds: float = 600.0
    ) -> dict[str, Any]:
        """GET Location 至 COMPLETE（含 alpha 字段）。

        429 按限流等待（deadline 钳制）；网络异常原样上抛——重试责任在调用方。
        """
        self._ensure_auth()
        url = validate_location(
            location, base_origin=self._base_origin, official_only=self._official_only
        )
        deadline = time.monotonic() + max_seconds
        while True:
            # deadline 闸在每次 GET 之前：Retry-After 截到剩余时间后，睡醒即过期
            # 就不再发请求（提前于服务端允许时间的请求是二次限流的诱因）
            if time.monotonic() > deadline:
                raise WQError(
                    f"轮询时限（{max_seconds}s）——保持 submitted，resume 续查"
                )
            status, headers, content = _bounded_get(self._client, url)
            if status == 429:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise WQError(
                        f"限流拖过轮询时限（{max_seconds}s）——保持 submitted，resume 续查"
                    )
                # 尊重服务端 Retry-After（截到剩余 deadline；无值/非法落回 poll_interval）
                wait = _retry_after(headers)
                time.sleep(min(wait, remaining) if wait and wait > 0 else poll_interval)
                continue
            if status != 200:
                raise WQError(f"轮询异常（status={status}）")
            data = _json_parse(status, content)
            if data.get("status") == "COMPLETE":
                _validate_alpha_id(data.get("alpha"))
                return data
            if data.get("status") == "ERROR":
                # 平台终态（编译失败/非法表达式）：不会变 COMPLETE——立刻上抛。
                # 异常只带枚举错误码——message 等自由文本可能夹带私有表达式，
                # 完整 payload 挂 .payload 属性供调用方写 gitignored observation
                raw_code = data.get("error_code")
                code = raw_code if isinstance(raw_code, str) else None
                if code not in _ERROR_CODES:
                    code = "unknown"
                raise SimulationError(code, data)
            # 非终态 200 也尊重 Retry-After（服务端要求等待，别提前打）
            if "Retry-After" in headers:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise WQError(
                        f"轮询时限（{max_seconds}s）——保持 submitted，resume 续查"
                    )
                wait = _retry_after(headers)
                time.sleep(min(wait, remaining) if wait and wait > 0 else poll_interval)
            elif time.monotonic() > deadline:
                raise WQError(
                    f"轮询超时（{max_seconds}s）——保持 submitted，resume 续查"
                )
            else:
                time.sleep(poll_interval)

    # ---- 能力三：Check ----

    def fetch_check(
        self,
        alpha_id: str,
        *,
        poll_interval: float = 5.0,
        max_seconds: float = CHECK_FETCH_TIMEOUT,
        allow_self_corr_pending: bool = False,
    ) -> list[dict[str, Any]]:
        """GET /alphas/{id}/check：is.checks[] name/result/limit/value。

        check 结果是平台异步算的——simulation COMPLETE 后未必就绪
        （2026-09-09 首航真实击中；参考原 campaign.py:938 轮询 max_tries=300）。
        未就绪形态（202 / 200 空体 / 200 合法 JSON 但缺 is.checks[]）按
        Retry-After（优先）或 poll_interval 有限等待至 max_seconds，等满抛
        CheckNotReadyError（shape 标明形态供 evidence 辨别；#26 起 classify
        恒传 allow 标志，SELF_CORR_PENDING 形态只有不传 allow 的调用方可能
        等满抛出）。有内容但解析
        失败（非法 JSON / 深层嵌套 / 非法 UTF-8）= 契约漂移，立即抛不等待。
        429 限流 ≠ 未就绪：维持即抛 RateLimited（限流为运行故障，PR3 拍板不变）。
        allow_self_corr_pending=True：check 列表已到但 SELF_CORRELATION 项
        PENDING（平台懒计算队列）时直接返回 checks，不等——reclassify 取证
        （issue #22 拍板 B+：sc 仍 PENDING 时快速拒改判，错误信息带其余
        项状态；等 sc 出结论后重跑恢复）与 classify 分流取证（issue #26：
        其余项 FAIL 当场收案 no_value，全过只差 sc 照旧排队）共用。
        """
        self._ensure_auth()
        _validate_alpha_id(alpha_id)
        deadline = time.monotonic() + max_seconds
        last_shape = ""
        while True:
            # GET 前闸门（对齐 poll_simulation）：sleep 截到剩余时限醒来后，
            # 若已到线直接抛——绝不在服务端 Retry-After 未到时提前再 GET
            if time.monotonic() >= deadline:
                raise CheckNotReadyError(max_seconds, alpha_id, last_shape)
            status, headers, content = _bounded_get(
                self._client, f"/alphas/{alpha_id}/check"
            )
            if status == 429:
                raise RateLimited(_retry_after(headers))
            if status == 200:
                if not content.strip():
                    # 空体 = 网关/异步未就绪的已知形态——等待；
                    # 有内容但非法（解析炸）不在这吞，落到下面 _json_parse 即抛
                    data = None
                    last_shape = CheckNotReadyError.EMPTY_BODY
                else:
                    data = _json_parse(status, content)  # 契约漂移立即抛（原语义）
                if data is not None:
                    is_data = data.get("is")
                    if isinstance(is_data, dict) and isinstance(
                        is_data.get("checks"), list
                    ):
                        checks = is_data["checks"]
                        # 项级就绪（第三跑真实击中）：check 列表已到但
                        # SELF_CORRELATION=PENDING（平台相关性异步计算）——
                        # 与 202/空体同族的未就绪，继续等（allow 标志下直接
                        # 返回）；其余项的 PENDING 属未观测行为，照常交上层
                        # 按契约漂移拒（loud）
                        if not self_corr_pending(checks) or allow_self_corr_pending:
                            return checks
                        last_shape = CheckNotReadyError.SELF_CORR_PENDING
                    else:
                        last_shape = CheckNotReadyError.MISSING_CHECKS
            elif status == 202:
                last_shape = CheckNotReadyError.ACCEPTED_202
            else:
                raise WQError(f"Check 拉取异常（status={status}）：alpha={alpha_id}")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CheckNotReadyError(max_seconds, alpha_id, last_shape)
            wait = _retry_after(headers)
            time.sleep(
                min(wait, remaining)
                if wait and wait > 0
                else min(poll_interval, remaining)
            )

    # ---- 能力四：alpha 详情 ----

    def _fetch_alpha_raw(self, alpha_id: str) -> dict[str, Any]:
        """GET /alphas/{id} 原始响应——两个白名单视图共用的唯一请求点。"""
        self._ensure_auth()
        _validate_alpha_id(alpha_id)
        status, headers, content = _bounded_get(self._client, f"/alphas/{alpha_id}")
        if status == 429:
            raise RateLimited(_retry_after(headers))
        if status != 200:
            raise WQError(f"alpha 详情异常（status={status}）：alpha={alpha_id}")
        return _json_parse(status, content)

    def fetch_alpha(self, alpha_id: str) -> dict[str, Any]:
        """GET /alphas/{id}：is 白名单指标。"""
        data = self._fetch_alpha_raw(alpha_id)
        is_data = data.get("is")
        if not isinstance(is_data, dict):
            raise ResponseContractError(
                f"alpha 响应缺 is 指标：alpha={alpha_id}"
            )  # 结构漂移：确定性错误，重试无意义
        return {m: is_data.get(m) for m in ALLOWED_IS_METRICS}

    def fetch_alpha_status(self, alpha_id: str) -> dict[str, Any]:
        """GET /alphas/{id}：平台状态族——白名单与校验规格见常量处注释。

        `status`/`stage` 非空（且非纯空白）字符串；`dateSubmitted` **键恒在**、值可 null。
        ⚠️ **档位值域不锁**：探针未穷举平台值域，锁死会在未探到的合法档上误拒——
        只做**结构**校验；「档位 → 业务语义」的映射属领域层，留给消费方。
        """
        data = self._fetch_alpha_raw(alpha_id)
        missing = [k for k, _ in ALLOWED_ALPHA_STATUS_FIELDS if k not in data]
        if missing:
            raise ResponseContractError(
                f"alpha 响应缺状态键 {missing}：alpha={alpha_id}"
            )  # 结构漂移：确定性错误，重试无意义
        out = {k: data[k] for k, _ in ALLOWED_ALPHA_STATUS_FIELDS}
        for key, nullable in ALLOWED_ALPHA_STATUS_FIELDS:
            value = out[key]
            if value is None:
                if not nullable:
                    raise ResponseContractError(
                        f"alpha 响应 {key} 为 null（该键不可空）：alpha={alpha_id}"
                    )
                continue
            if not isinstance(value, str) or not value.strip():
                raise ResponseContractError(
                    f"alpha 响应 {key} 不是非空字符串：alpha={alpha_id}"
                )
        return out


def _rejection_detail(resp: httpx.Response) -> str:
    """平台拒收响应体摘要：JSON 取 message/detail 字段，其余取前段文本。
    控制字符滤除（进台账/异常文本，与判定卡 Cc 闸同源纪律）。"""
    import json as _json

    text = (resp.text or "").strip()
    if not text:
        return ""
    try:
        data = _json.loads(text)
        if isinstance(data, dict):
            for key in ("detail", "message", "error"):
                v = data.get(key)
                if isinstance(v, str) and v.strip():
                    return v.strip()
            return str(data)[:500]
    except ValueError:
        pass
    return "".join(ch for ch in text if ord(ch) >= 32)[:200]


def _retry_after(headers: httpx.Headers) -> float | None:
    """Retry-After：秒数形态直取；HTTP-date（RFC 7231）换算为相对秒；非法回落 None。"""
    raw = headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    from email.utils import parsedate_to_datetime

    try:
        when = parsedate_to_datetime(raw)
        return max(0.0, (when - _now_utc()).total_seconds())
    except (TypeError, ValueError):
        return None


def _now_utc():
    from datetime import UTC, datetime

    return datetime.now(UTC)


def _bounded_get(client: httpx.Client, url: str) -> tuple[int, httpx.Headers, bytes]:
    """流式 GET：累计字节超上限即断——eager read 会在长度检查前把整个
    异常网关响应读进内存，上限形同虚设。返回 (status, headers, content)。"""
    chunks: list[bytes] = []
    total = 0
    with client.stream("GET", url) as resp:
        length = resp.headers.get("content-length")
        # 位数先于 int()：数千位数字串的整数转换本身会抛 ValueError（Python
        # int→str 位数上限），裸异常逃出收口；MAX 是 8 位数，>19 位必超限
        if length and length.isdigit() and len(length) > 19:
            raise ResponseContractError("WQ 响应 Content-Length 头超常（位数 >19）")
        if length and length.isdigit() and int(length) > MAX_RESPONSE_BYTES:
            raise ResponseContractError(
                f"WQ 响应 Content-Length 超上限 {MAX_RESPONSE_BYTES} 字节"
            )
        for chunk in resp.iter_bytes():
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES:
                raise ResponseContractError(
                    f"WQ 响应流式累计超上限 {MAX_RESPONSE_BYTES} 字节"
                )
            chunks.append(chunk)
        return resp.status_code, resp.headers, b"".join(chunks)


def _json_parse(status_code: int, content: bytes) -> dict[str, Any]:
    """响应 JSON 必须是对象；网关返回 HTML/空体统一包装（不裸崩）。

    严格解码（identity.strict_json_loads 单源）：重复键 last-wins 会把
    "result":"FAIL","result":"PASS" 洗成 PASS——负证据被静默改写成人可确认；
    NaN/Infinity 同拒（非法 JSON）。体量上限由 _bounded_get 在流式读取时执行。"""
    from .identity import strict_json_loads

    try:
        # 严格 UTF-8：替换模式解码（\xff → U+FFFD）后仍能过 JSON——
        # 线上字节与入账语义分裂；按原始字节严格解码
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ResponseContractError(
            f"WQ 响应不是合法 UTF-8（status={status_code}）：{exc}"
        ) from exc
    try:
        data = strict_json_loads(text)
    except (ValueError, RecursionError) as exc:
        # JSONDecodeError/严格解码的拒走这；极深嵌套（10 万层数组）会让解析器
        # 抛 RecursionError——裸逃会卡 submitted / 中断整批 resume，同属契约漂移
        raise ResponseContractError(
            f"WQ 响应不是合法 JSON（status={status_code}）：{type(exc).__name__}"
        ) from exc
    if not isinstance(data, dict):
        # 结构漂移（数组/空体）与网络故障不同类：重试无意义
        raise ResponseContractError(f"WQ 响应 JSON 必须是对象（status={status_code}）")
    return data
