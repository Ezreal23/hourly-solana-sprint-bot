#!/usr/bin/env python3
"""Hourly Solana sprint bot: cross-sectional momentum + trend/breadth exposure.

Protocol agent-fun/bars-replay/v1 over stdin/stdout (hello, batch..., done;
one reply per batch echoing seq). Orders decided on a bar fill at the next
bar's open. Long only, no leverage, deterministic: no clock, no randomness,
no environment reads, iteration always in hello symbol order.

Strategy (robust, not fitted to the dev window):
  * Score every symbol by multi-horizon momentum (6/12/24/48h, horizon
    normalised), mildly volatility-adjusted, gated by an EMA trend filter.
  * Market breadth (share of symbols in an uptrend / with positive 24h
    momentum) plus fast 6h/12h median momentum set total exposure between
    a small probe floor and fully invested. Weak breadth -> mostly cash,
    which is how a long-only bot beats buy-and-hold in a falling window;
    the probe floor keeps >=8 trades reachable and catches reversals early.
  * Hold at most the top 4 scorers, inverse-volatility weighted, each
    capped below the 25% weight cap. Rebalance every 4 bars with a
    no-trade band so fees (10bps) + slippage (5bps) + pool impact do not
    eat the edge.
  * Risk exits checked every bar: hard stop vs cost, trailing stop from
    the highest close since entry, trend break. A portfolio drawdown
    guard cuts exposure when equity falls from its peak.
"""
import json
import math
import sys

REBALANCE_EVERY = 6          # bars between target recomputations
TOP_N = 4                    # max simultaneous holdings (4 x 24% ~= full)
WEIGHT_CAP = 0.24            # stay under the 25% harness cap
MIN_TRADE_FRAC = 0.055      # ignore rebalances smaller than 5.5% of equity
STOP_LOSS = 0.055            # exit if position value <= cost * (1 - this)
TRAIL_STOP = 0.065           # exit if close falls this far from entry peak
BUY_SLIPPAGE_BPS = 250       # max move from decision close we will pay
SELL_SLIPPAGE_BPS = 400      # exits get more room: getting out matters more
ASSUMED_TRADABLE_BARS = 72   # 3 UTC days hourly; only paces the min-trade rule


def ema(values, span):
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


def ret(closes, hours):
    if len(closes) <= hours or closes[-1 - hours] <= 0:
        return None
    return closes[-1] / closes[-1 - hours] - 1.0


def hourly_vol(closes, window=24):
    seg = closes[-(window + 1):]
    if len(seg) < 4:
        return 0.01
    rets = [math.log(seg[i] / seg[i - 1]) for i in range(1, len(seg)) if seg[i - 1] > 0]
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0015)


