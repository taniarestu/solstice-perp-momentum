#!/usr/bin/env python3
"""Solstice Perp Momentum - live bot for predicted-perps-week-01 (make.fun).

Multi-symbol momentum long/short on Hyperliquid perps via predicted.gg.
Signals are seeded from Hyperliquid public hourly candles so the bot can
trade from the first cycle; prices/funding also come from Hyperliquid's
public API. Orders go to predicted.gg (asset_class=crypto, market, gtc),
tagged client_order_id=mf1.<commit8>.<n>.

Risk frame (MPPM gamma=10 punishes big down days):
  - gross target 250% of equity across the 4-5 strongest trends,
    per-symbol cap 90% of equity, per-order tranche cap min(25% of
    equity, $24,000); sell quantities are floored to the instrument
    qty increment (live /v1/instruments, static fallback), and closing
    a position is split into $24,000 tranches with the final piece
    sent at the exact held quantity
  - daily UTC lock: +3% day -> flatten and stop for the day
  - trailing lock: peak >= +2% then give back 0.8 points -> flatten
  - hard stop: -2.5% day -> flatten and stop for the day
  - rotation every 4h, earlier only on a clear signal flip
  - extreme funding against a position blocks/reduces that entry
  - flat and stopped before the window closes (2 Jan 23:00 UTC)

Usage:
  COMMIT8=<8 hex of submitted commit> python3 bot.py
  python3 bot.py --dry-run     # public data only, prints signals/plan
  python3 bot.py --selftest    # offline checks, no network

Key: CT_API_KEY / PREDICTED_API_KEY env, or JSON file PREDICTED_KEY_FILE
(default ~/.private/predicted-perps-week01.json, field "api_key").
The key is never printed or logged. Kill switch: ~/.private/solstice.kill
(flatten everything, then stop). State: ~/.private/solstice-state.json.
Log: ~/.private/solstice.log plus stdout. Python 3 stdlib only.
"""

import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASES = ["BTC", "ETH", "SOL", "DOGE", "HYPE", "NEAR", "UNI", "XRP", "ZEC"]
SYMBOLS = [f"{b}-PERP.HYPERLIQUID" for b in BASES]
API_BASE = os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL") or "https://api.predicted.gg"
HL_INFO = "https://api.hyperliquid.xyz/info"
PRIVATE = Path.home() / ".private"
STATE_FILE = Path(os.environ.get("SOLSTICE_STATE_FILE", PRIVATE / "solstice-state.json"))
LOG_FILE = Path(os.environ.get("SOLSTICE_LOG_FILE", PRIVATE / "solstice.log"))
KILL_FILE = Path(os.environ.get("SOLSTICE_KILL_FILE", PRIVATE / "solstice.kill"))
KEY_FILE = Path(os.environ.get("PREDICTED_KEY_FILE", PRIVATE / "predicted-perps-week01.json"))

GROSS_PCT = float(os.environ.get("GROSS_PCT", "250"))          # % of equity
MAX_SYMBOLS = 5
MIN_SYMBOLS = 4
PER_SYMBOL_CAP = 0.90                                          # fraction of equity (<< 3x)
TRANCHE_CAP = 0.25                                             # fraction of equity per order
TRANCHE_MAX_USD = 24_000.0                                     # hard per-order cap (size_cap)
# Fallback qty increments if /v1/instruments is unavailable or silent.
FALLBACK_INCREMENTS = {"BTC": 0.00001, "ETH": 0.0001, "SOL": 0.01, "DOGE": 1.0,
                       "HYPE": 0.01, "NEAR": 0.1, "UNI": 0.1, "XRP": 1.0, "ZEC": 0.01}
MIN_SCORE = 0.35                                               # |z| needed to enter
FLIP_SCORE = 0.60                                              # opposite |z| forces early rotation
FUNDING_EXTREME = 0.0005                                       # 0.05%/hour against us
POLL_SEC = max(15, int(os.environ.get("POLL_SEC", "60")))
ROTATE_SEC = 4 * 3600
DAY_LOCK_PCT = 3.0
TRAIL_ARM_PCT = 2.0
TRAIL_GIVEBACK = 0.8
DAY_STOP_PCT = -2.5
END_UTC = datetime(2027, 1, 2, 23, 0, tzinfo=timezone.utc)
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


