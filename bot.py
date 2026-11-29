"""
Telegram PAPER-trading bot for gold (XAUUSD proxy).
Fake $100,000 balance. No broker connection, no real orders.
Data: Yahoo Finance gold futures (GC=F) as a stand-in for spot gold.
Strategy: EMA 20/50 crossover on 15m candles, ATR stop, 2R target, 1% risk/trade.
"""
import os, json, time, logging
import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
STATE_FILE = "state.json"

# ---- Settings (edit these) ----
START_BALANCE = 100_000.0
RISK_PCT = 0.01        # risk 1% of equity per trade
ATR_STOP_MULT = 1.5    # stop = 1.5 x ATR
REWARD_R = 2.0         # take profit = 2 x risk
FAST, SLOW, ATR_N = 20, 50, 14
SPREAD = 0.40          # simulated spread+slippage, $ per oz (round trip)
MAX_LEVERAGE = 5.0     # cap on position notional / equity
CHECK_EVERY = 120      # seconds between checks
# --------------------------------

URL = "https://query1.finance.yahoo.com/v8/finance/chart/GC=F?interval=15m&range=5d"
HEADERS = {"User-Agent": "Mozilla/5.0"}
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("goldbot")


def fresh_state():
    return {"owner": None, "equity": START_BALANCE, "pos": None,
            "closed": [], "auto": False, "last_signal_ts": 0}


def load():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return fresh_state()


def save(s):
    s["closed"] = s["closed"][-300:]
    with open(STATE_FILE, "w") as f:
        json.dump(s, f)


STATE = load()


# ---------- data + indicators ----------
async def get_candles():
    """Return list of (ts, high, low, close), oldest first. None if fetch fails."""
    try:
        async with httpx.AsyncClient(headers=HEADERS, timeout=15) as c:
            r = await c.get(URL)
            r.raise_for_status()
        res = r.json()["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        rows = [(t, h, l, cl) for t, h, l, cl in
                zip(res["timestamp"], q["high"], q["low"], q["close"])
                if None not in (h, l, cl)]
        return rows
    except Exception as e:
        log.warning("candle fetch failed: %s", e)
        return None


def ema(values, n):
    k = 2 / (n + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def atr(rows, n):
    trs = []
    for i in range(1, len(rows)):
        _, h, l, _ = rows[i]
        pc = rows[i - 1][3]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs[-n:]) / n


# ---------- trading logic ----------
def market_open(rows):
    return rows and time.time() - rows[-1][0] < 45 * 60


def check_exit(rows):
    pos = STATE["pos"]
    if not pos:
        return None
    for ts, h, l, c in rows:
        if ts <= pos["ts"]:
            continue
        if pos["side"] == "long":
            if l <= pos["sl"]:
                return pos["sl"], "STOP LOSS"
            if h >= pos["tp"]:
                return pos["tp"], "TAKE PROFIT"
        else:
            if h >= pos["sl"]:
                return pos["sl"], "STOP LOSS"
            if l <= pos["tp"]:
                return pos["tp"], "TAKE PROFIT"
    return None


def close_position(exit_price, reason):
    pos = STATE["pos"]
    half = SPREAD / 2
    if pos["side"] == "long":
        pnl = (exit_price - half - pos["entry"]) * pos["oz"]
    else:
        pnl = (pos["entry"] - (exit_price + half)) * pos["oz"]
    STATE["equity"] += pnl
    STATE["closed"].append({"side": pos["side"], "pnl": pnl, "reason": reason,
                            "r": pnl / pos["risk"]})
    STATE["pos"] = None
    return (f"PAPER CLOSE {pos['side'].upper()} - {reason}\n"
            f"P&L: {pnl:+,.0f}$  ({pnl / pos['risk']:+.1f}R)\n"
            f"Equity: ${STATE['equity']:,.0f}")


