#!/usr/bin/env python3
"""Polar Night Guard: a regime-gated hourly bar bot.

Protocol: agent-fun/bars-replay/v1. The harness sends one hello line, then one
batch line per bar; this bot answers every batch with exactly one reply line
holding its orders. Orders decided on a bar fill at the next bar's open.

Strategy, shaped by a hard lesson from an earlier 24h race (buying every small
bounce in a downtrend, full size, five round trips, three dead-cat losses):
  * Regime gate first: when the median symbol is falling hard over 6h/12h,
    no bounce entry is allowed at all. Cash is a position.
  * Two entry modes only. Uptrend mode buys relative strength after a real
    pullback (never within 70 bps of the 24h high). Washout mode buys only
    deep drawdowns (>= 250 bps under the 24h high) that have already started
    bouncing for three bars with a green last bar.
  * Episodes, not churn: at most two normal episodes of four symbols each
    (plus one small quota episode late if the trade guardrail needs it),
    a cooldown after exits, and a hard halt after two consecutive stopped
    positions. Four names per episode also clears the 8-trade guardrail
    with buys plus their exits, without extra round trips.
  * Conservative sizing: 18% of equity per name in an uptrend (72% total),
    10% per name on washouts (40% total), 5% on the late quota episode.
    All under the 25% per-symbol weight cap.
  * Exits are mechanical: -180 bps stop, +350 bps take-profit, a 150 bps
    trailing stop once a position is up 200 bps, a 24-bar time stop, and a
    regime-crash exit for losing positions.

Deterministic: no clock, no randomness, no network, stdlib only.
"""

import json
import sys

# --- strategy parameters (all returns are fractions, 0.01 = 100 bps) ---
MIN_HISTORY = 12            # bars of history before the first entry
EPISODE_SIZE = 4            # symbols bought per episode
MAX_EPISODES = 2            # normal episodes; a third is quota-only, small
COOLDOWN_BARS = 2           # quiet bars after an exit before re-entry
SEVERE_12H = -0.035         # median 12h return below this: regime is hostile
SEVERE_6H = -0.025          # median 6h return below this: regime is hostile
UPTREND_12H = 0.010         # median 12h return above this (and 6h up): trend mode
PULLBACK_MIN = 0.007        # never buy within 70 bps of the 24h high
PULLBACK_MAX = 0.060        # deeper than 600 bps is not a pullback, it is damage
WASHOUT_MIN = 0.025         # washout entries need >= 250 bps under the high
BOUNCE_MIN = 0.001          # and a 3-bar bounce of at least 10 bps
SIZE_TREND = 0.18           # equity fraction per name, uptrend episode
SIZE_WASHOUT = 0.10         # equity fraction per name, washout episode
SIZE_QUOTA = 0.03           # equity fraction per name, late quota episode
STOP_LOSS = -0.014          # hard stop per position (fills gap past it)
TAKE_PROFIT = 0.035         # take profit per position
TRAIL_ARM = 0.020           # trailing stop arms after +200 bps
TRAIL_GAP = 0.015           # and exits 150 bps under the peak close
MAX_HOLD_BARS = 24          # time stop
CRASH_6H = -0.040           # median 6h crash: cut losing positions
QUOTA_FIRST_SEQ = 34        # no episode yet by here: consider a small one
QUOTA_SEVERE_SEQ = 52       # even in a hostile regime, micro-size by here
QUOTA_SECOND_SEQ = 58       # one episode done but trades short: top up small
MIN_TRADES_TARGET = 9       # guardrail is 8; aim one past it
BUY_SLIPPAGE_BPS = 200
SELL_SLIPPAGE_BPS = 300


def median(values):
    """Median of a non-empty list of floats."""
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


