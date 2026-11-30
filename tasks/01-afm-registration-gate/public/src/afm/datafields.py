"""datafields 只读拉取与本地缓存（issue #32 PR1）。

issue #30 实证约束（memory: wq-platform-behavior-map 同源）：
- ``GET /data-fields`` 只读零额度；
- search 参数模糊匹配质量差且连续 429——不可用；
- 分页拉取（limit/offset）可行，429 退避重试实证有效（analyst4 全量
  1324 字段拉通，``_tmp/20260913-issue-30/probe-analyst4.py``）。

缓存是可重建的本地快照（gitignored state/run/），不是真相源：无 TTL、
手动刷新。suggest 只吃纯字段名列表（纯函数不 import 本模块——网络层
不进建议器）。
"""

import dataclasses
import datetime
import json
import pathlib
import time
from collections.abc import Callable
from typing import Any

from . import paths, safeio

# 唯一 scope（intent 定标：USA / TOP3000 / Delay-1 / EQUITY）
SCOPE_PARAMS = {
    "instrumentType": "EQUITY",
    "region": "USA",
    "universe": "TOP3000",
    "delay": 1,
}

PAGE_LIMIT = 50  # probe 实证页大小上限（analyst4 拉通用此值）
RETRY_429_SECONDS = 5.0  # probe 实证退避间隔（429 撞上 sleep(5) 重试过）
MAX_429_RETRIES = 10  # 连续退避上限：平台持续限流时 loud 停，不死循环
THROTTLE_SECONDS = 1.0  # 翻页间隔（probe 同款：预防性限速，省 429 重试）
MAX_PAGES = 200  # 无 count 时的硬页帽（count 已知时用 ceil(count/PAGE)+2）

# v2（双谱系轮 2 同点）：fields[].dataset 从平铺 str 改平台原始嵌套 {id: …}
# v3（issue #72 PR1）：保留平台富元数据（description/coverage/alphaCount…）。
# 旧缓存被本版本拒——重刷一次即可（GET /data-fields 只读零额度）。
SCHEMA_VERSION = "afm-datafields-cache/v3"

# 平台字段类型（pr-ready sibling S4：先立常量再进 PR3——VECTOR 路线落地时
# 不再长出第二份字面量）
TYPE_MATRIX = "MATRIX"
TYPE_VECTOR = "VECTOR"

_DATA_FIELDS_PATH = "/data-fields"


@dataclasses.dataclass(frozen=True)
class DataField:
    """一个平台字段。

    id / type / dataset 三键**必填**（缺则整行拒——既有闸不动）；其余是平台
    富元数据（issue #72 PR1 起保留）：**键缺失或类型不符一律落 None，不拒行**。

    可选键落到 None 与「缺 id 拒行」是两件事：前者只是这一行少了个形容词，
    后者是这行根本没用。把它们混为一谈，dateCoverage 那 23.6% 的空缺会把整个
    缓存窄化——正是本模块的既有闸要防的那件事。
    """

    id: str
    type: str
    dataset: str
    # ---- 平台富元数据（可选）----
    description: str | None = None
    dataset_name: str | None = None
    subcategory_name: str | None = None
    # 截面覆盖率（0..1）：稀疏字段撞 LOW_SUB_UNIVERSE_SHARPE 的先验
    coverage: float | None = None
    # 拥挤度双口径（平台全站统计，非本账号）：ch06「小众 × 高价值」的直接度量
    user_count: int | None = None
    alpha_count: int | None = None
    date_created: str | None = None
    # 时间覆盖——平台只对约 76% 的字段给值（缺者落 None）
    date_coverage: float | None = None


@dataclasses.dataclass(frozen=True)
class FieldStats:
    """旁注用平台元数据三元组（issue #92）：coverage / 拥挤度双口径。

    从 DataField 投影（`field_stats_map()`），**不含** description/dataset_name
    ——那两个有各自的窄投影（description_map / dataset_name_map，issue #57 PR2），
    本类只装 #92 新接的三个数，不合并旧投影（旧投影的消费者与语义已钉死，不动）。

    三个值都是可缺元数据 ⇒ 各自可为 None，渲染层逐值如实写「无」
    （「覆盖率：无」本身就是信息——该字段在缓存里但平台没给这个数）。
    """

    coverage: float | None = None
    alpha_count: int | None = None
    user_count: int | None = None


