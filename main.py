import datetime
import time
import yfinance as yf
import pandas as pd
import pytz
import os
import requests
import warnings
warnings.filterwarnings("ignore")

# ==============================================================================
# ⚙️ BANK NIFTY MASTER SETTINGS (V4.0)
# ==============================================================================
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
MAX_TRADES_PER_DAY = 5  # बैंक निफ्टी में ओवरट्रेडिंग से बचने के लिए लिमिट 5

SYMBOL = "^NSEBANK"
TRADES_TAKEN_TODAY = 0
TODAYS_DATE = None
LAST_SIGNAL = None

def send_telegram_msg(message):
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "Markdown"}, timeout=10)
    except Exception as e:
        print(f"Telegram Error: {e}")

def to_float(val):
    try:
        if isinstance(val, (pd.Series, pd.DataFrame)): return float(val.iloc[-1])
        if hasattr(val, 'item'): return float(val.item())
        return float(val)
    except:
        return 0.0

def clean_df(df):
    if df.empty: return df
    if isinstance(df.columns, pd.MultiIndex): df.columns = df.columns.get_level_values(0)
    return df.dropna()

def check_daily_reset():
    global TRADES_TAKEN_TODAY, TODAYS_DATE, LAST_SIGNAL
    ist = pytz.timezone("Asia/Kolkata")
    current_date = datetime.datetime.now(ist).date()
    if TODAYS_DATE != current_date:
        TODAYS_DATE = current_date
        TRADES_TAKEN_TODAY = 0
        LAST_SIGNAL = None
        print(f"\n [🔄 NEW DAY] Bank Nifty Memory reset for {current_date}.")

