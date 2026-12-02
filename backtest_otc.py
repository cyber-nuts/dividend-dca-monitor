#!/usr/bin/env python3
"""
Exact OTC Mutual Fund Backtest for 008163 (A-class) & 008164 (C-class)
Tailored to user's real portfolio: Initial ¥18,000 + Monthly ¥4,000.

Models real OTC mutual fund mechanics:
  - Exact official reinvested NAV of 008163 & 008164 (including feeder cash drag & 0.40%/yr C-class fee)
  - 008163 (A): 0.12% discounted subscription fee (1-折 on Alipay/Tiantian/Licaitong), 0% redemption (>=7d)
  - 008164 (C): 0.00% subscription fee, 0% redemption (>=7d), 0.40%/yr service fee already inside NAV
  - Strict FIFO >= 7 calendar days lock before any share tranche can be redeemed (0% penalty guaranteed)
  - T+2 redemption settlement lag (cash in transit earns 0% for 2 trading days before becoming available)
  - Strictly causal t-1 indicators -> submitted before 15:00 on day t -> executed at day t NAV
"""

import datetime as dt
import json
import math
import os
import sys

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from compare_etfs import load_exact_series, subtract_months
from backtest_engine import precompute_indicators, classify_regime_composite, classify_fixed_dca, classify_buy_only_smart_dca, solve_xirr

OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")
RF_MMF = 0.018          # Realistic 1.8% annualized money-market / short bond wallet yield
INIT_POS = 18000.0      # User's existing ¥18,000 holding
MONTHLY = 4000.0        # User's ¥4,000 monthly budget
MIN_TRADE = 2000.0      # Minimum non-DCA rebalance trade (¥2,000)
SETTLE_DAYS = 2         # T+2 trading days in transit for standard OTC redemption


