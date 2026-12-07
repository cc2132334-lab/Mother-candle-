import os
import json
import time
from datetime import datetime, timezone, timedelta
import requests
import pandas as pd

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
TWELVEDATA_API_KEY = os.environ.get("TWELVEDATA_API_KEY", "").strip()

STATE_FILE = "state.json"
IST = timezone(timedelta(hours=5, minutes=30))


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def send_telegram(message):
    if not BOT_TOKEN or not CHAT_ID:
        print("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
        return False
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
    }
    r = requests.post(url, json=payload, timeout=15)
    r.raise_for_status()
    return True


def calculate_tv_ema(closes, length=21):
    """TradingView-exact EMA (first value = SMA of first 21 closes)."""
    ema = [None] * len(closes)
    if len(closes) < length:
        return ema
    ema[length - 1] = sum(closes[:length]) / length
    k = 2 / (length + 1)
    for i in range(length, len(closes)):
        ema[i] = (closes[i] - ema[i - 1]) * k + ema[i - 1]
    return ema


def fetch_delta_candles(symbol, resolution, interval_sec, count=200):
    now_ts = int(time.time())
    start_ts = now_ts - (count * interval_sec)
    url = "https://api.india.delta.exchange/v2/history/candles"
    params = {
        "resolution": resolution,
        "symbol": symbol,
        "start": start_ts,
        "end": now_ts,
    }
    r = requests.get(url, params=params, timeout=15)
    r.raise_for_status()
    data = r.json().get("result", [])
    if not data:
        return pd.DataFrame()

    df = pd.DataFrame(data)[["time", "open", "high", "low", "close"]].copy()
    for col in ["open", "high", "low", "close"]:
        df[col] = df[col].astype(float)
    df["time"] = df["time"].astype(int)
    df = df.sort_values("time").drop_duplicates("time").reset_index(drop=True)

    # Sirf confirmed closed candles rakho
    df = df[df["time"] + interval_sec <= now_ts].reset_index(drop=True)
    return df


def fetch_twelvedata_candles(symbol, interval, interval_sec, count=200):
    if not TWELVEDATA_API_KEY:
        print(f"Skipping {symbol} {interval}: TWELVEDATA_API_KEY not set")
        return pd.DataFrame()

    url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": symbol,
        "interval": interval,
        "outputsize": count,
        "timezone": "UTC",
        "apikey": TWELVEDATA_API_KEY,
    }
    r = requests.get(url, params=params, timeout=15)
    r.raise_for_status()
    payload = r.json()
    if "values" not in payload:
        print(f"TwelveData error ({symbol} {interval}): {payload}")
        return pd.DataFrame()

    rows = []
    for item in payload["values"]:
        dt = datetime.strptime(item["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        rows.append({
            "time": int(dt.timestamp()),
            "open": float(item["open"]),
            "high": float(item["high"]),
            "low": float(item["low"]),
            "close": float(item["close"]),
        })

    df = pd.DataFrame(rows)
    df = df.sort_values("time").drop_duplicates("time").reset_index(drop=True)
    now_ts = int(time.time())

    # Sirf confirmed closed candles rakho
    df = df[df["time"] + interval_sec <= now_ts].reset_index(drop=True)
    return df


def check_signal(df):
    if len(df) < 30:
        return None

    df["ema21"] = calculate_tv_ema(df["close"].tolist(), 21)
    mother = df.iloc[-2]
    inside = df.iloc[-1]

    if pd.isna(mother["ema21"]):
        return None

    # Inside candle strictly Mother candle ke High-Low ke andar honi chahiye
    is_inside = (inside["high"] <= mother["high"]) and (inside["low"] >= mother["low"])
    if not is_inside:
        return None

    # BUY Setup
    if (
        mother["close"] > mother["open"]
        and mother["close"] > mother["ema21"]
        and inside["close"] > inside["open"]
    ):
        entry = mother["high"]
        sl = inside["low"]
        risk = entry - sl
        if risk > 0:
            return {
                "side": "BUY",
                "entry": entry,
                "sl": sl,
                "r1": entry + risk,
                "r2": entry + 2 * risk,
                "r3": entry + 3 * risk,
                "ema21": mother["ema21"],
                "candle_time": int(inside["time"]),
            }

    # SELL Setup
    if (
        mother["close"] < mother["open"]
        and mother["close"] < mother["ema21"]
        and inside["close"] < inside["open"]
    ):
        entry = mother["low"]
        sl = inside["high"]
        risk = sl - entry
        if risk > 0:
            return {
                "side": "SELL",
                "entry": entry,
                "sl": sl,
                "r1": entry - risk,
                "r2": entry - 2 * risk,
                "r3": entry - 3 * risk,
                "ema21": mother["ema21"],
                "candle_time": int(inside["time"]),
            }

    return None


