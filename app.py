import math
import re
import time
import concurrent.futures
from datetime import datetime, timezone, timedelta

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st

try:
    import gspread
    from google.oauth2.service_account import Credentials
    GSPREAD_AVAILABLE = True
except ImportError:
    GSPREAD_AVAILABLE = False

st.set_page_config(layout="wide", page_title="幣安 5 分鐘實證狙擊系統 V3.4 (精準強攻版)")

# --- 全局常數（純 BTC / ETH 雙核心） ---
AVAILABLE_SYMBOLS = ["BTCUSDT", "ETHUSDT"]
WEEKDAY_MAP = ["一", "二", "三", "四", "五", "六", "日"]

# 14 天真實回測校準之逆勢基準勝率（補上 vol < 3.0x 量能煞車後校準）
# 軌道 1：BTC 維持 40.4%；ETH 補上 vol<3.0x 後實測升至 42.86%，保守定於 38.5%
REBOUND_EMPIRICAL_WR = {
    "BTCUSDT": 0.404,
    "ETHUSDT": 0.385,
}
# 軌道 2 (RSI >75/<25 + 寬鬆雙煞車 moat<=2.2 & vol<3.0x)：避美盤 12~30U 實測 42.68%，保守定於 41.0% (+5%門檻=12.80U)
RSI_HOT_REVERSAL_WR = 0.410

# 雙軌逆勢統一黃金報價射程（實證 12.0 ~ 30.0 U 避開樂透區且不漏 12~14.3 U 金礦）
REBOUND_QUOTE_MIN = 12.0
REBOUND_QUOTE_MAX = 30.0

# 223 筆實戰試算表校準之「幣種專屬」造市商定價與鎖單紅線參數
COIN_MM_CFG = {
    "BTCUSDT": {"fee": 0.015, "spread": 0.004, "vol_mult": 1.03, "lock_sec": 75, "lock_z": 2.15},
    "ETHUSDT": {"fee": 0.020, "spread": 0.006, "vol_mult": 1.01, "lock_sec": 145, "lock_z": 1.85},
}
DEFAULT_MM_CFG = {"fee": 0.020, "spread": 0.005, "vol_mult": 1.02, "lock_sec": 75, "lock_z": 2.10}

# 音效冷卻秒數（幣種獨立計時，防止 3 秒高頻掃描連環轟炸，也不會互相吃掉提示音）
SOUND_COOLDOWN_SEC = 12.0

# 維持與既有 Google Sheets 完全相容的 25 欄結構
SHEET_HEADERS = [
    "紀錄時間(UTC+8)", "5分K開盤時間", "幣種", "剩餘秒數", "時段屬性",
    "5分開盤價", "當下Mid價", "價差", "1分ATR", "護城河倍數",
    "1分波動率(sigma)", "Z_Score", "V3預估勝率(%)", "建議5U門檻",
    "系統方向", "戰術標籤", "校正量能比", "是否縮量(<0.5x)",
    "主動買盤比(%)", "1分RSI", "本幣1H趨勢",
    "UP_5U可拿回", "DOWN_5U可拿回", "造市商抽水率(%)", "備註"
]

# --- Session State 初始化 ---
if "selected_symbol" not in st.session_state or st.session_state.selected_symbol not in AVAILABLE_SYMBOLS:
    st.session_state.selected_symbol = "BTCUSDT"
if "latest_context" not in st.session_state:
    st.session_state.latest_context = None
if "latest_df1m_cache" not in st.session_state:
    st.session_state.latest_df1m_cache = {}
if "frozen_snapshot" not in st.session_state:
    st.session_state.frozen_snapshot = None
if "last_submit_feedback" not in st.session_state:
    st.session_state.last_submit_feedback = None
if "local_records" not in st.session_state:
    st.session_state.local_records = []
if "manual_base_override" not in st.session_state:
    st.session_state.manual_base_override = None  # {"symbol": str, "round": str, "price": float}
if "last_sound_states" not in st.session_state:
    # V3.4 升級：按幣種各自獨立記錄冷卻鎖，避免背景雷達吃掉主戰場黃金提示
    st.session_state.last_sound_states = {}

# --- 注入 CSS：平板觸控友善超大按鈕與放大核取方塊 ---
st.markdown("""
<style>
div[data-testid="stCheckbox"] label span {
    font-size: 16px !important;
    font-weight: bold;
    color: #E0E0E0;
}
div[data-testid="stCheckbox"] label div[role="checkbox"] {
    transform: scale(1.25);
    margin-right: 10px;
}
.symbol-btn-wrap button {
    height: 54px !important;
    font-size: 21px !important;
    font-weight: bold !important;
    border-radius: 10px !important;
}
.freeze-btn-wrap button {
    height: 46px !important;
    font-size: 16px !important;
    font-weight: bold !important;
    border-radius: 8px !important;
}
</style>
""", unsafe_allow_html=True)


