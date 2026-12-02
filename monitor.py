#!/usr/bin/env python3
"""
GitHub Actions Daily Trading-Day Monitor & QQ Email Notifier
Target: 南方标普中国A股大盘红利低波50ETF联接A (008163), anchored by mother ETF 515450.

Features:
  - Zero external Python dependencies (100% Python 3 stdlib)
  - Dual-source live intraday quote (Tencent primary + Eastmoney fallback + Sina fallback)
  - Automatic A-share trading-day detection (skips Chinese statutory holidays automatically)
  - Exact multiplicative dividend-reinvested historical NAV + real-time 14:25 intraday bar synthesis
  - Built-in Three-Layer Composite Strategy + Mid-term Heat/Crowding Defense + optional manual thermometer
  - Only sends email via QQ SMTP SSL when BUY / SELL is triggered (or on monthly 1st trading day)
"""

import argparse
import csv
import datetime as dt
import email.utils
import json
import math
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.parse
import urllib.request
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
PORTFOLIO_PATH = os.path.join(BASE_DIR, "portfolio.json")

BJT = dt.timezone(dt.timedelta(hours=8))
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
}


def http_get(url: str, headers: dict | None = None, encoding: str = "utf-8", retries: int = 3, timeout: int = 15) -> str:
    hdrs = dict(HEADERS)
    if headers:
        hdrs.update(headers)
    ctx = ssl.create_default_context()
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return resp.read().decode(encoding, errors="replace")
        except Exception as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"HTTP GET failed for {url}: {last_err}")


# ---------------------------------------------------------------------------
# 1. Live Intraday Quote Fetchers (Multi-source fallback for GitHub Actions)
# ---------------------------------------------------------------------------

def fetch_live_quote_tencent(code: str = "515450") -> dict:
    prefix = "sh" if code.startswith(("5", "6")) else "sz"
    text = http_get(f"https://qt.gtimg.cn/q={prefix}{code}", encoding="gbk")
    m = re.search(r'"([^"]+)"', text)
    if not m:
        raise ValueError("Empty Tencent quote response")
    parts = m.group(1).split("~")
    if len(parts) < 38:
        raise ValueError(f"Unexpected Tencent quote fields: {len(parts)}")
    ts_raw = parts[30].strip()  # YYYYMMDDHHMMSS
    trade_date = f"{ts_raw[:4]}-{ts_raw[4:6]}-{ts_raw[6:8]}" if len(ts_raw) >= 8 else ""
    trade_time = f"{ts_raw[8:10]}:{ts_raw[10:12]}:{ts_raw[12:14]}" if len(ts_raw) >= 14 else ""
    price = float(parts[3] or 0)
    prev_close = float(parts[4] or 0)
    volume_lots = float(parts[6] or 0)
    amount_yuan = float(parts[37] or 0) * 10000.0  # Tencent field 37 is in 万元
    pct_chg = float(parts[32] or 0)
    return {
        "source": "tencent",
        "name": parts[1],
        "code": code,
        "price": price,
        "prev_close": prev_close,
        "pct_chg": pct_chg,
        "volume": volume_lots,
        "amount": amount_yuan,
        "trade_date": trade_date,
        "trade_time": trade_time,
    }


def fetch_live_quote_eastmoney(code: str = "515450") -> dict:
    market = "1" if code.startswith(("5", "6")) else "0"
    url = (
        f"https://push2.eastmoney.com/api/qt/stock/get?"
        f"secid={market}.{code}&fields=f43,f47,f48,f57,f58,f60,f86,f170,f297"
    )
    payload = json.loads(http_get(url, headers={"Referer": "https://quote.eastmoney.com/"}))
    d = payload.get("data") or {}
    # ETF prices are scaled by 1000 on Eastmoney push2
    price = float(d.get("f43") or 0) / 1000.0
    prev_close = float(d.get("f60") or 0) / 1000.0
    pct_chg = float(d.get("f170") or 0) / 100.0
    volume = float(d.get("f47") or 0)
    amount = float(d.get("f48") or 0)
    d297 = str(d.get("f297") or "")
    ts_unix = int(d.get("f86") or 0)
    if len(d297) == 8:
        trade_date = f"{d297[:4]}-{d297[4:6]}-{d297[6:8]}"
    elif ts_unix > 0:
        trade_date = dt.datetime.fromtimestamp(ts_unix, tz=BJT).strftime("%Y-%m-%d")
    else:
        trade_date = ""
    trade_time = dt.datetime.fromtimestamp(ts_unix, tz=BJT).strftime("%H:%M:%S") if ts_unix > 0 else ""
    if price <= 0 and prev_close > 0:
        price = prev_close
    return {
        "source": "eastmoney",
        "name": str(d.get("f58") or code),
        "code": code,
        "price": price,
        "prev_close": prev_close,
        "pct_chg": pct_chg,
        "volume": volume,
        "amount": amount,
        "trade_date": trade_date,
        "trade_time": trade_time,
    }


