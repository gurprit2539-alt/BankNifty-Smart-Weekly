import datetime as dt
import json
import os
import time
import warnings
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

warnings.filterwarnings("ignore")

# ============================================================
# BANK NIFTY ULTRA V4.2 - MANUAL OPTIONS BUYING EDITION
# CONTINUOUS LOOP | MANUAL START | AUTO STOP AT 15:15 IST
# NO BROKER API | NO OPTION DATA API | NO AUTO ORDERS
# ============================================================

VERSION = "BANK NIFTY ULTRA V4.2"

IST = ZoneInfo("Asia/Kolkata")
SYMBOL = "^NSEBANK"

# ---------------- TELEGRAM ----------------

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

# ---------------- STRATEGY SETTINGS ----------------

MAX_ALERTS_PER_DAY = 5
SCAN_INTERVAL_MINUTES = 5
ENTRY_CUTOFF = dt.time(15, 15)
SCAN_START = dt.time(9, 30)
MARKET_CLOSE = dt.time(15, 30)

RSI_PERIOD = 14
ADX_PERIOD = 14
ATR_PERIOD = 14

RSI_CE_MIN = 55
RSI_CE_MAX = 68
RSI_PE_MIN = 32
RSI_PE_MAX = 45

ADX_MIN = 22.0
ADX_MUST_RISE = True

BREAKOUT_LOOKBACK = 6
BREAKOUT_BUFFER_ATR = 0.10
RETEST_TOLERANCE_ATR = 0.20
RETEST_MAX_PENETRATION_ATR = 0.35

MAX_EMA_DISTANCE_ATR = 1.50
MIN_EMA_SLOPE_ATR = 0.10

WICK_BODY_RATIO = 1.20
MIN_BODY_ATR = 0.15

TARGET_R_MULTIPLE = 1.50
STOP_BUFFER_ATR = 0.20

# Verify actual listed strikes in Groww before trading.
STRIKE_INTERVAL = 100
ITM_OFFSET = 100

# ---------------- STATE ----------------

STATE_FILE = Path("banknifty_v42_state.json")

DEFAULT_STATE = {
    "date": "",
    "alerts_today": 0,
    "last_signal": "",
    "last_signal_time": ""
}


def load_state():
    try:
        if STATE_FILE.exists():
            data = json.loads(STATE_FILE.read_text())
            if isinstance(data, dict):
                return {**DEFAULT_STATE, **data}
    except Exception as exc:
        print(f"State read warning: {exc}")

    return DEFAULT_STATE.copy()


def save_state(state):
    try:
        STATE_FILE.write_text(json.dumps(state, indent=2))
    except Exception as exc:
        print(f"State save error: {exc}")


STATE = load_state()


def daily_reset(now):
    global STATE

    today = now.date().isoformat()

    if STATE.get("date") != today:
        STATE = {
            **DEFAULT_STATE,
            "date": today
        }
        save_state(STATE)
        print(f"[NEW DAY] State reset: {today}")


# ---------------- TELEGRAM ----------------

def send_telegram_msg(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram credentials missing.")
        return False

    url = (
        f"https://api.telegram.org/"
        f"bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    )

    try:
        response = requests.post(
            url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": message,
                "parse_mode": "HTML"
            },
            timeout=15
        )

        response.raise_for_status()
        result = response.json()

        return bool(result.get("ok"))

    except Exception as exc:
        print(f"Telegram delivery error: {exc}")
        return False


# ---------------- DATA HELPERS ----------------

def clean_df(df):
    if df is None or df.empty:
        return pd.DataFrame()

    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)

    df = df.loc[:, ~df.columns.duplicated()].copy()

    required = ["Open", "High", "Low", "Close"]

    if not all(col in df.columns for col in required):
        return pd.DataFrame()

    for col in required:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df.dropna(subset=required)
    df = df[~df.index.duplicated(keep="last")].sort_index()

    if df.index.tz is None:
        # Assumes Yahoo's naive timestamps are IST.
        # Verify actual timestamp convention in Actions logs.
        df.index = df.index.tz_localize(IST)
    else:
        df.index = df.index.tz_convert(IST)

    return df


def get_float(value, default=0.0):
    try:
        result = float(value)
        if pd.isna(result):
            return default
        return result
    except Exception:
        return default


# ---------------- INDICATORS ----------------

