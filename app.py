"""台股大盤戰情儀表板（Streamlit 主程式）。

包含五大戰情區塊：
1. 台股上市 & 上櫃指數日 K 線、均線位階與成交量 50MA
2. 市場寬度（創 52 週新高/新低與漲跌停家數，支援過去一年以上趨勢檢視）
3. 台股上市櫃合併籌碼流向（三大法人、融資餘額、外資台指期未平倉＋每日數字明細表）
4. 上市細分類股強弱與資金流向（防文字重疊排行長條圖 / 四象限圖＋完整數據表）
5. 美、日、韓六大國際股市日線、成交量 50MA 與多空位階
"""

import os
import sqlite3
import datetime
import requests
import streamlit as st
import yfinance as yf
import pandas as pd
import plotly.graph_objects as go
import plotly.express as px
from plotly.subplots import make_subplots

st.set_page_config(page_title="台股大盤戰情儀表板", page_icon="📊", layout="wide")

# ================= 深藍戰情室 UI 樣式 =================
st.markdown(
    """
<style>
    .block-container {
        padding-top: 1.5rem;
        padding-bottom: 3rem;
        max-width: 96%;
    }
    div[data-testid="stMetric"] {
        background-color: #111827;
        border: 1px solid #1e293b;
        border-radius: 12px;
        padding: 14px 18px;
        box-shadow: 0 4px 12px rgba(0, 0, 0, 0.35);
    }
    div[data-testid="stMetricLabel"] {
        color: #94a3b8;
        font-size: 0.86rem;
        font-weight: 600;
    }
    div[data-testid="stMetricValue"] {
        color: #f8fafc;
        font-size: 1.55rem;
        font-weight: 700;
    }
    .stPlotlyChart {
        background-color: #111827;
        border: 1px solid #1e293b;
        border-radius: 12px;
        padding: 8px;
    }
    .section-header {
        margin-top: 2rem;
        margin-bottom: 0.8rem;
        padding-bottom: 0.4rem;
        border-bottom: 1px solid #1e293b;
        color: #f8fafc;
        font-size: 1.25rem;
        font-weight: 700;
        letter-spacing: 0.02em;
    }
    .check-bar {
        background-color: #111827;
        border: 1px solid #1e293b;
        border-radius: 10px;
        padding: 10px 14px;
        margin-top: 8px;
        margin-bottom: 14px;
        font-size: 0.86rem;
        color: #cbd5e1;
        line-height: 1.6;
    }
    .summary-strip {
        background-color: #111827;
        border: 1px solid #1e293b;
        border-radius: 10px;
        padding: 10px 16px;
        margin-top: 8px;
        margin-bottom: 12px;
        font-size: 0.88rem;
        color: #cbd5e1;
        line-height: 1.7;
    }
</style>
""",
    unsafe_allow_html=True,
)

DB_PATH = "data/war_room.db"
UP_COLOR = "#ef4444"      # 台灣紅漲
DOWN_COLOR = "#22c55e"    # 台灣綠跌
CARD_BG = "#111827"
PLOT_BG = "#0f172a"
EXCLUDED_PARENT_SECTORS = {"電子", "化學生技醫療"}

GLOBAL_INDICES = {
    "加權指數 (TWSE)": "^TWII",
    "櫃買指數 (TPEx)": "^TWOII",
    "S&P 500": "^GSPC",
    "NASDAQ": "^IXIC",
    "道瓊工業 (DJI)": "^DJI",
    "費城半導體 (SOX)": "^SOX",
    "日經 225 (Nikkei)": "^N225",
    "韓國 KOSPI": "^KS11",
}


@st.cache_data(ttl=1800)
def load_index_data(symbol: str, period: str = "2y") -> pd.DataFrame:
    """載入指數日線行情，並計算價格 20/50/150/200MA 與成交量 50MA。"""
    df = yf.Ticker(symbol).history(period=period)

    # Yahoo Finance 無法提供櫃買指數時，改由 FinMind API 抓取 2 年日線資料
    if df.empty and symbol == "^TWOII":
        try:
            start_date = (datetime.datetime.now() - datetime.timedelta(days=730)).strftime("%Y-%m-%d")
            res = requests.get(
                "https://api.finmindtrade.com/api/v4/data",
                params={"dataset": "TaiwanStockPrice", "data_id": "TPEx", "start_date": start_date},
                timeout=15,
            ).json()
            if res.get("data"):
                raw = pd.DataFrame(res["data"])
                raw["date"] = pd.to_datetime(raw["date"])
                raw = raw.set_index("date")
                df = raw.rename(
                    columns={
                        "open": "Open",
                        "max": "High",
                        "min": "Low",
                        "close": "Close",
                        "Trading_Volume": "Volume",
                    }
                )[["Open", "High", "Low", "Close", "Volume"]]
        except Exception:
            pass

    if df.empty:
        return df

    df = df[["Open", "High", "Low", "Close", "Volume"]].dropna().copy()
    if df.index.tz is not None:
        df.index = df.index.tz_localize(None)

    for ma in [20, 50, 150, 200]:
        df[f"MA{ma}"] = df["Close"].rolling(ma).mean()
        df[f"MA{ma}_up"] = df[f"MA{ma}"] > df[f"MA{ma}"].shift(5)

    # 成交量 50 日均線：排除盤中或異常 0 值以免拉低均量
    vol_clean = df["Volume"].where(df["Volume"] > 0)
    df["Vol_MA50"] = vol_clean.rolling(50, min_periods=10).mean()

    df["DateStr"] = df.index.strftime("%Y-%m-%d")
    return df


@st.cache_data(ttl=1800)
def load_fx_data(symbol: str = "TWD=X", period: str = "2y") -> pd.DataFrame:
    """載入新台幣兌美元匯率（USD/TWD）歷史日線，並計算 20MA 與 60MA。"""
    df = yf.Ticker(symbol).history(period=period)
    if df.empty:
        return df
    df = df[["Open", "High", "Low", "Close"]].dropna().copy()
    if df.index.tz is not None:
        df.index = df.index.tz_localize(None)
    df["MA20"] = df["Close"].rolling(20).mean()
    df["MA60"] = df["Close"].rolling(60).mean()
    df["DateStr"] = df.index.strftime("%Y-%m-%d")
    return df