def scan_bank_nifty():
    global TRADES_TAKEN_TODAY, LAST_SIGNAL
    ist = pytz.timezone("Asia/Kolkata")
    now_ist = datetime.datetime.now(ist)
    
    if TRADES_TAKEN_TODAY >= MAX_TRADES_PER_DAY: return
    print(f"\n🔓 SCANNING BANK NIFTY (V4.0) [{now_ist.strftime('%I:%M %p')}]")

    # 🛑 EOD SHIELD (3:15 PM)
    if now_ist.time() >= datetime.time(15, 15):
        print(" 🛑 Hard EOD Shield Active. Banning new entries.")
        return

    try:
        bn_data = clean_df(yf.download(SYMBOL, period="5d", interval="5m", progress=False, threads=False))
        daily = clean_df(yf.download(SYMBOL, period="2d", interval="1d", progress=False, threads=False))
        
        if bn_data.empty or len(bn_data) < 15 or daily.empty: return

        current_block = now_ist.replace(minute=(now_ist.minute // 5) * 5, second=0, microsecond=0)
        bn_data = bn_data[bn_data.index < current_block]
        if bn_data.empty: return

        # 🛡️ 250-POINT DAILY MOMENTUM GATEKEEPER
        today_data = bn_data[bn_data.index.date == now_ist.date()]
        if not today_data.empty:
            day_high = to_float(today_data['High'].max())
            day_low = to_float(today_data['Low'].min())
            daily_range = day_high - day_low
            if daily_range < 250.0:
                print(f" 🔕 Filtered: Bank Nifty is choppy today (Range: {daily_range:.1f} pts). Need > 250 pts.")
                return

        # VWAP & EMA
        bn_data['Typ'] = (bn_data['High'] + bn_data['Low'] + bn_data['Close']) / 3
        bn_data['Date'] = bn_data.index.date
        bn_data['PV'] = bn_data['Typ'] * bn_data['Volume']
        bn_data['VWAP'] = bn_data.groupby('Date')['PV'].cumsum() / bn_data.groupby('Date')['Volume'].cumsum()
        bn_data['EMA_20'] = bn_data['Close'].ewm(span=20, adjust=False).mean()

        l_close = to_float(bn_data['Close'].iloc[-1])
        l_open = to_float(bn_data['Open'].iloc[-1])
        l_high = to_float(bn_data['High'].iloc[-1])
        l_low = to_float(bn_data['Low'].iloc[-1])
        l_vwap = to_float(bn_data['VWAP'].iloc[-1])
        l_ema = to_float(bn_data['EMA_20'].iloc[-1])

        # 🛡️ STRICT WICK FILTER (Operator Trap Blocker - 1.0x Ratio)
        body = abs(l_close - l_open)
        u_wick = l_high - max(l_open, l_close)
        l_wick = min(l_open, l_close) - l_low
        ce_wick_safe = bool(u_wick <= (body * 1.0)) # 1.2 से घटाकर 1.0 कर दिया
        pe_wick_safe = bool(l_wick <= (body * 1.0))

        # 🛡️ FOMO SHIELD (Max 150 pts from EMA)
        dist_ema = abs(l_close - l_ema)
        fomo_safe = bool(dist_ema <= 150.0)
        min_dist_passed = bool(abs(l_close - l_vwap) >= 10.0)

        ema_now = to_float(bn_data['EMA_20'].iloc[-1])
        ema_3_ago = to_float(bn_data['EMA_20'].iloc[-4])
        slope = ema_now - ema_3_ago

        signal, logic_str = None, ""

        if l_close > l_vwap and l_close > l_ema:
            if not ce_wick_safe: print(" 🛡️ Wick Trap Rejected CE.")
            elif not fomo_safe: print(f" 🛡️ FOMO Trap: {dist_ema:.1f} pts from EMA.")
            elif slope < 2.0: print(" 🛡️ Slope too weak for CE.")
            elif min_dist_passed:
                signal = "CE"
                logic_str = f"Bullish Breakout (Slope: +{slope:.1f}) + 250pt Range Cleared"

        elif l_close < l_vwap and l_close < l_ema:
            if not pe_wick_safe: print(" 🛡️ Wick Trap Rejected PE.")
            elif not fomo_safe: print(f" 🛡️ FOMO Trap: {dist_ema:.1f} pts from EMA.")
            elif slope > -2.0: print(" 🛡️ Slope too weak for PE.")
            elif min_dist_passed:
                signal = "PE"
                logic_str = f"Bearish Breakdown (Slope: {slope:.1f}) + 250pt Range Cleared"

        if signal:
            if LAST_SIGNAL == signal:
                return
            
            LAST_SIGNAL = signal
            TRADES_TAKEN_TODAY += 1
            
            # 🎯 DEEP ITM STRIKE CALCULATION (+/- 200 Points)
            atm_strike = round(l_close / 100) * 100
            final_strike = atm_strike - 200 if signal == "CE" else atm_strike + 200
            
            msg = (f"*👑 BANK NIFTY ULTRA V4.0*\n\n"
                   f"⚡ Action: *BUY {signal}*\n"
                   f"📌 Strike: BANKNIFTY {final_strike} {signal} (Deep ITM)\n"
                   f"📉 Spot CMP: ₹{l_close:.2f}\n\n"
                   f"🧠 Logic: {logic_str}\n"
                   f"🛡️ Filters: Strict Wick Block + FOMO Shield Passed\n"
                   f"📊 Quota: {TRADES_TAKEN_TODAY}/{MAX_TRADES_PER_DAY}\n\n"
                   f"👉 Execute Quick Scalp. Strict SL below VWAP!")
            
            print(f" 🟢 🔥 BN SIGNAL SENT: {signal}")
            send_telegram_msg(msg)

    except Exception as e:
        print(f" 🔴 Error processing Bank Nifty: {e}")

if __name__ == "__main__":
    print("🚀 BANK NIFTY V4.0 ENGINE ONLINE")
    send_telegram_msg("🟢 *BANK NIFTY V4.0 ACTIVE*\nStrict Operator Trap & ITM Shields Enabled!")
    
    while True:
        ist = pytz.timezone("Asia/Kolkata")
        now_ist = datetime.datetime.now(ist)

        if now_ist.weekday() >= 5: break
        if now_ist.time() >= datetime.time(15, 30): break 
        if now_ist.time() < datetime.time(9, 30):
            time.sleep(60)
            continue

        check_daily_reset()
        scan_bank_nifty()
        
        now = datetime.datetime.now(ist)
        next_minute = (now.minute // 5 + 1) * 5
        next_scan = now.replace(hour=(now.hour + 1) % 24, minute=0, second=20, microsecond=0) if next_minute >= 60 else now.replace(minute=next_minute, second=20, microsecond=0)
        time.sleep(max(10, (next_scan - now).total_seconds()))
