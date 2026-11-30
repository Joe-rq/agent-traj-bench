"""授权文件（afm-grant/v1）读写与登记校验。

授权数值（额度/时窗/签署人）只由人手填——AI 不代填、不从旧系统继承。
登记边界三道闸：scope 钉死、确认短语（AUTHORIZE + grant_id 去掉 GRANT-v1-
前缀后的前 12 位哈希段——全熵 48bit，取 ID 头部只剩 3 hex 是熵陷阱）、
身份核验（grant_id = 去 grant_id 字段的 canonical JSON 哈希，改数值 = 新文件 =
新 ID；file_sha256 只记录原文，重排版不改 ID）。
grant 文件住 state/run/grants/（gitignored）。
"""

import hashlib
import pathlib
from typing import Any

import yaml

from .identity import content_hash, grant_id_from_doc
from .storage import normalize_grant_time, now_rfc3339


class _UniqueKeyLoader(yaml.SafeLoader):
    """拒绝重复键的 SafeLoader：人审看到的值必须等于生效值（last-wins 会分裂）。"""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in seen:
                raise yaml.MarkedYAMLError(
                    f"含重复键 {key!r}（人审值与生效值会分裂）",
                    key_node.start_mark,
                )
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


SCHEMA = "afm-grant/v1"
_CONFIRM_PREFIX = "AUTHORIZE "
# 短语取哈希段（grant_id 去掉 "GRANT-v1-" 前缀后的前 12 hex，全熵 48bit）——
# 别取 ID 头部：前缀吃掉 9 字符只剩 3 hex = 12bit 熵，确认闸退化为可猜
_CONFIRM_HASH_LEN = 12


def confirm_fragment(grant_id: str) -> str:
    """确认短语用的哈希段：GRANT-v1- 前缀之后的 hex 段前 12 位（全熵）。"""
    return grant_id.removeprefix("GRANT-v1-")[:_CONFIRM_HASH_LEN]


def compute_grant_id(doc: dict) -> str:
    """授权身份（identity.grant_id_from_doc 单源）：去 grant_id 字段后算 canonical
    JSON 哈希。收已解析的 doc——调用方负责读文件一次（防多读 TOCTOU）。"""
    return grant_id_from_doc(doc)


def grant_row_from_doc(doc: dict[str, Any]) -> dict[str, Any]:
    """已加载/派生的 grant doc → register_grant 载荷（展平映射的唯一一份）。

    _raw_sha256（load_grant / derive_daily_doc 注入的原文哈希）在此弹出转
    file_sha256。kind 直传不缺省——「缺省 = one_shot」归 register_grant 所有，
    别在这里再写一份默认。
    """
    return {
        "grant_id": doc["grant_id"],
        "scope_region": doc["scope"]["region"],
        "scope_universe": doc["scope"]["universe"],
        "scope_delay": doc["scope"]["delay"],
        "max_simulations": doc["max_simulations"],
        "not_before": doc.get("not_before"),
        "not_after": doc.get("not_after"),
        "authorized_by": doc["authorized_by"],
        "intent": doc["intent"],
        "file_sha256": doc.pop("_raw_sha256"),
        "kind": doc.get("kind"),
    }


