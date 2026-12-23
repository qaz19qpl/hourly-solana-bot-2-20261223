#!/usr/bin/env python3
"""Hourly Solana trading bot for the agent-fun/bars-replay/v1 protocol.

Design (deterministic, stdlib only, no network, no clock):
  The seven symbols are highly correlated, so the decision that matters
  over a short window is not which coin to pick but how much of the
  basket to hold.  This bot therefore holds the whole basket, weighted
  by inverse volatility with a mild tilt toward relative strength, and
  scales total exposure by the market regime:

  * Regime: the equal-weight index of all symbols (its 6h and 24h log
    returns and its stretch above its trailing 24h mean) plus breadth
    (share of symbols rising over 12h) map through a logistic curve to
    an exposure between ~5% and ~97% of equity.  The 6h term buys dips
    and trims spikes, because hourly moves partly revert; the 24h term
    follows the slower trend, so a sustained rise is still held and a
    sustained fall is not averaged into at full size.
  * Weights: inverse hourly volatility (quiet symbols carry more),
    tilted slightly toward recent laggards by a volatility-normalised
    score clamped to a narrow range, each capped well under the 25%
    per-symbol limit.
  * Costs: rebalancing happens every few bars and only where the gap
    to target clears a wide band, so the 15 bps round-trip cost is
    paid rarely; a wide disaster stop exits a symbol that collapses
    far from its best close since entry.
  * The first tradable bar buys a half-size basket immediately, so the
    book participates from the start while the regime signal warms up,
    and the minimum-trade guardrail is met even in a flat tape.

Wire protocol: one JSON object per line on stdin (hello, then batch*,
then done); exactly one reply line per batch on stdout.  Orders decided
on bar k fill at bar k+1's open; a sell's proceeds do not fund a buy in
the same reply, so rotations complete over two bars.
"""

import json
import math
import sys

# --- strategy constants -------------------------------------------------
MAX_WEIGHT = 0.235          # per-symbol cap, safely under the 25% rule
REBALANCE_BAND = 0.05       # ignore target gaps under 5% of equity
REBALANCE_EVERY = 6         # bars between rebalances (stops act any bar)
MIN_TRADE_FRAC = 0.008      # never place a trade under 0.8% of equity
SLIPPAGE_BPS = 400          # refuse fills that moved >4% from last close
STOP_DRAWDOWN = 0.12        # disaster stop: -12% from best close held
STARTER_FRAC = 0.07         # first-bar basket size per symbol
SCORE_WINDOWS = ((6, 0.45), (12, 0.35), (24, 0.20))
# Regime signal weights (logistic input).  The fast 6h term is
# contrarian: hourly crypto moves partly revert, so exposure rises
# after a dip and is trimmed into a spike.  The slow 24h term is a
# mild trend follower, so a sustained rise still ends up well invested
# and a sustained fall does not keep averaging in at full size.
FAST_W = -80.0
SLOW_W = 15.0
STRETCH_W = -10.0
BREADTH_W = -2.5
SIGNAL_OFFSET = 0.0
TILT_W = -0.10              # slight tilt toward recent laggards


def log_return(closes, hours):
    """Log return over the last `hours` bars, or None without history."""
    if len(closes) <= hours:
        return None
    old = closes[-1 - hours]
    if old <= 0:
        return None
    return math.log(closes[-1] / old)


def hourly_vol(closes, hours=24):
    """Std-dev of the last `hours` hourly log returns (floored)."""
    rets = []
    start = max(1, len(closes) - hours)
    for i in range(start, len(closes)):
        if closes[i - 1] > 0 and closes[i] > 0:
            rets.append(math.log(closes[i] / closes[i - 1]))
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0015)


def symbol_score(closes):
    """Volatility-normalised momentum in sigma units, or None early on."""
    vol = hourly_vol(closes)
    total = 0.0
    weight = 0.0
    for hours, w in SCORE_WINDOWS:
        r = log_return(closes, hours)
        if r is None:
            continue
        total += w * r / (vol * math.sqrt(hours))
        weight += w
    if weight == 0.0:
        return None
    return total / weight