@dataclasses.dataclass(frozen=True)
class DatafieldsCache:
    """缓存整体：拉取时刻 + scope + 字段清单（加载失败 loud，不静默降级）。"""

    fetched_at: str  # RFC3339
    fields: list[DataField]

    def matrix_ids(self) -> list[str]:
        """MATRIX 字段名（issue #32 PR1 开族池素材）。"""
        return [f.id for f in self.fields if f.type == TYPE_MATRIX]

    def vector_ids(self) -> list[str]:
        """VECTOR 字段名（issue #32 PR3 聚合入场素材——vec_avg 包装在 suggest 层）。"""
        return [f.id for f in self.fields if f.type == TYPE_VECTOR]

    def type_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for f in self.fields:
            counts[f.type] = counts.get(f.type, 0) + 1
        return dict(sorted(counts.items()))

    def dataset_map(self) -> dict[str, str]:
        """字段名 → 数据集 id 全类型超集投影（sibling S6：与 matrix_ids 同族；
        全类型是故意的——超集查表不 miss，消费者按需收窄）。"""
        return {f.id: f.dataset for f in self.fields}

    def description_map(self) -> dict[str, str]:
        """字段名 → 平台描述原文（issue #57 PR2 开族语义旁注）。

        与 `dataset_map` 同族（全类型超集投影，超集查表不 miss）。
        **空描述不进 map**——消费方查不到即「无描述可查」，与「描述是空串」
        在渲染上是同一件事，但显式的缺失比空串更不容易被误读成「查过、确实没有」。
        """
        return {
            f.id: f.description for f in self.fields if (f.description or "").strip()
        }

    def dataset_name_map(self) -> dict[str, str | None]:
        """字段名 → 数据集**名字**（`dataset.name`，非 id）全类型超集投影。

        与 `dataset_map`（id 版，epsilon 槽位打分用）分开：那份的消费者要的是
        可比较的键，这份的消费者（issue #57 PR2 旁注）要的是**给人读**的出处。
        `dataset.name` 是可缺元数据（`_parse_field_row` 不拒 None 行）⇒ 值可为
        None，由消费方如实处理（当前唯一消费者——`suggest._field_note_lines`——
        **省掉整个「数据集：」段**），不在这里替它编一个假名字。
        """
        return {f.id: f.dataset_name for f in self.fields}

    def field_stats_map(self) -> dict[str, FieldStats]:
        """字段名 → 平台元数据三元组（issue #92：coverage/拥挤度进候选旁注）。

        全类型超集投影（与 description_map 同族），但**不过滤**：所有字段都进
        map，平台缺值的字段保留为全 None 的 FieldStats 哨兵——消费方
        （`suggest._field_note_lines`）据「键在不在 map」区分两种「没有」：
        键不在（未注入/字段不在缓存）⇒ 整段不出现（无缓存时旧输出逐字不变）；
        键在但值 None（平台没给这个数）⇒ 该值如实渲染「无」。过滤策略与
        description_map（滤空描述）**刻意不同**，不合并。
        """
        return {
            f.id: FieldStats(
                coverage=f.coverage, alpha_count=f.alpha_count, user_count=f.user_count
            )
            for f in self.fields
        }

    def dataset_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for f in self.fields:
            counts[f.dataset] = counts.get(f.dataset, 0) + 1
        return dict(sorted(counts.items()))

    def by_id(self) -> dict[str, DataField]:
        """字段名 → 字段对象（issue #72：机制卡要按 id 核对字段真实性，
        不该在消费方重建第二份口径）。"""
        return {f.id: f for f in self.fields}