# --- 時間、時段與連線工具 ---
def get_taiwan_time_info():
    """取得台灣時間 (UTC+8, tz-naive)、5 分鐘局號、剩餘秒數與時段標籤"""
    now_utc = datetime.now(timezone.utc)
    ts = now_utc.timestamp()
    now_tw = now_utc.replace(tzinfo=None) + timedelta(hours=8)

    epoch_5m = int(ts // 300)
    sec_elapsed_5m = int(ts % 300)
    sec_left = 300 - sec_elapsed_5m
    sec_elapsed_1m = int(ts % 60)

    round_5m_open_tw = datetime.fromtimestamp(
        epoch_5m * 300, tz=timezone.utc
    ).replace(tzinfo=None) + timedelta(hours=8)

    day_type = "假日" if now_tw.weekday() >= 5 else "平日"
    h = now_tw.hour
    is_golden_hour = (h >= 20 or h < 2)
    is_trap_hour = (12 <= h < 15)
    if is_golden_hour:
        slot_label = f"{day_type}-黃金時段(20-02)"
    elif is_trap_hour:
        slot_label = f"{day_type}-陷阱時段(12-15)"
    else:
        slot_label = f"{day_type}-一般時段"

    return now_tw, epoch_5m, sec_left, sec_elapsed_1m, round_5m_open_tw, is_trap_hour, is_golden_hour, slot_label


def get_active_manual_base(symbol, round_str):
    """取得目前 5 分局有效的手動覆蓋目標價；一旦換局或切換幣種即自動失效歸零"""
    ov = st.session_state.get("manual_base_override")
    if ov is not None and ov.get("symbol") == symbol and ov.get("round") == round_str:
        return float(ov["price"])
    return None


@st.cache_resource
def get_http_session():
    session = requests.Session()
    session.headers.update({"User-Agent": "BinancePredictV34/3.4.0"})
    return session


@st.cache_resource
def get_gsheet_worksheet():
    """連線 Google Sheets；若尚未填寫 Secrets 則安全降級回本機暫存"""
    if not GSPREAD_AVAILABLE:
        return None, "尚未安裝 gspread，請確認 requirements.txt 已更新"
    if "gcp_service_account" not in st.secrets or "gsheet_url" not in st.secrets:
        return None, "尚未設定 Streamlit Secrets (gcp_service_account / gsheet_url)"
    try:
        scopes = [
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ]
        creds_dict = dict(st.secrets["gcp_service_account"])
        creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
        client = gspread.authorize(creds)
        sh = client.open_by_url(st.secrets["gsheet_url"])
        ws = sh.sheet1

        first_row = ws.row_values(1)
        if not first_row:
            ws.append_row(SHEET_HEADERS, value_input_option="USER_ENTERED")
        return ws, "已連線 Google Sheets"
    except Exception as e:
        return None, f"Google Sheets 連線失敗: {e}"


def play_alert_sound(sound_type="trend"):
    """主戰場與背景雷達統一音效：順勢一律短嗶聲、逆勢反彈一律號角聲"""
    t = datetime.now(timezone.utc).timestamp()
    sound_urls = {
        "trend": f"https://actions.google.com/sounds/v1/alarms/beep_short.ogg?v={t}",
        "rebound": f"https://actions.google.com/sounds/v1/alarms/bugle_tune.ogg?v={t}",
    }
    url = sound_urls.get(sound_type, sound_urls["trend"])
    st.markdown(
        f'<audio autoplay style="display:none;"><source src="{url}" type="audio/ogg"></audio>',
        unsafe_allow_html=True,
    )


def decide_symbol_sound(ev, sound_on, sec_left):
    """
    判定單一幣種本次 3 秒週期是否具備響鈴資格與優先等級：
    - 優先級：3 = 逆勢反彈號角聲 > 2 = 尾盤黃金縮量短嗶聲 > 1 = 一般順勢短嗶聲
    - 最後 15 秒全面靜音；美盤逆勢／午間順勢靜音已於評分引擎同步降級 should_alert=False
    """
    if (not sound_on) or ev.get("is_locked") or sec_left <= 15 or (not ev.get("should_alert")):
        return None, 0

    mode = ev.get("signal_mode")
    if mode == "rebound":
        return "rebound", 3
    if ev.get("is_tail_gold"):
        return "trend", 2
    return "trend", 1


def can_fire_symbol_cooldown(symbol, sound_type, priority, direction, epoch_5m, now_ts, states_map, cooldown_sec=SOUND_COOLDOWN_SEC):
    """
    V3.4 幣種獨立 12 秒音效冷卻鎖（BTC 與 ETH 互不干擾）：
    - 換新 5 分局立即解鎖
    - 同幣種訊號升級（順勢 1 -> 尾盤黃金 2 -> 反彈號角 3）或方向翻轉立即破鎖通知
    - 同幣種同級同向需等待 12 秒冷卻結束才再次響鈴
    """
    if sound_type is None or priority <= 0:
        return False

    prev = states_map.get(symbol, {"epoch_5m": -1, "direction": None, "priority": 0, "ts": 0.0})
    is_new_round = (prev.get("epoch_5m") != epoch_5m)
    is_upgraded = (priority > prev.get("priority", 0))
    is_dir_flipped = (direction != prev.get("direction"))
    elapsed = now_ts - float(prev.get("ts", 0.0))

    return is_new_round or is_upgraded or is_dir_flipped or (elapsed >= cooldown_sec)


def resolve_dual_symbol_sound(
    main_sym, ev_main, radar_sym, ev_radar,
    sound_on, sec_left, epoch_5m, now_ts, states_map, cooldown_sec=SOUND_COOLDOWN_SEC
):
    """
    主畫面與背景雷達分幣種各自檢查冷卻鎖：
    - 若兩幣種同時欲響鈴，優先播放高優先級（反彈號角 > 尾盤黃金 > 一般順勢；同級優先主戰場），
      並僅更新「實際發聲幣種」之冷卻時間，確保另一幣種不會被無聲吃掉。
    """
    m_type, m_prio = decide_symbol_sound(ev_main, sound_on, sec_left)
    r_type, r_prio = decide_symbol_sound(ev_radar, sound_on, sec_left)

    m_ready = can_fire_symbol_cooldown(
        main_sym, m_type, m_prio, ev_main.get("direction"), epoch_5m, now_ts, states_map, cooldown_sec
    )
    r_ready = can_fire_symbol_cooldown(
        radar_sym, r_type, r_prio, ev_radar.get("direction"), epoch_5m, now_ts, states_map, cooldown_sec
    )

    candidates = []
    if m_ready:
        candidates.append((m_prio, 1, main_sym, m_type, ev_main.get("direction")))
    if r_ready:
        candidates.append((r_prio, 0, radar_sym, r_type, ev_radar.get("direction")))

    if not candidates:
        return None, states_map

    candidates.sort(reverse=True)
    win_prio, _, win_sym, win_type, win_dir = candidates[0]
    new_states = dict(states_map)
    new_states[win_sym] = {
        "epoch_5m": epoch_5m,
        "sound_type": win_type,
        "direction": win_dir,
        "priority": win_prio,
        "ts": now_ts,
    }
    return win_type, new_states


def compute_rolling_vol_and_taker(prev_bar, latest_bar, vol_ma, sec_elapsed_1m):
    """
    V3.4 消除每分鐘前 12 秒跨分盲區（特別保護倒數 02:00 與 01:00 開窗瞬間）：
    - sec_elapsed_1m >= 12：使用當根時間投影量能與當根主動買盤比
    - sec_elapsed_1m < 12 ：以秒數比例混合前一根與當根組成「滾動 60 秒量能」與「成交量加權主動買盤比」，
      並同步取當根保守 5x 放大上限 max(rolling_60s, cur_vol * 5.0)，既防 1 秒雜訊失真，
      又能在整分剛換 K 出現主力突發爆量砸盤時瞬間破鎖預警。
    """
    vol_ma_safe = float(vol_ma) if (vol_ma is not None and not np.isnan(vol_ma) and vol_ma > 0) else 1.0
    cur_vol = float(latest_bar["Volume"])
    cur_buy = float(latest_bar["Taker buy base asset"])
    prev_vol = float(prev_bar["Volume"])
    prev_buy = float(prev_bar["Taker buy base asset"])

    if sec_elapsed_1m >= 12:
        proj_vol = cur_vol * (60.0 / float(sec_elapsed_1m))
        vol_ratio = proj_vol / vol_ma_safe
        taker_buy_ratio = (cur_buy / cur_vol) if cur_vol > 0 else 0.5
    else:
        w_prev = max(0.0, (60.0 - float(sec_elapsed_1m)) / 60.0)
        rolling_60s_vol = prev_vol * w_prev + cur_vol
        conservative_cur_proj = cur_vol * (60.0 / 12.0)  # 等同保守上限 5x，突發爆量立即破鎖
        eff_vol = max(rolling_60s_vol, conservative_cur_proj)
        vol_ratio = eff_vol / vol_ma_safe

        blend_buy = prev_buy * w_prev + cur_buy
        taker_buy_ratio = (blend_buy / rolling_60s_vol) if rolling_60s_vol > 0 else 0.5

    return float(vol_ratio), float(np.clip(taker_buy_ratio, 0.0, 1.0))


def parse_quote_inputs(up_raw, dn_raw):
    """
    解析報價輸入，支援：
    1) 第一格「雙填」：以空白、全形空白、逗號或斜線分隔（例：'6.14 23.33' -> UP=6.14, DOWN=23.33；'- 23.33' -> 僅 DOWN）
    2) 傳統單邊或雙格分別輸入（第一格 UP、第二格 DOWN）
    """
    up_tokens = [t for t in re.split(r"[\s\u3000,/，]+", up_raw.strip()) if t]
    dn_tokens = [t for t in re.split(r"[\s\u3000,/，]+", dn_raw.strip()) if t]

    if not up_tokens and not dn_tokens:
        return None, None, "請至少輸入買漲或買跌其中一側的金額。"

    def _to_float_or_none(tok):
        if tok == "-":
            return None
        return float(tok)

    if len(up_tokens) == 2 and len(dn_tokens) == 0:
        try:
            u = _to_float_or_none(up_tokens[0])
            d = _to_float_or_none(up_tokens[1])
            if u is None and d is None:
                return None, None, "請輸入有效數字（例：6.14 23.33）。"
            return u, d, None
        except ValueError:
            return None, None, "雙邊快填格式錯誤：請輸入兩個純數字並以空白分隔（例：6.14 23.33 或 0 490）。"

    if len(up_tokens) == 0 and len(dn_tokens) == 2:
        try:
            u = _to_float_or_none(dn_tokens[0])
            d = _to_float_or_none(dn_tokens[1])
            if u is None and d is None:
                return None, None, "請輸入有效數字（例：6.14 23.33）。"
            return u, d, None
        except ValueError:
            return None, None, "雙邊快填格式錯誤：請輸入兩個純數字並以空白分隔（例：6.14 23.33）。"

    if len(up_tokens) > 1 or len(dn_tokens) > 1:
        return None, None, "格式衝突：雙邊快填請只在第一格輸入兩個數字（例：6.14 23.33），勿同時填寫第二格。"

    try:
        u = _to_float_or_none(up_tokens[0]) if up_tokens else None
        d = _to_float_or_none(dn_tokens[0]) if dn_tokens else None
        if u is None and d is None:
            return None, None, "請至少輸入一個有效數字。"
        return u, d, None
    except ValueError:
        return None, None, "請輸入純數字（例：6.70、0，或雙邊快填 6.14 23.33）。"


# --- 幣安公開 API（穩定現貨節點，避開雲端 fapi 451 封鎖） ---
def get_mid_price(symbol):
    """抓取最優買賣中間價 (Top-of-Book Mid-Price)"""
    url = "https://data-api.binance.vision/api/v3/ticker/bookTicker"
    try:
        res = get_http_session().get(url, params={"symbol": symbol}, timeout=3).json()
        return (float(res["bidPrice"]) + float(res["askPrice"])) / 2.0
    except Exception:
        return None


def _parse_klines_json(data):
    df = pd.DataFrame(data, columns=[
        "Open time", "Open", "High", "Low", "Close", "Volume",
        "Close time", "Quote asset volume", "Number of trades",
        "Taker buy base asset", "Taker buy quote asset", "Ignore"
    ])
    df["Open time"] = pd.to_datetime(df["Open time"], unit="ms") + pd.Timedelta(hours=8)
    for col in ["Open", "High", "Low", "Close", "Volume", "Taker buy base asset"]:
        df[col] = df[col].astype(float)
    return df


@st.cache_data(ttl=2)
def fetch_1m_klines_fast(symbol, epoch_5m, limit=120):
    """
    V3.4 升級：3 秒高頻訊號專用輕量 K 線（120 根 1 分 K，零額外延遲使 Wilder's RSI-14 收斂度達 99.98%，
    徹底消除與下方 1000 根圖表在 75/25 臨界點的 0.1~0.2 誤差）。
    """
    url = "https://data-api.binance.vision/api/v3/klines"
    params = {"symbol": symbol, "interval": "1m", "limit": limit}
    try:
        res = get_http_session().get(url, params=params, timeout=3)
        res.raise_for_status()
        return _parse_klines_json(res.json())
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=12)
def fetch_1m_klines_chart(symbol, epoch_5m, limit=1000):
    """
    15 秒圖表專用完整 K 線（1000 根 1 分 K，可合成 66 根 15m K 線，截取最後 40 根畫圖布林通道滿版不留白）。
    """
    url = "https://data-api.binance.vision/api/v3/klines"
    params = {"symbol": symbol, "interval": "1m", "limit": limit}
    try:
        res = get_http_session().get(url, params=params, timeout=4)
        res.raise_for_status()
        return _parse_klines_json(res.json())
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=300)
def fetch_1h_trend(symbol, epoch_5m):
    """每 5 分鐘更新一次 1H 大趨勢（供搶反彈防接刀與寫入 Google Sheets）"""
    url = "https://data-api.binance.vision/api/v3/klines"
    params = {"symbol": symbol, "interval": "1h", "limit": 80}
    try:
        res = get_http_session().get(url, params=params, timeout=3)
        res.raise_for_status()
        data = res.json()
        closes = pd.Series([float(row[4]) for row in data])
        ema20 = closes.ewm(span=20, adjust=False).mean().iloc[-1]
        ema50 = closes.ewm(span=50, adjust=False).mean().iloc[-1]
        last_close = closes.iloc[-1]
        if last_close > ema20 and ema20 > ema50:
            return "多頭"
        elif last_close < ema20 and ema20 < ema50:
            return "空頭"
        return "震盪"
    except Exception:
        return "震盪"


def inject_live_mid_into_1m(df_1m, mid_price):
    """
    將即時 mid_price 回填進最新一根 1 分 K 的 Close / High / Low，
    徹底消除即時價格與 RSI、布林通道、Parkinson-10 的新舊錯配。
    """
    if df_1m.empty or mid_price is None or mid_price <= 0:
        return df_1m
    df = df_1m.copy()
    idx = df.index[-1]
    df.at[idx, "Close"] = float(mid_price)
    if mid_price > df.at[idx, "High"]:
        df.at[idx, "High"] = float(mid_price)
    if mid_price < df.at[idx, "Low"]:
        df.at[idx, "Low"] = float(mid_price)
    return df


def resample_klines(df_1m, rule):
    if df_1m.empty:
        return pd.DataFrame()
    return (
        df_1m.set_index("Open time")
        .resample(rule, label="left", closed="left")
        .agg({
            "Open": "first",
            "High": "max",
            "Low": "min",
            "Close": "last",
            "Volume": "sum",
            "Taker buy base asset": "sum",
        })
        .dropna(subset=["Open"])
        .reset_index()
    )


