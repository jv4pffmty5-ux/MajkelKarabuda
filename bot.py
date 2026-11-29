"""
Telegram PAPER-trading bot for Solana memecoins.
Fake money only. It never touches a wallet or a private key.
Data: DexScreener public API (no key). Safety check: Solana public RPC.
"""
import os, json, time, logging
import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
STATE_FILE = "state.json"

# ---- Strategy settings (edit these) ----
START_BALANCE = 2.00     # fake dollars
TRADE_SIZE = 0.50        # fake dollars per trade
MAX_OPEN = 3             # max simultaneous positions
TAKE_PROFIT = 0.50       # sell at +50%
STOP_LOSS = 0.25         # sell at -25%
FEE = 0.02               # 2% simulated fees+slippage on each side
MIN_LIQ_USD = 10_000     # skip thin pools
MIN_VOL_H1 = 5_000       # skip dead tokens
MIN_AGE_MIN = 30         # skip brand-new (sniper/rug zone)
MAX_AGE_H = 24           # skip old tokens
MAX_TOP_SELL_RATIO = 1.5 # skip if h1 sells > 1.5x buys
CHECK_EVERY = 60         # seconds between scans/price checks
# ----------------------------------------

DEX = "https://api.dexscreener.com"
RPC = "https://api.mainnet-beta.solana.com"
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("memebot")


def fresh_state():
    return {"owner": None, "cash": START_BALANCE, "open": {}, "closed": [],
            "auto": False, "seen": []}


def load():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return fresh_state()


def save(s):
    s["seen"] = s["seen"][-500:]
    s["closed"] = s["closed"][-200:]
    with open(STATE_FILE, "w") as f:
        json.dump(s, f)


STATE = load()


# ---------- data helpers ----------
async def get_json(client, url):
    try:
        r = await client.get(url, timeout=15)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        log.warning("fetch failed %s: %s", url, e)
        return None


async def pairs_for(client, addrs):
    """Return {token_address: best_pair_by_liquidity} for Solana tokens."""
    out = {}
    for i in range(0, len(addrs), 30):
        chunk = ",".join(addrs[i:i + 30])
        data = await get_json(client, f"{DEX}/tokens/v1/solana/{chunk}")
        for p in data or []:
            a = p.get("baseToken", {}).get("address")
            liq = (p.get("liquidity") or {}).get("usd") or 0
            if a and (a not in out or liq > ((out[a].get("liquidity") or {}).get("usd") or 0)):
                out[a] = p
    return out


async def mint_is_safe(client, mint):
    """True only if mint + freeze authority are both revoked."""
    try:
        r = await client.post(RPC, timeout=15, json={
            "jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
            "params": [mint, {"encoding": "jsonParsed"}]})
        info = r.json()["result"]["value"]["data"]["parsed"]["info"]
        return info.get("mintAuthority") is None and info.get("freezeAuthority") is None
    except Exception:
        return False


def passes_filters(p):
    liq = (p.get("liquidity") or {}).get("usd") or 0
    vol = (p.get("volume") or {}).get("h1") or 0
    created = p.get("pairCreatedAt")
    if not created or not p.get("priceUsd"):
        return False
    age_min = (time.time() * 1000 - created) / 60000
    h1 = (p.get("txns") or {}).get("h1") or {}
    buys, sells = h1.get("buys", 0), h1.get("sells", 0)
    return (liq >= MIN_LIQ_USD and vol >= MIN_VOL_H1
            and MIN_AGE_MIN <= age_min <= MAX_AGE_H * 60
            and sells <= max(buys, 1) * MAX_TOP_SELL_RATIO)


# ---------- trading logic ----------
async def scan_and_buy(client):
    msgs = []
    if len(STATE["open"]) >= MAX_OPEN or STATE["cash"] < TRADE_SIZE:
        return msgs
    profiles = await get_json(client, f"{DEX}/token-profiles/latest/v1") or []
    addrs = [x["tokenAddress"] for x in profiles
             if x.get("chainId") == "solana"
             and x["tokenAddress"] not in STATE["seen"]
             and x["tokenAddress"] not in STATE["open"]][:30]
    if not addrs:
        return msgs
    pairs = await pairs_for(client, addrs)
    STATE["seen"].extend(addrs)
    for addr, p in pairs.items():
        if len(STATE["open"]) >= MAX_OPEN or STATE["cash"] < TRADE_SIZE:
            break
        if not passes_filters(p):
            continue
        if not await mint_is_safe(client, addr):
            continue
        price = float(p["priceUsd"])
        entry = price * (1 + FEE)
        STATE["cash"] -= TRADE_SIZE
        STATE["open"][addr] = {
            "symbol": p["baseToken"].get("symbol", "?"),
            "entry": entry, "qty": TRADE_SIZE / entry,
            "cost": TRADE_SIZE, "t": time.time(),
            "url": p.get("url", "")}
        msgs.append(f"PAPER BUY {p['baseToken'].get('symbol')} @ ${price:.8g}\n"
                    f"Liq ${(p['liquidity'] or {}).get('usd', 0):,.0f}\n{p.get('url', '')}")
    return msgs