def add_indicators(df):
    df = df.copy()

    high = df["High"]
    low = df["Low"]
    close = df["Close"]

    df["EMA20"] = close.ewm(
        span=20, adjust=False
    ).mean()

    df["EMA50"] = close.ewm(
        span=50, adjust=False
    ).mean()

    # RSI - Wilder smoothing
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(
        alpha=1 / RSI_PERIOD,
        adjust=False,
        min_periods=RSI_PERIOD
    ).mean()

    avg_loss = loss.ewm(
        alpha=1 / RSI_PERIOD,
        adjust=False,
        min_periods=RSI_PERIOD
    ).mean()

    rs = avg_gain / avg_loss.replace(0, float("nan"))
    df["RSI"] = 100 - (100 / (1 + rs))

    # ATR
    previous_close = close.shift(1)

    tr = pd.concat(
        [
            high - low,
            (high - previous_close).abs(),
            (low - previous_close).abs()
        ],
        axis=1
    ).max(axis=1)

    df["ATR"] = tr.ewm(
        alpha=1 / ATR_PERIOD,
        adjust=False,
        min_periods=ATR_PERIOD
    ).mean()

    # Directional Movement / ADX
    up_move = high.diff()
    down_move = -low.diff()

    plus_dm = pd.Series(0.0, index=df.index)
    minus_dm = pd.Series(0.0, index=df.index)

    plus_dm[(up_move > down_move) & (up_move > 0)] = (
        up_move[(up_move > down_move) & (up_move > 0)]
    )

    minus_dm[(down_move > up_move) & (down_move > 0)] = (
        down_move[(down_move > up_move) & (down_move > 0)]
    )

    atr_safe = df["ATR"].replace(0, float("nan"))

    plus_di = (
        100 * plus_dm.ewm(
            alpha=1 / ADX_PERIOD,
            adjust=False,
            min_periods=ADX_PERIOD
        ).mean() / atr_safe
    )

    minus_di = (
        100 * minus_dm.ewm(
            alpha=1 / ADX_PERIOD,
            adjust=False,
            min_periods=ADX_PERIOD
        ).mean() / atr_safe
    )

    di_sum = (plus_di + minus_di).replace(0, float("nan"))
    dx = 100 * (plus_di - minus_di).abs() / di_sum

    df["PLUS_DI"] = plus_di
    df["MINUS_DI"] = minus_di

    df["ADX"] = dx.ewm(
        alpha=1 / ADX_PERIOD,
        adjust=False,
        min_periods=ADX_PERIOD
    ).mean()

    # Equal-weight session average; NOT true VWAP.
    typical = (high + low + close) / 3
    session_date = pd.Series(df.index.date, index=df.index)

    df["SESSION_AVG"] = typical.groupby(
        session_date
    ).transform(lambda x: x.expanding().mean())

    return df


# ---------------- MARKET DATA ----------------

