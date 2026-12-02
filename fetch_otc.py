#!/usr/bin/env python3
"""Fetch official NAV history for OTC feeder funds 008163 (A) and 008164 (C)."""

import os
import sys

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from fetch_data import DATA_DIR, fetch_fund_pingzhong, save_csv


def main():
    for code, name in [
        ("008163", "南方标普中国A股大盘红利低波50ETF联接A"),
        ("008164", "南方标普中国A股大盘红利低波50ETF联接C"),
    ]:
        print(f"Fetching OTC fund {code} ({name})...")
        rows = fetch_fund_pingzhong(code)
        save_csv(os.path.join(DATA_DIR, f"{code}_nav.csv"), rows)
        divs = [r for r in rows if r["dividend_note"]]
        print(
            f"  Rows: {len(rows)} ({rows[0]['date']} -> {rows[-1]['date']}), "
            f"last_nav={rows[-1]['nav']}, divs={len(divs)}"
        )


if __name__ == "__main__":
    main()
