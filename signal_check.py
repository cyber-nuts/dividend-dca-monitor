#!/usr/bin/env python3
"""
OTC Mutual Fund Signal & Position Calculator for 南方标普中国A股大盘红利低波50ETF联接
Supports 008163 (A-class, recommended) & 008164 (C-class), using母ETF 515450 as live intraday price anchor.

Default portfolio profile: Existing OTC Holding = ¥18,000, Monthly DCA Budget = ¥4,000.

Usage:
  python3 signal_check.py --fund-val 18000 --cash 0 --monthly 4000 --dca-day
  python3 signal_check.py --fund-val 22000 --cash 0                 # Routine Friday 14:30 check
"""

import argparse
import csv
import os
import sys

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from compare_etfs import load_exact_series
from backtest_engine import precompute_indicators, classify_regime_composite

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def load_latest_raw_close(code: str = "515450"):
    path = os.path.join(DATA_DIR, f"{code}_kline_raw.csv")
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return {r["date"]: float(r["close"]) for r in csv.DictReader(f)}


def load_latest_otc_nav(code: str):
    path = os.path.join(DATA_DIR, f"{code}_nav.csv")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return rows[-1] if rows else None


def main():
    parser = argparse.ArgumentParser(description="南方标普红利低波50 场外联接基金 (008163/008164) 实盘信号计算器")
    parser.add_argument("--fund-val", "--etf-val", dest="fund_val", type=float, default=18000.0, help="当前持有的场外基金市值（元）")
    parser.add_argument("--cash", type=float, default=0.0, help="当前货基/短债蓄水池余额（元）")
    parser.add_argument("--monthly", type=float, default=4000.0, help="每月新增定投预算（元）")
    parser.add_argument("--dca-day", action="store_true", help="本月定投日：把本月预算注入蓄水池并按定投日规则计算")
    parser.add_argument("--share-class", choices=["A", "C"], default="A", help="持有份额类别：A (008163) 或 C (008164)")
    parser.add_argument("--min-trade", type=float, default=2000.0, help="非定投日单笔最小调仓金额（元）")
    parser.add_argument("--temp", type=float, default=None, help="可选：手动输入南方基金红利温度计读数(0-100)，≥85触发高温防御")
    args = parser.parse_args()

    # Use mother ETF 515450 exact dividend-reinvested NAV for cleanest signal + live price reference
    series = load_exact_series("515450")
    enr = precompute_indicators(series)
    kraw = load_latest_raw_close("515450")

    # Compute 20d/243d trading-amount crowding ratio (proxy for dividend thermometer crowding)
    amts = [r["amount"] for r in enr if r["amount"] > 0]
    crowd_ratio = (sum(amts[-20:]) / 20.0) / (sum(amts[-243:]) / 243.0) if len(amts) >= 243 else 1.0

    last = enr[-1]
    d_last = last["date"]
    raw_px = kraw.get(d_last, last["nav"])
    scale = raw_px / last["adj_nav"]

    otc_code = "008163" if args.share_class == "A" else "008164"
    otc_last = load_latest_otc_nav(otc_code)
    otc_nav = float(otc_last["nav"]) if otc_last else None

    ma20_eq = last["ma20"] * scale
    ma60_eq = last["ma60"] * scale
    ma120_eq = last["ma120"] * scale
    b20 = last["bias20"]
    b60 = last["bias60"]
    b120 = last["bias120"]
    vol20 = last["vol20"]

    mode, param, regime = classify_regime_composite(last)

    # Thermometer / Crowding Defense Overlay (verified on 5Y 008163 backtest):
    # High mid-term heat (Bias120 >= +7% & crowding >= 1.4x, or Bias120 >= +10%, or manual temp >= 85)
    # downgrades NORMAL_BUY/RELOAD into HOLD_WARM (50% pacing; or 0% if temp >= 90) without panic-selling core.
    therm_hot = (b120 is not None and ((b120 >= 0.07 and crowd_ratio >= 1.40) or b120 >= 0.10))
    manual_hot = (args.temp is not None and args.temp >= 85.0)
    if (therm_hot or manual_hot) and mode in ("NORMAL_BUY", "RELOAD_FULL") and b20 > -0.02:
        pace_frac = 0.0 if (args.temp is not None and args.temp >= 90.0) else 0.50
        mode = "PAUSE_BUY" if pace_frac == 0.0 else "HOLD_WARM"
        param = pace_frac
        regime += "+therm_defense"

    cash_avail = args.cash + (args.monthly if args.dca_day else 0.0)
    fund_val = args.fund_val
    total_val = fund_val + cash_avail
    cur_w = fund_val / total_val if total_val > 0 else 0.0

    action_title = "持仓观望（HOLD）"
    buy_yuan = 0.0
    sell_yuan = 0.0

    if mode == "TRIM_ONLY":
        tgt_w = param
        if cur_w - tgt_w >= 0.08:
            cand = fund_val - total_val * tgt_w
            if cand >= args.min_trade:
                sell_yuan = round(cand, 2)
                action_title = f"15:00前提交赎回/转换：逢高减仓至 {tgt_w*100:.0f}%（过热/高波保护）"
            else:
                action_title = f"暂停追高（偏离度过热，但可赎回额不足 ¥{args.min_trade:.0f}，暂存蓄水池）"
        else:
            action_title = f"暂停追高（当前仓位 {cur_w*100:.1f}% 已≤目标 {tgt_w*100:.0f}%，本月预算存货基蓄水池）"

    elif mode == "PAUSE_BUY":
        action_title = "超高温防御：存量不动，本月新增预算暂存货基蓄水池（不追高，待降温回踩再买）"

    elif mode in ("HOLD_WARM", "PACE_DCA"):
        if args.dca_day and cash_avail >= 500.0:
            buy_yuan = round(min(cash_avail, args.monthly * param), 2)
            if "therm_defense" in regime:
                reason = "高温/高拥挤防御（不卖底仓，减半慢买留弹药）"
            else:
                reason = "偏暖缓冲区" if mode == "HOLD_WARM" else "中期弱势缓买区（绝不赎回底仓）"
            action_title = f"15:00前提交申购：半额定投 {param*100:.0f}%（{reason}，其余存货基蓄水池）"
        else:
            action_title = "锁仓不动（既不追高也不赎回）"

    elif mode == "RELOAD_FULL":
        if cash_avail >= 500.0 and (args.dca_day or (1.0 - cur_w >= 0.08 and cash_avail >= args.min_trade)):
            buy_yuan = round(cash_avail, 2)
            action_title = "15:00前提交申购：回调/深跌低吸，将蓄水池全部打满至 100%"
        else:
            action_title = "已满仓（100%），继续安心持有吃分红复利"

    elif mode == "NORMAL_BUY":
        if args.dca_day and cash_avail >= 500.0:
            buy_yuan = round(cash_avail, 2)
            action_title = "15:00前提交申购：常态区间定投，全额买入至 100%"
        else:
            action_title = "常态区间，保持当前仓位持有吃息"

    print("=" * 72)
    print(f" 南方标普红利低波50 场外联接{args.share_class} ({otc_code}) 实盘信号 | 数据截至 {d_last}")
    print("=" * 72)
    if otc_nav:
        print(f" 联接基金净值 : {otc_code} = ¥{otc_nav:.4f} | 对应母ETF(515450)收盘 = ¥{raw_px:.3f}")
    else:
        print(f" 对应母ETF    : 515450 收盘 = ¥{raw_px:.3f}")
    print(f" 复权等效均线 : MA20=¥{ma20_eq:.3f} (Bias20 {b20*100:+.2f}%) | MA60=¥{ma60_eq:.3f} (Bias60 {b60*100:+.2f}%) | MA120=¥{ma120_eq:.3f} (Bias120 {b120*100:+.2f}%)")
    temp_str = f" | 手动温度计: {args.temp:.0f}°" if args.temp is not None else ""
    print(f" 波动与拥挤度 : 20日波动 {vol20*100:.2f}% (阈值20%) | 20日成交拥挤度 {crowd_ratio:.2f}x 年均 (阈值1.40x){temp_str}")
    print(f" 策略状态机   : {mode} [{regime}]")
    print("-" * 72)
    print(f" 账户现状     : 基金 ¥{fund_val:,.0f} + 可用现金 ¥{cash_avail:,.0f} = 总计 ¥{total_val:,.0f} (当前仓位 {cur_w*100:.1f}%)")
    print(f" 建议操作     : {action_title}")

    if buy_yuan > 0:
        new_f = fund_val + buy_yuan
        new_c = cash_avail - buy_yuan
        fee_est = buy_yuan * (0.0012 if args.share_class == "A" else 0.0)
        print(f"   → 申购金额   : ¥{buy_yuan:,.2f}（{otc_code}，1折预估申购费 ¥{fee_est:.2f}）")
        print(f"   → 操作后分布 : 基金 ¥{new_f:,.0f} ({new_f/total_val*100:.1f}%) / 货基蓄水池 ¥{new_c:,.0f}")
    elif sell_yuan > 0:
        new_f = fund_val - sell_yuan
        new_c = cash_avail + sell_yuan
        est_shares = (sell_yuan / otc_nav) if otc_nav else 0
        print(f"   → 赎回/转换  : 约 ¥{sell_yuan:,.2f}（约 {est_shares:,.0f} 份 {otc_code}，先进先出满7天免赎回费）")
        print(f"   → 资金去向   : 赎回至活期宝/余额宝，或直接转换至南方货币基金（T+1确认生息）")
        print(f"   → 操作后分布 : 基金 ¥{new_f:,.0f} ({new_f/total_val*100:.1f}%) / 货基蓄水池 ¥{new_c:,.0f}")
    else:
        print(f"   → 今日无需申赎；蓄水池 ¥{cash_avail:,.2f} 继续持有货币基金/短债")

    print("-" * 72)
    print(" 14:30 盯盘参考位（看母ETF 515450 实时盘中价，即可精准预判当日联接基金净值信号）：")
    print(f"   [极端过热 → 赎回至60%] 515450 ≥ ¥{min(ma20_eq*1.045, ma60_eq*1.085):.3f} (Bias20≥+4.5% 或 Bias60≥+8.5%)")
    print(f"   [温和过热 → 赎回至75%] 515450 ≥ ¥{min(ma20_eq*1.030, ma60_eq*1.055):.3f} (Bias20≥+3.0% 或 Bias60≥+5.5%)")
    print(f"   [回踩均线 → 申购打满 ] 515450 ≤ ¥{ma20_eq*1.005:.3f} (回踩 MA20 附近)")
    print(f"   [深度超跌 → 全力抄底 ] 515450 ≤ ¥{ma20_eq*0.975:.3f} (Bias20≤-2.5%，无视空头全力申购)")
    print("=" * 72)


if __name__ == "__main__":
    main()
