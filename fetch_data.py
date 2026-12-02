#!/usr/bin/env python3
"""Fetch historical daily price and NAV data for candidate dividend ETFs and indices."""

import csv
import datetime as dt
import json
import os
import re
import ssl
import sys
import urllib.parse
import urllib.request

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(DATA_DIR, exist_ok=True)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://quote.eastmoney.com/",
}

ETFS = {
    "515080": {"name": "中证红利ETF", "secid": "1.515080", "index_name": "中证红利"},
    "512890": {"name": "红利低波ETF", "secid": "1.512890", "index_name": "中证红利低波"},
    "515450": {"name": "南方标普红利低波50ETF", "secid": "1.515450", "index_name": "标普中国A股大盘红利低波50"},
}

INDICES = {
    "000300": {"name": "沪深300", "secid": "1.000300"},
    "000922": {"name": "中证红利价格指数", "secid": "1.000922"},
}


def http_get(url: str, headers: dict | None = None, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers=headers or HEADERS)
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_eastmoney_kline(secid: str, fqt: int, beg: str = "20180101", end: str = "20500101"):
    """Fetch daily kline from Eastmoney push2his API. fqt: 0=raw, 1=qfq, 2=hfq."""
    params = urllib.parse.urlencode({
        "secid": secid,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        "klt": "101",
        "fqt": str(fqt),
        "beg": beg,
        "end": end,
        "lmt": "10000",
    })
    url = f"https://push2his.eastmoney.com/api/qt/stock/kline/get?{params}"
    text = http_get(url)
    payload = json.loads(text)
    data = payload.get("data") or {}
    klines = data.get("klines") or []
    rows = []
    for line in klines:
        parts = line.split(",")
        if len(parts) >= 11:
            rows.append({
                "date": parts[0],
                "open": float(parts[1]),
                "close": float(parts[2]),
                "high": float(parts[3]),
                "low": float(parts[4]),
                "volume": float(parts[5]),
                "amount": float(parts[6]),
                "amplitude": float(parts[7]),
                "pct_chg": float(parts[8]),
                "chg": float(parts[9]),
                "turnover": float(parts[10]),
            })
    return data.get("name", ""), rows


def fetch_fund_pingzhong(code: str):
    """Fetch official fund NAV trend (with daily equityReturn & dividend info) from Eastmoney fund JS."""
    url = f"https://fund.eastmoney.com/pingzhongdata/{code}.js"
    headers = dict(HEADERS)
    headers["Referer"] = f"https://fund.eastmoney.com/{code}.html"
    text = http_get(url, headers=headers)

    m_nw = re.search(r"var\s+Data_netWorthTrend\s*=\s*(\[.*?\]);", text, re.S)
    m_ac = re.search(r"var\s+Data_ACWorthTrend\s*=\s*(\[.*?\]);", text, re.S)
    nw = json.loads(m_nw.group(1)) if m_nw else []
    ac = json.loads(m_ac.group(1)) if m_ac else []

    ac_map = {}
    for item in ac:
        if len(item) >= 2 and item[1] is not None:
            d = dt.datetime.fromtimestamp(item[0] / 1000.0, tz=dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d")
            ac_map[d] = float(item[1])

    rows = []
    adj_nav = 1.0
    prev_nav = None
    for idx, item in enumerate(nw):
        ts = item["x"]
        d = dt.datetime.fromtimestamp(ts / 1000.0, tz=dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d")
        nav = float(item["y"])
        eq_ret = item.get("equityReturn")
        unit_money = str(item.get("unitMoney") or "").strip()

        if idx == 0:
            adj_nav = nav
        else:
            if eq_ret is not None and eq_ret != "":
                adj_nav = adj_nav * (1.0 + float(eq_ret) / 100.0)
            elif prev_nav and prev_nav > 0:
                adj_nav = adj_nav * (nav / prev_nav)
        prev_nav = nav

        rows.append({
            "date": d,
            "nav": nav,
            "acc_nav": ac_map.get(d, ""),
            "equity_return_pct": eq_ret if eq_ret is not None else "",
            "adj_nav": round(adj_nav, 6),
            "dividend_note": unit_money,
        })
    return rows


def save_csv(path: str, rows: list[dict]):
    if not rows:
        return
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def main():
    summary = {}
    for code, meta in ETFS.items():
        print(f"Fetching ETF {code} ({meta['name']})...")
        item_summary = {"name": meta["name"], "index_name": meta["index_name"]}

        # 1. Fund NAV + exact reinvested adj_nav
        try:
            nav_rows = fetch_fund_pingzhong(code)
            save_csv(os.path.join(DATA_DIR, f"{code}_nav.csv"), nav_rows)
            item_summary["nav_count"] = len(nav_rows)
            if nav_rows:
                item_summary["nav_start"] = nav_rows[0]["date"]
                item_summary["nav_end"] = nav_rows[-1]["date"]
                item_summary["last_nav"] = nav_rows[-1]["nav"]
                item_summary["last_adj_nav"] = nav_rows[-1]["adj_nav"]
                divs = [r for r in nav_rows if r["dividend_note"]]
                item_summary["dividend_events"] = len(divs)
            print(f"  NAV rows: {len(nav_rows)} ({item_summary.get('nav_start')} -> {item_summary.get('nav_end')}), divs: {item_summary.get('dividend_events')}")
        except Exception as e:
            print(f"  NAV fetch error for {code}: {e}", file=sys.stderr)
            item_summary["nav_error"] = str(e)

        # 2. Exchange klines (raw, qfq, hfq)
        for label, fqt in [("raw", 0), ("qfq", 1), ("hfq", 2)]:
            try:
                api_name, krows = fetch_eastmoney_kline(meta["secid"], fqt=fqt)
                save_csv(os.path.join(DATA_DIR, f"{code}_kline_{label}.csv"), krows)
                item_summary[f"kline_{label}_count"] = len(krows)
                if krows:
                    item_summary[f"kline_{label}_start"] = krows[0]["date"]
                    item_summary[f"kline_{label}_end"] = krows[-1]["date"]
                    item_summary[f"kline_{label}_last_close"] = krows[-1]["close"]
                if label == "hfq":
                    print(f"  Kline ({api_name}) {label}: {len(krows)} rows ({krows[0]['date'] if krows else None} -> {krows[-1]['date'] if krows else None})")
            except Exception as e:
                print(f"  Kline {label} fetch error for {code}: {e}", file=sys.stderr)
                item_summary[f"kline_{label}_error"] = str(e)

        summary[code] = item_summary

    for code, meta in INDICES.items():
        print(f"Fetching Index {code} ({meta['name']})...")
        try:
            api_name, krows = fetch_eastmoney_kline(meta["secid"], fqt=0)
            save_csv(os.path.join(DATA_DIR, f"idx_{code}.csv"), krows)
            summary[f"idx_{code}"] = {
                "name": api_name or meta["name"],
                "count": len(krows),
                "start": krows[0]["date"] if krows else None,
                "end": krows[-1]["date"] if krows else None,
                "last_close": krows[-1]["close"] if krows else None,
            }
            print(f"  Index {code}: {len(krows)} rows ({krows[0]['date'] if krows else None} -> {krows[-1]['date'] if krows else None})")
        except Exception as e:
            print(f"  Index {code} fetch error: {e}", file=sys.stderr)
            summary[f"idx_{code}"] = {"error": str(e)}

    with open(os.path.join(DATA_DIR, "fetch_summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print("\nSaved fetch_summary.json successfully.")


if __name__ == "__main__":
    main()