def fetch_live_quote_sina(code: str = "515450") -> dict:
    prefix = "sh" if code.startswith(("5", "6")) else "sz"
    text = http_get(
        f"https://hq.sinajs.cn/list={prefix}{code}",
        headers={"Referer": "https://finance.sina.com.cn/"},
        encoding="gbk",
    )
    m = re.search(r'"([^"]+)"', text)
    if not m:
        raise ValueError("Empty Sina quote response")
    parts = m.group(1).split(",")
    if len(parts) < 32:
        raise ValueError(f"Unexpected Sina fields: {len(parts)}")
    price = float(parts[3] or 0)
    prev_close = float(parts[2] or 0)
    pct_chg = (price / prev_close - 1.0) * 100.0 if prev_close > 0 else 0.0
    return {
        "source": "sina",
        "name": parts[0],
        "code": code,
        "price": price,
        "prev_close": prev_close,
        "pct_chg": round(pct_chg, 2),
        "volume": float(parts[8] or 0) / 100.0,
        "amount": float(parts[9] or 0),
        "trade_date": parts[30].strip(),
        "trade_time": parts[31].strip(),
    }


def get_live_quote(code: str = "515450") -> dict:
    errors = []
    for fn in (fetch_live_quote_tencent, fetch_live_quote_eastmoney, fetch_live_quote_sina):
        try:
            q = fn(code)
            if q["price"] > 0 and q["trade_date"]:
                return q
        except Exception as e:
            errors.append(f"{fn.__name__}: {e}")
    raise RuntimeError("All live quote sources failed: " + " | ".join(errors))


# ---------------------------------------------------------------------------
# 2. Exact Historical Dividend-Reinvested NAV + Daily Amount Loader
# ---------------------------------------------------------------------------

def fetch_hist_nav_online(code: str) -> list[dict]:
    url = f"https://fund.eastmoney.com/pingzhongdata/{code}.js"
    text = http_get(url, headers={"Referer": f"https://fund.eastmoney.com/{code}.html"})
    m_nw = re.search(r"var\s+Data_netWorthTrend\s*=\s*(\[.*?\]);", text, re.S)
    m_ac = re.search(r"var\s+Data_ACWorthTrend\s*=\s*(\[.*?\]);", text, re.S)
    if not m_nw:
        raise ValueError("Data_netWorthTrend not found")
    nw = json.loads(m_nw.group(1))
    ac = json.loads(m_ac.group(1)) if m_ac else []

    ac_map = {}
    for item in ac:
        if len(item) >= 2 and item[1] is not None:
            d = dt.datetime.fromtimestamp(item[0] / 1000.0, tz=BJT).strftime("%Y-%m-%d")
            ac_map[d] = float(item[1])

    rows = []
    for item in nw:
        d = dt.datetime.fromtimestamp(item["x"] / 1000.0, tz=BJT).strftime("%Y-%m-%d")
        rows.append({
            "date": d,
            "nav": float(item["y"]),
            "acc_nav": ac_map.get(d, None),
            "equity_return_pct": float(item["equityReturn"]) if item.get("equityReturn") not in (None, "") else None,
            "dividend_note": str(item.get("unitMoney") or "").strip(),
        })
    return rows


def fetch_hist_amount_online(code: str) -> dict[str, float]:
    market = "1" if code.startswith(("5", "6")) else "0"
    params = urllib.parse.urlencode({
        "secid": f"{market}.{code}",
        "fields1": "f1,f2,f3",
        "fields2": "f51,f53,f57",
        "klt": "101",
        "fqt": "0",
        "beg": "20230101",
        "end": "20500101",
        "lmt": "1000",
    })
    url = f"https://push2his.eastmoney.com/api/qt/stock/kline/get?{params}"
    payload = json.loads(http_get(url, headers={"Referer": "https://quote.eastmoney.com/"}))
    klines = (payload.get("data") or {}).get("klines") or []
    amt_map = {}
    for line in klines:
        parts = line.split(",")
        if len(parts) >= 3:
            amt_map[parts[0]] = float(parts[2])
    return amt_map


def load_cached_nav(code: str) -> list[dict]:
    path = os.path.join(DATA_DIR, f"{code}_nav.csv")
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            rows.append({
                "date": r["date"],
                "nav": float(r["nav"]),
                "acc_nav": float(r["acc_nav"]) if r["acc_nav"] else None,
                "equity_return_pct": float(r["equity_return_pct"]) if r["equity_return_pct"] != "" else None,
                "dividend_note": r["dividend_note"],
            })
    return rows