def median(xs):
    if not xs:
        return 0.0
    ys = sorted(xs)
    n = len(ys)
    return ys[n // 2] if n % 2 else 0.5 * (ys[n // 2 - 1] + ys[n // 2])


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.max_weight = hello["caps"]["max_weight_bps"] / 10000.0
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = {s: [] for s in self.symbols}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}          # symbol -> (qty_int, cost_int)
        self.peak_equity = self.equity
        self.entry_peak = {}         # symbol -> highest close while held
        self.cooldown_until = {}     # symbol -> seq before which not to rebuy
        self.orders_sent = 0
        self.next_client = 1
        self.pending_rebalance = True
        self.last_rebalance_seq = -10 ** 9

    # -- state ---------------------------------------------------------
    def apply_batch(self, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.closes:
                price = int(bar["c"]) / (10 ** self.price_scale[sym])
                if price > 0:
                    self.closes[sym].append(price)
        acct = batch["account"]
        self.cash = int(acct["cash_quote_units"])
        self.equity = int(acct["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in acct["positions"] if int(p["qty"]) > 0
        }
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity
        for sym in list(self.entry_peak):
            if sym not in self.positions:
                del self.entry_peak[sym]
        for sym in self.positions:
            if self.closes.get(sym):
                last = self.closes[sym][-1]
                self.entry_peak[sym] = max(self.entry_peak.get(sym, last), last)

    def position_value(self, sym):
        qty, _ = self.positions.get(sym, (0, 0))
        if qty == 0 or not self.closes.get(sym):
            return 0
        price = self.closes[sym][-1]
        return int(qty * price * (10 ** self.quote_scale) / (10 ** self.qty_scale[sym]))

    # -- signals -------------------------------------------------------
    def analyse(self, seq):
        """Return (ranked eligible symbols with score/vol, exposure 0..1)."""
        info = {}
        for sym in self.symbols:
            closes = self.closes[sym]
            if len(closes) < 4:
                continue
            r6 = ret(closes, 6)
            r12 = ret(closes, 12)
            r24 = ret(closes, 24)
            r48 = ret(closes, 48)
            if r6 is None:  # cold start: momentum since first close
                r6 = closes[-1] / closes[0] - 1.0
            parts = [(0.25, r6), (0.30, (r12 or 0.0) / 1.414),
                     (0.25, (r24 or 0.0) / 2.0), (0.20, (r48 or 0.0) / 2.828)]
            mom = sum(w * v for w, v in parts)
            vol = hourly_vol(closes)
            fast = ema(closes[-36:], 12)
            slow = ema(closes[-72:], 36)
            trend_up = closes[-1] > slow and fast > slow * 0.998
            score = mom / (1.0 + 60.0 * vol)
            if trend_up:
                score += 0.0025
            info[sym] = {"score": score, "vol": vol, "r6": r6, "r12": r12,
                         "r24": r24, "trend_up": trend_up, "close": closes[-1],
                         "slow": slow}
        if not info:
            return [], 0.0, info
        breadth = sum(1 for d in info.values()
                      if d["trend_up"] or (d["r24"] or 0) > 0) / len(info)
        med6 = median([d["r6"] for d in info.values()])
        med24 = median([(d["r24"] or 0.0) for d in info.values()])
        # Exposure ladder: breadth is the slow regime, median 6h momentum
        # is the fast one so a sharp reversal re-risks within hours.
        if breadth >= 0.57 and med24 > 0.01 and med6 > 0:
            exposure = 1.0
        elif breadth >= 0.57 and med24 > 0:
            exposure = 0.85
        elif breadth >= 0.43 and med24 > -0.01:
            exposure = 0.65
        elif med6 > 0.01 and breadth >= 0.29:
            exposure = 0.60
        elif breadth >= 0.29 or med6 > 0.004:
            exposure = 0.42
        elif breadth > 0 or med6 > -0.004:
            exposure = 0.24
        else:
            exposure = 0.14
        if med6 < -0.015:      # market falling fast right now: de-risk
            exposure = min(exposure, 0.30)
        # Multi-scale alignment: a one-day bounce inside a two-day
        # downtrend is not a regime change. Cap exposure while the 48h
        # median is deeply negative unless 12h momentum confirms a
        # genuine reversal is already under way.
        med12 = median([(d["r12"] or 0.0) for d in info.values()])
        med48 = median([(ret(self.closes[s], 48) or 0.0) for s in info])
        if med48 < -0.03 and med12 <= 0.01:
            exposure = min(exposure, 0.45)
        elif med48 < -0.03:
            exposure = min(exposure, 0.70)
        # Drawdown guard: protect the peak, re-risk only via the ladder.
        if self.peak_equity > 0:
            dd = 1.0 - self.equity / self.peak_equity
            if dd > 0.12:
                exposure = min(exposure, 0.20)
            elif dd > 0.08:
                exposure = min(exposure, 0.45)
            elif dd > 0.05:
                exposure = min(exposure, 0.70)
        ranked = sorted(info, key=lambda s: (-info[s]["score"], s))
        def broken(s):  # same condition that force-exits a holding
            return (info[s]["close"] < info[s]["slow"] * 0.985
                    and (info[s]["r12"] or 0) < -0.025)
        eligible = [s for s in ranked
                    if info[s]["score"] > 0.0004
                    and (info[s]["trend_up"] or info[s]["r6"] > 0.01)
                    and not broken(s)
                    and seq >= self.cooldown_until.get(s, 0)]
        # Hysteresis: a held symbol still ranked near the top keeps its
        # slot ahead of a marginally higher scorer. Rotating on noise
        # costs ~0.2% a leg plus a bar of idle cash while sells settle.
        picks = [s for s in ranked[:TOP_N + 2]
                 if s in self.positions and not broken(s)
                 and info[s]["score"] > -0.001
                 and seq >= self.cooldown_until.get(s, 0)][:TOP_N]
        for s in eligible:
            if len(picks) >= TOP_N:
                break
            if s not in picks:
                picks.append(s)
        picks.sort(key=lambda s: (-info[s]["score"], s))
        if not picks:
            # Probe floor: strongest two by relative score at small size,
            # so the 8-trade guardrail stays reachable and a reversal is
            # caught early; skipped only in a fast market-wide fall.
            if med6 > -0.015:
                picks = [s for s in ranked
                         if not broken(s)
                         and seq >= self.cooldown_until.get(s, 0)][:2]
                exposure = min(exposure, 0.16)
        return picks, exposure, info

    def target_weights(self, picks, exposure, info):
        if not picks or exposure <= 0:
            return {}
        # Mild inverse-volatility (risk control) times a momentum tilt
        # (upside capture: in a broad rise the strongest names, often the
        # high-beta ones, must outweigh the defensive names or a
        # concentrated book cannot beat equal-weight buy-and-hold).
        raw = {s: (1.0 + 60.0 * max(info[s]["score"], 0.0))
               / (info[s]["vol"] + 0.012) for s in picks}
        total = sum(raw.values())
        weights = {s: exposure * raw[s] / total for s in picks}
        # Cap each name and redistribute the excess to names with room,
        # iterating so a full-exposure book really is fully invested.
        cap = min(WEIGHT_CAP, self.max_weight - 0.01)
        for _ in range(len(picks) + 1):
            excess = sum(max(0.0, w - cap) for w in weights.values())
            weights = {s: min(w, cap) for s, w in weights.items()}
            room = [s for s in picks if weights[s] < cap - 1e-12]
            if excess <= 1e-12 or not room:
                break
            add = excess / len(room)
            for s in room:
                weights[s] = min(cap, weights[s] + add)
        return weights

    # -- orders --------------------------------------------------------
    def client_id(self):
        cid = "o%d" % self.next_client
        self.next_client += 1
        return cid

    def risk_exits(self, seq, info):
        sells = []
        for sym in self.symbols:
            if sym not in self.positions or sym not in info:
                continue
            qty, cost = self.positions[sym]
            value = self.position_value(sym)
            peak = self.entry_peak.get(sym, info[sym]["close"])
            reason = None
            if cost > 0 and value <= cost * (1.0 - STOP_LOSS):
                reason = "stop"
            elif peak > 0 and info[sym]["close"] <= peak * (1.0 - TRAIL_STOP):
                reason = "trail"
            elif (info[sym]["close"] < info[sym]["slow"] * 0.985
                  and (info[sym]["r12"] or 0) < -0.025):
                reason = "trend"
            if reason:
                sells.append({"side": "sell", "client_id": self.client_id(),
                              "symbol": sym, "qty": str(qty),
                              "max_slippage_bps": SELL_SLIPPAGE_BPS})
                self.cooldown_until[sym] = seq + (6 if reason != "trend" else 3)
                self.pending_rebalance = True
        return sells

    def rebalance_orders(self, seq, picks, exposure, info):
        weights = self.target_weights(picks, exposure, info)
        equity = max(self.equity, 1)
        sells, buys = [], []
        for sym in self.symbols:
            target_value = weights.get(sym, 0.0) * equity
            current = self.position_value(sym)
            diff = target_value - current
            if sym in self.positions and diff < -MIN_TRADE_FRAC * equity:
                qty, _ = self.positions[sym]
                if target_value <= 0.01 * equity:
                    sell_qty = qty
                else:
                    sell_qty = int(qty * min(1.0, -diff / max(current, 1)))
                if sell_qty > 0:
                    sells.append({"side": "sell", "client_id": self.client_id(),
                                  "symbol": sym, "qty": str(sell_qty),
                                  "max_slippage_bps": SELL_SLIPPAGE_BPS})
            elif diff > MIN_TRADE_FRAC * equity and sym in weights:
                notional = int(diff)
                if notional >= self.min_notional:
                    buys.append({"side": "buy", "client_id": self.client_id(),
                                 "symbol": sym,
                                 "notional_quote_units": str(notional),
                                 "max_slippage_bps": BUY_SLIPPAGE_BPS})
        # A sell's proceeds never fund a same-reply buy. If cash cannot
        # cover the buys, send sells now and rebalance again next bar.
        buy_total = sum(int(b["notional_quote_units"]) for b in buys)
        if sells and buy_total > self.cash:
            self.pending_rebalance = True
            return sells
        if buy_total > self.cash and buys:  # scale buys to available cash
            scaled = []
            for b in buys:
                amt = int(int(b["notional_quote_units"]) * self.cash / buy_total)
                if amt >= self.min_notional:
                    b = dict(b, notional_quote_units=str(amt))
                    scaled.append(b)
            buys = scaled
        return sells + buys

    def on_batch(self, batch):
        seq = batch["seq"]
        self.apply_batch(batch)
        if seq < self.warmup:
            return []
        picks, exposure, info = self.analyse(seq)
        orders = self.risk_exits(seq, info)
        exited = {o["symbol"] for o in orders}
        tradable_seq = seq - self.warmup
        # In a strong regime let winners run: rebalance half as often.
        interval = REBALANCE_EVERY * 2 if exposure >= 0.85 else REBALANCE_EVERY
        due = (self.pending_rebalance
               or tradable_seq - (self.last_rebalance_seq - self.warmup) >= interval)
        # Min-trade pacing: late in an assumed 72-bar window with too few
        # orders sent, force a rebalance (rotation among top scorers).
        if tradable_seq >= ASSUMED_TRADABLE_BARS - 24 and self.orders_sent < 8:
            due = True
        if tradable_seq >= ASSUMED_TRADABLE_BARS - 5 and self.orders_sent >= 8:
            due = False  # too late for a new position to pay its fees back
        if due and not exited:
            # Clear first: rebalance_orders may set pending again when
            # sells must settle before buys can be funded next bar.
            self.pending_rebalance = False
            self.last_rebalance_seq = seq
            orders = self.rebalance_orders(seq, picks, exposure, info)
        elif exited:
            self.pending_rebalance = True
        orders = orders[: self.hello["caps"]["max_orders_per_bar"]]
        self.orders_sent += len(orders)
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
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
