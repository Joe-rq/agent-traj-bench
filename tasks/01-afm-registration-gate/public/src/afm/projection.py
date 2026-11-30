"""推演模型（issue #14 完成标准 3）：混合稀释公式 + 窗口-相关曲线。

六发实证（issue #11，2026-09-10）人肉推演的显式固化。参数全部先验固定
（出处 hypothesis-006，不看 G13 实测结果选定），对 G13 已知点回测：
推演 0.6972 vs 实测 0.6728，误差 0.0244 < 0.05（判据断言见 tests/test_projection.py）。

推演值永远是预估——不得与实测混写、不得冒充真实验证（intent 红线）。
"""

import math

# 组合相关式参数（出处：_tmp/20260910-issue-11/hypothesis-006.md §二推演表，
# 三配比 0.73/0.696/0.65 反向验证精确复现；等波动假设下）。
RHO_AB_DEFAULT = (
    0.3  # 组件间相关：主体（盈利 yield）与正交源（分歧度）经济维度不同，弱相关
)
RHO_BC_DEFAULT = 0.2  # 正交源与已提交参照池相关：六发推演表的先验假设
SELF_CORR_PLATFORM_LINE = (
    0.7  # WQ 平台 SELF_CORRELATION 拒收线（memory: wq-platform-behavior-map）
)
# 平台三线单一家园（memory: wq-platform-behavior-map §2——LOW_SHARPE/LOW_FITNESS，
# 「过线」= sharpe≥1.25 且 fitness≥1.0 起步）。suggest 判读与未来消费者从此引用。
SHARPE_PLATFORM_LINE = 1.25
FITNESS_PLATFORM_LINE = 1.0

# 窗口-相关曲线两实测点（est_eps/close 族，G11 同表达式）：
# 63 窗 0.7512（G11，alpha E5vV7nom）；252 窗 0.9637（旧仓 880ad1c1，
# 同表达式 industry 版与 #1 subindustry 版的相关）。
_WINDOW_POINTS = ((63, 0.7512), (252, 0.9637))


def mix_correlation(
    w_main: float,
    rho_ac: float,
    rho_ab: float = RHO_AB_DEFAULT,
    rho_bc: float = RHO_BC_DEFAULT,
) -> float:
    """混合稀释推演：corr(wA·A + wB·B, C) = (wA·ρAC + wB·ρBC) / sqrt(wA²+wB²+2wAwB·ρAB)。

    A=主体组件（与参照池 C 的相关 rho_ac，由实测代入——如 G11 的 0.7512），
    B=正交源，wB = 1 - wA。等波动假设。wA=1 时退化为 rho_ac（极限行为正确）。
    """
    if not 0.0 <= w_main <= 1.0:
        raise ValueError(f"w_main 必须在 [0,1]（got {w_main}）")
    for name, value in (("rho_ac", rho_ac), ("rho_ab", rho_ab), ("rho_bc", rho_bc)):
        if not -1.0 <= value <= 1.0:
            raise ValueError(f"{name} 必须在 [-1,1]（got {value}）")
    w_b = 1.0 - w_main
    denominator = math.sqrt(w_main**2 + w_b**2 + 2 * w_main * w_b * rho_ab)
    if denominator == 0.0:
        raise ValueError("分母为零：wA=wB=0 或 ρ_ab=-1 端点退化，推演无意义")
    numerator = w_main * rho_ac + w_b * rho_bc
    value = numerator / denominator
    # 单个 ρ 合法但组合可推出 |corr|>1（如 wA=0.5、ρAC=ρBC=1、ρAB=0）——
    # 物理不可能的相关值，参数组合不可行，loud 拒（deepseek 谱系评审 P2）
    if not -1.0 <= value <= 1.0:
        raise ValueError(
            f"参数组合不可行：推演出 |corr|={value:.4f} > 1"
            f"（w_main={w_main}, ρ_ac={rho_ac}, ρ_ab={rho_ab}, ρ_bc={rho_bc}）"
        )
    return value


def window_correlation(window: int) -> tuple[float, bool]:
    """窗口-相关曲线：两实测点线性插值，返回 (推演值, 是否外推)。

    只有两点，不拟合高阶（诚实优先）。区间 [63, 252] 外是外推——
    六发当年「17 天窗压到 0.7」的外推结论正是被 G1 判读否定的方向
    （ts_rank 短窗对季度数据失去区分度），区间外不可信必须显式标记。
    """
    if type(window) is not int or window <= 0:
        raise ValueError(f"window 必须是正整数（got {window!r}）")
    (w_lo, c_lo), (w_hi, c_hi) = _WINDOW_POINTS
    slope = (c_hi - c_lo) / (w_hi - w_lo)
    extrapolated = window < w_lo or window > w_hi
    value = c_lo + (window - w_lo) * slope
    # 大窗外推会线性涨破 1（如 1000 窗 → 1.8）——荒谬参数 loud 拒，不 clamp
    # 掩盖（clamp 后对 0.7 线判「过」会误导设计）
    if not -1.0 <= value <= 1.0:
        raise ValueError(
            f"窗口 {window} 外推出 |corr|={value:.4f} > 1——参数荒谬，外推拒绝"
        )
    return value, extrapolated