def evaluate_trend(df: pd.DataFrame) -> dict:
    """根據 20/50/150/200MA 站穩與走揚條件，評估指數多空位階分數。"""
    if df.empty or len(df) < 205:
        return {
            "status": "資料不足",
            "score": 0,
            "checks": [],
            "close": 0.0,
            "chg_pct": 0.0,
            "date": "",
            "comment": "歷史資料不足，無法判讀位階。",
        }
    last = df.iloc[-1]
    prev = df.iloc[-2]
    chg_pct = (last["Close"] - prev["Close"]) / prev["Close"] * 100

    checks = [
        ("站上 20MA", bool(last["Close"] > last["MA20"])),
        ("20MA 走揚", bool(last["MA20_up"])),
        ("站上 50MA", bool(last["Close"] > last["MA50"])),
        ("50MA 走揚", bool(last["MA50_up"])),
        ("150MA 走揚", bool(last["MA150_up"])),
        ("200MA 走揚", bool(last["MA200_up"])),
        ("多頭排列 (50>150>200)", bool(last["MA50"] > last["MA150"] > last["MA200"])),
    ]
    passed = sum(1 for _, ok in checks if ok)
    score = int(passed / len(checks) * 100)

    if score >= 85:
        status = "🟢 強勢多頭"
        comment = "短中長期均線齊揚且站穩關鍵支撐，屬於明確多頭格局。"
    elif score >= 55:
        status = "🟡 高檔震盪 / 盤整"
        comment = "中長線趨勢尚在，但短線均線出現分歧，建議留意支撐與量能。"
    else:
        status = "🔴 弱勢修正 / 空頭"
        comment = "指數落於主要均線之下且均線下彎，目前偏空整理，宜控管部位。"

    return {
        "close": float(last["Close"]),
        "chg_pct": float(chg_pct),
        "date": str(last["DateStr"]),
        "status": status,
        "score": score,
        "checks": checks,
        "comment": comment,
    }


def render_check_bar(label: str, ev: dict):
    """繪製均線位階短評與 7 項檢核條。"""
    checks_html = " ｜ ".join([f"{'✅' if ok else '❌'} {txt}" for txt, ok in ev["checks"]])
    st.markdown(
        f'<div class="check-bar">'
        f'<b>{label}短評（{ev["status"]}，{ev["score"]}分）：</b>{ev["comment"]}<br>'
        f'<span style="color:#94a3b8;">{checks_html}</span>'
        f"</div>",
        unsafe_allow_html=True,
    )


def plot_kline(df: pd.DataFrame, title: str, days: int = 120, height: int = 440) -> go.Figure:
    """繪製日 K 線、價格均線（20/50/150/200MA）與成交量（含 50MA 均量線）。"""
    if df.empty or "DateStr" not in df.columns:
        fig = go.Figure()
        fig.update_layout(
            title=dict(text=f"{title} (暫無報價資料)", x=0.01, font=dict(size=15)),
            template="plotly_dark",
            paper_bgcolor=CARD_BG,
            plot_bgcolor=PLOT_BG,
            height=height,
            annotations=[
                dict(text="暫無法取得此指數歷史資料", showarrow=False, font=dict(size=14, color="#94a3b8"))
            ],
        )
        return fig

    sub = df.tail(days).copy()
    fig = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.04,
        row_heights=[0.74, 0.26],
    )
    fig.add_trace(
        go.Candlestick(
            x=sub["DateStr"],
            open=sub["Open"],
            high=sub["High"],
            low=sub["Low"],
            close=sub["Close"],
            name="日K",
            increasing_line_color=UP_COLOR,
            increasing_fillcolor=UP_COLOR,
            decreasing_line_color=DOWN_COLOR,
            decreasing_fillcolor=DOWN_COLOR,
        ),
        row=1,
        col=1,
    )

    ma_colors = {20: "#facc15", 50: "#38bdf8", 150: "#c084fc", 200: "#f97316"}
    for ma, color in ma_colors.items():
        fig.add_trace(
            go.Scatter(
                x=sub["DateStr"],
                y=sub[f"MA{ma}"],
                name=f"{ma}MA",
                line=dict(color=color, width=1.4),
                opacity=0.9,
            ),
            row=1,
            col=1,
        )

    vol_colors = [UP_COLOR if c >= o else DOWN_COLOR for c, o in zip(sub["Close"], sub["Open"])]
    fig.add_trace(
        go.Bar(
            x=sub["DateStr"],
            y=sub["Volume"],
            name="成交量",
            marker_color=vol_colors,
            opacity=0.55,
        ),
        row=2,
        col=1,
    )

    # 成交量 50MA 均量線
    if "Vol_MA50" in sub.columns and sub["Vol_MA50"].notna().any():
        fig.add_trace(
            go.Scatter(
                x=sub["DateStr"],
                y=sub["Vol_MA50"],
                name="量50MA",
                line=dict(color="#fde047", width=1.8),
                opacity=0.95,
            ),
            row=2,
            col=1,
        )

    fig.update_layout(
        title=dict(text=title, x=0.01, y=0.98, font=dict(size=15)),
        template="plotly_dark",
        paper_bgcolor=CARD_BG,
        plot_bgcolor=PLOT_BG,
        height=height,
        margin=dict(l=10, r=68, t=58, b=10),
        xaxis_rangeslider_visible=False,
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.01,
            xanchor="right",
            x=1,
            font=dict(size=11),
        ),
        hovermode="x unified",
    )
    # 右側保留 4 根 K 棒緩衝空間，避免最新 K 棒貼邊被遮擋
    fig.update_xaxes(type="category", nticks=8, showgrid=False, range=[-1, len(sub) + 4])
    fig.update_yaxes(showgrid=True, gridcolor="rgba(255,255,255,0.06)", side="right")
    price_y_kwargs: dict = dict(title_text="", automargin=True)
    if float(sub["High"].max()) >= 1000:
        # 大盤指數完整呈現五位數／千分位（如 37,000），避免縮寫成 37k
        price_y_kwargs.update(tickformat=",.0f", exponentformat="none")
    fig.update_yaxes(row=1, col=1, **price_y_kwargs)
    fig.update_yaxes(title_text="", row=2, col=1)
    return fig


def load_db_table(table_name: str) -> pd.DataFrame:
    """從本地 SQLite 資料庫讀取指定資料表並依日期升冪排序。"""
    if not os.path.exists(DB_PATH):
        return pd.DataFrame()
    conn = sqlite3.connect(DB_PATH)
    try:
        return pd.read_sql_query(f"SELECT * FROM {table_name} ORDER BY date ASC", conn)
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


