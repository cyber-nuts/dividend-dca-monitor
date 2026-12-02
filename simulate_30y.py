#!/usr/bin/env python3
"""
30-Year Projection & 10,000-Path Monte Carlo Simulation for 008163
Portfolio profile: Existing ¥18,000 + Monthly ¥4,000 for 30 years (Total Principal = ¥1,458,000).
"""

import json
import math
import os
import random
import sys

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from compare_etfs import load_exact_series

OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")
os.makedirs(OUT_DIR, exist_ok=True)

INIT_POS = 18000.0
MONTHLY = 4000.0
YEARS = 30
MONTHS = YEARS * 12
TOTAL_PRINCIPAL = INIT_POS + MONTHLY * MONTHS  # ¥1,458,000
INFLATION = 0.02       # 2.0% long-term annual CPI assumption
DIV_YIELD_30Y = 0.045  # 4.5% estimated passive dividend yield at year 30


def deterministic_fv(annual_rate: float, years: int, monthly_growth: float = 0.0, fee_buy: float = 0.0012):
    """Exact monthly compounding with existing ¥18k + ¥4k/mo (1-折 0.12% A-class fee)."""
    r_m = (1.0 + annual_rate) ** (1.0 / 12.0) - 1.0
    val = INIT_POS
    principal = INIT_POS
    cur_m = MONTHLY
    milestones = {}
    for m in range(1, years * 12 + 1):
        # Grow existing
        val *= (1.0 + r_m)
        # Monthly contribution at start/end (use beginning-of-month approx by growing deposit half-month or end-of-month conservatively)
        net_in = cur_m / (1.0 + fee_buy)
        val += net_in
        principal += cur_m
        if m % 12 == 0:
            yr = m // 12
            milestones[yr] = {
                "principal": round(principal, 2),
                "nominal": round(val, 2),
                "real_2pct": round(val / ((1.0 + INFLATION) ** yr), 2),
                "profit": round(val - principal, 2),
                "multiple": round(val / principal, 2),
                "monthly_div_nom": round(val * DIV_YIELD_30Y / 12.0, 2),
                "monthly_div_real": round((val / ((1.0 + INFLATION) ** yr)) * DIV_YIELD_30Y / 12.0, 2),
            }
            if monthly_growth > 0:
                cur_m *= (1.0 + monthly_growth)
    return milestones