def run_otc_single(
    enriched_nav,
    signal_enriched,
    start_date: str,
    end_date: str,
    cls_fn,
    buy_fee: float,
    settle_days: int = SETTLE_DAYS,
    min_gap_days: int = 7,
):
    """Single-fund OTC simulation with FIFO 7-calendar-day lock and T+N cash settlement queue."""
    sig_map = {r["date"]: r for r in signal_enriched}
    idxs = [i for i, r in enumerate(enriched_nav) if start_date <= r["date"] <= end_date and r["date"] in sig_map]
    if len(idxs) < 2:
        return None

    # FIFO share lots: list of [acquire_date_obj, shares]
    d0_obj = dt.date.fromisoformat(enriched_nav[idxs[0]]["date"])
    p0 = enriched_nav[idxs[0]]["adj_nav"]
    # Existing ¥18,000 assumed held > 7 days already
    lots = [[d0_obj - dt.timedelta(days=30), INIT_POS / p0]]
    cash_avail = 0.0
    in_transit = []  # list of [unlock_pos, amount]

    total_invested = INIT_POS
    total_fees = 0.0
    trades = 0; buys = 0; sells = 0
    port_nav = 1.0
    port_units = INIT_POS
    cashflows = [(d0_obj, -INIT_POS)]
    seen_months = set()
    last_rebal_pos = -999
    navs = []
    weights = []

    def total_shares():
        return sum(x[1] for x in lots)

    def eligible_shares(today_obj):
        return sum(sh for acq_d, sh in lots if (today_obj - acq_d).days >= 7)

    def redeem_fifo(sh_to_sell, today_obj):
        rem = sh_to_sell
        new_lots = []
        sold = 0.0
        for acq_d, sh in lots:
            if rem > 1e-9 and (today_obj - acq_d).days >= 7:
                take = min(sh, rem)
                sold += take
                rem -= take
                if sh - take > 1e-9:
                    new_lots.append([acq_d, sh - take])
            else:
                new_lots.append([acq_d, sh])
        lots[:] = new_lots
        return sold

    for pos, idx in enumerate(idxs):
        row = enriched_nav[idx]
        d_str = row["date"]
        d_obj = dt.date.fromisoformat(d_str)
        price = row["adj_nav"]

        # Strictly causal t-1 indicator from 515450/fund history
        prev_date = enriched_nav[idx - 1]["date"] if idx > 0 else d_str
        prev_ind = sig_map.get(prev_date, enriched_nav[idx - 1] if idx > 0 else row)

        # 1. Release settled T+N cash from in_transit
        still_transit = []
        for upos, amt in in_transit:
            if pos >= upos:
                cash_avail += amt
            else:
                still_transit.append([upos, amt])
        in_transit = still_transit

        # 2. Accrue MMF interest ONLY on settled available cash (in-transit earns 0%)
        if pos > 0 and cash_avail > 0:
            cash_avail *= 1.0 + RF_MMF / 243.0

        transit_sum = sum(a for _, a in in_transit)
        sh_now = total_shares()
        val_before = sh_now * price + cash_avail + transit_sum
        port_nav = val_before / port_units

        # 3. Monthly deposit on first trading day of month
        ym = d_str[:7]
        is_dca = False
        if ym not in seen_months:
            seen_months.add(ym)
            is_dca = True
            cash_avail += MONTHLY
            total_invested += MONTHLY
            port_units += MONTHLY / port_nav
            cashflows.append((d_obj, -MONTHLY))

        mode, param, _regime = cls_fn(prev_ind)
        transit_sum = sum(a for _, a in in_transit)
        total_val = sh_now * price + cash_avail + transit_sum
        cur_etf = sh_now * price
        cur_w = cur_etf / total_val

        buy_gross = 0.0
        sell_gross = 0.0

        if mode == "FIXED_DCA":
            if is_dca and cash_avail >= 100.0:
                buy_gross = cash_avail
        elif mode == "TRIM_ONLY":
            tgt_w = param
            if cur_w - tgt_w >= 0.08 and (pos - last_rebal_pos) >= min_gap_days:
                cand = cur_etf - total_val * tgt_w
                elig_val = eligible_shares(d_obj) * price
                cand = min(cand, elig_val)
                if cand >= MIN_TRADE:
                    sell_gross = cand
                    last_rebal_pos = pos
        elif mode == "PAUSE_BUY":
            pass
        elif mode in ("HOLD_WARM", "PACE_DCA"):
            if is_dca and cash_avail >= 500.0:
                buy_gross = min(cash_avail, MONTHLY * param)
        elif mode == "RELOAD_FULL":
            if cash_avail >= 500.0:
                if is_dca or (1.0 - cur_w >= 0.08 and cash_avail >= MIN_TRADE and (pos - last_rebal_pos) >= min_gap_days):
                    buy_gross = cash_avail
                    if not is_dca:
                        last_rebal_pos = pos
        elif mode == "NORMAL_BUY":
            if is_dca and cash_avail >= 500.0:
                buy_gross = cash_avail

        if buy_gross >= 500.0 and cash_avail >= 500.0:
            buy_gross = min(buy_gross, cash_avail)
            # Standard China mutual fund frontend fee: net = gross / (1 + fee)
            fee = buy_gross - buy_gross / (1.0 + buy_fee)
            buy_net = buy_gross - fee
            lots.append([d_obj, buy_net / price])
            cash_avail -= buy_gross
            total_fees += fee
            trades += 1; buys += 1
        elif sell_gross >= MIN_TRADE:
            sold_sh = redeem_fifo(sell_gross / price, d_obj)
            if sold_sh > 0:
                proceeds = sold_sh * price  # 0% redemption fee guaranteed (>=7d)
                if settle_days <= 0:
                    cash_avail += proceeds
                else:
                    in_transit.append([pos + settle_days, proceeds])
                trades += 1; sells += 1

        transit_sum = sum(a for _, a in in_transit)
        val_after = total_shares() * price + cash_avail + transit_sum
        port_nav = val_after / port_units
        navs.append(port_nav)
        weights.append((total_shares() * price) / val_after)

    final_val = total_shares() * enriched_nav[idxs[-1]]["adj_nav"] + cash_avail + sum(a for _, a in in_transit)
    roi = final_val / total_invested - 1.0
    xirr = solve_xirr(cashflows + [(dt.date.fromisoformat(enriched_nav[idxs[-1]]["date"]), final_val)])
    pk = navs[0]; mdd = 0.0
    for nv in navs:
        if nv > pk: pk = nv
        dd = nv / pk - 1.0
        if dd < mdd: mdd = dd
    rets = [navs[i] / navs[i - 1] - 1.0 for i in range(1, len(navs))]
    mu = sum(rets) / len(rets)
    vol = math.sqrt(sum((r - mu) ** 2 for r in rets) / max(len(rets) - 1, 1) * 243.0)
    ex = [r - RF_MMF / 243.0 for r in rets]
    mex = sum(ex) / len(ex)
    sex = math.sqrt(sum((r - mex) ** 2 for r in ex) / max(len(ex) - 1, 1))
    shp = (mex / sex) * math.sqrt(243.0) if sex > 0 else 0.0
    return {
        "invested": total_invested, "final": final_val, "roi": roi, "xirr": xirr,
        "mdd": mdd, "vol": vol, "shp": shp, "trades": trades, "buys": buys, "sells": sells,
        "fees": total_fees, "avg_w": sum(weights) / len(weights),
    }


