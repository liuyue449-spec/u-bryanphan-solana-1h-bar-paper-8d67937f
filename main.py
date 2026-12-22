"""Solana 1H paper-trading bot for make.fun bars-replay/v1.

Paper money only: this program only speaks the replay line protocol on
stdin/stdout. It never touches a network, a wallet, or a real exchange.

Strategy (v2)
-------------
The final window is 72 hourly bars over seven Solana assets, long only,
25% maximum weight per asset, and a prize needs beating equal-weight
buy-and-hold with at least 8 trades and at most 25% drawdown. Chasing
every hourly wiggle pays the 10 bps fee plus 5 bps slippage again and
again and whipsaws in chop, so this bot trades slowly:

* Probe: on the first tradable bar, put a fifth of equity into the
  assets (up to four) whose first bar closed above its open, strongest
  first. That keeps some upside if the window trends from the start
  without committing to buy-and-hold in a falling window.
* Rotate every 12 bars: score each asset by blended 6/12/24-bar
  momentum (shorter history early on), hold the best four with a
  positive score, equal weight, capped at the 25% weight limit.
* Exposure follows breadth: the more assets have a positive score,
  the more of the equity is deployed; in a broadly falling tape most
  of the money stays in cash, which is how it can beat buy-and-hold
  on the way down.
* Between rotations, a position that has lost 5% against its cost is
  sold outright rather than averaged down, and a position up 12% whose
  6-bar momentum has turned negative is trimmed by half to bank some
  of the move. Rebalance drift under 0.8% of equity is ignored, so
  fees are not spent on cosmetic adjustments.
* The guardrail needs at least 8 trades. Rotations normally clear
  that easily; if fills are still short late in a window, small
  3%-of-equity trades in the strongest assets top the count up
  instead of leaving a cash-heavy entry unranked.

Everything is deterministic: no clock, no randomness, no environment.
"""

import json
import math
import sys