def slice_by_range(df: pd.DataFrame, range_label: str) -> pd.DataFrame:
    """依使用者選擇的交易日區間切片資料表。"""
    mapping = {
        "近 1 個月": 22,
        "近 3 個月": 65,
        "近半年": 125,
        "近 1 年": 250,
    }
    n = mapping.get(range_label)
    if n is None or len(df) <= n:
        return df.copy()
    return df.tail(n).copy()


def select_non_overlapping_labels(day_s: pd.DataFrame, max_labels: int = 8) -> pd.Series:
    """為四象限散點圖挑選不重疊的焦點類股標籤（優先比重高與漲跌幅顯著者）。"""
    if day_s.empty:
        return pd.Series(dtype=str)

    x_span = max(float(day_s["weight_diff"].max() - day_s["weight_diff"].min()), 1.0)
    y_span = max(float(day_s["change_pct"].max() - day_s["change_pct"].min()), 2.0)

    # 綜合權重：成交比重前段與顯著漲跌幅優先標註
    ranked = day_s.assign(
        _prio=day_s["weight_pct"] * 1.2 + day_s["change_pct"].abs() * 3.0 + day_s["weight_diff"].abs() * 2.5
    ).sort_values("_prio", ascending=False)

    placed: list[tuple[float, float]] = []
    chosen_sectors: set[str] = set()

    for _, row in ranked.iterrows():
        if len(chosen_sectors) >= max_labels:
            break
        nx = float(row["weight_diff"]) / x_span
        ny = float(row["change_pct"]) / y_span
        # 與已放置標籤保持足夠距離才顯示文字，避免擠在一起
        if all(((nx - px_) ** 2 + (ny - py_) ** 2) ** 0.5 >= 0.14 for px_, py_ in placed):
            placed.append((nx, ny))
            chosen_sectors.add(str(row["sector"]))

    return day_s["sector"].apply(lambda s: s if s in chosen_sectors else "")


# ================= 載入盤後資料庫 =================
df_b_raw = load_db_table("market_breadth")
df_c_raw = load_db_table("chips_daily")
df_s_raw = load_db_table("sector_flow")

# 過濾市場寬度最前期滾動視窗尚未暖身完成的零值日（保留全部有實質統計之交易日）
if not df_b_raw.empty:
    valid_mask = (df_b_raw["nh_52w"] > 0) | (df_b_raw["nl_52w"] > 0)
    first_valid_idx = valid_mask.idxmax() if valid_mask.any() else 0
    df_b = df_b_raw.loc[first_valid_idx:].reset_index(drop=True)
else:
    df_b = df_b_raw

db_latest = max(
    [d for d in [
        df_b["date"].max() if not df_b.empty else "",
        df_c_raw["date"].max() if not df_c_raw.empty else "",
        df_s_raw["date"].max() if not df_s_raw.empty else "",
    ] if d],
    default="尚無資料",
)

# ================= 側邊欄控制 =================
with st.sidebar:
    st.header("⚙️ 戰情室設定")
    kline_days = st.select_slider("日 K 線顯示天數", options=[60, 120, 180, 250], value=120)
    if st.button("🔄 重新整理報價快取", width="stretch"):
        st.cache_data.clear()
        st.rerun()
    st.divider()
    st.caption(f"盤後資料庫最新日期：**{db_latest}**")
    st.caption(f"歷史累積：寬度 **{len(df_b)}** 日 ｜ 籌碼 **{len(df_c_raw)}** 日")
    st.caption("指數日線：Yahoo Finance / FinMind\n寬度 / 籌碼 / 類股：TWSE / TPEx / TAIFEX")

# ================= 頂部戰情總覽 =================
st.title("📊 台股大盤戰情儀表板")

twii_df = load_index_data("^TWII")
twoii_df = load_index_data("^TWOII")
twii_eval = evaluate_trend(twii_df)
twoii_eval = evaluate_trend(twoii_df)

c1, c2, c3, c4 = st.columns(4)
c1.metric(
    f"加權指數 ({twii_eval['date']})",
    f"{twii_eval['close']:,.2f}",
    f"{twii_eval['chg_pct']:+.2f}%",
    delta_color="inverse",
)
c2.metric("上市多空狀態", twii_eval["status"], f"均線評分 {twii_eval['score']} / 100", delta_color="off")
c3.metric(
    f"櫃買指數 ({twoii_eval['date']})",
    f"{twoii_eval['close']:,.2f}",
    f"{twoii_eval['chg_pct']:+.2f}%",
    delta_color="inverse",
)
c4.metric("上櫃多空狀態", twoii_eval["status"], f"均線評分 {twoii_eval['score']} / 100", delta_color="off")

# ================= 區塊 1：上市 & 上櫃日線圖 =================
st.markdown('<div class="section-header">📈 1. 台股上市 & 上櫃指數日K線與均線位階（含成交量 50MA）</div>', unsafe_allow_html=True)

col_l, col_r = st.columns(2)
with col_l:
    st.plotly_chart(
        plot_kline(twii_df, "台灣加權指數 (^TWII) 日K線", kline_days),
        width="stretch",
        alt="台灣加權指數日K線、均線與成交量50MA",
    )
    render_check_bar("加權", twii_eval)
with col_r:
    st.plotly_chart(
        plot_kline(twoii_df, "櫃買指數 (^TWOII) 日K線", kline_days),
        width="stretch",
        alt="櫃買指數日K線、均線與成交量50MA",
    )
    render_check_bar("櫃買", twoii_eval)

# ================= 區塊 2：市場寬度 =================
st.markdown('<div class="section-header">🌊 2. 市場寬度（創 52 週新高/新低 ＆ 漲跌停家數）</div>', unsafe_allow_html=True)

if df_b.empty:
    st.info("尚未累積盤後寬度資料。請先執行 `python backfill_history.py --days 300` 建立資料庫。")