def log(msg):
    line = f"[{datetime.now(timezone.utc).isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    try:
        PRIVATE.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def http_json(url, payload=None, headers=None, timeout=20):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    req.add_header("accept", "application/json")
    if data:
        req.add_header("content-type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode() or "{}")


# ---------- Hyperliquid public data ----------

def hl_mids():
    raw = http_json(HL_INFO, {"type": "allMids"})
    return {b: float(raw[b]) for b in BASES if b in raw and float(raw[b]) > 0}


def hl_candles(coin, hours=30):
    now_ms = int(time.time() * 1000)
    raw = http_json(HL_INFO, {"type": "candleSnapshot", "req": {
        "coin": coin, "interval": "1h",
        "startTime": now_ms - hours * 3600_000, "endTime": now_ms}})
    closes = [float(c["c"]) for c in raw if float(c.get("c", 0)) > 0]
    return closes


def hl_funding():
    raw = http_json(HL_INFO, {"type": "metaAndAssetCtxs"})
    meta, ctxs = raw[0], raw[1]
    out = {}
    for asset, ctx in zip(meta.get("universe", []), ctxs):
        if asset.get("name") in BASES:
            try:
                out[asset["name"]] = float(ctx.get("funding", 0))
            except (TypeError, ValueError):
                pass
    return out


# ---------- signal ----------

def trend_score(closes):
    """Vol-normalised 4h+24h momentum z-score; needs >= 25 hourly closes."""
    if len(closes) < 25:
        return None
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - 24, len(closes))]
    mean = sum(rets) / len(rets)
    vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
    vol = max(vol, 0.0015)  # floor: avoid exploding z in dead markets
    z4 = math.log(closes[-1] / closes[-5]) / (vol * 2.0)
    z24 = math.log(closes[-1] / closes[-25]) / (vol * math.sqrt(24))
    return 0.55 * z4 + 0.45 * z24


def pick_targets(scores, funding, equity):
    """Signed target notional per symbol for the strongest trends."""
    ranked = sorted(((s, v) for s, v in scores.items() if v is not None and abs(v) >= MIN_SCORE),
                    key=lambda kv: -abs(kv[1]))[:MAX_SYMBOLS]
    if len(ranked) < MIN_SYMBOLS:  # keep the book diversified even if weak
        extra = sorted(((s, v) for s, v in scores.items()
                        if v is not None and s not in dict(ranked) and abs(v) >= 0.15),
                       key=lambda kv: -abs(kv[1]))
        ranked += extra[:MIN_SYMBOLS - len(ranked)]
    gross = equity * GROSS_PCT / 100.0
    weight_sum = sum(abs(v) for _, v in ranked) or 1.0
    targets = {}
    for sym, score in ranked:
        base = sym.split("-")[0]
        direction = 1 if score > 0 else -1
        notional = min(gross * abs(score) / weight_sum, equity * PER_SYMBOL_CAP)
        fund = funding.get(base, 0.0)
        if fund * direction > FUNDING_EXTREME:
            notional *= 0.35  # paying extreme funding: shrink hard
            log(f"funding extreme {sym} {fund:.5f}/h against dir {direction:+d}: size cut")
        targets[sym] = direction * notional
    return targets


def day_action(day_pct, peak_pct):
    """Daily lock decision: 'lock', 'trail', 'stop' or None."""
    if day_pct >= DAY_LOCK_PCT:
        return "lock"
    if day_pct <= DAY_STOP_PCT:
        return "stop"
    if peak_pct >= TRAIL_ARM_PCT and day_pct <= peak_pct - TRAIL_GIVEBACK:
        return "trail"
    return None


# ---------- tranche / increment sizing ----------

def tranche_usd(equity):
    """Per-order cap: 25% of equity, never above the $24,000 size cap."""
    return min(equity * TRANCHE_CAP, TRANCHE_MAX_USD)


