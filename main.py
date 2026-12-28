#!/usr/bin/env python3
"""Hourly SOL/USDC paper-trading bot for agent-fun/bars-replay/v1.

Strategy (deterministic, long-only, standard library only)
----------------------------------------------------------
The final window is only 72 hourly bars with no warm-up history, so the bot
must be invested early to keep up with buy-and-hold in a rally, yet step
aside quickly when the whole basket rolls over.  It therefore works in
three layers:

1. Seed: on the first tradable bar, buy an equal slice of every symbol
   (about 98% invested), matching the baseline's exposure while the first
   hours of evidence accumulate.
2. Exposure ladder: from bar 5 on, score every symbol mainly on its
   24-hour return (6-12h hourly momentum mean-reverts too often to chase)
   with a volatility penalty, and set a target exposure that rises and
   falls smoothly with the median basket return and breadth -- about 96%
   in the four strongest symbols in a strong tape, grading down through
   three defensive names to cash (plus small dip-buy scalps in washed-out
   symbols that are already bouncing) in a deep selloff.  The ladder is
   asymmetric (re-risk faster than de-risk) because the bar to beat is a
   fully invested baseline, and held symbols get a ranking bonus so
   leaders are not rotated out on noise.  Rebalancing is gated (every
   eighth bar, or immediately when the tape has moved exposure by more
   than 30 points) and only trades gaps larger than 6% of equity, so
   fees (10 bps + 5 bps slippage a side) do not bleed the account in
   chop.  Sells go out one bar before the buys they fund, because a
   sell's proceeds cannot fund a buy in the same reply.
3. Risk exit, checked every bar: a -7% stop versus cost for a
   single-name crash, with a six-bar cooldown before rebuying.  There is
   deliberately no trailing exit: in testing it sold the leaders on the
   first ordinary dip and the bot then chased laggards.

A guardrail backstop forces one extra rotation by bar 28 if fewer than
nine fills have happened, so the minimum-trades rule is met even in a
flat window.  Orders carry a wide max_slippage_bps so a fast hourly move
does not strand the bot in cash or in a position it wants to leave; pool
depths in this universe are deep enough that impact is negligible at the
25% weight cap.  No clock, network, environment or randomness is read:
the same bars always produce the same orders.
"""

import json
import math
import sys

# --- tunables (kept coarse on purpose: the final window is unseen) ---
SEED_WEIGHT = 0.14          # per symbol on the first tradable bar (~98% in)
REBALANCE_EVERY = 8         # bars between routine rebalances
MIN_GAP = 0.06              # smallest weight gap worth trading
HELD_BONUS = 0.025          # ranking hysteresis: held symbols are sticky
DIP_HOLD_BARS = 8           # minimum hold for a risk-off dip scalp
MAX_WEIGHT = 0.24           # stay just under the 25% cap
STOP_LOSS = 0.93            # sell if value < 93% of cost (single-name crash)
# No trailing exit: in a 72-bar window it systematically sells the leaders
# on the first ordinary dip and the bot then chases the laggards.  The
# basket regime filter is the trend exit; winners are left to run.
COOLDOWN_BARS = 6
BUY_SLIPPAGE_BPS = 300
SELL_SLIPPAGE_BPS = 400
STOP_SLIPPAGE_BPS = 800


def median(values):
    s = sorted(values)
    n = len(s)
    if n == 0:
        return 0.0
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