else:
    b_ctrl_col, b_info_col = st.columns([2, 3], vertical_alignment="center")
    with b_ctrl_col:
        breadth_range = st.segmented_control(
            "寬度顯示區間",
            options=["近 3 個月", "近半年", "近 1 年", "全部"],
            default="近 1 年",
            required=True,
            key="breadth_range",
            label_visibility="collapsed",
        )
    df_b_view = slice_by_range(df_b, breadth_range)
    with b_info_col:
        st.caption(
            f"目前顯示：{df_b_view['date'].iloc[0]} ～ {df_b_view['date'].iloc[-1]}"
            f"（共 **{len(df_b_view)}** 個交易日，資料庫總計 {len(df_b)} 日）"
        )

    latest_b = df_b.iloc[-1]
    prev_b = df_b.iloc[-2] if len(df_b) >= 2 else latest_b
    m1, m2, m3, m4 = st.columns(4)
    m1.metric(
        f"創 52 週新高 ({latest_b['date']})",
        f"{int(latest_b['nh_52w']):,}",
        f"{int(latest_b['nh_52w'] - prev_b['nh_52w']):+d} 家",
        delta_color="inverse",
    )
    m2.metric(
        "創 52 週新低家數",
        f"{int(latest_b['nl_52w']):,}",
        f"{int(latest_b['nl_52w'] - prev_b['nl_52w']):+d} 家",
        delta_color="normal",
    )
    m3.metric(
        "當日漲停家數",
        f"{int(latest_b['limit_up']):,}",
        f"{int(latest_b['limit_up'] - prev_b['limit_up']):+d} 家",
        delta_color="inverse",
    )
    m4.metric(
        "當日跌停家數",
        f"{int(latest_b['limit_down']):,}",
        f"{int(latest_b['limit_down'] - prev_b['limit_down']):+d} 家",
        delta_color="normal",
    )

    b_col1, b_col2 = st.columns(2)
    with b_col1:
        fig_nh = go.Figure()
        fig_nh.add_trace(
            go.Bar(
                x=df_b_view["date"],
                y=df_b_view["nh_52w"],
                name="52週新高",
                marker_color=UP_COLOR,
                hovertemplate="52週新高: %{y:,} 家<extra></extra>",
            )
        )
        fig_nh.add_trace(
            go.Bar(
                x=df_b_view["date"],
                y=-df_b_view["nl_52w"],
                customdata=df_b_view["nl_52w"],
                name="52週新低",
                marker_color=DOWN_COLOR,
                hovertemplate="52週新低: %{customdata:,} 家<extra></extra>",
            )
        )
        fig_nh.update_layout(
            title=f"每日創 52 週新高 vs 新低家數（{breadth_range}）",
            template="plotly_dark",
            paper_bgcolor=CARD_BG,
            plot_bgcolor=PLOT_BG,
            barmode="relative",
            height=360,
            margin=dict(l=10, r=15, t=44, b=10),
            hovermode="x unified",
            legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="right", x=1),
        )
        fig_nh.update_xaxes(type="category", nticks=8, showgrid=False)
        st.plotly_chart(fig_nh, width="stretch", alt="每日創52週新高與新低家數趨勢圖")
    with b_col2:
        fig_lim = go.Figure()
        fig_lim.add_trace(
            go.Scatter(
                x=df_b_view["date"],
                y=df_b_view["limit_up"],
                name="漲停家數",
                line=dict(color=UP_COLOR, width=2),
                hovertemplate="漲停: %{y:,} 家<extra></extra>",
            )
        )
        fig_lim.add_trace(
            go.Scatter(
                x=df_b_view["date"],
                y=df_b_view["limit_down"],
                name="跌停家數",
                line=dict(color=DOWN_COLOR, width=2),
                hovertemplate="跌停: %{y:,} 家<extra></extra>",
            )
        )
        fig_lim.update_layout(
            title=f"每日漲停 vs 跌停家數趨勢（{breadth_range}）",
            template="plotly_dark",
            paper_bgcolor=CARD_BG,
            plot_bgcolor=PLOT_BG,
            height=360,
            margin=dict(l=10, r=15, t=44, b=10),
            hovermode="x unified",
            legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="right", x=1),
        )
        fig_lim.update_xaxes(type="category", nticks=8, showgrid=False)
        st.plotly_chart(fig_lim, width="stretch", alt="每日漲停與跌停家數趨勢圖")

# ================= 區塊 3：上市櫃合併籌碼與期貨未平倉 =================
st.markdown('<div class="section-header">💰 3. 台股籌碼流向（上市櫃合併法人、融資餘額 ＆ 外資台指期未平倉）</div>', unsafe_allow_html=True)

if df_c_raw.empty:
    st.info("尚未累積籌碼資料。請先執行 `python backfill_history.py --days 300`。")
