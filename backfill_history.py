import os
import time
import sqlite3
import argparse
import datetime
import requests
import yfinance as yf
import pandas as pd

DB_PATH = "data/war_room.db"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def init_db():
    os.makedirs("data", exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS stock_daily (
            date TEXT, code TEXT, market TEXT,
            close REAL, high REAL, low REAL, change_pct REAL,
            PRIMARY KEY (date, code)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS market_breadth (
            date TEXT PRIMARY KEY,
            nh_52w INTEGER, nl_52w INTEGER,
            limit_up INTEGER, limit_down INTEGER
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS chips_daily (
            date TEXT PRIMARY KEY,
            foreign_net REAL, trust_net REAL, dealer_net REAL,
            margin_balance REAL, margin_diff REAL,
            foreign_futures_oi INTEGER,
            otc_foreign_net REAL DEFAULT 0,
            otc_trust_net REAL DEFAULT 0,
            otc_dealer_net REAL DEFAULT 0,
            otc_margin_balance REAL DEFAULT 0,
            otc_margin_diff REAL DEFAULT 0
        )
    """)
    existing_cols = {row[1] for row in c.execute("PRAGMA table_info(chips_daily)")}
    for col in ["otc_foreign_net", "otc_trust_net", "otc_dealer_net", "otc_margin_balance", "otc_margin_diff"]:
        if col not in existing_cols:
            c.execute(f"ALTER TABLE chips_daily ADD COLUMN {col} REAL DEFAULT 0")
    conn.commit()
    return conn


def to_float(val):
    try:
        s = str(val).replace(",", "").replace("+", "").replace("%", "").strip()
        if s in ("", "--", "---", "N/A", "X"):
            return None
        return float(s)
    except Exception:
        return None


def to_roc_date(date_str: str) -> str:
    dt = datetime.datetime.strptime(date_str, "%Y-%m-%d")
    return f"{dt.year - 1911}/{dt.month:02d}/{dt.day:02d}"


def get_trading_dates(days: int) -> list[str]:
    df = yf.Ticker("^TWII").history(period="2y")
    dates = df.index.tz_localize(None).strftime("%Y-%m-%d").tolist()
    return dates[-days:]


def backfill_stocks_for_date(conn, date_str: str):
    ymd = date_str.replace("-", "")
    roc = to_roc_date(date_str)
    rows = []

    try:
        url = f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&date={ymd}&type=ALLBUT0999"
        res = requests.get(url, headers=HEADERS, timeout=20).json()
        if res.get("stat") == "OK":
            for tbl in res.get("tables", []):
                if "每日收盤行情" in tbl.get("title", ""):
                    for r in tbl.get("data", []):
                        code = str(r[0]).strip()
                        if len(code) != 4 or not code.isdigit():
                            continue
                        high, low, close = to_float(r[6]), to_float(r[7]), to_float(r[8])
                        sign = -1 if "-" in str(r[9]) else 1
                        chg = (to_float(r[10]) or 0.0) * sign
                        if not close:
                            continue
                        prev = close - chg
                        pct = (chg / prev * 100) if prev > 0 else 0
                        rows.append((date_str, code, "TWSE", close, high or close, low or close, round(pct, 2)))
    except Exception as e:
        print(f"  [TWSE 個股失敗 {date_str}] {e}")

    time.sleep(1.5)

    try:
        url = f"https://www.tpex.org.tw/web/stock/aftertrading/daily_close_quotes/stk_quote_result.php?l=zh-tw&d={roc}"
        res = requests.get(url, headers=HEADERS, timeout=20).json()
        for r in res.get("aaData", []):
            code = str(r[0]).strip()
            if len(code) != 4 or not code.isdigit():
                continue
            close, chg = to_float(r[2]), to_float(r[3])
            high, low = to_float(r[5]), to_float(r[6])
            if not close or chg is None:
                continue
            prev = close - chg
            pct = (chg / prev * 100) if prev > 0 else 0
            rows.append((date_str, code, "TPEx", close, high or close, low or close, round(pct, 2)))
    except Exception as e:
        print(f"  [TPEx 個股失敗 {date_str}] {e}")

    if rows:
        conn.executemany("INSERT OR REPLACE INTO stock_daily VALUES (?,?,?,?,?,?,?)", rows)
        conn.commit()
    return len(rows)


def backfill_chips_for_date(conn, date_str: str):
    ymd = date_str.replace("-", "")
    roc = to_roc_date(date_str)

    f_net = t_net = d_net = 0.0
    m_bal = m_diff = 0.0
    otc_f = otc_t = otc_d = 0.0
    otc_m_bal = otc_m_diff = 0.0
    futures_oi = 0

    try:
        res = requests.get(f"https://www.twse.com.tw/rwd/zh/fund/BFI82U?response=json&dayDate={ymd}", headers=HEADERS, timeout=15).json()
        if res.get("stat") == "OK":
            for r in res.get("data", []):
                name, diff = r[0], to_float(r[3]) or 0.0
                if "外資及陸資(不含" in name:
                    f_net += diff / 1e8
                elif "投信" in name:
                    t_net += diff / 1e8
                elif "自營商" in name:
                    d_net += diff / 1e8
    except Exception:
        pass

    try:
        res = requests.get(f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?response=json&date={ymd}&selectType=MS", headers=HEADERS, timeout=15).json()
        if res.get("stat") == "OK":
            for tbl in res.get("tables", []):
                for r in tbl.get("data", []):
                    if "融資金額" in str(r[0]):
                        prev_b, curr_b = to_float(r[4]) or 0.0, to_float(r[5]) or 0.0
                        m_bal = round(curr_b / 1e5, 2)
                        m_diff = round((curr_b - prev_b) / 1e5, 2)
    except Exception:
        pass

    time.sleep(1.0)

    try:
        res = requests.get(f"https://www.tpex.org.tw/web/stock/3insti/3insti_summary/3itrdsum_result.php?l=zh-tw&t=D&d={roc}", headers=HEADERS, timeout=15).json()
        for r in res.get("aaData", []):
            name, diff = str(r[0]), to_float(r[3]) or 0.0
            if "外資及陸資" in name and "合計" not in name:
                otc_f += diff / 1e8
            elif "投信" in name:
                otc_t += diff / 1e8
            elif "自營商" in name and "合計" not in name:
                otc_d += diff / 1e8
    except Exception:
        pass

    try:
        res = requests.get(f"https://www.tpex.org.tw/web/stock/margin_trading/margin_balance/margin_bal_result.php?l=zh-tw&d={roc}", headers=HEADERS, timeout=15).json()
        for r in res.get("tfootData_two", []):
            if "融資金額" in str(r[0]):
                prev_b, curr_b = to_float(r[1]) or 0.0, to_float(r[5]) or 0.0
                otc_m_bal = round(curr_b / 1e5, 2)
                otc_m_diff = round((curr_b - prev_b) / 1e5, 2)
    except Exception:
        pass

    try:
        q_date = date_str.replace("-", "/")
        resp = requests.post(
            "https://www.taifex.com.tw/cht/3/futContractsDate",
            data={"queryType": "1", "doQuery": "1", "queryDate": q_date, "commodityId": "TXF"},
            headers=HEADERS, timeout=15
        )
        tables = pd.read_html(resp.text)
        for tbl in tables:
            flat = tbl.astype(str)
            mask = flat.apply(lambda row: row.str.contains("外資").any(), axis=1)
            if mask.any():
                row_vals = tbl[mask].iloc[0].tolist()
                oi_val = to_float(row_vals[-2])
                if oi_val is not None:
                    futures_oi = int(oi_val)
                    break
    except Exception:
        pass

    if any([f_net, t_net, m_bal, otc_f, otc_m_bal, futures_oi]):
        conn.execute(
            "INSERT OR REPLACE INTO chips_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (date_str, round(f_net, 2), round(t_net, 2), round(d_net, 2),
             m_bal, m_diff, futures_oi,
             round(otc_f, 2), round(otc_t, 2), round(otc_d, 2), otc_m_bal, otc_m_diff)
        )
        conn.commit()


def recompute_market_breadth(conn):
    print("正在重算每日 52 週新高/新低與漲跌停趨勢...")
    df = pd.read_sql_query("SELECT date, code, high, low, change_pct FROM stock_daily ORDER BY date ASC", conn)
    if df.empty:
        return

    df["max_52w"] = df.groupby("code")["high"].transform(lambda s: s.rolling(250, min_periods=20).max())
    df["min_52w"] = df.groupby("code")["low"].transform(lambda s: s.rolling(250, min_periods=20).min())

    df["is_nh"] = (df["high"] >= df["max_52w"]) & df["max_52w"].notna()
    df["is_nl"] = (df["low"] <= df["min_52w"]) & df["min_52w"].notna()
    df["is_lu"] = df["change_pct"] >= 9.5
    df["is_ld"] = df["change_pct"] <= -9.5

    agg = df.groupby("date").agg(
        nh_52w=("is_nh", "sum"),
        nl_52w=("is_nl", "sum"),
        limit_up=("is_lu", "sum"),
        limit_down=("is_ld", "sum"),
    ).reset_index()

    rows = [
        (r["date"], int(r["nh_52w"]), int(r["nl_52w"]), int(r["limit_up"]), int(r["limit_down"]))
        for _, r in agg.iterrows()
    ]
    conn.executemany("INSERT OR REPLACE INTO market_breadth VALUES (?,?,?,?,?)", rows)
    conn.commit()
    print(f"完成！共更新 {len(rows)} 個交易日的市場寬度紀錄。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="台股戰情資料庫歷史回補工具")
    parser.add_argument("--days", type=int, default=260, help="回補過去幾個交易日 (預設 260 天)")
    args = parser.parse_args()

    conn = init_db()
    dates = get_trading_dates(args.days)

    done_stocks = {r[0] for r in conn.execute("SELECT DISTINCT date FROM stock_daily")}
    done_chips = {r[0] for r in conn.execute("SELECT DISTINCT date FROM chips_daily")}

    print(f"預計檢查 {len(dates)} 個交易日 ({dates[0]} ~ {dates[-1]})")
    for idx, d in enumerate(dates, 1):
        need_s = d not in done_stocks
        need_c = d not in done_chips
        if not need_s and not need_c:
            continue
        print(f"[{idx}/{len(dates)}] 回補 {d} ...")
        if need_s:
            cnt = backfill_stocks_for_date(conn, d)
            print(f"  -> 個股寫入 {cnt} 筆")
        if need_c:
            backfill_chips_for_date(conn, d)
        time.sleep(2.5)

    recompute_market_breadth(conn)
    conn.close()