def format_alert(name, tf_label, sig, interval_sec):
    close_dt = datetime.fromtimestamp(sig["candle_time"] + interval_sec, tz=IST)
    time_str = close_dt.strftime("%d %b %Y, %I:%M %p IST")
    emoji = "🟢" if sig["side"] == "BUY" else "🔴"
    trigger_note = "Mother High breakout" if sig["side"] == "BUY" else "Mother Low breakdown"

    return (
        f"{emoji} <b>{sig['side']} SETUP — {name} ({tf_label})</b>\n"
        f"Strategy: EMA 21 + Mother Candle + Inside Bar\n"
        f"Candle Close: {time_str}\n\n"
        f"<b>Entry Ref:</b> {sig['entry']:.2f}\n"
        f"<b>Stop Loss:</b> {sig['sl']:.2f}\n"
        f"<b>Target 1R:</b> {sig['r1']:.2f}\n"
        f"<b>Target 2R:</b> {sig['r2']:.2f}\n"
        f"<b>Target 3R:</b> {sig['r3']:.2f}\n"
        f"<b>EMA 21 (Mother):</b> {sig['ema21']:.2f}\n\n"
        f"<i>Note: Alert only — entry triggers on {trigger_note}.</i>"
    )


def main():
    state = load_state()
    state_changed = False
    now_ts = int(time.time())

    jobs = [
        {"key": "ETHUSD_15m", "name": "Delta ETHUSD", "tf": "15m", "source": "delta", "symbol": "ETHUSD", "res": "15m", "sec": 900},
        {"key": "ETHUSD_30m", "name": "Delta ETHUSD", "tf": "30m", "source": "delta", "symbol": "ETHUSD", "res": "30m", "sec": 1800},
        {"key": "XAUUSD_15m", "name": "XAUUSD", "tf": "15m", "source": "twelvedata", "symbol": "XAU/USD", "res": "15min", "sec": 900},
        {"key": "XAUUSD_30m", "name": "XAUUSD", "tf": "30m", "source": "twelvedata", "symbol": "XAU/USD", "res": "30min", "sec": 1800},
    ]

    for job in jobs:
        try:
            if job["source"] == "delta":
                df = fetch_delta_candles(job["symbol"], job["res"], job["sec"])
            else:
                df = fetch_twelvedata_candles(job["symbol"], job["res"], job["sec"])

            if df.empty:
                print(f"[{job['key']}] No data fetched")
                continue

            sig = check_signal(df)
            if not sig:
                print(f"[{job['key']}] No setup")
                continue

            # Stale candle filter (weekend ya purana setup repeat na ho)
            close_ts = sig["candle_time"] + job["sec"]
            if now_ts - close_ts > max(job["sec"], 1200):
                print(f"[{job['key']}] Setup found but candle is old, skipping")
                continue

            # Duplicate alert prevention
            if state.get(job["key"]) == sig["candle_time"]:
                print(f"[{job['key']}] Already alerted for candle {sig['candle_time']}")
                continue

            msg = format_alert(job["name"], job["tf"], sig, job["sec"])
            if send_telegram(msg):
                state[job["key"]] = sig["candle_time"]
                state_changed = True
                print(f"[{job['key']}] Alert sent: {sig['side']}")

        except Exception as e:
            print(f"[{job['key']}] Error: {e}")

    if state_changed:
        save_state(state)


if __name__ == "__main__":
    main()
