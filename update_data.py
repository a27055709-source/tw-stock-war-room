"""台股戰情資料庫每日更新與共用資料抓取模組。

負責抓取以下盤後資料並寫入 SQLite (`data/war_room.db`)：
1. 上市 (TWSE) + 上櫃 (TPEx) 每日個股收盤價 -> 計算 52 週新高/新低與漲跌停市場寬度
2. 上市 + 上櫃三大法人買賣超、融資餘額與增減、期交所 (TAIFEX) 外資台指期未平倉淨口數
3. 上市 32 個細分類股成交值、成交比重、比重增減與漲跌幅（排除重複加總的母類）
"""

import io
import os
import time
import sqlite3
import datetime
from concurrent.futures import ThreadPoolExecutor

import requests
import yfinance as yf
import pandas as pd

DB_PATH = "data/war_room.db"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

# TWSE BFIAMU 中「電子」與「化學生技醫療」為其細分子類的加總母類，排除以避免比重重複計算
EXCLUDED_PARENT_SECTORS = {"電子", "化學生技醫療"}

# stock_daily 明細保留天數（保留 370 個日曆日 ≈ 250 交易日，足以每日滾動計算 52 週高低點並控制 DB 體積）
STOCK_DAILY_RETENTION_CALENDAR_DAYS = 370