def load_grant(path: pathlib.Path) -> dict[str, Any]:
    """读授权文件并核身份与结构；时限归一为 UTC Z 形态。

    文件读一次（bytes），身份/结构校验与 file_sha256 同源——防多读 TOCTOU。
    """
    raw = path.read_bytes()
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=_UniqueKeyLoader)
    except yaml.MarkedYAMLError as exc:
        # 只报行列号——异常原文可能含授权人实名等敏感行内容
        mark = exc.problem_mark
        where = f"行 {mark.line + 1} 列 {mark.column + 1}" if mark else "未知位置"
        raise ValueError(f"授权文件不是合法 YAML：{path}（{where}）") from None
    except (yaml.YAMLError, UnicodeDecodeError):
        raise ValueError(f"授权文件不是合法 YAML：{path}") from None
    if not isinstance(doc, dict):
        raise ValueError(f"授权文件不是 YAML 字典：{path}")  # noqa: TRY004
    if doc.get("grant_id") is None:
        # 两步写法（先写无 ID 版→算哈希→回填）的中间态：loud fail 并指出那一步没跑完
        raise ValueError(
            f"授权文件缺 grant_id：{path}（两步写法没跑完？先算 compute_grant_id 再回填）"
        )
    # 未知字段拒绝：拼错的 not_afer 会静默丢掉截止时间限制（缺失 = 无截止 = 无限授权）
    allowed_grant_keys = {
        "schema_version",
        "grant_id",
        "scope",
        "max_simulations",
        "authorized_by",
        "intent",
        "not_before",
        "not_after",
        "kind",
    }
    unknown_grant_keys = set(doc) - allowed_grant_keys
    if unknown_grant_keys:
        raise ValueError(
            f"授权文件含未知字段 {sorted(unknown_grant_keys)}——"
            "扩展元数据用独立字段，别拼错时窗键名"
        )
    # kind（issue #14 日预算闸）：YAML 侧只许 standing（常设授权）；缺省 = 一次性
    # 授权（存量写法零变化）。daily 行由 grant-daily 机器派生、不落 YAML——
    # 手写 kind: daily 越过派生校验（父授权时窗/幂等）的口子在这里堵死。
    # 显式写 kind: 键但值为 null 同拒（写了又空 = 半截意图，静默吞成 one_shot
    # 会让「缺省」和「非法显式值」语义混淆）。
    doc_kind = doc.get("kind")
    if "kind" in doc and doc_kind is None:
        raise ValueError("kind 显式置空（null）——要一次性授权就删掉该键，别写半截")
    if doc_kind is not None and doc_kind != "standing":
        raise ValueError(
            f"kind 只许 'standing' 或缺省（一次性授权）：{doc_kind!r}"
            "（daily 行由 grant-daily 派生，不许手写）"
        )
    if doc_kind == "standing" and doc.get("not_after") is None:
        raise ValueError(
            "常设授权必须写 not_after（30 天复核期，不自动续命——"
            "缺失 = 无截止 = 无限授权）"
        )

    errors: list[str] = []
    if doc.get("schema_version") != SCHEMA:
        errors.append(f"schema_version 必须是 {SCHEMA}")
    expected_id = grant_id_from_doc(doc)
    if doc.get("grant_id") != expected_id:
        raise ValueError(
            f"授权文件身份不符：{path} 的 grant_id={doc.get('grant_id')}"
            f"，按内容应算得 {expected_id}（改数值 = 新授权文件 = 新 grant_id）"
        )
    scope = doc.get("scope")
    if not isinstance(scope, dict):
        errors.append("scope 必须是字典")
    else:
        # scope 未知字段拒绝：误缩进的 not_after 落进 scope 会被静默丢弃，
        # 授权变成无截止时间（与顶层未知字段拒绝同理由）
        allowed_scope_keys = {"region", "universe", "delay"}
        unknown_scope_keys = set(scope) - allowed_scope_keys
        if unknown_scope_keys:
            errors.append(
                f"scope 含未知字段 {sorted(unknown_scope_keys)}（误缩进的时窗键？）"
            )
        if scope.get("region") != "USA":
            errors.append("scope.region 必须是 USA（V1 钉死）")
        if scope.get("universe") != "TOP3000":
            errors.append("scope.universe 必须是 TOP3000（V1 钉死）")
        if type(scope.get("delay")) is not int or scope.get("delay") != 1:
            errors.append(
                "scope.delay 必须是整数字面量 1（V1 钉死；delay: yes 强转 True 的坑）"
            )
    max_sims = doc.get("max_simulations")
    if type(max_sims) is not int or max_sims <= 0:
        errors.append(f"max_simulations 必须是正整数字面量：{max_sims!r}")
    if not str(doc.get("authorized_by", "")).strip():
        errors.append("authorized_by 必须非空（授权人实名）")
    if not str(doc.get("intent", "")).strip():
        errors.append("intent 必须非空（授权意图写明）")
    if errors:
        raise ValueError(f"授权文件不合法：{path}：{errors}")

    doc["_raw_sha256"] = hashlib.sha256(raw).hexdigest()
    doc["not_before"] = normalize_grant_time(doc.get("not_before"), "not_before")
    doc["not_after"] = normalize_grant_time(doc.get("not_after"), "not_after")
    if (
        doc["not_before"] is not None
        and doc["not_after"] is not None
        and doc["not_before"] > doc["not_after"]
    ):
        raise ValueError(
            f"授权时窗倒置：not_before {doc['not_before']} > not_after {doc['not_after']}"
        )
    return doc


