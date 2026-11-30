"""候选文件（afm-candidate/v1）读写与校验。

候选 = 归一化表达式 + 归一化 settings + 来源标记。文件住 state/run/candidates/
（gitignored，含私有表达式——永不入库）。candidate_id 由 identity.candidate_id
按内容计算，写文件前先算好；文件内容与 ID 不一致即拒绝（防止手改文件后拿旧 ID 引用）。
"""

import math
import pathlib
from typing import Any

import yaml

from . import safeio
from .identity import candidate_id, normalize_settings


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


SCHEMA = "afm-candidate/v1"
# sim_settings 白名单：进 plan 的键只有这些（region/universe/delay 由 SCOPE 钉死，
# start_date/end_date 被平台静默忽略——不收，参考原空洞不继承）
_ALLOWED_SETTING_KEYS = frozenset(
    {
        "decay",
        "delay",
        "instrument_type",
        "instrumentType",  # 平台驼峰形态（参考原 settings_json 原样）
        "language",
        "nan_handling",
        "neutralization",
        "pasteurization",
        "nanHandling",  # 平台驼峰全套（对齐真实成功 POST 形态，与 identity 默认同步）
        "unitHandling",
        "maxPosition",
        "maxTrade",
        "region",
        "truncation",
        "unit_handling",
        "universe",
        "visualization",
    }
)


def validate_candidate(doc: dict[str, Any]) -> list[str]:
    """结构校验，返回违规列表（空 = 通过）。"""
    errors: list[str] = []
    if doc.get("schema_version") != SCHEMA:
        errors.append(f"schema_version 必须是 {SCHEMA}")
    if doc.get("source") not in ("replay", "generated"):
        errors.append("source 必须是 replay/generated")
    expr = doc.get("expression")
    if not isinstance(expr, str) or not expr.strip():
        errors.append("expression 必须是非空字符串")
    settings = doc.get("sim_settings")
    if not isinstance(settings, dict) or not settings:
        errors.append("sim_settings 必须是非空字典")
    else:
        unknown = set(settings) - _ALLOWED_SETTING_KEYS
        if unknown:
            errors.append(f"sim_settings 含白名单外的键：{sorted(unknown)}")
        # 非有限数值（1e999 溢出成 inf、NaN）会让 plan 无法作为标准 JSON
        # 模拟请求执行，还会白白烧掉一次不可返还的额度
        for k, v in settings.items():
            if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
                errors.append(f"sim_settings.{k} 含非有限数值（NaN/Infinity）")
        # scope 三键必填且类型严格（授权 scope 比对的前提；delay: yes 强转 True==1 的坑）
        if settings.get("region") != "USA":
            errors.append("sim_settings.region 必须是 USA（V1 钉死）")
        if settings.get("universe") != "TOP3000":
            errors.append("sim_settings.universe 必须是 TOP3000（V1 钉死）")
        if type(settings.get("delay")) is not int or settings.get("delay") != 1:
            errors.append("sim_settings.delay 必须是整数字面量 1（V1 钉死）")
    if not str(doc.get("origin_ref", "")).strip():
        errors.append("origin_ref 必须非空（来源坐标：库/表/行 id 或生成路径）")
    if not doc.get("candidate_id"):
        errors.append("candidate_id 必填（build_candidate 自动计算）")
    return errors


_IGNORED_SETTING_KEYS = ("start_date", "end_date")  # 平台静默忽略——导出时剔除不继承


def build_candidate(
    expression: str, sim_settings: dict[str, Any], source: str, origin_ref: str
) -> dict[str, Any]:
    """构造候选文档：candidate_id 按归一化内容计算（纯内容寻址）。"""
    if (
        "instrument_type" in sim_settings
        and "instrumentType" in sim_settings
        and sim_settings["instrument_type"] != sim_settings["instrumentType"]
    ):
        # 归一化会静默用蛇形覆盖驼峰——值冲突必须先拒（replay 导出也走这里）
        raise ValueError(
            f"settings 同时含 instrument_type={sim_settings['instrument_type']!r} "
            f"与 instrumentType={sim_settings['instrumentType']!r}（同义键值冲突，"
            "归一会静默改写历史设置）"
        )
    settings = {k: v for k, v in sim_settings.items() if k not in _IGNORED_SETTING_KEYS}
    doc = {
        "schema_version": SCHEMA,
        "candidate_id": candidate_id(expression, settings),
        "source": source,
        "expression": expression,
        "sim_settings": normalize_settings(settings),
        "origin_ref": origin_ref,
    }
    errors = validate_candidate(doc)
    if errors:
        raise ValueError(f"候选文档不合法：{errors}")
    return doc


