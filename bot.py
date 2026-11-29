"""
Telegram gold bot that trades a MetaTrader 5 DEMO account through MetaApi (cloud).
Signals: EMA 20/50 crossover on 15m gold candles (Yahoo Finance GC=F).
Orders:  placed on your MT5 demo account at broker prices, with SL/TP attached.
Safety:  refuses to trade unless the account looks like a demo account.
"""
import os, json, math, time, logging
from datetime import datetime, timedelta, timezone
import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from metaapi_cloud_sdk import MetaApi

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
META_TOKEN = os.environ["METAAPI_TOKEN"].strip()
ACCOUNT_ID = os.environ["METAAPI_ACCOUNT_ID"].strip()
SYMBOL = os.environ.get("SYMBOL", "XAUUSD").strip()   # some brokers use XAUUSDm, GOLD, etc.
FORCE_DEMO_OK = os.environ.get("FORCE_DEMO_OK") == "1"  # only if you are SURE it is a demo
STATE_FILE = "state.json"

# ---- Settings (edit these) ----
RISK_PCT = 0.01        # risk 1% of equity per trade
ATR_STOP_MULT = 1.5    # stop = 1.5 x ATR
REWARD_R = 2.0         # take profit = 2 x risk
FAST, SLOW, ATR_N = 20, 50, 14
CONTRACT_OZ = 100      # 1 lot of gold = 100 oz on most brokers
MAX_LOTS = 1.0         # hard cap on position size
CHECK_EVERY = 120      # seconds between checks
# --------------------------------

YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/GC=F?interval=15m&range=5d"
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("goldbot-mt5")

CONN = None


def load():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"owner": None, "auto": False, "last_signal_ts": 0, "had_pos": False}


def save():
    with open(STATE_FILE, "w") as f:
        json.dump(STATE, f)


STATE = load()


# ---------- MetaApi connection ----------
async def get_conn():
    global CONN
    if CONN:
        return CONN
    api = MetaApi(META_TOKEN)
    account = await api.metatrader_account_api.get_account(ACCOUNT_ID)
    if account.state != "DEPLOYED":
        await account.deploy()
    await account.wait_connected()
    conn = account.get_rpc_connection()
    await conn.connect()
    await conn.wait_synchronized()
    await conn.subscribe_to_market_data(SYMBOL)
    CONN = conn
    return conn


def looks_like_demo(info):
    text = f"{info.get('type', '')} {info.get('server', '')} {info.get('name', '')}".lower()
    return "demo" in text or FORCE_DEMO_OK


# ---------- signals (Yahoo data) ----------
async def get_candles():
    try:
        async with httpx.AsyncClient(headers={"User-Agent": "Mozilla/5.0"}, timeout=15) as c:
            r = await c.get(YAHOO)
            r.raise_for_status()
        res = r.json()["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        return [(t, h, l, cl) for t, h, l, cl in
                zip(res["timestamp"], q["high"], q["low"], q["close"])
                if None not in (h, l, cl)]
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


def market_open(rows):
    return bool(rows) and time.time() - rows[-1][0] < 45 * 60


def get_signal(rows):
    closed = rows[:-1]  # ignore the still-forming candle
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
    return side, atr(closed, ATR_N)


# ---------- trading ----------
def order_ok(res):
    code = str(res.get("stringCode", ""))
    return res.get("numericCode") in (10008, 10009) or "DONE" in code or "PLACED" in code


async def place_trade(conn, side, atr_val):
    info = await conn.get_account_information()
    if not looks_like_demo(info):
        return ("Refusing to trade: this doesn't look like a DEMO account. "
                "Connect a demo account (or set FORCE_DEMO_OK=1 if you're certain it is).")
    px = await conn.get_symbol_price(SYMBOL)
    stop_dist = atr_val * ATR_STOP_MULT
    risk_usd = info["equity"] * RISK_PCT
    lots = math.floor(risk_usd / (stop_dist * CONTRACT_OZ) / 0.01) * 0.01
    lots = round(min(max(lots, 0.01), MAX_LOTS), 2)
    if side == "long":
        entry = px["ask"]
        sl, tp = entry - stop_dist, entry + stop_dist * REWARD_R
        res = await conn.create_market_buy_order(SYMBOL, lots, round(sl, 2), round(tp, 2),
                                                 {"comment": "goldbot"})
    else:
        entry = px["bid"]
        sl, tp = entry + stop_dist, entry - stop_dist * REWARD_R
        res = await conn.create_market_sell_order(SYMBOL, lots, round(sl, 2), round(tp, 2),
                                                  {"comment": "goldbot"})
    if order_ok(res):
        return (f"DEMO {side.upper()} {SYMBOL} {lots} lots @ {entry:,.2f}\n"
                f"SL {sl:,.2f}  TP {tp:,.2f}  (risk ~${lots * stop_dist * CONTRACT_OZ:,.0f})")
    return f"Order rejected: {res.get('stringCode')} / {res.get('message', '')}"