def run_otc_dual_ac(
    enr_a,
    enr_c,
    signal_enriched,
    start_date: str,
    end_date: str,
    buy_fee_a: float = 0.0012,
    core_a_ratio: float = 0.65,
    settle_days: int = SETTLE_DAYS,
    min_gap_days: int = 7,
):
    """
    Dual-Track OTC Strategy (A-Core + C-Swing):
      - Existing ¥18,000 sits in A-class (008163, 0% annual service fee, NEVER redeemed!)
      - When buying: top up A-class up to `core_a_ratio` (65%) of total account value,
        and route the remaining 35% swing allocation into C-class (008164, 0% buy/sell fee!).
      - When overheating trim triggers: ONLY redeem C-class (0% fee, >=7d FIFO);
        only touch A-class if C-class is exhausted and still above target weight.
    """
    a_map = {r["date"]: r for r in enr_a}
    c_map = {r["date"]: r for r in enr_c}
    sig_map = {r["date"]: r for r in signal_enriched}
    dates = sorted(d for d in (set(a_map) & set(c_map) & set(sig_map)) if start_date <= d <= end_date)
    all_dates = sorted(set(a_map) & set(c_map) & set(sig_map))
    prev_map = {all_dates[i]: all_dates[i - 1] for i in range(1, len(all_dates))}

    d0_obj = dt.date.fromisoformat(dates[0])
    lots_a = [[d0_obj - dt.timedelta(days=30), INIT_POS / a_map[dates[0]]["adj_nav"]]]
    lots_c = []
    cash_avail = 0.0
    in_transit = []

    total_invested = INIT_POS
    total_fees = 0.0
    trades = 0; buys = 0; sells = 0
    port_nav = 1.0
    port_units = INIT_POS
    cashflows = [(d0_obj, -INIT_POS)]
    seen_months = set()
    last_rebal_pos = -999
    navs = []

    def sum_sh(lots): return sum(x[1] for x in lots)
    def elig_sh(lots, today): return sum(sh for d, sh in lots if (today - d).days >= 7)
    def redeem_fifo(lots, sh_to_sell, today):
        rem = sh_to_sell; new_l = []; sold = 0.0
        for d, sh in lots:
            if rem > 1e-9 and (today - d).days >= 7:
                tk = min(sh, rem); sold += tk; rem -= tk
                if sh - tk > 1e-9: new_l.append([d, sh - tk])
            else:
                new_l.append([d, sh])
        lots[:] = new_l
        return sold

    for pos, d_str in enumerate(dates):
        d_obj = dt.date.fromisoformat(d_str)
        pa = a_map[d_str]["adj_nav"]
        pc = c_map[d_str]["adj_nav"]
        prev_ind = sig_map[prev_map.get(d_str, d_str)]

        still = []
        for upos, amt in in_transit:
            if pos >= upos: cash_avail += amt
            else: still.append([upos, amt])
        in_transit = still

        if pos > 0 and cash_avail > 0:
            cash_avail *= 1.0 + RF_MMF / 243.0

        val_a = sum_sh(lots_a) * pa
        val_c = sum_sh(lots_c) * pc
        transit_sum = sum(a for _, a in in_transit)
        val_before = val_a + val_c + cash_avail + transit_sum
        port_nav = val_before / port_units

        ym = d_str[:7]
        is_dca = False
        if ym not in seen_months:
            seen_months.add(ym)
            is_dca = True
            cash_avail += MONTHLY
            total_invested += MONTHLY
            port_units += MONTHLY / port_nav
            cashflows.append((d_obj, -MONTHLY))

        mode, param, _ = classify_regime_composite(prev_ind)
        total_val = val_a + val_c + cash_avail + transit_sum
        cur_eq = val_a + val_c
        cur_w = cur_eq / total_val

        buy_gross = 0.0; sell_gross = 0.0
        if mode == "TRIM_ONLY":
            tgt_w = param
            if cur_w - tgt_w >= 0.08 and (pos - last_rebal_pos) >= min_gap_days:
                cand = cur_eq - total_val * tgt_w
                elig_total = elig_sh(lots_c, d_obj) * pc + elig_sh(lots_a, d_obj) * pa
                cand = min(cand, elig_total)
                if cand >= MIN_TRADE:
                    sell_gross = cand
                    last_rebal_pos = pos
        elif mode in ("HOLD_WARM", "PACE_DCA"):
            if is_dca and cash_avail >= 500.0:
                buy_gross = min(cash_avail, MONTHLY * param)
        elif mode == "RELOAD_FULL":
            if cash_avail >= 500.0:
                if is_dca or (1.0 - cur_w >= 0.08 and cash_avail >= MIN_TRADE and (pos - last_rebal_pos) >= min_gap_days):
                    buy_gross = cash_avail
                    if not is_dca: last_rebal_pos = pos
        elif mode == "NORMAL_BUY":
            if is_dca and cash_avail >= 500.0:
                buy_gross = cash_avail

        if buy_gross >= 500.0 and cash_avail >= 500.0:
            buy_gross = min(buy_gross, cash_avail)
            # Route to A up to core_a_ratio of total_val, remainder to C
            need_a = max(0.0, total_val * core_a_ratio - val_a)
            buy_a = min(buy_gross, need_a)
            buy_c = buy_gross - buy_a
            if buy_a >= 100.0:
                fee = buy_a - buy_a / (1.0 + buy_fee_a)
                lots_a.append([d_obj, (buy_a - fee) / pa])
                total_fees += fee
                trades += 1; buys += 1
            else:
                buy_c += buy_a
                buy_a = 0.0
            if buy_c >= 100.0:
                lots_c.append([d_obj, buy_c / pc])  # 0% fee
                trades += 1; buys += 1
            cash_avail -= buy_gross
        elif sell_gross >= MIN_TRADE:
            # Redeem C first (0% fee), then A if needed
            c_elig_val = elig_sh(lots_c, d_obj) * pc
            sell_c_val = min(sell_gross, c_elig_val)
            proceeds = 0.0
            if sell_c_val > 10.0:
                sh_c = redeem_fifo(lots_c, sell_c_val / pc, d_obj)
                proceeds += sh_c * pc
                trades += 1; sells += 1
            rem_sell = sell_gross - proceeds
            if rem_sell >= 500.0:
                sh_a = redeem_fifo(lots_a, rem_sell / pa, d_obj)
                proceeds += sh_a * pa
                trades += 1; sells += 1
            if proceeds > 0:
                if settle_days <= 0: cash_avail += proceeds
                else: in_transit.append([pos + settle_days, proceeds])

        val_after = sum_sh(lots_a) * pa + sum_sh(lots_c) * pc + cash_avail + sum(a for _, a in in_transit)
        port_nav = val_after / port_units
        navs.append(port_nav)

    pa_end = a_map[dates[-1]]["adj_nav"]
    pc_end = c_map[dates[-1]]["adj_nav"]
    final_a = sum_sh(lots_a) * pa_end
    final_c = sum_sh(lots_c) * pc_end
    final_val = final_a + final_c + cash_avail + sum(a for _, a in in_transit)
    roi = final_val / total_invested - 1.0
    xirr = solve_xirr(cashflows + [(dt.date.fromisoformat(dates[-1]), final_val)])
    pk = navs[0]; mdd = 0.0
    for nv in navs:
        if nv > pk: pk = nv
        dd = nv / pk - 1.0
        if dd < mdd: mdd = dd
    rets = [navs[i] / navs[i - 1] - 1.0 for i in range(1, len(navs))]
    mu = sum(rets) / len(rets)
    vol = math.sqrt(sum((r - mu) ** 2 for r in rets) / max(len(rets) - 1, 1) * 243.0)
    ex = [r - RF_MMF / 243.0 for r in rets]
    mex = sum(ex) / len(ex)
    sex = math.sqrt(sum((r - mex) ** 2 for r in ex) / max(len(ex) - 1, 1))
    shp = (mex / sex) * math.sqrt(243.0) if sex > 0 else 0.0
    return {
        "invested": total_invested, "final": final_val, "final_a": final_a, "final_c": final_c,
        "roi": roi, "xirr": xirr, "mdd": mdd, "vol": vol, "shp": shp,
        "trades": trades, "buys": buys, "sells": sells, "fees": total_fees,
    }


