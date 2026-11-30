"""#196 T4 门槛数值锁定（Phase 2.1b）：margin_a = max(0.02, P97.5(boot(ΔNLL on A′)))。

预注册依据：docs/plan/010-preregistration.json（two_step_lock step 2、
inferential_procedure.bootstrap / gate_T1_T2_per_arm.margin_rule）。

口径（逐项来自预注册，解封前锁定的程序）：
- ΔNLL_a = mean_i [ NLL(L_a, x_i) − NLL(L_raw, x_i) ]，x_i ∈ A′，逐题配对；
- NLL = −log p_gold，T=1（raw logits 不施温度，nll_temperature 主读数）；
- family-clustered bootstrap：按 group_id 整组重采样，10,000 次，seed 20261101，
  每次重采样内重算（metrics.cluster_bootstrap_paired_diff，percentile linear）；
- margin_a = max(0.02, P97.5(boot(ΔNLL_a)))，0.02 为 #53 §3.4 提案下限。

纪律（R1 双谱系评审后加固）：
- 只接受 A′ 集：records 的 split 逐行断言（显式 raise，防 -O 剥除）；
- 冻结身份绑定：records SHA/rows 对照 010-shift-manifest，逐臂
  model_kind/art/adapter SHA 对照 009-s1-manifest（expected_adapters），
  每条评分行 data_sha256 对照 records SHA，六份评分的 code_commit/
  source_sha256/model/revision 必须一致（防混批/错臂/错代码）；
- 锁件 write-once：输出路径已存在即拒绝（supersede＝手工移走旧件＋#196 登记理由，
  不提供代码捷径）；输出路径固定 docs/plan/010-margin-lock.json（resolve 比较）。

跑法（仓库根）：
    uv run python src/analysis/shift_margin.py \
        --scores-dir <六份 {arm}-aprime.jsonl 所在目录> \
        --records data/shift-final-20261102/records/shift_aprime.jsonl \
        --out docs/plan/010-margin-lock.json
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sys

import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(REPO / "src/train"))
import metrics as M  # noqa: E402
from s1_analysis import expected_adapters, validate_score_record  # noqa: E402
import s1_spec as S  # noqa: E402

ARMS = ["base-c0", "hist", "seed42", "seed17", "seed29", "seed41"]
TUNED_ARMS = ["hist", "seed42", "seed17", "seed29", "seed41"]
AXIS = "aprime"
SPLIT = "shift_aprime"
MARGIN_FLOOR = 0.02          # #53 §3.4 提案下限（预注册 margin_rule）
MARGIN_CEIL = 10.0           # sanity 上界（nats/题）：真实 ΔNLL P97.5 不可能接近此量级；
                              # 超出＝评分灾难或手写占位值，fail-closed 人工介入（R3 codex/deepseek P1）
AUTHORITY_KEYS = ("010-shift-manifest", "009-s1-manifest", "010-preregistration")
N_BOOT = 10_000              # 预注册 inferential_procedure.bootstrap.n_resamples
BOOT_SEED = 20261101         # 预注册 inferential_procedure.bootstrap.seed
PREREG = REPO / "docs/plan/010-preregistration.json"
SHIFT_MANIFEST = REPO / "docs/plan/010-shift-manifest.json"
S1_MANIFEST = REPO / "docs/plan/009-s1-manifest.json"
MARGIN_LOCK = REPO / "docs/plan/010-margin-lock.json"
RECORDS_MANIFEST_KEY = "records/shift_aprime.jsonl"

if not __debug__:
    raise RuntimeError("纪律性断言依赖 assert：禁止以 -O / PYTHONOPTIMIZE 运行本模块")


def sha_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_jsonl(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8").split("\n") if l.strip()]


def _reject(msg: str):
    """纪律性失败（显式 raise，-O 不剥除）。"""
    raise RuntimeError(msg)


def _safe_repr(v) -> str:
    """错误消息用 repr（R3 codex P3）：10**5000 级巨整数 repr 本身抛 ValueError
    （int→str 4300 位限制），截断到 64 字符防消息构造二次失败。"""
    try:
        r = repr(v)
    except ValueError:
        return f"<{type(v).__name__}（超出 int→str 位数限制）>"
    return r if len(r) <= 64 else r[:61] + "…"


def _is_sha256(s) -> bool:
    return isinstance(s, str) and re.fullmatch(r"[0-9a-f]{64}", s) is not None


def load_records(path: Path) -> list[dict]:
    rows = load_jsonl(path)
    if not rows:
        _reject(f"{path} 为空")
    for r in rows:
        if r.get("split") != SPLIT:
            _reject(
                f"margin 只接受 A′ 集：行 {r.get('id')} split={r.get('split')!r} ≠ "
                f"{SPLIT!r}（两步锁定：margin 不得由 T1/T2 读数参与）")
        if not r.get("group_id"):
            _reject(f"行 {r['id']} 缺 group_id")
    ids = [r["id"] for r in rows]
    if len(ids) != len(set(ids)):
        _reject("records 内 id 重复")
    return rows


def load_arm_scores(path: Path, arm: str, raw_map: dict[str, dict],
                    records_sha: str, expect_arm: dict) -> np.ndarray:
    """逐条校验后返回该臂逐题 NLL（与 raw_map 同 id 序）。

    expect_arm：009-s1-manifest 冻结的该臂身份（model_kind 隐含于 arm）。
    """
    rows = load_jsonl(path)
    if not rows:
        _reject(f"{path} 为空")
    tag = f"{arm}-{AXIS}"
    model_kind = "base" if arm == "base-c0" else "adapter"
    for r in rows:
        if r.get("arm") != arm or r.get("tag") != tag or r.get("split") != SPLIT:
            _reject(f"{path} 行 {r.get('id')} 身份不符：arm={r.get('arm')!r} "
                    f"tag={r.get('tag')!r} split={r.get('split')!r}"
                    f"（期望 {arm!r}/{tag!r}/{SPLIT!r}）")
        if r.get("data_sha256") != records_sha:
            _reject(f"{path} 行 {r['id']} data_sha256 {r.get('data_sha256','')[:16]}… "
                    f"≠ 冻结 A′ {records_sha[:16]}…（评分不是本冻结集的产物）")
        if r.get("model_kind") != model_kind or r.get("art") != expect_arm["art"]:
            _reject(f"{path} 行 {r['id']} model_kind/art 与 009-s1-manifest 冻结身份不符")
        if r.get("adapter_sha256") != expect_arm["adapter_sha256"] or \
                r.get("adapter_config_sha256") != expect_arm["adapter_config_sha256"]:
            _reject(f"{path} 行 {r['id']} adapter SHA 与 009-s1-manifest 冻结身份不符"
                    f"（防错臂/换 adapter 评分混入）")
        raw = raw_map.get(r["id"])
        if raw is None:
            _reject(f"评分行 {r['id']} 不在 A′ records 中")
        validate_score_record(r, raw)
    got = sorted(r["id"] for r in rows)
    want = sorted(raw_map)
    if got != want:
        _reject(f"{arm} 评分 id 集与 records 不等：缺 {sorted(set(want)-set(got))[:3]} "
                f"多 {sorted(set(got)-set(want))[:3]}")
    by_id = {r["id"]: r for r in rows}
    nll = np.array([-math_log(by_id[i]["p_gold"]) for i in raw_map], dtype=np.float64)
    return nll


def math_log(p: float) -> float:
    if not (0.0 < p <= 1.0 + 1e-12):
        _reject(f"p_gold 越界或下溢（{p!r}）——数值异常，fail-closed")
    return math.log(min(p, 1.0))


def compute_margins(base_nll: np.ndarray, arm_nll: np.ndarray,
                    groups: list[str]) -> dict:
    """预注册 margin_rule：margin = max(0.02, P97.5(boot(ΔNLL)))。"""
    boot = M.cluster_bootstrap_paired_diff(
        arm_nll, base_nll, groups, n_boot=N_BOOT, seed=BOOT_SEED)
    p975 = boot["ci95"][1]
    if not np.isfinite(p975):
        _reject("P97.5 非有限值——bootstrap 输出异常")
    return {"point": boot["point"], "ci95": boot["ci95"], "p975": p975,
            "margin": max(MARGIN_FLOOR, p975),
            "margin_source": "p975" if p975 >= MARGIN_FLOOR else "floor_0.02",
            "n_groups": boot["n_groups"], "n_boot": N_BOOT, "seed": BOOT_SEED}


def _verify_run_consistency(per_arm_rows: dict[str, list[dict]]) -> dict:
    """六份评分的 code_commit / source_sha256 / model / revision 必须一致（防混批）。"""
    ref = None
    for arm, rows in per_arm_rows.items():
        r0 = rows[0]
        cur = {"code_commit": r0.get("code_commit"),
               "source_sha256": r0.get("source_sha256"),
               "model": r0.get("model"), "revision": r0.get("revision")}
        for r in rows[1:]:
            for k, v in cur.items():
                if r.get(k) != v:
                    _reject(f"{arm} 评分内部 {k} 不一致（行 {r['id']}）——混批")
        if ref is None:
            ref = cur
        else:
            for k, v in cur.items():
                if ref[k] != v:
                    _reject(f"{arm} 与 base-c0 的 {k} 不一致——六臂非同批评分")
    return ref


def verify_lock(lock: dict, prereg_sha: str, aprime_records_sha: str,
                current_manifests: dict[str, str] | None = None,
                aprime_rows: int | None = None) -> None:
    """校验锁件内容（trigger 两步锁定闸与测试共用）。

    R1 P1-2（存在性≠锁定）＋ R2 P1-1（手写占位锁）＋ R3/R4 收紧（两谱系）：
    - 完整生成 schema：scores 六臂 64hex SHA＋rows==records rows、
      run_consistency 四必需键（类型闸）、authority_manifests 三键、
      metric/bootstrap、margin==max(0.02,p975) 自洽＋sanity 上界；
    - current_manifests 非 None 时逐键比对当前权威 manifest SHA 与锁内登记值
      （锁后替换 009-s1-manifest/010-shift-manifest 在闸处暴露）；
    - aprime_rows 非 None 时锁内 records.rows 须等于 manifest 冻结行数
      （R4 deepseek P3-2：rows 不再只有锁内自洽这一占位面）。
    威胁模型（钉死，不再加固）：本闸防意外与占位（忘改/批量误跑/图省事手写），
    不防蓄意配套伪造——纯本地 SHA 锚不是签名，同改锁＋锚必可绕；margin 数值的
    最终锚＝#196 评论登记锁件 SHA＋git 提交历史（锁与锚同 commit）。
    吃已解析的 lock dict；任一不符即 _reject（显式异常，-O 不剥除）。
    """
    if not isinstance(lock, dict):
        _reject("锁件不是 JSON 对象")
    if lock.get("schema") != "rejev-shift-margin-lock/1":
        _reject(f"锁件 schema 不符：{_safe_repr(lock.get('schema'))}")
    prereg = lock.get("preregistration")
    if not isinstance(prereg, dict) or prereg.get("sha256") != prereg_sha:
        _reject("锁件登记的 preregistration SHA 与当前 010-preregistration.json 不符")
    arms = lock.get("arms")
    if not isinstance(arms, dict) or sorted(arms) != sorted(TUNED_ARMS):
        _reject(f"锁件 arms 必须恰为 {sorted(TUNED_ARMS)}（五微调臂；base 无 margin）")
    for arm, a in arms.items():
        if not isinstance(a, dict):
            _reject(f"锁件 arms[{arm}] 不是对象")
        m, p = a.get("margin"), a.get("p975")
        for name, v in (("margin", m), ("p975", p)):
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                _reject(f"锁件 arms[{arm}].{name} 非数值：{_safe_repr(v)}")
            try:
                fv = float(v)
            except (TypeError, ValueError, OverflowError):
                _reject(f"锁件 arms[{arm}].{name} 不可转 float：{_safe_repr(v)}")
            if not math.isfinite(fv):
                _reject(f"锁件 arms[{arm}].{name} 非有限值：{_safe_repr(v)}")
            if fv > MARGIN_CEIL:
                _reject(f"锁件 arms[{arm}].{name}={_safe_repr(v)} > sanity 上界"
                        f" {MARGIN_CEIL}——评分灾难或手写占位值，fail-closed")
        if m < MARGIN_FLOOR:
            _reject(f"锁件 arms[{arm}].margin < {MARGIN_FLOOR}：{_safe_repr(m)}")
        # 内部自洽：margin 必须等于按预注册规则从 p975 推出的值
        expect_margin = max(MARGIN_FLOOR, float(p))
        if abs(float(m) - expect_margin) > 1e-12:
            _reject(f"锁件 arms[{arm}].margin={_safe_repr(m)} ≠ max({MARGIN_FLOOR}, "
                    f"p975={_safe_repr(p)})——占位/篡改值")
        src = a.get("margin_source")
        want_src = "p975" if float(p) >= MARGIN_FLOOR else "floor_0.02"
        if src != want_src:
            _reject(f"锁件 arms[{arm}].margin_source={_safe_repr(src)} 与分支不符"
                    f"（应 {want_src!r}）")
    inputs = lock.get("inputs")
    if not isinstance(inputs, dict):
        _reject("锁件 inputs 不是对象")
    rec = inputs.get("records")
    if not isinstance(rec, dict) or rec.get("sha256") != aprime_records_sha:
        _reject("锁件 inputs.records.sha256 与 010-shift-manifest 冻结 A′ 不符")
    rec_rows = rec.get("rows")
    if isinstance(rec_rows, bool) or not isinstance(rec_rows, int) or rec_rows <= 0:
        _reject(f"锁件 inputs.records.rows 非法（正整数）：{_safe_repr(rec_rows)}")
    if aprime_rows is not None and rec_rows != aprime_rows:
        _reject(f"锁件 inputs.records.rows={_safe_repr(rec_rows)} ≠ 010-shift-"
                f"manifest 冻结行数 {aprime_rows}——rows 须锚定权威 manifest")
    scores = inputs.get("scores")
    if not isinstance(scores, dict) or sorted(scores) != sorted(ARMS):
        _reject(f"锁件 inputs.scores 必须恰含六臂 {sorted(ARMS)}")
    for arm, s in scores.items():
        if not isinstance(s, dict) or not _is_sha256(s.get("sha256")) \
                or isinstance(s.get("rows"), bool) or not isinstance(s.get("rows"), int):
            _reject(f"锁件 inputs.scores[{arm}] 缺合法 sha256(64hex)/rows"
                    f"（R3 codex P1 反例：空串/负数不再放行）")
        if s["rows"] != rec_rows:
            _reject(f"锁件 inputs.scores[{arm}].rows={_safe_repr(s['rows'])} ≠ "
                    f"records rows {_safe_repr(rec_rows)}（六臂评分须为同一全集）")
    # R4 deepseek P3-2：四键类型闸——[] / 0 / False 这类占位不再放行
    rc = inputs.get("run_consistency")
    if not isinstance(rc, dict):
        _reject("锁件 inputs.run_consistency 缺失（六臂同批评分一致性未登记）")
    for k in ("code_commit", "source_sha256", "model", "revision"):
        v = rc.get(k)
        if k == "source_sha256":
            ok = isinstance(v, dict) and v and all(
                _is_sha256(x) for x in v.values())
        elif k == "code_commit":
            ok = isinstance(v, str) and re.fullmatch(r"[0-9a-f]{7,40}", v) is not None
        else:
            ok = isinstance(v, str) and v.strip() != ""
        if not ok:
            _reject(f"锁件 inputs.run_consistency.{k} 非法"
                    f"（{'非空 str' if k in ('model', 'revision') else k}）："
                    f"{_safe_repr(v)}——同批评分登记不完整")
    auth = inputs.get("authority_manifests")
    if not isinstance(auth, dict) or sorted(auth) != sorted(AUTHORITY_KEYS):
        _reject(f"锁件 inputs.authority_manifests 必须恰含 {sorted(AUTHORITY_KEYS)}")
    for k in AUTHORITY_KEYS:
        if not isinstance(auth[k], dict) or not _is_sha256(auth[k].get("sha256")):
            _reject(f"锁件 authority_manifests[{k}].sha256 非法（须 64 位 hex）")
    if current_manifests is not None:
        for k, want in current_manifests.items():
            if auth[k]["sha256"] != want:
                _reject(f"当前 {k} SHA {want[:16]}… ≠ 锁件登记 "
                        f"{auth[k]['sha256'][:16]}…——锁后权威 manifest 被替换，"
                        "身份链断裂，拒绝放行")
    metric = lock.get("metric")
    boot = metric.get("bootstrap") if isinstance(metric, dict) else None
    if not isinstance(boot, dict) or boot.get("n_resamples") != N_BOOT \
            or boot.get("seed") != BOOT_SEED:
        _reject(f"锁件 metric.bootstrap 必须是 n_resamples={N_BOOT}/seed={BOOT_SEED}"
                "（预注册口径）")


def write_lock_anchor(out_path: Path, lock_sha: str) -> Path:
    """锁件 SHA 登记锚（R2 P1-1）：trigger 闸比对当前锁文件 SHA == 登记值。

    登记件 write-once（"x" 排他创建）：已存在/竞争即拒（supersede 与锁件
    同流程）。清理纪律（R5 codex P2-2）：open 成功返回后才证明锚由本进程
    创建——打开后写失败（ENOSPC 等）自删除半锚；打开本身失败（EMFILE 等，
    未创建任何文件）直接上抛，既有锚不是本进程产物，不得删除。"""
    anchor = out_path.parent / (out_path.name + ".sha256")
    try:
        fh = open(anchor, "x", encoding="utf-8")
    except FileExistsError:
        _reject(f"{anchor} 已存在：登记锚 write-once（与锁件 supersede 同流程处理）")
    except OSError:
        raise  # 打开失败＝未创建：既有锚非本进程产物，不得删除
    try:
        with fh:
            fh.write(f"{lock_sha}  {out_path.name}\n")
    except OSError:
        anchor.unlink(missing_ok=True)  # 打开成功后写失败：半锚是本进程的
        raise
    return anchor


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scores-dir", required=True,
                    help="含六份 {arm}-aprime.jsonl 的目录（volume get 取回后）")
    ap.add_argument("--records", required=True, help="A′ 原始 jsonl（冻结件）")
    ap.add_argument("--out", required=True,
                    help="锁定件输出路径（固定 docs/plan/010-margin-lock.json）")
    ap.add_argument("--prereg", default=str(PREREG),
                    help="预注册件路径（默认固定路径；测试覆盖用）")
    ap.add_argument("--shift-manifest", default=str(SHIFT_MANIFEST),
                    help="010-shift-manifest 路径（默认固定路径；测试覆盖用）")
    ap.add_argument("--s1-manifest", default=str(S1_MANIFEST),
                    help="009-s1-manifest 路径（默认固定路径；测试覆盖用）")
    args = ap.parse_args()

    scores_dir = Path(args.scores_dir)
    records_path = Path(args.records)
    out_path = Path(args.out)
    prereg_path = Path(args.prereg)
    shift_manifest_path = Path(args.shift_manifest)
    s1_manifest_path = Path(args.s1_manifest)
    # R2 P0/P1-1（两谱系交汇）：权威 manifest 不可替换——与 --out 同款路径约束。
    # 端到端测试 mock 模块常量（PREREG/SHIFT_MANIFEST/S1_MANIFEST/MARGIN_LOCK）。
    for flag, got, frozen in (("--out", out_path, MARGIN_LOCK),
                              ("--prereg", prereg_path, PREREG),
                              ("--shift-manifest", shift_manifest_path, SHIFT_MANIFEST),
                              ("--s1-manifest", s1_manifest_path, S1_MANIFEST)):
        if got.resolve() != frozen.resolve():
            _reject(f"{flag} 必须是 {frozen}（冻结身份链权威源不可替换；"
                    f"测试请 mock 模块常量）；收到 {got}")

    # 冻结身份链：预注册 ↔ 010-shift-manifest ↔ 本地 records
    # （锁件 write-once 不做 exists 预检——R5 codex P2-1/deepseek P3-1：
    #   exists→open 间隙即竞态窗口；open("x") 是唯一「已存在」判定，
    #   见下方落盘段。）
    prereg_sha = sha_file(prereg_path)
    shift = json.loads(shift_manifest_path.read_text(encoding="utf-8"))
    entry = shift["files"][RECORDS_MANIFEST_KEY]
    prereg_linked = (shift.get("generator", {}).get("inputs", {})
                     .get("preregistration", {}).get("sha256"))
    if prereg_linked != prereg_sha:
        _reject(f"010-shift-manifest 登记的 preregistration SHA {str(prereg_linked)[:16]}… "
                f"与当前 010-preregistration.json {prereg_sha[:16]}… 不符——链断")
    s1 = json.loads(s1_manifest_path.read_text(encoding="utf-8"))
    expect = expected_adapters(s1)

    records = load_records(records_path)
    records_sha = sha_file(records_path)
    if records_sha != entry["sha256"]:
        _reject(f"records SHA {records_sha[:16]}… ≠ 010-shift-manifest 冻结 "
                f"{entry['sha256'][:16]}…（不是本冻结 A′）")
    if len(records) != entry["rows"]:
        _reject(f"records 行数 {len(records)} ≠ 冻结 {entry['rows']}")
    raw_map = {r["id"]: r for r in records}
    groups = [r["group_id"] for r in records]

    nll: dict[str, np.ndarray] = {}
    score_sha: dict[str, dict] = {}
    per_arm_rows: dict[str, list[dict]] = {}
    for arm in ARMS:
        p = scores_dir / f"{arm}-{AXIS}.jsonl"
        if not p.is_file():
            _reject(f"缺 {p}")
        per_arm_rows[arm] = load_jsonl(p)
        nll[arm] = load_arm_scores(p, arm, raw_map, records_sha, expect[arm])
        score_sha[arm] = {"path": str(p), "sha256": sha_file(p),
                          "rows": len(per_arm_rows[arm])}
    run_ref = _verify_run_consistency(per_arm_rows)

    result = {
        "schema": "rejev-shift-margin-lock/1",
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "task": "#196 T4 Phase 2.1b（门槛数值锁定）",
        "preregistration": {"path": str(prereg_path), "sha256": prereg_sha},
        "metric": {
            "name": "margin_a（非劣效界，nats/题）",
            "rule": "margin_a = max(0.02, P97.5(boot(ΔNLL_a on A′)))",
            "definition": "ΔNLL_a = mean_i[NLL(L_a,x_i) − NLL(L_raw,x_i)]，逐题配对",
            "nll_temperature": "raw logits（T=1，不施温度；预注册主读数口径）",
            "bootstrap": {"type": "family-clustered（group_id 整组重采样）",
                          "n_resamples": N_BOOT, "seed": BOOT_SEED,
                          "paired": "同题配对差值在每次重采样内重算",
                          "percentile_method": "linear（np.percentile 默认）"},
        },
        "inputs": {
            "records": {"path": str(records_path), "sha256": records_sha,
                        "rows": len(records),
                        "manifest": f"010-shift-manifest.files[{RECORDS_MANIFEST_KEY}]"},
            "scores": score_sha,
            "run_consistency": run_ref,
            "arm_identity": ("009-s1-manifest expected_adapters（逐臂 art/adapter/"
                             "adapter_config SHA 已逐条断言）"),
            "authority_manifests": {
                "010-shift-manifest": {"sha256": sha_file(shift_manifest_path)},
                "009-s1-manifest": {"sha256": sha_file(s1_manifest_path)},
                "010-preregistration": {"sha256": prereg_sha},
            },
        },
        "arms": {},
        "note": ("两步锁定 step 2：本件数值＝t1/t2 评分的放行前提（trigger 闸）；"
                 "A′ 改善闸结论（P97.5<0 逐臂）按预注册属 Phase 3 判读，此处只登记"
                 "margin 与推导材料，不出 gate 结论。margin/p975 的 sanity 上界 "
                 f"{MARGIN_CEIL} 是代码级 fail-closed 闸（防评分灾难/占位值），"
                 "不是预注册规则（预注册只有 max(0.02, P97.5)）。直连 score() "
                 "spawn（绕过 trigger）产生 T1/T2 读数视为违规操作（R1 评审登记"
                 "边界）。"),
    }
    for arm in TUNED_ARMS:
        m = compute_margins(nll["base-c0"], nll[arm], groups)
        m["nll_mean"] = float(nll[arm].mean())
        result["arms"][arm] = m
    result["base_nll_mean"] = float(nll["base-c0"].mean())

    # 落盘前自校验（R3 deepseek P3-3）：生成侧先过 verify_lock，畸形锁不落盘。
    # current/aprime_rows 恒等于锁内值（同进程同文件），防的是生成 bug，不是伪造。
    verify_lock(result, prereg_sha, records_sha,
                current_manifests={
                    "010-shift-manifest": sha_file(shift_manifest_path),
                    "009-s1-manifest": sha_file(s1_manifest_path),
                    "010-preregistration": prereg_sha},
                aprime_rows=len(records))

    # write-once 落盘＋SHA 登记锚（R2 P1-1：trigger 闸比对当前锁文件 SHA ==
    # 登记值，锁后任何改动在闸处暴露）。
    # 清理纪律（R5 codex P2-1/P2-2、deepseek P3-1）：open("x") 成功取得句柄后
    # 锁才属本进程——此后任一步失败（写/SHA/锚）即清理；open 本身失败
    # （FileExistsError 竞态、EMFILE 等）＝文件非本进程产物，绝不删除。
    # SIGKILL 落在锁/锚两写之间的窗口无法纯本地消除（交付说明登记，
    # RepoInvariantTest 兜底）。
    try:
        fh = open(out_path, "x", encoding="utf-8")
    except FileExistsError as e:
        raise RuntimeError(
            f"{out_path} 已存在：锁件 write-once（预注册 amendment 禁止解封后"
            "改 margin）。该锁由先前运行创建（并发写者、或上次运行在锁/锚两写"
            "之间中断的残留），本运行不删除不覆盖。supersede 流程＝手工移走旧件"
            "＋#196 评论登记理由，不提供代码捷径。"
        ) from e
    except OSError:
        raise  # 创建未发生（EMFILE/IsADirectoryError 等）：无本进程产物，不清理
    try:
        with fh:
            fh.write(json.dumps(result, ensure_ascii=False, indent=1) + "\n")
        lock_sha = sha_file(out_path)
        anchor = write_lock_anchor(out_path, lock_sha)
    except Exception:
        out_path.unlink(missing_ok=True)  # 锁由本进程创建（open 已成功）
        raise
    print(f"# margin lock → {out_path}")
    print(f"# lock sha256 = {lock_sha}（登记锚 {anchor.name}）")
    print(f"records={len(records)} 组数={result['arms']['hist']['n_groups']} "
          f"n_boot={N_BOOT} seed={BOOT_SEED}")
    print("| arm | ΔNLL point | P97.5 | margin | source |")
    print("|---|---|---|---|---|")
    for arm in TUNED_ARMS:
        a = result["arms"][arm]
        print(f"| {arm} | {a['point']:+.6f} | {a['p975']:+.6f} | "
              f"{a['margin']:.6f} | {a['margin_source']} |")
    print(f"base NLL mean = {result['base_nll_mean']:.6f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