def download_banknifty():
    try:
        raw = yf.download(
            SYMBOL,
            period="5d",
            interval="5m",
            progress=False,
            auto_adjust=False,
            threads=False
        )

        df = clean_df(raw)

        if df.empty:
            print("No Bank Nifty data received.")
            return pd.DataFrame()

        now = dt.datetime.now(IST)

        # Exclude the currently forming 5-minute candle.
        current_block = now.replace(
            minute=(now.minute // 5) * 5,
            second=0,
            microsecond=0
        )

        df = df[df.index < current_block]

        if len(df) < 70:
            print(f"Insufficient closed candles: {len(df)}")
            return pd.DataFrame()

        # Reject stale data.
        last_time = df.index[-1]
        age_minutes = (now - last_time).total_seconds() / 60

        if age_minutes > 12:
            print(
                f"Stale market data: last candle {last_time}, "
                f"age {age_minutes:.1f} minutes"
            )
            return pd.DataFrame()

        return add_indicators(df)

    except Exception as exc:
        print(f"Market data error: {exc}")
        return pd.DataFrame()


# ---------------- BREAKOUT + RETEST ----------------

def find_breakout_retest(df, direction):
    """
    Finds a recent breakout candle followed by a retest
    on the latest closed candle.
    """

    if len(df) < BREAKOUT_LOOKBACK + 10:
        return None

    latest = df.iloc[-1]
    atr = get_float(latest["ATR"])

    if atr <= 0:
        return None

    start = max(BREAKOUT_LOOKBACK, len(df) - 4)
    end = len(df) - 1

    for j in range(end - 1, start - 1, -1):

        breakout = df.iloc[j]
        prior = df.iloc[j - BREAKOUT_LOOKBACK:j]

        if len(prior) < BREAKOUT_LOOKBACK:
            continue

        breakout_atr = get_float(breakout["ATR"])

        if breakout_atr <= 0:
            continue

        if direction == "CE":

            resistance = get_float(prior["High"].max())

            breakout_confirmed = (
                get_float(breakout["Close"])
                > resistance + BREAKOUT_BUFFER_ATR * breakout_atr
            )

            retest_confirmed = (
                get_float(latest["Low"])
                <= resistance + RETEST_TOLERANCE_ATR * atr
                and get_float(latest["Low"])
                >= resistance - RETEST_MAX_PENETRATION_ATR * atr
                and get_float(latest["Close"]) > resistance
                and get_float(latest["Close"]) > get_float(latest["Open"])
            )

            if breakout_confirmed and retest_confirmed:
                return resistance

        elif direction == "PE":

            support = get_float(prior["Low"].min())

            breakout_confirmed = (
                get_float(breakout["Close"])
                < support - BREAKOUT_BUFFER_ATR * breakout_atr
            )

            retest_confirmed = (
                get_float(latest["High"])
                >= support - RETEST_TOLERANCE_ATR * atr
                and get_float(latest["High"])
                <= support + RETEST_MAX_PENETRATION_ATR * atr
                and get_float(latest["Close"]) < support
                and get_float(latest["Close"]) < get_float(latest["Open"])
            )

            if breakout_confirmed and retest_confirmed:
                return support

    return None


# ---------------- CANDLE QUALITY ----------------

def candle_quality(row, direction):
    op = get_float(row["Open"])
    hi = get_float(row["High"])
    lo = get_float(row["Low"])
    cl = get_float(row["Close"])
    atr = get_float(row["ATR"])

    body = abs(cl - op)

    if atr <= 0 or body < MIN_BODY_ATR * atr:
        return False

    upper_wick = hi - max(op, cl)
    lower_wick = min(op, cl) - lo

    full_range = max(hi - lo, 0.01)
    close_position = (cl - lo) / full_range

    if direction == "CE":
        return (
            cl > op
            and upper_wick <= WICK_BODY_RATIO * body
            and close_position >= 0.65
        )

    return (
        cl < op
        and lower_wick <= WICK_BODY_RATIO * body
        and close_position <= 0.35
    )


# ---------------- TECHNICAL SIGNAL ENGINE ----------------

def evaluate_signal(df):
    if len(df) < 70:
        return None

    row = df.iloc[-1]
    previous = df.iloc[-2]
    slope_reference = df.iloc[-4]

    close = get_float(row["Close"])
    ema20 = get_float(row["EMA20"])
    ema50 = get_float(row["EMA50"])

    rsi = get_float(row["RSI"], -1)
    adx = get_float(row["ADX"], -1)
    previous_adx = get_float(previous["ADX"], -1)

    plus_di = get_float(row["PLUS_DI"], -1)
    minus_di = get_float(row["MINUS_DI"], -1)

    atr = get_float(row["ATR"])
    session_avg = get_float(row["SESSION_AVG"])

    ema_slope = (
        ema20 - get_float(slope_reference["EMA20"])
    )

    if atr <= 0 or rsi < 0 or adx < 0:
        print("Indicator data incomplete.")
        return None

    if adx < ADX_MIN:
        print(f"Filtered: ADX below minimum ({adx:.1f})")
        return None

    if ADX_MUST_RISE and adx <= previous_adx:
        print(
            f"Filtered: ADX not rising "
            f"({previous_adx:.1f} -> {adx:.1f})"
        )
        return None

    ema_distance = abs(close - ema20)

    if ema_distance > MAX_EMA_DISTANCE_ATR * atr:
        print(
            f"Filtered: FOMO / overextension. "
            f"Distance={ema_distance:.2f}, "
            f"Allowed={MAX_EMA_DISTANCE_ATR * atr:.2f}"
        )
        return None

    # ---------- CALL CONDITIONS ----------

    if (
        close > ema20 > ema50
        and close > session_avg
        and plus_di > minus_di
        and RSI_CE_MIN <= rsi <= RSI_CE_MAX
        and ema_slope >= MIN_EMA_SLOPE_ATR * atr
    ):

        if not candle_quality(row, "CE"):
            print("Filtered: CE candle quality / wick trap.")
            return None

        breakout_level = find_breakout_retest(df, "CE")

        if breakout_level is None:
            print("Filtered: CE breakout + retest not confirmed.")
            return None

        entry = close
        stop = get_float(row["Low"]) - STOP_BUFFER_ATR * atr
        risk = entry - stop

        if risk <= 0:
            return None

        target = entry + TARGET_R_MULTIPLE * risk

        return {
            "direction": "CE",
            "spot": close,
            "rsi": rsi,
            "adx": adx,
            "plus_di": plus_di,
            "minus_di": minus_di,
            "atr": atr,
            "ema20": ema20,
            "ema50": ema50,
            "session_avg": session_avg,
            "breakout_level": breakout_level,
            "underlying_sl": stop,
            "underlying_target": target,
            "candle_time": df.index[-1].isoformat()
        }

    # ---------- PUT CONDITIONS ----------

    if (
        close < ema20 < ema50
        and close < session_avg
        and minus_di > plus_di
        and RSI_PE_MIN <= rsi <= RSI_PE_MAX
        and ema_slope <= -MIN_EMA_SLOPE_ATR * atr
    ):

        if not candle_quality(row, "PE"):
            print("Filtered: PE candle quality / wick trap.")
            return None

        breakout_level = find_breakout_retest(df, "PE")

        if breakout_level is None:
            print("Filtered: PE breakdown + retest not confirmed.")
            return None

        entry = close
        stop = get_float(row["High"]) + STOP_BUFFER_ATR * atr
        risk = stop - entry

        if risk <= 0:
            return None

        target = entry - TARGET_R_MULTIPLE * risk

        return {
            "direction": "PE",
            "spot": close,
            "rsi": rsi,
            "adx": adx,
            "plus_di": plus_di,
            "minus_di": minus_di,
            "atr": atr,
            "ema20": ema20,
            "ema50": ema50,
            "session_avg": session_avg,
            "breakout_level": breakout_level,
            "underlying_sl": stop,
            "underlying_target": target,
            "candle_time": df.index[-1].isoformat()
        }

    print(
        f"No setup | RSI={rsi:.1f}, ADX={adx:.1f}, "
        f"EMA20={ema20:.1f}, EMA50={ema50:.1f}"
    )

    return None


# ---------------- MANUAL OPTION SUGGESTION ----------------

def get_strike_suggestion(spot, direction):
    atm = round(spot / STRIKE_INTERVAL) * STRIKE_INTERVAL

    if direction == "CE":
        itm = atm - ITM_OFFSET
    else:
        itm = atm + ITM_OFFSET

    return atm, itm


# ---------------- ALERT FORMAT ----------------

def build_alert(signal):
    direction = signal["direction"]
    spot = signal["spot"]

    atm, itm = get_strike_suggestion(spot, direction)
    option_name = "CALL" if direction == "CE" else "PUT"

    return (
        f"<b>👑 {VERSION}</b>\n\n"
        f"<b>⚡ ACTION: BUY {direction}</b>\n"
        f"Option Type: {option_name}\n\n"
        f"📌 <b>Suggested strikes (verify in Groww)</b>\n"
        f"ATM: BANKNIFTY {atm} {direction}\n"
        f"ITM: BANKNIFTY {itm} {direction}\n"
        f"Expiry: Select a currently listed expiry manually\n\n"
        f"📊 <b>Underlying Market Data</b>\n"
        f"Spot: ₹{spot:.2f}\n"
        f"RSI: {signal['rsi']:.1f}\n"
        f"ADX: {signal['adx']:.1f}\n"
        f"+DI: {signal['plus_di']:.1f}\n"
        f"-DI: {signal['minus_di']:.1f}\n"
        f"EMA20: {signal['ema20']:.2f}\n"
        f"EMA50: {signal['ema50']:.2f}\n"
        f"ATR: {signal['atr']:.2f}\n"
        f"Session Avg: {signal['session_avg']:.2f}\n"
        f"Breakout level: {signal['breakout_level']:.2f}\n\n"
        f"🛡️ <b>Underlying Risk Levels</b>\n"
        f"Spot reference: ₹{spot:.2f}\n"
        f"Underlying SL: ₹{signal['underlying_sl']:.2f}\n"
        f"Underlying Target: ₹{signal['underlying_target']:.2f}\n\n"
        f"⚠️ <b>MANUAL OPTION CHECK REQUIRED</b>\n"
        f"1. Verify expiry and strike in Groww.\n"
        f"2. Check actual option premium / LTP.\n"
        f"3. Check bid-ask spread and liquidity.\n"
        f"4. Calculate premium-based SL and target.\n"
        f"5. Do not trade if quote is stale or spread is wide.\n\n"
        f"<i>Option premium, spread, OI and Greeks are not "
        f"provided by this scanner.</i>\n"
        f"<b>No automatic order is placed.</b>\n\n"
        f"🕒 Candle: {signal['candle_time']}"
    )


# ---------------- DUPLICATE / COOLDOWN ----------------

def signal_allowed(signal, now):
    candle_time = signal["candle_time"]
    direction = signal["direction"]

    signal_key = f"{direction}|{candle_time}"

    if STATE.get("last_signal") == signal_key:
        print("Duplicate candle signal blocked.")
        return False

    # Same-direction cooldown: 20 minutes.
    previous_time = STATE.get("last_signal_time", "")
    previous_direction = STATE.get("last_signal", "").split("|")[0]

    if previous_time and previous_direction == direction:
        try:
            last_dt = dt.datetime.fromisoformat(previous_time)

            if (now - last_dt).total_seconds() < 20 * 60:
                print("Same-direction cooldown active.")
                return False

        except Exception:
            pass

    return True


# ---------------- SCANNER ----------------

def scan_bank_nifty():
    now = dt.datetime.now(IST)

    daily_reset(now)

    if now.weekday() >= 5:
        print("Weekend. Market closed.")
        return

    if now.time() < SCAN_START or now.time() >= ENTRY_CUTOFF:
        print("Outside entry window.")
        return

    if STATE["alerts_today"] >= MAX_ALERTS_PER_DAY:
        print("Daily alert quota reached.")
        return

    print(
        f"\nSCANNING BANK NIFTY V4.2 "
        f"[{now.strftime('%d-%m-%Y %I:%M:%S %p')}]"
    )

    df = download_banknifty()

    if df.empty:
        print("Scan skipped: market data unavailable.")
        return

    signal = evaluate_signal(df)

    if not signal:
        return

    if not signal_allowed(signal, now):
        return

    message = build_alert(signal)
    print(f"Signal found: BUY {signal['direction']}")

    # Update state only after Telegram confirms delivery.
    sent = send_telegram_msg(message)

    if sent:
        STATE["alerts_today"] += 1
        STATE["last_signal"] = (
            f"{signal['direction']}|{signal['candle_time']}"
        )
        STATE["last_signal_time"] = now.isoformat()

        save_state(STATE)

        print(
            f"Telegram alert delivered. "
            f"Daily count: {STATE['alerts_today']}/{MAX_ALERTS_PER_DAY}"
        )
    else:
        print("Alert not delivered. State not updated.")


# ---------------- CONTINUOUS LOOP HELPERS ----------------

def seconds_to_next_scan(now):
    """Wait until the next 5-minute clock boundary, plus 10 seconds."""

    next_minute = (
        (now.minute // SCAN_INTERVAL_MINUTES) + 1
    ) * SCAN_INTERVAL_MINUTES

    if next_minute >= 60:
        next_scan = (
            now.replace(minute=0, second=10, microsecond=0)
            + dt.timedelta(hours=1)
        )
    else:
        next_scan = now.replace(
            minute=next_minute,
            second=10,
            microsecond=0
        )

    return max(1, (next_scan - now).total_seconds()), next_scan


def run_continuous_scanner():
    print("=" * 60)
    print(f"{VERSION} ENGINE ONLINE")
    print("MANUAL START - CONTINUOUS 5-MINUTE SCANNING")
    print("MANUAL EXECUTION ONLY - NO BROKER API")
    print("AUTO STOP AT 03:15 PM IST")
    print("=" * 60)

    while True:
        now = dt.datetime.now(IST)
        daily_reset(now)

        if now.weekday() >= 5:
            print("Weekend. Scanner stopped.")
            break

        if now.time() >= ENTRY_CUTOFF:
            print("15:15 IST reached. Scanner stopped for today.")
            break

        if now.time() < SCAN_START:
            start_time = now.replace(
                hour=SCAN_START.hour,
                minute=SCAN_START.minute,
                second=0,
                microsecond=0
            )
            wait_seconds = max(1, (start_time - now).total_seconds())

            print(
                f"Waiting for market scan start at "
                f"{SCAN_START.strftime('%H:%M')} IST."
            )
            time.sleep(min(wait_seconds, 30))
            continue

        try:
            scan_bank_nifty()
        except Exception as exc:
            print(f"Unexpected scan error: {exc}")

        now = dt.datetime.now(IST)

        if now.time() >= ENTRY_CUTOFF:
            print("15:15 IST reached. Scanner stopped for today.")
            break

        wait_seconds, next_scan = seconds_to_next_scan(now)

        print(
            f"Next scan scheduled around "
            f"{next_scan.strftime('%I:%M:%S %p')} IST."
        )

        time.sleep(wait_seconds)

    print("BANK NIFTY V4.2 continuous session completed.")


# ---------------- MAIN ----------------

if __name__ == "__main__":
    try:
        run_continuous_scanner()
    except KeyboardInterrupt:
        print("Scanner stopped manually by user.")
