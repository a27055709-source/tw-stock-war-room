import os
import sqlite3
import datetime
import requests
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
    c.execute("""
        CREATE TABLE IF NOT EXISTS sector_flow (
            date TEXT, sector TEXT,
            amount_bn REAL, weight_pct REAL, weight_diff REAL, change_pct REAL,
            PRIMARY KEY (date, sector)
        )
    """)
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


def get_latest_twse_date():
    now = datetime.datetime.utcnow() + datetime.timedelta(hours=8)
    return now.strftime("%Y-%m-%d"), now.strftime("%Y%m%d")


def fetch_breadth(conn, date_str):
    rows = []
    limit_up, limit_down = 0, 0

    try:
        r = requests.get(
            "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
            headers=HEADERS, timeout=20
        ).json()
        for item in r:
            code = item.get("Code", "")
            if len(code) != 4 or not code.isdigit():
                continue
            close = to_float(item.get("ClosingPrice"))
            high = to_float(item.get("HighestPrice"))
            low = to_float(item.get("LowestPrice"))
            change = to_float(item.get("Change"))
            if not close or change is None:
                continue
            prev = close - change
            pct = (change / prev * 100) if prev > 0 else 0
            if pct >= 9.5:
                limit_up += 1
            elif pct <= -9.5:
                limit_down += 1
            rows.append((date_str, code, "TWSE", close, high or close, low or close, round(pct, 2)))
    except Exception as e:
        print(f"[TWSE 個股抓取失敗] {e}")

    try:
        r = requests.get(
            "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
            headers=HEADERS, timeout=20
        ).json()
        for item in r:
            code = item.get("SecuritiesCompanyCode", "")
            if len(code) != 4 or not code.isdigit():
                continue
            close = to_float(item.get("Close"))
            high = to_float(item.get("High"))
            low = to_float(item.get("Low"))
            change = to_float(item.get("Change"))
            if not close or change is None:
                continue
            prev = close - change
            pct = (change / prev * 100) if prev > 0 else 0
            if pct >= 9.5:
                limit_up += 1
            elif pct <= -9.5:
                limit_down += 1
            rows.append((date_str, code, "TPEx", close, high or close, low or close, round(pct, 2)))
    except Exception as e:
        print(f"[TPEx 個股抓取失敗] {e}")

    if not rows:
        print("今日無個股資料（可能為休市日）")
        return

    c = conn.cursor()
    c.executemany("INSERT OR REPLACE INTO stock_daily VALUES (?,?,?,?,?,?,?)", rows)
    conn.commit()

    one_year_ago = (datetime.datetime.strptime(date_str, "%Y-%m-%d") - datetime.timedelta(days=365)).strftime("%Y-%m-%d")
    df_hist = pd.read_sql_query(
        "SELECT code, MAX(high) AS max_52w, MIN(low) AS min_52w, COUNT(*) AS cnt "
        "FROM stock_daily WHERE date >= ? AND date <= ? GROUP BY code",
        conn, params=(one_year_ago, date_str)
    )
    df_today = pd.read_sql_query(
        "SELECT code, high, low FROM stock_daily WHERE date = ?",
        conn, params=(date_str,)
    )
    merged = df_today.merge(df_hist, on="code", how="inner")
    valid = merged[merged["cnt"] >= 20]
    nh_52w = int((valid["high"] >= valid["max_52w"]).sum())
    nl_52w = int((valid["low"] <= valid["min_52w"]).sum())

    c.execute(
        "INSERT OR REPLACE INTO market_breadth VALUES (?,?,?,?,?)",
        (date_str, nh_52w, nl_52w, limit_up, limit_down)
    )
    conn.commit()
    print(f"[寬度更新] {date_str}: 漲停 {limit_up}, 跌停 {limit_down}, 52W新高 {nh_52w}, 新低 {nl_52w}")