else:
    df_c = df_c_raw.copy()
    for col in ["otc_foreign_net", "otc_trust_net", "otc_dealer_net", "otc_margin_balance", "otc_margin_diff"]:
        if col not in df_c.columns:
            df_c[col] = 0.0
    df_c = df_c.fillna(0)

    # 上市 + 上櫃合併計算
    df_c["total_foreign"] = (df_c["foreign_net"] + df_c["otc_foreign_net"]).round(2)
    df_c["total_trust"] = (df_c["trust_net"] + df_c["otc_trust_net"]).round(2)
    df_c["total_dealer"] = (df_c["dealer_net"] + df_c["otc_dealer_net"]).round(2)
    df_c["total_inst"] = (df_c["total_foreign"] + df_c["total_trust"] + df_c["total_dealer"]).round(2)
    df_c["total_margin_bal"] = (df_c["margin_balance"] + df_c["otc_margin_balance"]).round(2)
    df_c["total_margin_diff"] = (df_c["margin_diff"] + df_c["otc_margin_diff"]).round(2)
    df_c["futures_oi_diff"] = df_c["foreign_futures_oi"].diff().fillna(0).astype(int)

    c_ctrl_col, c_info_col = st.columns([2, 3], vertical_alignment="center")
    with c_ctrl_col:
        chips_range = st.segmented_control(
            "籌碼顯示區間",
            options=["近 1 個月", "近 3 個月", "近半年", "近 1 年"],
            default="近 3 個月",
            required=True,
            key="chips_range",
            label_visibility="collapsed",
        )
    df_c_view = slice_by_range(df_c, chips_range)
    with c_info_col:
        st.caption(
            f"上市＋上櫃合併統計｜目前顯示：{df_c_view['date'].iloc[0]} ～ {df_c_view['date'].iloc[-1]}"
            f"（共 **{len(df_c_view)}** 個交易日）"
        )

    latest_c = df_c.iloc[-1]
    last_5 = df_c.tail(5)
    last_20 = df_c.tail(20)

    def _md_signed(val: float, fmt: str, unit: str = "") -> str:
        text = f"{val:{fmt}}{unit}"
        if val > 0:
            return f":red[{text}]"
        if val < 0:
            return f":green[{text}]"
        return text

    def _html_signed(val: float, unit: str = "") -> str:
        text = f"{val:+.2f}{unit}"
        if val > 0:
            return f'<b style="color:#f87171;">{text}</b>'
        if val < 0:
            return f'<b style="color:#4ade80;">{text}</b>'
        return f'<b style="color:#cbd5e1;">{text}</b>'

    # 頂部 5 張最新一日合併籌碼數字卡片（正值紅／負值綠）
    f5 = float(last_5["total_foreign"].sum())
    t5 = float(last_5["total_trust"].sum())
    d5 = float(last_5["total_dealer"].sum())
    oi_diff = int(latest_c["futures_oi_diff"])

    c_m1, c_m2, c_m3, c_m4, c_m5 = st.columns(5)
    c_m1.metric(
        f"外資合計 ({latest_c['date']})",
        _md_signed(float(latest_c["total_foreign"]), "+.2f", " 億"),
        f"{f5:+.1f} 億",
        delta_color="inverse",
        delta_description="近5日",
    )
    c_m2.metric(
        "投信合計 (億)",
        _md_signed(float(latest_c["total_trust"]), "+.2f", " 億"),
        f"{t5:+.1f} 億",
        delta_color="inverse",
        delta_description="近5日",
    )
    c_m3.metric(
        "自營商合計 (億)",
        _md_signed(float(latest_c["total_dealer"]), "+.2f", " 億"),
        f"{d5:+.1f} 億",
        delta_color="inverse",
        delta_description="近5日",
    )
    c_m4.metric(
        "合併融資增減 (億)",
        _md_signed(float(latest_c["total_margin_diff"]), "+.2f", " 億"),
        f"總餘額 {latest_c['total_margin_bal']:,.1f} 億",
        delta_color="off",
        delta_arrow="off",
    )
    c_m5.metric(
        "外資台指期未平倉",
        _md_signed(int(latest_c["foreign_futures_oi"]), "+,", " 口"),
        f"{oi_diff:+,} 口",
        delta_color="inverse",
        delta_description="日增減",
    )

    # 累計買賣超數字摘要條（近 5 日 ＆ 近 20 日，正值紅／負值綠）
    st.markdown(
        f'<div class="summary-strip">'
        f'<b>📌 上市櫃合併累計買賣超：</b>'
        f'<b>近 5 日</b>｜三大法人 {_html_signed(float(last_5["total_inst"].sum()), " 億")}'
        f'（外資 {_html_signed(f5)}、投信 {_html_signed(t5)}、自營 {_html_signed(d5)}）｜'
        f'融資 {_html_signed(float(last_5["total_margin_diff"].sum()), " 億")}<br>'
        f'<b>近 20 日</b>｜三大法人 {_html_signed(float(last_20["total_inst"].sum()), " 億")}'
        f'（外資 {_html_signed(float(last_20["total_foreign"].sum()))}、'
        f'投信 {_html_signed(float(last_20["total_trust"].sum()))}、'
        f'自營 {_html_signed(float(last_20["total_dealer"].sum()))}）｜'
        f'融資 {_html_signed(float(last_20["total_margin_diff"].sum()), " 億")}'
        f"</div>",
        unsafe_allow_html=True,
    )

    fig_inst = go.Figure()
    fig_inst.add_trace(
        go.Bar(
            x=df_c_view["date"],
            y=df_c_view["total_foreign"],
            name="外資 (億)",
            marker_color="#38bdf8",
            hovertemplate="外資: %{y:+.2f} 億<extra></extra>",
        )
    )
    fig_inst.add_trace(
        go.Bar(
            x=df_c_view["date"],
            y=df_c_view["total_trust"],
            name="投信 (億)",
            marker_color="#facc15",
            hovertemplate="投信: %{y:+.2f} 億<extra></extra>",
        )
    )
    fig_inst.add_trace(
        go.Bar(
            x=df_c_view["date"],
            y=df_c_view["total_dealer"],
            name="自營商 (億)",
            marker_color="#c084fc",
            hovertemplate="自營商: %{y:+.2f} 億<extra></extra>",
        )
    )
    fig_inst.update_layout(
        title=f"上市櫃合併三大法人每日買賣超趨勢（億元｜{chips_range}）",
        template="plotly_dark",
        paper_bgcolor=CARD_BG,
        plot_bgcolor=PLOT_BG,
        barmode="group",
        height=330,
        margin=dict(l=10, r=15, t=44, b=10),
        hovermode="x unified",
        legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="right", x=1),
    )
    fig_inst.update_xaxes(type="category", nticks=10, showgrid=False)
    st.plotly_chart(fig_inst, width="stretch", alt="上市櫃合併三大法人每日買賣超柱狀圖")

    col_c1, col_c2 = st.columns(2)
    with col_c1:
        fig_m = make_subplots(specs=[[{"secondary_y": True}]])
        fig_m.add_trace(
            go.Bar(
                x=df_c_view["date"],
                y=df_c_view["total_margin_diff"],
                name="融資日增減 (億)",
                marker_color="#f59e0b",
                hovertemplate="融資增減: %{y:+.2f} 億<extra></extra>",
            ),
            secondary_y=False,
        )
        fig_m.add_trace(
            go.Scatter(
                x=df_c_view["date"],
                y=df_c_view["total_margin_bal"],
                name="合併融資餘額 (億)",
                line=dict(color="#38bdf8", width=2),
                hovertemplate="融資餘額: %{y:,.2f} 億<extra></extra>",
            ),
            secondary_y=True,
        )
        fig_m.update_layout(
            title=f"上市櫃合併融資餘額與每日增減（{chips_range}）",
            template="plotly_dark",
            paper_bgcolor=CARD_BG,
            plot_bgcolor=PLOT_BG,
            height=330,
            margin=dict(l=10, r=15, t=44, b=10),
            hovermode="x unified",
            legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="right", x=1),
        )
        fig_m.update_xaxes(type="category", nticks=8, showgrid=False)
        st.plotly_chart(fig_m, width="stretch", alt="上市櫃合併融資餘額與每日增減圖")
    with col_c2:
        oi_colors = [UP_COLOR if v >= 0 else DOWN_COLOR for v in df_c_view["foreign_futures_oi"]]
        fig_oi = go.Figure(
            go.Bar(
                x=df_c_view["date"],
                y=df_c_view["foreign_futures_oi"],
                marker_color=oi_colors,
                name="外資淨口數",
                hovertemplate="外資期貨淨未平倉: %{y:+,} 口<extra></extra>",
            )
        )
        fig_oi.add_hline(y=0, line_dash="dash", line_color="#64748b", line_width=1)
        fig_oi.update_layout(
            title=f"外資台指期未平倉淨口數（紅多 / 綠空｜{chips_range}）",
            template="plotly_dark",
            paper_bgcolor=CARD_BG,
            plot_bgcolor=PLOT_BG,
            height=330,
            margin=dict(l=10, r=15, t=44, b=10),
            hovermode="x unified",
        )
        fig_oi.update_xaxes(type="category", nticks=8, showgrid=False)
        st.plotly_chart(fig_oi, width="stretch", alt="外資台指期未平倉淨口數柱狀圖")

    # 每日籌碼精確數字明細表（由新到舊，正值紅＝買入/增加、負值綠＝賣出/減少）
    st.markdown("**📋 每日上市櫃合併籌碼數字明細**（:red[紅＝買入／增加] ｜ :green[綠＝賣出／減少]）")
    chips_table = (
        df_c_view[
            [
                "date",
                "total_inst",
                "total_foreign",
                "total_trust",
                "total_dealer",
                "total_margin_diff",
                "total_margin_bal",
                "foreign_futures_oi",
                "futures_oi_diff",
            ]
        ]
        .sort_values("date", ascending=False)
        .reset_index(drop=True)
    )

    def _color_buy_sell(val):
        if pd.isna(val):
            return ""
        if val > 0:
            return "color: #f87171; font-weight: 600;"
        if val < 0:
            return "color: #4ade80; font-weight: 600;"
        return "color: #94a3b8;"

    signed_chip_cols = [
        "total_inst",
        "total_foreign",
        "total_trust",
        "total_dealer",
        "total_margin_diff",
        "foreign_futures_oi",
        "futures_oi_diff",
    ]
    styled_chips = chips_table.style.map(_color_buy_sell, subset=signed_chip_cols)

    st.dataframe(
        styled_chips,
        width="stretch",
        hide_index=True,
        height=310,
        alt="每日上市櫃合併三大法人、融資餘額與外資台指期未平倉明細表",
        column_config={
            "date": st.column_config.TextColumn("日期"),
            "total_inst": st.column_config.NumberColumn("三大法人合計 (億)", format="%+.2f"),
            "total_foreign": st.column_config.NumberColumn("外資合計 (億)", format="%+.2f"),
            "total_trust": st.column_config.NumberColumn("投信合計 (億)", format="%+.2f"),
            "total_dealer": st.column_config.NumberColumn("自營商合計 (億)", format="%+.2f"),
            "total_margin_diff": st.column_config.NumberColumn("融資日增減 (億)", format="%+.2f"),
            "total_margin_bal": st.column_config.NumberColumn("合併融資餘額 (億)", format="%,.2f"),
            "foreign_futures_oi": st.column_config.NumberColumn("外資台指期未平倉 (口)", format="%+,d"),
            "futures_oi_diff": st.column_config.NumberColumn("期貨日增減 (口)", format="%+,d"),
        },
    )

