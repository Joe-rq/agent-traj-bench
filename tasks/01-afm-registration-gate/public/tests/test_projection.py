"""推演模型测试：G13 回测判据（issue #14 完成标准 3）+ 公式行为面。"""

import pytest

from afm import projection


def test_backtest_g13():
    """回测判据：对 G13 已知点推演误差 < 0.05（issue #14 完成标准 3）。

    实测值出处：alpha A10QZ7wd（首个认可因子）check SELF_CORRELATION = 0.6728，
    见台账 outcomes.checks 与 factors/001_wq-alpha-A10QZ7wd.md。fixture 内嵌
    实测值而非读真库——state/run/ledger.db 是 gitignored 的运行时数据，测试
    不依赖它。参数全部先验默认（不看 G13 结果选定），零循环论证。
    """
    predicted = projection.mix_correlation(0.7, 0.7512)  # G11 实测 SELF_CORR 代入
    assert abs(predicted - 0.6728) < 0.05


def test_mix_reproduces_hypothesis006_table():
    """公式还原六发推演表（hypothesis-006 §二）：三配比 0.73 / 0.696 / 0.65。"""
    rho_g11 = 0.7512
    assert projection.mix_correlation(0.8, rho_g11) == pytest.approx(0.7278, abs=0.001)
    assert projection.mix_correlation(0.7, rho_g11) == pytest.approx(0.6972, abs=0.001)
    assert projection.mix_correlation(0.6, rho_g11) == pytest.approx(0.6512, abs=0.001)


def test_mix_degenerates_to_rho_ac():
    """wB=0 退化：纯主体组件的推演相关 = 实测相关（极限行为正确）。"""
    assert projection.mix_correlation(1.0, 0.7512) == pytest.approx(0.7512)


def test_mix_rejects_out_of_range_weight():
    with pytest.raises(ValueError, match="w_main"):
        projection.mix_correlation(1.5, 0.75)
    with pytest.raises(ValueError, match="w_main"):
        projection.mix_correlation(-0.1, 0.75)


def test_mix_parameter_override_changes_result():
    """参数可覆盖（敏感性检验入口）：ρBC 提高会抬高推演相关。"""
    base = projection.mix_correlation(0.7, 0.7512)
    higher = projection.mix_correlation(0.7, 0.7512, rho_bc=0.4)
    assert higher > base


def test_window_curve_anchor_points():
    """两实测点精确复现且不标外推。"""
    value, extrapolated = projection.window_correlation(63)
    assert value == pytest.approx(0.7512)
    assert not extrapolated
    value, extrapolated = projection.window_correlation(252)
    assert value == pytest.approx(0.9637)
    assert not extrapolated


def test_window_curve_interior_linear():
    """区间内线性：内部点按两点斜率取值（157 = 63 + 94 天）。"""
    slope = (0.9637 - 0.7512) / (252 - 63)
    value, extrapolated = projection.window_correlation(157)
    assert value == pytest.approx(0.7512 + 94 * slope)
    assert not extrapolated


def test_window_curve_extrapolation_flagged():
    """区间外必标外推：17 天窗（六发当年「压到 0.7」的外推判读方向，已证不可信）。"""
    value, extrapolated = projection.window_correlation(17)
    assert extrapolated
    assert value < 0.7512
    # 高端外推涨破 1（荒谬参数）→ loud 拒，不 clamp 掩盖（deepseek 谱系评审）
    with pytest.raises(ValueError, match="外推拒绝"):
        projection.window_correlation(500)
    # 端点外侧近处：外推但不越界，不拒
    value_hi, extrapolated_hi = projection.window_correlation(253)
    assert extrapolated_hi
    assert value_hi <= 1.0


def test_window_rejects_non_positive():
    with pytest.raises(ValueError, match="window"):
        projection.window_correlation(0)
    with pytest.raises(ValueError, match="window"):
        projection.window_correlation(63.0)  # 非整型（bool/float 都拒）


def test_mix_rejects_rho_out_of_domain():
    """ρ 相关域 [-1,1]：超域（如 5.0 的物理不可能值）拒。"""
    with pytest.raises(ValueError, match="rho_ac"):
        projection.mix_correlation(0.7, 5.0)
    with pytest.raises(ValueError, match="rho_ab"):
        projection.mix_correlation(0.7, 0.7512, rho_ab=-1.5)


def test_mix_rejects_degenerate_denominator():
    """ρ_ab=-1 端点退化：分母为零，推演无意义拒。"""
    with pytest.raises(ValueError, match="分母为零"):
        projection.mix_correlation(0.5, 0.7512, rho_ab=-1.0)


def test_mix_joint_domain_rejects_impossible_combination():
    """单个 ρ 合法但组合推出 |corr|>1 → 物理不可能，拒（deepseek 谱系评审）。"""
    with pytest.raises(ValueError, match="参数组合不可行"):
        projection.mix_correlation(0.5, 1.0, rho_ab=0.0, rho_bc=1.0)
    # 合法组合不受影响（G13 回测点）
    assert projection.mix_correlation(0.7, 0.7512) == pytest.approx(0.6972, abs=0.001)
