"""#196 T6 判读（Phase 3，解封）：预注册确认性闸 ＋ 探索性分析。

预注册依据：docs/plan/010-preregistration.json（inferential_procedure 全节，
SHA 与 010-shift-manifest / 010-margin-lock 链上登记一致才放行）。

确认性（预注册 stratification.confirmatory，逐条可对表）：
- A′ 改善闸：P97.5(boot(ΔNLL_a on A′)) < 0，逐微调臂；
  自校验：本脚本的 A′ point/ci95/p975 必须与 010-margin-lock.json 登记值
  逐位一致（同数据同函数同 seed；不一致＝实现或数据错配，fail-closed）。
- T1/T2 非劣效闸：P97.5(boot(ΔNLL_a on 轴)) ≤ margin_a（margin 消费锁件值，
  解封后不改）；三态映射（显式披露，报告可复核）：
    P97.5 ≤ margin → pass；point ≤ margin < P97.5 → cross（信息不足）；
    point > margin → fail（明确超门槛退化）。
- 跨 seed 退化方差（主读数）：4 seed 臂在 T1/T2 的 ΔNLL 点估计 →
  种子间极差与 SD 的 family-clustered bootstrap 区间（同一重采样内重算）。

探索性（stratification.exploratory，全部标「探索性」；只报区间与描述，
不逐格确认性推断）：任务源×选项数分层、置换一致性交互、选择性曲线
（p_max 排序，沿 #194 修正后口径）、温度附读数（S1 冻结 T 值作用于全选项
概率 p^(1/T) 归一化＝softmax(logits/T) 的等价变换；温度本身用 S1 冻结
全精度值，但概率继承评分侧 3 位小数量化 logits——见 FROZEN_TEMPERATURES
注记，不声称「未经量化」）。

口径（与 margin 锁同源）：NLL = −log p_gold（T=1 raw）；ΔNLL_a =
mean_i[NLL(L_a,x_i) − NLL(L_raw,x_i)] 逐题配对；family-clustered
bootstrap 10,000 次 seed 20261101 percentile linear。

纪律：身份闸（36 份评分逐行校验：arm/tag/split/data_sha256 对照各集
manifest 冻结值、臂身份对照 009-s1-manifest、validate_score_record、
36 份 run consistency 一致）；禁 -O。分析产物不是 write-once 锁件，
可重跑覆盖；归档后的改动走评审。

跑法（仓库根）：
    uv run python src/analysis/shift_analysis.py \
        --aprime-dir _tmp/issue-196/aprime-scores \
        --t5-dir _tmp/issue-196/t5 \
        --records-dir data/shift-final-20261102/records \
        --out-json docs/experiments/exp009-shift-generalization/analysis.json \
        --out-md docs/experiments/exp009-shift-generalization/analysis.md
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sys

import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(REPO / "src/train"))
import metrics as M  # noqa: E402
from s1_analysis import expected_adapters, validate_score_record  # noqa: E402
from shift_margin import verify_lock  # noqa: E402

ARMS = ["base-c0", "hist", "seed42", "seed17", "seed29", "seed41"]
TUNED_ARMS = ["hist", "seed42", "seed17", "seed29", "seed41"]
SEED_ARMS = ["seed42", "seed17", "seed29", "seed41"]
AXES = ["aprime", "t1", "t2"]
AXIS_SPLITS = {"aprime": "shift_aprime", "t1": "shift_t1", "t2": "shift_t2"}
AXIS_PERM_SPLITS = {a: f"{s}_perm" for a, s in AXIS_SPLITS.items()}
N_BOOT = 10_000              # 预注册 inferential_procedure.bootstrap.n_resamples
BOOT_SEED = 20261101         # 预注册 inferential_procedure.bootstrap.seed
PREREG = REPO / "docs/plan/010-preregistration.json"
SHIFT_MANIFEST = REPO / "docs/plan/010-shift-manifest.json"
PERM_MANIFEST = REPO / "docs/plan/010-shift-perm-manifest.json"
S1_MANIFEST = REPO / "docs/plan/009-s1-manifest.json"
MARGIN_LOCK = REPO / "docs/plan/010-margin-lock.json"
# S1 calibration2 冻结温度（exp008 analysis.json calibration.{arm}.T.T 全精度值；
# 预注册 metric.nll_temperature：附读数并披露。注意：probs_by_key 虽以完整
# double 存储，但其生成源是评分侧 3 位小数量化的 logits_by_label——温度变换
# 继承该量化（约 1e-7 量级），此处如实披露，不声称「未经量化」。）
FROZEN_TEMPERATURES = {"base-c0": 4.922071948165321, "hist": 1.4805904010180944,
                       "seed42": 1.467343658376213, "seed17": 1.5579461393713345,
                       "seed29": 1.4197782195585753, "seed41": 1.4455286026413752}
SELECTIVE_COVERAGES = (1.0, 0.9, 0.75, 0.5)

if not __debug__:
    raise RuntimeError("纪律性断言依赖 assert：禁止以 -O / PYTHONOPTIMIZE 运行本模块")


def sha_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_jsonl(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8").split("\n") if l.strip()]


def _reject(msg: str):
    """纪律性失败（显式 raise，-O 不剥除）。"""
    raise RuntimeError(msg)


def math_log(p: float) -> float:
    if not (0.0 < p <= 1.0 + 1e-12):
        _reject(f"p_gold 越界或下溢（{p!r}）——数值异常，fail-closed")
    return math.log(min(p, 1.0))


# ---------------------------------------------------------------- 身份链

def load_axis_records(records_dir: Path, axis: str, permuted: bool,
                      shift_manifest: dict, perm_manifest: dict) -> tuple[list[dict], str]:
    """加载一集 records 并对照 manifest 冻结 SHA/行数；返回 (rows, sha256)。"""
    key = f"records/shift_{axis}{'_permuted' if permuted else ''}.jsonl"
    manifest = perm_manifest if permuted else shift_manifest
    entry = manifest.get("files", {}).get(key)
    if not isinstance(entry, dict):
        _reject(f"manifest 缺 files[{key}]")
    path = records_dir / f"shift_{axis}{'_permuted' if permuted else ''}.jsonl"
    rows = load_jsonl(path)
    if not rows:
        _reject(f"{path} 为空")
    # 置换 records 保留原 split 名（shift_aprime）；_perm 后缀只出现在评分行 split/tag
    want_split = AXIS_SPLITS[axis]
    for r in rows:
        if r.get("split") != want_split:
            _reject(f"{path} 行 {r.get('id')} split={r.get('split')!r} ≠ {want_split!r}")
        if not r.get("group_id"):
            _reject(f"行 {r['id']} 缺 group_id")
    ids = [r["id"] for r in rows]
    if len(ids) != len(set(ids)):
        _reject(f"{path} 内 id 重复")
    sha = sha_file(path)
    if sha != entry["sha256"]:
        _reject(f"{path} SHA {sha[:16]}… ≠ manifest 冻结 {entry['sha256'][:16]}…")
    if len(rows) != entry["rows"]:
        _reject(f"{path} 行数 {len(rows)} ≠ manifest 冻结 {entry['rows']}")
    return rows, sha


def load_scores(path: Path, arm: str, axis: str, permuted: bool,
                raw_map: dict[str, dict], records_sha: str,
                expect_arm: dict) -> tuple[list[dict], np.ndarray]:
    """身份闸＋逐题校验，返回 (rows, 逐题 NLL（raw_map 同 id 序）)。"""
    rows = load_jsonl(path)
    if not rows:
        _reject(f"{path} 为空")
    suffix = "-perm" if permuted else ""
    tag = f"{arm}-{axis}{suffix}"
    want_split = AXIS_PERM_SPLITS[axis] if permuted else AXIS_SPLITS[axis]
    model_kind = "base" if arm == "base-c0" else "adapter"
    for r in rows:
        if r.get("arm") != arm or r.get("tag") != tag or r.get("split") != want_split:
            _reject(f"{path} 行 {r.get('id')} 身份不符：arm={r.get('arm')!r} "
                    f"tag={r.get('tag')!r} split={r.get('split')!r}"
                    f"（期望 {arm!r}/{tag!r}/{want_split!r}）")
        if r.get("data_sha256") != records_sha:
            _reject(f"{path} 行 {r['id']} data_sha256 {str(r.get('data_sha256',''))[:16]}… "
                    f"≠ 本集冻结 {records_sha[:16]}…（评分不是本冻结集的产物）")
        if r.get("model_kind") != model_kind or r.get("art") != expect_arm["art"]:
            _reject(f"{path} 行 {r['id']} model_kind/art 与 009-s1-manifest 冻结身份不符")
        if r.get("adapter_sha256") != expect_arm["adapter_sha256"] or \
                r.get("adapter_config_sha256") != expect_arm["adapter_config_sha256"]:
            _reject(f"{path} 行 {r['id']} adapter SHA 与 009-s1-manifest 冻结身份不符")
        raw = raw_map.get(r["id"])
        if raw is None:
            _reject(f"评分行 {r['id']} 不在本集 records 中")
        validate_score_record(r, raw)
    got = sorted(r["id"] for r in rows)
    want = sorted(raw_map)
    if got != want:
        _reject(f"{arm}/{tag} 评分 id 集与 records 不等：缺 "
                f"{sorted(set(want)-set(got))[:3]} 多 {sorted(set(got)-set(want))[:3]}")
    by_id = {r["id"]: r for r in rows}
    nll = np.array([-math_log(by_id[i]["p_gold"]) for i in raw_map], dtype=np.float64)
    return rows, nll


def verify_run_consistency(per_file_rows: dict[str, list[dict]],
                           lock_ref: dict | None = None,
                           aprime_files: tuple[str, ...] = ()) -> dict:
    """36 份评分的一致性（防混批）：
    - source_sha256（评分三文件）/ model / revision 必须全 36 份一致——
      T4（A′，commit 1201a18…）与 T5（t1/t2＋置换，commit 5ae1021…）是
      两个已登记批次（board/锁件），评分核心代码零改动，故 code_commit
      允许批次间不同、批次内必须一致，批次集合登记进输出；
    - 其余键（source_sha256/model/revision）全局不一致即拒；
    - lock_ref 给出锁件 inputs.run_consistency 时（R1 deepseek P2-3）：
      source_sha256/model/revision 须与锁件登记值逐键相等（评分代码与
      margin 推导同源），且 A′ 批 code_commit 须等于锁件登记 commit。"""
    ref = None
    commits: dict[str, str] = {}
    for name, rows in per_file_rows.items():
        r0 = rows[0]
        cur = {"source_sha256": r0.get("source_sha256"),
               "model": r0.get("model"), "revision": r0.get("revision")}
        commit = r0.get("code_commit")
        for r in rows[1:]:
            for k, v in cur.items():
                if r.get(k) != v:
                    _reject(f"{name} 评分内部 {k} 不一致（行 {r['id']}）——混批")
            if r.get("code_commit") != commit:
                _reject(f"{name} 评分内部 code_commit 不一致（行 {r['id']}）——混批")
        commits[name] = commit
        if ref is None:
            ref = cur
        else:
            for k, v in cur.items():
                if ref[k] != v:
                    _reject(f"{name} 与首份评分的 {k} 不一致——36 份非同评分代码")
    batch_commits = sorted(set(commits.values()))
    if len(batch_commits) > 2:
        _reject(f"code_commit 批次 {batch_commits} 超过 2 个——超出已登记的 "
                f"T4/T5 两批口径，人工核实")
    if lock_ref is not None:
        for k in ("source_sha256", "model", "revision"):
            if ref.get(k) != lock_ref.get(k):
                _reject(f"36 份评分的 {k} 与 010-margin-lock 登记值不符——"
                        "评分代码与 margin 推导不同源")
        for n in aprime_files:
            if commits.get(n) is not None and commits[n] != lock_ref.get("code_commit"):
                _reject(f"A′ 批 {n} 的 code_commit 与锁件登记 commit "
                        f"{str(lock_ref.get('code_commit'))[:16]}… 不符——"
                        "A′ 评分不是 margin 推导所用批次")
    return {**ref, "code_commits": batch_commits,
            "code_commit_note": ("T4 A′批与 T5 t1/t2＋置换批两个已登记 commit；"
                                 "评分核心三文件 source_sha256 全 36 份一致且"
                                 "与 margin 锁登记值相等")}


# ---------------------------------------------------------------- 确认性

def noninferiority_state(point: float, p975: float, margin: float) -> str:
    """预注册 gate_T1_T2_per_arm 三态映射（triage 显式披露）：
    P97.5 ≤ margin → pass；point ≤ margin < P97.5 → cross（信息不足）；
    point > margin → fail（明确超门槛退化）。"""
    if p975 <= margin:
        return "pass"
    if point > margin:
        return "fail"
    return "cross"


def cross_seed_degradation(nll_by_arm: dict[str, np.ndarray], base_nll: np.ndarray,
                           groups: list[str]) -> dict:
    """预注册 cross_seed_degradation：4 seed 臂 ΔNLL 点估计 → 种子间极差/SD
    的 family-clustered bootstrap 区间（同一重采样内重算，seed 20261101）。"""
    arms = list(SEED_ARMS)
    diffs = {a: np.asarray(nll_by_arm[a], dtype=np.float64) - base_nll for a in arms}
    uniq, buckets = M._group_index(groups)
    sums = {a: np.array([d[b].sum() for b in buckets], dtype=np.float64) for a, d in diffs.items()}
    counts = np.array([len(b) for b in buckets], dtype=np.float64)
    rng = np.random.default_rng(BOOT_SEED)
    ranges = np.empty(N_BOOT, dtype=np.float64)
    sds = np.empty(N_BOOT, dtype=np.float64)
    for i in range(N_BOOT):
        pick = rng.integers(0, len(uniq), size=len(uniq))
        means = np.array([sums[a][pick].sum() / counts[pick].sum() for a in arms])
        ranges[i] = means.max() - means.min()
        sds[i] = means.std(ddof=1)
    per_arm = {a: float(diffs[a].mean()) for a in arms}
    obs = np.array([per_arm[a] for a in arms])
    return {
        "per_arm_point": per_arm,
        "range": {"point": float(obs.max() - obs.min()),
                  "ci95": [float(np.percentile(ranges, 2.5)),
                           float(np.percentile(ranges, 97.5))]},
        "sd": {"point": float(obs.std(ddof=1)),
               "ci95": [float(np.percentile(sds, 2.5)),
                        float(np.percentile(sds, 97.5))]},
        "n_groups": len(uniq), "n_boot": N_BOOT, "seed": BOOT_SEED,
    }


# ---------------------------------------------------------------- 探索性

def stratified_deltas(nll_by_arm: dict[str, np.ndarray], base_nll: np.ndarray,
                      rows: list[dict], key_fn) -> dict:
    """任务源/选项数分层 ΔNLL（探索性：区间与描述，不逐格确认性推断）。"""
    values = {k: [] for k in {key_fn(r) for r in rows}}
    groups_by = {k: [] for k in values}
    for i, r in enumerate(rows):
        k = key_fn(r)
        values[k].append(i)
        groups_by[k].append(r["group_id"])
    out = {}
    for k in sorted(values, key=str):
        idx = np.asarray(values[k], dtype=np.int64)
        g = [groups_by[k][j] for j in range(len(idx))]
        uniq_groups = len(set(g))
        per_arm = {}
        for arm in TUNED_ARMS:
            diff = nll_by_arm[arm][idx] - base_nll[idx]
            boot = M.cluster_bootstrap_mean(diff, g, n_boot=N_BOOT, seed=BOOT_SEED)
            boot["point"] = float(diff.mean())
            per_arm[arm] = boot
        out[str(k)] = {"n_items": int(len(idx)), "n_groups": uniq_groups,
                       "delta_nll_by_arm": per_arm}
    return out


def permutation_agreement(orig_rows: list[dict], perm_rows: list[dict]) -> dict:
    """置换一致性（探索性交互）：同 id 配对 pred_key 一致率（语义 key，
    沿 S1 protocols.permutation 口径；family-clustered 95% CI）。
    groups 从 orig_rows 自身 group_id 取（R1 codex P2/deepseek P3-1：与
    agree 数组同源同行序，评分文件行序重排不再错位聚类）。"""
    perm_by_id = {r["id"]: r for r in perm_rows}
    agree = np.array([
        1.0 if r["pred_key"] == perm_by_id[r["id"]]["pred_key"] else 0.0
        for r in orig_rows], dtype=np.float64)
    groups = [r["group_id"] for r in orig_rows]
    boot = M.cluster_bootstrap_mean(agree, groups, n_boot=N_BOOT, seed=BOOT_SEED)
    flips = int((agree == 0).sum())
    boot["label"] = M.permutation_label(len(agree), flips, boot["ci95"][0])
    boot["n_items"] = int(len(agree))
    boot["n_agree"] = int(agree.sum())
    return boot


def selective_curve_rows(rows: list[dict]) -> dict:
    """选择性预测（探索性，p_max 排序沿 #194 修正后口径；只报告不选阈值）。"""
    pmax = np.array([max(r["probs_by_key"].values()) for r in rows], dtype=np.float64)
    correct = np.array([1.0 if r["correct_key"] else 0.0 for r in rows], dtype=np.float64)
    order = np.argsort(-pmax, kind="stable")
    out = {}
    for cov in SELECTIVE_COVERAGES:
        k = max(1, int(round(cov * len(rows))))
        sel = order[:k]
        out[f"{cov:.2f}"] = {"coverage": cov, "n": int(k),
                             "accuracy": float(correct[sel].mean())}
    return out