def floor_to_increment(qty, increment):
    """Largest multiple of increment that does not exceed qty."""
    if not increment or increment <= 0:
        return qty
    return math.floor(qty / increment + 1e-7) * increment


def sell_qty_for_notional(notional, price, increment):
    """Sell qty for a notional, floored to the qty increment."""
    if price <= 0:
        return 0.0
    return floor_to_increment(notional / price, increment)


def parse_instruments(payload):
    """Map our perp symbols to qty increments from /v1/instruments.

    Accepts a bare list or an items/instruments/data wrapper; the
    increment may arrive as increment, step, or qty_increment.
    """
    items = payload
    if isinstance(payload, dict):
        for field in ("items", "instruments", "data", "results"):
            if isinstance(payload.get(field), list):
                items = payload[field]
                break
        else:
            items = []
    out = {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol") or item.get("name") or item.get("id") or "")
        if symbol in BASES:
            symbol = f"{symbol}-PERP.HYPERLIQUID"
        if symbol not in SYMBOLS:
            continue
        for field in ("increment", "step", "qty_increment",
                      "quantity_increment", "step_size", "lot_size"):
            try:
                value = float(item.get(field))
            except (TypeError, ValueError):
                continue
            if value > 0:
                out[symbol] = value
                break
    return out


# ---------- persistent state ----------

def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state):
    PRIVATE.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(STATE_FILE)


# ---------- predicted.gg client ----------

class Desk:
    def __init__(self, commit8, state):
        self.commit8 = commit8
        self.state = state
        key = os.environ.get("CT_API_KEY") or os.environ.get("PREDICTED_API_KEY")
        if not key:
            doc = json.loads(KEY_FILE.read_text())
            key = doc.get("api_key") or doc.get("key") or doc.get("token")
        if not key:
            raise SystemExit("no API key: set CT_API_KEY or PREDICTED_KEY_FILE")
        self._key = key  # never logged
        self.increments = {f"{b}-PERP.HYPERLIQUID": FALLBACK_INCREMENTS[b] for b in BASES}
        self.fetch_increments()

    def _call(self, path, payload=None):
        return http_json(API_BASE.rstrip("/") + path, payload,
                         headers={"authorization": f"Bearer {self._key}"}, timeout=30)

    def fetch_increments(self):
        """Live qty increments; static fallback stays where the API is silent."""
        try:
            live = parse_instruments(self._call("/v1/instruments?asset_class=crypto"))
        except Exception as err:  # fallback table already loaded
            log(f"instruments fetch failed, using fallback increments: {err}")
            return
        self.increments.update(live)
        log("qty increments " + " ".join(
            f"{s.split('-')[0]}:{self.increments[s]:g}" for s in SYMBOLS))

    def increment(self, symbol):
        return self.increments.get(symbol) or FALLBACK_INCREMENTS[symbol.split("-")[0]]

    def equity(self):
        return float(self._call("/v1/account").get("equity") or 0)

    def positions(self):
        items = self._call("/v1/positions").get("items") or []
        return {str(p["symbol"]): (float(p.get("qty") or 0), str(p.get("qty") or "0"))
                for p in items if float(p.get("qty") or 0) != 0}

    def order(self, symbol, side, notional=None, qty_text=None):
        """One logical order; retries reuse the same client_order_id."""
        counter = max(int(time.time()), int(self.state.get("counter", 0)) + 1)
        self.state["counter"] = counter
        save_state(self.state)
        cid = f"mf1.{self.commit8}.{counter}"
        body = {"client_order_id": cid, "symbol": symbol, "asset_class": "crypto",
                "side": side, "type": "market", "time_in_force": "gtc"}
        if side == "buy":
            body["notional"] = f"{min(notional, TRANCHE_MAX_USD):.2f}"
        else:
            body["qty"] = qty_text
        last_err = None
        for attempt in range(5):
            try:
                resp = self._call("/v1/orders", body)
                oid = (resp.get("receipt") or {}).get("order_id") or (resp.get("order") or {}).get("id", "")
                log(f"order {side} {symbol} "
                    f"{('$' + body['notional']) if side == 'buy' else ('qty ' + qty_text)} "
                    f"id={cid} order={oid}")
                return True
            except urllib.error.HTTPError as err:
                detail = err.read().decode(errors="replace")[:300]
                if err.code == 429:
                    wait = float(err.headers.get("Retry-After") or 5)
                    log(f"429 {symbol}: wait {wait:.0f}s, retry same id {cid}")
                    time.sleep(min(wait, 120))
                    last_err = err
                    continue
                if 400 <= err.code < 500:
                    log(f"order refused {side} {symbol} HTTP {err.code}: {detail}")
                    return False
                last_err = err
            except (urllib.error.URLError, TimeoutError, OSError) as err:
                last_err = err
            time.sleep(2 ** attempt)
        log(f"order failed {side} {symbol} id={cid}: {last_err}")
        return False


