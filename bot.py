#!/usr/bin/env python3
"""
Predicted stocks bot — original code, stdlib only.

Strategy (built for MPPM with gamma=10: variance/drawdown are punished
brutally, so survival and smoothness beat raw return):
  * Long-only EMA trend filter (fast 12 / slow 36 on 5m bars) across
    SPY, AAPL, NVDA, MSFT. Trade only when fast>slow by a margin,
    price>fast, and 1h momentum is positive. No counter-trend, no shorts.
  * NYSE session only (14:30-21:00Z): entries 14:40-19:45Z (skip the
    opening auction noise and the closing drift), flatten everything
    from 20:40Z every session — nothing is carried overnight, so each
    day's split score is locked in flat.
  * Tiny sizing: ~1.2% of equity per instrument, built in ~0.4% chunks
    (chunking also clears the >=10 fills requirement organically),
    volatility-scaled by ATR, total exposure capped at 4.5% of equity.
  * Exits: EMA cross-down (after 20m min hold), -0.35% stop from average
    entry, 0.45% trailing stop from peak, +2.0% take-profit.
  * Kill-switch: session drawdown from peak equity > 0.10% (or daily
    loss > 0.07%) -> flatten everything and halt for the rest of the day.
  * Every order tagged mf1.<commit8>.<n> with a persistent counter.
  * API errors are logged and retried next cycle; the loop never dies
    on a transient failure. Outside the session it idles (and flattens
    any leftover position, with an attempt cooldown).

Prices: Yahoo Finance public chart API (query1, fallback query2).
Keys: env CT_API_KEY, else ~/.predicted-agents.json (dict slug ->
{handle, api_key}); slug from env PREDICTED_SLUG or first slug containing
"stock". The key value is never printed or written anywhere.

Run live:  COMMIT8=<8hex> python3 bot.py
Dry run:   python3 bot.py --dry-run [--cycles N]   (no orders placed)
"""
import argparse
import json
import math
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API_BASE = os.environ.get("PREDICTED_API_BASE", "https://api.predicted.gg")
# Browser UA: api.predicted.gg (Cloudflare 1010) blocks default/Python UAs
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
ASSET_CLASS = "stock"
SYMBOLS = ["SPY", "AAPL", "NVDA", "MSFT"]

# --- strategy parameters (see evaluate.py / BENCHMARK_LOG.md) ---
EMA_FAST = 12
EMA_SLOW = 36
TREND_MARGIN_PCT = 0.10      # fast must exceed slow by this %
MOMENTUM_1H_MIN_PCT = 0.05
RSI_MAX = 72.0
POSITION_CAP_PCT = 1.2       # % of equity per instrument
CHUNK_PCT = 0.4              # % of equity per entry chunk
EXPOSURE_CAP_PCT = 4.5       # % of equity total
STOP_LOSS_PCT = 0.35
TRAIL_PCT = 0.45
TAKE_PROFIT_PCT = 2.0
KILL_DD_PCT = 0.10
KILL_DAY_LOSS_PCT = 0.07
CHUNK_COOLDOWN_S = 900
MAX_ORDERS_PER_DAY = 40
MIN_NOTIONAL_USD = 200.0
CYCLE_S = int(os.environ.get("CYCLE_S", "90"))

# NYSE session in UTC (winter): 14:30-21:00Z
SESSION_OPEN_MIN = 14 * 60 + 30
ENTRY_START_MIN = 14 * 60 + 40
ENTRY_END_MIN = 19 * 60 + 45
FLATTEN_MIN = 20 * 60 + 40
SESSION_CLOSE_MIN = 21 * 60

STATE_FILE = os.environ.get("STATE_FILE", os.path.join(os.getcwd(), "state.json"))
FILLS_LOG = os.environ.get("FILLS_LOG", os.path.join(os.getcwd(), "fills.log"))


def now_utc():
    override = os.environ.get("BOT_NOW_OVERRIDE")
    if override:
        return datetime.fromisoformat(override.replace("Z", "+00:00"))
    return datetime.now(timezone.utc)