def temperature_delta(nll_rows_by_arm: dict[str, list[dict]]) -> dict:
    """温度附读数（探索性）：每臂冻结 T（S1 calibration2 全精度拟合值）作用于
    全选项概率（p^(1/T) 归一化＝softmax(logits/T) 等价变换，log 空间实现防
    极端 T 全下溢；p=0 选项权重恒 0）；按 id 配对对齐后
    ΔNLL^T = mean[NLL_{T_a}(L_a) − NLL_{T_base}(L_raw)]（R1 codex P2/deepseek
    P3-1：评分行序与 records 序解耦，重排不再改变读数）。概率继承评分侧
    logits 的 3 位量化（~1e-7），如实披露、不声称未经量化。"""
    def row_nll_T(rows: list[dict], T: float) -> np.ndarray:
        vals = []
        for r in rows:
            p = np.array(list(r["probs_by_key"].values()), dtype=np.float64)
            w = np.exp(np.log(np.clip(p, 0.0, 1.0)) / T)  # p=0 → 0，log 空间稳定
            z = w / w.sum()
            key_order = list(r["probs_by_key"].keys())
            gold_j = key_order.index(r["gold_key"])
            pg = float(z[gold_j])
            if not (0.0 < pg <= 1.0):
                _reject(f"{r['id']} 温度变换后 p_gold 越界（{pg!r}, T={T}）")
            vals.append(-math.log(pg))
        return np.array(vals, dtype=np.float64)

    by_id = {arm: {r["id"]: r for r in rows}
             for arm, rows in nll_rows_by_arm.items()}
    base_ids = [r["id"] for r in nll_rows_by_arm["base-c0"]]
    for arm, m in by_id.items():
        if set(m) != set(by_id["base-c0"]):
            _reject(f"温度附读数 {arm} 评分 id 集与 base 不等——无法按 id 配对")
    T_base = FROZEN_TEMPERATURES["base-c0"]
    base_nll_T = row_nll_T([by_id["base-c0"][i] for i in base_ids], T_base)
    groups = [r["group_id"] for r in nll_rows_by_arm["base-c0"]]
    out = {}
    for arm in TUNED_ARMS:
        arm_rows = [by_id[arm][i] for i in base_ids]  # base id 序对齐
        arm_nll_T = row_nll_T(arm_rows, FROZEN_TEMPERATURES[arm])
        diff = arm_nll_T - base_nll_T
        boot = M.cluster_bootstrap_mean(diff, groups,
                                        n_boot=N_BOOT, seed=BOOT_SEED)
        boot["point"] = float(diff.mean())
        out[arm] = {"T": FROZEN_TEMPERATURES[arm], "T_base": T_base, **boot}
    return out