def qty_text(qty):
    return f"{qty:.10f}".rstrip("0").rstrip(".") or "0"


def close_sell_qty_text(qty, qty_raw, price, increment, cap=TRANCHE_MAX_USD):
    """One closing tranche for a long: $cap floored to increment, or the
    exact held qty once the remainder fits in a single tranche."""
    if qty * price <= cap:
        return qty_raw.lstrip("-")
    return qty_text(sell_qty_for_notional(cap, price, increment))


def flatten(desk, prices):
    # Enough rounds for a 90%-of-equity position at $24,000 per order;
    # each round re-reads positions, so tranches follow confirmed fills.
    for _ in range(12):
        pos = desk.positions()
        if not pos:
            log("flat confirmed")
            return True
        for sym, (qty, qty_raw) in pos.items():
            price = prices.get(sym.split("-")[0])
            if not price:
                log(f"flatten {sym}: no price, tranche deferred")
                continue
            if qty > 0:
                desk.order(sym, "sell", qty_text=close_sell_qty_text(
                    qty, qty_raw, price, desk.increment(sym)))
            else:
                desk.order(sym, "buy", notional=min(abs(qty) * price, TRANCHE_MAX_USD))
        time.sleep(3)
    log("flatten incomplete after 12 rounds")
    return False


def move_toward(desk, sym, target, qty, qty_raw, price, equity):
    """One tranche-capped step from current signed qty to target notional."""
    current = qty * price
    delta = target - current
    if abs(delta) < max(equity * 0.04, 250) and not (target == 0 and qty != 0):
        return
    tranche = tranche_usd(equity)
    if qty != 0 and target != 0 and (qty > 0) != (target > 0):
        target = 0.0  # flip: close first (in tranches), open the other side later
        delta = -current
    if delta > 0:  # buy: open/add long, or cover short (one tranche)
        desk.order(sym, "buy", notional=min(delta, tranche))
    elif delta < 0:  # sell: open/add short, or reduce/close long
        if target == 0 and qty > 0:
            text = close_sell_qty_text(qty, qty_raw, price, desk.increment(sym), tranche)
        else:
            text = qty_text(sell_qty_for_notional(
                min(abs(delta), tranche), price, desk.increment(sym)))
        if float(text) <= 0:
            log(f"sell {sym} skipped: tranche below one qty increment")
            return
        desk.order(sym, "sell", qty_text=text)


# ---------- market snapshot (cached candles/funding) ----------

class Market:
    def __init__(self):
        self.candles, self.funding, self.fetched = {}, {}, 0.0

    def refresh(self, force=False):
        prices = hl_mids()
        if force or time.time() - self.fetched > 600:
            for base in BASES:
                try:
                    self.candles[base] = hl_candles(base)
                except Exception as err:  # keep stale candles, log and move on
                    log(f"candles {base} failed: {err}")
            try:
                self.funding = hl_funding()
            except Exception as err:
                log(f"funding failed: {err}")
            self.fetched = time.time()
        scores = {f"{b}-PERP.HYPERLIQUID": trend_score(self.candles.get(b, [])) for b in BASES}
        return prices, scores, self.funding