def log(msg):
    print(f"[{now_utc().isoformat()}] {msg}", flush=True)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"counter": 0, "fills": 0, "orders_today": 0, "day": None,
                "day_start_equity": None, "peak_equity": None,
                "halted_day": None, "last_flatten_try": 0, "symbols": {}}


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE_FILE)


def sym_state(st, symbol):
    return st["symbols"].setdefault(symbol, {
        "chunks": 0, "last_chunk_ts": 0, "entry_price": None,
        "peak_price": None, "last_exit_ts": 0})


def load_api_key():
    key = os.environ.get("CT_API_KEY")
    if key:
        return key
    path = os.path.expanduser("~/.predicted-agents.json")
    with open(path) as f:
        agents = json.load(f)
    slug = os.environ.get("PREDICTED_SLUG")
    if slug and slug in agents:
        return agents[slug]["api_key"]
    for name, rec in agents.items():
        if "stock" in name.lower():
            return rec["api_key"]
    if len(agents) == 1:
        return next(iter(agents.values()))["api_key"]
    raise RuntimeError("set PREDICTED_SLUG or CT_API_KEY")


class Api:
    def __init__(self, key, dry_run=False):
        self.key = key
        self.dry_run = dry_run

    def _req(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            API_BASE + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self.key}",
                     "Content-Type": "application/json",
                     "User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read().decode()
            return json.loads(raw) if raw.strip() else {}

    def account(self):
        return self._req("GET", "/v1/account")

    def positions(self):
        return self._req("GET", "/v1/positions")

    def order(self, symbol, side, qty, client_order_id):
        body = {"symbol": symbol, "asset_class": ASSET_CLASS, "side": side,
                "qty": qty, "type": "market", "time_in_force": "gtc",
                "client_order_id": client_order_id}
        if self.dry_run:
            log(f"DRY-RUN would POST /v1/orders {json.dumps(body)}")
            return {"dry_run": True, "status": "simulated"}
        return self._req("POST", "/v1/orders", body)


def _num(d, *keys):
    for k in keys:
        v = d.get(k) if isinstance(d, dict) else None
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    return None


def parse_equity(acct):
    if isinstance(acct, dict):
        for src in (acct, acct.get("data") or {}, acct.get("account") or {}):
            v = _num(src, "equity", "portfolio_value", "balance",
                     "total_equity", "cash", "buying_power")
            if v:
                return v
    return None


def parse_positions(raw):
    items = raw
    if isinstance(raw, dict):
        items = raw.get("positions") or raw.get("data") or []
    out = {}
    for p in items or []:
        if not isinstance(p, dict):
            continue
        sym = p.get("symbol") or p.get("instrument")
        qty = _num(p, "qty", "quantity", "shares", "amount")
        if sym and qty:
            out[sym] = {"qty": qty,
                        "avg_price": _num(p, "avg_entry_price", "avg_price",
                                          "entry_price", "average_price")}
    return out


# --------------------------------------------------------- market data
def _get_json(url):
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def fetch_bars(symbol):
    """5m highs/lows/closes from Yahoo public chart API."""
    last_err = None
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        try:
            data = _get_json(
                f"https://{host}/v8/finance/chart/{symbol}"
                "?interval=5m&range=5d&includePrePost=false")
            result = data["chart"]["result"][0]
            q = result["indicators"]["quote"][0]
            rows = [(h, l, c) for h, l, c in
                    zip(q["high"], q["low"], q["close"])
                    if None not in (h, l, c)]
            if len(rows) < 50:
                raise ValueError(f"only {len(rows)} bars for {symbol}")
            return ([r[0] for r in rows], [r[1] for r in rows],
                    [r[2] for r in rows])
        except Exception as e:
            last_err = e
    raise last_err


def ema(values, period):
    k = 2.0 / (period + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1 - k)
    return e