async def check_positions(client):
    msgs = []
    if not STATE["open"]:
        return msgs
    pairs = await pairs_for(client, list(STATE["open"].keys()))
    for addr, pos in list(STATE["open"].items()):
        p = pairs.get(addr)
        if not p:
            continue
        price = float(p.get("priceUsd") or 0)
        liq = (p.get("liquidity") or {}).get("usd") or 0
        change = price * (1 - FEE) / pos["entry"] - 1
        reason = None
        if liq < 2_000:
            reason, change, price = "RUG (liquidity gone)", -1.0, 0.0
        elif change >= TAKE_PROFIT:
            reason = "TAKE PROFIT"
        elif change <= -STOP_LOSS:
            reason = "STOP LOSS"
        if reason:
            proceeds = pos["qty"] * price * (1 - FEE)
            STATE["cash"] += proceeds
            STATE["closed"].append({"symbol": pos["symbol"], "pnl": proceeds - pos["cost"],
                                    "pct": change * 100, "reason": reason})
            del STATE["open"][addr]
            msgs.append(f"PAPER SELL {pos['symbol']} - {reason}\n"
                        f"{change * 100:+.1f}%  ({proceeds - pos['cost']:+.3f}$)")
    return msgs


async def tick(context: ContextTypes.DEFAULT_TYPE):
    if not STATE["owner"]:
        return
    async with httpx.AsyncClient() as client:
        msgs = await check_positions(client)
        if STATE["auto"]:
            msgs += await scan_and_buy(client)
    save(STATE)
    for m in msgs:
        await context.bot.send_message(STATE["owner"], m, disable_web_page_preview=True)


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
        "Memecoin PAPER trading bot (fake money, no wallet).\n\n"
        "/auto - turn auto-trading on/off\n"
        "/scan - scan once now\n"
        "/portfolio - cash + open positions\n"
        "/history - closed trades\n"
        "/reset - restart with $2 fake balance\n\n"
        "Tip: turn on /auto and let it run for a few days before judging it.")


@owner_only
async def auto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    STATE["auto"] = not STATE["auto"]
    save(STATE)
    await update.message.reply_text(f"Auto-trading: {'ON' if STATE['auto'] else 'OFF'}")


@owner_only
async def scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Scanning...")
    async with httpx.AsyncClient() as client:
        msgs = await scan_and_buy(client)
    save(STATE)
    await update.message.reply_text("\n\n".join(msgs) if msgs else "Nothing passed the filters.",
                                    disable_web_page_preview=True)


@owner_only
async def portfolio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines, total = [], STATE["cash"]
    if STATE["open"]:
        async with httpx.AsyncClient() as client:
            pairs = await pairs_for(client, list(STATE["open"].keys()))
        for addr, pos in STATE["open"].items():
            p = pairs.get(addr)
            price = float(p["priceUsd"]) if p and p.get("priceUsd") else 0
            val = pos["qty"] * price * (1 - FEE)
            total += val
            lines.append(f"{pos['symbol']}: ${val:.3f} ({val / pos['cost'] - 1:+.0%})")
    await update.message.reply_text(
        f"Cash: ${STATE['cash']:.3f}\n" + ("\n".join(lines) or "No open positions") +
        f"\n\nTotal: ${total:.3f} (started ${START_BALANCE:.2f})")


@owner_only
async def history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    c = STATE["closed"][-15:]
    if not c:
        await update.message.reply_text("No closed trades yet.")
        return
    wins = sum(1 for t in STATE["closed"] if t["pnl"] > 0)
    lines = [f"{t['symbol']}: {t['pct']:+.0f}% ({t['reason']})" for t in c]
    await update.message.reply_text(
        f"Win rate: {wins}/{len(STATE['closed'])}\n\n" + "\n".join(lines))


@owner_only
async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    owner = STATE["owner"]
    STATE.clear()
    STATE.update(fresh_state())
    STATE["owner"] = owner
    save(STATE)
    await update.message.reply_text("Reset. Fake balance is $2.00 again.")


def main():
    app = Application.builder().token(TOKEN).build()
    for name, fn in [("start", start), ("auto", auto), ("scan", scan),
                     ("portfolio", portfolio), ("history", history), ("reset", reset)]:
        app.add_handler(CommandHandler(name, fn))
    app.job_queue.run_repeating(tick, interval=CHECK_EVERY, first=10)
    app.run_polling()


if __name__ == "__main__":
    main()