def cycle(desk, market, state):
    now = datetime.now(timezone.utc)
    prices, scores, funding = market.refresh()
    equity = desk.equity()
    if equity <= 0:
        log("equity unavailable, cycle skipped")
        return True
    day = now.strftime("%Y-%m-%d")
    if state.get("day") != day:
        state.update(day=day, day_start=equity, peak_pct=0.0, locked=False, targets={}, rotated=0)
        log(f"new UTC day {day}: start equity ${equity:,.0f}")
    day_pct = (equity / state["day_start"] - 1) * 100
    state["peak_pct"] = max(state.get("peak_pct", 0.0), day_pct)
    save_state(state)
    log(f"equity ${equity:,.0f} day {day_pct:+.2f}% peak {state['peak_pct']:+.2f}% "
        f"scores " + " ".join(f"{s.split('-')[0]}:{v:+.2f}" for s, v in scores.items() if v is not None))

    if KILL_FILE.exists() or now >= END_UTC:
        log("kill switch / window end: flatten and stop")
        flatten(desk, prices)
        return False
    action = day_action(day_pct, state["peak_pct"])
    if action and not state.get("locked"):
        log(f"daily {action} at {day_pct:+.2f}%: flatten, done for today")
        flatten(desk, prices)
        state["locked"] = True
        save_state(state)
        return True
    if state.get("locked"):
        return True

    pos = desk.positions()
    held = {s for s, (q, _) in pos.items() if q != 0}
    flipped = any(scores.get(s) is not None and abs(scores[s]) >= FLIP_SCORE
                  and (scores[s] > 0) != (pos[s][0] > 0) for s in held)
    if flipped or time.time() - state.get("rotated", 0) > ROTATE_SEC or not state.get("targets"):
        state["targets"] = pick_targets(scores, funding, equity)
        state["rotated"] = time.time()
        save_state(state)
        log("targets " + ", ".join(f"{s.split('-')[0]} ${v:+,.0f}" for s, v in state["targets"].items()))
    targets = state["targets"]
    for sym in sorted(set(targets) | held):
        price = prices.get(sym.split("-")[0])
        if not price:
            continue
        qty, qty_raw = pos.get(sym, (0.0, "0"))
        move_toward(desk, sym, targets.get(sym, 0.0), qty, qty_raw, price, equity)
    return True


def dry_run():
    market = Market()
    prices, scores, funding = market.refresh(force=True)
    equity = float(os.environ.get("DRY_EQUITY", "100000"))
    print(f"dry-run equity ${equity:,.0f} gross {GROSS_PCT:.0f}% (no orders sent)")
    for base in BASES:
        sym = f"{base}-PERP.HYPERLIQUID"
        score = scores.get(sym)
        print(f"  {base:5s} mid {prices.get(base, float('nan')):>12.4f} "
              f"score {score:+.3f}" if score is not None else f"  {base:5s} no score",
              f"funding {funding.get(base, 0):+.5f}/h")
    targets = pick_targets(scores, funding, equity)
    gross = sum(abs(v) for v in targets.values())
    print("plan: " + ", ".join(f"{s} {'LONG' if v > 0 else 'SHORT'} ${abs(v):,.0f}"
                               for s, v in targets.items()))
    print(f"gross ${gross:,.0f} = {gross / equity * 100:.0f}% of equity, "
          f"first tranche per symbol capped at ${tranche_usd(equity):,.0f}")