# ================= 區塊 4：新台幣兌美元匯率 vs 大盤加權指數（近一年相關度） =================
st.markdown('<div class="section-header">💱 4. 新台幣兌美元匯率（USD/TWD）vs 加權指數近一年走勢</div>', unsafe_allow_html=True)

fx_df = load_fx_data("TWD=X", period="2y")
if fx_df.empty:
    st.info("暫無法取得新台幣兌美元匯率歷史資料。")
else:
    fx_1y = fx_df.tail(252).copy()
    fx_last = fx_1y.iloc[-1]
    fx_prev = fx_1y.iloc[-2] if len(fx_1y) >= 2 else fx_last
    fx_diff = float(fx_last["Close"] - fx_prev["Close"])
    fx_pct = (fx_diff / float(fx_prev["Close"]) * 100) if float(fx_prev["Close"]) > 0 else 0.0
    fx_high_1y = float(fx_1y["Close"].max())
    fx_low_1y = float(fx_1y["Close"].min())
    fx_high_date = str(fx_1y.loc[fx_1y["Close"].idxmax(), "DateStr"])
    fx_low_date = str(fx_1y.loc[fx_1y["Close"].idxmin(), "DateStr"])

    above_20 = bool(pd.notna(fx_last["MA20"]) and fx_last["Close"] > fx_last["MA20"])
    above_60 = bool(pd.notna(fx_last["MA60"]) and fx_last["Close"] > fx_last["MA60"])
    if above_20 and above_60:
        fx_trend = "🔴 台幣偏貶"
        fx_hint = "站上 20/60MA｜外資偏匯出"
    elif (not above_20) and (not above_60):
        fx_trend = "🟢 台幣偏升"
        fx_hint = "跌破 20/60MA｜利資金匯入"
    else:
        fx_trend = "🟡 區間震盪"
        fx_hint = "20/60MA 分歧整理"

    # 以近一年台股開盤日為主對齊加權指數與 USD/TWD 匯率，方便直接比對相關度
    if not twii_df.empty:
        twii_1y = twii_df[["DateStr", "Close"]].tail(245).rename(columns={"Close": "TWII_Close"}).copy()
        fx_all_close = fx_df[["DateStr", "Close"]].rename(columns={"Close": "FX_Close"})
        merged_fx = twii_1y.merge(fx_all_close, on="DateStr", how="left")
        merged_fx["FX_Close"] = merged_fx["FX_Close"].ffill().bfill()
        corr_val = float(merged_fx["FX_Close"].corr(merged_fx["TWII_Close"])) if len(merged_fx) >= 10 else None
    else:
        merged_fx = fx_1y[["DateStr", "Close"]].rename(columns={"Close": "FX_Close"}).copy()
        merged_fx["TWII_Close"] = pd.NA
        corr_val = None

    fx_m1, fx_m2, fx_m3, fx_m4 = st.columns(4)
    fx_m1.metric(
        f"USD/TWD ({fx_last['DateStr']})",
        f"{float(fx_last['Close']):.3f}",
        f"{fx_diff:+.3f} ({fx_pct:+.2f}%)",
        delta_color="off",
    )
    fx_m2.metric("近 1 年高點（台幣最弱）", f"{fx_high_1y:.3f}", f"日期 {fx_high_date}", delta_color="off", delta_arrow="off")
    fx_m3.metric("近 1 年低點（台幣最強）", f"{fx_low_1y:.3f}", f"日期 {fx_low_date}", delta_color="off", delta_arrow="off")
    fx_m4.metric("匯率趨勢判讀", fx_trend, fx_hint, delta_color="off", delta_arrow="off")

    fx_invert = st.toggle(
        "反轉匯率 Y 軸（讓台幣升值方向往上，方便直接比對與大盤同向走勢／背離）",
        value=False,
        key="fx_invert_axis",
    )

    fig_fx = make_subplots(specs=[[{"secondary_y": True}]])
    fig_fx.add_trace(
        go.Scatter(
            x=merged_fx["DateStr"],
            y=merged_fx["FX_Close"],
            name="USD/TWD 匯率（左軸）",
            mode="lines",
            line=dict(color="#38bdf8", width=2.2),
            hovertemplate="USD/TWD: %{y:.3f}<extra></extra>",
        ),
        secondary_y=False,
    )
    if merged_fx["TWII_Close"].notna().any():
        fig_fx.add_trace(
            go.Scatter(
                x=merged_fx["DateStr"],
                y=merged_fx["TWII_Close"],
                name="加權指數 ^TWII（右軸）",
                mode="lines",
                line=dict(color="#facc15", width=2.2),
                hovertemplate="加權指數: %{y:,.2f}<extra></extra>",
            ),
            secondary_y=True,
        )

    fx_min_plot = float(merged_fx["FX_Close"].min())
    fx_max_plot = float(merged_fx["FX_Close"].max())
    y_pad_fx = max((fx_max_plot - fx_min_plot) * 0.12, 0.15)
    fx_axis_range = (
        [fx_max_plot + y_pad_fx, fx_min_plot - y_pad_fx]
        if fx_invert
        else [fx_min_plot - y_pad_fx, fx_max_plot + y_pad_fx]
    )

    corr_txt = f"｜近1年相關係數 r = {corr_val:+.2f}" if (corr_val is not None and pd.notna(corr_val)) else ""
    dir_txt = "（左軸已反轉：↑台幣升值）" if fx_invert else "（左軸：↑台幣貶值、↓台幣升值）"

    fig_fx.update_layout(
        title=dict(
            text=f"USD/TWD 匯率 vs 台灣加權指數近 1 年對照{corr_txt}{dir_txt}",
            x=0.01,
            font=dict(size=14),
        ),
        template="plotly_dark",
        paper_bgcolor=CARD_BG,
        plot_bgcolor=PLOT_BG,
        height=390,
        margin=dict(l=55, r=78, t=50, b=10),
        hovermode="x unified",
        legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="right", x=1),
    )
    fig_fx.update_xaxes(type="category", nticks=10, showgrid=False, range=[-1, len(merged_fx) + 4])
    fig_fx.update_yaxes(
        title_text="USD/TWD",
        title_font=dict(color="#38bdf8", size=12),
        tickfont=dict(color="#38bdf8"),
        range=fx_axis_range,
        showgrid=True,
        gridcolor="rgba(255,255,255,0.06)",
        secondary_y=False,
    )
    fig_fx.update_yaxes(
        title_text="加權指數 (^TWII)",
        title_font=dict(color="#facc15", size=12),
        tickfont=dict(color="#facc15"),
        tickformat=",.0f",
        exponentformat="none",
        automargin=True,
        showgrid=False,
        secondary_y=True,
    )
    st.plotly_chart(
        fig_fx,
        width="stretch",
        config={"displayModeBar": "hover"},
        alt="新台幣兌美元匯率與台灣加權指數近一年雙軸對照走勢圖",
    )