def init_db(db_path: str = DB_PATH) -> sqlite3.Connection:
    """初始化資料庫與所有資料表，並自動補齊缺漏欄位。"""
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    conn = sqlite3.connect(db_path)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS stock_daily (
            date TEXT, code TEXT, market TEXT,
            close REAL, high REAL, low REAL, change_pct REAL,
            PRIMARY KEY (date, code)
        )
    """)
    # PRIMARY KEY (date, code) 已涵蓋日期查詢，移除多餘索引以大幅縮減 SQLite 檔案體積
    c.execute("DROP INDEX IF EXISTS idx_stock_daily_date")
    c.execute("DROP INDEX IF EXISTS idx_stock_daily_code_date")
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
    """將交易所回傳字串安全轉換為浮點數，無效值回傳 None。"""
    if val is None:
        return None
    try:
        s = str(val).replace(",", "").replace("+", "").replace("%", "").strip()
        if s in ("", "--", "---", "N/A", "X", "nan", "None"):
            return None
        return float(s)
    except Exception:
        return None


def to_roc_date(date_str: str) -> str:
    """將 YYYY-MM-DD 轉為民國日期字串 YYY/MM/DD（供 TPEx API 使用）。"""
    dt = datetime.datetime.strptime(date_str, "%Y-%m-%d")
    return f"{dt.year - 1911}/{dt.month:02d}/{dt.day:02d}"


def get_trading_dates(days: int = 360) -> list[str]:
    """透過 Yahoo Finance 加權指數歷史取得過去 N 個台股交易日清單。"""
    period = "2y" if days <= 460 else "5y"
    df = yf.Ticker("^TWII").history(period=period)
    if df.empty:
        return []
    idx = df.index.tz_localize(None) if df.index.tz is not None else df.index
    dates = sorted(set(idx.strftime("%Y-%m-%d").tolist()))
    # 排除尚未收盤（台灣時間 15:00 前）的當日日期
    now_tw = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)
    today_str = now_tw.strftime("%Y-%m-%d")
    if now_tw.hour < 15 and dates and dates[-1] == today_str:
        dates = dates[:-1]
    return dates[-days:]


def _get_json(session: requests.Session, url: str, timeout: int = 20, retries: int = 2):
    """帶重試機制的 JSON GET 請求。"""
    for attempt in range(retries + 1):
        try:
            r = session.get(url, headers=HEADERS, timeout=timeout)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        if attempt < retries:
            time.sleep(1.0 * (attempt + 1))
    return None


def _fetch_twse_stocks(session: requests.Session, date_str: str) -> list[tuple]:
    """抓取指定交易日之上市（TWSE）4 碼普通股收盤行情。"""
    ymd = date_str.replace("-", "")
    url = f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&date={ymd}&type=ALLBUT0999"
    res = _get_json(session, url, timeout=25)
    if not res or res.get("stat") != "OK":
        return []

    rows = []
    for tbl in res.get("tables", []):
        if "每日收盤行情" not in tbl.get("title", ""):
            continue
        fields = [str(f).strip() for f in tbl.get("fields", [])]
        # 動態對應欄位索引，避免交易所調整欄位順序
        idx_code = 0
        idx_high = next((i for i, f in enumerate(fields) if "最高價" in f), 6)
        idx_low = next((i for i, f in enumerate(fields) if "最低價" in f), 7)
        idx_close = next((i for i, f in enumerate(fields) if "收盤價" in f), 8)
        idx_dir = next((i for i, f in enumerate(fields) if "漲跌(" in f or "漲跌(+/-)" in f), 9)
        idx_chg = next((i for i, f in enumerate(fields) if "漲跌價差" in f), 10)

        for r in tbl.get("data", []):
            if len(r) <= max(idx_close, idx_chg):
                continue
            code = str(r[idx_code]).strip()
            if len(code) != 4 or not code.isdigit():
                continue
            close = to_float(r[idx_close])
            if not close or close <= 0:
                continue
            high = to_float(r[idx_high]) or close
            low = to_float(r[idx_low]) or close
            dir_str = str(r[idx_dir])
            sign = -1 if "-" in dir_str else 1
            chg_val = to_float(r[idx_chg])
            chg = (chg_val * sign) if chg_val is not None else 0.0
            prev = close - chg
            pct = (chg / prev * 100) if prev > 0 else 0.0
            rows.append((date_str, code, "TWSE", close, high, low, round(pct, 2)))
    return rows


def _fetch_tpex_stocks(session: requests.Session, date_str: str) -> list[tuple]:
    """抓取指定交易日之上櫃（TPEx）4 碼普通股收盤行情（支援新版 tables 結構與舊版 aaData）。"""
    roc = to_roc_date(date_str)
    url = f"https://www.tpex.org.tw/web/stock/aftertrading/daily_close_quotes/stk_quote_result.php?l=zh-tw&d={roc}"
    res = _get_json(session, url, timeout=25)
    if not res:
        return []

    raw_data = []
    if "tables" in res and res["tables"]:
        for tbl in res["tables"]:
            title = str(tbl.get("title", ""))
            if "上櫃股票行情" in title or "收盤行情" in title:
                raw_data.extend(tbl.get("data", []))
        if not raw_data:
            raw_data = res["tables"][0].get("data", [])
    elif "aaData" in res:
        raw_data = res.get("aaData", [])

    rows = []
    for r in raw_data:
        if len(r) < 7:
            continue
        code = str(r[0]).strip()
        if len(code) != 4 or not code.isdigit():
            continue
        close = to_float(r[2])
        if not close or close <= 0:
            continue
        chg = to_float(r[3])  # 除權息日可能為文字，此時漲跌幅記為 0 但仍保留高低價
        high = to_float(r[5]) or close
        low = to_float(r[6]) or close
        if chg is not None:
            prev = close - chg
            pct = (chg / prev * 100) if prev > 0 else 0.0
        else:
            pct = 0.0
        rows.append((date_str, code, "TPEx", close, high, low, round(pct, 2)))
    return rows


def fetch_stocks_for_date(
    conn: sqlite3.Connection,
    date_str: str,
    twse_session: requests.Session | None = None,
    tpex_session: requests.Session | None = None,
    need_twse: bool = True,
    need_tpex: bool = True,
) -> tuple[int, int]:
    """並行抓取指定交易日之上市與上櫃個股行情並寫入 stock_daily。"""
    s_twse = twse_session or requests.Session()
    s_tpex = tpex_session or requests.Session()

    twse_rows: list[tuple] = []
    tpex_rows: list[tuple] = []

    with ThreadPoolExecutor(max_workers=2) as ex:
        f_twse = ex.submit(_fetch_twse_stocks, s_twse, date_str) if need_twse else None
        f_tpex = ex.submit(_fetch_tpex_stocks, s_tpex, date_str) if need_tpex else None
        if f_twse is not None:
            twse_rows = f_twse.result()
        if f_tpex is not None:
            tpex_rows = f_tpex.result()

    all_rows = twse_rows + tpex_rows
    if all_rows:
        conn.executemany("INSERT OR REPLACE INTO stock_daily VALUES (?,?,?,?,?,?,?)", all_rows)
        conn.commit()
    return len(twse_rows), len(tpex_rows)


def _fetch_twse_chips(session: requests.Session, date_str: str) -> tuple[float, float, float, float, float]:
    """抓取指定交易日之上市三大法人買賣超與融資餘額/增減（單位：億元）。"""
    ymd = date_str.replace("-", "")
    f_net = t_net = d_net = 0.0
    m_bal = m_diff = 0.0

    res = _get_json(session, f"https://www.twse.com.tw/rwd/zh/fund/BFI82U?response=json&dayDate={ymd}", timeout=15)
    if res and res.get("stat") == "OK":
        for r in res.get("data", []):
            name = str(r[0]).strip()
            diff = to_float(r[3]) or 0.0
            if "合計" in name:
                continue
            if "外資" in name:
                f_net += diff / 1e8
            elif "投信" in name:
                t_net += diff / 1e8
            elif "自營商" in name:
                d_net += diff / 1e8

    time.sleep(0.35)

    res_m = _get_json(
        session,
        f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?response=json&date={ymd}&selectType=MS",
        timeout=15,
    )
    if res_m and res_m.get("stat") == "OK":
        for tbl in res_m.get("tables", []):
            for r in tbl.get("data", []):
                if "融資金額" in str(r[0]):
                    prev_b = to_float(r[4]) or 0.0
                    curr_b = to_float(r[5]) or 0.0
                    m_bal = round(curr_b / 1e5, 2)
                    m_diff = round((curr_b - prev_b) / 1e5, 2)
                    break
    return round(f_net, 2), round(t_net, 2), round(d_net, 2), m_bal, m_diff


def _fetch_tpex_chips(session: requests.Session, date_str: str) -> tuple[float, float, float, float, float]:
    """抓取指定交易日之上櫃三大法人買賣超與融資餘額/增減（單位：億元）。"""
    roc = to_roc_date(date_str)
    otc_f = otc_t = otc_d = 0.0
    otc_m_bal = otc_m_diff = 0.0

    # 上櫃三大法人
    res = _get_json(
        session,
        f"https://www.tpex.org.tw/web/stock/3insti/3insti_summary/3itrdsum_result.php?l=zh-tw&t=D&d={roc}",
        timeout=15,
    )
    if res:
        rows = []
        if "tables" in res and res["tables"]:
            rows = res["tables"][0].get("data", [])
        elif "aaData" in res:
            rows = res.get("aaData", [])

        has_f_total = any(str(r[0]).strip() == "外資及陸資合計" for r in rows if len(r) >= 4)
        has_d_total = any(str(r[0]).strip() == "自營商合計" for r in rows if len(r) >= 4)

        for r in rows:
            if len(r) < 4:
                continue
            name = str(r[0]).strip()
            diff = to_float(r[3]) or 0.0
            if "三大法人合計" in name:
                continue
            if has_f_total and name == "外資及陸資合計":
                otc_f = diff / 1e8
            elif (not has_f_total) and ("外資" in name) and ("合計" not in name):
                otc_f += diff / 1e8
            elif name == "投信" or ("投信" in name and "合計" not in name):
                otc_t = diff / 1e8
            elif has_d_total and name == "自營商合計":
                otc_d = diff / 1e8
            elif (not has_d_total) and ("自營商" in name) and ("外資" not in name) and ("合計" not in name):
                otc_d += diff / 1e8

    time.sleep(0.25)

    # 上櫃融資餘額（summary 中「融資金(仟元)」列：索引 2 為前日餘額、索引 6 為今日餘額）
    res_m = _get_json(
        session,
        f"https://www.tpex.org.tw/web/stock/margin_trading/margin_balance/margin_bal_result.php?l=zh-tw&d={roc}",
        timeout=15,
    )
    if res_m:
        if "tables" in res_m and res_m["tables"]:
            for tbl in res_m["tables"]:
                for r in tbl.get("summary", []):
                    row_text = " ".join(str(x) for x in r[:2])
                    if "融資金" in row_text and len(r) >= 7:
                        prev_b = to_float(r[2]) or 0.0
                        curr_b = to_float(r[6]) or 0.0
                        if curr_b > 0:
                            otc_m_bal = round(curr_b / 1e5, 2)
                            otc_m_diff = round((curr_b - prev_b) / 1e5, 2)
                            break
        elif "tfootData_two" in res_m:
            for r in res_m.get("tfootData_two", []):
                if "融資金" in str(r[0]) and len(r) >= 6:
                    prev_b = to_float(r[1]) or 0.0
                    curr_b = to_float(r[5]) or 0.0
                    otc_m_bal = round(curr_b / 1e5, 2)
                    otc_m_diff = round((curr_b - prev_b) / 1e5, 2)
                    break

    return round(otc_f, 2), round(otc_t, 2), round(otc_d, 2), otc_m_bal, otc_m_diff


def _fetch_taifex_foreign_oi(session: requests.Session, date_str: str) -> int | None:
    """抓取指定交易日之期交所（TAIFEX）外資臺股期貨未平倉淨口數。

    優先查詢期交所歷史表單（支援任意交易日），失敗或當日剛公布時以 OpenAPI 備援並比對日期。
    """
    q_date = date_str.replace("-", "/")
    ymd = date_str.replace("-", "")

    for attempt in range(2):
        try:
            resp = session.post(
                "https://www.taifex.com.tw/cht/3/futContractsDate",
                data={"queryType": "1", "doQuery": "1", "queryDate": q_date, "commodityId": "TXF"},
                headers=HEADERS,
                timeout=15,
            )
            if resp.status_code == 200 and "查無資料" not in resp.text and "外資" in resp.text:
                tables = pd.read_html(io.StringIO(resp.text))
                for tbl in tables:
                    if tbl.shape[1] < 10:
                        continue
                    flat = tbl.astype(str)
                    # 鎖定「臺股期貨」且身份別為「外資」之資料列
                    mask = flat.apply(
                        lambda row: row.str.contains("臺股期貨|台股期貨").any()
                        and row.str.contains("外資").any(),
                        axis=1,
                    )
                    if mask.any():
                        row_vals = tbl[mask].iloc[0].tolist()
                        oi_val = to_float(row_vals[-2])
                        if oi_val is not None:
                            return int(oi_val)
        except Exception:
            pass
        if attempt == 0:
            time.sleep(0.8)

    # OpenAPI 備援（僅在回傳日期與查詢交易日相符時採納）
    try:
        res = _get_json(
            session,
            "https://openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate",
            timeout=15,
            retries=1,
        )
        if isinstance(res, list):
            for row in res:
                if (
                    str(row.get("Date", "")).strip() == ymd
                    and ("臺股期貨" in str(row.get("ContractCode", "")) or row.get("ContractCode") == "TX")
                    and "外資" in str(row.get("Item", ""))
                ):
                    oi_val = to_float(row.get("OpenInterest(Net)") or row.get("OpenInterestNetLot"))
                    if oi_val is not None:
                        return int(oi_val)
    except Exception:
        pass

    return None


def fetch_chips_for_date(
    conn: sqlite3.Connection,
    date_str: str,
    twse_session: requests.Session | None = None,
    tpex_session: requests.Session | None = None,
    taifex_session: requests.Session | None = None,
) -> bool:
    """並行抓取指定交易日之上市＋上櫃法人籌碼、融資餘額與外資台指期未平倉，並寫入 chips_daily。"""
    s_twse = twse_session or requests.Session()
    s_tpex = tpex_session or requests.Session()
    s_taifex = taifex_session or requests.Session()

    with ThreadPoolExecutor(max_workers=3) as ex:
        fut_twse = ex.submit(_fetch_twse_chips, s_twse, date_str)
        fut_tpex = ex.submit(_fetch_tpex_chips, s_tpex, date_str)
        fut_oi = ex.submit(_fetch_taifex_foreign_oi, s_taifex, date_str)

        f_net, t_net, d_net, m_bal, m_diff = fut_twse.result()
        otc_f, otc_t, otc_d, otc_m_bal, otc_m_diff = fut_tpex.result()
        futures_oi = fut_oi.result()

    if not any([f_net, t_net, d_net, m_bal, otc_f, otc_t, otc_m_bal, futures_oi is not None]):
        return False

    # 若當次無法取得期貨未平倉，保留既有資料庫內的非零值（避免覆蓋為 0）
    if futures_oi is None:
        old = conn.execute(
            "SELECT foreign_futures_oi FROM chips_daily WHERE date = ?", (date_str,)
        ).fetchone()
        futures_oi = int(old[0]) if (old and old[0] is not None) else 0

    conn.execute(
        """INSERT OR REPLACE INTO chips_daily
           (date, foreign_net, trust_net, dealer_net, margin_balance, margin_diff,
            foreign_futures_oi, otc_foreign_net, otc_trust_net, otc_dealer_net,
            otc_margin_balance, otc_margin_diff)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            date_str, f_net, t_net, d_net, m_bal, m_diff,
            futures_oi, otc_f, otc_t, otc_d, otc_m_bal, otc_m_diff,
        ),
    )
    conn.commit()
    return True