def load_cached_amount(code: str) -> dict[str, float]:
    path = os.path.join(DATA_DIR, f"{code}_kline_raw.csv")
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return {r["date"]: float(r["amount"]) for r in csv.DictReader(f)}


def build_exact_adj_series(nav_rows: list[dict], amount_map: dict[str, float]) -> list[dict]:
    series = []
    adj = nav_rows[0]["nav"]
    for i, r in enumerate(nav_rows):
        nav = r["nav"]
        acc = r["acc_nav"]
        er = r["equity_return_pct"] / 100.0 if r["equity_return_pct"] is not None else None
        note = r["dividend_note"]
        if i > 0:
            pnav = nav_rows[i - 1]["nav"]
            pacc = nav_rows[i - 1]["acc_nav"]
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
        })
    return series


def elapsed_trading_minutes(now_bjt: dt.datetime) -> float:
    """Estimate elapsed A-share trading minutes (09:30-11:30, 13:00-15:00 = 240 mins)."""
    hm = now_bjt.hour * 60 + now_bjt.minute
    if hm <= 9 * 60 + 30:
        return 1.0
    if hm <= 11 * 60 + 30:
        return max(1.0, float(hm - (9 * 60 + 30)))
    if hm < 13 * 60:
        return 120.0
    if hm <= 15 * 60:
        return 120.0 + float(hm - 13 * 60)
    return 240.0


# ---------------------------------------------------------------------------
# 3. Core Three-Layer Strategy + Thermometer/Crowding Defense
# ---------------------------------------------------------------------------

