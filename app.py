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
st.markdown("""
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
        font-size: 0.88rem;
        font-weight: 600;
    }
    div[data-testid="stMetricValue"] {
        color: #f8fafc;
        font-size: 1.65rem;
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
        font-size: 0.88rem;
        color: #cbd5e1;
    }
</style>
""", unsafe_allow_html=True)

DB_PATH = "data/war_room.db"
UP_COLOR = "#ef4444"    # 台灣紅漲
DOWN_COLOR = "#22c55e"  # 台灣綠跌
CARD_BG = "#111827"
PLOT_BG = "#0f172a"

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
    df = yf.Ticker(symbol).history(period=period)

    # 若 Yahoo Finance 抓不到櫃買指數 (^TWOII)，自動改用 FinMind API 抓取 2 年真實歷史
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
                df = raw.rename(columns={
                    "open": "Open", "max": "High", "min": "Low",
                    "close": "Close", "Trading_Volume": "Volume"
                })[["Open", "High", "Low", "Close", "Volume"]]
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
    df["DateStr"] = df.index.strftime("%Y-%m-%d")
    return df


def evaluate_trend(df: pd.DataFrame) -> dict:
    if df.empty or len(df) < 205:
        return {"status": "資料不足", "score": 0, "checks": [], "close": 0, "chg_pct": 0, "date": ""}
    last = df.iloc[-1]
    prev = df.iloc[-2]
    chg_pct = (last["Close"] - prev["Close"]) / prev["Close"] * 100

    checks = [
        ("站上 20MA", last["Close"] > last["MA20"]),
        ("20MA 走揚", bool(last["MA20_up"])),
        ("站上 50MA", last["Close"] > last["MA50"]),
        ("50MA 走揚", bool(last["MA50_up"])),
        ("150MA 走揚", bool(last["MA150_up"])),
        ("200MA 走揚", bool(last["MA200_up"])),
        ("多頭排列 (50>150>200)", last["MA50"] > last["MA150"] > last["MA200"]),
    ]
    passed = sum(1 for _, ok in checks if ok)
    score = int(passed / len(checks) * 100)

    if score >= 85:
        status = "🟢 強勢多頭"
    elif score >= 55:
        status = "🟡 高檔震盪 / 盤整"
    else:
        status = "🔴 弱勢修正 / 空頭"

    return {
        "close": last["Close"],
        "chg_pct": chg_pct,
        "date": last["DateStr"],
        "status": status,
        "score": score,
        "checks": checks,
    }


def plot_kline(df: pd.DataFrame, title: str, days: int = 120, height: int = 420):
    if df.empty or "DateStr" not in df.columns:
        fig = go.Figure()
        fig.update_layout(
            title=dict(text=f"{title} (暫無報價資料)", x=0.01, font=dict(size=15)),
            template="plotly_dark", paper_bgcolor=CARD_BG, plot_bgcolor=PLOT_BG, height=height,
            annotations=[dict(text="暫無法取得此指數歷史資料", showarrow=False, font=dict(size=14, color="#94a3b8"))]
        )
        return fig

    sub = df.tail(days).copy()
    fig = make_subplots(
        rows=2, cols=1, shared_xaxes=True,
        vertical_spacing=0.04, row_heights=[0.78, 0.22]
    )
    fig.add_trace(
        go.Candlestick(
            x=sub["DateStr"], open=sub["Open"], high=sub["High"],
            low=sub["Low"], close=sub["Close"], name="日K",
            increasing_line_color=UP_COLOR, increasing_fillcolor=UP_COLOR,
            decreasing_line_color=DOWN_COLOR, decreasing_fillcolor=DOWN_COLOR,
        ), row=1, col=1
    )
    ma_colors = {20: "#facc15", 50: "#38bdf8", 150: "#c084fc", 200: "#f97316"}
    for ma, color in ma_colors.items():
        fig.add_trace(
            go.Scatter(
                x=sub["DateStr"], y=sub[f"MA{ma}"], name=f"{ma}MA",
                line=dict(color=color, width=1.4), opacity=0.9
            ), row=1, col=1
        )

    vol_colors = [UP_COLOR if c >= o else DOWN_COLOR for c, o in zip(sub["Close"], sub["Open"])]
    fig.add_trace(
        go.Bar(x=sub["DateStr"], y=sub["Volume"], name="成交量", marker_color=vol_colors, opacity=0.6),
        row=2, col=1
    )
    fig.update_layout(
        title=dict(text=title, x=0.01, font=dict(size=15)),
        template="plotly_dark",
        paper_bgcolor=CARD_BG,
        plot_bgcolor=PLOT_BG,
        height=height,
        margin=dict(l=10, r=10, t=42, b=10),
        xaxis_rangeslider_visible=False,
        legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="right", x=1),
        hovermode="x unified",
    )
    fig.update_xaxes(type="category", nticks=8, showgrid=False)
    fig.update_yaxes(showgrid=True, gridcolor="rgba(255,255,255,0.06)")
    return fig