def fetch_sector_flow_for_date(
    conn: sqlite3.Connection,
    date_str: str,
    session: requests.Session | None = None,
) -> int:
    """抓取指定交易日之上市細分類股成交比重與漲跌幅（排除重複加總之母類）。"""
    s = session or requests.Session()
    ymd = date_str.replace("-", "")
    r_amt = _get_json(s, f"https://www.twse.com.tw/rwd/zh/afterTrading/BFIAMU?response=json&date={ymd}", timeout=15)
    if not r_amt or r_amt.get("stat") != "OK":
        return 0

    time.sleep(0.35)
    r_idx = _get_json(
        s,
        f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&date={ymd}&type=IND",
        timeout=15,
    )

    pct_map: dict[str, float] = {}
    if r_idx and r_idx.get("stat") == "OK":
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
        if amt <= 0 or "合計" in name or "總計" in name:
            continue
        if name in EXCLUDED_PARENT_SECTORS:
            continue
        raw_sectors.append((name, amt))
        total_amt += amt

    if total_amt <= 0:
        return 0

    prev_df = pd.read_sql_query(
        "SELECT sector, weight_pct FROM sector_flow WHERE date = "
        "(SELECT MAX(date) FROM sector_flow WHERE date < ?)",
        conn,
        params=(date_str,),
    )
    prev_map = dict(zip(prev_df["sector"], prev_df["weight_pct"]))

    records = []
    for name, amt in raw_sectors:
        w_pct = round(amt / total_amt * 100, 2)
        w_diff = round(w_pct - prev_map.get(name, w_pct), 2)
        chg = pct_map.get(name, None)
        if chg is None:
            chg = 0.0
            for k, v in pct_map.items():
                if name in k or k in name:
                    chg = v
                    break
        records.append((date_str, name, round(amt / 1e8, 2), w_pct, w_diff, round(chg, 2)))

    # 先刪除當日舊資料（避免殘留先前誤存入的母類「電子」「化學生技醫療」）
    conn.execute("DELETE FROM sector_flow WHERE date = ?", (date_str,))
    conn.executemany("INSERT OR REPLACE INTO sector_flow VALUES (?,?,?,?,?,?)", records)
    conn.commit()
    return len(records)