def ema(values, span):
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = {s: [] for s in self.symbols}
        self.cooldown = {}      # symbol -> seq until which rebuys are blocked
        self.started = False
        self.last_regime = None
        self.last_exposure = 0.9
        self.last_rebalance = -REBALANCE_EVERY
        self.dip_until = {}
        self.pending_buys = False
        self.fills = 0
        self.forced_rotation_done = False
        self.order_seq = 0

    # -- market data helpers -------------------------------------------------
    def record(self, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.closes:
                self.closes[sym].append(int(bar["c"]) / 10 ** self.price_scale[sym])

    def ret(self, sym, bars):
        h = self.closes[sym]
        if len(h) < 2 or h[-1] <= 0:
            return 0.0
        back = min(bars, len(h) - 1)
        return h[-1] / h[-1 - back] - 1.0

    def volatility(self, sym, bars=12):
        h = self.closes[sym][-(bars + 1):]
        if len(h) < 4:
            return 0.01
        rets = [math.log(h[i] / h[i - 1]) for i in range(1, len(h)) if h[i - 1] > 0]
        if len(rets) < 3:
            return 0.01
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return math.sqrt(var) * math.sqrt(bars)

    def score(self, sym):
        # 24h leadership dominates: 6-12h hourly momentum mean-reverts
        # often enough that chasing it buys bounce tops in a downtrend.
        return (0.60 * self.ret(sym, 24) + 0.25 * self.ret(sym, 12)
                + 0.15 * self.ret(sym, 6) - 0.15 * self.volatility(sym))

    # -- account helpers ------------------------------------------------------
    def positions(self, batch):
        out = {}
        for p in batch["account"]["positions"]:
            sym = p["symbol"]
            qty = int(p["qty"])
            cost = int(p["cost_quote_units"])
            close = self.closes[sym][-1] if self.closes.get(sym) else 0.0
            value = qty / 10 ** self.qty_scale[sym] * close * 10 ** self.quote_scale
            # Skip dust: a position whose quantity truncates to zero (or is
            # worth a few dollars) must never trigger exits or block trading.
            if qty > 0 and value > 5 * 10 ** self.quote_scale:
                out[sym] = {"qty": qty, "cost": cost, "value": value}
        return out

    def order_id(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    def buy(self, sym, notional):
        return {"side": "buy", "client_id": self.order_id(), "symbol": sym,
                "notional_quote_units": str(int(notional)),
                "max_slippage_bps": BUY_SLIPPAGE_BPS}

    def sell(self, sym, qty, bps=SELL_SLIPPAGE_BPS):
        return {"side": "sell", "client_id": self.order_id(), "symbol": sym,
                "qty": str(int(qty)), "max_slippage_bps": bps}

    # -- target weights --------------------------------------------------------
    def targets(self, seq, held):
        """Return (label, {symbol: target weight}, target exposure).

        Exposure is a smooth ladder in the median basket return, not a
        binary regime switch: binary switches whipsawed badly in testing
        (sell everything on a -2% 12h dip inside an uptrend, buy it back
        higher).  A ladder de-risks gradually as the tape worsens and
        re-risks gradually as it heals, which is the robust behaviour for
        an unseen 72-bar window.
        """
        live = [s for s in self.symbols if len(self.closes[s]) >= 5]
        if not live:
            return "seed", {}, 0.0
        ranked = sorted(live, key=lambda s: (-(self.score(s)
                                               + (HELD_BONUS if s in held else 0.0)), s))
        # Horizon: 24h once available, since-start before that.  Early
        # readings are damped (x0.7) because a few hours is weak evidence.
        horizon = min(24, min(len(self.closes[s]) for s in live) - 1)
        med_h = median([self.ret(s, horizon) for s in live])
        if horizon < 12:
            med_h *= 0.7
        breadth = sum(1 for s in live if self.ret(s, horizon) > 0) / len(live)
        blocked = {s for s, until in self.cooldown.items() if seq < until}

        # Asymmetric ladder: re-risk faster than de-risk, because the
        # prize bar is beating buy-and-hold, which is fully invested.
        slope = 14.0 if med_h > 0 else 10.0
        exposure = 0.62 + slope * med_h + 0.10 * (breadth - 0.5)
        exposure = max(0.0, min(0.96, exposure))

        if exposure <= 0.20:
            # Deep risk-off: cash, plus small scalps in washed-out
            # symbols that are already bouncing.
            dips = [s for s in ranked
                    if s not in blocked and self.ret(s, 24) < -0.06
                    and self.ret(s, 3) > 0.006
                    and self.closes[s][-1] > ema(self.closes[s][-13:], 5)]
            keep = [s for s in held if seq < self.dip_until.get(s, -1)]
            picks = list(dict.fromkeys(keep + dips))[:2]
            return "off", {s: 0.08 for s in picks}, 0.08 * len(picks)

        n_picks = 4 if exposure > 0.50 else 3
        picks = [s for s in ranked if s not in blocked
                 and self.ret(s, 24) > -0.08][:n_picks]
        if len(picks) < n_picks:
            picks = [s for s in ranked if s not in blocked][:n_picks]
        weight = min(MAX_WEIGHT, exposure / max(len(picks), 1))
        label = "on" if exposure > 0.75 else "neutral" if exposure > 0.45 else "mild"
        return label, {s: weight for s in picks}, exposure

    def _sell_orders(self, held, weights, target):
        sells = []
        for sym in self.symbols:
            if sym not in held:
                continue
            gap = weights[sym] - target.get(sym, 0.0)
            if target.get(sym, 0.0) == 0.0 and weights[sym] > 0.01:
                sells.append(self.sell(sym, held[sym]["qty"]))
            elif gap > MIN_GAP:
                frac = gap / weights[sym] if weights[sym] > 0 else 1.0
                qty = int(held[sym]["qty"] * min(frac, 1.0))
                if qty > 0:
                    sells.append(self.sell(sym, qty))
        return sells

    # -- main decision ----------------------------------------------------------
    def on_batch(self, batch):
        seq = int(batch["seq"])
        self.record(batch)
        self.fills += sum(1 for f in batch.get("fills", []) if f.get("status") == "filled")
        if seq < self.warmup:
            return []
        cash = int(batch["account"]["cash_quote_units"])
        equity = int(batch["account"]["equity_quote_units"]) or cash
        held = self.positions(batch)

        # First tradable bar: seed equal slices (or go straight to the
        # regime plan if a warm-up already gave us history).
        if not self.started:
            self.started = True
            if max((len(self.closes[s]) for s in self.symbols), default=0) < 13:
                orders = []
                for sym in self.symbols:
                    if self.closes[sym]:
                        notional = int(equity * SEED_WEIGHT)
                        if notional >= self.min_notional and notional <= cash:
                            orders.append(self.buy(sym, notional))
                            cash -= notional
                return orders[:self.max_orders]

        # Risk exits first, every bar.
        stops = []
        for sym, pos in held.items():
            if pos["cost"] <= 0 or not self.closes[sym]:
                continue
            hit_stop = pos["value"] < pos["cost"] * STOP_LOSS
            if hit_stop:
                stops.append(self.sell(sym, pos["qty"], STOP_SLIPPAGE_BPS))
                self.cooldown[sym] = seq + COOLDOWN_BARS
        if stops:
            # Only replace a stopped position immediately in a strong
            # tape; otherwise wait for the next scheduled rebalance
            # instead of chaining stop -> buy -> stop.
            self.pending_buys = self.last_exposure > 0.70
            return stops[:self.max_orders]

        if max((len(self.closes[s]) for s in self.symbols), default=0) < 5:
            return []

        regime, target, exposure = self.targets(seq, held)
        self.last_exposure = exposure

        # Guardrail backstop: guarantee the minimum trade count.
        if seq >= 28 and self.fills < 9 and not self.forced_rotation_done and held:
            weakest = min(held, key=lambda s: (self.score(s), s))
            self.forced_rotation_done = True
            self.pending_buys = True
            return [self.sell(weakest, held[weakest]["qty"] * 2 // 5)]

        # Routine rebalances are spaced out; only a large exposure gap
        # (tape moved a lot since the last rebalance) or the buy leg of
        # a rotation already sold breaks the cadence.  This is what
        # keeps fee churn from eating the edge.
        current_exposure = sum(p["value"] for p in held.values()) / equity
        fresh_off = exposure + 0.30 < current_exposure and bool(held)
        due = (seq - self.last_rebalance >= REBALANCE_EVERY
               or fresh_off or self.pending_buys)
        if not due:
            return []
        if not self.pending_buys:
            self.last_rebalance = seq
        self.last_regime = regime

        weights = {s: (held[s]["value"] / equity if s in held else 0.0)
                   for s in self.symbols}
        if self.pending_buys and not fresh_off:
            sells = []  # buy leg of a rotation: never re-sell on this bar
        else:
            sells = self._sell_orders(held, weights, target)
        if sells:
            self.pending_buys = True
            return sells[:self.max_orders]

        buys = []
        room_cash = int(cash * 0.99)
        for sym in sorted(target, key=lambda s: (-self.score(s), s)):
            gap = target[sym] - weights[sym]
            if gap <= MIN_GAP:
                continue
            notional = min(int(gap * equity), room_cash,
                           int(equity * MAX_WEIGHT) - int(held.get(sym, {}).get("value", 0)))
            if notional >= max(self.min_notional, equity // 500):
                buys.append(self.buy(sym, notional))
                room_cash -= notional
                if regime == "off":
                    self.dip_until[sym] = seq + DIP_HOLD_BARS
        self.pending_buys = False
        return buys[:self.max_orders]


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
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