def load_db_table(table_name: str) -> pd.DataFrame:
    if not os.path.exists(DB_PATH):
        return pd.DataFrame()
    conn = sqlite3.connect(DB_PATH)
    try:
        return pd.read_sql_query(f"SELECT * FROM {table_name} ORDER BY date ASC", conn)
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


# ================= 側邊欄控制 =================
with st.sidebar:
    st.header("⚙️ 戰情室設定")
    kline_days = st.select_slider("日 K 線顯示天數", options=[60, 120, 180, 250], value=120)
    if st.button("🔄 重新整理報價快取", use_container_width=True):
        st.cache_data.clear()
        st.rerun()
    st.divider()
    st.caption("指數日線：Yahoo Finance / FinMind\n寬度 / 籌碼 / 類股：TWSE / TPEx / TAIFEX 盤後資料庫")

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
    delta_color="inverse"
)
c2.metric("上市多空狀態", twii_eval["status"], f"均線評分 {twii_eval['score']} / 100", delta_color="off")
c3.metric(
    f"櫃買指數 ({twoii_eval['date']})",
    f"{twoii_eval['close']:,.2f}",
    f"{twoii_eval['chg_pct']:+.2f}%",
    delta_color="inverse"
)
c4.metric("上櫃多空狀態", twoii_eval["status"], f"均線評分 {twoii_eval['score']} / 100", delta_color="off")

# ================= 區塊 1：上市 & 上櫃日線圖 =================
st.markdown('<div class="section-header">📈 1. 台股上市 & 上櫃指數日K線與均線位階</div>', unsafe_allow_html=True)

col_l, col_r = st.columns(2)
with col_l:
    st.plotly_chart(plot_kline(twii_df, "台灣加權指數 (^TWII) 日K線", kline_days), use_container_width=True)
    checks_html = " ｜ ".join([f"{'✅' if ok else '❌'} {label}" for label, ok in twii_eval["checks"]])
    st.markdown(f'<div class="check-bar"><b>加權位階：</b>{checks_html}</div>', unsafe_allow_html=True)
with col_r:
    st.plotly_chart(plot_kline(twoii_df, "櫃買指數 (^TWOII) 日K線", kline_days), use_container_width=True)
    checks_html = " ｜ ".join([f"{'✅' if ok else '❌'} {label}" for label, ok in twoii_eval["checks"]])
    st.markdown(f'<div class="check-bar"><b>櫃買位階：</b>{checks_html}</div>', unsafe_allow_html=True)

# ================= 區塊 2：市場寬度 =================
st.markdown('<div class="section-header">🌊 2. 市場寬度（創 52 週新高/新低 ＆ 漲跌停家數）</div>', unsafe_allow_html=True)

df_b = load_db_table("market_breadth")
if df_b.empty:
    st.info("尚未累積盤後寬度資料。請先執行 `python backfill_history.py --days 30` 建立資料庫。")