def selftest():
    up = [100 * (1.004 ** i) for i in range(30)]
    down = [100 * (0.996 ** i) for i in range(30)]
    flat = [100.0] * 30
    assert trend_score(up) > 0.5 and trend_score(down) < -0.5
    assert abs(trend_score(flat)) < 0.01 and trend_score(up[:10]) is None
    scores = {f"{b}-PERP.HYPERLIQUID": v for b, v in
              zip(BASES, [2.0, -1.5, 1.0, 0.2, -0.8, 0.1, 0.05, -0.4, 0.3])}
    targets = pick_targets(scores, {}, 100_000)
    assert 4 <= len(targets) <= 5
    assert targets["BTC-PERP.HYPERLIQUID"] > 0 and targets["ETH-PERP.HYPERLIQUID"] < 0
    assert all(abs(v) <= 100_000 * PER_SYMBOL_CAP for v in targets.values())
    assert sum(abs(v) for v in targets.values()) <= 100_000 * GROSS_PCT / 100 + 1
    cut = pick_targets(scores, {"BTC": 0.001}, 100_000)
    assert cut["BTC-PERP.HYPERLIQUID"] < targets["BTC-PERP.HYPERLIQUID"]
    assert day_action(3.0, 3.0) == "lock" and day_action(-2.5, 0) == "stop"
    assert day_action(1.2, 2.0) == "trail" and day_action(1.5, 2.0) is None
    assert day_action(0.5, 1.0) is None and qty_text(1.500000) == "1.5"
    # tranche cap: 25% of equity, hard-capped at $24,000
    assert tranche_usd(100_000) == 24_000 and tranche_usd(50_000) == 12_500
    # sell qty floored to increment (the live rejections: DOGE/XRP 1,
    # HYPE 0.01, NEAR 0.1), never above the tranche notional
    assert sell_qty_for_notional(24_000, 0.1234, 1.0) == 194_489
    assert qty_text(sell_qty_for_notional(24_000, 2.3456, 1.0)) == "10231"
    assert qty_text(sell_qty_for_notional(24_000, 35.678, 0.01)) == "672.68"
    assert qty_text(sell_qty_for_notional(24_000, 1.2345, 0.1)) == "19441"
    assert qty_text(sell_qty_for_notional(24_000, 90_000, 0.00001)) == "0.26666"
    for price, inc in [(0.1234, 1.0), (35.678, 0.01), (90_000, 0.00001), (3_000, 0.0001)]:
        q = sell_qty_for_notional(24_000, price, inc)
        assert q * price <= 24_000 and abs(q / inc - round(q / inc)) < 1e-6
    assert sell_qty_for_notional(100, 90_000, 0.01) == 0  # below one increment
    # closing a long: $24,000 tranches, final piece exact held qty
    assert close_sell_qty_text(1.0, "1", 90_000, 0.00001) == "0.26666"
    assert close_sell_qty_text(0.2, "0.2", 90_000, 0.00001) == "0.2"
    assert close_sell_qty_text(500_000, "500000", 0.1234, 1.0) == "194489"
    # instruments parsing: wrapper + increment/step/qty_increment fields
    parsed = parse_instruments({"items": [
        {"symbol": "DOGE-PERP.HYPERLIQUID", "increment": "1"},
        {"symbol": "HYPE-PERP.HYPERLIQUID", "step": 0.01},
        {"symbol": "NEAR-PERP.HYPERLIQUID", "qty_increment": "0.1"},
        {"symbol": "BTC-PERP.HYPERLIQUID", "increment": 0},
        {"symbol": "OTHER-PERP.HYPERLIQUID", "increment": 1}]})
    assert parsed == {"DOGE-PERP.HYPERLIQUID": 1.0, "HYPE-PERP.HYPERLIQUID": 0.01,
                      "NEAR-PERP.HYPERLIQUID": 0.1}
    assert parse_instruments([{"symbol": "XRP", "step": "1"}]) == {"XRP-PERP.HYPERLIQUID": 1.0}
    assert parse_instruments({"nope": []}) == {}
    print("selftest OK: score, sizing, funding cut, lock/stop/trailing, "
          "tranche cap, increment rounding, closing tranches, instruments parse")


def main():
    if "--selftest" in sys.argv:
        return selftest()
    if "--dry-run" in sys.argv:
        return dry_run()
    commit8 = (os.environ.get("COMMIT8") or os.environ.get("RACE_COMMIT8") or "").lower()
    if not COMMIT8_RE.match(commit8):
        raise SystemExit("COMMIT8 must be exactly 8 hex chars of the submitted commit")
    state = load_state()
    desk = Desk(commit8, state)
    market = Market()
    log(f"Solstice Perp Momentum start commit8={commit8} gross={GROSS_PCT:.0f}% poll={POLL_SEC}s")
    while True:
        try:
            if not cycle(desk, market, state):
                break
        except Exception as err:
            log(f"cycle error: {err}")
        time.sleep(POLL_SEC)
    log("stopped")


if __name__ == "__main__":
    main()