# ---------------------------------------------------------------- 报告

def fmt_ci(ci: list[float]) -> str:
    return f"[{ci[0]:+.4f}, {ci[1]:+.4f}]"


def render_md(result: dict) -> str:
    lines: list[str] = []
    a = lines.append
    a("# #196 T6 判读分析（自动生成；确认性读数严格按 010-preregistration.json）")
    a("")
    a(f"- 生成：{result['created']}；判读锁 SHA `{result['preregistration']['sha256'][:8]}…`；"
      f"margin 锁 SHA `{result['margin_lock']['sha256'][:8]}…`（A′ 复现断言已过）。")
    a("- NLL = −log p_gold（T=1 raw）；ΔNLL = mean[NLL(L_a) − NLL(L_raw)] 逐题配对；"
      "family-clustered bootstrap 10,000 次 seed 20261101。")
    a("- 非劣效三态：P97.5 ≤ margin → pass；point ≤ margin < P97.5 → cross（信息不足）；"
      "point > margin → fail。margin 全部为预注册下限 0.02（margin lock floor_0.02）。"
      "预注册 on_fail：A′ 改善闸未过的臂，其 T1/T2 判定降级标注「（降级：探索性）」。")
    a("")
    a("## 确认性 · A′ 改善闸（P97.5 < 0 逐臂）")
    a("")
    a("| arm | ΔNLL point | 95% CI | P97.5 | 闸 |")
    a("|---|---:|---|---:|---|")
    for arm in TUNED_ARMS:
        g = result["confirmatory"]["aprime_gate"][arm]
        a(f"| {arm} | {g['point']:+.4f} | {fmt_ci(g['ci95'])} | {g['p975']:+.4f} | "
          f"{'pass' if g['pass'] else 'FAIL'} |")
    a("")
    a("## 确认性 · T1/T2 非劣效闸（P97.5 ≤ margin_a 逐臂×逐轴）")
    a("")
    for axis in ("t1", "t2"):
        a(f"### 轴 {axis}（{AXIS_SPLITS[axis]}）")
        a("")
        a("| arm | ΔNLL point | 95% CI | P97.5 | margin | 判定 |")
        a("|---|---:|---|---:|---:|---|")
        for arm in TUNED_ARMS:
            g = result["confirmatory"]["t1_t2_gate"][axis][arm]
            downgrade = "" if g["confirmatory"] else "（降级：探索性）"
            a(f"| {arm} | {g['point']:+.4f} | {fmt_ci(g['ci95'])} | {g['p975']:+.4f} | "
              f"{g['margin']:.2f} | {g['state']}{downgrade} |")
        a("")
    a("## 确认性 · 跨 seed 退化方差（主读数；4 seed 臂）")
    a("")
    a("| 轴 | seed42 | seed17 | seed29 | seed41 | 极差 [95% CI] | SD [95% CI] | 族数 |")
    a("|---|---:|---:|---:|---:|---|---|")
    for axis in ("t1", "t2"):
        c = result["confirmatory"]["cross_seed"][axis]
        pa = c["per_arm_point"]
        a(f"| {axis} | {pa['seed42']:+.4f} | {pa['seed17']:+.4f} | {pa['seed29']:+.4f} | "
          f"{pa['seed41']:+.4f} | {c['range']['point']:+.4f} {fmt_ci(c['range']['ci95'])} | "
          f"{c['sd']['point']:.4f} {fmt_ci(c['sd']['ci95'])} | "
          f"（{c['n_groups']} 族） |")
    a("")
    a("（区间宽即判读自由度限制，随结论披露；极差/SD 区间含 4 点估计的抽样不确定性。）")
    a("")
    a("## 描述性 · 每轴 NLL 均值（解读 ΔNLL 深度的基线）")
    a("")
    a("| 轴 | base-c0 | " + " | ".join(TUNED_ARMS) + " |")
    a("|---|---:|" + "---:|" * len(TUNED_ARMS))
    for axis in AXES:
        nm = result["descriptive"]["nll_mean_by_axis"][axis]
        a(f"| {axis} | {nm['base-c0']:.4f} | "
          + " | ".join(f"{nm[arm]:.4f}" for arm in TUNED_ARMS) + " |")
    a("")
    a("- ΔNLL 为绝对 nats：偏移集上 base NLL 基线更高时，同量相对收益对应更深的"
      " ΔNLL；跨轴比较 ΔNLL 深度须对照本表基线，不直接排序。")
    a("")
    a("## 探索性 · 任务源分层（ΔNLL 区间；不逐格确认性推断）")
    a("")
    for axis in AXES:
        s = result["exploratory"]["by_source"][axis]
        a(f"### {axis}")
        a("")
        a("| source | n（题/族） | " + " | ".join(TUNED_ARMS) + " |")
        a("|---|---|" + "---:|" * len(TUNED_ARMS))
        for src, d in s.items():
            cells = []
            for arm in TUNED_ARMS:
                b = d["delta_nll_by_arm"][arm]
                cells.append(f"{b['point']:+.3f} {fmt_ci(b['ci95'])}")
            a(f"| {src} | {d['n_items']}/{d['n_groups']} | " + " | ".join(cells) + " |")
        a("")
    a("## 探索性 · 选项数分层（ΔNLL 点估计；描述）")
    a("")
    for axis in AXES:
        s = result["exploratory"]["by_option_count"][axis]
        a(f"### {axis}")
        a("")
        a("| 选项数 | n（题/族） | " + " | ".join(TUNED_ARMS) + " |")
        a("|---|---|" + "---:|" * len(TUNED_ARMS))
        for k, d in sorted(s.items(), key=lambda kv: int(kv[0])):
            cells = [f"{d['delta_nll_by_arm'][arm]['point']:+.3f}" for arm in TUNED_ARMS]
            a(f"| {k} | {d['n_items']}/{d['n_groups']} | " + " | ".join(cells) + " |")
        a("")
    a("## 探索性 · 置换一致性（同 id 配对 pred_key；偏移 × 顺序敏感交互）")
    a("")
    a("| 轴 | arm | 一致率 | 95% CI | 翻转数 | 标签 |")
    a("|---|---|---:|---|---:|---|")
    for axis in AXES:
        for arm in ARMS:
            p = result["exploratory"]["permutation"][axis][arm]
            ci = p["ci95"]
            a(f"| {axis} | {arm} | {p['point']:.4f} | [{ci[0]:.4f}, {ci[1]:.4f}] | "
              f"{p['n_items'] - p['n_agree']} | {p['label']} |")
    a("")
    a("## 探索性 · 选择性预测（p_max 排序；只报告不选阈值）")
    a("")
    a("| 轴 | arm | " + " | ".join(f"acc@{c:.2f}" for c in SELECTIVE_COVERAGES) + " |")
    a("|---|---|" + "---:|" * len(SELECTIVE_COVERAGES))
    for axis in AXES:
        for arm in ARMS:
            s = result["exploratory"]["selective"][axis][arm]
            cells = [f"{s[f'{c:.2f}']['accuracy']:.4f}" for c in SELECTIVE_COVERAGES]
            a(f"| {axis} | {arm} | " + " | ".join(cells) + " |")
    a("")
    a("## 探索性 · 温度附读数（S1 冻结 T 值；ΔNLL^T 区间）")
    a("")
    a("| 轴 | arm | T_a | ΔNLL^T point | 95% CI |")
    a("|---|---|---:|---:|---|")
    for axis in AXES:
        for arm in TUNED_ARMS:
            t = result["exploratory"]["temperature"][axis][arm]
            a(f"| {axis} | {arm} | {t['T']:.4f} | {t['point']:+.4f} | {fmt_ci(t['ci95'])} |")
    a("")
    a("## 限制")
    a("")
    a("- 「泛化」措辞限定「本次预定义偏移轴（T1 模板谱系 / T2 约束复杂度）内」，"
      "不外推到底座预训练分布的一般泛化。")
    a("- 每轴 36 族，区间宽即判读自由度上限；跨 seed 极差/SD 区间含 4 点估计的"
      "抽样不确定性，非 seed 总体方差的紧置信。")
    a("- 温度值为 S1 calibration2 冻结拟合（test2 域），在偏移集上只作附读数，"
      "不主张重拟合后的校准改善。")
    a("- 选择性曲线只报告；不据偏移集选择阈值。")
    a("")
    return "\n".join(lines)


