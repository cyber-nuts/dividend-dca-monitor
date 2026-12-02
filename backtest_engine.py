#!/usr/bin/env python3
"""
Multi-Horizon DCA Composite Strategy Backtest Engine for Dividend ETFs.
Strictly zero lookahead bias: Day t decisions use indicators computed through Day t-1 close.

Strategy: "红利定投三层复合策略" (Core Dividend Anchor + Overheat Trim/Dip Reload + Trend Pacing/Vol Brake)
"""

import datetime as dt
import json
import math
import os
import sys

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from compare_etfs import load_exact_series, subtract_months

OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")
os.makedirs(OUT_DIR, exist_ok=True)

RF_ANNUAL = 0.02          # 2.0% annualized cash-pool yield (money-market / short bond proxy)
FEE_RATE = 0.0003         # 0.03% one-way commission + slippage (conservative for A-share ETFs)
MONTHLY_BUDGET = 10000.0  # ¥10,000 fixed monthly DCA budget


def precompute_indicators(series):
    """Precompute strictly causal indicators on full history before slicing any window."""
    n = len(series)
    prices = [x["adj_nav"] for x in series]
    rets = [0.0] + [prices[i] / prices[i - 1] - 1.0 for i in range(1, n)]

    enriched = []
    for i in range(n):
        row = dict(series[i])
        row["daily_ret"] = rets[i]
        for w in (20, 60, 120, 250):
            if i >= w - 1:
                ma = sum(prices[i - w + 1 : i + 1]) / w
                row[f"ma{w}"] = ma
                row[f"bias{w}"] = prices[i] / ma - 1.0
            else:
                row[f"ma{w}"] = None
                row[f"bias{w}"] = None

        if i >= 20:
            r20 = rets[i - 19 : i + 1]
            m20 = sum(r20) / 20.0
            v20 = sum((r - m20) ** 2 for r in r20) / 19.0
            row["vol20"] = math.sqrt(v20 * 243.0)
        else:
            row["vol20"] = None

        enriched.append(row)
    return enriched


def classify_regime_composite(ind):
    """
    Classify strictly causal (t-1) market state for the Three-Layer Dividend DCA Strategy.
    Returns: (action_mode, target_weight_or_dca_frac, regime_label)

    Key Mechanical Hygiene Rules:
      1. SELL (trim) ONLY happens in genuine Overheat / High-Vol Blow-Off states.
         NEVER sell existing shares in a downtrend or low price!
      2. BUY-BACK / RELOAD ONLY happens once price cools to/below MA20 (or deep dip),
         with strict hysteresis (never chase-buy while still overheated!).
      3. TREND PACING in persistent bear legs (MA20 < MA60 and Price < MA120, not yet deeply oversold)
         ONLY slows new monthly DCA to 50% (preserving dry powder), NEVER trims existing shares.
    """
    b20 = ind["bias20"]
    b60 = ind["bias60"]
    ma20 = ind["ma20"]
    ma60 = ind["ma60"]
    ma120 = ind["ma120"]
    vol20 = ind["vol20"]
    price = ind["adj_nav"]

    if b20 is None or b60 is None:
        return "NORMAL_BUY", 1.00, "init"

    high_vol_surge = (vol20 is not None and vol20 > 0.20 and b20 >= 0.02)

    # 1. Extreme Overheat or High-Vol Blow-Off Top -> Trim down to 60% core floor, pause DCA chasing
    if b20 >= 0.045 or b60 >= 0.085 or high_vol_surge:
        label = "high_vol_top_trim" if high_vol_surge else "extreme_overheat_trim"
        return "TRIM_ONLY", 0.60, label

    # 2. Moderate Overheat -> Trim down to 75%, pause DCA chasing (park monthly cash in MMF pool)
    if b20 >= 0.030 or b60 >= 0.055:
        return "TRIM_ONLY", 0.75, "moderate_overheat_trim"

    # 3. Hysteresis Cooling Buffer (+1.0% < Bias20 < +3.0% and Bias60 > +2.5%):
    #    Do NOT trim further, but also do NOT chase-buy cached dry powder back at elevated levels.
    #    On monthly DCA day, invest 50% of fresh budget and park 50% in cash pool.
    if b20 > 0.010 and b60 > 0.025:
        return "HOLD_WARM", 0.50, "warm_hysteresis"

    # 4. Deep Dip / Capitulation Zone -> Ignore bear trend, aggressively deploy 100% (cash pool + DCA)
    if b20 <= -0.025 or b60 <= -0.040:
        return "RELOAD_FULL", 1.00, "deep_dip_reload"

    # 5. Persistent Bear Leg Pacing (MA20 < MA60 and Price < MA120, not yet deeply oversold):
    #    NEVER sell existing shares; pace fresh monthly DCA at 50% to build dry powder for deeper dips.
    if ma20 is not None and ma60 is not None and ma120 is not None:
        if ma20 < ma60 and price < ma120:
            return "PACE_DCA", 0.50, "downtrend_pace"

    # 6. Pullback / Normal Value Zone (Bias20 <= +1.0% or cooled off in uptrend):
    #    Reload cash pool + deploy full monthly DCA to 100% invested!
    if b20 <= 0.005:
        return "RELOAD_FULL", 1.00, "pullback_reload"

    return "NORMAL_BUY", 1.00, "normal_core"