def recompute_market_breadth(conn: sqlite3.Connection, only_dates: set[str] | None = None) -> int:
    """根據 stock_daily 計算每日創 52 週新高/新低與漲跌停家數並寫入 market_breadth。

    若提供 only_dates，僅更新指定日期之紀錄（避免刪除超過 stock_daily 保留期之歷史寬度紀錄）。
    """
    df = pd.read_sql_query(
        "SELECT date, code, high, low, change_pct FROM stock_daily ORDER BY date ASC",
        conn,
    )
    if df.empty:
        return 0

    # 250 個交易日約為 52 週；min_periods=20 確保初期資料也有基本參考價值
    df["max_52w"] = df.groupby("code")["high"].transform(lambda s: s.rolling(250, min_periods=20).max())
    df["min_52w"] = df.groupby("code")["low"].transform(lambda s: s.rolling(250, min_periods=20).min())

    df["is_nh"] = (df["high"] >= df["max_52w"]) & df["max_52w"].notna()
    df["is_nl"] = (df["low"] <= df["min_52w"]) & df["min_52w"].notna()
    df["is_lu"] = df["change_pct"] >= 9.5
    df["is_ld"] = df["change_pct"] <= -9.5

    agg = (
        df.groupby("date")
        .agg(
            nh_52w=("is_nh", "sum"),
            nl_52w=("is_nl", "sum"),
            limit_up=("is_lu", "sum"),
            limit_down=("is_ld", "sum"),
        )
        .reset_index()
    )

    if only_dates is not None:
        agg = agg[agg["date"].isin(only_dates)]

    rows = [
        (r["date"], int(r["nh_52w"]), int(r["nl_52w"]), int(r["limit_up"]), int(r["limit_down"]))
        for _, r in agg.iterrows()
    ]
    if rows:
        conn.executemany("INSERT OR REPLACE INTO market_breadth VALUES (?,?,?,?,?)", rows)
        conn.commit()
    return len(rows)