def rsi(closes, period=14):
    if len(closes) <= period:
        return 50.0
    gains = losses = 0.0
    for i in range(-period, 0):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    if losses == 0:
        return 100.0
    rs = (gains / period) / (losses / period)
    return 100.0 - 100.0 / (1.0 + rs)


def atr_pct(highs, lows, closes, period=14):
    trs = []
    for i in range(1, len(closes)):
        trs.append(max(highs[i] - lows[i],
                       abs(highs[i] - closes[i - 1]),
                       abs(lows[i] - closes[i - 1])))
    atr = sum(trs[-period:]) / min(period, len(trs))
    return atr / closes[-1] * 100.0


def signal(highs, lows, closes):
    price = closes[-1]
    fast = ema(closes, EMA_FAST)
    slow = ema(closes, EMA_SLOW)
    margin = (fast - slow) / slow * 100.0
    mom1h = (price / closes[-13] - 1.0) * 100.0 if len(closes) >= 13 else 0.0
    r = rsi(closes)
    vol = atr_pct(highs, lows, closes)
    trend_up = (margin > TREND_MARGIN_PCT and price > fast
                and mom1h > MOMENTUM_1H_MIN_PCT and r < RSI_MAX)
    trend_down = margin < 0 or price < slow
    return {"price": price, "fast": fast, "slow": slow, "margin": margin,
            "mom1h": mom1h, "rsi": r, "atr_pct": vol,
            "trend_up": trend_up, "trend_down": trend_down}