def main():
    s515 = precompute_indicators(load_exact_series("515450"))
    s_a = precompute_indicators(load_exact_series("008163"))
    s_c = precompute_indicators(load_exact_series("008164"))
    end_d = min(s_a[-1]["date"], s_c[-1]["date"], s515[-1]["date"])

    # Quick 5Y raw total-return comparison: 515450 vs 008163 (A) vs 008164 (C)
    d5_cut = subtract_months(end_d, 60)
    for nm, ser in [("515450 (场内ETF)", s515), ("008163 (场外联接A)", s_a), ("008164 (场外联接C)", s_c)]:
        sub = [r for r in ser if r["date"] >= d5_cut]
        ret = sub[-1]["adj_nav"] / sub[0]["adj_nav"] - 1
        print(f"5Y Exact Reinvested Return {nm:<18}: {ret*100:+.2f}% (last nav={sub[-1]['nav']:.4f})")

    print(f"\n=== OTC Real-Portfolio Simulation: Initial ¥18,000 + Monthly ¥4,000 (End {end_d}, FIFO>=7d, T+2 settle) ===")
    for label, mo in [("6M", 6), ("1Y", 12), ("2Y", 24), ("3Y", 36), ("5Y", 60)]:
        sd = next(r["date"] for r in s_a if r["date"] > subtract_months(end_d, mo))
        r_a_comp = run_otc_single(s_a, s515, sd, end_d, classify_regime_composite, buy_fee=0.0012, settle_days=2)
        r_a_conv = run_otc_single(s_a, s515, sd, end_d, classify_regime_composite, buy_fee=0.0012, settle_days=1)
        r_c_comp = run_otc_single(s_c, s515, sd, end_d, classify_regime_composite, buy_fee=0.0000, settle_days=2)
        r_dual = run_otc_dual_ac(s_a, s_c, s515, sd, end_d, buy_fee_a=0.0012, core_a_ratio=0.65, settle_days=2)
        r_a_buyonly = run_otc_single(s_a, s515, sd, end_d, classify_buy_only_smart_dca, buy_fee=0.0012, settle_days=2)
        r_a_fix = run_otc_single(s_a, s515, sd, end_d, classify_fixed_dca, buy_fee=0.0012, settle_days=2)

        print(f"\n--- Horizon: {label} (投入 ¥{r_a_comp['invested']:,.0f}) ---")
        rows = [
            ("方案1: 全A类(008163)复合 [T+2赎回]", r_a_comp),
            ("方案1b:全A类(008163)复合 [T+1转换]", r_a_conv),
            ("方案2: 全C类(008164)复合 [T+2赎回]", r_c_comp),
            ("方案3: A底仓+C机动 双轨  [T+2赎回]", r_dual),
            ("方案4: 全A类只买不卖智能定投", r_a_buyonly),
            ("基准 : 全A类(008163)普通无脑定投", r_a_fix),
        ]
        for title, r in rows:
            print(
                f"  {title:<32} | 期末 ¥{r['final']:>9,.0f} | ROI {r['roi']*100:+6.2f}% | "
                f"XIRR {(r['xirr'] or 0)*100:+5.2f}% | MDD {r['mdd']*100:6.2f}% | Shp {r['shp']:+.2f} | "
                f"交易 {r['trades']:2d}(卖{r['sells']:2d}) | 显性申购费 ¥{r['fees']:4.0f}"
            )


if __name__ == "__main__":
    main()