# ================= 區塊 5：上市細分類股強弱與資金流向 =================
st.markdown('<div class="section-header">🔥 5. 上市類股強弱與資金流向</div>', unsafe_allow_html=True)

if df_s_raw.empty:
    st.info("尚未累積類股資料。請執行一次 `python update_data.py` 即可抓取當日類股流向。")
else:
    df_s = df_s_raw[~df_s_raw["sector"].isin(EXCLUDED_PARENT_SECTORS)].copy()
    latest_s_date = df_s["date"].max()
    day_s = df_s[df_s["date"] == latest_s_date].sort_values("weight_pct", ascending=False).copy()

    sec_ctrl1, sec_ctrl2 = st.columns([1.4, 2.6], vertical_alignment="center")
    with sec_ctrl1:
        sec_chart_mode = st.segmented_control(
            "類股圖表模式",
            options=["排行長條圖", "四象限圖"],
            default="排行長條圖",
            required=True,
            key="sec_chart_mode",
            label_visibility="collapsed",
        )
    with sec_ctrl2:
        if sec_chart_mode == "排行長條圖":
            sec_sort_mode = st.segmented_control(
                "排行依據",
                options=["比重 Top15", "漲幅 Top15", "跌幅 Top15", "流入 Top15"],
                default="比重 Top15",
                required=True,
                key="sec_sort_mode",
                label_visibility="collapsed",
            )
        else:
            st.caption(f"日期：{latest_s_date}｜已排除重複母類，自動避讓標示焦點類股，滑鼠移入看全部 32 類股")

    s_col1, s_col2 = st.columns([1.3, 1])
    with s_col1:
        if sec_chart_mode == "排行長條圖":
            if sec_sort_mode == "比重 Top15":
                plot_df = day_s.nlargest(15, "weight_pct").sort_values("weight_pct", ascending=True)
            elif sec_sort_mode == "漲幅 Top15":
                plot_df = day_s.nlargest(15, "change_pct").sort_values("change_pct", ascending=True)
            elif sec_sort_mode == "跌幅 Top15":
                plot_df = day_s.nsmallest(15, "change_pct").sort_values("change_pct", ascending=False)
            else:
                plot_df = day_s.nlargest(15, "weight_diff").sort_values("weight_diff", ascending=True)

            bar_colors = [UP_COLOR if v >= 0 else DOWN_COLOR for v in plot_df["change_pct"]]
            max_abs = max(float(plot_df["change_pct"].abs().max()), 1.0)

            fig_sec = go.Figure(
                go.Bar(
                    x=plot_df["change_pct"],
                    y=plot_df["sector"],
                    orientation="h",
                    marker_color=bar_colors,
                    customdata=plot_df[["weight_pct", "weight_diff", "amount_bn"]].values,
                    hovertemplate=(
                        "<b>%{y}</b><br>"
                        "當日漲跌幅: %{x:+.2f}%<br>"
                        "成交比重: %{customdata[0]:.2f}% (增減 %{customdata[1]:+.2f}%)<br>"
                        "成交金額: %{customdata[2]:,.2f} 億<extra></extra>"
                    ),
                )
            )
            fig_sec.add_vline(x=0, line_color="#64748b", line_width=1)

            # 將數值標籤統一垂直對齊在繪圖區右側空白欄，徹底杜絕負向長條文字撞到左側 Y 軸類股名稱
            for _, row in plot_df.iterrows():
                chg = float(row["change_pct"])
                w = float(row["weight_pct"])
                wd = float(row["weight_diff"])
                arrow = "▲" if wd > 0 else "▼" if wd < 0 else "─"
                chg_color = "#fca5a5" if chg > 0 else "#86efac" if chg < 0 else "#cbd5e1"
                fig_sec.add_annotation(
                    xref="paper",
                    yref="y",
                    x=1.02,
                    y=row["sector"],
                    xanchor="left",
                    yanchor="middle",
                    showarrow=False,
                    text=(
                        f"<b style='color:{chg_color}'>{chg:+.2f}%</b>"
                        f" <span style='color:#94a3b8'>｜</span> "
                        f"<span style='color:#e2e8f0'>{w:.1f}% ({arrow}{abs(wd):.2f}%)</span>"
                    ),
                    font=dict(size=11),
                )

            fig_sec.update_layout(
                title=dict(
                    text=f"細分類股強弱（{latest_s_date}｜{sec_sort_mode}）",
                    x=0.01,
                    y=0.97,
                    font=dict(size=14),
                ),
                template="plotly_dark",
                paper_bgcolor=CARD_BG,
                plot_bgcolor=PLOT_BG,
                height=520,
                margin=dict(l=10, r=195, t=50, b=15),
                xaxis=dict(
                    title="當日漲跌幅 (%)",
                    range=[-max_abs * 1.15, max_abs * 1.15],
                    showgrid=True,
                    gridcolor="rgba(255,255,255,0.06)",
                ),
                yaxis=dict(showgrid=False, automargin=True, tickfont=dict(size=12)),
            )
            st.plotly_chart(
                fig_sec,
                width="stretch",
                config={"displayModeBar": "hover"},
                alt="上市細分類股漲跌幅與資金比重水平長條圖",
            )
        else:
            day_s["label"] = select_non_overlapping_labels(day_s, max_labels=7)
            x_pad = max(float(day_s["weight_diff"].abs().max()) * 0.25, 0.3)
            y_pad = max(float(day_s["change_pct"].abs().max()) * 0.2, 0.6)
            x_min = float(day_s["weight_diff"].min()) - x_pad
            x_max = float(day_s["weight_diff"].max()) + x_pad
            y_min = float(day_s["change_pct"].min()) - y_pad
            y_max = float(day_s["change_pct"].max()) + y_pad

            fig_bubble = px.scatter(
                day_s,
                x="weight_diff",
                y="change_pct",
                size="weight_pct",
                size_max=42,
                color="change_pct",
                hover_name="sector",
                text="label",
                hover_data={"weight_pct": ":.2f", "weight_diff": ":+.2f", "change_pct": ":+.2f", "amount_bn": ":.2f", "label": False},
                color_continuous_scale=[[0, DOWN_COLOR], [0.5, "#94a3b8"], [1, UP_COLOR]],
                color_continuous_midpoint=0,
                labels={
                    "weight_diff": "成交比重增減 (%)",
                    "change_pct": "當日漲跌幅 (%)",
                    "weight_pct": "成交比重 (%)",
                    "amount_bn": "成交值 (億)",
                },
                title=f"類股資金流向四象限 ({latest_s_date})",
                template="plotly_dark",
                height=520,
            )
            fig_bubble.add_hline(y=0, line_dash="dash", line_color="#64748b")
            fig_bubble.add_vline(x=0, line_dash="dash", line_color="#64748b")
            fig_bubble.update_traces(textposition="top center", textfont=dict(size=11, color="#f8fafc"))
            # 四象限輔助說明
            fig_bubble.add_annotation(x=x_max * 0.96, y=y_max * 0.94, text="價漲量增（強勢主流）", showarrow=False, font=dict(size=11, color="#fca5a5"), xanchor="right")
            fig_bubble.add_annotation(x=x_max * 0.96, y=y_min * 0.94, text="價跌量增（承接/出貨）", showarrow=False, font=dict(size=11, color="#fde68a"), xanchor="right")
            fig_bubble.add_annotation(x=x_min * 0.96, y=y_max * 0.94, text="價漲量縮（溫和反彈）", showarrow=False, font=dict(size=11, color="#93c5fd"), xanchor="left")
            fig_bubble.add_annotation(x=x_min * 0.96, y=y_min * 0.94, text="價跌量縮（資金退潮）", showarrow=False, font=dict(size=11, color="#86efac"), xanchor="left")
            fig_bubble.update_layout(
                paper_bgcolor=CARD_BG,
                plot_bgcolor=PLOT_BG,
                margin=dict(l=10, r=10, t=48, b=10),
                xaxis=dict(range=[x_min, x_max]),
                yaxis=dict(range=[y_min, y_max]),
            )
            st.plotly_chart(
                fig_bubble,
                width="stretch",
                config={"displayModeBar": "hover"},
                alt="類股資金流向四象限氣泡圖",
            )

    with s_col2:
        max_w = max(float(day_s["weight_pct"].max()), 1.0)
        st.dataframe(
            day_s[["sector", "change_pct", "weight_pct", "weight_diff", "amount_bn"]],
            width="stretch",
            hide_index=True,
            height=520,
            alt="上市細分類股漲跌幅、成交比重與成交值完整表格",
            column_config={
                "sector": st.column_config.TextColumn("類股"),
                "change_pct": st.column_config.NumberColumn("漲跌幅 (%)", format="%+.2f%%"),
                "weight_pct": st.column_config.ProgressColumn(
                    "成交比重 (%)",
                    format="%.2f%%",
                    min_value=0.0,
                    max_value=max_w,
                ),
                "weight_diff": st.column_config.NumberColumn("比重增減 (%)", format="%+.2f%%"),
                "amount_bn": st.column_config.NumberColumn("成交值 (億)", format="%,.2f"),
            },
        )

# ================= 區塊 6：美日韓六大國際股市 =================
st.markdown('<div class="section-header">🌍 6. 美、日、韓六大國際股市日線與位階（含成交量 50MA）</div>', unsafe_allow_html=True)

intl_list = [(k, v) for k, v in GLOBAL_INDICES.items() if v not in ("^TWII", "^TWOII")]
for i in range(0, len(intl_list), 2):
    cols = st.columns(2)
    for j in range(2):
        if i + j < len(intl_list):
            name, sym = intl_list[i + j]
            with cols[j]:
                idf = load_index_data(sym)
                iev = evaluate_trend(idf)
                st.plotly_chart(
                    plot_kline(idf, f"{name} ｜ {iev['status']} ({iev['chg_pct']:+.2f}%)", kline_days, height=380),
                    width="stretch",
                    alt=f"{name}日K線、均線與成交量50MA",
                )
                render_check_bar(name.split(" ")[0], iev)