def fetch_chips(conn, date_str, ymd):
    foreign_net = trust_net = dealer_net = 0.0
    margin_bal = margin_diff = 0.0
    futures_oi = 0

    try:
        url = f"https://www.twse.com.tw/rwd/zh/fund/BFI82U?response=json&dayDate={ymd}"
        res = requests.get(url, headers=HEADERS, timeout=15).json()
        if res.get("stat") == "OK":
            for row in res.get("data", []):
                name, diff = row[0], to_float(row[3]) or 0.0
                if "外資及陸資(不含" in name:
                    foreign_net += diff / 1e8
                elif "投信" in name:
                    trust_net += diff / 1e8
                elif "自營商" in name:
                    dealer_net += diff / 1e8
    except Exception as e:
        print(f"[三大法人抓取失敗] {e}")

    try:
        url = f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?response=json&date={ymd}&selectType=MS"
        res = requests.get(url, headers=HEADERS, timeout=15).json()
        if res.get("stat") == "OK":
            for tbl in res.get("tables", []):
                for row in tbl.get("data", []):
                    if "融資金額" in str(row[0]):
                        prev_bal = to_float(row[4]) or 0.0
                        curr_bal = to_float(row[5]) or 0.0
                        margin_bal = round(curr_bal / 1e5, 2)
                        margin_diff = round((curr_bal - prev_bal) / 1e5, 2)
    except Exception as e:
        print(f"[融資餘額抓取失敗] {e}")

    try:
        url = "https://openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
        res = requests.get(url, headers=HEADERS, timeout=15).json()
        for row in res:
            if row.get("ContractCode") == "TX" and "外資" in str(row.get("Item", "")):
                oi_val = to_float(row.get("OpenInterestNetLot"))
                if oi_val is not None:
                    futures_oi = int(oi_val)
                    break
    except Exception as e:
        print(f"[期貨未平倉抓取失敗] {e}")

    if any([foreign_net, trust_net, dealer_net, margin_bal, futures_oi]):
        c = conn.cursor()
        c.execute(
            """INSERT OR REPLACE INTO chips_daily
               (date, foreign_net, trust_net, dealer_net, margin_balance, margin_diff, foreign_futures_oi)
               VALUES (?,?,?,?,?,?,?)""",
            (date_str, round(foreign_net, 2), round(trust_net, 2), round(dealer_net, 2),
             margin_bal, margin_diff, futures_oi)
        )
        conn.commit()
        print(f"[籌碼更新] {date_str}: 外資 {foreign_net:.1f}億, 融資增減 {margin_diff:.2f}億, 外資期貨 {futures_oi}口")


def fetch_sector_flow(conn, date_str, ymd):
    try:
        r_amt = requests.get(
            f"https://www.twse.com.tw/rwd/zh/afterTrading/BFIAMU?response=json&date={ymd}",
            headers=HEADERS, timeout=15
        ).json()
        r_idx = requests.get(
            f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&date={ymd}&type=IND",
            headers=HEADERS, timeout=15
        ).json()

        if r_amt.get("stat") != "OK":
            return

        pct_map = {}
        for tbl in r_idx.get("tables", []):
            for row in tbl.get("data", []):
                if len(row) >= 5:
                    name = str(row[0]).replace("類指數", "").replace("指數", "").strip()
                    pct = to_float(row[4])
                    if pct is not None:
                        pct_map[name] = pct

        raw_sectors = []
        total_amt = 0.0
        for row in r_amt.get("data", []):
            name = str(row[0]).replace("類指數", "").replace("類", "").strip()
            amt = to_float(row[2]) or 0.0
            if amt > 0 and "合計" not in name and "總計" not in name:
                raw_sectors.append((name, amt))
                total_amt += amt

        if total_amt == 0:
            return

        prev_df = pd.read_sql_query(
            "SELECT sector, weight_pct FROM sector_flow WHERE date = "
            "(SELECT MAX(date) FROM sector_flow WHERE date < ?)",
            conn, params=(date_str,)
        )
        prev_map = dict(zip(prev_df["sector"], prev_df["weight_pct"]))

        records = []
        for name, amt in raw_sectors:
            w_pct = round(amt / total_amt * 100, 2)
            w_diff = round(w_pct - prev_map.get(name, w_pct), 2)
            chg = pct_map.get(name, 0.0)
            if chg == 0.0:
                for k, v in pct_map.items():
                    if name in k or k in name:
                        chg = v
                        break
            records.append((date_str, name, round(amt / 1e8, 2), w_pct, w_diff, chg))

        c = conn.cursor()
        c.executemany("INSERT OR REPLACE INTO sector_flow VALUES (?,?,?,?,?,?)", records)
        conn.commit()
        print(f"[類股更新] {date_str}: 共寫入 {len(records)} 個類股")
    except Exception as e:
        print(f"[類股抓取失敗] {e}")


if __name__ == "__main__":
    conn = init_db()
    date_str, ymd = get_latest_twse_date()
    fetch_breadth(conn, date_str)
    fetch_chips(conn, date_str, ymd)
    fetch_sector_flow(conn, date_str, ymd)
    conn.close()