# ---------------------------------------------------------------- 主流程

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--aprime-dir", required=True,
                    help="T4 A′ 六份 {arm}-aprime.jsonl 所在目录")
    ap.add_argument("--t5-dir", required=True,
                    help="T5 三十份 {arm}-{axis}[-perm].jsonl 所在目录")
    ap.add_argument("--records-dir", required=True,
                    help="六份 records jsonl 所在目录（三集＋三置换）")
    ap.add_argument("--out-json", required=True, help="analysis.json 输出路径")
    ap.add_argument("--out-md", required=True, help="analysis.md 输出路径")
    args = ap.parse_args(argv)

    # —— 权威件加载与链校验
    prereg_path, shift_path = PREREG, SHIFT_MANIFEST
    perm_path, s1_path, lock_path = PERM_MANIFEST, S1_MANIFEST, MARGIN_LOCK
    prereg_sha = sha_file(prereg_path)
    shift_manifest = json.loads(shift_path.read_text(encoding="utf-8"))
    perm_manifest = json.loads(perm_path.read_text(encoding="utf-8"))
    s1_manifest = json.loads(s1_path.read_text(encoding="utf-8"))
    expect = expected_adapters(s1_manifest)

    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock_sha = sha_file(lock_path)
    # 锁件与当前权威 manifest 的链校验（替换任何 manifest 在此暴露）
    verify_lock(lock, prereg_sha,
                shift_manifest["files"]["records/shift_aprime.jsonl"]["sha256"],
                current_manifests={
                    "010-shift-manifest": sha_file(shift_path),
                    "009-s1-manifest": sha_file(s1_path),
                    "010-preregistration": prereg_sha},
                aprime_rows=shift_manifest["files"]["records/shift_aprime.jsonl"]["rows"])
    # 锚：登记 .sha256 与当前锁件一致（锁后改动在此暴露）
    anchor = lock_path.parent / (lock_path.name + ".sha256")
    anchor_sha = anchor.read_text(encoding="utf-8").split()[0]
    if anchor_sha != lock_sha:
        _reject(f"margin 锁登记锚 {anchor} 与当前锁件 SHA 不符——锁被改动，判读拒绝")

    # —— records：三集＋三置换；置换 id 与原集相同（配对前提）
    # 置换 manifest 链锚定（R1 deepseek P2-2，沿 permute_shift.verify_perm_manifest
    # 语义）：authority SHA 锚当前 010-shift-manifest；每轴 source_sha256 锚源集
    # 实测 SHA；置换 SHA ≠ 源 SHA（假置换防）。
    perm_auth = (perm_manifest.get("authority_manifest") or {}).get("sha256")
    if perm_auth != sha_file(shift_path):
        _reject(f"010-shift-perm-manifest authority_manifest.sha256 "
                f"{str(perm_auth)[:16]}… ≠ 当前 010-shift-manifest "
                f"{sha_file(shift_path)[:16]}…——置换链断")
    records_dir = Path(args.records_dir)
    rec: dict[str, list[dict]] = {}
    rec_sha: dict[str, str] = {}
    for axis in AXES:
        rec[axis], rec_sha[axis] = load_axis_records(
            records_dir, axis, permuted=False, shift_manifest=shift_manifest,
            perm_manifest=perm_manifest)
        pm_key = f"records/shift_{axis}_permuted.jsonl"
        pm_entry = perm_manifest["files"][pm_key]
        if pm_entry.get("source_manifest_key") != f"records/shift_{axis}.jsonl" \
                or pm_entry.get("source_sha256") != rec_sha[axis]:
            _reject(f"{pm_key} 的 source_manifest_key/source_sha256 与源集实测"
                    "不符——置换链断")
        rec[f"{axis}_perm"], rec_sha[f"{axis}_perm"] = load_axis_records(
            records_dir, axis, permuted=True, shift_manifest=shift_manifest,
            perm_manifest=perm_manifest)
        if rec_sha[f"{axis}_perm"] == rec_sha[axis]:
            _reject(f"{axis} 置换集 SHA 与源集相同——假置换（未换序）")
        orig_ids = {r["id"] for r in rec[axis]}
        perm_ids = {r["id"] for r in rec[f"{axis}_perm"]}
        if orig_ids != perm_ids:
            _reject(f"{axis} 置换集 id 集与原集不等（置换一致性配对前提破坏）")

    # —— 36 份评分：身份闸＋逐题校验
    score_rows: dict[str, dict[str, list[dict]]] = {}   # axis[+perm] -> arm -> rows
    score_nll: dict[str, dict[str, np.ndarray]] = {}    # 同结构，逐题 NLL
    score_sha: dict[str, dict[str, dict]] = {}
    per_file_rows: dict[str, list[dict]] = {}
    for axis in AXES:
        for permuted in (False, True):
            key = f"{axis}_perm" if permuted else axis
            d = Path(args.aprime_dir if axis == "aprime" and not permuted else args.t5_dir)
            score_rows[key], score_nll[key], score_sha[key] = {}, {}, {}
            raw_map = {r["id"]: r for r in rec[key]}
            records_sha = rec_sha[key]
            for arm in ARMS:
                suffix = "-perm" if permuted else ""
                p = d / f"{arm}-{axis}{suffix}.jsonl"
                if not p.is_file():
                    _reject(f"缺 {p}")
                rows, nll = load_scores(p, arm, axis, permuted, raw_map,
                                        records_sha, expect[arm])
                score_rows[key][arm] = rows
                score_nll[key][arm] = nll
                score_sha[key][arm] = {"path": str(p), "sha256": sha_file(p),
                                       "rows": len(rows)}
                per_file_rows[f"{arm}/{key}"] = rows
    run_ref = verify_run_consistency(
        per_file_rows, lock_ref=lock.get("inputs", {}).get("run_consistency"),
        aprime_files=tuple(f"{arm}/aprime" for arm in ARMS))

    groups = {k: [r["group_id"] for r in rec[k]] for k in rec}
    nll_by_key = score_nll

    # —— 确认性
    aprime_gate: dict[str, dict] = {}
    for arm in TUNED_ARMS:
        boot = M.cluster_bootstrap_paired_diff(
            nll_by_key["aprime"][arm], nll_by_key["aprime"]["base-c0"],
            groups["aprime"], n_boot=N_BOOT, seed=BOOT_SEED)
        # 自校验：与 T4 锁件登记值逐位复现（同数据同函数同 seed）
        locked = lock["arms"][arm]
        for field in ("point",):
            if boot["point"] != locked[field]:
                _reject(f"A′ 复现断言失败：{arm} point {boot['point']!r} ≠ 锁件 "
                        f"{locked[field]!r}——实现或数据错配")
        if boot["ci95"][1] != locked["p975"]:
            _reject(f"A′ 复现断言失败：{arm} p975 {boot['ci95'][1]!r} ≠ 锁件 "
                    f"{locked['p975']!r}")
        aprime_gate[arm] = {"point": boot["point"], "ci95": boot["ci95"],
                            "p975": boot["ci95"][1],
                            "pass": boot["ci95"][1] < 0.0,
                            "n_groups": boot["n_groups"]}
    t1_t2_gate: dict[str, dict[str, dict]] = {}
    for axis in ("t1", "t2"):
        t1_t2_gate[axis] = {}
        for arm in TUNED_ARMS:
            boot = M.cluster_bootstrap_paired_diff(
                nll_by_key[axis][arm], nll_by_key[axis]["base-c0"],
                groups[axis], n_boot=N_BOOT, seed=BOOT_SEED)
            margin = lock["arms"][arm]["margin"]
            t1_t2_gate[axis][arm] = {
                "point": boot["point"], "ci95": boot["ci95"],
                "p975": boot["ci95"][1], "margin": margin,
                "state": noninferiority_state(boot["point"], boot["ci95"][1], margin),
                # 预注册 gate_A_prime_per_arm.on_fail：A′ 无可判读收益的臂，
                # 其 T1/T2 退化判读降级为探索性（R1 deepseek P2-1 补实现）
                "confirmatory": bool(aprime_gate[arm]["pass"]),
                "n_groups": boot["n_groups"]}
    cross_seed = {axis: cross_seed_degradation(
        {a: nll_by_key[axis][a] for a in SEED_ARMS},
        nll_by_key[axis]["base-c0"], groups[axis]) for axis in ("t1", "t2")}

    # —— 探索性
    by_source = {axis: stratified_deltas(
        nll_by_key[axis], nll_by_key[axis]["base-c0"], rec[axis],
        lambda r: r["source"]) for axis in AXES}
    by_option_count = {axis: stratified_deltas(
        nll_by_key[axis], nll_by_key[axis]["base-c0"], rec[axis],
        lambda r: len(r["options"])) for axis in AXES}
    permutation = {axis: {arm: permutation_agreement(
        score_rows[axis][arm], score_rows[f"{axis}_perm"][arm])
        for arm in ARMS} for axis in AXES}
    selective = {axis: {arm: selective_curve_rows(score_rows[axis][arm])
                        for arm in ARMS} for axis in AXES}
    temperature = {axis: temperature_delta(score_rows[axis]) for axis in AXES}
    # 描述性：每轴 base/各臂 NLL 均值（解读 ΔNLL 深度的基线；T2 树更深、
    # base NLL 更高，ΔNLL 绝对值更大不等于相对收益更大）
    nll_means = {axis: {arm: float(nll_by_key[axis][arm].mean()) for arm in ARMS}
                 for axis in AXES}

    result = {
        "schema": "rejev-shift-analysis/1",
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "task": "#196 T6（Phase 3 判读，解封）",
        "preregistration": {"path": str(prereg_path), "sha256": prereg_sha},
        "margin_lock": {"path": str(lock_path), "sha256": lock_sha,
                        "anchor_verified": True,
                        "note": "A′ 五臂 point/p975 与锁件逐位复现断言已通过"},
        "metric": {"name": "ΔNLL（逐题配对，nats/题）",
                   "nll": "−log p_gold（T=1 raw logits softmax；主读数）",
                   "bootstrap": {"type": "family-clustered（group_id 整组重采样）",
                                 "n_resamples": N_BOOT, "seed": BOOT_SEED,
                                 "percentile_method": "linear"}},
        "noninferiority_mapping": (
            "P97.5 ≤ margin → pass；point ≤ margin < P97.5 → cross（信息不足）；"
            "point > margin → fail（明确超门槛退化）——预注册只锁不等式"
            " P97.5 ≤ margin_a，三态映射在报告显式披露"),
        "inputs": {
            "records": {k: {"sha256": rec_sha[k], "rows": len(rec[k]),
                            "n_groups": len(set(groups[k]))} for k in rec},
            "scores": score_sha,
            "run_consistency": run_ref,
            "arm_identity": "009-s1-manifest expected_adapters（逐臂已断言）",
            "authority_manifests": {
                "010-shift-manifest": {"sha256": sha_file(shift_path)},
                "010-shift-perm-manifest": {"sha256": sha_file(perm_path)},
                "009-s1-manifest": {"sha256": sha_file(s1_path)},
                "010-preregistration": {"sha256": prereg_sha}},
        },
        "confirmatory": {"aprime_gate": aprime_gate,
                         "t1_t2_gate": t1_t2_gate,
                         "cross_seed": cross_seed},
        "descriptive": {"nll_mean_by_axis": nll_means},
        "exploratory": {"by_source": by_source,
                        "by_option_count": by_option_count,
                        "permutation": permutation,
                        "selective": selective,
                        "temperature": temperature},
    }

    out_json, out_md = Path(args.out_json), Path(args.out_md)
    # 输出路径护栏（R1 codex P1-G/deepseek P3-4）：输出不得命中任何输入
    # 权威件——否则一次误传 --out-json 即可在全部校验通过后覆写锁件/预注册/
    # manifest/records/评分（沿 shift_margin 冻结路径约束先例，防意外不防蓄意）。
    protected = [prereg_path, shift_path, perm_path, s1_path, lock_path,
                 lock_path.parent / (lock_path.name + ".sha256")]
    protected_dirs = [records_dir, Path(args.aprime_dir), Path(args.t5_dir)]
    for flag, out in (("--out-json", out_json), ("--out-md", out_md)):
        resolved = out.resolve()
        for p in protected:
            if resolved == p.resolve():
                _reject(f"{flag} 不得指向输入权威件 {p}（防覆写）")
        for d in protected_dirs:
            if resolved.is_relative_to(d.resolve()):
                _reject(f"{flag} 不得指向输入目录内（{d}，防覆写评分/records）")
    if out_json.resolve() == out_md.resolve():
        _reject("--out-json 与 --out-md 不得同一路径")
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8")
    out_md.write_text(render_md(result), encoding="utf-8")
    print(f"# shift analysis → {out_json}")
    print(f"#               → {out_md}")

    print("\n== 确认性摘要 ==")
    print("A′ 改善闸（P97.5<0）: " + " ".join(
        f"{arm}={'pass' if aprime_gate[arm]['pass'] else 'FAIL'}" for arm in TUNED_ARMS))
    for axis in ("t1", "t2"):
        print(f"{axis} 非劣效: " + " ".join(
            f"{arm}={t1_t2_gate[axis][arm]['state']}" for arm in TUNED_ARMS))
    for axis in ("t1", "t2"):
        c = cross_seed[axis]
        print(f"跨seed[{axis}] 极差 {c['range']['point']:+.4f} "
              f"{fmt_ci(c['range']['ci95'])} | SD {c['sd']['point']:.4f} "
              f"{fmt_ci(c['sd']['ci95'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