def evaluate_signal(series: list[dict], live_px: float, portfolio: dict, today_str: str, is_monthly_dca_day: bool, temp_override: float | None = None) -> dict:
    prices = [r["adj_nav"] for r in series]
    rets = [prices[i] / prices[i - 1] - 1.0 for i in range(1, len(prices))]
    cur_adj = prices[-1]

    ma20 = sum(prices[-20:]) / 20.0
    ma60 = sum(prices[-60:]) / 60.0
    ma120 = sum(prices[-120:]) / 120.0
    b20 = cur_adj / ma20 - 1.0
    b60 = cur_adj / ma60 - 1.0
    b120 = cur_adj / ma120 - 1.0

    r20 = rets[-20:]
    m20 = sum(r20) / len(r20)
    vol20 = math.sqrt(sum((r - m20) ** 2 for r in r20) / max(len(r20) - 1, 1) * 243.0)

    amts = [r["amount"] for r in series if r["amount"] > 0]
    crowd_ratio = (sum(amts[-20:]) / 20.0) / (sum(amts[-243:]) / 243.0) if len(amts) >= 243 else 1.0

    # Equivalent real ETF prices for easy mobile app checking
    scale = live_px / cur_adj
    ma20_eq = ma20 * scale
    ma60_eq = ma60 * scale
    ma120_eq = ma120 * scale

    # Effective manual thermometer reading (auto-expires after manual_temp_valid_days)
    active_temp = temp_override
    temp_note = "手动覆盖"
    if active_temp is None and portfolio.get("manual_temp") is not None and portfolio.get("manual_temp_date"):
        try:
            td = dt.date.fromisoformat(portfolio["manual_temp_date"])
            age = (dt.date.fromisoformat(today_str) - td).days
            valid_days = int(portfolio.get("manual_temp_valid_days", 14))
            if 0 <= age <= valid_days:
                active_temp = float(portfolio["manual_temp"])
                temp_note = f"{active_temp:.0f}°（记录于 {portfolio['manual_temp_date']}，有效期剩余 {valid_days - age} 天）"
            else:
                temp_note = f"已过期（{portfolio['manual_temp_date']}），自动改用量化拥挤度监测"
        except Exception:
            temp_note = "自动量化拥挤度监测"
    elif active_temp is None:
        temp_note = "自动量化拥挤度监测"

    # Base Three-Layer State Machine (identical to verified backtest_engine.py)
    high_vol_surge = (vol20 > 0.20 and b20 >= 0.02)
    if b20 >= 0.045 or b60 >= 0.085 or high_vol_surge:
        mode, param, regime = "TRIM_ONLY", 0.60, ("高波冲顶减仓" if high_vol_surge else "极端过热减仓")
    elif b20 >= 0.030 or b60 >= 0.055:
        mode, param, regime = "TRIM_ONLY", 0.75, "温和过热减仓"
    elif b20 > 0.010 and b60 > 0.025:
        mode, param, regime = "HOLD_WARM", 0.50, "偏暖滞后缓冲"
    elif b20 <= -0.025 or b60 <= -0.040:
        mode, param, regime = "RELOAD_FULL", 1.00, "深度超跌抄底"
    elif ma20 < ma60 and cur_adj < ma120:
        mode, param, regime = "PACE_DCA", 0.50, "弱势下行缓买"
    elif b20 <= 0.005:
        mode, param, regime = "RELOAD_FULL", 1.00, "回踩均线回补"
    else:
        mode, param, regime = "NORMAL_BUY", 1.00, "常态稳健区间"

    # Mid-Term Thermometer / Crowding Defense Overlay (verified on 5Y 008163 backtest)
    quant_hot = (b120 >= 0.07 and crowd_ratio >= 1.40) or (b120 >= 0.10)
    manual_hot = (active_temp is not None and active_temp >= 85.0)
    if (quant_hot or manual_hot) and mode in ("NORMAL_BUY", "RELOAD_FULL") and b20 > -0.02:
        if active_temp is not None and active_temp >= 90.0:
            mode, param, regime = "PAUSE_BUY", 0.0, f"超高温防御（{active_temp:.0f}°）"
        else:
            mode, param, regime = "HOLD_WARM", 0.50, f"{regime}+高温高拥挤防御"

    # Account balance & auto-add monthly ¥4,000 if new month hasn't been booked in portfolio.json yet
    fund_val = float(portfolio["fund_val"])
    cash_pool = float(portfolio["cash_pool"])
    monthly_budget = float(portfolio["monthly_budget"])
    min_trade = float(portfolio.get("min_trade_yuan", 2000.0))

    today_ym = today_str[:7]
    last_dep_ym = str(portfolio.get("last_deposit_month") or "")
    auto_added_monthly = False
    if today_ym > last_dep_ym:
        cash_pool += monthly_budget
        auto_added_monthly = True

    total_val = fund_val + cash_pool
    cur_w = fund_val / total_val if total_val > 0 else 0.0

    # Check 7-trading-day cooldown since last rebalance
    last_rebal = str(portfolio.get("last_rebalance_date") or "").strip()
    in_cooldown = False
    days_since_rebal = 999
    if last_rebal:
        trading_dates = [r["date"] for r in series]
        dates_after = [d for d in trading_dates if d > last_rebal]
        days_since_rebal = len(dates_after)
        if days_since_rebal < 7:
            in_cooldown = True

    # Determine actionable BUY / SELL / HOLD instruction
    signal_type = "HOLD"  # BUY | SELL | MONTHLY_PAUSE | HOLD
    action_amount = 0.0
    action_summary = "当前无需申购或赎回，继续持仓吃息，蓄水池留存货基。"
    target_after_w = cur_w

    if mode == "TRIM_ONLY":
        tgt_w = param
        if cur_w - tgt_w >= 0.08:
            cand = round(fund_val - total_val * tgt_w, 0)
            if cand >= min_trade and not in_cooldown:
                signal_type = "SELL"
                action_amount = cand
                target_after_w = (fund_val - cand) / total_val
                action_summary = (
                    f"触发【{regime}】！建议今日 15:00 前赎回（或转换至南方货币基金）约 ¥{cand:,.0f} "
                    f"的 {portfolio['target_fund_code']}，将仓位从 {cur_w*100:.1f}% 降至约 {target_after_w*100:.1f}% 锁定收益。"
                )
            elif in_cooldown:
                action_summary = f"处于【{regime}】，但距上次调仓仅 {days_since_rebal} 个交易日（7日冷却期内），今日观望不操作。"
            else:
                action_summary = f"处于【{regime}】，但应减仓额 ¥{cand:,.0f} 小于最小调仓门槛 ¥{min_trade:,.0f}，今日观望。"
        elif is_monthly_dca_day:
            signal_type = "MONTHLY_PAUSE"
            action_summary = (
                f"今日为本月首个交易日（定投日），但盘面处于【{regime}】，本月 ¥{monthly_budget:,.0f} 暂不追高，"
                f"全部留存活期/货基蓄水池（当前蓄水池 ¥{cash_pool:,.0f}，仓位 {cur_w*100:.1f}%）。"
            )

    elif mode == "PAUSE_BUY":
        if is_monthly_dca_day:
            signal_type = "MONTHLY_PAUSE"
            action_summary = (
                f"今日为本月首个交易日（定投日），但触发【{regime}】，建议本月投 ¥0，"
                f"将 ¥{monthly_budget:,.0f} 全部留存活期/货基蓄水池待降温回踩（当前仓位 {cur_w*100:.1f}%）。"
            )

    elif mode in ("HOLD_WARM", "PACE_DCA"):
        if is_monthly_dca_day and cash_pool >= 500.0:
            buy_amt = round(min(cash_pool, monthly_budget * param), 0)
            signal_type = "BUY"
            action_amount = buy_amt
            target_after_w = (fund_val + buy_amt) / total_val
            action_summary = (
                f"今日为本月定投日，处于【{regime}】：建议 15:00 前半额申购 ¥{buy_amt:,.0f} 的 "
                f"{portfolio['target_fund_code']}，其余 ¥{cash_pool - buy_amt:,.0f} 留存活期蓄水池等待更好买点。"
            )

    elif mode == "RELOAD_FULL":
        if cash_pool >= 500.0 and (is_monthly_dca_day or (1.0 - cur_w >= 0.08 and cash_pool >= min_trade and not in_cooldown)):
            buy_amt = round(cash_pool, 0)
            signal_type = "BUY"
            action_amount = buy_amt
            target_after_w = 1.0
            action_summary = (
                f"触发【{regime}】！建议今日 15:00 前将活期蓄水池全部 ¥{buy_amt:,.0f} 一次性申购 "
                f"{portfolio['target_fund_code']}，仓位从 {cur_w*100:.1f}% 打满至 100%！"
            )

    elif mode == "NORMAL_BUY":
        if is_monthly_dca_day and cash_pool >= 500.0:
            buy_amt = round(cash_pool, 0)
            signal_type = "BUY"
            action_amount = buy_amt
            target_after_w = 1.0
            action_summary = (
                f"今日为本月定投日且处于【{regime}】：建议 15:00 前申购 ¥{buy_amt:,.0f} 的 "
                f"{portfolio['target_fund_code']}，仓位打满至 100% 吃红利复利。"
            )

    should_send_email = (
        signal_type in ("BUY", "SELL")
        or (signal_type == "MONTHLY_PAUSE" and bool(portfolio.get("always_email_on_monthly_dca_day", True)))
    )

    return {
        "date": today_str,
        "is_monthly_dca_day": is_monthly_dca_day,
        "live_px": live_px,
        "ma20_eq": ma20_eq,
        "ma60_eq": ma60_eq,
        "ma120_eq": ma120_eq,
        "b20": b20,
        "b60": b60,
        "b120": b120,
        "vol20": vol20,
        "crowd_ratio": crowd_ratio,
        "temp_note": temp_note,
        "mode": mode,
        "regime": regime,
        "fund_val": fund_val,
        "cash_pool": cash_pool,
        "auto_added_monthly": auto_added_monthly,
        "total_val": total_val,
        "cur_w": cur_w,
        "target_after_w": target_after_w,
        "signal_type": signal_type,
        "action_amount": action_amount,
        "action_summary": action_summary,
        "should_send_email": should_send_email,
        "trim_mod_px": min(ma20_eq * 1.030, ma60_eq * 1.055),
        "trim_ext_px": min(ma20_eq * 1.045, ma60_eq * 1.085),
        "reload_px": ma20_eq * 1.005,
        "deep_dip_px": ma20_eq * 0.975,
        "ma60_dip_px": ma60_eq,
    }


