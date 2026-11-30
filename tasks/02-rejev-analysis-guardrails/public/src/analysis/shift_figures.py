"""#196 T6 判读图表：确认性 ΔNLL 区间图＋探索性选择性曲线。

输入 shift_analysis 的 analysis.json，输出双格式图（PDF 去时间戳可复现）
＋fig-numbers.json（图上全部关键数字的机器可读登记——图评审规配套：
图上的量必须对得上 numbers 与 analysis.json）。

- fig 1（确认性）：三面板（A′/T1/T2）× 五微调臂 ΔNLL point＋95% CI
  （family-clustered bootstrap）；0 线与 margin 0.02 参考线（t1/t2）。
- fig 2（探索性）：三面板选择性预测曲线（p_max 排序，六臂）。

跑法（仓库根）：
    uv run python src/analysis/shift_figures.py \
        --analysis docs/experiments/exp009-shift-generalization/analysis.json \
        --out docs/experiments/exp009-shift-generalization/figures
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from figure_style import ACCENT, BASELINE, CAT, GRID, INK, INK_2, MUTED, apply  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
TUNED_ARMS = ["hist", "seed42", "seed17", "seed29", "seed41"]
# R1 两谱系交汇 P2：六臂 marker 形状区分（数值并列时被覆盖的臂仍可辨）
ARM_MARKERS = {"base-c0": "x", "hist": "o", "seed42": "s", "seed17": "^",
               "seed29": "D", "seed41": "v"}
ARM_LABELS = {"hist": "hist", "seed42": "seed42", "seed17": "seed17",
              "seed29": "seed29", "seed41": "seed41", "base-c0": "base-c0"}
AXIS_TITLES = {"aprime": "A' (reference)", "t1": "T1 (template lineage)",
               "t2": "T2 (constraint complexity)"}
AXES = ["aprime", "t1", "t2"]


@contextmanager
def _locked(out: Path):
    key = hashlib.sha256(str(out.resolve()).encode()).hexdigest()[:12]
    lock_path = Path(tempfile.gettempdir()) / f"rejev-shift-figures-{key}.lock"
    with open(lock_path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _save(fig, out: Path, stem: str) -> None:
    for suffix, fmt, meta in ((".pdf", "pdf", {"CreationDate": None, "ModDate": None}),
                              (".png", "png", None)):
        target = out / f"{stem}{suffix}"
        fd, tmp_name = tempfile.mkstemp(dir=out, prefix=f".{stem}{suffix}.",
                                        suffix=".tmp")
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            fig.savefig(tmp, format=fmt, metadata=meta)
            os.replace(tmp, target)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    plt.close(fig)


def fig_delta_nll(analysis: dict, out: Path) -> dict:
    """确认性主图：三面板五臂 ΔNLL point＋95% CI；0 线与 margin 参考。"""
    numbers: dict = {}
    fig, axes = plt.subplots(1, 3, figsize=(7.0, 2.9), sharey=True)
    margin = 0.02  # margin lock：五臂全部 floor_0.02（analysis 的 t1_t2_gate 可核）
    for ai, axis in enumerate(AXES):
        ax = axes[ai]
        gate = (analysis["confirmatory"]["aprime_gate"] if axis == "aprime"
                else analysis["confirmatory"]["t1_t2_gate"][axis])
        xs, points, lows, highs = [], [], [], []
        numbers[axis] = {}
        for xi, arm in enumerate(TUNED_ARMS):
            g = gate[arm]
            xs.append(xi)
            points.append(g["point"])
            lows.append(g["point"] - g["ci95"][0])
            highs.append(g["ci95"][1] - g["point"])
            numbers[axis][arm] = {"point": g["point"], "ci95": g["ci95"],
                                  "p975": g["p975"]}
        ax.axhline(0.0, color=BASELINE, linewidth=0.9, zorder=1)
        if axis != "aprime":
            ax.axhline(margin, color=ACCENT, linewidth=0.9, linestyle="--",
                       zorder=1)
            # margin 线与 0 线在全尺度上相距 <0.5%（0.02/4.35 nats）不可分——
            # 右端文字标注指明虚线存在（注记不用 bbox，防遮挡；该区域无数据）
            ax.annotate("margin 0.02", xy=(0.98, margin), xycoords=("axes fraction", "data"),
                        ha="right", va="bottom", fontsize=6.4, color=ACCENT)
            numbers[axis]["margin_ref"] = margin
        ax.errorbar(xs, points, yerr=[lows, highs], fmt="o", markersize=3.6,
                    elinewidth=1.0, capsize=2.4,
                    color=INK_2, ecolor=GRID,
                    markerfacecolor="white", markeredgecolor=INK_2, zorder=3)
        for xi, arm in zip(xs, TUNED_ARMS):
            ax.plot([xi], [gate[arm]["point"]], "o", markersize=3.6,
                    color=CAT[TUNED_ARMS.index(arm)], zorder=4)
        ax.set_xticks(xs)
        ax.set_xticklabels([ARM_LABELS[a] for a in TUNED_ARMS], rotation=38,
                           ha="right")
        ax.set_title(AXIS_TITLES[axis], fontsize=8.5)
        if ai == 0:
            ax.set_ylabel(r"$\Delta$NLL (nats/item; lower is better)")
    axes[0].set_ylim(-3.9, 0.45)
    for ax in axes:
        ax.grid(axis="y", linewidth=0.5, alpha=0.55)
    fig.tight_layout()
    # R1 两谱系交汇 P2：跨轴误读护栏——共轴主动邀请「T2 更深=收益更大」读法，
    # 图内明示各面板 base NLL 基线不同（描述性数字来自 analysis.json
    # descriptive.nll_mean_by_axis[axis]["base-c0"]，判读不可跨轴直接排序）
    nll_ax = analysis["descriptive"]["nll_mean_by_axis"]
    nll = {axis: nll_ax[axis]["base-c0"] for axis in AXES}
    fig.text(0.5, 0.005,
             f"Note: per-panel base NLL differs (A' {nll['aprime']:.2f} / "
             f"T1 {nll['t1']:.2f} / T2 {nll['t2']:.2f}); cross-panel "
             r"$\Delta$NLL depth is not directly comparable",
             ha="center", fontsize=6.2, color=INK_2)
    fig.subplots_adjust(bottom=0.2)
    _save(fig, out, "shift-delta-nll")
    return {"fig_delta_nll": numbers, "base_nll_note": nll}


def fig_selective(analysis: dict, out: Path) -> dict:
    """探索性：三面板选择性预测曲线（p_max 排序，六臂；只报告不选阈值）。"""
    numbers: dict = {}
    fig, axes = plt.subplots(1, 3, figsize=(7.0, 2.7), sharey=True)
    all_arms = ["base-c0"] + TUNED_ARMS
    for ai, axis in enumerate(AXES):
        ax = axes[ai]
        numbers[axis] = {}
        for arm in all_arms:
            s = analysis["exploratory"]["selective"][axis][arm]
            covs = [s[k]["coverage"] for k in sorted(s, reverse=True)]
            accs = [s[k]["accuracy"] for k in sorted(s, reverse=True)]
            is_base = arm == "base-c0"
            # R1 deepseek P2：base 线原色比网格更浅（~1.5:1）——换中灰 MUTED
            # （~3.2:1）保持点线样式；R1 交汇 P2：每臂独立 marker
            ax.plot(covs, accs, marker=ARM_MARKERS[arm], markersize=2.8,
                    linewidth=1.0,
                    color=MUTED if is_base else CAT[TUNED_ARMS.index(arm)],
                    linestyle=":" if is_base else "-",
                    label=ARM_LABELS[arm], zorder=3 if is_base else 4,
                    markerfacecolor="none" if not is_base else None,
                    markeredgewidth=0.8)
            numbers[axis][arm] = {f"{c:.2f}": s[f"{c:.2f}"]["accuracy"]
                                  for c in covs}
        ax.set_title(AXIS_TITLES[axis], fontsize=8.5)
        ax.set_xlabel("Coverage (ranked by p_max)")
        ax.set_xlim(0.45, 1.03)
        if ai == 0:
            ax.set_ylabel("Accuracy")
    # 图例放图外底部一行（面板内 lower-left 会被 base-c0 曲线穿过）
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower center", ncol=6, fontsize=6.8,
               handlelength=1.6, columnspacing=1.2,
               bbox_to_anchor=(0.5, 0.0))
    axes[0].set_ylim(0.40, 1.02)
    for ax in axes:
        ax.grid(axis="y", linewidth=0.5, alpha=0.55)
    fig.tight_layout()
    fig.subplots_adjust(bottom=0.24)  # tight_layout 后再压底部给图外图例让位
    _save(fig, out, "shift-selective")
    return {"fig_selective": numbers}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--analysis", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()
    apply()
    raw = args.analysis.read_bytes()
    analysis = json.loads(raw)
    args.out.mkdir(parents=True, exist_ok=True)
    with _locked(args.out):
        numbers = {"analysis_sha256": hashlib.sha256(raw).hexdigest()}
        numbers.update(fig_delta_nll(analysis, args.out))
        numbers.update(fig_selective(analysis, args.out))
        numbers_path = args.out / "fig-numbers.json"
        fd, tmp_name = tempfile.mkstemp(dir=args.out, prefix=".fig-numbers.",
                                        suffix=".tmp")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            tmp_path.write_text(
                json.dumps(numbers, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
            os.replace(tmp_path, numbers_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
    print(f"wrote 2 figures + fig-numbers.json to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