def look_for_entry(rows):
    closed = rows[:-1]  # drop the still-forming candle
    if len(closed) < SLOW + ATR_N + 2:
        return None
    ts = closed[-1][0]
    if ts <= STATE["last_signal_ts"]:
        return None
    closes = [r[3] for r in closed]
    f, s = ema(closes, FAST), ema(closes, SLOW)
    side = None
    if f[-2] <= s[-2] and f[-1] > s[-1]:
        side = "long"
    elif f[-2] >= s[-2] and f[-1] < s[-1]:
        side = "short"
    if not side:
        return None
    STATE["last_signal_ts"] = ts
    price = rows[-1][3]
    a = atr(closed, ATR_N)
    stop_dist = a * ATR_STOP_MULT
    risk_usd = STATE["equity"] * RISK_PCT
    oz = min(risk_usd / stop_dist, STATE["equity"] * MAX_LEVERAGE / price)
    risk_usd = oz * stop_dist
    half = SPREAD / 2
    if side == "long":
        entry = price + half
        sl, tp = entry - stop_dist, entry + stop_dist * REWARD_R
    else:
        entry = price - half
        sl, tp = entry + stop_dist, entry - stop_dist * REWARD_R
    STATE["pos"] = {"side": side, "entry": entry, "sl": sl, "tp": tp, "oz": oz,
                    "risk": risk_usd, "ts": rows[-1][0]}
    return (f"PAPER OPEN {side.upper()} gold @ {entry:,.2f}\n"
            f"SL {sl:,.2f}  TP {tp:,.2f}\n"
            f"Size {oz:,.1f} oz  Risk ${risk_usd:,.0f}")


async def tick(context: ContextTypes.DEFAULT_TYPE):
    if not STATE["owner"]:
        return
    rows = await get_candles()
    if not rows or not market_open(rows):
        return
    msgs = []
    ex = check_exit(rows)
    if ex:
        msgs.append(close_position(*ex))
    if STATE["auto"] and not STATE["pos"]:
        m = look_for_entry(rows)
        if m:
            msgs.append(m)
    save(STATE)
    for m in msgs:
        await context.bot.send_message(STATE["owner"], m)


# ---------- commands ----------
def owner_only(fn):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if STATE["owner"] and update.effective_chat.id != STATE["owner"]:
            return
        return await fn(update, context)
    return wrapper


@owner_only
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    STATE["owner"] = update.effective_chat.id
    save(STATE)
    await update.message.reply_text(
        "Gold PAPER trading bot (fake $100,000, no broker).\n\n"
        "/auto - turn auto-trading on/off\n"
        "/status - equity + open trade\n"
        "/price - current gold price\n"
        "/history - closed trades + stats\n"
        "/reset - restart at $100,000\n\n"
        "Gold is closed on weekends, so no trades happen until it reopens.")


@owner_only
async def auto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    STATE["auto"] = not STATE["auto"]
    save(STATE)
    await update.message.reply_text(f"Auto-trading: {'ON' if STATE['auto'] else 'OFF'}")


@owner_only
async def price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = await get_candles()
    if not rows:
        await update.message.reply_text("Couldn't fetch price.")
        return
    note = "" if market_open(rows) else "\n(Market looks closed - last known price)"
    await update.message.reply_text(f"Gold: ${rows[-1][3]:,.2f}{note}")


@owner_only
async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = f"Equity: ${STATE['equity']:,.0f} (started ${START_BALANCE:,.0f})\n"
    pos = STATE["pos"]
    if pos:
        rows = await get_candles()
        p = rows[-1][3] if rows else pos["entry"]
        sign = 1 if pos["side"] == "long" else -1
        open_pnl = (p - pos["entry"]) * pos["oz"] * sign
        text += (f"\nOpen {pos['side'].upper()} @ {pos['entry']:,.2f}\n"
                 f"SL {pos['sl']:,.2f}  TP {pos['tp']:,.2f}\n"
                 f"Open P&L: {open_pnl:+,.0f}$")
    else:
        text += "\nNo open trade."
    await update.message.reply_text(text)


@owner_only
async def history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    c = STATE["closed"]
    if not c:
        await update.message.reply_text("No closed trades yet.")
        return
    wins = sum(1 for t in c if t["pnl"] > 0)
    total = sum(t["pnl"] for t in c)
    lines = [f"{t['side']}: {t['pnl']:+,.0f}$ ({t['r']:+.1f}R, {t['reason']})" for t in c[-12:]]
    await update.message.reply_text(
        f"Trades: {len(c)}  Wins: {wins}  Total: {total:+,.0f}$\n\n" + "\n".join(lines))


@owner_only
async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    owner = STATE["owner"]
    STATE.clear()
    STATE.update(fresh_state())
    STATE["owner"] = owner
    save(STATE)
    await update.message.reply_text("Reset to $100,000 fake balance.")


def main():
    app = Application.builder().token(TOKEN).build()
    for name, fn in [("start", start), ("auto", auto), ("price", price),
                     ("status", status), ("history", history), ("reset", reset)]:
        app.add_handler(CommandHandler(name, fn))
    app.job_queue.run_repeating(tick, interval=CHECK_EVERY, first=10)
    app.run_polling()


if __name__ == "__main__":
    main()