# ---------------------------------------------------------------------------
# 4. Email Rendering & QQ SMTP SSL Delivery
# ---------------------------------------------------------------------------

def build_email_content(res: dict, quote: dict, portfolio: dict, is_test: bool = False) -> tuple[str, str, str]:
    code = portfolio["target_fund_code"]
    sig = res["signal_type"]
    prefix = "[测试] " if is_test else ""

    if sig == "BUY":
        badge_bg, badge_txt = "#16a34a", "建议买入"
        subject = f"{prefix}【{code} 操作提醒·买入】15:00前建议申购 ¥{res['action_amount']:,.0f}（515450 ¥{res['live_px']:.3f}）"
    elif sig == "SELL":
        badge_bg, badge_txt = "#dc2626", "建议逢高减仓"
        subject = f"{prefix}【{code} 操作提醒·减仓】15:00前建议赎回 ¥{res['action_amount']:,.0f}（515450 ¥{res['live_px']:.3f}）"
    elif sig == "MONTHLY_PAUSE":
        badge_bg, badge_txt = "#d97706", "月度定投·高温防御"
        subject = f"{prefix}【{code} 月度定投·暂停买入】当前{res['regime']}，¥{portfolio['monthly_budget']:,.0f} 留存活期"
    else:
        badge_bg, badge_txt = "#4b5563", "持仓观望（HOLD）"
        subject = f"{prefix}【{code} 盘中监测播报】当前无需操作（515450 ¥{res['live_px']:.3f}）"

    pct_sign = "+" if quote["pct_chg"] >= 0 else ""
    auto_note = "（已自动计入本月1号转入的 ¥4,000 活期预算）" if res["auto_added_monthly"] else ""

    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><body style="margin:0;padding:16px;background:#f3f4f6;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'PingFang SC','Microsoft YaHei',sans-serif;color:#111827;">
  <div style="max-width:600px;margin:0 auto;background:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e5e7eb;">
    <div style="background:{badge_bg};color:#ffffff;padding:16px 20px;">
      <div style="font-size:12px;opacity:0.9;">{portfolio['target_fund_name']}（{code}）· {res['date']} {quote['trade_time']}</div>
      <div style="font-size:20px;font-weight:700;margin-top:4px;">{badge_txt} · {res['regime']}</div>
    </div>

    <div style="padding:20px;">
      <div style="background:#f9fafb;border-left:4px solid {badge_bg};padding:12px 14px;border-radius:6px;font-size:15px;line-height:1.6;">
        <strong>操作建议：</strong>{res['action_summary']}
      </div>

      <h3 style="font-size:14px;color:#374151;margin:18px 0 8px;">一、实时盘面指标（母 ETF 515450）</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <tr><td style="padding:6px 0;color:#6b7280;">实时价格 / 今日涨跌</td><td style="padding:6px 0;text-align:right;font-weight:600;">¥{res['live_px']:.3f}（{pct_sign}{quote['pct_chg']:.2f}%）</td></tr>
        <tr style="border-top:1px solid #f3f4f6;"><td style="padding:6px 0;color:#6b7280;">短/中期均线偏离度</td><td style="padding:6px 0;text-align:right;">Bias20 <b>{res['b20']*100:+.2f}%</b> · Bias60 <b>{res['b60']*100:+.2f}%</b> · Bias120 <b>{res['b120']*100:+.2f}%</b></td></tr>
        <tr style="border-top:1px solid #f3f4f6;"><td style="padding:6px 0;color:#6b7280;">波动率 / 成交拥挤度</td><td style="padding:6px 0;text-align:right;">20日波动 <b>{res['vol20']*100:.1f}%</b> · 成交额 <b>{res['crowd_ratio']:.2f}x</b> 年均</td></tr>
        <tr style="border-top:1px solid #f3f4f6;"><td style="padding:6px 0;color:#6b7280;">红利温度计参考</td><td style="padding:6px 0;text-align:right;">{res['temp_note']}</td></tr>
      </table>

      <h3 style="font-size:14px;color:#374151;margin:18px 0 8px;">二、你的账户仓位状态</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <tr><td style="padding:6px 0;color:#6b7280;">当前 {code} 市值</td><td style="padding:6px 0;text-align:right;font-weight:600;">¥{res['fund_val']:,.0f}</td></tr>
        <tr style="border-top:1px solid #f3f4f6;"><td style="padding:6px 0;color:#6b7280;">当前活期/货基蓄水池</td><td style="padding:6px 0;text-align:right;font-weight:600;">¥{res['cash_pool']:,.0f} {auto_note}</td></tr>
        <tr style="border-top:1px solid #f3f4f6;"><td style="padding:6px 0;color:#6b7280;">当前仓位 → 建议目标仓位</td><td style="padding:6px 0;text-align:right;font-weight:600;">{res['cur_w']*100:.1f}% → {res['target_after_w']*100:.1f}%</td></tr>
      </table>

      <h3 style="font-size:14px;color:#374151;margin:18px 0 8px;">三、下一阶段触发参考价（母 ETF 515450）</h3>
      <div style="font-size:12px;color:#4b5563;line-height:1.8;background:#f9fafb;padding:10px 12px;border-radius:6px;">
        • <b>温和过热减仓至 75%</b>：≥ ¥{res['trim_mod_px']:.3f}<br/>
        • <b>极端过热减仓至 60%</b>：≥ ¥{res['trim_ext_px']:.3f}<br/>
        • <b>回调低吸（跌破20日线-2%）</b>：≤ ¥{res['ma20_eq']*0.98:.3f}（深度超跌 ≤ ¥{res['deep_dip_px']:.3f}，60日线 ¥{res['ma60_dip_px']:.3f}）
      </div>

      <p style="font-size:12px;color:#9ca3af;margin-top:16px;line-height:1.6;">
        ⚠️ <b>场外基金提醒</b>：请在今日 <b>15:00 前</b>于基金 APP 提交操作；完成申购/赎回后，记得去 GitHub 仓库网页直接编辑 <code>portfolio.json</code> 更新最新 <code>fund_val</code>、<code>cash_pool</code> 与 <code>last_rebalance_date</code>，以便后续精准计算仓位。
      </p>
    </div>
  </div>