else:
    latest_b = df_b.iloc[-1]
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("創 52 週新高家數", int(latest_b["nh_52w"]))
    m2.metric("創 52 週新低家數", int(latest_b["nl_52w"]))
    m3.metric("今日漲停家數", int(latest_b["limit_up"]))
    m4.metric("今日跌停家數", int(latest_b["limit_down"]))

    b_col1, b_col2 = st.columns(2)
    with b_col1:
        fig_nh = go.Figure()
        fig_nh.add_trace(go.Bar(x=df_b["date"], y=df_b["nh_52w"], name="52週新高", marker_color=UP_COLOR))
        fig_nh.add_trace(go.Bar(x=df_b["date"], y=-df_b["nl_52w"], name="52週新低", marker_color=DOWN_COLOR))
        fig_nh.update_layout(
            title="每日創 52 週新高 vs 新低家數", template="plotly_dark",
            paper_bgcolor=CARD_BG, plot_bgcolor=PLOT_BG, barmode="relative", height=340,
            margin=dict(l=10, r=10, t=40, b=10)
        )
        st.plotly_chart(fig_nh, use_container_width=True)
    with b_col2:
        fig_lim = go.Figure()
        fig_lim.add_trace(go.Scatter(x=df_b["date"], y=df_b["limit_up"], name="漲停家數", line=dict(color=UP_COLOR, width=2)))
        fig_lim.add_trace(go.Scatter(x=df_b["date"], y=df_b["limit_down"], name="跌停家數", line=dict(color=DOWN_COLOR, width=2)))
        fig_lim.update_layout(
            title="每日漲停 vs 跌停家數趨勢", template="plotly_dark",
            paper_bgcolor=CARD_BG, plot_bgcolor=PLOT_BG, height=340,
            margin=dict(l=10, r=10, t=40, b=10)
        )
        st.plotly_chart(fig_lim, use_container_width=True)

# ================= 區塊 3：籌碼與期貨未平倉 =================
st.markdown('<div class="section-header">💰 3. 籌碼流向（三大法人、融資餘額 ＆ 外資台指期未平倉）</div>', unsafe_allow_html=True)

df_c = load_db_table("chips_daily")
if df_c.empty:
    st.info("尚未累積籌碼資料。請先執行 `python backfill_history.py --days 30`。")
else:
    market_opt = st.radio("切換籌碼市場", ["上市 (TWSE)", "上櫃 (TPEx)"], horizontal=True)
    prefix = "" if market_opt == "上市 (TWSE)" else "otc_"
    f_col, t_col, d_col = f"{prefix}foreign_net", f"{prefix}trust_net", f"{prefix}dealer_net"
    mb_col, md_col = f"{prefix}margin_balance", f"{prefix}margin_diff"

    latest_c = df_c.iloc[-1]
    c_m1, c_m2, c_m3, c_m4 = st.columns(4)
    c_m1.metric(f"{market_opt[:2]}外資買賣超 (億)", f"{latest_c[f_col]:+.2f}")
    c_m2.metric(f"{market_opt[:2]}投信買賣超 (億)", f"{latest_c[t_col]:+.2f}")
    c_m3.metric(
        f"{market_opt[:2]}融資增減 (億)",
        f"{latest_c[md_col]:+.2f}",
        f"餘額 {latest_c[mb_col]:.1f} 億",
        delta_color="off"
    )
    c_m4.metric("外資台指期未平倉 (口)", f"{int(latest_c['foreign_futures_oi']):+,}")

    fig_inst = go.Figure()
    fig_inst.add_trace(go.Bar(x=df_c["date"], y=df_c[f_col], name="外資 (億)", marker_color="#38bdf8"))
    fig_inst.add_trace(go.Bar(x=df_c["date"], y=df_c[t_col], name="投信 (億)", marker_color="#facc15"))
    fig_inst.add_trace(go.Bar(x=df_c["date"], y=df_c[d_col], name="自營商 (億)", marker_color="#c084fc"))
    fig_inst.update_layout(
        title=f"{market_opt} 三大法人每日買賣超趨勢 (億元)", template="plotly_dark",
        paper_bgcolor=CARD_BG, plot_bgcolor=PLOT_BG, barmode="group", height=320,
        margin=dict(l=10, r=10, t=40, b=10)
    )
    st.plotly_chart(fig_inst, use_container_width=True)

    col_c1, col_c2 = st.columns(2)
    with col_c1:
        fig_m = make_subplots(specs=[[{"secondary_y": True}]])
        fig_m.add_trace(go.Bar(x=df_c["date"], y=df_c[md_col], name="融資日增減 (億)", marker_color="#f59e0b"), secondary_y=False)
        fig_m.add_trace(go.Scatter(x=df_c["date"], y=df_c[mb_col], name="融資餘額 (億)", line=dict(color="#38bdf8", width=2)), secondary_y=True)
        fig_m.update_layout(
            title=f"{market_opt} 融資餘額與每日增減", template="plotly_dark",
            paper_bgcolor=CARD_BG, plot_bgcolor=PLOT_BG, height=320,
            margin=dict(l=10, r=10, t=40, b=10)
        )
        st.plotly_chart(fig_m, use_container_width=True)
    with col_c2:
        oi_colors = [UP_COLOR if v >= 0 else DOWN_COLOR for v in df_c["foreign_futures_oi"]]
        fig_oi = go.Figure(go.Bar(x=df_c["date"], y=df_c["foreign_futures_oi"], marker_color=oi_colors, name="外資淨口數"))
        fig_oi.update_layout(
            title="外資台指期未平倉淨口數 (紅多 / 綠空)", template="plotly_dark",
            paper_bgcolor=CARD_BG, plot_bgcolor=PLOT_BG, height=320,
            margin=dict(l=10, r=10, t=40, b=10)
        )
        st.plotly_chart(fig_oi, use_container_width=True)