def add_technical_indicators(df):
    if df.empty or len(df) < 21:
        return df
    df = df.copy()
    df["MA5"] = df["Close"].rolling(window=5).mean()
    df["MA20"] = df["Close"].rolling(window=20).mean()
    df["std"] = df["Close"].rolling(window=20).std()
    df["BB_Upper"] = df["MA20"] + (df["std"] * 2.0)
    df["BB_Lower"] = df["MA20"] - (df["std"] * 2.0)
    df["Vol_MA20"] = df["Volume"].rolling(window=20).mean()

    delta = df["Close"].diff()
    gain = delta.where(delta > 0, 0.0)
    loss = -delta.where(delta < 0, 0.0)
    avg_gain = gain.ewm(alpha=1 / 14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / 14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi_fallback = pd.Series(np.where(avg_gain > 0, 100.0, 50.0), index=df.index)
    df["RSI"] = (100.0 - (100.0 / (1.0 + rs))).fillna(rsi_fallback)

    high_low = df["High"] - df["Low"]
    high_close = (df["High"] - df["Close"].shift()).abs()
    low_close = (df["Low"] - df["Close"].shift()).abs()
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    df["ATR"] = tr.rolling(window=14).mean()

    # Parkinson-10 高低點波動率
    hl_ratio = (df["High"] / df["Low"]).clip(lower=1.0)
    hl_sq = (np.log(hl_ratio) ** 2) / (4.0 * math.log(2.0))
    df["Sig_Park10"] = np.sqrt(hl_sq.ewm(span=10, adjust=False).mean())
    return df


# --- 幣種專屬：幣安造市商報價預估與鎖單紅線引擎 ---
def estimate_binance_quote(symbol, price_diff, base_price, sig_park10_mm, sec_left, side):
    """
    依據 223 筆實測之幣種專屬參數（BTC: 1.9%水/1.03x/<=75s&|Z|>=2.15；ETH: 2.6%水/1.01x/<=145s&|Z|>=1.85），
    推算幣安此刻預估 5U 報價與鎖單紅線。
    """
    if base_price <= 0:
        return 9.80, False, 0.0
    cfg = COIN_MM_CFG.get(symbol, DEFAULT_MM_CFG)
    t_min = max(sec_left, 1) / 60.0
    sig_mm = max(sig_park10_mm * cfg["vol_mult"], 1e-5)
    z_up_mm = price_diff / (base_price * sig_mm * math.sqrt(t_min))
    p_up = 0.5 * (1.0 + math.erf(z_up_mm / math.sqrt(2.0)))

    if side == "NEUTRAL":
        return 9.80, False, z_up_mm

    p_side = p_up if side == "UP" else (1.0 - p_up)
    is_lead = (side == "UP" and price_diff > 0) or (side == "DOWN" and price_diff < 0)
    p_ask = p_side + cfg["spread"]

    is_lock_zone = is_lead and (
        p_ask >= 0.975 or (sec_left <= cfg["lock_sec"] and abs(z_up_mm) >= cfg["lock_z"])
    )
    p_ask_clamped = float(np.clip(p_ask, 0.01, 0.972))
    est_5u = min((5.0 * (1.0 - cfg["fee"])) / p_ask_clamped, 490.0)
    return round(est_5u, 2), is_lock_zone, z_up_mm


# --- V3.4 核心量化評分（精準強攻 + 軌道1補煞車 + 12~30U對齊 + 保護時段同步關燈） ---
def evaluate_v34_from_scalars(
    symbol, base_price, current_price, atr_1m, sig_prev, sig_live,
    vol_ratio, taker_buy_ratio, rsi_1m, bb_upper, bb_lower,
    trend_1h, sec_left, round_5m_open_str, is_trap_hour, is_golden_hour, slot_label,
    enable_rebound, rsi_long_th, rsi_short_th, only_low_vol_alert,
    enable_taker_guard=True, only_strong_taker=True,
    mute_trap_hours=True, mute_us_rebound=True, used_manual_base=False
):
    countdown = f"{sec_left // 60:02d}:{sec_left % 60:02d}"
    price_diff = current_price - base_price
    atr_safe = atr_1m if atr_1m > 0 else max(current_price * 0.0005, 0.01)
    moat_ratio = abs(price_diff) / atr_safe

    # 雙軌波動率分離：
    # - sig_prev_safe：對齊 223 筆實測造市商定價
    # - sig_m2：M2 防插針版 max(prev, live)，當根突發插針時瞬間保護勝率不虛高
    fallback_sig = max((atr_safe / max(current_price, 1.0)) * 0.7, 1e-5)
    sig_prev_safe = sig_prev if (sig_prev is not None and sig_prev > 0) else fallback_sig
    sig_live_safe = sig_live if (sig_live is not None and sig_live > 0) else sig_prev_safe
    sig_m2 = max(sig_prev_safe, sig_live_safe)

    t_min = max(sec_left, 1) / 60.0
    z_score = price_diff / (base_price * sig_m2 * math.sqrt(t_min)) if base_price > 0 else 0.0
    p_base_lead = 0.5 * (1.0 + math.erf(abs(z_score) / math.sqrt(2.0)))
    is_low_vol = vol_ratio < 0.5

    # 1H 防接刀濾網（軌道 1 原版搶反彈用）
    eff_rsi_long = rsi_long_th - 6 if trend_1h == "空頭" else rsi_long_th
    eff_rsi_short = rsi_short_th + 6 if trend_1h == "多頭" else rsi_short_th

    res = {
        "symbol": symbol, "p_est": 0.50, "p_base": p_base_lead, "direction": "NEUTRAL",
        "desc": "", "status_type": "info", "tactic_tag": "觀望",
        "moat_ratio": moat_ratio, "base_price": base_price, "mid_price": current_price,
        "price_diff": price_diff, "atr_1m": atr_safe, "sigma_1m": sig_m2, "z_score": z_score,
        "vol_ratio": vol_ratio, "is_low_vol": is_low_vol, "taker_buy_ratio": taker_buy_ratio,
        "aligned_taker": 0.50, "is_strong_flow": False, "is_exhausted_flow": False,
        "rsi_1m": rsi_1m, "breakeven_5u": 10.0, "target_5u": 10.5, "est_binance_5u": 9.80,
        "is_lock_zone": False, "signal_mode": "trend", "should_alert": False, "is_locked": False,
        "is_tail_gold": False, "is_muted_by_session": False, "used_manual_base": used_manual_base,
        "sec_left": sec_left, "countdown": countdown,
        "round_5m_open_str": round_5m_open_str, "trend_1h": trend_1h,
        "is_trap_hour": is_trap_hour, "is_golden_hour": is_golden_hour, "slot_label": slot_label,
    }

    # 1. 最後 15 秒全面靜音硬鎖
    if sec_left <= 15:
        lead_dir = "UP" if price_diff >= 0 else "DOWN"
        p_est = float(np.clip(p_base_lead, 0.05, 0.96))
        est_5u, lock_z, _ = estimate_binance_quote(symbol, price_diff, base_price, sig_prev_safe, sec_left, lead_dir)
        res.update({
            "p_est": p_est, "direction": lead_dir,
            "breakeven_5u": 5.0 / p_est, "target_5u": 5.25 / p_est,
            "est_binance_5u": est_5u, "is_lock_zone": lock_z,
            "desc": f"🔒 【尾盤靜音鎖 {countdown}】 剩餘不足 15 秒，主戰場與雷達全面停止提示",
            "status_type": "info", "tactic_tag": "尾盤靜音鎖",
            "signal_mode": "locked", "should_alert": False, "is_locked": True,
        })
        return res

    # 輔助函式：打包逆勢訊號（統一鎖定 12.0 ~ 30.0 U 黃金射程 ＋ 美盤靜音同步關燈降級）
    def _build_rebound_response(reb_dir, p_est_val, tag_name, trigger_desc, warn_1h):
        tgt = 5.25 / p_est_val
        est_5u, _, _ = estimate_binance_quote(symbol, price_diff, base_price, sig_prev_safe, sec_left, reb_dir)
        opp_taker = taker_buy_ratio if reb_dir == "DOWN" else (1.0 - taker_buy_ratio)
        is_exhausted = (opp_taker <= 0.55)
        exhaust_tag = f" ｜ 🟢力竭轉弱(趨勢主動{opp_taker*100:.0f}%)" if is_exhausted else ""

        # V3.4 實證對齊：精準鎖定 12.0 ~ 30.0 U（補回 12.0~14.38 U 金礦、徹底切掉 >30U 樂透區）
        in_quote_range = (REBOUND_QUOTE_MIN <= est_5u <= REBOUND_QUOTE_MAX)
        act_cn = "買漲 (UP)" if reb_dir == "UP" else "買跌 (DOWN)"
        is_us_muted = (is_golden_hour and mute_us_rebound)
        us_warn_unmuted = " ｜ ⚠️ 美盤易單邊（謹慎減倉或跳過）" if (is_golden_hour and not mute_us_rebound) else ""

        if in_quote_range:
            if is_us_muted:
                # V3.4 升級：美盤逆勢靜音同步關閉紅綠燈，降級為黃色觀察條，但保留原標籤供試算表追蹤
                status_t = "warning"
                should_al = False
                muted_flag = True
                final_tag = f"{tag_name}(美盤靜音)"
                desc_txt = (
                    f"🛡️ 【倒數 {countdown} {tag_name}・美盤靜音觀察】 {act_cn} ｜ {trigger_desc}"
                    f" ｜ 美盤 (20-02點) 實測易單邊軋空，已同步關閉紅綠燈與號角聲{exhaust_tag}{warn_1h}"
                )
            else:
                status_t = "success" if reb_dir == "UP" else "error"
                should_al = True
                muted_flag = False
                final_tag = tag_name
                desc_txt = (
                    f"⚡ 【倒數 {countdown} {tag_name}】 {act_cn} ｜ {trigger_desc}"
                    f" ｜ 🎯 黃金出手區：App {REBOUND_QUOTE_MIN:.0f}.00 ~ {REBOUND_QUOTE_MAX:.0f}.00 U"
                    f"（+5%建議≥{tgt:.2f}U，>30U跳過）{exhaust_tag}{warn_1h}{us_warn_unmuted}"
                )
        else:
            status_t = "warning"
            should_al = False
            muted_flag = False
            reason_q = (
                f"預估僅 ~{est_5u:.2f}U 偏低"
                if est_5u < REBOUND_QUOTE_MIN
                else f"預估達 ~{est_5u:.2f}U 已入樂透區"
            )
            final_tag = f"{tag_name}觀察"
            desc_txt = (
                f"👀 【倒數 {countdown} {tag_name}觀察(靜音)】 {act_cn} ｜ {trigger_desc}"
                f" ｜ {reason_q}（需 App 落於 {REBOUND_QUOTE_MIN:.0f}.00 ~ {REBOUND_QUOTE_MAX:.0f}.00 U）{exhaust_tag}{warn_1h}"
            )

        res.update({
            "p_est": p_est_val, "direction": reb_dir,
            "breakeven_5u": 5.0 / p_est_val, "target_5u": tgt, "est_binance_5u": est_5u,
            "is_exhausted_flow": is_exhausted, "is_muted_by_session": muted_flag,
            "desc": desc_txt, "status_type": status_t, "tactic_tag": final_tag,
            "signal_mode": "rebound", "should_alert": should_al,
        })
        return res

    # 2A. 戰術 B 軌道 1（V3.4 修復短路漏洞）：貫穿布林 + RSI 滑桿 + >=90s + <=1.8x ATR + vol < 3.0x 煞車 + 1H 防接刀
    if enable_rebound and sec_left >= 90 and moat_ratio <= 1.8 and (vol_ratio < 3.0):
        emp_wr = REBOUND_EMPIRICAL_WR.get(symbol, 0.385)
        if current_price <= bb_lower and rsi_1m <= eff_rsi_long:
            p_est = max(emp_wr - 0.03, 0.28) if trend_1h == "空頭" else emp_wr
            warn_1h = " ｜ 🐻 1H空頭警戒(已收緊門檻)" if trend_1h == "空頭" else ""
            return _build_rebound_response(
                "UP", p_est, "極端搶反彈",
                f"貫穿下軌 + RSI {rsi_1m:.1f} (門檻≤{eff_rsi_long} ｜ 量{vol_ratio:.1f}x)", warn_1h
            )

        if current_price >= bb_upper and rsi_1m >= eff_rsi_short:
            p_est = max(emp_wr - 0.03, 0.28) if trend_1h == "多頭" else emp_wr
            warn_1h = " ｜ 🐂 1H多頭警戒(已收緊門檻)" if trend_1h == "多頭" else ""
            return _build_rebound_response(
                "DOWN", p_est, "極端摸頭空",
                f"貫穿上軌 + RSI {rsi_1m:.1f} (門檻≥{eff_rsi_short} ｜ 量{vol_ratio:.1f}x)", warn_1h
            )

    # 2B. 戰術 B 軌道 2：RSI 過熱反打 + 寬鬆雙煞車 (moat <= 2.2 & vol < 3.0x)
    if enable_rebound and sec_left >= 120 and (0.2 <= moat_ratio <= 2.2) and (vol_ratio < 3.0):
        if price_diff > 0 and rsi_1m > 75.0:
            p_est = max(RSI_HOT_REVERSAL_WR - 0.03, 0.30) if trend_1h == "多頭" else RSI_HOT_REVERSAL_WR
            warn_1h = " ｜ 🐂 1H多頭警戒" if trend_1h == "多頭" else ""
            return _build_rebound_response(
                "DOWN", p_est, "RSI過熱反打",
                f"1分 RSI {rsi_1m:.1f} (>75) ｜ 煞車通過(護城河{moat_ratio:.2f}x/量{vol_ratio:.1f}x)", warn_1h
            )

        if price_diff < 0 and rsi_1m < 25.0:
            p_est = max(RSI_HOT_REVERSAL_WR - 0.03, 0.30) if trend_1h == "空頭" else RSI_HOT_REVERSAL_WR
            warn_1h = " ｜ 🐻 1H空頭警戒" if trend_1h == "空頭" else ""
            return _build_rebound_response(
                "UP", p_est, "RSI過熱反打",
                f"1分 RSI {rsi_1m:.1f} (<25) ｜ 煞車通過(護城河{moat_ratio:.2f}x/量{vol_ratio:.1f}x)", warn_1h
            )

    # 3. 死亡糾纏區（價差 < 0.2x ATR）
    if abs(price_diff) < (0.2 * atr_safe):
        res.update({
            "p_est": 0.50, "direction": "NEUTRAL",
            "breakeven_5u": 10.0, "target_5u": 10.5, "est_binance_5u": 9.80,
            "desc": f"⚖️ 【倒數 {countdown}】 死亡糾纏區 ｜ 貼近基準水面 ({moat_ratio:.2f}x ATR)，強制觀望",
            "status_type": "info", "tactic_tag": "死亡糾纏區",
            "signal_mode": "trend", "should_alert": False,
        })
        return res

    # 4. V3.4 順勢引擎：M2 防插針 + 滾動 60 秒量能 + <=120s 黃金窗 + >62% 強攻濾網 + 午間同步關燈
    direction = "UP" if price_diff >= 0 else "DOWN"
    aligned_taker = taker_buy_ratio if direction == "UP" else (1.0 - taker_buy_ratio)
    is_taker_divergent = (aligned_taker < 0.38)
    is_strong_flow = (aligned_taker > 0.62)

    delta_p = 0.0
    if vol_ratio < 0.5:
        delta_p += 0.020
        vol_tag = f"🌟 縮量安靜 ({vol_ratio:.2f}x)"
    elif vol_ratio < 1.5:
        vol_tag = f"📊 量能正常 ({vol_ratio:.2f}x)"
    else:
        delta_p -= 0.015
        vol_tag = f"⚠️ 爆量波動風險 ({vol_ratio:.2f}x)"

    is_rsi_hot = (direction == "UP" and rsi_1m > 75) or (direction == "DOWN" and rsi_1m < 25)
    is_rsi_cool = (direction == "UP" and rsi_1m < 40) or (direction == "DOWN" and rsi_1m > 60)
    is_bb_touch = (direction == "UP" and current_price >= bb_upper) or (direction == "DOWN" and current_price <= bb_lower)

    danger_reasons = []
    if is_rsi_hot:
        delta_p -= 0.050
        danger_reasons.append(f"RSI過熱({rsi_1m:.1f})")
    elif is_rsi_cool:
        delta_p += 0.015

    if is_bb_touch:
        delta_p -= 0.025
        danger_reasons.append("碰布林邊界")

    if vol_ratio >= 1.5:
        danger_reasons.append(f"爆量({vol_ratio:.1f}x)")

    delta_p = float(np.clip(delta_p, -0.075, 0.035))
    p_est = float(np.clip(p_base_lead + delta_p, 0.05, 0.96))
    breakeven_5u = 5.0 / p_est
    target_5u = 5.25 / p_est
    est_5u, is_lock_zone, _ = estimate_binance_quote(symbol, price_diff, base_price, sig_prev_safe, sec_left, direction)
    action_cn = "買漲 (UP)" if direction == "UP" else "買跌 (DOWN)"
    flow_badge = (
        f" ｜ ⚡強攻加持(順向主動{aligned_taker*100:.0f}%)" if is_strong_flow
        else f" ｜ 順向主動 {aligned_taker*100:.0f}%"
    )

    is_danger = len(danger_reasons) > 0
    in_time_window = (15 < sec_left <= 120)
    is_tail_gold = False
    is_muted_by_session = False

    if is_danger:
        status_type = "warning"
        tactic_tag = "地雷禁買"
        should_alert = False
        desc = f"🚫 【倒數 {countdown} 地雷禁買】 {action_cn} ｜ 觸發高風險因子：{' + '.join(danger_reasons)}，強制靜音觀望"
    elif is_lock_zone:
        status_type = "warning"
        tactic_tag = "即將鎖單紅線"
        should_alert = False
        desc = (
            f"🔒 【倒數 {countdown} 莊家鎖單紅線】 {action_cn} ｜ 預估幣安報價已壓至 {est_5u:.2f} U "
            f"(|Z|={abs(z_score):.2f})，極可能已鎖單或僅剩超低賠率，系統強制靜音"
        )
    elif not in_time_window:
        status_type = "info"
        tactic_tag = "早盤等待期"
        should_alert = False
        desc = f"⏳ 【倒數 {countdown} 早盤等待】 {action_cn} ｜ 尚餘超過 120 秒 (護城河 {moat_ratio:.2f}x ｜ {vol_tag})，靜待最後 2 分鐘狙擊窗"
    elif p_est > 0.88:
        status_type = "warning"
        tactic_tag = "低賠率黑洞(>88%)"
        should_alert = False
        desc = (
            f"⚠️ 【倒數 {countdown} 低賠率警戒區】 {action_cn} 勝率 {p_est*100:.1f}% (>88%) ｜ "
            f"預估報價僅 {est_5u:.2f} U 易倒吐，系統自動靜音 (除非 App 出現溢價 ≥ {target_5u:.2f} U)"
        )
    elif (0.72 <= p_est <= 0.88) and (moat_ratio >= 0.5):
        vol_pass = is_low_vol or (not only_low_vol_alert)
        if not vol_pass:
            status_type = "warning"
            tactic_tag = "正常量觀察"
            should_alert = False
            desc = f"👀 【倒數 {countdown} 正常量觀察】 {action_cn} ｜ 護城河 {moat_ratio:.2f}x ｜ {vol_tag} ｜ 等待縮量 <0.5x"
        elif enable_taker_guard and is_taker_divergent:
            status_type = "warning"
            tactic_tag = "主動背離觀望"
            should_alert = False
            desc = (
                f"⚠️ 【倒數 {countdown} 主動背離防呆(靜音)】 {action_cn} ｜ 雖入甜蜜帶但順向主動僅 "
                f"{aligned_taker*100:.0f}% (<38%)，疑似有人倒貨壓盤，強制靜音觀望"
            )
        elif only_strong_taker and (not is_strong_flow):
            # V3.4 升級：預設過濾 38%~62% 壓力倒虧白工區（側邊欄可隨時切換）
            status_type = "warning"
            tactic_tag = "非強攻觀望"
            should_alert = False
            desc = (
                f"👀 【倒數 {countdown} 非強攻觀望(靜音)】 {action_cn} ｜ 護城河 {moat_ratio:.2f}x ｜ {vol_tag}"
                f" ｜ 順向主動 {aligned_taker*100:.0f}% (未達 >62% 強攻門檻，避開實測白工區)"
            )
        else:
            if is_low_vol and sec_left <= 60:
                base_tag = "尾盤黃金縮量"
                base_prefix = "🌟🌟"
                tail_flag = True
            elif is_low_vol:
                base_tag = "縮量黃金狙擊"
                base_prefix = "🌟"
                tail_flag = False
            else:
                base_tag = "標準順勢狙擊"
                base_prefix = "🔥"
                tail_flag = False

            if is_trap_hour and mute_trap_hours:
                # V3.4 升級：午間陷阱順勢靜音同步關閉紅綠燈，降級為黃色觀察條
                status_type = "warning"
                tactic_tag = f"{base_tag}(午間靜音)"
                should_alert = False
                is_tail_gold = False
                is_muted_by_session = True
                desc = (
                    f"🛡️ 【倒數 {countdown} {base_tag}・午間靜音觀察】 {action_cn} ｜ 護城河 {moat_ratio:.2f}x"
                    f" ｜ {vol_tag}{flow_badge} ｜ 午間陷阱 (12-15點) 已同步關閉紅綠燈與音效"
                )
            else:
                status_type = "success" if direction == "UP" else "error"
                tactic_tag = base_tag
                should_alert = True
                is_tail_gold = tail_flag
                prio_note = "（最高優先級）" if tail_flag else ""
                desc = (
                    f"{base_prefix} 【倒數 {countdown} {base_tag}{prio_note}】 {action_cn} ｜ 護城河 {moat_ratio:.2f}x"
                    f" ｜ {vol_tag}{flow_badge} ｜ 預估 App 報價約 {est_5u:.2f} U"
                )
    else:
        status_type = "info"
        tactic_tag = "震盪觀望"
        should_alert = False
        desc = f"⏳ 【倒數 {countdown}】 震盪觀望 ｜ 護城河 {moat_ratio:.2f}x ｜ {vol_tag}"

    res.update({
        "p_est": p_est, "direction": direction,
        "breakeven_5u": breakeven_5u, "target_5u": target_5u,
        "est_binance_5u": est_5u, "is_lock_zone": is_lock_zone,
        "aligned_taker": aligned_taker, "is_strong_flow": is_strong_flow,
        "is_tail_gold": is_tail_gold, "is_muted_by_session": is_muted_by_session,
        "desc": desc, "status_type": status_type, "tactic_tag": tactic_tag,
        "signal_mode": "trend", "should_alert": should_alert,
    })
    return res


def evaluate_market_v34(
    symbol, df_1m_raw, mid_price, trend_1h,
    enable_rebound, rsi_long_th, rsi_short_th, only_low_vol_alert,
    enable_taker_guard=True, only_strong_taker=True,
    mute_trap_hours=True, mute_us_rebound=True, manual_base_price=None
):
    """
    先將即時 mid_price 回填進最新一根 1 分 K，再完整計算動態 RSI、布林通道、M2 波動率
    與無前 12 秒盲區之滾動 60 秒量能／主動買盤比。
    """
    now_tw, _, sec_left, sec_elapsed_1m, round_5m_open_tw, is_trap_hour, is_golden_hour, slot_label = get_taiwan_time_info()
    round_str = round_5m_open_tw.strftime("%Y-%m-%d %H:%M")

    if df_1m_raw.empty or len(df_1m_raw) < 25:
        ev = evaluate_v34_from_scalars(
            symbol, 0.0, 0.0, 1.0, 0.0005, 0.0005, 1.0, 0.5, 50.0, 0.0, 0.0,
            trend_1h, sec_left, round_str, is_trap_hour, is_golden_hour, slot_label,
            enable_rebound, rsi_long_th, rsi_short_th, only_low_vol_alert,
            enable_taker_guard, only_strong_taker, mute_trap_hours, mute_us_rebound, False
        )
        ev["desc"] = "資料載入中..."
        ev["tactic_tag"] = "載入中"
        return ev, None

    # 1. 回填即時 mid_price 再計算動態指標
    df_1m_sync = add_technical_indicators(inject_live_mid_into_1m(df_1m_raw, mid_price))
    df_5m = resample_klines(df_1m_sync, "5min")

    latest_1m = df_1m_sync.iloc[-1]
    prev_1m = df_1m_sync.iloc[-2]

    match_5m = df_5m[df_5m["Open time"] == pd.Timestamp(round_5m_open_tw)]
    spot_base = float(match_5m["Open"].iloc[0]) if not match_5m.empty else float(df_5m.iloc[-1]["Open"])
    used_manual = (manual_base_price is not None and manual_base_price > 0)
    base_price = float(manual_base_price) if used_manual else spot_base
    current_price = float(mid_price) if mid_price is not None else float(latest_1m["Close"])

    atr_val = prev_1m["ATR"] if not np.isnan(prev_1m["ATR"]) and prev_1m["ATR"] > 0 else latest_1m["ATR"]
    atr_1m = float(atr_val) if not np.isnan(atr_val) and atr_val > 0 else max(current_price * 0.0005, 0.01)

    sig_prev_raw = prev_1m["Sig_Park10"]
    sig_live_raw = latest_1m["Sig_Park10"]
    fallback_sig = (atr_1m / max(current_price, 1.0)) * 0.7
    sig_prev = float(sig_prev_raw) if (not np.isnan(sig_prev_raw) and sig_prev_raw > 0) else fallback_sig
    sig_live = float(sig_live_raw) if (not np.isnan(sig_live_raw) and sig_live_raw > 0) else sig_prev

    # V3.4 滾動 60 秒量能與成交量加權主動買盤比（徹底消除前 12 秒跨分盲區）
    vol_ratio, taker_buy_ratio = compute_rolling_vol_and_taker(
        prev_1m, latest_1m, prev_1m["Vol_MA20"], sec_elapsed_1m
    )

    rsi_1m = float(latest_1m["RSI"]) if not np.isnan(latest_1m["RSI"]) else 50.0
    bb_upper = float(latest_1m["BB_Upper"])
    bb_lower = float(latest_1m["BB_Lower"])

    ev = evaluate_v34_from_scalars(
        symbol, base_price, current_price, atr_1m, sig_prev, sig_live,
        vol_ratio, taker_buy_ratio, rsi_1m, bb_upper, bb_lower,
        trend_1h, sec_left, round_str, is_trap_hour, is_golden_hour, slot_label,
        enable_rebound, rsi_long_th, rsi_short_th, only_low_vol_alert,
        enable_taker_guard, only_strong_taker, mute_trap_hours, mute_us_rebound, used_manual
    )

    ctx = {
        "symbol": symbol,
        "round_5m_open_str": round_str,
        "trend_1h": trend_1h,
        "enable_rebound": enable_rebound,
        "rsi_long_th": rsi_long_th,
        "rsi_short_th": rsi_short_th,
        "only_low_vol_alert": only_low_vol_alert,
        "enable_taker_guard": enable_taker_guard,
        "only_strong_taker": only_strong_taker,
        "mute_trap_hours": mute_trap_hours,
        "mute_us_rebound": mute_us_rebound,
    }
    return ev, ctx


def capture_live_snapshot(sym_now):
    """
    凍結／送出當下以最新 120 根 1 分 K 回填即時 mid_price 完整重算 RSI、布林、M2 波動率
    與滾動量能／主動買盤比，確保寫入 Google Sheets 零誤差。
    """
    now_tw, live_epoch_5m, live_sec_left, _, round_open_tw, _, _, live_slot = get_taiwan_time_info()
    live_round_str = round_open_tw.strftime("%Y-%m-%d %H:%M")
    live_mid = get_mid_price(sym_now)
    ctx = st.session_state.latest_context or {}
    manual_base = get_active_manual_base(sym_now, live_round_str)

    d1_live_raw = fetch_1m_klines_fast(sym_now, live_epoch_5m, limit=120)
    if d1_live_raw.empty:
        d1_live_raw = st.session_state.latest_df1m_cache.get(sym_now, pd.DataFrame())
    t1h_live = fetch_1h_trend(sym_now, live_epoch_5m)

    live_ev, new_ctx = evaluate_market_v34(
        sym_now, d1_live_raw, live_mid, t1h_live,
        ctx.get("enable_rebound", True),
        ctx.get("rsi_long_th", 30),
        ctx.get("rsi_short_th", 70),
        ctx.get("only_low_vol_alert", True),
        ctx.get("enable_taker_guard", True),
        ctx.get("only_strong_taker", True),
        ctx.get("mute_trap_hours", True),
        ctx.get("mute_us_rebound", True),
        manual_base_price=manual_base,
    )
    if new_ctx is not None:
        st.session_state.latest_context = new_ctx

    return {
        "now_tw": now_tw,
        "live_round_str": live_round_str,
        "live_sec_left": live_sec_left,
        "live_slot": live_slot,
        "sym_now": sym_now,
        "live_ev": live_ev,
    }


def plot_advanced_candlestick(df, title, baseline_price=None):
    """完整計算指標後，僅截取最新 40 根畫圖，布林通道滿版無留白"""
    df_plot = df.tail(40).copy()
    if df_plot.empty:
        return go.Figure()

    latest_rsi = df_plot["RSI"].iloc[-1]
    rsi_str = f"{latest_rsi:.1f}" if not np.isnan(latest_rsi) else "--"
    fig = go.Figure()

    fig.add_trace(go.Candlestick(
        x=df_plot["Open time"], open=df_plot["Open"], high=df_plot["High"],
        low=df_plot["Low"], close=df_plot["Close"],
        name="K線", increasing_line_color="#26A69A", decreasing_line_color="#EF5350"
    ))
    fig.add_trace(go.Scatter(x=df_plot["Open time"], y=df_plot["MA5"], line=dict(color="#FBC02D", width=1.5), name="5MA"))
    fig.add_trace(go.Scatter(x=df_plot["Open time"], y=df_plot["MA20"], line=dict(color="#AB47BC", width=1.5), name="20MA"))
    fig.add_trace(go.Scatter(x=df_plot["Open time"], y=df_plot["BB_Upper"], line=dict(color="rgba(33, 150, 243, 0.65)", width=1.5, dash="dot"), name="布林上軌"))
    fig.add_trace(go.Scatter(x=df_plot["Open time"], y=df_plot["BB_Lower"], line=dict(color="rgba(33, 150, 243, 0.65)", width=1.5, dash="dot"), name="布林下軌"))

    if baseline_price is not None and baseline_price > 0:
        fig.add_hline(
            y=baseline_price, line_dash="dash", line_color="#FFFFFF", line_width=2, opacity=0.9,
            annotation_text="🎯 基準水面", annotation_position="bottom right",
            annotation_font_color="white", annotation_font_size=12
        )

    fig.update_layout(
        title=dict(text=f"{title} | RSI: {rsi_str}", font=dict(size=15)),
        xaxis_rangeslider_visible=False,
        margin=dict(l=10, r=10, t=38, b=55),
        height=400, template="plotly_dark", uirevision="constant",
        legend=dict(orientation="h", yanchor="top", y=-0.22, xanchor="center", x=0.5)
    )
    fig.update_xaxes(tickangle=-45, nticks=8, tickformat="%H:%M")
    return fig


# --- 側邊欄：Google Sheets 5U 賠率收集器 (凍結按鈕 ＋ 雙填對齊 ＋ 防呆) + V3.4 參數 ---
with st.sidebar:
    st.header("📝 5U 真實賠率收集器")
    ws, gs_msg = get_gsheet_worksheet()
    if ws is not None:
        st.caption(f"🟢 {gs_msg}")
    else:
        st.caption(f"🟡 {gs_msg}（先暫存本頁，可下載 CSV）")

    # 📸 鎖定當下瞬間 / 解除按鈕列
    f_col1, f_col2 = st.columns([1.85, 1.0])
    with f_col1:
        st.markdown('<div class="freeze-btn-wrap">', unsafe_allow_html=True)
        freeze_clicked = st.button(
            "📸 鎖定當下瞬間",
            key="btn_freeze_moment",
            type="primary" if st.session_state.frozen_snapshot is None else "secondary",
            use_container_width=True,
        )
        st.markdown("</div>", unsafe_allow_html=True)
    with f_col2:
        st.markdown('<div class="freeze-btn-wrap">', unsafe_allow_html=True)
        unfreeze_clicked = st.button(
            "🔓 解除",
            key="btn_unfreeze_moment",
            disabled=(st.session_state.frozen_snapshot is None),
            use_container_width=True,
        )
        st.markdown("</div>", unsafe_allow_html=True)

    if freeze_clicked:
        st.session_state.frozen_snapshot = capture_live_snapshot(st.session_state.selected_symbol)
        st.session_state.last_submit_feedback = None
        st.rerun()

    if unfreeze_clicked:
        st.session_state.frozen_snapshot = None
        st.session_state.last_submit_feedback = None
        st.rerun()

    # 凍結資訊卡片
    frozen = st.session_state.frozen_snapshot
    if frozen is not None:
        _, _, _, _, cur_round_tw, _, _, _ = get_taiwan_time_info()
        cur_round_str = cur_round_tw.strftime("%Y-%m-%d %H:%M")
        fev = frozen["live_ev"]
        f_sym = frozen["sym_now"].replace("USDT", "")
        f_hms = frozen["now_tw"].strftime("%H:%M:%S")
        is_stale_round = (frozen["live_round_str"] != cur_round_str)

        stale_warn = (
            f"\n\n⚠️ **注意：此凍結為上一局 ({frozen['live_round_str']})**，若要記本局請重新點擊鎖定或解除！"
            if is_stale_round else ""
        )
        st.info(
            f"📌 **已鎖定瞬間（寫入後自動解除）**\n\n"
            f"**{f_sym}** ｜ `{f_hms}` (剩 **{frozen['live_sec_left']}s**)\n\n"
            f"Mid: `{fev['mid_price']:,.2f}` ｜ RSI: `{fev['rsi_1m']:.1f}` ｜ 勝率: **{fev['p_est']*100:.1f}% ({fev['direction']})**"
            f"{stale_warn}"
        )

    # 單格雙邊快填 ＋ 雙格兼容表單（精簡單行標題 + 底部對齊）
    with st.form("ev_collector_form", clear_on_submit=True):
        st.markdown("💡 **快填技巧**：第一格直接打 **`UP DOWN`**（空白分隔，如 `6.14 23.33`）按 **Enter** 一次存雙邊；單邊可分格填，鎖單填 `0`。")
        c_up, c_dn = st.columns(2, vertical_alignment="bottom")
        with c_up:
            up_input = st.text_input("🟢 雙填", placeholder="6.14 23.33")
        with c_dn:
            dn_input = st.text_input("🔴 DOWN", placeholder="選填或 0")
        bypass_guard = st.checkbox("略過欄位防呆（極端行情強制寫入）", value=False)
        submit_lbl = "💾 寫入【凍結瞬間】紀錄 (Enter)" if frozen is not None else "💾 立即寫入紀錄 (Enter)"
        submitted = st.form_submit_button(submit_lbl, use_container_width=True)

    if submitted:
        up_val, dn_val, parse_err = parse_quote_inputs(up_input, dn_input)
        if parse_err is not None:
            st.session_state.last_submit_feedback = ("error", f"⚠️ {parse_err}")
        else:
            range_err_msg = None
            if up_val is not None and (up_val < 0 or up_val > 500):
                range_err_msg = f"🚫 買漲(UP) 金額 `{up_val}` 超出合理範圍 (0 ~ 500 U)，已攔截！"
            elif dn_val is not None and (dn_val < 0 or dn_val > 500):
                range_err_msg = f"🚫 買跌(DOWN) 金額 `{dn_val}` 超出合理範圍 (0 ~ 500 U)，已攔截！"

            if range_err_msg is not None:
                st.session_state.last_submit_feedback = ("error", range_err_msg)
            else:
                used_freeze = (st.session_state.frozen_snapshot is not None)
                snap_pkg = (
                    st.session_state.frozen_snapshot
                    if used_freeze
                    else capture_live_snapshot(st.session_state.selected_symbol)
                )

                now_tw = snap_pkg["now_tw"]
                live_round_str = snap_pkg["live_round_str"]
                live_sec_left = snap_pkg["live_sec_left"]
                live_slot = snap_pkg["live_slot"]
                sym_now = snap_pkg["sym_now"]
                live_ev = snap_pkg["live_ev"]

                # 防呆 2：偵測疑似「買漲 / 買跌欄位填反」
                swap_warning = None
                if not bypass_guard:
                    diff_now = live_ev["price_diff"]
                    z_now = live_ev["z_score"]
                    if up_val is not None and up_val > 0:
                        if diff_now > 0 and z_now >= 0.35 and up_val > 12.0:
                            swap_warning = f"鎖定/當下為 UP 領先 (Z=+{z_now:.2f})，UP 報價不應高達 {up_val:.2f} U"
                        elif diff_now < 0 and z_now <= -0.60 and up_val < 6.5:
                            swap_warning = f"鎖定/當下為 DOWN 領先 (Z={z_now:.2f})，落後側 UP 報價不應低至 {up_val:.2f} U"
                    if dn_val is not None and dn_val > 0 and swap_warning is None:
                        if diff_now < 0 and z_now <= -0.35 and dn_val > 12.0:
                            swap_warning = f"鎖定/當下為 DOWN 領先 (Z={z_now:.2f})，DOWN 報價不應高達 {dn_val:.2f} U"
                        elif diff_now > 0 and z_now >= 0.60 and dn_val < 6.5:
                            swap_warning = f"鎖定/當下為 UP 領先 (Z=+{z_now:.2f})，落後側 DOWN 報價不應低至 {dn_val:.2f} U"

                if swap_warning is not None:
                    st.session_state.last_submit_feedback = (
                        "error",
                        f"⚠️ **疑似買漲/買跌欄位填反，已自動攔截（凍結狀態已保留）！**\n\n"
                        f"{swap_warning}。請確認順序為「左 UP 右 DOWN」後重填，或勾選略過防呆送出。"
                    )
                else:
                    notes = ["V3.4"]
                    if used_freeze:
                        notes.append("凍結快照")
                    if live_ev.get("used_manual_base"):
                        notes.append("手動目標價")
                    if up_val == 0:
                        notes.append("UP鎖單")
                    if dn_val == 0:
                        notes.append("DOWN鎖單")
                    if bypass_guard:
                        notes.append("強制寫入")

                    vig_pct = ""
                    if up_val and dn_val and up_val > 0 and dn_val > 0:
                        vig_pct = round(((5.0 / up_val) + (5.0 / dn_val) - 1.0) * 100.0, 2)

                    time_label = f"{now_tw.strftime('%Y-%m-%d')} ({WEEKDAY_MAP[now_tw.weekday()]}) {now_tw.strftime('%H:%M:%S')}"
                    row_data = [
                        time_label,
                        live_round_str,
                        sym_now,
                        live_sec_left,
                        live_slot,
                        round(live_ev["base_price"], 4),
                        round(live_ev["mid_price"], 4),
                        round(live_ev["price_diff"], 4),
                        round(live_ev["atr_1m"], 4),
                        round(live_ev["moat_ratio"], 2),
                        round(live_ev["sigma_1m"], 6),
                        round(live_ev["z_score"], 2),
                        round(live_ev["p_est"] * 100.0, 2),
                        round(live_ev["target_5u"], 2),
                        live_ev["direction"],
                        live_ev["tactic_tag"],
                        round(live_ev["vol_ratio"], 2),
                        "是" if live_ev["is_low_vol"] else "否",
                        round(live_ev["taker_buy_ratio"] * 100.0, 1),
                        round(live_ev["rsi_1m"], 1),
                        live_ev["trend_1h"],
                        up_val if up_val is not None else "",
                        dn_val if dn_val is not None else "",
                        vig_pct,
                        " / ".join(notes),
                    ]

                    st.session_state.local_records.append(dict(zip(SHEET_HEADERS, row_data)))

                    val_parts = []
                    if up_val is not None:
                        val_parts.append(f"UP:{up_val:g}")
                    if dn_val is not None:
                        val_parts.append(f"DOWN:{dn_val:g}")
                    vig_str = f" ｜ 抽水 {vig_pct:.2f}%" if vig_pct != "" else ""
                    mode_prefix = "【凍結快照】" if used_freeze else ""

                    if ws is not None:
                        try:
                            ws.append_row(row_data, value_input_option="USER_ENTERED")
                            st.session_state.last_submit_feedback = (
                                "success",
                                f"✅ 已寫入{mode_prefix} Google Sheets！"
                                f"({sym_now.replace('USDT', '')} 剩 {live_sec_left}s ｜ {' / '.join(val_parts)}{vig_str})"
                            )
                        except Exception as e:
                            st.session_state.last_submit_feedback = (
                                "error",
                                f"寫入 Google Sheets 失敗，已改存本頁暫存：{e}"
                            )
                    else:
                        st.session_state.last_submit_feedback = (
                            "success",
                            f"✅ 已暫存{mode_prefix} ({len(st.session_state.local_records)} 筆 ｜ {' / '.join(val_parts)}{vig_str})"
                        )

                    st.session_state.frozen_snapshot = None
                    st.rerun()

    if st.session_state.last_submit_feedback is not None:
        fb_level, fb_msg = st.session_state.last_submit_feedback
        if fb_level == "success":
            st.success(fb_msg)
        elif fb_level == "warning":
            st.warning(fb_msg)
        else:
            st.error(fb_msg)

    if st.session_state.local_records:
        df_backup = pd.DataFrame(st.session_state.local_records)
        st.download_button(
            label=f"⬇️ 下載本次暫存紀錄 ({len(df_backup)} 筆 CSV)",
            data=df_backup.to_csv(index=False).encode("utf-8-sig"),
            file_name="binance_5m_v34_backup.csv",
            mime="text/csv",
            use_container_width=True,
        )

    st.divider()
    st.header("⚙️ V3.4 狙擊參數")
    enable_sound = st.checkbox("🔊 啟用統一提示音效（分幣12秒冷卻）", value=True)
    only_low_vol_alert = st.checkbox("🌟 順勢僅「縮量安靜 (<0.5x)」響鈴", value=True)
    only_strong_taker = st.checkbox("⚡ 順勢僅提示強攻單 (順向>62%)", value=True)
    enable_taker_guard = st.checkbox("🛡️ 順勢過濾主動背離 (順向<38%靜音)", value=True)
    mute_trap_hours = st.checkbox("🛡️ 午間陷阱 (12-15點) 順勢關燈靜音", value=True)
    mute_us_rebound = st.checkbox("🛡️ 美盤時段 (20-02點) 逆勢關燈靜音", value=True)
    rsi_long_th = st.slider("⚡ 搶反彈 (買漲) RSI 基準門檻", min_value=15, max_value=45, value=30, step=1)
    rsi_short_th = st.slider("⚡ 摸頭空 (買跌) RSI 基準門檻", min_value=55, max_value=85, value=70, step=1)
    st.info(
        "🎯 **V3.4 精準強攻版鐵律（純市價單）：**\n\n"
        "• **順勢王牌**：最後 `120s~16s` 縮量甜蜜帶 ＋ `M2` 防插針 ＋ **預設僅打 `>62%` 強攻單**（切掉壓力倒虧白工區）。\n"
        "• **逆勢雙軌**：軌道 1 與軌道 2 皆強制 `量<3.0x` 煞車，統一精準鎖定 **`12.0 ~ 30.0 U`** 黃金射程。\n"
        "• **無盲區保護**：滾動 60 秒量能消除整分前 12 秒盲區；分幣獨立冷卻鎖；保護時段同步關閉紅綠燈與音效。"
    )


# --- 主介面頂部：純點擊雙核心按鈕 + 即時報價 + 本局目標價校正 + 雙軌反打開關 ---
st.title("🎯 Binance Predict 5分鐘實證狙擊系統 V3.4")


def select_symbol(sym):
    st.session_state.selected_symbol = sym
    st.session_state.frozen_snapshot = None
    st.session_state.last_submit_feedback = None
    st.session_state.last_sound_states = {}


col_btns, col_price, col_manual, col_toggle = st.columns([1.4, 1.55, 1.45, 1.45])

with col_btns:
    st.markdown("<div style='font-size:14px; color:#AAAAAA; margin-bottom:4px;'>主戰場雙核心（純點擊切換）</div>", unsafe_allow_html=True)
    b1, b2 = st.columns(2)
    for col_b, sym in zip([b1, b2], AVAILABLE_SYMBOLS):
        with col_b:
            st.markdown('<div class="symbol-btn-wrap">', unsafe_allow_html=True)
            is_active = st.session_state.selected_symbol == sym
            st.button(
                sym.replace("USDT", ""),
                key=f"sym_btn_{sym}",
                type="primary" if is_active else "secondary",
                use_container_width=True,
                on_click=select_symbol,
                args=(sym,),
            )
            st.markdown("</div>", unsafe_allow_html=True)

with col_manual:
    _, _, _, _, cur_round_open_tw, _, _, _ = get_taiwan_time_info()
    cur_round_key_str = cur_round_open_tw.strftime("%Y-%m-%d %H:%M")
    active_ov = get_active_manual_base(st.session_state.selected_symbol, cur_round_key_str)
    with st.form("manual_base_form", clear_on_submit=True):
        m_c1, m_c2 = st.columns([1.8, 1.0], vertical_alignment="bottom")
        with m_c1:
            manual_base_str = st.text_input(
                "🎯 本局目標價微調(換局歸零)",
                placeholder=f"已鎖:{active_ov:,.2f}" if active_ov else "選填App目標價",
            )
        with m_c2:
            apply_manual = st.form_submit_button("套用", use_container_width=True)

    if apply_manual:
        txt_m = manual_base_str.strip().replace(",", "").replace("$", "")
        if not txt_m or txt_m == "0":
            st.session_state.manual_base_override = None
            st.rerun()
        else:
            try:
                val_m = float(txt_m)
                if val_m > 0:
                    _, _, _, _, r_tw_now, _, _, _ = get_taiwan_time_info()
                    st.session_state.manual_base_override = {
                        "symbol": st.session_state.selected_symbol,
                        "round": r_tw_now.strftime("%Y-%m-%d %H:%M"),
                        "price": val_m,
                    }
                    st.rerun()
            except ValueError:
                st.warning("請輸入純數字目標價（輸入 0 可清除）")

with col_toggle:
    st.write("")
    enable_rebound = st.checkbox("☑️ 啟用【雙軌反打】", value=True)


@st.fragment(run_every=1)
def show_realtime_price(selected_symbol):
    _, _, sec_left, _, _, _, _, _ = get_taiwan_time_info()
    countdown = f"{sec_left // 60:02d}:{sec_left % 60:02d}"
    mid_price = get_mid_price(selected_symbol)
    if mid_price is not None:
        st.metric(
            label=f"💰 {selected_symbol} 中間價 (Mid) ｜ ⏳ 倒數: {countdown}",
            value=f"{mid_price:,.2f}",
        )
    else:
        st.metric(label=f"💰 {selected_symbol} 連線中...", value="--")


with col_price:
    show_realtime_price(st.session_state.selected_symbol)


# --- 獨立高速區塊 1：核心訊號、背景雷達與分幣統一音效 (每 3 秒輕量掃描) ---
@st.fragment(run_every=3)
def show_fast_signal_panel(
    selected_symbol, enable_rebound_flag, r_long, r_short,
    sound_on, only_low_vol, only_strong_tk, taker_guard_on, mute_trap, mute_us_reb
):
    _, epoch_5m, sec_left, _, round_5m_open_tw, is_trap_hour, is_golden_hour, slot_label = get_taiwan_time_info()
    round_str = round_5m_open_tw.strftime("%Y-%m-%d %H:%M")
    other_symbol = [s for s in AVAILABLE_SYMBOLS if s != selected_symbol][0]
    manual_base_main = get_active_manual_base(selected_symbol, round_str)
    manual_base_other = get_active_manual_base(other_symbol, round_str)

    def fetch_fast_bundle(sym_target):
        d1_raw = fetch_1m_klines_fast(sym_target, epoch_5m, limit=120)
        mid_p = get_mid_price(sym_target)
        t1h = fetch_1h_trend(sym_target, epoch_5m)
        return d1_raw, mid_p, t1h

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        f_main = executor.submit(fetch_fast_bundle, selected_symbol)
        f_radar = executor.submit(fetch_fast_bundle, other_symbol)
        d1_main_raw, mid_main, t1h_main = f_main.result()
        d1_rad_raw, mid_rad, t1h_rad = f_radar.result()

    if not d1_main_raw.empty:
        st.session_state.latest_df1m_cache[selected_symbol] = d1_main_raw
    if not d1_rad_raw.empty:
        st.session_state.latest_df1m_cache[other_symbol] = d1_rad_raw

    ev, ctx = evaluate_market_v34(
        selected_symbol, d1_main_raw, mid_main, t1h_main,
        enable_rebound_flag, r_long, r_short, only_low_vol,
        taker_guard_on, only_strong_tk, mute_trap, mute_us_reb,
        manual_base_price=manual_base_main
    )
    if ctx is not None:
        st.session_state.latest_context = ctx

    ev_r, _ = evaluate_market_v34(
        other_symbol, d1_rad_raw, mid_rad, t1h_rad,
        enable_rebound_flag, r_long, r_short, only_low_vol,
        taker_guard_on, only_strong_tk, mute_trap, mute_us_reb,
        manual_base_price=manual_base_other
    )

    # 組裝背景雷達文字（保護時段靜音同步降級為柔和觀察態，不跳紅綠行動字）
    short_other = other_symbol.replace("USDT", "")
    if ev_r["is_locked"]:
        radar_text = f"[{short_other}] 🔒 尾盤靜音"
    elif ev_r["is_lock_zone"] and ev_r["signal_mode"] == "trend":
        radar_text = f"[{short_other}] 🔒 鎖單紅線"
    elif ev_r.get("is_muted_by_session"):
        radar_text = f"[{short_other}] 🛡️ 時段靜音觀察 ({ev_r['tactic_tag']})"
    elif ev_r["should_alert"]:
        if ev_r["signal_mode"] == "rebound":
            if ev_r["tactic_tag"] == "RSI過熱反打":
                act = "⚡RSI反打UP" if ev_r["direction"] == "UP" else "⚡RSI反打DOWN"
            else:
                act = "💥反彈UP" if ev_r["direction"] == "UP" else "💥摸空DOWN"
            exh_tag = " 🟢力竭" if ev_r["is_exhausted_flow"] else ""
            us_flag = " ⚠️美盤" if is_golden_hour else ""
            radar_text = (
                f"**[{short_other}] {act} {ev_r['p_est']*100:.0f}% "
                f"(5U:{REBOUND_QUOTE_MIN:.0f}~{REBOUND_QUOTE_MAX:.0f}){exh_tag}{us_flag}**"
            )
        else:
            act = "🟢漲" if ev_r["direction"] == "UP" else "🔴跌"
            tag = "🌟🌟尾盤" if ev_r["is_tail_gold"] else ("🌟縮量" if ev_r["is_low_vol"] else "🔥順勢")
            pwr = " ⚡強攻" if ev_r["is_strong_flow"] else ""
            radar_text = f"**[{short_other}] {tag}{act}{pwr} {ev_r['p_est']*100:.0f}% (5U≥{ev_r['target_5u']:.2f})**"
    elif ev_r["tactic_tag"] == "主動背離觀望":
        radar_text = f"[{short_other}] ⚠️主動背離({ev_r['aligned_taker']*100:.0f}%)"
    elif ev_r["tactic_tag"] == "非強攻觀望":
        radar_text = f"[{short_other}] 🟡非強攻({ev_r['aligned_taker']*100:.0f}%)"
    elif ev_r["p_est"] > 0.88:
        radar_text = f"[{short_other}] ⚠️低賠率(>88%)"
    elif ev_r["p_est"] >= 0.72:
        radar_text = f"[{short_other}] 🟡觀察 ({ev_r['p_est']*100:.0f}%)"
    else:
        radar_text = f"[{short_other}] ⚪觀望"

    if is_trap_hour:
        st.warning("⚠️ **目前為午間陷阱時段 (12:00 ~ 15:00)**：實測順勢交易負 EV，已自動關閉順勢紅綠燈與音效；可專注留意 12~30U 雙軌反打／搶反彈訊號。")

    # 1. 背景雷達列 ＋ 時段屬性 ＋ 基準價來源標示
    base_src_badge = (
        f"<span style='color:#FFD54F;'>🎯手動目標價: {ev['base_price']:,.2f}</span>"
        if ev["used_manual_base"]
        else f"基準水面: {ev['base_price']:,.2f}"
    )
    st.markdown(
        f"<div style='text-align:left; font-size:16px; margin-top:2px; margin-bottom:4px; color:#CCCCCC;'>"
        f"📡 <b>背景雷達(3s)：</b> {radar_text} &nbsp;｜&nbsp; 🕒 <b>時段：</b> {slot_label} &nbsp;｜&nbsp; {base_src_badge}</div>",
        unsafe_allow_html=True,
    )

    # 2. 核心勝率 ＋ 5U 行動線 ＋ 幣種專屬預估幣安報價（純市價單簡潔版面）
    p_pct = ev["p_est"] * 100.0
    score_color = "#4FC3F7" if ev["should_alert"] else ("#FFD54F" if p_pct >= 72 else "#9E9E9E")
    trend_badge_color = "#26A69A" if t1h_main == "多頭" else ("#EF5350" if t1h_main == "空頭" else "#B0BEC5")
    dir_label = "買漲 UP" if ev["direction"] == "UP" else ("買跌 DOWN" if ev["direction"] == "DOWN" else "觀望")
    vol_badge = f"🌟縮量({ev['vol_ratio']:.2f}x)" if ev["is_low_vol"] else f"量能({ev['vol_ratio']:.2f}x)"
    taker_pct_txt = f"主動買:{ev['taker_buy_ratio']*100:.0f}%"

    if ev["is_lock_zone"] and ev["signal_mode"] == "trend":
        est_quote_html = "<span style='color:#EF5350;'>🔒 預估幣安報價：鎖單紅線</span>"
    else:
        est_quote_html = f"<span style='color:#CE93D8;'>🏦 預估幣安報價：~{ev['est_binance_5u']:.2f} U</span>"

    if ev["signal_mode"] == "rebound":
        target_html = (
            f"<span style='color:#81C784;'>✅ 黃金出手區：{REBOUND_QUOTE_MIN:.0f}.00 ~ {REBOUND_QUOTE_MAX:.0f}.00 U"
            f" (≥{ev['target_5u']:.2f})</span>"
        )
    else:
        target_html = f"<span style='color:#81C784;'>✅ 建議出手(+5%)：≥ {ev['target_5u']:.2f} U</span>"

    st.markdown(
        f"<div style='text-align:left; font-size:20px; font-weight:bold; margin-top:0px; margin-bottom:10px; line-height:1.6;'>"
        f"<span style='color:{score_color};'>🎯 V3.4 預估勝率：{p_pct:.1f}% ({dir_label})</span>"
        f" &nbsp;｜&nbsp; "
        f"<span style='color:#FFFFFF;'>💵 5U 回本：<span style='color:#FF8A65;'>{ev['breakeven_5u']:.2f} U</span></span>"
        f" &nbsp;｜&nbsp; "
        f"{target_html}"
        f" &nbsp;｜&nbsp; "
        f"{est_quote_html}"
        f" &nbsp;｜&nbsp; "
        f"<span style='font-size:15px; color:#E0E0E0;'>[{vol_badge} ｜ {taker_pct_txt} ｜ RSI:{ev['rsi_1m']:.1f}]</span> "
        f"<span style='font-size:15px; color:{trend_badge_color};'>[1H: {t1h_main}]</span>"
        f"</div>",
        unsafe_allow_html=True,
    )

    # 3. 戰術訊號橫幅
    if ev["status_type"] == "success":
        st.success(ev["desc"])
    elif ev["status_type"] == "error":
        st.error(ev["desc"])
    elif ev["status_type"] == "warning":
        st.warning(ev["desc"])
    else:
        st.info(ev["desc"])

    # 4. 主畫面 ＋ 背景雷達「分幣種獨立 12 秒冷卻鎖」統一音效觸發控制
    sound_to_play, updated_states = resolve_dual_symbol_sound(
        selected_symbol, ev, other_symbol, ev_r,
        sound_on, sec_left, epoch_5m, time.time(),
        st.session_state.last_sound_states, SOUND_COOLDOWN_SEC
    )
    if sound_to_play is not None:
        st.session_state.last_sound_states = updated_states
        play_alert_sound(sound_to_play)


# --- 獨立降速區塊 2：三時框 K 線圖 (每 15 秒更新，平板絲滑不卡頓) ---
@st.fragment(run_every=15)
def show_charts_panel(selected_symbol):
    _, epoch_5m, _, _, round_5m_open_tw, _, _, _ = get_taiwan_time_info()
    round_str = round_5m_open_tw.strftime("%Y-%m-%d %H:%M")

    d1_raw = fetch_1m_klines_chart(selected_symbol, epoch_5m, limit=1000)
    mid_p = get_mid_price(selected_symbol)
    if d1_raw.empty:
        st.info("圖表資料載入中...")
        return

    d1_sync = inject_live_mid_into_1m(d1_raw, mid_p)
    df_1m = add_technical_indicators(d1_sync)
    df_5m = add_technical_indicators(resample_klines(d1_sync, "5min"))
    df_15m = add_technical_indicators(resample_klines(d1_sync, "15min"))

    match_5m = df_5m[df_5m["Open time"] == pd.Timestamp(round_5m_open_tw)]
    spot_base = float(match_5m["Open"].iloc[0]) if not match_5m.empty else float(df_5m.iloc[-1]["Open"])
    manual_base = get_active_manual_base(selected_symbol, round_str)
    base_price = manual_base if manual_base is not None else spot_base

    col1, col2, col3 = st.columns(3)
    chart_config = {"displayModeBar": False, "scrollZoom": True}
    with col1:
        if not df_1m.empty:
            st.plotly_chart(
                plot_advanced_candlestick(df_1m, "1 分鐘線 (過熱邊界與反彈點)", baseline_price=base_price),
                use_container_width=True, config=chart_config, key="c1",
            )
    with col2:
        if not df_5m.empty:
            st.plotly_chart(
                plot_advanced_candlestick(df_5m, "5 分鐘線 (結算基準水面)", baseline_price=base_price),
                use_container_width=True, config=chart_config, key="c5",
            )
    with col3:
        if not df_15m.empty:
            st.plotly_chart(
                plot_advanced_candlestick(df_15m, "15 分鐘線 (短波段參考)", baseline_price=base_price),
                use_container_width=True, config=chart_config, key="c15",
            )

    st.caption(
        "💡 實戰市價單口訣：上方訊號每 3 秒掃描（分幣種獨立冷卻 12 秒）；響鈴時瞄一眼幣安訂單簿「價差 ≤ 0.02」且實際 5U 拿回達【建議出手門檻】即市價進場；"
        "逆勢雙軌嚴守「12.00 ~ 30.00 U」，低於 12 U 或超過 30 U 一律跳過。"
    )


# 執行雙速獨立區塊
show_fast_signal_panel(
    st.session_state.selected_symbol,
    enable_rebound,
    rsi_long_th,
    rsi_short_th,
    enable_sound,
    only_low_vol_alert,
    only_strong_taker,
    enable_taker_guard,
    mute_trap_hours,
    mute_us_rebound,
)

show_charts_panel(st.session_state.selected_symbol)

# --- 網頁底部：V3.4 實證邏輯說明 ---
st.divider()
with st.expander("📖 V3.4 精準強攻版規則說明 (點擊展開)"):
    st.markdown("""
    ### 1. V3.4 工程全面修復（零盲區、不吃音、不誤按）
    - **消除整分前 12 秒盲區**：倒數 `02:00` 與 `01:00` 開窗瞬間改採「滾動 60 秒量能 ＋ 成交量加權主動買盤比」，並同步監控當根突發爆量，不再延遲 12 秒才發現主力砸盤。
    - **分幣種獨立 12 秒冷卻鎖**：BTC 與 ETH 各自獨立計時冷卻（升級或換向破鎖），徹底解決背景雷達響完後把主戰場黃金提示靜音吃掉的問題。
    - **保護時段同步關燈**：開啟「美盤逆勢靜音 (20-02點)」或「午間順勢靜音 (12-15點)」時，系統同步將行動橫幅降級為黃色觀察條、關閉紅綠燈防誤按，同時在試算表標籤保留 `(美盤靜音)`／`(午間靜音)` 供後續驗證。
    - **高速通道升至 120 根 1 分 K**：與下方 1,000 根圖表之 Wilder's RSI-14 收斂度達 `99.98%`，消除 75/25 邊界打架。

    ### 2. 順勢精準強攻窗（`120s ~ 16s` ＋ `M2` 防插針 ＋ `>62%` 強攻濾網）
    - **切掉 38%~62% 白工區**：實測 38%~62% 在壓力下顯著倒虧，側邊欄新增並**預設開啟「僅提示 >62% 強攻單」**（雙幣種實測勝率 `87.6%`、壓力損益躍升 8 倍），亦可隨時切換回 `≥38%`。
    - **尾盤最高優先級**：剩餘 `60s ~ 16s` 縮量強攻標註 **`🌟🌟 尾盤黃金縮量`**；`>88%` 與莊家鎖單紅線強制靜音。

    ### 3. 逆勢雙軌統一防線（雙軌補齊 `vol < 3.0x` ＋ 精準鎖定 `12.0 ~ 30.0 U`）
    - **堵住軌道 1 短路漏洞**：軌道 1（貫穿布林 ＋ RSI 滑桿 ＋ `≥90s` ＋ `≤1.8x ATR` ＋ 1H 防接刀）補上 **`量能 < 3.0x`** 煞車，不再繞過軌道 2 煞車去接新聞級爆量突破。
    - **12.0 ~ 30.0 U 黃金射程對齊**：軌道 2 基準勝率校準至 **`41.0%`**（+5%建議門檻 `12.80 U`），雙軌響鈴射程精準對齊 **`12.00 ~ 30.00 U`**，補回 `12.0~14.38 U` 高勝率區並徹底切除 `>30 U` 樂透區。
    """)