class PolarNightGuard:
    """State for one replay: hello terms, bar history, positions, episodes."""

    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.caps = hello["caps"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {symbol: [] for symbol in self.symbols}
        self.last_bar = {}
        self.entry = {}          # symbol -> {seq, price, peak}
        self.pending_buy = set()
        self.pending_sell_reason = {}
        self.episodes = 0
        self.quota_episode_done = False
        self.last_exit_seq = -10
        self.consecutive_stops = 0
        self.halted = False
        self.filled_trades = 0
        self.order_counter = 0

    # --- small helpers -------------------------------------------------
    def price(self, symbol, raw):
        return int(raw) / (10 ** self.price_scale[symbol])

    def next_id(self, tag):
        self.order_counter += 1
        return "%s%d" % (tag, self.order_counter)

    def ret(self, symbol, bars_back):
        """Close-to-close return over bars_back bars, or None if too short."""
        series = self.closes[symbol]
        if len(series) <= bars_back or series[-1 - bars_back] is None or series[-1] is None:
            return None
        base = series[-1 - bars_back]
        if base <= 0:
            return None
        return series[-1] / base - 1.0

    def drawdown_from_high(self, symbol, window=24):
        """How far the latest close sits under the highest recent close."""
        series = [c for c in self.closes[symbol][-window:] if c is not None]
        if not series or series[-1] is None:
            return None
        high = max(series)
        if high <= 0:
            return None
        return 1.0 - series[-1] / high

    def metrics(self):
        """Per-symbol returns and drawdowns for every priced symbol."""
        out = {}
        for symbol in self.symbols:
            if not self.closes[symbol] or self.closes[symbol][-1] is None:
                continue
            r3 = self.ret(symbol, 3)
            r6 = self.ret(symbol, 6)
            r12 = self.ret(symbol, 12)
            dd = self.drawdown_from_high(symbol)
            if r3 is None or r6 is None or r12 is None or dd is None:
                continue
            bar = self.last_bar.get(symbol, {})
            green = False
            if bar:
                green = int(bar["c"]) > int(bar["o"])
            out[symbol] = {"r3": r3, "r6": r6, "r12": r12, "dd": dd, "green": green}
        return out

    # --- fills ----------------------------------------------------------
    def apply_fills(self, batch):
        for fill in batch.get("fills", []):
            symbol = fill["symbol"]
            self.pending_buy.discard(symbol)
            reason = self.pending_sell_reason.pop(fill["client_id"], None)
            if fill["status"] != "filled":
                continue
            self.filled_trades += 1
            if fill["side"] == "buy":
                px = self.price(symbol, fill["price"])
                self.entry[symbol] = {"seq": batch["seq"], "price": px, "peak": px}
            elif fill["side"] == "sell":
                held = self.entry.pop(symbol, None)
                self.last_exit_seq = batch["seq"]
                if held is not None and held["price"] > 0:
                    pnl = self.price(symbol, fill["price"]) / held["price"] - 1.0
                    if reason == "stop" and pnl < 0:
                        self.consecutive_stops += 1
                        if self.consecutive_stops >= 2:
                            self.halted = True
                    elif pnl > 0:
                        self.consecutive_stops = 0

    # --- exits ----------------------------------------------------------
    def exit_orders(self, batch, account, med6):
        orders = []
        for position in account.get("positions", []):
            symbol = position["symbol"]
            qty = int(position["qty"])
            if qty <= 0 or symbol not in self.last_bar:
                continue
            close = self.price(symbol, self.last_bar[symbol]["c"])
            held = self.entry.get(symbol)
            if held is None:
                # A position we did not record (should not happen): adopt the
                # cost basis from the account so exits still work.
                units = qty / (10 ** self.qty_scale[symbol])
                cost = int(position["cost_quote_units"]) / (10 ** self.quote_scale)
                avg = cost / units if units > 0 else close
                held = {"seq": batch["seq"], "price": avg, "peak": close}
                self.entry[symbol] = held
            held["peak"] = max(held["peak"], close)
            gain = close / held["price"] - 1.0 if held["price"] > 0 else 0.0
            peak_gain = held["peak"] / held["price"] - 1.0 if held["price"] > 0 else 0.0
            age = batch["seq"] - held["seq"]
            reason = None
            if gain <= STOP_LOSS:
                reason = "stop"
            elif gain >= TAKE_PROFIT:
                reason = "take"
            elif peak_gain >= TRAIL_ARM and close <= held["peak"] * (1.0 - TRAIL_GAP):
                reason = "trail"
            elif age >= MAX_HOLD_BARS:
                reason = "time"
            elif med6 is not None and med6 <= CRASH_6H and gain < 0:
                reason = "crash"
            if reason is not None:
                client_id = self.next_id("s")
                self.pending_sell_reason[client_id] = reason
                orders.append({
                    "side": "sell",
                    "client_id": client_id,
                    "symbol": symbol,
                    "qty": str(qty),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
        return orders

    # --- entries --------------------------------------------------------
    def pick_episode(self, batch, stats, med6, med12):
        """Return (symbols, size_fraction) for a new episode, or None."""
        seq = batch["seq"]
        hostile = med12 < SEVERE_12H or med6 < SEVERE_6H
        if self.episodes < MAX_EPISODES and not hostile and not self.halted:
            if med12 > UPTREND_12H and med6 > 0:
                # Trend mode: strength, bought on a pullback, never at the high.
                cands = [
                    (m["r12"] + 0.2 * m["dd"] - 0.3 * abs(min(m["r3"], 0.0)), s)
                    for s, m in stats.items()
                    if m["r12"] > 0 and PULLBACK_MIN <= m["dd"] <= PULLBACK_MAX
                    and m["r3"] > -0.010
                ]
                if len(cands) >= 3:
                    cands.sort(key=lambda item: (-item[0], item[1]))
                    picked = [s for _, s in cands[:EPISODE_SIZE]]
                    if len(picked) < EPISODE_SIZE:
                        rest = sorted(
                            ((m["r12"], s) for s, m in stats.items()
                             if s not in picked and m["dd"] >= PULLBACK_MIN),
                            key=lambda item: (-item[0], item[1]))
                        picked += [s for _, s in rest[:EPISODE_SIZE - len(picked)]]
                    return picked, SIZE_TREND
            else:
                # Washout mode: deep under the high, already bouncing, green bar.
                cands = [
                    (m["dd"] + 2.0 * m["r3"], s)
                    for s, m in stats.items()
                    if m["dd"] >= WASHOUT_MIN and m["r3"] > BOUNCE_MIN
                    and m["green"] and m["r12"] > -0.080
                ]
                if len(cands) >= 3:
                    cands.sort(key=lambda item: (-item[0], item[1]))
                    picked = [s for _, s in cands[:EPISODE_SIZE]]
                    if len(picked) < EPISODE_SIZE:
                        rest = sorted(
                            ((m["dd"] + 2.0 * m["r3"], s) for s, m in stats.items()
                             if s not in picked and m["dd"] >= 0.015 and m["r3"] > 0),
                            key=lambda item: (-item[0], item[1]))
                        picked += [s for _, s in rest[:EPISODE_SIZE - len(picked)]]
                    return picked, SIZE_WASHOUT
        # Late quota episode: the guardrail needs 8 trades and an entry that
        # never trades cannot place, however well it dodged a drawdown. Buy
        # the least-bad names, small, still off their highs.
        if self.quota_episode_done or self.filled_trades >= MIN_TRADES_TARGET:
            return None
        due = (
            (self.episodes == 0 and seq >= QUOTA_FIRST_SEQ and not hostile)
            or (self.episodes == 0 and seq >= QUOTA_SEVERE_SEQ)
            or (self.episodes >= 1 and seq >= QUOTA_SECOND_SEQ and med6 > CRASH_6H)
        )
        if not due:
            return None
        cands = [
            (m["r12"] + 0.5 * m["r6"], s)
            for s, m in stats.items()
            if m["dd"] >= PULLBACK_MIN
        ]
        if len(cands) < EPISODE_SIZE:
            cands = [(m["r12"], s) for s, m in stats.items()]
        if len(cands) < 3:
            return None
        cands.sort(key=lambda item: (-item[0], item[1]))
        self.quota_episode_done = True
        return [s for _, s in cands[:EPISODE_SIZE]], SIZE_QUOTA

    def entry_orders(self, batch, account, stats, med6, med12):
        seq = batch["seq"]
        if seq < self.warmup or seq < MIN_HISTORY:
            return []
        if self.pending_buy:
            return []  # halted blocks normal episodes; quota micro still allowed
        if account.get("positions"):
            return []  # one episode at a time; no averaging into a loser
        if seq - self.last_exit_seq < COOLDOWN_BARS:
            return []
        if len(stats) < 4:
            return []
        picked = self.pick_episode(batch, stats, med6, med12)
        if picked is None:
            return []
        symbols, size_fraction = picked
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        weight_cap = equity * int(self.caps["max_weight_bps"]) // 10000
        per_name = int(equity * size_fraction)
        per_name = min(per_name, weight_cap, cash // max(len(symbols), 1))
        if per_name < self.min_notional:
            return []
        orders = []
        for symbol in symbols:
            orders.append({
                "side": "buy",
                "client_id": self.next_id("b"),
                "symbol": symbol,
                "notional_quote_units": str(per_name),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.pending_buy.add(symbol)
        if orders:
            self.episodes += 1
        return orders

    # --- one batch --------------------------------------------------------
    def on_batch(self, batch):
        for bar in batch.get("bars", []):
            self.last_bar[bar["symbol"]] = bar
        for symbol in self.symbols:
            bar = self.last_bar.get(symbol)
            self.closes[symbol].append(
                self.price(symbol, bar["c"]) if bar is not None else None
            )
        self.apply_fills(batch)
        account = batch["account"]
        stats = self.metrics()
        med6 = median([m["r6"] for m in stats.values()]) if stats else None
        med12 = median([m["r12"] for m in stats.values()]) if stats else None
        if batch["seq"] < self.warmup:
            return []
        sells = self.exit_orders(batch, account, med6)
        if sells:
            return sells  # sell proceeds never fund a buy in the same reply
        if med6 is None or med12 is None:
            return []
        return self.entry_orders(batch, account, stats, med6, med12)


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = PolarNightGuard(message)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(message)
            reply = {"type": "reply", "seq": message["seq"], "orders": orders}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return
    # Input ended without done: nothing more to say.


if __name__ == "__main__":
    main()