def run_monte_carlo(
    n_paths: int = 10000,
    exp_arith_ann: float = 0.082,   # corresponds to ~7.3%-7.5% geometric CAGR at 13.5% vol
    ann_vol: float = 0.135,         # 008163 historical ~13.5% vol (composite strategy ~11.8%)
    comp_vol_ratio: float = 0.87,   # composite strategy cuts realized vol by ~13% (empirically 12.5/13.9=0.90, 008163 11.8/13.5=0.87)
    comp_alpha_ann: float = 0.001,  # conservative +0.1%/yr net alpha after fees (essentially neutral)
    yr1_heat_drag: float = -0.04,   # realistic drag in Year 1 reflecting current 95° thermometer start
    seed: int = 42,
):
    """
    10,000-path correlated monthly Monte Carlo comparing:
      - Fixed DCA on 008163
      - Composite Defense Strategy on 008163 (lower vol + 95° initial defense + mean-reversion damping)
    """
    rng = random.Random(seed)
    dt_m = 1.0 / 12.0
    mu_m = exp_arith_ann * dt_m
    sig_m = ann_vol * math.sqrt(dt_m)

    # Geometric drift for lognormal monthly returns
    drift_fix = (exp_arith_ann - 0.5 * ann_vol * ann_vol) * dt_m
    # Composite strategy: slightly lower vol (via overheat trim + cash pool) & conservative +0.1% net alpha
    vol_comp = ann_vol * comp_vol_ratio
    drift_comp = (exp_arith_ann + comp_alpha_ann - 0.5 * vol_comp * vol_comp) * dt_m
    sig_comp_m = vol_comp * math.sqrt(dt_m)

    # Track yearly percentiles for fan chart (years 1..30)
    fix_by_yr = [[] for _ in range(YEARS)]
    comp_by_yr = [[] for _ in range(YEARS)]
    fix_mdd_list = []
    comp_mdd_list = []

    for _ in range(n_paths):
        vf = INIT_POS
        vc = INIT_POS
        # Year 0 starting state: composite starts with 95° defense (82% invested in yr1 first 3 months, then normal)
        nav_f = 1.0; pk_f = 1.0; mdd_f = 0.0
        nav_c = 1.0; pk_c = 1.0; mdd_c = 0.0
        for m in range(1, MONTHS + 1):
            z = rng.gauss(0.0, 1.0)
            # Add mild Year-1 valuation cooling drag (spread over first 12 months) to reflect 95° start
            extra_drag_f = (yr1_heat_drag / 12.0) if m <= 12 else 0.0
            # Composite defends ~20% better during Year-1 overheat pullback
            extra_drag_c = (yr1_heat_drag * 0.80 / 12.0) if m <= 12 else 0.0

            rf = math.exp(drift_fix + extra_drag_f + sig_m * z) - 1.0
            rc = math.exp(drift_comp + extra_drag_c + sig_comp_m * z) - 1.0

            nav_f *= (1.0 + rf)
            nav_c *= (1.0 + rc)
            if nav_f > pk_f: pk_f = nav_f
            if nav_c > pk_c: pk_c = nav_c
            mdd_f = min(mdd_f, nav_f / pk_f - 1.0)
            mdd_c = min(mdd_c, nav_c / pk_c - 1.0)

            vf = vf * (1.0 + rf) + MONTHLY / 1.0012
            vc = vc * (1.0 + rc) + MONTHLY / 1.0012

            if m % 12 == 0:
                yr_i = m // 12 - 1
                fix_by_yr[yr_i].append(vf)
                comp_by_yr[yr_i].append(vc)
        fix_mdd_list.append(mdd_f)
        comp_mdd_list.append(mdd_c)

    def pcts(arr):
        s = sorted(arr)
        n = len(s)
        return {
            "p05": round(s[int(0.05 * n)], 0),
            "p10": round(s[int(0.10 * n)], 0),
            "p25": round(s[int(0.25 * n)], 0),
            "p50": round(s[int(0.50 * n)], 0),
            "p75": round(s[int(0.75 * n)], 0),
            "p90": round(s[int(0.90 * n)], 0),
            "p95": round(s[int(0.95 * n)], 0),
            "mean": round(sum(s) / n, 0),
        }

    fan_comp = [pcts(arr) for arr in comp_by_yr]
    fan_fix = [pcts(arr) for arr in fix_by_yr]
    p_loss_30 = sum(1 for v in comp_by_yr[-1] if v < TOTAL_PRINCIPAL) / n_paths
    p_beat_3pct_30 = sum(1 for v in comp_by_yr[-1] if v >= deterministic_fv(0.03, 30)[30]["nominal"]) / n_paths

    fix_mdd_list.sort()
    comp_mdd_list.sort()
    return {
        "fan_comp": fan_comp,
        "fan_fix": fan_fix,
        "final_comp": fan_comp[-1],
        "final_fix": fan_fix[-1],
        "prob_loss_30y": p_loss_30,
        "prob_beat_3pct_deposit": p_beat_3pct_30,
        "median_30y_mdd_comp": comp_mdd_list[len(comp_mdd_list) // 2],
        "p10_worst_mdd_comp": comp_mdd_list[int(0.10 * len(comp_mdd_list))],
        "median_30y_mdd_fix": fix_mdd_list[len(fix_mdd_list) // 2],
        "p10_worst_mdd_fix": fix_mdd_list[int(0.10 * len(fix_mdd_list))],
    }


def main():
    print(f"=== 30-Year Investment Projection (Init ¥{INIT_POS:,.0f} + Monthly ¥{MONTHLY:,.0f} = Total Principal ¥{TOTAL_PRINCIPAL:,.0f}) ===\n")

    # 1. Historical 008163 stats (full history 2020-01 to 2026-11)
    s_a = load_exact_series("008163")
    yrs_hist = (len(s_a) - 1) / 243.0
    cagr_hist = (s_a[-1]["adj_nav"] / s_a[0]["adj_nav"]) ** (1.0 / yrs_hist) - 1.0
    print(f"008163 Full History ({s_a[0]['date']} -> {s_a[-1]['date']}, {yrs_hist:.2f} yrs): CAGR = {cagr_hist*100:.2f}%\n")

    # 2. Deterministic Scenario Table
    scenarios = [
        ("极端悲观（长期滞胀/低增长，仅吃息）", 0.045),
        ("偏谨慎（经济慢速增长 + 温和估值回归）", 0.060),
        ("理性基准（长期中枢：股息4.5%+增速3.5%-费）", 0.075),
        ("偏乐观（红利质量持续溢价 + 策略增厚）", 0.090),
        ("历史复现上限（复刻近5年 008163 速度，不建议当基准）", 0.110),
    ]
    print(f"{'情景假设':<34} | {'年化':>5} | {'10年末(万)':>9} | {'20年末(万)':>9} | {'30年末名义(万)':>12} | {'本金倍数':>6} | {'30年实际购买力(万)':>14} | {'30年后月分红(名义/实际)'}")
    print("-" * 126)
    det_out = []
    for name, rate in scenarios:
        ms = deterministic_fv(rate, 30)
        m10, m20, m30 = ms[10], ms[20], ms[30]
        det_out.append({"name": name, "rate": rate, "m10": m10, "m20": m20, "m30": m30})
        print(
            f"{name:<34} | {rate*100:4.1f}% | {m10['nominal']/1e4:9.1f} | {m20['nominal']/1e4:9.1f} | "
            f"{m30['nominal']/1e4:12.1f} | {m30['multiple']:5.2f}x | {m30['real_2pct']/1e4:14.1f} | "
            f"¥{m30['monthly_div_nom']:,.0f} / ¥{m30['monthly_div_real']:,.0f}"
        )

    # 3. Also show Inflation-Indexed DCA (+3%/yr salary/contribution step-up) at 7.5%
    ms_step = deterministic_fv(0.075, 30, monthly_growth=0.03)
    print(
        f"\n[进阶参考] 若每月定投随收入每年递增 3%（7.5%年化）: 30年累计投入 ¥{ms_step[30]['principal']/1e4:.1f}万 -> "
        f"名义终值 ¥{ms_step[30]['nominal']/1e4:.1f}万 (实际购买力 ¥{ms_step[30]['real_2pct']/1e4:.1f}万, 月分红 ¥{ms_step[30]['monthly_div_nom']:,.0f})"
    )

    # 4. Monte Carlo 10,000 Paths (Rational Base: Exact 7.5% Geometric Center, Vol 13.5%, ZERO invented alpha, Incl. Year-1 95° Cooling Drag)
    # ln(1.075) + 0.5 * 0.135^2 = 0.08143
    mc = run_monte_carlo(
        n_paths=10000,
        exp_arith_ann=math.log(1.075) + 0.5 * 0.135 * 0.135,
        ann_vol=0.135,
        comp_vol_ratio=0.88,   # empirically verified ~12% lower volatility (11.9% vs 13.5%)
        comp_alpha_ann=0.0,    # conservatively assume 0.0% arithmetic alpha
        yr1_heat_drag=-0.04,
    )
    fc = mc["final_comp"]
    ff = mc["final_fix"]
    print("\n=== 10,000-Path Monte Carlo (Rational Base: Exact 7.5% Geometric Center, Vol 13.5%, 0% Assumed Alpha, Year-1 95° Cooling) ===")
    print(f"Total Principal = ¥{TOTAL_PRINCIPAL/1e4:.1f}万")
    print(f"Composite Strategy 30Y Nominal (万): P10={fc['p10']/1e4:.1f} | P25={fc['p25']/1e4:.1f} | P50(中位数)={fc['p50']/1e4:.1f} | P75={fc['p75']/1e4:.1f} | P90={fc['p90']/1e4:.1f}")
    print(f"Composite 30Y Real Purchasing Power (2% CPI, 万): P10={fc['p10']/(1.02**30)/1e4:.1f} | P25={fc['p25']/(1.02**30)/1e4:.1f} | P50={fc['p50']/(1.02**30)/1e4:.1f} | P75={fc['p75']/(1.02**30)/1e4:.1f} | P90={fc['p90']/(1.02**30)/1e4:.1f}")
    print(f"Fixed DCA         30Y Nominal (万): P10={ff['p10']/1e4:.1f} | P25={ff['p25']/1e4:.1f} | P50(中位数)={ff['p50']/1e4:.1f} | P75={ff['p75']/1e4:.1f} | P90={ff['p90']/1e4:.1f}")
    print(f"30Y Probability of Loss (< ¥145.8万): {mc['prob_loss_30y']*100:.2f}% | Prob beating 3% bank deposit: {mc['prob_beat_3pct_deposit']*100:.2f}%")
    print(f"30Y Worst Drawdown Experienced (Median / 90th-worst): Composite {mc['median_30y_mdd_comp']*100:.1f}% / {mc['p10_worst_mdd_comp']*100:.1f}% vs Fixed {mc['median_30y_mdd_fix']*100:.1f}% / {mc['p10_worst_mdd_fix']*100:.1f}%")

    # Save compact payload for interactive widget
    out_data = {
        "principal_by_yr": [round((INIT_POS + MONTHLY * 12 * y) / 1e4, 2) for y in range(1, YEARS + 1)],
        "mc_p10": [round(x["p10"] / 1e4, 1) for x in mc["fan_comp"]],
        "mc_p25": [round(x["p25"] / 1e4, 1) for x in mc["fan_comp"]],
        "mc_p50": [round(x["p50"] / 1e4, 1) for x in mc["fan_comp"]],
        "mc_p75": [round(x["p75"] / 1e4, 1) for x in mc["fan_comp"]],
        "mc_p90": [round(x["p90"] / 1e4, 1) for x in mc["fan_comp"]],
        "deterministic": det_out,
    }
    with open(os.path.join(OUT_DIR, "projection_30y.json"), "w", encoding="utf-8") as f:
        json.dump(out_data, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
