"""shift_analysis 判读的规则层单测（合成数据，不读真实样本/manifest）。

跑法：uv run python src/analysis/test_shift_analysis.py
覆盖：非劣效三态映射（含边界）、跨 seed 极差/SD（点估计解析核对＋seed
复现＋seed 为活参数）、温度附读数 p^(1/T) ≡ softmax(logits/T) 等价、
置换一致率、选择性曲线、批次一致性闸（1/2/≥3 批、批内混批）、身份闸
拒绝路径（split/SHA/tag/data_sha/id 集/adapter 身份）、端到端 main
（合成 36 份评分＋合成锁件：A′ 复现断言通过＋篡改锁件拒绝＋报告生成）。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(REPO / "src/train"))

import metrics as M  # noqa: E402
import s1_spec as S  # noqa: E402
import shift_analysis as SA  # noqa: E402
from test_shift_margin import (  # noqa: E402
    CODE_COMMIT, SEEDS, HIST, raw_rec, score_rec, synth_expect, write_jsonl,
)

P_BASE = [0.3, 0.5, 0.2]


class NoninferiorityStateTest(unittest.TestCase):
    def test_three_states(self):
        # pass：P97.5 ≤ margin（含等号）
        self.assertEqual(SA.noninferiority_state(-1.0, -0.5, 0.02), "pass")
        self.assertEqual(SA.noninferiority_state(0.0, 0.02, 0.02), "pass")
        # cross：point ≤ margin < P97.5（point==margin 落 cross）
        self.assertEqual(SA.noninferiority_state(0.0, 0.5, 0.02), "cross")
        self.assertEqual(SA.noninferiority_state(0.02, 0.5, 0.02), "cross")
        # fail：point > margin
        self.assertEqual(SA.noninferiority_state(0.03, 0.5, 0.02), "fail")


class CrossSeedTest(unittest.TestCase):
    def test_point_estimates_analytic(self):
        """族内同 shift 的合成 diff：per-arm 点估计＝解析均值，极差/SD 点
        与 numpy 一致；区间有界且可复现（同 seed 逐位相同、异 seed 不同）。"""
        n = 24
        groups = [f"g{i // 6}" for i in range(n)]
        base = np.full(n, -math.log(0.3))
        shifts = {"seed42": 0.10, "seed17": 0.14, "seed29": 0.22, "seed41": 0.12}
        nll = {a: base - shifts[a] for a in shifts}
        c = SA.cross_seed_degradation(nll, base, groups)
        for a, s in shifts.items():
            self.assertAlmostEqual(c["per_arm_point"][a], -s, places=12)
        obs = np.array([shifts[a] for a in SA.SEED_ARMS])
        self.assertAlmostEqual(c["range"]["point"],
                               float(obs.max() - obs.min()), places=12)
        self.assertAlmostEqual(c["range"]["point"], 0.12, places=12)
        self.assertAlmostEqual(c["sd"]["point"], float(obs.std(ddof=1)),
                               places=12)
        lo, hi = c["range"]["ci95"]
        self.assertTrue(0 < lo <= hi, "极差区间应为正且有序")
        c2 = SA.cross_seed_degradation(nll, base, groups)
        self.assertEqual(c, c2)  # 同 seed 复现
        # seed 是活参数：换 diff 数据后区间变化（证明真在重采样）
        nll_b = {a: v + 0.01 * i for i, (a, v) in enumerate(nll.items())}
        c3 = SA.cross_seed_degradation(nll_b, base, groups)
        self.assertNotEqual(c["range"]["ci95"], c3["range"]["ci95"])


class TemperatureEquivalenceTest(unittest.TestCase):
    def test_power_normalization_equals_softmax_temperature(self):
        """softmax(logits/T) ≡ p^(1/T)/Σp^(1/T)：逐题 ΔNLL^T 点估计与
        用 logits 直接 softmax(logits/T) 手算逐位一致。"""
        rows_arm, rows_base = [], []
        rng = np.random.default_rng(7)
        for i in range(6):
            logits = rng.normal(0, 3, 3)
            keys = ["k0", "k1", "k2"]
            gold = i % 3
            p = np.exp(logits) / np.exp(logits).sum()
            row = {"id": f"r{i}", "group_id": f"g{i // 3}",
                   "probs_by_key": {k: float(p[j]) for j, k in enumerate(keys)},
                   "gold_key": keys[gold],
                   "logits_by_key": {k: float(logits[j]) for j, k in enumerate(keys)}}
            rows_arm.append(row)
        logits_b = rng.normal(0, 3, 6 * 3).reshape(6, 3)
        for i in range(6):
            keys = ["k0", "k1", "k2"]
            gold = i % 3
            p = np.exp(logits_b[i]) / np.exp(logits_b[i]).sum()
            rows_base.append(
                {"id": f"r{i}", "group_id": f"g{i // 3}",
                 "probs_by_key": {k: float(p[j]) for j, k in enumerate(keys)},
                 "gold_key": keys[gold],
                 "logits_by_key": {k: float(logits_b[i][j]) for j, k in enumerate(keys)}})
        T_a = SA.FROZEN_TEMPERATURES["hist"]
        T_b = SA.FROZEN_TEMPERATURES["base-c0"]
        out = SA.temperature_delta({"base-c0": rows_base, "hist": rows_arm,
                                    **{a: rows_arm for a in
                                       ("seed42", "seed17", "seed29", "seed41")}})
        # 手算：softmax(logits/T) 的 gold NLL
        def manual_nll(rows, T):
            vals = []
            for r in rows:
                lg = np.array(list(r["logits_by_key"].values()))
                z = np.exp(lg / T - (lg / T).max())
                z = z / z.sum()
                keys = list(r["probs_by_key"].keys())
                vals.append(-math.log(float(z[keys.index(r["gold_key"])])))
            return np.array(vals)
        expect = float((manual_nll(rows_arm, T_a) - manual_nll(rows_base, T_b)).mean())
        self.assertAlmostEqual(out["hist"]["point"], expect, places=10)

    def test_row_reorder_bitwise_invariant(self):
        """R2 codex B/deepseek：合法重排任意臂评分行序 → 读数逐位不变。

        （数组序固定为 sorted(id)，与行序解耦；R1 版按 base 行序逐位相减
        曾因求和顺序差 1 ulp。）"""
        def mk(seed, n=8):
            r = np.random.default_rng(seed)
            rows = []
            for i in range(n):
                logits = r.normal(0, 3, 3)
                keys = ["k0", "k1", "k2"]
                p = np.exp(logits) / np.exp(logits).sum()
                rows.append({"id": f"r{i:02d}", "group_id": f"g{i // 4}",
                             "probs_by_key": {k: float(p[j])
                                              for j, k in enumerate(keys)},
                             "gold_key": keys[i % 3]})
            return rows
        rows_arm, rows_base = mk(11), mk(12)
        arms = {"base-c0": rows_base, "hist": rows_arm,
                **{a: rows_arm for a in ("seed42", "seed17", "seed29", "seed41")}}
        out1 = SA.temperature_delta(arms)
        shuffled = {a: list(reversed(rows)) for a, rows in arms.items()}
        out2 = SA.temperature_delta(shuffled)
        for arm in SA.TUNED_ARMS:
            self.assertEqual(out1[arm]["point"], out2[arm]["point"])
            self.assertEqual(out1[arm]["ci95"], out2[arm]["ci95"])


class PermutationAndSelectiveTest(unittest.TestCase):
    def test_permutation_agreement(self):
        raws = [raw_rec(i) for i in range(6)]
        expect = synth_expect()["hist"]
        orig = [score_rec("hist", "hist-aprime", r, P_BASE, expect, "d" * 64)
                for r in raws]
        # 前 4 题同 pred_key，后 2 题 pred_key 翻转（probs argmax 换位）
        perm = []
        for i, r in enumerate(raws):
            probs = list(P_BASE) if i < 4 else [0.5, 0.3, 0.2]
            perm.append(score_rec("hist", "hist-aprime-perm", r, probs,
                                  expect, "e" * 64))
        out = SA.permutation_agreement(orig, perm)
        self.assertAlmostEqual(out["point"], 4 / 6, places=12)
        self.assertEqual(out["n_items"], 6)
        self.assertEqual(out["n_agree"], 4)
        # R1 P2 反例：orig 行序重排后读数不变（groups 从 orig_rows 自取）
        order = [3, 1, 0, 5, 2, 4]
        out2 = SA.permutation_agreement([orig[i] for i in order],
                                        [perm[i] for i in order])
        self.assertEqual(out["point"], out2["point"])
        self.assertEqual(out["ci95"], out2["ci95"])

    def test_selective_curve_orders_by_pmax(self):
        rows = []
        for i in range(4):
            # p_max 递减；correct 按 i<2 为真
            p = [0.8, 0.1, 0.1] if i < 2 else [0.5, 0.3, 0.2]
            raw = raw_rec(i)
            row = score_rec("hist", "hist-t1", raw, p, synth_expect()["hist"],
                            "d" * 64)
            row["correct_key"] = i < 2
            rows.append(row)
        out = SA.selective_curve_rows(rows)
        self.assertEqual(out["0.50"]["n"], 2)
        self.assertAlmostEqual(out["0.50"]["accuracy"], 1.0, places=12)
        self.assertAlmostEqual(out["1.00"]["accuracy"], 0.5, places=12)


class RunConsistencyTest(unittest.TestCase):
    def _rows(self, commit):
        r = raw_rec(0)
        return [score_rec("hist", "hist-t1", r, P_BASE,
                          synth_expect()["hist"], "d" * 64, commit=commit)]

    def test_two_batches_pass(self):
        per = {"a/base": self._rows("c" * 40), "b/t1": self._rows("e" * 40)}
        out = SA.verify_run_consistency(per)
        self.assertEqual(out["code_commits"], ["c" * 40, "e" * 40])

    def test_lock_ref_binding(self):
        """R1 deepseek P2-3：source/model/rev 对照锁件登记值；A′ 批 commit 锚定。"""
        rows = self._rows("c" * 40)
        lock_ref = {"source_sha256": rows[0]["source_sha256"],
                    "model": rows[0]["model"], "revision": rows[0]["revision"],
                    "code_commit": "c" * 40}
        out = SA.verify_run_consistency(
            {"a/aprime": rows}, lock_ref=lock_ref, aprime_files=("a/aprime",))
        self.assertEqual(out["model"], rows[0]["model"])
        # 登记值不符 → 拒
        bad = {**lock_ref, "model": "other/model"}
        with self.assertRaises(RuntimeError) as cm_:
            SA.verify_run_consistency({"a/aprime": rows}, lock_ref=bad,
                                      aprime_files=("a/aprime",))
        self.assertIn("与 010-margin-lock 登记值不符", str(cm_.exception))
        # A′ 批 commit ≠ 锁件登记 → 拒
        with self.assertRaises(RuntimeError) as cm_:
            SA.verify_run_consistency(
                {"a/aprime": self._rows("e" * 40)},
                lock_ref=lock_ref, aprime_files=("a/aprime",))
        self.assertIn("不是 margin 推导所用批次", str(cm_.exception))

    def test_three_batches_rejected(self):
        per = {"a": self._rows("c" * 40), "b": self._rows("e" * 40),
               "c": self._rows("f" * 40)}
        with self.assertRaises(RuntimeError) as cm_:
            SA.verify_run_consistency(per)
        self.assertIn("超过 2 个", str(cm_.exception))

    def test_intra_file_mix_rejected(self):
        mixed = self._rows("c" * 40) + self._rows("e" * 40)
        with self.assertRaises(RuntimeError) as cm_:
            SA.verify_run_consistency({"a": mixed})
        self.assertIn("code_commit 不一致", str(cm_.exception))

    def test_model_mismatch_rejected(self):
        rows = self._rows("c" * 40)
        rows[0]["model"] = "other/model"
        with self.assertRaises(RuntimeError) as cm_:
            SA.verify_run_consistency({"a": self._rows("c" * 40), "b": rows})
        self.assertIn("model", str(cm_.exception))


class IdentityGateTest(unittest.TestCase):
    def test_records_rejects_wrong_split(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "shift_t1.jsonl"
            write_jsonl(p, [raw_rec(0, split="shift_t2")])
            manifest = {"files": {"records/shift_t1.jsonl":
                          {"sha256": SA.sha_file(p), "rows": 1}}}
            with self.assertRaises(RuntimeError) as cm_:
                SA.load_axis_records(Path(td), "t1", False, manifest, {})
            self.assertIn("split=", str(cm_.exception))

    def test_records_rejects_sha_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "shift_t1.jsonl"
            write_jsonl(p, [raw_rec(0, split="shift_t1")])
            manifest = {"files": {"records/shift_t1.jsonl":
                          {"sha256": "0" * 64, "rows": 1}}}
            with self.assertRaises(RuntimeError) as cm_:
                SA.load_axis_records(Path(td), "t1", False, manifest, {})
            self.assertIn("≠ manifest 冻结", str(cm_.exception))

    def test_scores_rejects_missing_id(self):
        raws = [raw_rec(i, split="shift_t1") for i in range(3)]
        raw_map = {r["id"]: r for r in raws}
        expect = synth_expect()["hist"]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "hist-t1.jsonl"
            write_jsonl(p, [score_rec("hist", "hist-t1", r, P_BASE, expect, "d" * 64)
                            for r in raws[:2]])
            with self.assertRaises(RuntimeError) as cm_:
                SA.load_scores(p, "hist", "t1", False, raw_map, "d" * 64, expect)
            self.assertIn("id 集与 records 不等", str(cm_.exception))

    def test_scores_rejects_perm_tag_on_plain(self):
        raws = [raw_rec(i, split="shift_t1") for i in range(2)]
        raw_map = {r["id"]: r for r in raws}
        expect = synth_expect()["hist"]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "hist-t1.jsonl"
            # 行的 split 是置换集名，但按非置换加载 → 拒
            rows = [score_rec("hist", "hist-t1", r, P_BASE, expect, "d" * 64)
                    for r in raws]
            for r in rows:
                r["split"] = "shift_t1_perm"
                r["tag"] = "hist-t1-perm"
            write_jsonl(p, rows)
            with self.assertRaises(RuntimeError) as cm_:
                SA.load_scores(p, "hist", "t1", False, raw_map, "d" * 64, expect)
            self.assertIn("身份不符", str(cm_.exception))

    def test_scores_rejects_wrong_adapter(self):
        raws = [raw_rec(i, split="shift_t1") for i in range(2)]
        raw_map = {r["id"]: r for r in raws}
        expect = synth_expect()["hist"]
        wrong = {**expect, "adapter_sha256": "f" * 64}
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "hist-t1.jsonl"
            write_jsonl(p, [score_rec("hist", "hist-t1", r, P_BASE, wrong, "d" * 64)
                            for r in raws])
            with self.assertRaises(RuntimeError) as cm_:
                SA.load_scores(p, "hist", "t1", False, raw_map, "d" * 64, expect)
            self.assertIn("009-s1-manifest 冻结身份不符", str(cm_.exception))


# ---------------------------------------------------------------- 端到端

def perm_rec(i: int, split: str) -> dict:
    """置换版 raw：选项对象左旋一档后重标 A..（沿 S1 置换规则——label 跟
    位置走、key 跟对象走）；answer 字母跟 gold 对象的新位置，key 不变。"""
    r = raw_rec(i, split=split)
    shifted = r["options"][1:] + r["options"][:1]
    relabelled = [{**o, "label": chr(ord("A") + j)} for j, o in enumerate(shifted)]
    r["options"] = relabelled
    r["answer"] = next(o["label"] for o in relabelled
                       if o["key"] == r["answer_key"])
    return r


def build_synth_world(tmp: Path, commit_t4=CODE_COMMIT, commit_t5=CODE_COMMIT,
                      axis_probs_fn=None):
    """合成 12 题×4 族×三集（＋置换集）×六臂×2 的完整目录结构＋manifest＋锁件。

    返回 (paths dict, margin_arms)——margin_arms 是按真实计算填好的锁件臂值
    （调用方可篡改后断言复现断言拒绝）。axis_probs_fn 非空时**所有轴**各臂
    概率改用它（on_fail 场景：恒等于 base → 三轴 ΔNLL=0 → A′ 无收益 FAIL、
    t1/t2 判定 pass 但降级）。"""
    expect = synth_expect()
    n = 12
    records_dir = tmp / "records"
    records_dir.mkdir()
    sha_by_key, rows_by_key = {}, {}
    for axis in SA.AXES:
        split = SA.AXIS_SPLITS[axis]
        raws = [raw_rec(i, split=split) for i in range(n)]
        p = records_dir / f"shift_{axis}.jsonl"
        write_jsonl(p, raws)
        sha_by_key[axis] = SA.sha_file(p)
        rows_by_key[axis] = raws
        perm_raws = [perm_rec(i, split) for i in range(n)]
        pp = records_dir / f"shift_{axis}_permuted.jsonl"
        write_jsonl(pp, perm_raws)
        sha_by_key[f"{axis}_perm"] = SA.sha_file(pp)
        rows_by_key[f"{axis}_perm"] = perm_raws

    def probs_for(arm: str, i: int, axis: str) -> list[float]:
        if arm == "base-c0":
            return list(P_BASE)
        k = SA.TUNED_ARMS.index(arm) + 1
        shift = 0.1 * k * (1.5 if axis == "t2" else 1.0) + 0.005 * (i // 3)
        p0 = P_BASE[0] * math.exp(-shift)
        rest = P_BASE[1:]
        z = p0 + sum(rest)
        return [p0 / z] + [x / z for x in rest]

    aprime_dir = tmp / "aprime"
    aprime_dir.mkdir()
    t5_dir = tmp / "t5"
    t5_dir.mkdir()
    for axis in SA.AXES:
        for permuted in (False, True):
            key = f"{axis}_perm" if permuted else axis
            suffix = "-perm" if permuted else ""
            d = aprime_dir if (axis == "aprime" and not permuted) else t5_dir
            for arm in SA.ARMS:
                commit = commit_t4 if (axis == "aprime" and not permuted) else commit_t5
                raws = rows_by_key[key]
                rows_out = []
                for i, r in enumerate(raws):
                    # 置换评分行 split 带 _perm 后缀（真实 T5 schema）；raw 本身
                    # 保留原 split 名（validate_score_record 不比 split）
                    raw_for_score = ({**r, "split": f"{SA.AXIS_SPLITS[axis]}_perm"}
                                     if permuted else r)
                    rows_out.append(score_rec(
                        arm, f"{arm}-{axis}{suffix}", raw_for_score,
                        (axis_probs_fn or probs_for)(arm, i, axis),
                        expect[arm],
                        sha_by_key[key], commit=commit))
                write_jsonl(d / f"{arm}-{axis}{suffix}.jsonl", rows_out)

    # manifest 三件套＋锁件
    prereg = tmp / "prereg.json"
    prereg.write_text(json.dumps({"synthetic": True}), encoding="utf-8")
    shift_manifest = tmp / "shift-manifest.json"
    shift_manifest.write_text(json.dumps({
        "files": {f"records/shift_{a}.jsonl":
                  {"sha256": sha_by_key[a], "rows": n} for a in SA.AXES},
        "generator": {"inputs": {"preregistration": {
            "sha256": SA.sha_file(prereg)}}}}), encoding="utf-8")
    perm_manifest = tmp / "perm-manifest.json"
    perm_manifest.write_text(json.dumps({
        "schema": "synthetic",
        "authority_manifest": {"path": str(shift_manifest),
                               "sha256": SA.sha_file(shift_manifest)},
        "files": {f"records/shift_{a}_permuted.jsonl":
                  {"sha256": sha_by_key[f"{a}_perm"], "rows": n,
                   "source_manifest_key": f"records/shift_{a}.jsonl",
                   "source_sha256": sha_by_key[a]} for a in SA.AXES}}),
        encoding="utf-8")
    s1 = tmp / "s1-manifest.json"
    s1.write_text(json.dumps({
        "reference_arms": {"hist": {"adapter_sha256": HIST["adapter"],
                                    "adapter_config_sha256": HIST["config"]}},
        "runs": [{"run_tag": arm, "adapter_sha256": v["adapter"],
                  "adapter_config_sha256": v["config"]}
                 for arm, v in SEEDS.items()]}), encoding="utf-8")

    # margin 锁件：数值由真实 bootstrap 计算（复现断言的正例前提）
    groups = [r["group_id"] for r in rows_by_key["aprime"]]
    base_nll = np.full(n, -math.log(P_BASE[0]))  # gold=A → p_gold=P_BASE[0]
    lock_arms = {}
    for arm in SA.TUNED_ARMS:
        arm_nll = np.array([-math.log((axis_probs_fn or probs_for)
                                      (arm, i, "aprime")[0])
                            for i in range(n)])
        boot = M.cluster_bootstrap_paired_diff(arm_nll, base_nll, groups,
                                               n_boot=SA.N_BOOT, seed=SA.BOOT_SEED)
        p975 = boot["ci95"][1]
        lock_arms[arm] = {"point": boot["point"], "ci95": boot["ci95"],
                          "p975": p975, "margin": max(0.02, p975),
                          "margin_source": "p975" if p975 >= 0.02 else "floor_0.02"}
    lock = {
        "schema": "rejev-shift-margin-lock/1",
        "task": "synthetic",
        "preregistration": {"path": str(prereg), "sha256": SA.sha_file(prereg)},
        "metric": {"bootstrap": {"n_resamples": SA.N_BOOT, "seed": SA.BOOT_SEED}},
        "inputs": {
            "records": {"sha256": sha_by_key["aprime"], "rows": n},
            "scores": {arm: {"sha256": SA.sha_file(
                aprime_dir / f"{arm}-aprime.jsonl"), "rows": n} for arm in SA.ARMS},
            "run_consistency": {"code_commit": CODE_COMMIT,
                                "source_sha256": {"eval_candidates.py": "e" * 64,
                                                  "candidate_math.py": "b" * 64,
                                                  "s1_spec.py": "d" * 64},
                                "model": S.MODEL, "revision": S.REV},
            "authority_manifests": {
                "010-shift-manifest": {"sha256": SA.sha_file(shift_manifest)},
                "009-s1-manifest": {"sha256": SA.sha_file(s1)},
                "010-preregistration": {"sha256": SA.sha_file(prereg)}},
        },
        "arms": lock_arms,
    }
    lock_path = tmp / "margin-lock.json"
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    (tmp / "margin-lock.json.sha256").write_text(
        f"{SA.sha_file(lock_path)}  margin-lock.json\n", encoding="utf-8")
    return {"prereg": prereg, "shift_manifest": shift_manifest,
            "perm_manifest": perm_manifest, "s1": s1, "lock": lock_path,
            "aprime_dir": aprime_dir, "t5_dir": t5_dir,
            "records_dir": records_dir}, lock_arms


class EndToEndTest(unittest.TestCase):
    def _run_main(self, world):
        out_json = world["lock"].parent / "analysis.json"
        out_md = world["lock"].parent / "analysis.md"
        with mock.patch.object(SA, "PREREG", world["prereg"]), \
             mock.patch.object(SA, "SHIFT_MANIFEST", world["shift_manifest"]), \
             mock.patch.object(SA, "PERM_MANIFEST", world["perm_manifest"]), \
             mock.patch.object(SA, "S1_MANIFEST", world["s1"]), \
             mock.patch.object(SA, "MARGIN_LOCK", world["lock"]):
            rc = SA.main([
                "--aprime-dir", str(world["aprime_dir"]),
                "--t5-dir", str(world["t5_dir"]),
                "--records-dir", str(world["records_dir"]),
                "--out-json", str(out_json),
                "--out-md", str(out_md)])
        return out_json, out_md, rc

    def test_full_pipeline_passes_and_reproduces_lock(self):
        with tempfile.TemporaryDirectory() as td:
            world, lock_arms = build_synth_world(Path(td))
            out_json, out_md, rc = self._run_main(world)
            self.assertEqual(rc, 0)
            result = json.loads(out_json.read_text(encoding="utf-8"))
            # A′ 复现：五臂 point/p975 与锁件逐位一致
            for arm in SA.TUNED_ARMS:
                g = result["confirmatory"]["aprime_gate"][arm]
                self.assertEqual(g["point"], lock_arms[arm]["point"])
                self.assertEqual(g["p975"], lock_arms[arm]["p975"])
            # 结构完整：确认性三件＋探索性五件＋描述性
            for k in ("aprime_gate", "t1_t2_gate", "cross_seed"):
                self.assertIn(k, result["confirmatory"])
            for k in ("by_source", "by_option_count", "permutation",
                      "selective", "temperature"):
                self.assertIn(k, result["exploratory"])
            self.assertIn("nll_mean_by_axis", result["descriptive"])
            md = out_md.read_text(encoding="utf-8")
            for kw in ("A′ 改善闸", "非劣效闸", "跨 seed", "探索性", "限制",
                       "泛化」措辞限定"):
                self.assertIn(kw, md)
            # R2 deepseek P2：行级降级后缀断言（表头图例的 assertIn 恒真，
            # 删掉 render_md 行级后缀这里会失败）——synthetic world A′ 全
            # FAIL → t1 五行 pass（降级）＋t2 五行 fail（降级）
            self.assertEqual(md.count("pass（降级：探索性） |"), 5)
            self.assertEqual(md.count("fail（降级：探索性） |"), 5)
            # 36 份输入登记
            self.assertEqual(len(result["inputs"]["scores"]), 6)
            self.assertEqual(sum(len(v) for v in
                                 result["inputs"]["scores"].values()), 36)

    def test_tampered_lock_rejected_by_reproduction_assert(self):
        with tempfile.TemporaryDirectory() as td:
            world, lock_arms = build_synth_world(Path(td))
            # 篡改锁件 hist p975（自洽重算 margin 保持 verify_lock 过），复现断言应拒
            lock = json.loads(world["lock"].read_text(encoding="utf-8"))
            lock["arms"]["hist"]["p975"] = lock["arms"]["hist"]["p975"] - 0.01
            lock["arms"]["hist"]["margin"] = max(
                0.02, lock["arms"]["hist"]["p975"])
            lock["arms"]["hist"]["ci95"][1] = lock["arms"]["hist"]["p975"]
            lock["arms"]["hist"]["margin_source"] = (
                "p975" if lock["arms"]["hist"]["p975"] >= 0.02 else "floor_0.02")
            world["lock"].write_text(json.dumps(lock), encoding="utf-8")
            (world["lock"].parent / "margin-lock.json.sha256").write_text(
                f"{SA.sha_file(world['lock'])}  margin-lock.json\n", encoding="utf-8")
            with self.assertRaises(RuntimeError) as cm_:
                self._run_main(world)
            self.assertIn("复现断言失败", str(cm_.exception))

    def test_two_commits_pass_registered(self):
        with tempfile.TemporaryDirectory() as td:
            world, _ = build_synth_world(
                Path(td), commit_t4="c" * 40, commit_t5="5" * 40)
            out_json, _, rc = self._run_main(world)
            self.assertEqual(rc, 0)
            result = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(result["inputs"]["run_consistency"]["code_commits"],
                             ["5" * 40, "c" * 40])

    def test_output_path_guard_rejects_lock_target(self):
        """R1 codex P1-G：--out-json 指向锁件/manifest/records/评分目录 → 拒。"""
        with tempfile.TemporaryDirectory() as td:
            world, _ = build_synth_world(Path(td))
            for bad_flag, bad_val in (
                    ("--out-json", str(world["lock"])),
                    ("--out-json", str(world["shift_manifest"])),
                    ("--out-json", str(world["records_dir"] / "shift_t1.jsonl")),
                    ("--out-json", str(world["aprime_dir"] / "hist-aprime.jsonl")),
                    ("--out-md", str(world["prereg"]))):
                with mock.patch.object(SA, "PREREG", world["prereg"]), \
                     mock.patch.object(SA, "SHIFT_MANIFEST", world["shift_manifest"]), \
                     mock.patch.object(SA, "PERM_MANIFEST", world["perm_manifest"]), \
                     mock.patch.object(SA, "S1_MANIFEST", world["s1"]), \
                     mock.patch.object(SA, "MARGIN_LOCK", world["lock"]):
                    with self.assertRaises(RuntimeError) as cm_:
                        argv = [
                            "--aprime-dir", str(world["aprime_dir"]),
                            "--t5-dir", str(world["t5_dir"]),
                            "--records-dir", str(world["records_dir"]),
                            "--out-json", str(world["lock"].parent / "a.json"),
                            "--out-md", str(world["lock"].parent / "a.md")]
                        argv[argv.index(bad_flag) + 1] = bad_val
                        SA.main(argv)
                    self.assertIn("不得指向", str(cm_.exception))
                # 锁件原样未覆写
                self.assertTrue(world["lock"].exists())

    def test_aprime_fail_downgrades_t1_t2(self):
        """R1 deepseek P2-1：A′ 改善闸 FAIL 的臂 → t1/t2 判定标降级（探索性）。

        R2 deepseek P2 加固：断言落在闸表行级后缀上（表头图例恒含该串，
        assertIn 空转——删掉 render_md 行级后缀本测试必须失败）。"""
        def flat_probs(arm, i, axis):  # arm 概率＝base → ΔNLL=0 → A′ FAIL
            return list(P_BASE)
        with tempfile.TemporaryDirectory() as td:
            world, _ = build_synth_world(Path(td), axis_probs_fn=flat_probs)
            out_json, out_md, rc = self._run_main(world)
            self.assertEqual(rc, 0)
            result = json.loads(out_json.read_text(encoding="utf-8"))
            for arm in SA.TUNED_ARMS:
                self.assertFalse(result["confirmatory"]["aprime_gate"][arm]["pass"])
                for axis in ("t1", "t2"):
                    g = result["confirmatory"]["t1_t2_gate"][axis][arm]
                    self.assertFalse(g["confirmatory"])
            md = out_md.read_text(encoding="utf-8")
            # flat 场景三轴 ΔNLL=0：t1/t2 判定全 pass（margin floor 0.02）
            # 但 A′ FAIL → 十行全是 pass（降级）
            self.assertEqual(md.count("pass（降级：探索性） |"), 10)
            self.assertEqual(md.count("fail（降级：探索性） |"), 0)
            # A′ 改善闸表自身不参与降级标注（仅 t1/t2）
            self.assertIn("FAIL |", md)

    def test_broken_perm_chain_rejected(self):
        """R1 deepseek P2-2：perm manifest 的 authority/source 链断 → 拒。"""
        with tempfile.TemporaryDirectory() as td:
            world, _ = build_synth_world(Path(td))
            pm = json.loads(world["perm_manifest"].read_text(encoding="utf-8"))
            pm["authority_manifest"]["sha256"] = "0" * 64  # 断 authority
            world["perm_manifest"].write_text(json.dumps(pm), encoding="utf-8")
            with self.assertRaises(RuntimeError) as cm_:
                self._run_main(world)
            self.assertIn("置换链断", str(cm_.exception))
            # 断 source_sha256（换回 authority，改 source）
            pm["authority_manifest"]["sha256"] = SA.sha_file(world["shift_manifest"])
            pm["files"]["records/shift_t1_permuted.jsonl"]["source_sha256"] = "0" * 64
            world["perm_manifest"].write_text(json.dumps(pm), encoding="utf-8")
            with self.assertRaises(RuntimeError) as cm_:
                self._run_main(world)
            self.assertIn("source_manifest_key/source_sha256", str(cm_.exception))
            # R2 deepseek P3：缺轴键/authority 非 dict → 护栏式拒绝（非裸异常）
            del pm["files"]["records/shift_t1_permuted.jsonl"]
            world["perm_manifest"].write_text(json.dumps(pm), encoding="utf-8")
            with self.assertRaises(RuntimeError) as cm_:
                self._run_main(world)
            self.assertIn("不在 perm manifest files", str(cm_.exception))
            pm["authority_manifest"] = "docs/plan/010-shift-manifest.json"
            world["perm_manifest"].write_text(json.dumps(pm), encoding="utf-8")
            with self.assertRaises(RuntimeError) as cm_:
                self._run_main(world)
            self.assertIn("缺 authority_manifest", str(cm_.exception))

    def test_output_guard_case_insensitive_fs(self):
        """R2 codex P1/deepseek P2 交汇：大小写不敏感卷上的变体路径（同
        inode、resolve() 字符串不等）不得绕过护栏。大小写敏感 FS 上跳过
        （变体路径指向不存在的文件，samefile 语义不适用）。"""
        with tempfile.TemporaryDirectory() as td:
            world, _ = build_synth_world(Path(td))
            lock_alias = str(world["lock"]).replace(
                world["lock"].name, world["lock"].name.upper())
            records_alias = str(world["records_dir"]).replace(
                "records", "RECORDS")
            cases = [
                ("--out-json", lock_alias, "margin-lock.json"),
                ("--out-json", records_alias + "/new-name.json", "records"),
            ]
            if not (Path(lock_alias).exists() and Path(records_alias).exists()):
                self.skipTest("文件系统大小写敏感，变体路径不存在")
            for bad_flag, bad_val, kw in cases:
                with mock.patch.object(SA, "PREREG", world["prereg"]), \
                     mock.patch.object(SA, "SHIFT_MANIFEST", world["shift_manifest"]), \
                     mock.patch.object(SA, "PERM_MANIFEST", world["perm_manifest"]), \
                     mock.patch.object(SA, "S1_MANIFEST", world["s1"]), \
                     mock.patch.object(SA, "MARGIN_LOCK", world["lock"]):
                    with self.assertRaises(RuntimeError) as cm_:
                        argv = [
                            "--aprime-dir", str(world["aprime_dir"]),
                            "--t5-dir", str(world["t5_dir"]),
                            "--records-dir", str(world["records_dir"]),
                            "--out-json", str(world["lock"].parent / "a.json"),
                            "--out-md", str(world["lock"].parent / "a.md")]
                        argv[argv.index(bad_flag) + 1] = bad_val
                        SA.main(argv)
                    self.assertIn(kw, str(cm_.exception))
            # 双输出同路径的大小写变体也拒
            with mock.patch.object(SA, "PREREG", world["prereg"]), \
                 mock.patch.object(SA, "SHIFT_MANIFEST", world["shift_manifest"]), \
                 mock.patch.object(SA, "PERM_MANIFEST", world["perm_manifest"]), \
                 mock.patch.object(SA, "S1_MANIFEST", world["s1"]), \
                 mock.patch.object(SA, "MARGIN_LOCK", world["lock"]):
                with self.assertRaises(RuntimeError) as cm_:
                    SA.main([
                        "--aprime-dir", str(world["aprime_dir"]),
                        "--t5-dir", str(world["t5_dir"]),
                        "--records-dir", str(world["records_dir"]),
                        "--out-json", str(world["lock"].parent / "a.json"),
                        "--out-md", str(world["lock"].parent / "A.JSON")])
                self.assertIn("不得同一路径", str(cm_.exception))

    def test_output_guard_new_name_inside_records(self):
        """R2：保护目录内**新建**文件名（不存在目标）同样拒绝
        （祖先 samefile 命中；不依赖大小写变体，任何 FS 上都成立）。"""
        with tempfile.TemporaryDirectory() as td:
            world, _ = build_synth_world(Path(td))
            with mock.patch.object(SA, "PREREG", world["prereg"]), \
                 mock.patch.object(SA, "SHIFT_MANIFEST", world["shift_manifest"]), \
                 mock.patch.object(SA, "PERM_MANIFEST", world["perm_manifest"]), \
                 mock.patch.object(SA, "S1_MANIFEST", world["s1"]), \
                 mock.patch.object(SA, "MARGIN_LOCK", world["lock"]):
                for d in (world["records_dir"], world["aprime_dir"],
                          world["t5_dir"]):
                    with self.assertRaises(RuntimeError) as cm_:
                        SA.main([
                            "--aprime-dir", str(world["aprime_dir"]),
                            "--t5-dir", str(world["t5_dir"]),
                            "--records-dir", str(world["records_dir"]),
                            "--out-json", str(d / "brand-new-name.json"),
                            "--out-md", str(world["lock"].parent / "a.md")])
                    self.assertIn("不得指向输入目录内", str(cm_.exception))
                    self.assertFalse((d / "brand-new-name.json").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