PROBE_EXPOSURE = 0.20
PROBE_COUNT = 4
HOLD_COUNT = 4
REBALANCE_EVERY = 12
FIRST_ROTATION = 12
STOP_LOSS = -0.05
TAKE_PROFIT = 0.12
MAX_SLIPPAGE_BPS = 300
MIN_TRADE_FRACTION = 0.008
MIN_FILLS_WANTED = 10
TOP_UP_FROM_SEQ = 60


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.caps = hello["caps"]
        self.fees = hello["fees"]
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}
        self.opens = {s: [] for s in self.symbols}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.seq = -1
        self.order_no = 0
        self.probed = False
        self.last_rotation = -10**9
        self.fills = 0
        self.top_ups_done = 0

    # -- state ---------------------------------------------------------
    def apply(self, batch):
        self.seq = int(batch["seq"])
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                self.opens[symbol].append(int(bar["o"]))
                self.closes[symbol].append(int(bar["c"]))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.fills += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
            if int(p["qty"]) > 0
        }

    @property
    def tradable_seq(self):
        return self.seq - self.warmup

    def value(self, symbol):
        qty, _cost = self.positions.get(symbol, (0, 0))
        closes = self.closes.get(symbol) or []
        if qty <= 0 or not closes:
            return 0
        meta = self.meta[symbol]
        scale = 10 ** (meta["qty_scale"] + meta["price_scale"] - self.quote_scale)
        return qty * closes[-1] // scale

    # -- signals -------------------------------------------------------
    def momentum(self, symbol, bars):
        closes = self.closes[symbol]
        if len(closes) < 2:
            return 0.0
        look = min(bars, len(closes) - 1)
        if look <= 0 or closes[-1 - look] <= 0:
            return 0.0
        return closes[-1] / closes[-1 - look] - 1.0

    def score(self, symbol):
        return (
            0.25 * self.momentum(symbol, 6)
            + 0.45 * self.momentum(symbol, 12)
            + 0.30 * self.momentum(symbol, 24)
        )

    def volatility(self, symbol, bars=12):
        closes = self.closes[symbol][-(bars + 1):]
        if len(closes) < 4:
            return 0.0
        rets = [
            math.log(closes[i] / closes[i - 1])
            for i in range(1, len(closes))
            if closes[i - 1] > 0 and closes[i] > 0
        ]
        if len(rets) < 3:
            return 0.0
        mean = sum(rets) / len(rets)
        return math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))

    # -- orders --------------------------------------------------------
    def next_id(self):
        self.order_no += 1
        return "o%d" % self.order_no

    def buy(self, symbol, notional):
        return {
            "side": "buy",
            "client_id": self.next_id(),
            "symbol": symbol,
            "notional_quote_units": str(int(notional)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def sell(self, symbol, qty):
        return {
            "side": "sell",
            "client_id": self.next_id(),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def move_to_targets(self, targets):
        """Orders that move current holdings toward target equity weights.

        Sells are emitted before buys; buys are limited to cash on hand
        because a sell's proceeds cannot fund a buy in the same reply.
        """
        orders = []
        min_notional = int(self.fees["min_notional_quote_units"])
        threshold = max(min_notional, int(self.equity * MIN_TRADE_FRACTION))
        weight_cap = int(self.caps["max_weight_bps"]) / 10000.0

        for symbol in self.symbols:
            qty, _cost = self.positions.get(symbol, (0, 0))
            if qty <= 0:
                continue
            current = self.value(symbol)
            target = int(min(targets.get(symbol, 0.0), weight_cap) * self.equity)
            if current - target > threshold and current > 0:
                sell_qty = qty if target <= 0 else qty * (current - target) // current
                if sell_qty > 0:
                    orders.append(self.sell(symbol, sell_qty))

        cash = self.cash
        for symbol in self.symbols:
            target = int(min(targets.get(symbol, 0.0), weight_cap) * self.equity)
            current = self.value(symbol)
            room = target - current
            if room > threshold and cash > min_notional:
                spend = min(room, cash)
                if spend >= min_notional:
                    orders.append(self.buy(symbol, spend))
                    cash -= spend
        return orders[: int(self.caps["max_orders_per_bar"])]

    # -- decisions -----------------------------------------------------
    def probe(self):
        ranked = []
        for symbol in self.symbols:
            if self.opens[symbol] and self.closes[symbol]:
                first = self.closes[symbol][-1] / self.opens[symbol][-1] - 1.0
                ranked.append((first, symbol))
        ranked.sort(reverse=True)
        chosen = [s for change, s in ranked[:PROBE_COUNT] if change > 0]
        if not chosen:
            return []
        weight = PROBE_EXPOSURE / len(chosen)
        return self.move_to_targets({s: weight for s in chosen})

    def rotate(self):
        scores = {s: self.score(s) - 0.35 * self.volatility(s) for s in self.symbols}
        ranked = sorted(self.symbols, key=lambda s: (-scores[s], s))
        chosen = [s for s in ranked[:HOLD_COUNT] if scores[s] > 0]
        if not chosen:
            return self.move_to_targets({})
        breadth = sum(1 for s in self.symbols if scores[s] > 0) / len(self.symbols)
        exposure = 0.40 + 0.57 * breadth
        weight = min(0.25, exposure / len(chosen))
        return self.move_to_targets({s: weight for s in chosen})

    def risk_exits(self):
        orders = []
        for symbol in self.symbols:
            qty, cost = self.positions.get(symbol, (0, 0))
            if qty <= 0 or cost <= 0:
                continue
            value = self.value(symbol)
            if value < cost * (1.0 + STOP_LOSS):
                orders.append(self.sell(symbol, qty))
            elif value > cost * (1.0 + TAKE_PROFIT) and self.momentum(symbol, 6) < 0:
                orders.append(self.sell(symbol, qty // 2))
        return orders

    def top_up_trades(self):
        """Small real trades so a quiet window still meets the trade floor."""
        self.top_ups_done += 1
        scores = {s: self.score(s) for s in self.symbols}
        ranked = sorted(self.symbols, key=lambda s: (-scores[s], s))
        orders = []
        if self.top_ups_done % 2 == 1:
            spend = int(self.equity * 0.03)
            for symbol in ranked[:3]:
                if self.value(symbol) < self.equity * 0.20 and self.cash > spend:
                    orders.append(self.buy(symbol, spend))
        else:
            for symbol in ranked[:3]:
                qty, _cost = self.positions.get(symbol, (0, 0))
                if qty > 0:
                    orders.append(self.sell(symbol, max(1, qty // 4)))
        return orders

    def decide(self, batch):
        self.apply(batch)
        if self.seq < self.warmup:
            return []
        exits = self.risk_exits()
        if exits:
            return exits
        if not self.probed:
            self.probed = True
            return self.probe()
        seq = self.tradable_seq
        if seq >= FIRST_ROTATION and seq - self.last_rotation >= REBALANCE_EVERY:
            self.last_rotation = seq
            return self.rotate()
        if seq >= TOP_UP_FROM_SEQ and seq % 6 == 0 and self.fills < MIN_FILLS_WANTED:
            return self.top_up_trades()
        return []


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.decide(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