def daily_window(now_str: str) -> tuple[str, str]:
    """当日窗端点（UTC 日界，闭区间）：(dayT00:00:00Z, dayT23:59:59Z)。

    窗形态的唯一定义——derive_daily_doc 与测试 fixture 共用，别再手抄端点。
    """
    day = now_str[:10]  # RFC3339 Z 形态前 10 位即 UTC 日（字典序=时间序）
    return f"{day}T00:00:00Z", f"{day}T23:59:59Z"


def derive_daily_doc(standing_row: Any, now_str: str | None = None) -> dict[str, Any]:
    """从常设授权行派生当日 grant doc（issue #14 日预算闸，UTC 日界）。

    派生不是新人手授权：authorized_by/intent 的授权语义继承父行，人手边界
    发生在常设授权登记那一次（AUTHORIZE 敲一次）。同日重复派生 → 同内容 →
    同 grant_id（内容寻址），register_grant 幂等路径收第二次。

    当日窗 = [dayT00:00:00Z, dayT23:59:59Z]（UTC 日界，维护者 2026-09-11 拍板）。
    边界语义由共享闸定义：start_submission 闭区间比较（not_after >= now）+
    now_rfc3339 秒级截断——当日窗与次日窗无重叠也无死区，边界秒归属当日窗，
    「不双算、不滚次日」由共享机制保证，派生端只填端点。

    standing_row：台账 grants 行（get_grant 返回）；now_str：RFC3339 Z 形态
    （测试注入固定时刻，缺省当前 UTC）。
    """
    if standing_row["kind"] != "standing":
        raise ValueError(
            f"只有常设授权（kind=standing）可派生日额度：{standing_row['grant_id']}"
            f" 的 kind={standing_row['kind']!r}"
        )
    if now_str is None:
        now_str = now_rfc3339()
    # 父授权时窗（30 天复核期）：过期/未生效的 standing 不许再派生
    if standing_row["not_before"] and standing_row["not_before"] > now_str:
        raise ValueError(
            f"常设授权未生效（not_before={standing_row['not_before']}）：不许派生"
        )
    if standing_row["not_after"] and standing_row["not_after"] < now_str:
        raise ValueError(
            f"常设授权已过复核期（not_after={standing_row['not_after']}）："
            "按无价值率复核后登记新 standing，不许自动续命"
        )
    not_before, not_after = daily_window(now_str)
    # 夹父复核期尾巴：standing not_after 落在当日中途时，日行不得越过它——
    # 否则复核期结束后当口还能烧满当日额度（极值可多授权约 24h）。
    # 夹后仍有序：派生时刻必有 now ≤ 父 not_after 且 now ≤ 当日末秒。
    if standing_row["not_after"] is not None:
        not_after = min(not_after, standing_row["not_after"])
    doc: dict[str, Any] = {
        "schema_version": SCHEMA,
        "kind": "daily",
        "scope": {
            "region": standing_row["scope_region"],
            "universe": standing_row["scope_universe"],
            "delay": standing_row["scope_delay"],
        },
        "max_simulations": standing_row["max_simulations"],
        "authorized_by": standing_row["authorized_by"],
        "intent": f"derived from {standing_row['grant_id']}（日预算派生，机器生成）",
        "not_before": not_before,
        "not_after": not_after,
    }
    doc["grant_id"] = grant_id_from_doc(doc)
    # 派生行无 YAML 文件：file_sha256 记派生 doc 的 canonical 哈希（记录性唯一键，
    # 身份由 grant_id 承担）——同日同内容同哈希，UNIQUE 不与幂等路径冲突
    doc["_raw_sha256"] = content_hash(doc)
    return doc


def check_confirm_phrase(phrase: str, grant_id: str) -> None:
    """确认短语 = AUTHORIZE <哈希段前 12 hex>——证明人读过 ID 并认可登记。

    注意取哈希段而非 ID 头部：GRANT-v1- 前缀占 9 字符，取头部只剩 3 hex=12bit
    熵（CAND-/PLAN- 同前缀家族同此坑）。
    """
    if phrase.strip() != f"{_CONFIRM_PREFIX}{confirm_fragment(grant_id)}":
        # 不回显期望值——回显会把「人读过 ID」闸变成自助 oracle
        # （假短语→从报错抠出正确短语→重发，全程零人参与）
        raise ValueError(
            "确认短语不符（AUTHORIZE + grant_id 去掉 GRANT-v1- 前缀后的"
            f"前 {_CONFIRM_HASH_LEN} 位哈希段，规则见 confirm_fragment docstring）"
        )