async def tick(context: ContextTypes.DEFAULT_TYPE):
    global CONN
    if not STATE["owner"]:
        return
    msgs = []
    try:
        conn = await get_conn()
        positions = [p for p in await conn.get_positions() if p.get("symbol") == SYMBOL]
        if STATE["had_pos"] and not positions:
            info = await conn.get_account_information()
            msgs.append(f"Trade closed (SL/TP hit or manual). Balance: ${info['balance']:,.2f}")
        STATE["had_pos"] = bool(positions)
        if STATE["auto"] and not positions:
            rows = await get_candles()
            if market_open(rows):
                sig = get_signal(rows)
                if sig:
                    msgs.append(await place_trade(conn, *sig))
                    STATE["had_pos"] = "DEMO" in msgs[-1]
        save()
    except Exception as e:
        log.exception("tick failed")
        CONN = None  # force reconnect next time
        msgs.append(f"Error talking to MetaApi: {e}")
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
    save()
    await update.message.reply_text(
        "Gold bot for your MetaTrader DEMO account.\n\n"
        "/auto - turn auto-trading on/off\n"
        "/status - balance + open trade\n"
        "/price - broker price\n"
        "/history - last 14 days of closed trades\n"
        "/closeall - close open gold trades now\n\n"
        "Gold is closed on weekends.")


@owner_only
async def auto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    STATE["auto"] = not STATE["auto"]
    save()
    await update.message.reply_text(f"Auto-trading: {'ON' if STATE['auto'] else 'OFF'}")


@owner_only
async def price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        conn = await get_conn()
        px = await conn.get_symbol_price(SYMBOL)
        await update.message.reply_text(f"{SYMBOL}: bid {px['bid']:,.2f} / ask {px['ask']:,.2f}")
    except Exception as e:
        await update.message.reply_text(f"Couldn't get price: {e}")


@owner_only
async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        conn = await get_conn()
        info = await conn.get_account_information()
        text = (f"Server: {info.get('server', '?')}\n"
                f"Balance ${info['balance']:,.2f}  Equity ${info['equity']:,.2f}\n")
        pos = [p for p in await conn.get_positions() if p.get("symbol") == SYMBOL]
        if pos:
            for p in pos:
                text += (f"\n{str(p.get('type', '')).replace('POSITION_TYPE_', '')} "
                         f"{p.get('volume')} lots @ {p.get('openPrice')}\n"
                         f"SL {p.get('stopLoss')}  TP {p.get('takeProfit')}\n"
                         f"Open P&L: {p.get('profit', 0):+,.2f}$")
        else:
            text += "\nNo open gold trade."
        await update.message.reply_text(text)
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")


@owner_only
async def history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        conn = await get_conn()
        end = datetime.now(timezone.utc)
        res = await conn.get_deals_by_time_range(end - timedelta(days=14), end)
        deals = [d for d in res.get("deals", [])
                 if d.get("symbol") == SYMBOL and d.get("entryType") == "DEAL_ENTRY_OUT"]
        if not deals:
            await update.message.reply_text("No closed gold trades in the last 14 days.")
            return
        wins = sum(1 for d in deals if d.get("profit", 0) > 0)
        total = sum(d.get("profit", 0) for d in deals)
        lines = [f"{d.get('profit', 0):+,.2f}$" for d in deals[-12:]]
        await update.message.reply_text(
            f"Trades: {len(deals)}  Wins: {wins}  Total: {total:+,.2f}$\n\n" + "\n".join(lines))
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")


@owner_only
async def closeall(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        conn = await get_conn()
        pos = [p for p in await conn.get_positions() if p.get("symbol") == SYMBOL]
        for p in pos:
            await conn.close_position(p["id"])
        await update.message.reply_text(f"Closed {len(pos)} position(s).")
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")


def main():
    app = Application.builder().token(TOKEN).build()
    for name, fn in [("start", start), ("auto", auto), ("price", price), ("status", status),
                     ("history", history), ("closeall", closeall)]:
        app.add_handler(CommandHandler(name, fn))
    app.job_queue.run_repeating(tick, interval=CHECK_EVERY, first=15)
    app.run_polling()


if __name__ == "__main__":
    main()