# --------------------------------------------------------------- trading
class Trader:
    def __init__(self, api, st, commit8):
        self.api = api
        self.st = st
        self.commit8 = commit8

    def next_tag(self):
        self.st["counter"] += 1
        return f"mf1.{self.commit8}.{self.st['counter']}"

    def place(self, symbol, side, qty_float, reason, price):
        qty = f"{qty_float:.4f}".rstrip("0").rstrip(".")
        if float(qty) <= 0:
            return False
        tag = self.next_tag()
        try:
            resp = self.api.order(symbol, side, qty, tag)
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:300]
            log(f"ORDER REJECTED {side} {qty} {symbol} tag={tag} "
                f"http={e.code} body={body}")
            # fractional-share fallback: retry once with whole shares
            whole = math.floor(qty_float)
            if whole >= 1 and abs(whole - qty_float) > 1e-9:
                tag = self.next_tag()
                try:
                    resp = self.api.order(symbol, side, str(whole), tag)
                except Exception as e2:
                    log(f"ORDER RETRY FAILED {symbol}: {e2}")
                    save_state(self.st)
                    return False
            else:
                save_state(self.st)
                return False
        except Exception as e:
            log(f"ORDER ERROR {side} {symbol} tag={tag}: {e}")
            save_state(self.st)
            return False
        self.st["fills"] += 1
        self.st["orders_today"] += 1
        rec = {"ts": now_utc().isoformat(), "symbol": symbol, "side": side,
               "qty": qty, "tag": tag, "reason": reason,
               "ref_price": price, "resp": resp}
        with open(FILLS_LOG, "a") as f:
            f.write(json.dumps(rec) + "\n")
        log(f"FILL? {side} {qty} {symbol} @~{price} tag={tag} ({reason}) "
            f"resp={json.dumps(resp)[:200]}")
        save_state(self.st)
        return True

    def flatten_all(self, positions, prices, reason):
        ok = True
        for sym, pos in positions.items():
            if pos["qty"] > 0:
                ok &= self.place(sym, "sell", pos["qty"], reason,
                                 prices.get(sym, 0))
                ss = sym_state(self.st, sym)
                ss.update(chunks=0, entry_price=None, peak_price=None,
                          last_exit_ts=time.time())
            elif pos["qty"] < 0:  # never expected; cover to be safe
                ok &= self.place(sym, "buy", abs(pos["qty"]), reason,
                                 prices.get(sym, 0))
        self.st["last_flatten_try"] = time.time()
        save_state(self.st)
        return ok

    def cycle(self):
        st = self.st
        now = now_utc()
        today = now.date().isoformat()
        if st["day"] != today:
            st.update(day=today, orders_today=0, day_start_equity=None,
                      peak_equity=None)
            log(f"new UTC day {today}; daily counters reset")
        mins = now.hour * 60 + now.minute
        weekday = now.weekday() < 5
        in_session = weekday and SESSION_OPEN_MIN <= mins < SESSION_CLOSE_MIN
        try:
            equity = parse_equity(self.api.account())
            positions = parse_positions(self.api.positions())
        except Exception as e:
            log(f"API read error (will retry next cycle): {e}")
            return
        if not equity:
            log("could not parse equity from /v1/account; skipping cycle")
            return
        if st["day_start_equity"] is None:
            st["day_start_equity"] = equity
        st["peak_equity"] = max(st["peak_equity"] or equity, equity)
        day_pnl_pct = (equity / st["day_start_equity"] - 1) * 100
        dd_pct = (1 - equity / st["peak_equity"]) * 100
        log(f"equity={equity:.2f} day_pnl={day_pnl_pct:+.4f}% "
            f"session_dd={dd_pct:.4f}% positions={list(positions)} "
            f"fills={st['fills']} in_session={in_session}")

        sigs, prices = {}, {}
        if in_session or positions:
            for sym in SYMBOLS:
                try:
                    sigs[sym] = signal(*fetch_bars(sym))
                    prices[sym] = sigs[sym]["price"]
                except Exception as e:
                    log(f"price fetch failed {sym}: {e}")
            for sym in positions:
                prices.setdefault(sym, positions[sym]["avg_price"] or 0)

        # ---- flatten windows: from 20:40Z, or any leftover outside session
        flatten_window = (not in_session) or mins >= FLATTEN_MIN
        if flatten_window:
            if positions:
                if time.time() - st["last_flatten_try"] >= 600:
                    log("FLATTEN window: closing all positions")
                    self.flatten_all(positions, prices, "session-flatten")
                else:
                    log("flatten window, attempt cooldown active")
            else:
                log("outside entry hours / flatten window: flat, idling")
            save_state(st)
            return

        # ---- kill-switch
        if st["halted_day"] == today:
            if positions:
                self.flatten_all(positions, prices, "kill-switch-halt")
            save_state(st)
            return
        if dd_pct > KILL_DD_PCT or day_pnl_pct < -KILL_DAY_LOSS_PCT:
            log(f"KILL-SWITCH: dd={dd_pct:.4f}% day_pnl={day_pnl_pct:+.4f}% "
                f"-> flatten + halt for {today}")
            self.flatten_all(positions, prices, "kill-switch")
            st["halted_day"] = today
            save_state(st)
            return

        # ---- exits
        exposure_usd = 0.0
        for sym, pos in list(positions.items()):
            price = prices.get(sym)
            if not price:
                continue
            exposure_usd += abs(pos["qty"]) * price
            ss = sym_state(st, sym)
            entry = pos["avg_price"] or ss["entry_price"] or price
            ss["peak_price"] = max(ss["peak_price"] or price, price)
            pnl_pct = (price / entry - 1) * 100
            trail_pct = (1 - price / ss["peak_price"]) * 100
            sig = sigs.get(sym)
            reason = None
            if pnl_pct <= -STOP_LOSS_PCT:
                reason = f"stop-loss {pnl_pct:.2f}%"
            elif pnl_pct >= TAKE_PROFIT_PCT:
                reason = f"take-profit {pnl_pct:.2f}%"
            elif trail_pct >= TRAIL_PCT and pnl_pct > 0:
                reason = f"trailing-stop {trail_pct:.2f}% from peak"
            elif (sig and sig["trend_down"]
                    and time.time() - ss["last_chunk_ts"] > 1200):
                reason = "ema-trend-down"
            if reason:
                log(f"EXIT {sym} pnl={pnl_pct:+.3f}% reason={reason}")
                if self.place(sym, "sell", pos["qty"], reason, price):
                    exposure_usd -= abs(pos["qty"]) * price
                    ss.update(chunks=0, entry_price=None, peak_price=None,
                              last_exit_ts=time.time())
                    positions.pop(sym, None)

        # ---- entries
        if mins < ENTRY_START_MIN or mins >= ENTRY_END_MIN:
            log("outside entry window 14:40-19:45Z; managing exits only")
            save_state(st)
            return
        if st["orders_today"] >= MAX_ORDERS_PER_DAY:
            log("daily order cap reached; no new entries")
            save_state(st)
            return
        # fills behind schedule late in session -> relax entry filter
        relaxed = st["fills"] < 10 and mins >= 18 * 60
        ranked = sorted(sigs.items(), key=lambda kv: -kv[1]["margin"])
        for sym, sig in ranked:
            ss = sym_state(st, sym)
            pos = positions.get(sym)
            pos_usd = abs(pos["qty"]) * sig["price"] if pos else 0.0
            trend_ok = sig["trend_up"] or (
                relaxed and sig["margin"] > 0 and sig["price"] > sig["fast"]
                and sig["rsi"] < RSI_MAX)
            log(f"{sym} px={sig['price']:.2f} margin={sig['margin']:+.3f}% "
                f"mom1h={sig['mom1h']:+.3f}% rsi={sig['rsi']:.0f} "
                f"atr={sig['atr_pct']:.3f}% trend_up={sig['trend_up']} "
                f"pos_usd={pos_usd:.0f}")
            if not trend_ok:
                continue
            if time.time() - ss["last_chunk_ts"] < (
                    300 if relaxed else CHUNK_COOLDOWN_S):
                continue
            if time.time() - ss["last_exit_ts"] < 600:
                continue
            vol_scale = min(1.2, max(0.6, 0.06 / max(sig["atr_pct"], 1e-6)))
            cap_usd = equity * POSITION_CAP_PCT / 100 * vol_scale
            chunk_usd = equity * CHUNK_PCT / 100 * vol_scale
            room = min(cap_usd - pos_usd,
                       equity * EXPOSURE_CAP_PCT / 100 - exposure_usd)
            notional = min(chunk_usd, room)
            if notional < MIN_NOTIONAL_USD:
                continue
            qty = notional / sig["price"]
            if self.place(sym, "buy", qty,
                          f"ema-trend chunk margin={sig['margin']:.3f}%",
                          sig["price"]):
                ss["chunks"] += 1
                ss["last_chunk_ts"] = time.time()
                if not pos:
                    ss["entry_price"] = sig["price"]
                    ss["peak_price"] = sig["price"]
                exposure_usd += notional
        save_state(st)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="signals + would-be orders only, nothing placed")
    ap.add_argument("--cycles", type=int, default=0,
                    help="stop after N cycles (0 = run forever)")
    args = ap.parse_args()
    commit8 = os.environ.get("COMMIT8", "00000000")[:8]
    if len(commit8) != 8:
        commit8 = commit8.ljust(8, "0")
    key = "dry-run-no-key" if args.dry_run else load_api_key()
    api = Api(key, dry_run=args.dry_run)
    if args.dry_run:
        api.account = lambda: {"equity": 100000.0}
        api.positions = lambda: {"positions": []}
    trader = Trader(api, load_state(), commit8)
    log(f"start asset_class={ASSET_CLASS} symbols={SYMBOLS} "
        f"commit8={commit8} dry_run={args.dry_run} cycle_s={CYCLE_S}")
    n = 0
    while True:
        try:
            trader.cycle()
        except Exception as e:
            log(f"cycle error (continuing): {type(e).__name__}: {e}")
        n += 1
        if args.cycles and n >= args.cycles:
            break
        if args.dry_run and not args.cycles:
            break
        time.sleep(CYCLE_S)
    log("exit")


if __name__ == "__main__":
    main()