def classify_fixed_dca(_ind):
    return "FIXED_DCA", 1.00, "fixed_dca"


def classify_buy_only_smart_dca(ind):
    """Ablation: Same overheat pause & dip reload, but NEVER sells existing ETF shares."""
    mode, param, label = classify_regime_composite(ind)
    if mode == "TRIM_ONLY":
        return "PAUSE_BUY", 0.0, label + "_nosell"
    return mode, param, label


def classify_naive_trend(ind):
    """Ablation: Textbook MA60 trend-following (100% above MA60, cut to 50% below MA60)."""
    if ind["ma60"] is None:
        return "RELOAD_FULL", 1.00, "init"
    if ind["adj_nav"] >= ind["ma60"]:
        return "RELOAD_FULL", 1.00, "above_ma60"
    return "TRIM_ONLY", 0.50, "below_ma60_cut"


def solve_xirr(cashflows):
    """Compute exact XIRR using bisection on annualized NPV = 0."""
    if len(cashflows) < 2:
        return None
    d0 = cashflows[0][0]
    days = [(d - d0).days / 365.25 for d, _ in cashflows]
    if days[-1] <= 0.05:
        return None
    amounts = [a for _, a in cashflows]

    def npv(rate):
        return sum(a / ((1.0 + rate) ** t) for a, t in zip(amounts, days))

    lo, hi = -0.95, 5.0
    f_lo, f_hi = npv(lo), npv(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(100):
        mid = 0.5 * (lo + hi)
        f_mid = npv(mid)
        if abs(f_mid) < 1e-8:
            return mid
        if f_lo * f_mid <= 0:
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
    return 0.5 * (lo + hi)


def run_dca_backtest(
    full_enriched,
    start_date: str,
    end_date: str,
    classifier_fn,
    rebalance_band: float = 0.08,
    min_rebal_gap_days: int = 5,
    rf_annual: float = RF_ANNUAL,
    fee_rate: float = FEE_RATE,
):
    """
    Run daily-resolution DCA backtest over [start_date, end_date].
    Decisions on day idx strictly read full_enriched[idx - 1] (zero lookahead).
    """
    idxs = [i for i, r in enumerate(full_enriched) if start_date <= r["date"] <= end_date]
    if len(idxs) < 2:
        return None

    shares = 0.0
    cash = 0.0
    total_invested = 0.0
    total_fees = 0.0
    trade_count = 0
    rebal_sells = 0
    rebal_buys = 0

    port_nav = 1.0
    port_units = 0.0
    last_rebal_pos = -999
    seen_months = set()

    cashflows = []
    daily_log = []
    weights_history = []
    trade_events = []

    for pos, idx in enumerate(idxs):
        row = full_enriched[idx]
        prev_ind = full_enriched[idx - 1] if idx > 0 else row
        d_str = row["date"]
        d_obj = dt.date.fromisoformat(d_str)
        price = row["adj_nav"]

        # 1. Accrue 1 day of money-market interest on existing cash
        if pos > 0 and cash > 0:
            cash *= 1.0 + rf_annual / 243.0

        # 2. Mark-to-market before external deposit
        if port_units > 0:
            val_before = shares * price + cash
            port_nav = val_before / port_units

        # 3. Monthly deposit on first trading day of each calendar month inside window
        ym = d_str[:7]
        is_dca_day = False
        if ym not in seen_months:
            seen_months.add(ym)
            is_dca_day = True
            cash += MONTHLY_BUDGET
            total_invested += MONTHLY_BUDGET
            port_units += MONTHLY_BUDGET / port_nav
            cashflows.append((d_obj, -MONTHLY_BUDGET))

        # 4. Strictly causal regime classification from t-1 close
        mode, param, regime = classifier_fn(prev_ind)

        total_val = shares * price + cash
        cur_etf_val = shares * price
        cur_w = cur_etf_val / total_val if total_val > 0 else 0.0

        action = "HOLD"
        buy_gross = 0.0
        sell_gross = 0.0

        if mode == "FIXED_DCA":
            if is_dca_day and cash > 1.0:
                buy_gross = cash
                action = "DCA_BUY"

        elif mode == "TRIM_ONLY":
            # Overheated (or naive trend cut): NEVER buy; only trim if cur_w exceeds target by band
            tgt_w = param
            if cur_w - tgt_w >= rebalance_band and (pos - last_rebal_pos) >= min_rebal_gap_days:
                sell_gross = cur_etf_val - total_val * tgt_w
                action = "OVERHEAT_TRIM"
                last_rebal_pos = pos
            elif is_dca_day and cur_w == 0.0:
                # Very first day of backtest if window starts overheated: establish core floor position
                buy_gross = cash * tgt_w
                action = "INIT_CORE"

        elif mode == "PAUSE_BUY":
            # Buy-only smart DCA in overheat: keep fresh cash in pool; if very first day, build 60% core
            if is_dca_day and cur_w == 0.0:
                buy_gross = cash * 0.60
                action = "INIT_CORE"

        elif mode in ("HOLD_WARM", "PACE_DCA"):
            # Warm hysteresis or persistent bear pacing: NEVER sell; invest `param` (50%) of fresh monthly budget
            if is_dca_day and cash > 10.0:
                buy_gross = min(cash, MONTHLY_BUDGET * param)
                action = "PACE_BUY"

        elif mode == "RELOAD_FULL":
            # Pullback or deep dip: deploy ALL cash (both monthly DCA + accumulated dry powder) to 100%
            if cash > 10.0:
                if is_dca_day or (1.0 - cur_w >= rebalance_band and (pos - last_rebal_pos) >= min_rebal_gap_days):
                    buy_gross = cash
                    action = "DCA_RELOAD" if is_dca_day else "DIP_RELOAD"
                    if not is_dca_day:
                        last_rebal_pos = pos

        elif mode == "NORMAL_BUY":
            # Normal neutral day: deploy fresh monthly DCA fully
            if is_dca_day and cash > 10.0:
                buy_gross = cash
                action = "DCA_BUY"

        # 5. Execute trade with conservative commission + slippage
        if buy_gross > 10.0 and cash >= 10.0:
            buy_gross = min(buy_gross, cash)
            fee = buy_gross * fee_rate
            buy_net = buy_gross - fee
            shares += buy_net / price
            cash -= buy_gross
            total_fees += fee
            trade_count += 1
            rebal_buys += 1
            if action in ("DIP_RELOAD", "OVERHEAT_TRIM"):
                trade_events.append((d_str, action, round(buy_gross, 0), regime))
        elif sell_gross > 10.0 and shares > 0:
            sell_gross = min(sell_gross, cur_etf_val)
            sell_shares = sell_gross / price
            fee = sell_gross * fee_rate
            shares -= sell_shares
            cash += sell_gross - fee
            total_fees += fee
            trade_count += 1
            rebal_sells += 1
            trade_events.append((d_str, action, round(sell_gross, 0), regime))
        else:
            action = "HOLD"

        # 6. Post-trade valuation & unitized NAV update
        total_val_after = shares * price + cash
        port_nav = total_val_after / port_units
        actual_w = (shares * price) / total_val_after if total_val_after > 0 else 0.0
        weights_history.append(actual_w)

        daily_log.append({
            "date": d_str,
            "price": price,
            "total_val": total_val_after,
            "invested": total_invested,
            "profit": total_val_after - total_invested,
            "roi": (total_val_after / total_invested - 1.0) if total_invested > 0 else 0.0,
            "port_nav": port_nav,
            "weight": actual_w,
            "regime": regime,
            "action": action,
        })

    # Compute Summary Metrics
    final_val = daily_log[-1]["total_val"]
    roi = final_val / total_invested - 1.0
    twr_ret = daily_log[-1]["port_nav"] / daily_log[0]["port_nav"] - 1.0

    d_start_obj = dt.date.fromisoformat(daily_log[0]["date"])
    d_end_obj = dt.date.fromisoformat(daily_log[-1]["date"])
    years = (d_end_obj - d_start_obj).days / 365.25
    twr_cagr = (1.0 + twr_ret) ** (1.0 / years) - 1.0 if years >= 0.45 else None

    cashflows_end = cashflows + [(d_end_obj, final_val)]
    xirr = solve_xirr(cashflows_end) if years >= 0.45 else None

    navs = [x["port_nav"] for x in daily_log]
    nav_rets = [navs[i] / navs[i - 1] - 1.0 for i in range(1, len(navs))]
    mean_r = sum(nav_rets) / len(nav_rets)
    var_r = sum((r - mean_r) ** 2 for r in nav_rets) / max(len(nav_rets) - 1, 1)
    vol_ann = math.sqrt(var_r * 243.0)

    rf_daily = RF_ANNUAL / 243.0
    ex = [r - rf_daily for r in nav_rets]
    m_ex = sum(ex) / len(ex)
    s_ex = math.sqrt(sum((r - m_ex) ** 2 for r in ex) / max(len(ex) - 1, 1))
    sharpe = (m_ex / s_ex) * math.sqrt(243.0) if s_ex > 0 else 0.0

    downside = [min(0.0, r - rf_daily) for r in nav_rets]
    down_dev = math.sqrt(sum(d * d for d in downside) / len(downside)) * math.sqrt(243.0)
    sortino = ((twr_cagr - RF_ANNUAL) / down_dev) if (twr_cagr is not None and down_dev > 0) else None

    peak = navs[0]
    mdd = 0.0
    peak_d = daily_log[0]["date"]
    mdd_pk, mdd_tr = peak_d, peak_d
    for x in daily_log:
        if x["port_nav"] >= peak:
            peak = x["port_nav"]
            peak_d = x["date"]
        else:
            dd = x["port_nav"] / peak - 1.0
            if dd < mdd:
                mdd = dd
                mdd_pk, mdd_tr = peak_d, x["date"]

    worst_roi = min(x["roi"] for x in daily_log)
    calmar = (twr_cagr / abs(mdd)) if (twr_cagr is not None and mdd < 0) else None
    avg_weight = sum(weights_history) / len(weights_history)

    return {
        "start_date": daily_log[0]["date"],
        "end_date": daily_log[-1]["date"],
        "months_contributed": len(seen_months),
        "total_invested": round(total_invested, 2),
        "final_val": round(final_val, 2),
        "net_profit": round(final_val - total_invested, 2),
        "roi": roi,
        "xirr": xirr,
        "twr_ret": twr_ret,
        "twr_cagr": twr_cagr,
        "vol_ann": vol_ann,
        "sharpe": sharpe,
        "sortino": sortino,
        "mdd": mdd,
        "mdd_period": f"{mdd_pk}~{mdd_tr}",
        "worst_roi": worst_roi,
        "calmar": calmar,
        "avg_weight": avg_weight,
        "trade_count": trade_count,
        "rebal_buys": rebal_buys,
        "rebal_sells": rebal_sells,
        "total_fees": round(total_fees, 2),
        "non_dca_events": len(trade_events),
        "sample_events": trade_events[-12:],
        "daily_log": daily_log,
    }


def main():
    windows = [
        ("1M", 1), ("3M", 3), ("6M", 6),
        ("1Y", 12), ("2Y", 24), ("3Y", 36), ("4Y", 48), ("5Y", 60),
    ]

    all_output = {}

    for code in ["515450", "512890", "515080"]:
        raw_series = load_exact_series(code)
        enriched = precompute_indicators(raw_series)
        end_date = enriched[-1]["date"]

        print(f"\n{'='*116}")
        print(f"BACKTEST RESULTS FOR {code} (End Date: {end_date}, Monthly DCA = ¥{MONTHLY_BUDGET:,.0f}, Fee = {FEE_RATE*100:.2f}%, MMF = {RF_ANNUAL*100:.1f}%)")
        print(f"{'='*116}")
        print(
            f"{'Horizon':<6} {'Start':<10} {'Invested':>8} | "
            f"{'Comp ROI':>8} {'Fix ROI':>8} {'Alpha':>7} | "
            f"{'Comp XIRR':>9} {'Fix XIRR':>8} | "
            f"{'Comp MDD':>8} {'Fix MDD':>8} | "
            f"{'Comp Shp':>8} {'Fix Shp':>7} | {'AvgW':>5} {'Trd':>3}"
        )
        print("-" * 116)

        etf_res = {"horizons": {}, "ablation_5y": {}, "rolling_1y": {}, "rolling_2y": {}, "rolling_3y": {}}

        for label, mo in windows:
            cutoff = subtract_months(end_date, mo)
            start_d = next(r["date"] for r in enriched if r["date"] > cutoff)

            res_comp = run_dca_backtest(enriched, start_d, end_date, classify_regime_composite)
            res_fix = run_dca_backtest(enriched, start_d, end_date, classify_fixed_dca)
            res_buyonly = run_dca_backtest(enriched, start_d, end_date, classify_buy_only_smart_dca)
            res_trend = run_dca_backtest(enriched, start_d, end_date, classify_naive_trend)

            alpha = res_comp["roi"] - res_fix["roi"]
            cx = f"{res_comp['xirr']*100:+8.2f}%" if res_comp["xirr"] is not None else "      N/A"
            fx = f"{res_fix['xirr']*100:+7.2f}%" if res_fix["xirr"] is not None else "     N/A"
            print(
                f"{label:<6} {start_d:<10} {res_comp['total_invested']:>8,.0f} | "
                f"{res_comp['roi']*100:+7.2f}% {res_fix['roi']*100:+7.2f}% {alpha*100:+6.2f}% | "
                f"{cx} {fx} | "
                f"{res_comp['mdd']*100:7.2f}% {res_fix['mdd']*100:7.2f}% | "
                f"{res_comp['sharpe']:+8.2f} {res_fix['sharpe']:+7.2f} | "
                f"{res_comp['avg_weight']*100:4.0f}% {res_comp['trade_count']:>3d}"
            )

            def slim(d):
                return {k: v for k, v in d.items() if k != "daily_log"}

            etf_res["horizons"][label] = {
                "composite": slim(res_comp),
                "fixed_dca": slim(res_fix),
                "buy_only_smart_dca": slim(res_buyonly),
                "naive_trend_dca": slim(res_trend),
            }
            if label == "5Y":
                etf_res["ablation_5y"] = {
                    "composite": slim(res_comp),
                    "fixed_dca": slim(res_fix),
                    "buy_only_smart_dca": slim(res_buyonly),
                    "naive_trend_dca": slim(res_trend),
                }
                if code == "515450":
                    with open(os.path.join(OUT_DIR, "515450_5y_curves.json"), "w", encoding="utf-8") as f:
                        json.dump({
                            "composite": res_comp["daily_log"],
                            "fixed_dca": res_fix["daily_log"],
                            "buy_only_smart_dca": res_buyonly["daily_log"],
                            "naive_trend_dca": res_trend["daily_log"],
                        }, f, ensure_ascii=False)

        print(f"\n  [5Y Ablation for {code}]")
        for sname, sres in etf_res["ablation_5y"].items():
            print(
                f"    {sname:<20}: Final=¥{sres['final_val']:>10,.0f} | ROI={sres['roi']*100:+6.2f}% | "
                f"XIRR={sres['xirr']*100:+6.2f}% | TWR={sres['twr_ret']*100:+6.2f}% | "
                f"MDD={sres['mdd']*100:6.2f}% | Vol={sres['vol_ann']*100:5.2f}% | Sharpe={sres['sharpe']:+.2f} | "
                f"Calmar={sres['calmar']:.2f} | AvgW={sres['avg_weight']*100:4.1f}% | "
                f"Trades={sres['trade_count']} (B:{sres['rebal_buys']}/S:{sres['rebal_sells']}) | Fees=¥{sres['total_fees']:.0f}"
            )

        # Rolling start-date robustness test
        start_5y = subtract_months(end_date, 60)
        month_starts = []
        seen = set()
        for r in enriched:
            if r["date"] > start_5y:
                ym = r["date"][:7]
                if ym not in seen:
                    seen.add(ym)
                    month_starts.append(r["date"])

        for rlabel, rmo in [("rolling_1y", 12), ("rolling_2y", 24), ("rolling_3y", 36)]:
            comp_beats_roi = 0
            comp_beats_mdd = 0
            comp_beats_shp = 0
            comp_pos = 0
            fix_pos = 0
            roi_diffs = []
            mdd_diffs = []
            shp_diffs = []
            n_win = 0
            for idx_m in range(len(month_starts) - rmo):
                sd = month_starts[idx_m]
                ed = month_starts[idx_m + rmo]
                rc = run_dca_backtest(enriched, sd, ed, classify_regime_composite)
                rf = run_dca_backtest(enriched, sd, ed, classify_fixed_dca)
                if rc and rf:
                    n_win += 1
                    if rc["roi"] > rf["roi"]: comp_beats_roi += 1
                    if rc["mdd"] > rf["mdd"]: comp_beats_mdd += 1
                    if rc["sharpe"] > rf["sharpe"]: comp_beats_shp += 1
                    if rc["roi"] > 0: comp_pos += 1
                    if rf["roi"] > 0: fix_pos += 1
                    roi_diffs.append(rc["roi"] - rf["roi"])
                    mdd_diffs.append(abs(rf["mdd"]) - abs(rc["mdd"]))
                    shp_diffs.append(rc["sharpe"] - rf["sharpe"])
            if n_win > 0:
                etf_res[rlabel] = {
                    "windows": n_win,
                    "comp_positive_rate": comp_pos / n_win,
                    "fix_positive_rate": fix_pos / n_win,
                    "beat_roi_rate": comp_beats_roi / n_win,
                    "beat_mdd_rate": comp_beats_mdd / n_win,
                    "beat_sharpe_rate": comp_beats_shp / n_win,
                    "avg_roi_alpha": sum(roi_diffs) / n_win,
                    "avg_mdd_reduction": sum(mdd_diffs) / n_win,
                    "avg_sharpe_gain": sum(shp_diffs) / n_win,
                }
                print(
                    f"  [{rlabel} ({n_win} windows) {code}]: PosRate={comp_pos/n_win*100:.1f}% (Fix {fix_pos/n_win*100:.1f}%) | "
                    f"BeatROI={comp_beats_roi/n_win*100:.1f}% (avg {sum(roi_diffs)/n_win*100:+.2f}%) | "
                    f"LowerMDD={comp_beats_mdd/n_win*100:.1f}% (avg -{sum(mdd_diffs)/n_win*100:.2f}pp) | "
                    f"HigherSharpe={comp_beats_shp/n_win*100:.1f}% (avg {sum(shp_diffs)/n_win:+.2f})"
                )

        all_output[code] = etf_res

    # Parameter & Cost Sensitivity Stress Test on 515450 (5Y & 3Y & 1Y)
    s515 = precompute_indicators(load_exact_series("515450"))
    end_d = s515[-1]["date"]
    start_5y = next(r["date"] for r in s515 if r["date"] > subtract_months(end_d, 60))
    start_3y = next(r["date"] for r in s515 if r["date"] > subtract_months(end_d, 36))
    start_1y = next(r["date"] for r in s515 if r["date"] > subtract_months(end_d, 12))

    def make_param_cls(b20_mod=0.030, b60_mod=0.055, floor_ext=0.60, floor_mod=0.75):
        def _fn(ind):
            b20, b60 = ind["bias20"], ind["bias60"]
            ma20, ma60, ma120, vol20, price = ind["ma20"], ind["ma60"], ind["ma120"], ind["vol20"], ind["adj_nav"]
            if b20 is None or b60 is None:
                return "NORMAL_BUY", 1.00, "init"
            high_vol_surge = (vol20 is not None and vol20 > 0.20 and b20 >= 0.02)
            if b20 >= b20_mod + 0.015 or b60 >= b60_mod + 0.030 or high_vol_surge:
                return "TRIM_ONLY", floor_ext, "ext"
            if b20 >= b20_mod or b60 >= b60_mod:
                return "TRIM_ONLY", floor_mod, "mod"
            if b20 > 0.010 and b60 > 0.025:
                return "HOLD_WARM", 0.50, "warm"
            if b20 <= -0.025 or b60 <= -0.040:
                return "RELOAD_FULL", 1.00, "deep"
            if ma20 is not None and ma60 is not None and ma120 is not None and ma20 < ma60 and price < ma120:
                return "PACE_DCA", 0.50, "pace"
            if b20 <= 0.005:
                return "RELOAD_FULL", 1.00, "reload"
            return "NORMAL_BUY", 1.00, "norm"
        return _fn

    scenarios = [
        ("基准参数 (Bias20=3.0%, 货基2.0%, 费0.03%)", classify_regime_composite, 0.02, 0.0003),
        ("更严格止盈 (Bias20=2.5%, Bias60=5.0%)", make_param_cls(0.025, 0.050, 0.60, 0.75), 0.02, 0.0003),
        ("更宽松止盈 (Bias20=3.5%, Bias60=6.5%)", make_param_cls(0.035, 0.065, 0.60, 0.75), 0.02, 0.0003),
        ("更保守底仓 (极端降仓至50%/温和70%)", make_param_cls(0.030, 0.055, 0.50, 0.70), 0.02, 0.0003),
        ("低利率压力 (货基收益降至 1.2%)", classify_regime_composite, 0.012, 0.0003),
        ("零现金利息压力 (现金 0% 利息)", classify_regime_composite, 0.0, 0.0003),
        ("3倍交易成本压力 (单边0.09%含高滑点)", classify_regime_composite, 0.02, 0.0009),
    ]
    print(f"\n{'='*105}")
    print("SENSITIVITY & STRESS TEST ON 515450")
    print(f"{'='*105}")
    sens_out = []
    for sname, fn, rf_v, fee_v in scenarios:
        r5 = run_dca_backtest(s515, start_5y, end_d, fn, rf_annual=rf_v, fee_rate=fee_v)
        r3 = run_dca_backtest(s515, start_3y, end_d, fn, rf_annual=rf_v, fee_rate=fee_v)
        r1 = run_dca_backtest(s515, start_1y, end_d, fn, rf_annual=rf_v, fee_rate=fee_v)
        sens_out.append({
            "scenario": sname,
            "1y_roi": r1["roi"], "1y_shp": r1["sharpe"],
            "3y_roi": r3["roi"], "3y_shp": r3["sharpe"],
            "5y_roi": r5["roi"], "5y_xirr": r5["xirr"], "5y_mdd": r5["mdd"], "5y_shp": r5["sharpe"], "5y_fees": r5["total_fees"],
        })
        print(
            f"{sname:<40} | 1Y:{r1['roi']*100:+5.2f}% | 3Y:{r3['roi']*100:+6.2f}% (Shp {r3['sharpe']:.2f}) | "
            f"5Y:{r5['roi']*100:+6.2f}% XIRR:{r5['xirr']*100:+5.2f}% MDD:{r5['mdd']*100:6.2f}% Shp:{r5['sharpe']:.2f}"
        )
    all_output["515450_sensitivity"] = sens_out

    with open(os.path.join(OUT_DIR, "backtest_results.json"), "w", encoding="utf-8") as f:
        json.dump(all_output, f, ensure_ascii=False, indent=2)
    print("\nSaved backtest_results.json successfully.")


if __name__ == "__main__":
    main()