# ================= 區塊 4：類股強弱與資金流向 =================
st.markdown('<div class="section-header">🔥 4. 上市類股強弱與資金流向</div>', unsafe_allow_html=True)

df_s = load_db_table("sector_flow")
if df_s.empty:
    st.info("尚未累積類股資料。請執行一次 `python update_data.py` 即可抓取當日類股流向。")
else:
    latest_date = df_s["date"].max()
    day_s = df_s[df_s["date"] == latest_date].sort_values("weight_pct", ascending=False)

    s_col1, s_col2 = st.columns([1.3, 1])
    with s_col1:
        fig_bubble = px.scatter(
            day_s, x="weight_diff", y="change_pct", size="weight_pct", color="change_pct",
            hover_name="sector", text="sector",
            color_continuous_scale=[[0, DOWN_COLOR], [0.5, "#94a3b8"], [1, UP_COLOR]],
            color_continuous_midpoint=0,
            labels={"weight_diff": "成交比重增減 (%)", "change_pct": "當日漲跌幅 (%)", "weight_pct": "成交比重 (%)"},
            title=f"類股資金流向四象限 ({latest_date})",
            template="plotly_dark", height=440
        )
        fig_bubble.add_hline(y=0, line_dash="dash", line_color="gray")
        fig_bubble.add_vline(x=0, line_dash="dash", line_color="gray")
        fig_bubble.update_traces(textposition="top center")
        fig_bubble.update_layout(paper_bgcolor=CARD_BG, plot_bgcolor=PLOT_BG, margin=dict(l=10, r=10, t=42, b=10))
        st.plotly_chart(fig_bubble, use_container_width=True)
    with s_col2:
        st.dataframe(
            day_s[["sector", "change_pct", "weight_pct", "weight_diff", "amount_bn"]].rename(columns={
                "sector": "類股", "change_pct": "漲跌幅 (%)", "weight_pct": "比重 (%)",
                "weight_diff": "比重差 (%)", "amount_bn": "成交值 (億)"
            }),
            use_container_width=True, hide_index=True, height=440
        )

# ================= 區塊 5：美日韓六大國際股市 =================
st.markdown('<div class="section-header">🌍 5. 美、日、韓六大國際股市日線</div>', unsafe_allow_html=True)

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
                    plot_kline(idf, f"{name} ｜ {iev['status']} ({iev['chg_pct']:+.2f}%)", kline_days, height=360),
                    use_container_width=True
                )