def fetch_datafields(
    get_page: Callable[[int], tuple[int, dict[str, Any]]],
    *,
    sleep: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], str] | None = None,
) -> DatafieldsCache:
    """全量分页拉取（无 search——issue #30 实证 429 源；裸分页首页 200 已证）。

    get_page(offset) -> (status_code, body)：注入式 HTTP（测试 stub / 真实
    client 各自装配，本模块不持连接）。429 退避重试至上限 loud 停；其余
    非 200 直接抛（契约漂移不静默吞）。

    三道防半截护栏（pr-ready 三路审计 P1/P2：短页启发式区分不了「到头」
    与「平台打嗝」，半截缓存会静默窄化开族池）：
    ① 缺 results 键 / 非 dict 体 / 行级坏形态 → 契约漂移 loud 抛
      （codex 轮 1 P1：静默过滤坏行后 count 仍匹配，缓存照样窄化）；
    ② 满页页数帽 = min(ceil(count/PAGE_LIMIT)+2, MAX_PAGES)——绝对帽防
      超大 count 让帽失牙齿；末页（短页/空页）先收尾，帽只拦「满页不停」
      （offset 契约漂移的形态）；
    ③ 收尾 count 终检 + id 查重：行数不符或重复 → 拒写。
    """
    rows: list[dict[str, Any]] = []
    offset = 0
    retries = 0
    pages = 0
    expected_total: int | None = None
    while True:
        status, body = get_page(offset)
        if status == 429:
            retries += 1
            if retries > MAX_429_RETRIES:
                raise RuntimeError(
                    f"datafields 拉取连续 {MAX_429_RETRIES} 次 429——平台限流未退，"
                    f"稍后再刷（已拉 {len(rows)} 行不入缓存）"
                )
            sleep(RETRY_429_SECONDS)
            continue
        if status != 200:
            raise RuntimeError(
                f"datafields 拉取异常 status={status}（offset={offset}）"
            )
        retries = 0
        if not isinstance(body, dict):
            raise RuntimeError("datafields 响应非 JSON 对象——契约漂移")  # noqa: TRY004
        if "results" not in body:
            # 缺键 ≠ 空页：中段坏页静默当末页 = 半截缓存（审计 P1）
            raise RuntimeError(
                f"datafields 响应缺 results 键（offset={offset}）——契约漂移，"
                "不当末页收尾"
            )
        if expected_total is None:
            c = body.get("count")
            if not (isinstance(c, int) and not isinstance(c, bool) and c > 0):
                # 真实响应每页都带总 count（probe 实证）；缺失即契约变化，
                # 终检失去锚点——fail-closed 拒拉，不静默降级（审计 P2-3）
                raise RuntimeError(
                    f"datafields 首页响应缺有效 count（got {c!r}）——契约漂移，拒拉"
                )
            expected_total = c
        batch = body["results"]
        if not isinstance(batch, list):
            raise RuntimeError("datafields 响应 results 非列表——契约漂移")  # noqa: TRY004
        rows.extend(batch)
        pages += 1
        if len(batch) < PAGE_LIMIT:
            break  # 末页（含越界空页）——数据侧收尾优先于页帽（deepseek 轮 2 P2：
            # 恰好 N 满页 + 1 空页收尾的整倍数形态不得被帽误拒）
        cap = min(-(-expected_total // PAGE_LIMIT) + 2, MAX_PAGES)
        if pages > cap:
            # 满页不停才是 offset 漂移的形态——帽只拦这个
            raise RuntimeError(
                f"datafields 翻页超上限（{pages} > {cap}，offset={offset}）——"
                "平台 offset 契约漂移，拒写缓存"
            )
        offset += len(batch)  # 实收步进：服务器单页超发时不重不漏
        sleep(THROTTLE_SECONDS)
    if expected_total is not None and len(rows) != expected_total:
        raise RuntimeError(
            f"datafields 拉取行数 {len(rows)} ≠ count {expected_total}——"
            "疑似半截（中途短页），拒写缓存"
        )
    fields = [_parse_field_row(r) for r in rows]
    _reject_duplicate_ids(fields)
    now_fn = now_fn or (lambda: datetime.datetime.now(datetime.UTC).isoformat())
    return DatafieldsCache(fetched_at=now_fn(), fields=fields)


def _opt_str(row: Any, *path: str) -> str | None:
    """取可选字符串键（支持嵌套路径）；缺失/空串/类型不符一律 None。"""
    cur = row
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur if isinstance(cur, str) and cur else None


def _opt_num(row: Any, key: str, typ: type | tuple[type, ...]) -> Any:
    """取可选数值键；缺失/类型不符一律 None。

    bool 显式排除——Python 里 True 是 int 的实例，不排会把 flag 当计数收下。
    """
    v = row.get(key) if isinstance(row, dict) else None
    if isinstance(v, bool) or not isinstance(v, typ):
        return None
    return v


def _parse_field_row(row: Any) -> DataField:
    """行级严格校验（fetch 与 load 共用同一条闸——codex 轮 1 P1）。

    任一行缺 id/type/dataset.id 即整体拒绝：静默过滤坏行后行数可与 count
    恰好相符，缓存照样窄化（probe 实证真实数据三字段齐全，零容忍零成本）。

    可选富元数据（issue #72 PR1）走另一条路——落 None 不拒行，理由见 DataField。
    """
    if not isinstance(row, dict):
        raise RuntimeError(  # noqa: TRY004
            f"datafields 行非 JSON 对象（{str(row)[:50]!r}）——契约漂移"
        )
    fid, ftype = row.get("id"), row.get("type")
    ds = row.get("dataset")
    ds_id = ds.get("id") if isinstance(ds, dict) else None
    if not (
        isinstance(fid, str)
        and fid
        and isinstance(ftype, str)
        and ftype
        and isinstance(ds_id, str)
        and ds_id
    ):
        raise RuntimeError(
            f"datafields 行缺 id/type/dataset.id 必填项（id={fid!r}）——"
            "契约漂移，拒收（fail-closed，不静默滤行）"
        )
    return DataField(
        id=fid,
        type=ftype,
        dataset=ds_id,
        description=_opt_str(row, "description"),
        dataset_name=_opt_str(row, "dataset", "name"),
        subcategory_name=_opt_str(row, "subcategory", "name"),
        coverage=_opt_num(row, "coverage", (int, float)),
        user_count=_opt_num(row, "userCount", int),
        alpha_count=_opt_num(row, "alphaCount", int),
        date_created=_opt_str(row, "dateCreated"),
        date_coverage=_opt_num(row, "dateCoverage", (int, float)),
    )


def _reject_duplicate_ids(fields: list[DataField]) -> None:
    """id 查重（codex 轮 1 P2：重叠页/手写缓存的重复行让统计失真）。"""
    if len({f.id for f in fields}) != len(fields):
        raise RuntimeError("datafields 含重复字段 id——offset 语义漂移或缓存手改，拒收")


# 富元数据里「平台应当对每个字段都有值」的键（probe 实测 100% 覆盖，themes 除外）。
_RICH_ALWAYS_PRESENT = (
    "description",
    "dataset_name",
    "subcategory_name",
    "coverage",
    "user_count",
    "alpha_count",
    "date_created",
)


def _reject_all_none_rich_metadata(fields: list[DataField]) -> None:
    """全局契约漂移检查（issue #72 评审 P2）：某个必然有值的键**整列全空**即拒收。

    与行级规则的分工是本检查的全部要点：**单个字段**少一个形容词是正常的（可选键
    就该落 None）；**整列全空**不是——那意味着平台改了键名或类型，而缓存会带着一整列
    None 静默通过全部既有闸，下游据此下的结论（如「alphaCount 中位 86」「这批字段
    冷门」）与事实脱钩，且无从察觉。

    本模块的历史正是平台改过字段形态（v2 把 dataset 从平铺 str 改成嵌套 dict）——
    那时靠的是人看出来，这次让缓存自己喊。

    只挂在 load（消费入口）不挂 fetch：生产端已有 count 校验、行级必填闸、重复 id 闸
    三道，且测试用合成数据造缓存属正常；消费端才是「静默用坏数据」的发生地。
    """
    if not fields:
        return
    for name in _RICH_ALWAYS_PRESENT:
        if all(getattr(f, name) is None for f in fields):
            raise RuntimeError(
                f"datafields 富元数据「{name}」在整个缓存里一个值都没有——"
                "要么平台改了键名/类型（契约漂移），要么本模块的解析失效。"
                "⚠️ **重刷修不好这一条**（只是把同样的坏数据再拉一遍）——"
                "不过 `afm design fields --refresh` 会在落盘后**立刻回读**，"
                "先核对平台原始响应（`afm design fields --refresh` 会打印统计但不验富元数据；"
                "要看原始行请临时打一次 GET /data-fields），再决定是改解析还是改判据。"
                "**在此之前的缓存不予采信**（fail-closed，无绕过口）。"
            )


def wq_get_page(client: Any, offset: int) -> tuple[int, dict[str, Any]]:
    """真实装配：WQClient（已认证）→ get_page 闭包。

    不放进 WQClient 类方法——datafields 是 issue #32 新增消费者，client
    四能力（issue #1 定界）不随消费者扩；组合优于继承扩边。
    网络异常与 200 解析失败在此转 RuntimeError（codex 轮 1 P1：一句话
    收口，不砸 traceback）；非 200 的体无人消费（fetch 只看 status），
    不解析。
    已知豁免（挂账）：直接用 client._client.get 绕过 _bounded_get 的
    字节上限——limit=50 钉死页大小 + count 终检兜底，无现实触发路径；
    PR3 复用拉取骨架时议 WQClient 公共薄 GET 面。
    """
    import httpx

    try:
        resp = client._client.get(
            _DATA_FIELDS_PATH,
            params={**SCOPE_PARAMS, "limit": PAGE_LIMIT, "offset": offset},
        )
    except httpx.RequestError as exc:
        raise RuntimeError(f"datafields 请求失败（offset={offset}）：{exc}") from exc
    if resp.status_code == 200:
        try:
            body = resp.json()
        except ValueError as exc:
            raise RuntimeError(
                f"datafields 200 响应非合法 JSON（offset={offset}）：{exc}"
            ) from exc
    else:
        body = {}
    return resp.status_code, body


def save_cache(
    cache: DatafieldsCache, path: pathlib.Path | None = None
) -> pathlib.Path:
    """原子写缓存（**覆盖是意图**；写入侧防线与全仓同源——`safeio.replace_atomic`）。"""
    path = path or paths.datafields_cache_path()
    payload = {  # （父目录由 `replace_atomic` 自建，此处不再重复 mkdir）
        "schema_version": SCHEMA_VERSION,
        "fetched_at": cache.fetched_at,
        "scope": SCOPE_PARAMS,
        "fields": [
            # dataset/subcategory 保持平台原始嵌套形态——load 行级闸与 fetch
            # 同构单源；可选键原样回写（None 也写，读回即 None，roundtrip 等值）
            {
                "id": f.id,
                "type": f.type,
                "dataset": {"id": f.dataset, "name": f.dataset_name},
                "description": f.description,
                "subcategory": {"name": f.subcategory_name},
                "coverage": f.coverage,
                "userCount": f.user_count,
                "alphaCount": f.alpha_count,
                "dateCreated": f.date_created,
                "dateCoverage": f.date_coverage,
            }
            for f in cache.fields
        ],
    }
    safeio.replace_atomic(
        path, json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")
    )
    return path


def load_cache(path: pathlib.Path | None = None) -> DatafieldsCache | None:
    """读缓存：缺位返回 None（调用方注记提示刷新）；存在但结构不符 loud 抛。

    所有坏形态统一转 RuntimeError（CLI 两处调用方只捕它——损坏 JSON 若裸抛
    JSONDecodeError 会逃出护栏砸 traceback，pr-ready 三路审计 P1/P2 同点）。
    """
    path = path or paths.datafields_cache_path()
    try:
        raw = safeio.read_no_follow(path)  # 落点读取不跟随 symlink（写读对称）
    except ValueError as exc:
        # ⚠️ 本函数的契约是「坏形态一律转 `RuntimeError`」（CLI 两处调用方只捕它）——
        # `read_no_follow` 对 symlink 抛的 `ValueError` 若直接漏出去，就成了 traceback
        # 而不是那句「重刷：afm design fields --refresh」（第 5 轮两谱系同点）。
        raise RuntimeError(
            f"datafields 缓存不可读：{exc}——重刷：afm design fields --refresh"
        ) from exc
    if raw is None:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise RuntimeError(
            f"datafields 缓存损坏（非合法 JSON）：{exc}——重刷：afm design fields --refresh"
        ) from exc
    if not isinstance(payload, dict):
        raise RuntimeError(  # noqa: TRY004
            "datafields 缓存非 JSON 对象——重刷：afm design fields --refresh"
        )
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise RuntimeError(
            f"datafields 缓存 schema 不符（{payload.get('schema_version')!r} ≠ "
            f"{SCHEMA_VERSION!r}）——重刷：afm design fields --refresh"
        )
    if payload.get("scope") != SCOPE_PARAMS:
        # codex 轮 1 P1：旧 scope 的缓存（如换 region 后）被静默使用——
        # 建议器视野与 scope 错配
        raise RuntimeError(
            f"datafields 缓存 scope 不符（{payload.get('scope')!r} ≠ {SCOPE_PARAMS!r}）"
            "——重刷：afm design fields --refresh"
        )
    fetched_at = payload.get("fetched_at")
    if not isinstance(fetched_at, str) or not fetched_at:
        raise RuntimeError(
            "datafields 缓存缺 fetched_at——重刷：afm design fields --refresh"
        )
    raw_fields = payload.get("fields")
    if not isinstance(raw_fields, list) or not raw_fields:
        raise RuntimeError(
            "datafields 缓存 fields 缺失/为空——重刷：afm design fields --refresh"
        )
    # 与 fetch 同一条行级闸（codex 轮 1 P1：静默滤行=窄化缓存；手写缓存
    # 同标准，不留第二套口径）
    fields = [_parse_field_row(r) for r in raw_fields]
    _reject_duplicate_ids(fields)
    _reject_all_none_rich_metadata(fields)
    return DatafieldsCache(fetched_at=fetched_at, fields=fields)
