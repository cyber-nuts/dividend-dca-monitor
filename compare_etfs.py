#!/usr/bin/env python3
"""Step 1: Quantitative comparison of 515080, 512890, and 515450 using exact dividend-reinvested NAV."""

import csv
import datetime as dt
import json
import math
import os

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")
os.makedirs(OUT_DIR, exist_ok=True)

ETFS = {
    "515080": "中证红利ETF (515080)",
    "512890": "红利低波ETF (512890)",
    "515450": "南方标普红利低波50 (515450)",
}

RF_ANNUAL = 0.02  # 2.0% annualized risk-free benchmark (China money market / short CGB proxy)


def load_exact_series(code: str):
    """Load exact multiplicative dividend-reinvested NAV + exchange volume/amount."""
    nav_path = os.path.join(DATA_DIR, f"{code}_nav.csv")
    kline_path = os.path.join(DATA_DIR, f"{code}_kline_raw.csv")

    with open(nav_path, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    amount_map = {}
    if os.path.exists(kline_path):
        with open(kline_path, encoding="utf-8") as f:
            for r in csv.DictReader(f):
                amount_map[r["date"]] = float(r["amount"])

    series = []
    adj = float(rows[0]["nav"])
    for i, r in enumerate(rows):
        nav = float(r["nav"])
        acc = float(r["acc_nav"]) if r["acc_nav"] else None
        er = float(r["equity_return_pct"]) / 100.0 if r["equity_return_pct"] != "" else None
        note = r["dividend_note"]
        if i > 0:
            pnav = float(rows[i - 1]["nav"])
            pacc = float(rows[i - 1]["acc_nav"]) if rows[i - 1]["acc_nav"] else None
            if not note:
                adj *= nav / pnav
            elif "分红" in note and acc is not None and pacc is not None:
                div = (acc - nav) - (pacc - pnav)
                calc_ret = (nav + div) / pnav - 1.0
                if er is not None and abs(calc_ret - er) > 0.002:
                    adj *= 1.0 + er
                else:
                    adj *= (nav + div) / pnav
            else:
                adj *= (1.0 + er) if er is not None else (nav / pnav)
        series.append({
            "date": r["date"],
            "nav": nav,
            "adj_nav": adj,
            "amount": amount_map.get(r["date"], 0.0),
            "dividend_note": note,
        })
    return series


def load_index_series(code: str):
    path = os.path.join(DATA_DIR, f"idx_{code}.csv")
    with open(path, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return [{"date": r["date"], "adj_nav": float(r["close"])} for r in rows]


def subtract_months(date_str: str, months: int) -> str:
    d = dt.date.fromisoformat(date_str)
    # Check if d is the last day of its calendar month
    is_month_end = (d + dt.timedelta(days=1)).month != d.month
    y = d.year
    m = d.month - months
    while m <= 0:
        m += 12
        y -= 1
    if is_month_end:
        # Return last calendar day of target month
        next_m = m + 1 if m < 12 else 1
        next_y = y if m < 12 else y + 1
        return (dt.date(next_y, next_m, 1) - dt.timedelta(days=1)).isoformat()
    for day in range(d.day, 27, -1):
        try:
            return dt.date(y, m, day).isoformat()
        except ValueError:
            continue
    return dt.date(y, m, 28).isoformat()


def slice_window(series, end_date: str, months: int):
    target_start = subtract_months(end_date, months)
    # include the last trading day <= target_start as base price (or first >= if none)
    before = [x for x in series if x["date"] <= target_start]
    if before:
        start_d = before[-1]["date"]
    else:
        start_d = [x for x in series if x["date"] >= target_start][0]["date"]
    return [x for x in series if start_d <= x["date"] <= end_date]


def calc_metrics(sub_series):
    prices = [x["adj_nav"] for x in sub_series]
    dates = [x["date"] for x in sub_series]
    n = len(prices)
    if n < 2:
        return {}
    total_ret = prices[-1] / prices[0] - 1.0
    days_cal = (dt.date.fromisoformat(dates[-1]) - dt.date.fromisoformat(dates[0])).days
    years = days_cal / 365.25
    cagr = (1.0 + total_ret) ** (1.0 / years) - 1.0 if years > 0 else 0.0

    daily_rets = [prices[i] / prices[i - 1] - 1.0 for i in range(1, n)]
    mean_r = sum(daily_rets) / len(daily_rets)
    var_r = sum((r - mean_r) ** 2 for r in daily_rets) / max(len(daily_rets) - 1, 1)
    vol_ann = math.sqrt(var_r * 243.0)

    rf_daily = RF_ANNUAL / 243.0
    excess = [r - rf_daily for r in daily_rets]
    mean_ex = sum(excess) / len(excess)
    std_ex = math.sqrt(sum((r - mean_ex) ** 2 for r in excess) / max(len(excess) - 1, 1))
    sharpe = (mean_ex / std_ex) * math.sqrt(243.0) if std_ex > 0 else 0.0

    downside = [min(0.0, r - rf_daily) for r in daily_rets]
    down_dev = math.sqrt(sum(d * d for d in downside) / len(downside)) * math.sqrt(243.0)
    sortino = (cagr - RF_ANNUAL) / down_dev if down_dev > 0 else 0.0

    peak = prices[0]
    mdd = 0.0
    peak_idx = 0
    mdd_peak_date = dates[0]
    mdd_trough_date = dates[0]
    cur_peak_date = dates[0]
    max_underwater_days = 0
    cur_underwater = 0
    for i, p in enumerate(prices):
        if p >= peak:
            peak = p
            cur_peak_date = dates[i]
            cur_underwater = 0
        else:
            dd = p / peak - 1.0
            cur_underwater += 1
            if cur_underwater > max_underwater_days:
                max_underwater_days = cur_underwater
            if dd < mdd:
                mdd = dd
                mdd_peak_date = cur_peak_date
                mdd_trough_date = dates[i]

    calmar = cagr / abs(mdd) if mdd < 0 else 0.0

    # Simple monthly DCA over the window (buy 1000 on first trading day of each month)
    seen_months = set()
    dca_shares = 0.0
    dca_invested = 0.0
    for x in sub_series:
        ym = x["date"][:7]
        if ym not in seen_months:
            seen_months.add(ym)
            dca_shares += 1000.0 / x["adj_nav"]
            dca_invested += 1000.0
    dca_end_val = dca_shares * prices[-1]
    dca_ret = dca_end_val / dca_invested - 1.0 if dca_invested > 0 else 0.0

    avg_amt = sum(x.get("amount", 0.0) for x in sub_series) / len(sub_series)

    return {
        "start_date": dates[0],
        "end_date": dates[-1],
        "trading_days": n,
        "total_ret": total_ret,
        "cagr": cagr,
        "vol_ann": vol_ann,
        "mdd": mdd,
        "mdd_period": f"{mdd_peak_date}~{mdd_trough_date}",
        "max_underwater_days": max_underwater_days,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar": calmar,
        "dca_ret": dca_ret,
        "avg_daily_amount_yi": avg_amt / 1e8,
    }


def correlation(r1, r2):
    n = len(r1)
    m1 = sum(r1) / n
    m2 = sum(r2) / n
    cov = sum((a - m1) * (b - m2) for a, b in zip(r1, r2))
    v1 = math.sqrt(sum((a - m1) ** 2 for a in r1))
    v2 = math.sqrt(sum((b - m2) ** 2 for b in r2))
    return cov / (v1 * v2) if v1 > 0 and v2 > 0 else 0.0


def main():
    data = {c: load_exact_series(c) for c in ETFS}
    hs300 = load_index_series("000300")
    end_date = min(s[-1]["date"] for s in data.values())
    print(f"Comparison End Date: {end_date}\n")

    windows = [
        ("1M", 1), ("3M", 3), ("6M", 6),
        ("1Y", 12), ("2Y", 24), ("3Y", 36), ("4Y", 48), ("5Y", 60),
    ]

    results = {"end_date": end_date, "windows": {}, "yearly": {}, "correlation_5y": {}, "scores": {}}

    # 1. 5Y Full Metrics Table
    print("=== 5-Year Quantitative Comparison (Exact Dividend-Reinvested NAV) ===")
    header = f"{'Code':<8} {'Name':<24} {'5Y Ret':>8} {'CAGR':>8} {'Vol':>8} {'MDD':>8} {'Sharpe':>7} {'Sortino':>8} {'Calmar':>7} {'5Y DCA':>8} {'AvgAmt(亿)':>10}"
    print(header)
    print("-" * len(header))

    m5_all = {}
    for code, name in ETFS.items():
        sub = slice_window(data[code], end_date, 60)
        m = calc_metrics(sub)
        m5_all[code] = m
        print(
            f"{code:<8} {name:<24} {m['total_ret']*100:>7.2f}% {m['cagr']*100:>7.2f}% "
            f"{m['vol_ann']*100:>7.2f}% {m['mdd']*100:>7.2f}% {m['sharpe']:>7.2f} "
            f"{m['sortino']:>8.2f} {m['calmar']:>7.2f} {m['dca_ret']*100:>7.2f}% {m['avg_daily_amount_yi']:>10.2f}"
        )

    sub_hs = slice_window(hs300, end_date, 60)
    m_hs = calc_metrics(sub_hs)
    print(
        f"{'000300':<8} {'沪深300(价格基准)':<24} {m_hs['total_ret']*100:>7.2f}% {m_hs['cagr']*100:>7.2f}% "
        f"{m_hs['vol_ann']*100:>7.2f}% {m_hs['mdd']*100:>7.2f}% {m_hs['sharpe']:>7.2f} "
        f"{m_hs['sortino']:>8.2f} {m_hs['calmar']:>7.2f} {m_hs['dca_ret']*100:>7.2f}% {'-':>10}"
    )

    # 2. Multi-horizon Return / MDD / Sharpe
    print("\n=== Multi-Horizon Comparison (Total Return / Max Drawdown / Sharpe) ===")
    for label, mo in windows:
        results["windows"][label] = {}
        line = f"{label:<4} | "
        for code in ETFS:
            sub = slice_window(data[code], end_date, mo)
            m = calc_metrics(sub)
            results["windows"][label][code] = m
            line += f"{code}: Ret={m['total_ret']*100:+6.2f}% MDD={m['mdd']*100:6.2f}% Shp={m['sharpe']:+5.2f} | "
        print(line)

    # 3. Calendar Year Returns (2021-2026)
    print("\n=== Calendar Year Returns & MDD ===")
    for yr in ["2021", "2022", "2023", "2024", "2025", "2026"]:
        results["yearly"][yr] = {}
        line = f"{yr} | "
        for code in ETFS:
            prev = [x for x in data[code] if x["date"] < f"{yr}-01-01"]
            cur = [x for x in data[code] if x["date"].startswith(yr)]
            if prev and cur:
                sub = [prev[-1]] + cur
                m = calc_metrics(sub)
                results["yearly"][yr][code] = {"ret": m["total_ret"], "mdd": m["mdd"], "vol": m["vol_ann"]}
                line += f"{code}: Ret={m['total_ret']*100:+6.2f}% MDD={m['mdd']*100:6.2f}% | "
        print(line)

    # 4. Rolling 1Y Win Rate (243 trading days) over past 5 years
    print("\n=== Rolling 1Y (243d) Positive Return Win Rate & Median Return (Last 5Y) ===")
    for code in ETFS:
        sub = slice_window(data[code], end_date, 60)
        prices = [x["adj_nav"] for x in sub]
        r1y = [prices[i] / prices[i - 243] - 1.0 for i in range(243, len(prices))]
        win = sum(1 for r in r1y if r > 0) / len(r1y)
        r1y_sorted = sorted(r1y)
        med = r1y_sorted[len(r1y_sorted) // 2]
        p10 = r1y_sorted[int(len(r1y_sorted) * 0.1)]
        results["windows"]["5Y"][code]["rolling_1y_win_rate"] = win
        results["windows"]["5Y"][code]["rolling_1y_median"] = med
        results["windows"]["5Y"][code]["rolling_1y_p10"] = p10
        print(f"{code}: WinRate={win*100:.1f}%, Median={med*100:+.2f}%, P10={p10*100:+.2f}%, Min={min(r1y)*100:+.2f}%, Max={max(r1y)*100:+.2f}%")

    # 5. Recent 1Y liquidity check
    print("\n=== Recent 1Y Average Daily Trading Amount (亿元) ===")
    for code in ETFS:
        sub1 = slice_window(data[code], end_date, 12)
        amt1 = sum(x["amount"] for x in sub1) / len(sub1) / 1e8
        results["windows"]["1Y"][code]["avg_daily_amount_yi"] = amt1
        print(f"{code}: {amt1:.2f} 亿元/日")

    # 6. Correlation matrix over 5Y
    maps = {c: {x["date"]: x["adj_nav"] for x in slice_window(data[c], end_date, 60)} for c in ETFS}
    maps["000300"] = {x["date"]: x["adj_nav"] for x in slice_window(hs300, end_date, 60)}
    common_dates = sorted(set.intersection(*(set(m.keys()) for m in maps.values())))
    rets = {
        k: [maps[k][common_dates[i]] / maps[k][common_dates[i - 1]] - 1.0 for i in range(1, len(common_dates))]
        for k in maps
    }
    print("\n=== 5Y Daily Return Correlation Matrix ===")
    keys = ["515080", "512890", "515450", "000300"]
    print(f"{'':<8}" + "".join(f"{k:>10}" for k in keys))
    for k1 in keys:
        results["correlation_5y"][k1] = {}
        row_s = f"{k1:<8}"
        for k2 in keys:
            c = correlation(rets[k1], rets[k2])
            results["correlation_5y"][k1][k2] = round(c, 4)
            row_s += f"{c:>10.4f}"
        print(row_s)

    # 7. Composite Quantitative Scoring (Objective Multi-Criteria Ranking)
    # Weights: 5Y Sharpe (25%), 5Y Calmar (25%), 5Y CAGR (20%), MDD control (15%), Rolling 1Y WinRate (10%), 3Y Sharpe (5%)
    print("\n=== Composite Quantitative Score (0-100, higher is better) ===")
    metrics_for_score = {}
    for code in ETFS:
        m5 = results["windows"]["5Y"][code]
        m3 = results["windows"]["3Y"][code]
        metrics_for_score[code] = {
            "sharpe_5y": m5["sharpe"],
            "calmar_5y": m5["calmar"],
            "cagr_5y": m5["cagr"],
            "mdd_ctrl": -abs(m5["mdd"]),  # less negative is better
            "win_1y": m5["rolling_1y_win_rate"],
            "sharpe_3y": m3["sharpe"],
        }
    weights = {
        "sharpe_5y": 0.25,
        "calmar_5y": 0.25,
        "cagr_5y": 0.20,
        "mdd_ctrl": 0.15,
        "win_1y": 0.10,
        "sharpe_3y": 0.05,
    }
    for code in ETFS:
        # Rank-normalized score using relative min-max with baseline 50..100 or pure min-max
        total_score = 0.0
        for mk, w in weights.items():
            vals = [metrics_for_score[c][mk] for c in ETFS]
            lo, hi = min(vals), max(vals)
            norm = (metrics_for_score[code][mk] - lo) / (hi - lo) if hi > lo else 1.0
            total_score += w * (60.0 + 40.0 * norm)
        results["scores"][code] = round(total_score, 2)
        print(f"{code} ({ETFS[code]}): Score = {total_score:.2f}")

    best_code = max(results["scores"], key=results["scores"].get)
    results["selected_etf"] = best_code
    print(f"\n>>> Automatically Selected Best Target: {best_code} ({ETFS[best_code]})")

    with open(os.path.join(OUT_DIR, "etf_comparison.json"), "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
