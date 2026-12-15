"""台股戰情資料庫歷史回補工具。

共用 update_data.py 的資料抓取邏輯，支援：
- 回補過去一年以上（預設 360 個交易日）上市＋上櫃個股行情，重算完整市場寬度
- 回補上市＋上櫃三大法人買賣超、融資餘額與外資台指期未平倉淨口數
- 回補最近數個交易日之上市細分類股流向（確保比重差有真實前日基準）
- 自動跳過已完整存在的日期，並於重算市場寬度後精簡過舊個股明細以控制 DB 體積
"""

import time
import argparse
import requests

from update_data import (
    init_db,
    get_trading_dates,
    fetch_stocks_for_date,
    fetch_chips_for_date,
    fetch_sector_flow_for_date,
    recompute_market_breadth,
    prune_old_stock_daily,
    remove_weekend_dirty_dates,
)


def main():
    parser = argparse.ArgumentParser(description="台股戰情資料庫歷史回補工具")
    parser.add_argument("--days", type=int, default=360, help="回補過去幾個交易日（預設 360 天，約 1.5 年）")
    parser.add_argument("--sector-days", type=int, default=10, help="回補最近幾個交易日之類股流向（預設 10 天）")
    parser.add_argument("--delay", type=float, default=0.8, help="每日請求間隔秒數（預設 0.8 秒）")
    parser.add_argument("--no-prune", action="store_true", help="回補完畢後不精簡舊 stock_daily 明細")
    args = parser.parse_args()

    conn = init_db()
    remove_weekend_dirty_dates(conn)

    dates = get_trading_dates(args.days)
    if not dates:
        print("無法取得交易日清單，結束回補。")
        conn.close()
        return

    # 盤點目前各日期之上市/上櫃個股筆數與籌碼完整度
    twse_counts = dict(
        conn.execute("SELECT date, COUNT(*) FROM stock_daily WHERE market = 'TWSE' GROUP BY date").fetchall()
    )
    tpex_counts = dict(
        conn.execute("SELECT date, COUNT(*) FROM stock_daily WHERE market = 'TPEx' GROUP BY date").fetchall()
    )
    chips_map = {
        r[0]: (r[1], r[2])
        for r in conn.execute("SELECT date, foreign_futures_oi, otc_margin_balance FROM chips_daily").fetchall()
    }

    twse_s = requests.Session()
    tpex_s = requests.Session()
    taifex_s = requests.Session()

    print(f"預計檢查 {len(dates)} 個交易日 ({dates[0]} ~ {dates[-1]})")
    sector_target_dates = set(dates[-args.sector_days :])

    for idx, d in enumerate(dates, 1):
        need_twse = twse_counts.get(d, 0) < 500
        need_tpex = tpex_counts.get(d, 0) < 400
        chip_state = chips_map.get(d)
        need_chips = (
            chip_state is None
            or chip_state[0] in (None, 0)
            or chip_state[1] in (None, 0)
        )

        if not need_twse and not need_tpex and not need_chips:
            continue

        msg_parts = []
        if need_twse or need_tpex:
            t_cnt, o_cnt = fetch_stocks_for_date(
                conn, d, twse_s, tpex_s, need_twse=need_twse, need_tpex=need_tpex
            )
            msg_parts.append(f"個股(TWSE:{t_cnt}, TPEx:{o_cnt})")

        if need_chips:
            ok = fetch_chips_for_date(conn, d, twse_s, tpex_s, taifex_s)
            msg_parts.append("籌碼OK" if ok else "籌碼略過")

        print(f"[{idx}/{len(dates)}] {d} -> " + " | ".join(msg_parts), flush=True)
        time.sleep(args.delay)

    # 先重算所有已存在 stock_daily 日期的市場寬度（確保完整一年以上）
    print("正在重算每日 52 週新高/新低與漲跌停市場寬度...", flush=True)
    updated_b = recompute_market_breadth(conn)
    print(f"完成！共更新 {updated_b} 個交易日的市場寬度紀錄。", flush=True)

    # 回補最近 N 天類股資金流向（排除母類，並由舊到新計算正確的比重差）
    print(f"正在更新最近 {len(sector_target_dates)} 個交易日之細分類股流向...", flush=True)
    for d in sorted(sector_target_dates):
        scnt = fetch_sector_flow_for_date(conn, d, twse_s)
        print(f"  [類股] {d}: {scnt} 個細分類股", flush=True)
        time.sleep(0.5)

    # 清除舊版殘留之母類資料，避免影響歷史查詢
    conn.execute("DELETE FROM sector_flow WHERE sector IN ('電子', '化學生技醫療')")
    conn.commit()

    if not args.no_prune:
        prune_old_stock_daily(conn)

    conn.close()
    print("歷史回補全部完成！", flush=True)


if __name__ == "__main__":
    main()