def load_candidate(
    path: pathlib.Path, *, verify_identity: bool = True
) -> dict[str, Any]:
    """读候选文件；verify_identity=True 时连身份复算一起核（默认，写路径用）。

    两层身份校验独立：①文件名 ↔ 文件内 candidate_id（静态一致性，手工整理
    错位的强信号）永远核——与归一化算法演进无关；②按现行算法重算 candidate_id
    只在 verify_identity=True 时核——算法演进（如 4844b1c 扩默认键）会让存量
    文件重算失锚，只读消费者（设计空间账本）可传 False 跳过这层。结构校验
    （validate_candidate）无论哪种模式都全跑。
    """
    raw = safeio.read_no_follow(path)  # 落点读取不跟随 symlink（写读对称）
    if raw is None:
        raise ValueError(f"候选文件不存在：{path}")
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=_UniqueKeyLoader)
    except yaml.MarkedYAMLError as exc:
        # 只报行列号，不回显异常原文——PyYAML 异常含出错行的源文件片段，
        # 可能是私有表达式（不变量⑥私有信息边界在错误路径上同样成立）
        mark = exc.problem_mark
        where = f"行 {mark.line + 1} 列 {mark.column + 1}" if mark else "未知位置"
        raise ValueError(f"候选文件不是合法 YAML：{path}（{where}）") from None
    except yaml.YAMLError:
        raise ValueError(f"候选文件不是合法 YAML：{path}") from None
    if not isinstance(doc, dict):
        raise ValueError(f"候选文件不是 YAML 字典：{path}")  # noqa: TRY004
    errors = validate_candidate(doc)
    if errors:
        raise ValueError(f"候选文件不合法：{path}：{errors}")
    if doc["candidate_id"] != path.stem:
        raise ValueError(
            f"候选文件名与内容身份不符：{path} 文件名指 {path.stem}，"
            f"内容是 {doc['candidate_id']}（手工整理错位）"
        )
    if verify_identity:
        expected = candidate_id(doc["expression"], doc["sim_settings"])
        if doc["candidate_id"] != expected:
            raise ValueError(
                f"候选文件身份不符：{path} 的 candidate_id={doc['candidate_id']}"
                f"，按内容应算得 {expected}（手改文件后旧 ID 即失效；"
                "若文件登记早于归一化算法演进，属身份漂移非手改）"
            )
    return doc


def save_candidate(root: pathlib.Path, doc: dict[str, Any]) -> pathlib.Path:
    """写候选文件：candidates/<candidate_id>.yaml。同 ID 同内容幂等，不同内容报错。

    ⚠️ **读取侧与写入侧都不跟随 symlink**（`safeio`）：本文件的契约是**内容寻址 +
    幂等**——文件名即身份——与 incident / 观测 / 档案**同一族**。落点是 symlink 时
    静默采纳外部内容，等于这条不变式根本没被守住（issue #100 第 3 轮；
    原始豁免理由「`os.replace` 覆盖式语义」只覆盖了发布侧，写入侧是同一个洞）。
    """
    path = root / "candidates" / f"{doc['candidate_id']}.yaml"
    data = yaml.safe_dump(doc, allow_unicode=True, sort_keys=False).encode("utf-8")
    existing = safeio.read_no_follow(path)
    if existing is not None:
        if existing == data:
            return path
        raise ValueError(
            f"候选文件已存在且内容不同：{path}（若怀疑是中断残留，删除后重导）"
        )
    # 原子 no-clobber 发布：中途崩溃不留撕裂的 content-addressed 文件（撕裂=永久毒化），
    # 并发也不再是「后者覆盖前者」而是「读回比对」
    if not safeio.publish_no_clobber(path, data):
        existing = safeio.read_no_follow(path)
        if existing is None:  # 竞态：link 失败后文件又被删了，别报成「内容不符」
            raise ValueError(f"候选落点刚出现又消失，请重跑：{path}")
        if existing != data:
            raise ValueError(
                f"候选文件已存在且内容不同：{path}（若怀疑是中断残留，删除后重导）"
            )
    return path


def candidate_file_sha256(path: pathlib.Path) -> str:
    """候选文件内容哈希（登记进台账的 file_sha256）——原文 sha256。

    ⚠️ 与 `load_candidate` 同规矩：**落点读取不跟随 symlink**。跟随的话，哈希核的是
    仓外文件、而「文件被改过就拒」这条核验就落空了（第 4 轮 A 谱系 P2）。
    """
    import hashlib

    data = safeio.read_no_follow(path)
    if data is None:
        raise ValueError(f"候选文件不存在：{path}")
    return hashlib.sha256(data).hexdigest()
