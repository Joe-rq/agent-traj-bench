"""内容身份：先归一化，再 sha256。

同一内容经不同路径（本地生成 / 回放导出 / 平台快照）进入时必须坍缩成同一行账。
参考原教训（wqb_simulator.py:76-89）：language 大小写、表达式空白、settings 默认字段
不归一，会把同一 alpha 拆成两行、研究分母双计——归一化第一天就写。
"""

import hashlib
import json
import math
import re
from typing import Any

# settings 归一化默认值：与参考原 identity.py:24-40 对齐
_SETTINGS_DEFAULTS = {
    "instrumentType": "EQUITY",
    "visualization": False,
    "language": "FASTEXPR",
    # 后 5 键对齐平台成功 POST 全套形态（首航第五跑 9 键形态被 400 拒；
    # replay 全 13 键从未被拒——值取自第一跑真实成功 POST 的观测原文）
    "pasteurization": "ON",
    "nanHandling": "OFF",
    "unitHandling": "VERIFY",
    "maxPosition": "OFF",
    "maxTrade": "OFF",
}

# language 写法别名：fast_expression/FASTEXPR 是同一语言，不归一会把同一 alpha 拆成两行账
_LANGUAGE_ALIASES = {
    "FAST_EXPRESSION": "FASTEXPR",
}
# instrument 键双形态归一（蛇形→平台驼峰）：同义两键 = 同一 alpha 两个 candidate_id
_INSTRUMENT_KEY_ALIASES = {
    "instrument_type": "instrumentType",
}

_WS = re.compile(r"\s+")


def canonical_json(obj: Any) -> str:
    """排序键 + 紧凑分隔符的确定性 JSON。

    allow_nan=False：NaN/Infinity 是非法 JSON（Python 默认会写出来），落盘的
    观测文件必须能被标准解析器读回；含非有限值在这里 loud fail。"""
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def normalize_expression(expression: str) -> str:
    """压缩首尾与连续空白；表达式语义不变。"""
    return _WS.sub(" ", expression.strip())


def normalize_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """补默认字段；language 统一大写（FASTEXPR 写法分歧是已知拆账来源）。

    白名单校验不在这里做（plan 创建时负责）；这里只管「同义同值」。
    """
    out = dict(settings)
    if "language" in out and isinstance(out["language"], str):
        upper = out["language"].upper()
        out["language"] = _LANGUAGE_ALIASES.get(upper, upper)
    for src_key, dst_key in _INSTRUMENT_KEY_ALIASES.items():
        if src_key in out:
            out.pop(src_key)
            out[dst_key] = settings[src_key]
    for key, value in _SETTINGS_DEFAULTS.items():
        out.setdefault(key, value)
    return out


def strict_json_loads(text: str) -> Any:
    """共享的严格 JSON 解码：拒重复键（last-wins 会让人审值与生效值分裂——
    plan 创建已拒，分类恢复同规则）与 NaN/Infinity 常量（非法 JSON）。"""

    def _no_dupes(pairs):
        seen = {}
        for k, v in pairs:
            if k in seen:
                raise ValueError(f"JSON 含重复键 {k!r}（静默 last-wins 会分裂语义）")
            seen[k] = v
        return seen

    def _no_constants(c):
        raise ValueError(f"JSON 含非法常量 {c}（NaN/Infinity）")

    def _finite_float(raw):
        v = float(raw)
        if not math.isfinite(v):  # 1e999 溢出成 inf：常量闸管不到它（合法 JSON 数形）
            raise ValueError(f"JSON 浮点溢出为非有限值：{raw}")
        return v

    return json.loads(
        text,
        parse_constant=_no_constants,
        parse_float=_finite_float,
        object_pairs_hook=_no_dupes,
    )


def content_hash(obj: Any) -> str:
    """完整 sha256：持久身份不截断——64 bit 在生日界内会碰撞，撞上就静默并账。"""
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def submission_identity(
    alpha_id: str,
    state: str,
    submitted_by: str,
    evidence: str,
    evidenced_at: str,
) -> str:
    """提交身份 = 提交内容哈希（含取证时间——平台状态有时间性，不同时点的
    同文记录是两回事）。住 identity 层（双谱系轮 1 A-3）：storage 复核身份
    需要无环依赖——executor import storage，身份函数放 executor 会造环。"""
    return "SUB-v1-" + content_hash(
        {
            "wq_alpha_id": alpha_id,
            "state": state,
            "submitted_by": submitted_by,
            "evidence": evidence,
            "evidenced_at": evidenced_at,
        }
    )


def candidate_id(expression: str, settings: dict[str, Any]) -> str:
    """候选身份 = 归一化表达式 + 归一化 settings——纯内容寻址，不掺来源。

    同一内容从 replay 导出或生成器产生必须坍缩成同一候选，否则同一表达式会被
    重复建计划、重复烧预算；source/origin_ref 是 candidates 表的 provenance 列，
    不进身份（回放洗成 generated 由登记边界的同 ID 不同内容 loud fail 拦住）。
    """
    return "CAND-v1-" + content_hash(
        {
            "expression": normalize_expression(expression),
            "settings": normalize_settings(settings),
        }
    )


def plan_id(
    candidate: str, grant_id: str, sim_settings: dict[str, Any], gates: dict[str, Any]
) -> str:
    """计划身份 = 候选 + 授权 + 归一化设置 + 门槛；created_at 等展示字段不进身份。"""
    return "PLAN-v1-" + content_hash(
        {
            "candidate_id": candidate,
            "grant_id": grant_id,
            "sim_settings": normalize_settings(sim_settings),
            "gates": gates,
        }
    )


def grant_id_from_doc(doc: dict[str, Any]) -> str:
    """授权身份 = 去掉 grant_id 字段后的 canonical JSON 哈希。

    grant_id 字段是自引用，不能进哈希；改任何数值（含 grant_id 之外的全部字段）
    都会变 ID。文件原文 sha256 另存 grants.file_sha256 列。

    YAML 裸时间（not_after: 2026-09-07T00:00:00Z 不带引号）被 safe_load 解析成
    datetime/date——用 isoformat 确定性地序列化进哈希（同一时刻同一 ID，
    字符串形态 "2026-09-07T00:00:00Z" 与 "2026-09-07T00:00:00+00:00" 哈希不同——
    两步写法读写往返都走同一 loader，身份自洽）。
    （identity.grant_id_from_file 已删：与两步写法的语义不同，双算法会拆账。）
    """
    from datetime import date as _date
    from datetime import datetime as _datetime

    def _ser(obj: Any) -> Any:
        if isinstance(obj, (_datetime, _date)):
            return obj.isoformat()
        raise TypeError(f"授权字段含不可哈希类型：{type(obj).__name__}（{obj!r}）")

    payload = {k: v for k, v in doc.items() if k != "grant_id"}
    canonical = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=_ser
    )
    return "GRANT-v1-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def observation_id(raw: bytes) -> str:
    """原始观测 = 原文全哈希（文件内容寻址）。"""
    return hashlib.sha256(raw).hexdigest()


def file_sha256(path) -> str:
    """文件原文 sha256（登记进台账的 file_sha256 列——candidates/grants 共用）。"""
    import pathlib as _pathlib

    return hashlib.sha256(_pathlib.Path(path).read_bytes()).hexdigest()