def prune_old_stock_daily(conn: sqlite3.Connection, keep_calendar_days: int = STOCK_DAILY_RETENTION_CALENDAR_DAYS):
    """精簡過舊的個股明細以控制 SQLite 體積，market_breadth 彙總資料則永久保留。"""
    max_date_row = conn.execute("SELECT MAX(date) FROM stock_daily").fetchone()
    if not max_date_row or not max_date_row[0]:
        return
    cutoff = (
        datetime.datetime.strptime(max_date_row[0], "%Y-%m-%d")
        - datetime.timedelta(days=keep_calendar_days)
    ).strftime("%Y-%m-%d")
    deleted = conn.execute("DELETE FROM stock_daily WHERE date < ?", (cutoff,)).rowcount
    conn.commit()
    if deleted > 0:
        print(f"[資料庫精簡] 已清除 {cutoff} 之前共 {deleted:,} 筆 stock_daily 原始明細（market_breadth 完整保留）")
        conn.execute("VACUUM")


def remove_weekend_dirty_dates(conn: sqlite3.Connection):
    """清除先前因排程跨日而誤存的週末假日期資料。"""
    tables = ["stock_daily", "market_breadth", "chips_daily", "sector_flow"]
    removed = 0
    for tbl in tables:
        dates = [r[0] for r in conn.execute(f"SELECT DISTINCT date FROM {tbl}")]
        bad = [d for d in dates if datetime.datetime.strptime(d, "%Y-%m-%d").weekday() >= 5]
        for d in bad:
            conn.execute(f"DELETE FROM {tbl} WHERE date = ?", (d,))
            removed += 1
    if removed:
        conn.commit()
        print(f"[清理異常日期] 已移除 {removed} 筆週末假日期紀錄")