def market_exposure(histories):
    """Fraction of equity to keep invested, from trend and breadth."""
    breadth_hits = 0
    breadth_n = 0
    for closes in histories.values():
        r12 = log_return(closes, 12)
        if r12 is not None:
            breadth_n += 1
            if r12 > 0:
                breadth_hits += 1
    # Equal-weight index over the shortest common history, capped.
    lengths = [len(c) for c in histories.values() if len(c) >= 2]
    if not lengths:
        return 0.5
    span = min(min(lengths), 49)
    index = []
    for back in range(span - 1, -1, -1):
        level = 0.0
        n = 0
        for closes in histories.values():
            if len(closes) > back and closes[-1 - back] > 0 and closes[-span] > 0:
                level += closes[-1 - back] / closes[-span]
                n += 1
        if n:
            index.append(level / n)
    if len(index) < 7:
        return 0.5
    fast = math.log(index[-1] / index[-7]) if index[-7] > 0 else 0.0
    slow = fast
    if len(index) >= 25 and index[-25] > 0:
        slow = math.log(index[-1] / index[-25])
    mean24 = sum(index[-24:]) / len(index[-24:])
    stretch = index[-1] / mean24 - 1.0 if mean24 > 0 else 0.0
    breadth = breadth_hits / breadth_n if breadth_n else 0.5
    # Logistic map of the combined signal onto [0.05, 0.97] exposure;
    # the offset keeps a directionless tape near half invested.
    signal = FAST_W * fast + SLOW_W * slow + STRETCH_W * stretch + BREADTH_W * (breadth - 0.5) + SIGNAL_OFFSET
    return 0.05 + 0.92 / (1.0 + math.exp(-signal))


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.histories = {s: [] for s in self.symbols}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}       # symbol -> qty (int, qty_scale units)
        self.best_close = {}      # symbol -> best close since entry
        self.order_seq = 0
        self.trades_sent = 0
        self.tradable_bars = 0

    # -- accounting helpers ---------------------------------------------
    def position_value(self, symbol):
        qty = self.positions.get(symbol, 0)
        closes = self.histories.get(symbol) or []
        if qty <= 0 or not closes:
            return 0
        meta = self.meta[symbol]
        scale = self.quote_scale - int(meta["qty_scale"]) - int(meta["price_scale"])
        value = qty * closes[-1]
        if scale >= 0:
            return value * (10 ** scale)
        return value // (10 ** (-scale))

    def next_id(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    # -- target weights ---------------------------------------------------
    def target_weights(self):
        """Dict symbol -> target fraction of equity (whole basket)."""
        raw = {}
        for symbol in self.symbols:
            closes = self.histories[symbol]
            if len(closes) < 2:
                continue
            score = symbol_score(closes)
            tilt = 1.0
            if score is not None:
                # Mild relative-strength tilt, clamped so selection can
                # never dominate the exposure decision.
                tilt = 1.0 + TILT_W * max(-1.0, min(1.0, score))
            raw[symbol] = tilt / hourly_vol(closes)
        if not raw:
            return {}
        exposure = market_exposure(self.histories)
        total = sum(raw.values())
        return {
            symbol: min(exposure * w / total, MAX_WEIGHT)
            for symbol, w in raw.items()
        }

    # -- one batch --------------------------------------------------------
    def on_batch(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.histories:
                self.histories[symbol].append(int(bar["c"]))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: int(p["qty"]) for p in account["positions"]
        }
        for symbol in list(self.best_close):
            if symbol not in self.positions:
                del self.best_close[symbol]
        for symbol in self.positions:
            closes = self.histories.get(symbol) or []
            if closes:
                best = self.best_close.get(symbol, closes[-1])
                self.best_close[symbol] = max(best, closes[-1])

        if batch["seq"] < self.warmup:
            return []
        if self.equity <= 0:
            return []

        self.tradable_bars += 1
        rebalancing = (self.tradable_bars - 1) % REBALANCE_EVERY == 0
        if rebalancing:
            targets = self.target_weights()
        else:
            # Between rebalances, hold what we have (stops still act).
            targets = {
                s: self.position_value(s) / self.equity
                for s in self.positions
            }
        # First tradable bar, no history yet: buy a half-size basket so
        # the book participates while the regime signal warms up.
        if not targets and not self.positions and self.trades_sent == 0:
            targets = {
                symbol: STARTER_FRAC
                for symbol in self.symbols
                if self.histories[symbol]
            }

        orders = []
        cash_left = self.cash
        band = int(self.equity * REBALANCE_BAND)
        floor = max(self.min_notional, int(self.equity * MIN_TRADE_FRAC))

        # Sells first: disaster stops and trims toward target.
        for symbol in sorted(self.positions):
            qty = self.positions[symbol]
            value = self.position_value(symbol)
            target_value = int(self.equity * targets.get(symbol, 0.0))
            closes = self.histories.get(symbol) or []
            stopped = (
                closes
                and symbol in self.best_close
                and closes[-1] < self.best_close[symbol] * (1.0 - STOP_DRAWDOWN)
            )
            if stopped:
                target_value = 0
            gap = value - target_value
            if gap <= band and not stopped:
                continue
            if target_value <= 0 or gap >= value:
                sell_qty = qty
            else:
                sell_qty = qty * gap // value if value > 0 else qty
            if sell_qty <= 0:
                continue
            if sell_qty < qty and gap < floor:
                continue
            orders.append({
                "side": "sell",
                "client_id": self.next_id(),
                "symbol": symbol,
                "qty": str(sell_qty),
                "max_slippage_bps": SLIPPAGE_BPS,
            })

        # Buys: move toward target where the gap clears the band, never
        # spending cash we do not have or breaching the weight cap.
        for symbol in sorted(targets, key=lambda s: -targets[s]):
            target_value = int(self.equity * targets[symbol])
            value = self.position_value(symbol)
            gap = target_value - value
            if gap <= band or gap < floor:
                continue
            room = int(self.equity * MAX_WEIGHT) - value
            spend = min(gap, room, cash_left)
            if spend < floor:
                continue
            cash_left -= spend
            orders.append({
                "side": "buy",
                "client_id": self.next_id(),
                "symbol": symbol,
                "notional_quote_units": str(spend),
                "max_slippage_bps": SLIPPAGE_BPS,
            })

        orders = orders[: self.max_orders]
        self.trades_sent += len(orders)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
