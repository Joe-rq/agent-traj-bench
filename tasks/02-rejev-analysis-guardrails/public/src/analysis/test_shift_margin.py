"""shift_margin 门槛锁定的规则层单测（合成数据，不读真实样本/manifest）。

跑法：uv run python src/analysis/test_shift_margin.py
覆盖：margin 公式（floor/P97.5 两分支）、seed 有效性、两步锁定纪律断言
（split/id/身份/p_gold 下溢/冻结身份绑定/混批/write-once/锚登记/锁件
完整校验）、validate_score_record 全链、main 端到端（合成 manifest 三件套，
mock 模块常量）。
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
import candidate_math as CM  # noqa: E402
import s1_spec as S  # noqa: E402
import shift_margin as SM  # noqa: E402

# 逐臂互不相同的合成 SHA（R2 P3-3：防 hist/seed 撞车削弱错臂回归网）
HIST = {"adapter": "01" * 32, "config": "11" * 32, "art": "/vol/artifacts/clean-r16"}
SEEDS = {f"seed{n}": {"adapter": f"{10 + i:02d}" * 32, "config": f"{20 + i:02d}" * 32,
                      "art": f"/vol/s1/artifacts/seed{n}"}
         for i, n in enumerate((42, 17, 29, 41))}
CODE_COMMIT = "c" * 40


def synth_expect() -> dict:
    exp = {"base-c0": {"adapter_sha256": None, "adapter_config_sha256": None,
                       "art": None},
           "hist": {"adapter_sha256": HIST["adapter"],
                    "adapter_config_sha256": HIST["config"], "art": HIST["art"]}}
    for arm, s in SEEDS.items():
        exp[arm] = {"adapter_sha256": s["adapter"],
                    "adapter_config_sha256": s["config"], "art": s["art"]}
    return exp


def raw_rec(i: int, split: str = SM.SPLIT, group: str | None = None) -> dict:
    return {
        "id": f"policy_v2:{split}:{i}:complete_positive",
        "source": "policy_v2", "split": split, "kind": "choice",
        "group_id": group if group is not None else f"fam{i // 3}",
        "options": [
            {"label": "A", "key": "ineligible", "description": "no"},
            {"label": "B", "key": "unknown", "description": "maybe"},
            {"label": "C", "key": "eligible", "description": "yes"},
        ],
        "answer": "A", "answer_key": "ineligible",
    }


def score_rec(arm: str, tag: str, raw: dict, probs: list[float],
              expect: dict, data_sha: str, commit: str = CODE_COMMIT) -> dict:
    """构造一条过 validate_score_record＋身份绑定的合成评分记录。"""
    labels = [o["label"] for o in raw["options"]]
    keys = [o["key"] for o in raw["options"]]
    assert abs(sum(probs) - 1.0) < 1e-9, "合成 probs 必须归一"
    pred = int(np.argmax(probs))
    gold = labels.index(raw["answer"])
    base = arm == "base-c0"
    r = {
        "id": raw["id"], "source": raw["source"], "split": raw["split"],
        "group_id": raw["group_id"], "kind": raw.get("kind"),
        "arm": arm, "tag": tag, "model_kind": "base" if base else "adapter",
        "art": expect["art"],
        "adapter_sha256": expect["adapter_sha256"],
        "adapter_config_sha256": expect["adapter_config_sha256"],
        # 值须合法 64hex（R4 类型闸校验 run_consistency.source_sha256 全值；
        # m/s 助记字母不是 hex 字符，改用 b/d 保持逐文件区分度）
        "source_sha256": {"eval_candidates.py": "e" * 64,
                          "candidate_math.py": "b" * 64,
                          "s1_spec.py": "d" * 64},
        "template_sha256": S.TEMPLATE_SHA256, "model": S.MODEL, "revision": S.REV,
        "data_path": "/vol/data/shift/records/shift_aprime.jsonl",
        "data_sha256": data_sha,
        "gold_label": raw["answer"], "gold_key": raw["answer_key"],
        "correct": labels[pred] == raw["answer"],
        "correct_key": keys[pred] == raw["answer_key"],
        "p_gold": probs[gold],
        "prompt_tokens": 10, "prompt_sha256": "p" * 64,
        "option_labels": labels, "option_keys": keys,
        "logits_by_label": {lab: math.log(p) for lab, p in zip(labels, probs)},
        "probs_by_label": dict(zip(labels, probs)),
        "probs_by_key": dict(zip(keys, probs)),
        "pred_label": labels[pred], "pred_key": keys[pred],
        "scoring_version": "s1-candidate-v2",
        "code_commit": commit,
    }
    fp_payload = {
        "data_sha256": r["data_sha256"], "arm": r["arm"], "tag": r["tag"],
        "split": r["split"], "model_kind": r["model_kind"], "art": r["art"],
        "adapter_sha256": r["adapter_sha256"],
        "adapter_config_sha256": r["adapter_config_sha256"],
        "source_sha256": r["source_sha256"],
        "template_sha256": r["template_sha256"], "model": r["model"],
        "revision": r["revision"], "scoring_version": r["scoring_version"], "n": 0,
    }
    r["run_fingerprint"] = CM.fingerprint(fp_payload)
    return r


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                    encoding="utf-8")


def synth_manifests(tmp: Path, records_sha: str, rows: int,
                    s1_tamper=None) -> tuple[Path, Path, Path]:
    """合成 prereg / 010-shift-manifest / 009-s1-manifest 三件套（互链一致）。

    s1_tamper：吃完整 s1 dict（可篡改 reference_arms 或 runs），用于
    「替代权威 manifest＋配套评分」类反例。"""
    prereg = tmp / "prereg.json"
    prereg.write_text(json.dumps({"synthetic": True}), encoding="utf-8")
    shift = tmp / "shift-manifest.json"
    shift.write_text(json.dumps({
        "files": {SM.RECORDS_MANIFEST_KEY: {"sha256": records_sha, "rows": rows}},
        "generator": {"inputs": {"preregistration": {
            "sha256": SM.sha_file(prereg)}}}}), encoding="utf-8")
    s1_obj = {
        "reference_arms": {"hist": {"adapter_sha256": HIST["adapter"],
                                    "adapter_config_sha256": HIST["config"]}},
        "runs": [{"run_tag": arm, "adapter_sha256": s["adapter"],
                  "adapter_config_sha256": s["config"]}
                 for arm, s in SEEDS.items()]}
    if s1_tamper:
        s1_tamper(s1_obj)
    s1 = tmp / "s1-manifest.json"
    s1.write_text(json.dumps(s1_obj), encoding="utf-8")
    return prereg, shift, s1


def build_synth(tmp: Path, arm_probs_fn, commit_by_arm=None,
                expect_by_arm=None) -> tuple[Path, Path]:
    """12 题（4 族 × 3）× 六臂；arm_probs_fn(arm, i) → probs 向量。"""
    expect = synth_expect()
    raws = [raw_rec(i) for i in range(12)]
    rec_path = tmp / "records.jsonl"
    write_jsonl(rec_path, raws)
    rec_sha = SM.sha_file(rec_path)
    for arm in SM.ARMS:
        commit = (commit_by_arm or {}).get(arm, CODE_COMMIT)
        expect_arm = (expect_by_arm or {}).get(arm) or expect[arm]
        write_jsonl(tmp / f"{arm}-{SM.AXIS}.jsonl",
                    [score_rec(arm, f"{arm}-{SM.AXIS}", raw,
                               arm_probs_fn(arm, i), expect_arm, rec_sha,
                               commit=commit)
                     for i, raw in enumerate(raws)])
    return rec_path, tmp


P_BASE = [0.3, 0.5, 0.2]


def arm_probs_with_shift(arm: str, i: int) -> list[float]:
    """每臂不同退化量（0.1 × 臂序），族间叠加小幅噪声——可逐臂解析期望。"""
    if arm not in SM.TUNED_ARMS:
        return list(P_BASE)  # base＝分母，无退化
    k = SM.TUNED_ARMS.index(arm) + 1
    shift = 0.1 * k + 0.005 * (i // 3)  # 族内同 shift；ΔNLL=s+log z<0.09k
    p0 = P_BASE[0] * math.exp(-shift)
    rest = P_BASE[1:]
    z = p0 + sum(rest)
    return [p0 / z] + [x / z for x in rest]


class MarginRuleTest(unittest.TestCase):
    def test_floor_branch(self):
        m = SM.compute_margins(np.array([-math.log(0.3)] * 6),
                               np.array([-math.log(0.3)] * 6),
                               [f"g{i % 3}" for i in range(6)])
        self.assertEqual(m["margin"], 0.02)
        self.assertEqual(m["margin_source"], "floor_0.02")
        self.assertEqual(m["p975"], 0.0)

    def test_p975_branch_constant_diff(self):
        base = np.full(6, -math.log(0.3))
        arm = base + 0.5  # arm NLL 更大＝退化方向，Δ = arm − base = +0.5
        m = SM.compute_margins(base, arm, [f"g{i % 3}" for i in range(6)])
        self.assertAlmostEqual(m["p975"], 0.5, places=12)
        self.assertAlmostEqual(m["margin"], 0.5, places=12)
        self.assertEqual(m["margin_source"], "p975")

    def test_seed_effective_and_reproducible(self):
        # compute_margins 必须真用 BOOT_SEED：与 metrics 同 seed 直调逐位一致；
        # 换 seed 的直调结果不同（证明 seed 是活参数而非摆设）。
        rng = np.random.default_rng(0)
        base = np.full(30, -math.log(0.3))
        arm = base + rng.uniform(-0.2, 0.4, 30)
        groups = [f"g{i // 3}" for i in range(30)]
        m1 = SM.compute_margins(base, arm, groups)
        m2 = SM.compute_margins(base, arm, groups)
        self.assertEqual(m1, m2)  # 同 seed 复现
        direct = M.cluster_bootstrap_paired_diff(
            arm, base, groups, n_boot=SM.N_BOOT, seed=SM.BOOT_SEED)
        self.assertEqual(m1["ci95"], direct["ci95"])  # BOOT_SEED 真被使用
        other = M.cluster_bootstrap_paired_diff(
            arm, base, groups, n_boot=SM.N_BOOT, seed=SM.BOOT_SEED + 1)
        self.assertNotEqual(m1["ci95"], other["ci95"])  # seed 改变分布


class DisciplineTest(unittest.TestCase):
    def test_records_rejects_non_aprime_split(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "r.jsonl"
            write_jsonl(p, [raw_rec(0), raw_rec(1, split="shift_t1")])
            with self.assertRaises(RuntimeError) as cm_:
                SM.load_records(p)
            self.assertIn("margin 只接受 A′ 集", str(cm_.exception))

    def test_arm_rejects_id_mismatch(self):
        raws = [raw_rec(i) for i in range(3)]
        raw_map = {r["id"]: r for r in raws}
        expect = synth_expect()["base-c0"]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "base-c0-aprime.jsonl"
            write_jsonl(p, [score_rec("base-c0", "base-c0-aprime", r, P_BASE,
                                      expect, "d" * 64) for r in raws[:2]])
            with self.assertRaises(RuntimeError) as cm_:
                SM.load_arm_scores(p, "base-c0", raw_map, "d" * 64, expect)
            self.assertIn("id 集与 records 不等", str(cm_.exception))

    def test_arm_rejects_wrong_tag(self):
        raws = [raw_rec(i) for i in range(2)]
        raw_map = {r["id"]: r for r in raws}
        expect = synth_expect()["hist"]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "hist-aprime.jsonl"
            write_jsonl(p, [score_rec("hist", "hist-t1", r, P_BASE,
                                      expect, "d" * 64) for r in raws])
            with self.assertRaises(RuntimeError) as cm_:
                SM.load_arm_scores(p, "hist", raw_map, "d" * 64, expect)
            self.assertIn("身份不符", str(cm_.exception))

    def test_arm_rejects_wrong_data_sha(self):
        raws = [raw_rec(i) for i in range(2)]
        raw_map = {r["id"]: r for r in raws}
        expect = synth_expect()["hist"]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "hist-aprime.jsonl"
            # 评分行 data_sha256＝"e"*64，但冻结 records_sha 声明为 "d"*64
            write_jsonl(p, [score_rec("hist", "hist-aprime", r, P_BASE,
                                      expect, "e" * 64) for r in raws])
            with self.assertRaises(RuntimeError) as cm_:
                SM.load_arm_scores(p, "hist", raw_map, "d" * 64, expect)
            self.assertIn("不是本冻结集的产物", str(cm_.exception))

    def test_arm_rejects_wrong_adapter_identity(self):
        raws = [raw_rec(i) for i in range(2)]
        raw_map = {r["id"]: r for r in raws}
        expect = synth_expect()
        # R2 P3-3：把 seed42 的期望换成 hist 的 adapter/config（art 保留 seed42）
        # ——合成 SHA 逐臂唯一后此错配必须被逐字段抓住
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "seed42-aprime.jsonl"
            swapped = dict(expect["hist"], art=expect["seed42"]["art"])
            write_jsonl(p, [score_rec("seed42", "seed42-aprime", r, P_BASE,
                                      swapped, "d" * 64) for r in raws])
            with self.assertRaises(RuntimeError) as cm_:
                SM.load_arm_scores(p, "seed42", raw_map, "d" * 64, expect["seed42"])
            self.assertIn("adapter SHA 与 009-s1-manifest 冻结身份不符",
                          str(cm_.exception))

    def test_math_log_fail_closed_on_zero(self):
        with self.assertRaises(RuntimeError):
            SM.math_log(0.0)


class VerifyLockTest(unittest.TestCase):
    """锁件完整校验（R2 P1-1：手写占位锁不得过闸）。"""

    def setUp(self):
        self.prereg_sha = "1" * 64
        self.rec_sha = "2" * 64

    def full_lock(self) -> dict:
        auth = {"010-shift-manifest": {"sha256": "a" * 64},
                "009-s1-manifest": {"sha256": "b" * 64},
                "010-preregistration": {"sha256": "d" * 64}}
        return {
            "schema": "rejev-shift-margin-lock/1",
            "preregistration": {"sha256": self.prereg_sha},
            "metric": {"bootstrap": {"n_resamples": SM.N_BOOT, "seed": SM.BOOT_SEED}},
            "arms": {arm: {"margin": 0.05, "p975": 0.05, "margin_source": "p975"}
                     for arm in SM.TUNED_ARMS},
            "inputs": {
                "records": {"sha256": self.rec_sha, "rows": 228},
                "scores": {arm: {"sha256": f"{i}" * 64, "rows": 228}
                           for i, arm in enumerate(SM.ARMS)},
                "run_consistency": {"code_commit": "c" * 40,
                                    "source_sha256": {"eval_candidates.py": "e" * 64},
                                    "model": "m", "revision": "r"},
                "authority_manifests": auth,
            },
        }

    def test_full_lock_passes(self):
        SM.verify_lock(self.full_lock(), self.prereg_sha, self.rec_sha)  # 不抛即过

    def test_rejects_minimal_handwritten_lock(self):
        # R2 P1-1 反例 A：仓库公开 SHA＋手写 margin、缺完整生成 schema → 必拒
        minimal = {"schema": "rejev-shift-margin-lock/1",
                   "preregistration": {"sha256": self.prereg_sha},
                   "arms": {arm: {"margin": 0.05} for arm in SM.TUNED_ARMS},
                   "inputs": {"records": {"sha256": self.rec_sha}}}
        with self.assertRaises(RuntimeError):
            SM.verify_lock(minimal, self.prereg_sha, self.rec_sha)

    def test_rejects_each_tamper(self):
        cases = {
            "schema": lambda d: d.update(schema="other/1"),
            "prereg_sha": lambda d: d["preregistration"].update(sha256="3" * 64),
            "missing_arm": lambda d: d["arms"].pop("seed17"),
            "base_arm": lambda d: d["arms"].update({"base-c0": dict(
                d["arms"]["hist"])}),
            "margin_below_floor": lambda d: (
                d["arms"]["hist"].update(margin=0.01, p975=0.01)),
            "margin_nan": lambda d: d["arms"]["hist"].update(margin=float("nan")),
            "margin_inconsistent_with_p975": lambda d: (
                d["arms"]["hist"].update(margin=0.09)),  # p975=0.05 → 应为 0.05
            "margin_source_branch_wrong": lambda d: (
                d["arms"]["seed42"].update(p975=0.01, margin=0.02,
                                           margin_source="p975")),
            "records_sha": lambda d: d["inputs"]["records"].update(sha256="4" * 64),
            "records_rows_missing": lambda d: d["inputs"]["records"].pop("rows"),
            "records_rows_bad": lambda d: d["inputs"]["records"].update(rows=-1),
            "scores_missing": lambda d: d["inputs"].pop("scores"),
            "scores_not_six_arms": lambda d: d["inputs"]["scores"].pop("seed29"),
            # R3 codex P1 反例：空串/非 hex SHA、rows 与 records 不齐不再放行
            "scores_sha_empty": lambda d: d["inputs"]["scores"]["hist"].update(
                sha256=""),
            "scores_sha_not_hex": lambda d: d["inputs"]["scores"]["hist"].update(
                sha256="z" * 64),
            "scores_rows_mismatch": lambda d: d["inputs"]["scores"]["hist"].update(
                rows=227),
            # R3 codex P1 反例：{"x": true} 这类占位 run_consistency 拒绝
            "run_consistency_extra_only": lambda d: d["inputs"].update(
                run_consistency={"x": True}),
            "run_consistency_missing": lambda d: d["inputs"].pop(
                "run_consistency"),
            # R4 参数化：四必需键逐键缺失（codex P3——删 code_commit 检查
            # 不得仍全绿）
            "run_consistency_no_code_commit": lambda d: d["inputs"][
                "run_consistency"].pop("code_commit"),
            "run_consistency_no_source_sha": lambda d: d["inputs"][
                "run_consistency"].pop("source_sha256"),
            "run_consistency_no_model": lambda d: d["inputs"][
                "run_consistency"].pop("model"),
            "run_consistency_no_revision": lambda d: d["inputs"][
                "run_consistency"].pop("revision"),
            # R4 deepseek P3-2：[] / 0 / False 占位类型不再放行
            "run_consistency_list_placeholder": lambda d: d["inputs"].update(
                run_consistency={"code_commit": [], "source_sha256": [],
                                 "model": [], "revision": []}),
            "run_consistency_scalar_placeholder": lambda d: d["inputs"].update(
                run_consistency={"code_commit": 0, "source_sha256": False,
                                 "model": 0, "revision": False}),
            "run_consistency_bad_commit_fmt": lambda d: d["inputs"][
                "run_consistency"].update(code_commit="not-hex!"),
            # R5 deepseek P3-2：值级反例（删掉值级判断后这两条会红）
            "run_consistency_source_sha_not_hex": lambda d: d["inputs"][
                "run_consistency"]["source_sha256"].update(
                **{"eval_candidates.py": "z" * 64}),
            "run_consistency_blank_model": lambda d: d["inputs"][
                "run_consistency"].update(model="   "),
            "authority_missing": lambda d: d["inputs"].pop(
                "authority_manifests"),
            # R4 参数化：authority 三键逐键缺失
            "authority_no_shift_manifest": lambda d: d["inputs"][
                "authority_manifests"].pop("010-shift-manifest"),
            "authority_no_s1_manifest": lambda d: d["inputs"][
                "authority_manifests"].pop("009-s1-manifest"),
            "authority_no_prereg": lambda d: d["inputs"][
                "authority_manifests"].pop("010-preregistration"),
            "authority_bad_sha": lambda d: d["inputs"]["authority_manifests"][
                "009-s1-manifest"].update(sha256="short"),
            # R3：sanity 上界（自洽但荒谬的 10.5 也拒）
            "margin_above_ceil": lambda d: d["arms"]["hist"].update(
                margin=10.5, p975=10.5),
            "bootstrap_params_wrong": lambda d: (
                d["metric"]["bootstrap"].update(seed=20261018)),
            "arm_not_dict": lambda d: d["arms"].update({"hist": 0.05}),
            "prereg_not_dict": lambda d: d.update(preregistration="x"),
            "inputs_not_dict": lambda d: d.update(inputs=[]),
            "huge_int_margin": lambda d: d["arms"]["hist"].update(
                margin=10 ** 400, p975=10 ** 400),
            # R3 codex P3：10**5000 的 repr 本身抛 ValueError——必须归一为
            # RuntimeError，不得在错误消息构造处二次失败
            "huge_int_margin_repr_bomb": lambda d: d["arms"]["hist"].update(
                margin=10 ** 5000, p975=10 ** 5000),
            # R4 deepseek P3-1：rows 分支的消息构造同样不得抛 ValueError
            "scores_rows_repr_bomb": lambda d: d["inputs"]["scores"][
                "hist"].update(rows=10 ** 5000),
        }
        for name, tamper in cases.items():
            with self.subTest(tamper=name):
                d = self.full_lock()
                tamper(d)
                with self.assertRaises(RuntimeError):
                    SM.verify_lock(d, self.prereg_sha, self.rec_sha)

    def test_rejects_non_dict(self):
        with self.assertRaises(RuntimeError):
            SM.verify_lock([1, 2], self.prereg_sha, self.rec_sha)

    def test_current_manifests_match_passes_mismatch_rejected(self):
        # R3 deepseek P2-1：锁后替换 009-s1-manifest/010-shift-manifest → 拒
        d = self.full_lock()
        cur = {k: d["inputs"]["authority_manifests"][k]["sha256"]
               for k in SM.AUTHORITY_KEYS}
        SM.verify_lock(d, self.prereg_sha, self.rec_sha,
                       current_manifests=cur)  # 一致 → 过
        cur["009-s1-manifest"] = "9" * 64
        with self.assertRaises(RuntimeError) as cm_:
            SM.verify_lock(d, self.prereg_sha, self.rec_sha, current_manifests=cur)
        self.assertIn("被替换", str(cm_.exception))

    def test_aprime_rows_anchored_to_manifest(self):
        # R4 deepseek P3-2：records.rows 全套自洽（records=scores=1）但 ≠
        # manifest 冻结 228 → 拒；一致 → 过
        d = self.full_lock()
        SM.verify_lock(d, self.prereg_sha, self.rec_sha, aprime_rows=228)  # 过
        d["inputs"]["records"]["rows"] = 1
        for arm in d["inputs"]["scores"]:
            d["inputs"]["scores"][arm]["rows"] = 1
        with self.assertRaises(RuntimeError) as cm_:
            SM.verify_lock(d, self.prereg_sha, self.rec_sha, aprime_rows=228)
        self.assertIn("冻结行数", str(cm_.exception))


class AnchorWriteOnceTest(unittest.TestCase):
    """登记锚 write-once（R3 codex P2：排他创建，不覆盖既有锚）。

    R5 codex P2-2 反例同批：打开失败（未创建）不删既有锚；打开后写失败
    自删半锚——两类故障分开。"""

    def test_second_write_rejected_and_original_kept(self):
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "010-margin-lock.json"
            lock.write_text("{}", encoding="utf-8")
            SM.write_lock_anchor(lock, "a" * 64)
            with self.assertRaises(RuntimeError):
                SM.write_lock_anchor(lock, "b" * 64)  # 已存在即拒
            anchor = Path(td) / "010-margin-lock.json.sha256"
            self.assertEqual(anchor.read_text().split()[0], "a" * 64)  # 原值未覆盖

    def test_anchor_open_failure_keeps_existing_anchor(self):
        # R5 codex P2-2：open 在创建前失败（EMFILE）——既有锚非本进程产物，
        # 不得进入自删分支
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "010-margin-lock.json"
            lock.write_text("{}", encoding="utf-8")
            anchor = Path(td) / "010-margin-lock.json.sha256"
            anchor.write_text("original\n", encoding="utf-8")
            with mock.patch("builtins.open", side_effect=OSError(24, "EMFILE")):
                with self.assertRaises(OSError):
                    SM.write_lock_anchor(lock, "a" * 64)
            self.assertEqual(anchor.read_text(), "original\n")  # 未删

    def test_half_anchor_removed_on_write_error(self):
        # R4 deepseek P3-3/R5 P3-4：open 成功后写失败（ENOSPC）→ 半锚自删。
        # R6 codex P2/deepseek P3-1：替身必须真创建半锚（包住 real_open 的
        # 真句柄、先落部分内容再抛）——纯假句柄不产生半锚，断言恒真无幂。
        real_open = open
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "010-margin-lock.json"
            lock.write_text("{}", encoding="utf-8")
            anchor = Path(td) / "010-margin-lock.json.sha256"

            class PartialWriteFH:
                def __init__(self, fh):
                    self._fh = fh

                def __enter__(self):
                    self._fh.__enter__()
                    return self

                def __exit__(self, *a):
                    try:
                        return self._fh.__exit__(*a)
                    except OSError:
                        return False  # close 失败不掩盖原 ENOSPC

                def write(self, s):
                    self._fh.write(s[:10])
                    self._fh.flush()
                    # 幂前置：抛故障前半锚必须真实存在于磁盘
                    assert anchor.is_file() and anchor.stat().st_size > 0, \
                        "半锚未真实创建——反例无效"
                    raise OSError(28, "ENOSPC")

            def partial_open(path, mode="r", *a, **kw):
                fh = real_open(path, mode, *a, **kw)
                return PartialWriteFH(fh) if mode == "x" else fh

            with mock.patch("builtins.open", side_effect=partial_open):
                with self.assertRaises(OSError):
                    SM.write_lock_anchor(lock, "a" * 64)
            self.assertFalse(anchor.exists(), "写失败的半锚应被自删")


class RepoInvariantTest(unittest.TestCase):
    def test_lock_anchor_pair_invariant(self):
        # 锁与锚必须成对：交付前两缺（False==False）、T4 交付后同 commit 两在
        # （True==True）；只锁无锚/只锚无锁即红（R3 deepseek P2-2 交付纪律的
        # 仓库级断言）。边界：只保证成对存在，不保证同 commit——同 commit 由
        # 交付纪律（commit 时两文件一起进）＋闸的 SHA 比对兜底（R4 P3-5）。
        anchor = SM.MARGIN_LOCK.parent / (SM.MARGIN_LOCK.name + ".sha256")
        self.assertEqual(SM.MARGIN_LOCK.is_file(), anchor.is_file(),
                         "锁件与登记锚不成对：交付前均不得单独存在")


class MainEndToEndTest(unittest.TestCase):
    """端到端：mock 四个模块常量指向合成件（R2 P1-1：生产路径不可替换）。"""

    def run_main(self, tmp: Path, rec_path: Path, scores_dir: Path,
                 s1_tamper=None):
        prereg, shift, s1 = synth_manifests(tmp, SM.sha_file(rec_path), 12,
                                            s1_tamper=s1_tamper)
        lock_path = tmp / "010-margin-lock.json"
        argv = ["shift_margin.py",
                "--scores-dir", str(scores_dir),
                "--records", str(rec_path), "--out", str(lock_path),
                "--prereg", str(prereg), "--shift-manifest", str(shift),
                "--s1-manifest", str(s1)]
        old = sys.argv
        sys.argv = argv
        try:
            with mock.patch.object(SM, "MARGIN_LOCK", lock_path), \
                    mock.patch.object(SM, "PREREG", prereg), \
                    mock.patch.object(SM, "SHIFT_MANIFEST", shift), \
                    mock.patch.object(SM, "S1_MANIFEST", s1):
                rc = SM.main()
        finally:
            sys.argv = old
        return rc, lock_path

    def test_main_produces_lock_per_arm_and_anchor(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rec_path, scores_dir = build_synth(tmp, arm_probs_with_shift)
            rc, lock_path = self.run_main(tmp, rec_path, scores_dir)
            self.assertEqual(rc, 0)
            lock = json.loads(lock_path.read_text(encoding="utf-8"))
            self.assertEqual(lock["schema"], "rejev-shift-margin-lock/1")
            self.assertEqual(sorted(lock["arms"]), sorted(SM.TUNED_ARMS))
            self.assertNotIn("base-c0", lock["arms"])
            self.assertEqual(lock["metric"]["bootstrap"]["seed"], SM.BOOT_SEED)
            self.assertEqual(lock["metric"]["bootstrap"]["n_resamples"], SM.N_BOOT)
            # 每臂不同退化量 → margin 逐臂解析可验。构造的 ΔNLL = s + log z
            # （z = 0.3e^{-s}+0.7 < 1），对 s∈[0.1k, 0.1k+0.015] 单调增，
            # 故 margin 落在 (0.07k, 0.09k)（略小于 s 的归一化折减后区间）。
            for arm in SM.TUNED_ARMS:
                k = SM.TUNED_ARMS.index(arm) + 1
                got = lock["arms"][arm]["margin"]
                self.assertGreater(got, 0.07 * k,
                                   f"{arm} margin {got} 低于解析下界")
                self.assertLess(got, 0.09 * k,
                                f"{arm} margin {got} 高于解析上界")
                self.assertEqual(lock["inputs"]["scores"][arm]["rows"], 12)
            # 各臂 margin 严格递增（防全部写成同一臂的映射错误）
            seq = [lock["arms"][a]["margin"] for a in SM.TUNED_ARMS]
            self.assertEqual(seq, sorted(seq))
            self.assertTrue(all(b > a for a, b in zip(seq, seq[1:])))
            # 登记锚与锁件 SHA 一致
            anchor = tmp / "010-margin-lock.json.sha256"
            self.assertTrue(anchor.is_file())
            self.assertEqual(anchor.read_text().split()[0],
                             SM.sha_file(lock_path))
            # authority manifests SHA 已登记
            self.assertIn("010-shift-manifest", lock["inputs"]["authority_manifests"])

    def test_main_write_once_lock_and_anchor(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rec_path, scores_dir = build_synth(tmp, arm_probs_with_shift)
            rc, lock_path = self.run_main(tmp, rec_path, scores_dir)
            self.assertEqual(rc, 0)
            with self.assertRaises(RuntimeError) as cm_:
                self.run_main(tmp, rec_path, scores_dir)
            self.assertIn("write-once", str(cm_.exception))

    def test_main_cleans_lock_when_anchor_write_fails(self):
        # R3 codex P2：残留锚 → 新锁写盘后写锚失败 → 新锁被清理（不留无锚
        # 半套；否则重跑被锁 write-once 卡死，恢复须人工删件）
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rec_path, scores_dir = build_synth(tmp, arm_probs_with_shift)
            (tmp / "010-margin-lock.json.sha256").write_text(
                "stale-anchor\n", encoding="utf-8")
            with self.assertRaises(RuntimeError) as cm_:
                self.run_main(tmp, rec_path, scores_dir)
            self.assertIn("write-once", str(cm_.exception))
            self.assertFalse((tmp / "010-margin-lock.json").is_file(),
                             "写锚失败后新锁未被清理——半套产物残留")

    def test_main_race_does_not_delete_others_lock(self):
        # R5 codex P2-1/deepseek P3-1：他进程已写成锁＋锚（exists→open 竞态
        # 或稳态重复运行）——open("x") 撞 FileExistsError 时绝不删除他人物
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rec_path, scores_dir = build_synth(tmp, arm_probs_with_shift)
            others_lock = tmp / "010-margin-lock.json"
            others_lock.write_text('{"other-process": true}', encoding="utf-8")
            others_anchor = tmp / "010-margin-lock.json.sha256"
            others_anchor.write_text("deadbeef  010-margin-lock.json\n",
                                     encoding="utf-8")
            with self.assertRaises(RuntimeError) as cm_:
                self.run_main(tmp, rec_path, scores_dir)
            self.assertIn("write-once", str(cm_.exception))
            self.assertIn("不删除不覆盖", str(cm_.exception))
            self.assertEqual(others_lock.read_text(), '{"other-process": true}',
                             "他进程的锁被删除——竞态清理越权")
            self.assertTrue(others_anchor.read_text().startswith("deadbeef"),
                            "他进程的锚被动过")

    def test_main_rejects_mixed_batch_commit(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rec_path, scores_dir = build_synth(
                tmp, arm_probs_with_shift, commit_by_arm={"seed29": "9" * 40})
            with self.assertRaises(RuntimeError) as cm_:
                self.run_main(tmp, rec_path, scores_dir)
            self.assertIn("code_commit", str(cm_.exception))

    def test_main_rejects_within_file_source_sha_mix(self):
        # R2 P3-4 反例③：同一文件内单行 source_sha256 不同 → 必拒
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            expect = synth_expect()
            raws = [raw_rec(i) for i in range(12)]
            rec_path = tmp / "records.jsonl"
            write_jsonl(rec_path, raws)
            rec_sha = SM.sha_file(rec_path)
            for arm in SM.ARMS:
                rows = [score_rec(arm, f"{arm}-{SM.AXIS}", raw,
                                  arm_probs_with_shift(arm, i), expect[arm], rec_sha)
                        for i, raw in enumerate(raws)]
                if arm == "hist":
                    src = dict(rows[5]["source_sha256"])
                    src["candidate_math.py"] = "z" * 64
                    rows[5]["source_sha256"] = src
                    # 指纹随之失配，先重算以隔离「混批」这一被测路径
                    fp = {k: rows[5][k] for k in (
                        "data_sha256", "arm", "tag", "split", "model_kind", "art",
                        "adapter_sha256", "adapter_config_sha256", "source_sha256",
                        "template_sha256", "model", "revision", "scoring_version")}
                    fp["n"] = 0
                    rows[5]["run_fingerprint"] = CM.fingerprint(fp)
                write_jsonl(tmp / f"{arm}-{SM.AXIS}.jsonl", rows)
            prereg, shift, s1 = synth_manifests(tmp, rec_sha, 12)
            lock_path = tmp / "010-margin-lock.json"
            argv = ["shift_margin.py", "--scores-dir", str(tmp),
                    "--records", str(rec_path), "--out", str(lock_path),
                    "--prereg", str(prereg), "--shift-manifest", str(shift),
                    "--s1-manifest", str(s1)]
            old = sys.argv
            sys.argv = argv
            try:
                with mock.patch.object(SM, "MARGIN_LOCK", lock_path), \
                        mock.patch.object(SM, "PREREG", prereg), \
                        mock.patch.object(SM, "SHIFT_MANIFEST", shift), \
                        mock.patch.object(SM, "S1_MANIFEST", s1):
                    with self.assertRaises(RuntimeError) as cm_:
                        SM.main()
            finally:
                sys.argv = old
            self.assertIn("source_sha256", str(cm_.exception))

    def test_main_rejects_substituted_s1_manifest(self):
        # R2 P0/P1-1B 反例：替代 009-s1-manifest（hist adapter 换成别的值）。
        # 评分文件仍按原 HIST 身份生成 → 逐臂身份断言必须拒绝。
        def tamper(s1_obj):
            s1_obj["reference_arms"]["hist"]["adapter_sha256"] = "ff" * 32
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rec_path, scores_dir = build_synth(tmp, arm_probs_with_shift)
            with self.assertRaises(RuntimeError) as cm_:
                self.run_main(tmp, rec_path, scores_dir, s1_tamper=tamper)
            self.assertIn("adapter SHA", str(cm_.exception))

    def test_main_rejects_replaced_records_file(self):
        # R2 P3-4 反例①：另一份同 split、同行数但不同 SHA 的 records → 必拒
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rec_path, scores_dir = build_synth(tmp, arm_probs_with_shift)
            other_rows = [raw_rec(i) for i in range(12)]
            other_rows[0]["group_id"] = "alien-family"  # 字节级差异
            other = tmp / "other-records.jsonl"
            write_jsonl(other, other_rows)
            prereg, shift, s1 = synth_manifests(
                tmp, SM.sha_file(rec_path), 12)  # manifest 钉的是原 records SHA
            lock_path = tmp / "010-margin-lock.json"
            argv = ["shift_margin.py", "--scores-dir", str(scores_dir),
                    "--records", str(other), "--out", str(lock_path),
                    "--prereg", str(prereg), "--shift-manifest", str(shift),
                    "--s1-manifest", str(s1)]
            old = sys.argv
            sys.argv = argv
            try:
                with mock.patch.object(SM, "MARGIN_LOCK", lock_path), \
                        mock.patch.object(SM, "PREREG", prereg), \
                        mock.patch.object(SM, "SHIFT_MANIFEST", shift), \
                        mock.patch.object(SM, "S1_MANIFEST", s1):
                    with self.assertRaises(RuntimeError) as cm_:
                        SM.main()
            finally:
                sys.argv = old
            self.assertIn("≠ 010-shift-manifest 冻结", str(cm_.exception))

    def test_main_rejects_broken_prereg_link(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rec_path, scores_dir = build_synth(tmp, arm_probs_with_shift)
            prereg, shift, s1 = synth_manifests(tmp, SM.sha_file(rec_path), 12)
            # 篡改 shift manifest 登记的 prereg SHA → 链断
            data = json.loads(shift.read_text(encoding="utf-8"))
            data["generator"]["inputs"]["preregistration"]["sha256"] = "0" * 64
            shift.write_text(json.dumps(data), encoding="utf-8")
            lock_path = tmp / "010-margin-lock.json"
            argv = ["shift_margin.py", "--scores-dir", str(scores_dir),
                    "--records", str(rec_path), "--out", str(lock_path),
                    "--prereg", str(prereg), "--shift-manifest", str(shift),
                    "--s1-manifest", str(s1)]
            old = sys.argv
            sys.argv = argv
            try:
                with mock.patch.object(SM, "MARGIN_LOCK", lock_path), \
                        mock.patch.object(SM, "PREREG", prereg), \
                        mock.patch.object(SM, "SHIFT_MANIFEST", shift), \
                        mock.patch.object(SM, "S1_MANIFEST", s1):
                    with self.assertRaises(RuntimeError) as cm_:
                        SM.main()
            finally:
                sys.argv = old
            self.assertIn("链断", str(cm_.exception))


if __name__ == "__main__":
    unittest.main()