def update_recent_days(lookback_days: int = 5):
    """每日排程入口：檢查最近 N 個交易日，自動補齊缺漏或不完整的資料。"""
    conn = init_db()
    remove_weekend_dirty_dates(conn)

    recent_dates = get_trading_dates(lookback_days)
    if not recent_dates:
        print("無法取得最近交易日清單，結束更新。")
        conn.close()
        return

    twse_s = requests.Session()
    tpex_s = requests.Session()
    taifex_s = requests.Session()

    updated_stock_dates: set[str] = set()

    for d in recent_dates:
        twse_cnt = conn.execute(
            "SELECT COUNT(*) FROM stock_daily WHERE date = ? AND market = 'TWSE'", (d,)
        ).fetchone()[0]
        tpex_cnt = conn.execute(
            "SELECT COUNT(*) FROM stock_daily WHERE date = ? AND market = 'TPEx'", (d,)
        ).fetchone()[0]

        if twse_cnt < 500 or tpex_cnt < 400:
            t_cnt, o_cnt = fetch_stocks_for_date(
                conn, d, twse_s, tpex_s, need_twse=(twse_cnt < 500), need_tpex=(tpex_cnt < 400)
            )
            if t_cnt or o_cnt:
                updated_stock_dates.add(d)
                print(f"[個股更新] {d}: TWSE +{t_cnt}, TPEx +{o_cnt}")

        chip_row = conn.execute(
            "SELECT foreign_futures_oi, otc_margin_balance FROM chips_daily WHERE date = ?", (d,)
        ).fetchone()
        need_chips = (
            chip_row is None
            or chip_row[0] in (None, 0)
            or chip_row[1] in (None, 0)
        )
        if need_chips:
            ok = fetch_chips_for_date(conn, d, twse_s, tpex_s, taifex_s)
            if ok:
                row = conn.execute(
                    "SELECT foreign_net, otc_foreign_net, margin_diff, otc_margin_diff, foreign_futures_oi "
                    "FROM chips_daily WHERE date = ?",
                    (d,),
                ).fetchone()
                print(
                    f"[籌碼更新] {d}: 上市櫃外資 {row[0] + row[1]:+.2f}億, "
                    f"合併融資增減 {row[2] + row[3]:+.2f}億, 外資期貨 {row[4]:+,}口"
                )

        # 檢查類股資料是否缺失或殘留舊母類
        sec_info = conn.execute(
            "SELECT COUNT(*), SUM(CASE WHEN sector IN ('電子', '化學生技醫療') THEN 1 ELSE 0 END) "
            "FROM sector_flow WHERE date = ?",
            (d,),
        ).fetchone()
        if sec_info[0] == 0 or (sec_info[1] or 0) > 0:
            scnt = fetch_sector_flow_for_date(conn, d, twse_s)
            if scnt:
                print(f"[類股更新] {d}: 共寫入 {scnt} 個細分類股")

        time.sleep(0.8)

    # 若有任何個股更新，或最新交易日尚未計算市場寬度，則更新該些日期的市場寬度
    existing_b = {r[0] for r in conn.execute("SELECT date FROM market_breadth")}
    target_b_dates = updated_stock_dates | {d for d in recent_dates if d not in existing_b}
    if target_b_dates:
        n = recompute_market_breadth(conn, only_dates=target_b_dates)
        print(f"[寬度更新] 已更新 {n} 個交易日的市場寬度紀錄")

    prune_old_stock_daily(conn)
    conn.close()


if __name__ == "__main__":
    update_recent_days(lookback_days=5)