</body></html>"""

    plain = (
        f"[{badge_txt}] {portfolio['target_fund_name']} ({code}) | {res['date']} {quote['trade_time']}\n"
        f"操作建议：{res['action_summary']}\n\n"
        f"母ETF 515450 现价：¥{res['live_px']:.3f} ({pct_sign}{quote['pct_chg']:.2f}%)\n"
        f"Bias20={res['b20']*100:+.2f}% | Bias60={res['b60']*100:+.2f}% | Bias120={res['b120']*100:+.2f}%\n"
        f"20日波动={res['vol20']*100:.1f}% | 成交拥挤度={res['crowd_ratio']:.2f}x | 温度计={res['temp_note']}\n"
        f"账户现状：基金 ¥{res['fund_val']:,.0f} + 活期蓄水池 ¥{res['cash_pool']:,.0f} = ¥{res['total_val']:,.0f} (仓位 {res['cur_w']*100:.1f}%)\n"
        f"请在今日 15:00 前提交场外基金申购/赎回，完成后记得更新 GitHub 仓库中的 portfolio.json。\n"
    )
    return subject, plain, html


def send_qq_email(sender: str, auth_code: str, recipient: str, subject: str, plain: str, html: str):
    msg = MIMEMultipart("alternative")
    msg["From"] = email.utils.formataddr(("红利定投策略助手", sender))
    msg["To"] = recipient
    msg["Subject"] = Header(subject, "utf-8")
    msg.attach(MIMEText(plain, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))

    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL("smtp.qq.com", 465, context=ctx, timeout=20) as server:
        server.login(sender, auth_code)
        server.sendmail(sender, [recipient], msg.as_string())


def write_github_summary(res: dict, quote: dict, email_status: str):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    md = (
        f"## 008163 每日交易监测 ({res['date']} {quote['trade_time']})\n\n"
        f"- **信号结论**：`{res['signal_type']}` — **{res['regime']}**\n"
        f"- **操作建议**：{res['action_summary']}\n"
        f"- **515450 实时价**：¥{res['live_px']:.3f}（{quote['pct_chg']:+.2f}%） | "
        f"`Bias20={res['b20']*100:+.2f}%` | `Bias60={res['b60']*100:+.2f}%` | `Bias120={res['b120']*100:+.2f}%`\n"
        f"- **波动与拥挤度**：20日波动 `{res['vol20']*100:.1f}%` | 成交拥挤度 `{res['crowd_ratio']:.2f}x`\n"
        f"- **账户状态**：基金 ¥{res['fund_val']:,.0f} + 活期 ¥{res['cash_pool']:,.0f}（仓位 {res['cur_w']*100:.1f}%）\n"
        f"- **邮件推送**：{email_status}\n"
    )
    with open(summary_path, "a", encoding="utf-8") as f:
        f.write(md)


def main():
    parser = argparse.ArgumentParser(description="008163 每日 14:30 交易信号监控与 QQ 邮件提醒")
    parser.add_argument("--dry-run", action="store_true", help="仅打印检测结果与邮件预览，不真正发信")
    parser.add_argument("--force-email", action="store_true", help="即使为 HOLD 也强制发送测试邮件")
    parser.add_argument("--ignore-holiday", action="store_true", help="跳过交易日校验（用于盘前/周末手工测试）")
    parser.add_argument("--temp", type=float, default=None, help="临时覆盖南方红利温度计读数(0-100)")
    args = parser.parse_args()

    # Also support GitHub Actions workflow_dispatch env vars
    force_email = args.force_email or os.environ.get("FORCE_EMAIL", "").lower() == "true"
    ignore_holiday = args.ignore_holiday or os.environ.get("IGNORE_HOLIDAY", "").lower() == "true"
    temp_env = os.environ.get("TEMP_OVERRIDE", "").strip()
    temp_override = args.temp if args.temp is not None else (float(temp_env) if temp_env else None)

    with open(PORTFOLIO_PATH, encoding="utf-8") as f:
        portfolio = json.load(f)

    etf_code = portfolio.get("mother_etf_code", "515450")
    now_bjt = dt.datetime.now(BJT)
    today_bjt = now_bjt.strftime("%Y-%m-%d")

    print(f"[INFO] Monitor started at {now_bjt.strftime('%Y-%m-%d %H:%M:%S')} (Asia/Shanghai)")

    # 1. Fetch live intraday quote & check A-share trading-day gate
    quote = get_live_quote(etf_code)
    print(
        f"[INFO] Live Quote ({quote['source']}): {etf_code} px=¥{quote['price']:.3f} "
        f"({quote['pct_chg']:+.2f}%), prev=¥{quote['prev_close']:.3f}, "
        f"amt=¥{quote['amount']/1e8:.2f}亿, ts={quote['trade_date']} {quote['trade_time']}"
    )

    is_trading_today = (quote["trade_date"] == today_bjt and quote["volume"] > 0)
    if not is_trading_today and not ignore_holiday:
        print(f"[SKIP] 今日 ({today_bjt}) 非 A 股交易日或尚未开盘（最新行情日期 {quote['trade_date']}），静默退出。")
        return

    eval_date = quote["trade_date"] if ignore_holiday else today_bjt

    # 2. Load exact historical dividend-reinvested NAV + daily amount (online primary, repo cache fallback)
    try:
        nav_rows = fetch_hist_nav_online(etf_code)
        print(f"[INFO] Loaded {len(nav_rows)} online NAV rows ({nav_rows[0]['date']} -> {nav_rows[-1]['date']})")
    except Exception as e:
        print(f"[WARN] Online NAV fetch failed ({e}), falling back to local cache.")
        nav_rows = load_cached_nav(etf_code)
        if not nav_rows:
            raise

    try:
        amt_map = fetch_hist_amount_online(etf_code)
    except Exception as e:
        print(f"[WARN] Online kline amount fetch failed ({e}), falling back to local cache.")
        amt_map = load_cached_amount(etf_code)

    series = build_exact_adj_series(nav_rows, amt_map)
    last_hist_date = series[-1]["date"]

    # 3. Synthesize live intraday bar if quote date is newer than last settled official NAV
    if quote["trade_date"] > last_hist_date and quote["prev_close"] > 0:
        elapsed = elapsed_trading_minutes(now_bjt) if quote["trade_date"] == today_bjt else 240.0
        est_full_day_amt = quote["amount"] * (240.0 / max(elapsed, 30.0))
        live_adj_nav = series[-1]["adj_nav"] * (quote["price"] / quote["prev_close"])
        prev_trading_day = last_hist_date
        series.append({
            "date": quote["trade_date"],
            "nav": quote["price"],
            "adj_nav": live_adj_nav,
            "amount": est_full_day_amt,
        })
        print(f"[INFO] Appended intraday bar {quote['trade_date']}: adj_nav={live_adj_nav:.4f}, est_amt=¥{est_full_day_amt/1e8:.2f}亿")
    else:
        prev_trading_day = series[-2]["date"] if len(series) >= 2 else last_hist_date

    # Detect monthly 1st trading day automatically (handles weekends & Jan 1 / Oct 1 holidays!)
    is_monthly_dca_day = (eval_date[:7] != prev_trading_day[:7])

    # 4. Evaluate signal
    res = evaluate_signal(series, quote["price"], portfolio, eval_date, is_monthly_dca_day, temp_override=temp_override)

    print("-" * 70)
    print(f"信号结论 : {res['signal_type']} | 状态: {res['regime']} (mode={res['mode']})")
    print(f"操作建议 : {res['action_summary']}")
    print(f"核心指标 : 现价 ¥{res['live_px']:.3f} | Bias20={res['b20']*100:+.2f}% | Bias60={res['b60']*100:+.2f}% | Bias120={res['b120']*100:+.2f}%")
    print(f"风险拥挤 : 20日波动={res['vol20']*100:.1f}% | 成交拥挤度={res['crowd_ratio']:.2f}x | 温度计={res['temp_note']}")
    print(f"账户仓位 : 基金 ¥{res['fund_val']:,.0f} + 活期 ¥{res['cash_pool']:,.0f} = ¥{res['total_val']:,.0f} ({res['cur_w']*100:.1f}%)")
    print(f"是否发信 : {'是' if (res['should_send_email'] or force_email) else '否（静默跳过）'}")
    print("-" * 70)

    subject, plain, html = build_email_content(res, quote, portfolio, is_test=force_email)

    if args.dry_run:
        print("\n[DRY-RUN EMAIL PREVIEW]")
        print("Subject:", subject)
        print(plain)
        return

    email_status = "未触发买卖信号，静默未发送"
    if res["should_send_email"] or force_email:
        sender = os.environ.get("QQ_EMAIL", "").strip()
        auth_code = os.environ.get("QQ_SMTP_AUTH_CODE", "").strip()
        recipient = os.environ.get("RECIPIENT_EMAIL", "").strip() or sender or "248509700@qq.com"
        if not sender or not auth_code:
            raise RuntimeError(
                "Missing GitHub Secrets: please configure QQ_EMAIL and QQ_SMTP_AUTH_CODE in Repository Secrets."
            )
        send_qq_email(sender, auth_code, recipient, subject, plain, html)
        email_status = f"已发送至 {recipient}（主题：{subject}）"
        print(f"[OK] Email sent successfully to {recipient}")
    else:
        print("[OK] No buy/sell action required today; staying silent.")

    write_github_summary(res, quote, email_status)


if __name__ == "__main__":
    main()
