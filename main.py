#!/usr/bin/env python3
"""Solana 1H paper-trading bot for make.fun bars-replay/v1.

Barbell design, capital preservation first:
  * a momentum sleeve that only sizes up when the whole complex
    (median 12h return across the universe, SOL 24h trend) agrees;
  * a small mean-reversion sleeve that probes names washed out over
    24h only after they have actually started turning up;
  * hard guards: per-name stop, trailing give-back exit, portfolio
    drawdown circuit breaker, per-name cooldowns so the 10bp fee +
    5bp slippage + pool impact is not paid for noise.

The final window is 72 hourly bars nobody has seen, ranked by net
PnL against a buy-and-hold baseline, with >=8 trades and <=25%
drawdown guardrails.  In a falling tape the winning move is mostly
to sit in cash and lose less than buy-and-hold; in a rising tape the
momentum sleeve has to be invested enough to beat it.  Exposure is
therefore regime-scaled, never fixed.

Deterministic: no clock, no environment, no randomness.  Standard
library only, speaks the line protocol directly.
"""

import json
import math
import sys

# ---- tunables -------------------------------------------------------------
MAX_SLIPPAGE_BPS = 200          # room for next-open gap + impact, not more
MIN_NOTIONAL = 1_000_000        # 1 USDC in quote units (harness minimum)
REBALANCE_BAND = 0.04           # ignore target drifts under 4% of equity
COOLDOWN_BARS = 8               # per-name minimum spacing between buys
STOP_LOSS = 0.965               # exit a name at -3.5% vs its cost basis
TAKE_PROFIT = 1.06              # trim half at +6% vs cost
TRAIL_ARM = 1.03                # trailing exit arms after +3% peak gain
TRAIL_GIVEBACK = 0.98           # ...and fires on a 2% give-back from peak
MAX_HOLD_BARS = 36               # stale positions get recycled
DD_BREAKER = 0.94               # equity 6% under its peak -> flat + pause
DD_PAUSE_BARS = 12
REVERSAL_TARGET = 0.05          # washout probe size (fraction of equity)
MIN_HISTORY = 25                # bars of history before any momentum buy
DEFENSIVE = ("WETH", "JITOSOL", "SOL")  # deepest / calmest names first


def _ret(closes, n):
    """Return over the last n bars, or None without enough history."""
    if len(closes) <= n or closes[-1 - n] <= 0:
        return None
    return closes[-1] / closes[-1 - n] - 1.0


def _ema(closes, span):
    if not closes:
        return None
    k = 2.0 / (span + 1.0)
    acc = closes[0]
    for c in closes[1:]:
        acc = c * k + acc * (1.0 - k)
    return acc


def _vol(closes, n=24):
    """Stdev of hourly log returns over the last n bars."""
    tail = closes[-(n + 1):]
    if len(tail) < 4:
        return 0.01
    rets = [math.log(tail[i] / tail[i - 1]) for i in range(1, len(tail))
            if tail[i] > 0 and tail[i - 1] > 0]
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0015)


def _median(values):
    vals = sorted(values)
    if not vals:
        return 0.0
    mid = len(vals) // 2
    if len(vals) % 2:
        return vals[mid]
    return 0.5 * (vals[mid - 1] + vals[mid])


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.caps = hello.get("caps", {})
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.closes = {s: [] for s in self.symbols}
        self.latest = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}          # symbol -> {"qty": int, "cost": int}
        self.peak_equity = self.equity
        self.entry_seq = {}          # symbol -> seq first seen held
        self.peak_price = {}         # symbol -> best close since entry
        self.last_buy_seq = {}
        self.orders_sent = 0
        self.pause_until = -1
        self.seq = -1

    # -- accounting helpers -------------------------------------------------
    def value(self, symbol, qty):
        bar = self.latest.get(symbol)
        meta = self.meta.get(symbol)
        if bar is None or meta is None or qty <= 0:
            return 0
        price = int(bar["c"])
        return (qty * price * 10 ** self.quote_scale
                // 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"])))

    def weight(self, symbol):
        pos = self.positions.get(symbol)
        if not pos or self.equity <= 0:
            return 0.0
        return self.value(symbol, pos["qty"]) / self.equity

    # -- signals ------------------------------------------------------------
    def features(self, symbol):
        closes = self.closes[symbol]
        if len(closes) < 4:
            return None
        r3 = _ret(closes, 3) or 0.0
        r6 = _ret(closes, 6) or 0.0
        r12 = _ret(closes, 12) or 0.0
        r24 = _ret(closes, 24) or 0.0
        # No short-lookback fallbacks: with under a day of history a
        # 3-bar wiggle looks like a trend and the bot pays fees to
        # chase noise (and to catch the first leg of a crash).
        ready = len(closes) >= MIN_HISTORY
        vol = _vol(closes)
        ema_fast = _ema(closes[-30:], 8)
        ema_slow = _ema(closes[-60:], 21)
        trend = 0.0
        if ema_fast and ema_slow:
            trend = ema_fast / ema_slow - 1.0
        # Momentum per unit of realised vol, so a calm grinder outranks
        # a memecoin that merely thrashed harder.
        mom = (0.45 * r6 + 0.35 * r12 + 0.20 * r24) / (vol * 6.0)
        score = mom + 6.0 * trend
        return {"r3": r3, "r6": r6, "r12": r12, "r24": r24, "ready": ready,
                "vol": vol, "trend": trend, "score": score,
                "last": closes[-1],
                "prev": closes[-2] if len(closes) > 1 else closes[-1]}

    def regime_exposure(self, feats):
        """Total target exposure from market-wide agreement."""
        med12 = _median([f["r12"] for f in feats.values()])
        sol24 = feats.get("SOL", {}).get("r24", med12)
        breadth = (sum(1 for f in feats.values() if f["r12"] > 0)
                   / max(len(feats), 1))
        if med12 > 0.015 and sol24 > 0 and breadth >= 0.55:
            return 0.80
        if med12 > 0.0 and breadth >= 0.45:
            return 0.55
        if med12 > -0.02:
            return 0.22
        return 0.10

    def targets(self, feats):
        """Target weights: momentum sleeve + one reversal probe."""
        exposure = self.regime_exposure(feats)
        ranked = sorted(feats.items(),
                        key=lambda kv: (-kv[1]["score"], kv[0]))
        # Only names with genuinely positive, vol-adjusted momentum,
        # a full day of history, price above its slow EMA, and no
        # 24h damage still unfolding.
        picks = [(s, f) for s, f in ranked
                 if f["ready"] and f["score"] > 0.35 and 0 < f["r6"] < 0.06
                 and f["r12"] > 0 and f["r24"] > -0.02
                 and 0 < f["trend"] < 0.04][:3]
        out = {}
        if picks:
            strength = sum(max(f["score"], 0.05) for _, f in picks)
            for sym, f in picks:
                w = exposure * max(f["score"], 0.05) / strength
                # Cap well under the 25% harness cap: one name carrying
                # the whole exposure is how a bounce-top entry hurts.
                out[sym] = min(w, 0.22)
        # Reversal probe: washed out over 24h, turning up over 3h, and
        # not already a momentum pick.  One name, small, or none.
        med12 = _median([f["r12"] for f in feats.values()])
        probes = [(s, f) for s, f in ranked
                  if s not in out and f["ready"] and f["r24"] < -0.09
                  and f["r6"] > 0.008 and f["last"] > f["prev"]
                  and f["vol"] < 0.025 and med12 > -0.03]
        if probes:
            sym = min(probes, key=lambda kv: kv[1]["r24"])[0]
            out[sym] = REVERSAL_TARGET
        # No defensive toe-hold: a 5% placeholder that the model drops
        # again next bar just pays the round-trip fee for nothing.
        # Cash is the defensive position.
        return out

    # -- main decision ------------------------------------------------------
    def on_batch(self, batch):
        self.seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            if sym not in self.closes:
                self.closes[sym] = []
                if sym not in self.meta:
                    continue
            self.latest[sym] = bar
            self.closes[sym].append(float(int(bar["c"])))
            if len(self.closes[sym]) > 200:
                self.closes[sym] = self.closes[sym][-200:]
        account = batch.get("account", {})
        self.cash = int(account.get("cash_quote_units", self.cash))
        self.equity = int(account.get("equity_quote_units", self.equity))
        self.positions = {
            p["symbol"]: {"qty": int(p["qty"]),
                          "cost": int(p["cost_quote_units"])}
            for p in account.get("positions", []) if int(p["qty"]) > 0
        }
        for sym in list(self.entry_seq):
            if sym not in self.positions:
                del self.entry_seq[sym]
                self.peak_price.pop(sym, None)
        for sym in self.positions:
            if sym not in self.entry_seq:
                self.entry_seq[sym] = self.seq
                self.peak_price[sym] = self.closes[sym][-1] if self.closes[sym] else 0.0
            elif self.closes[sym]:
                self.peak_price[sym] = max(self.peak_price.get(sym, 0.0),
                                           self.closes[sym][-1])
        self.peak_equity = max(self.peak_equity, self.equity)

        if self.seq < self.warmup:
            return []

        feats = {}
        for sym in self.symbols:
            f = self.features(sym)
            if f is not None:
                feats[sym] = f
        if not feats or self.equity <= 0:
            return []

        orders = []

        def sell(sym, qty):
            if qty > 0:
                orders.append({"side": "sell", "symbol": sym,
                               "qty": str(int(qty)),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})

        # Drawdown circuit breaker: protect the guardrail and the rank.
        if (self.equity < DD_BREAKER * self.peak_equity
                and self.positions):
            for sym in sorted(self.positions):
                sell(sym, self.positions[sym]["qty"])
            self.pause_until = self.seq + DD_PAUSE_BARS
            self.peak_equity = self.equity
            return self._finish(orders)

        target = self.targets(feats)
        if self.seq < self.pause_until:
            target = {}
        # The scored final is 72 bars: new buys in its last stretch pay
        # round-trip costs with no time to earn them back.  Stop
        # opening after bar 64 (warmup excluded); exits still run, and
        # strong holds simply ride to the flatten.
        if self.seq - self.warmup >= 64 and self.orders_sent >= 8:
            target = {}

        # Exits first: stops, trailing give-back, take-profit trim,
        # stale holds, and names the model no longer wants.
        sold = set()
        for sym in sorted(self.positions):
            pos = self.positions[sym]
            val = self.value(sym, pos["qty"])
            f = feats.get(sym)
            held = self.seq - self.entry_seq.get(sym, self.seq)
            peak = self.peak_price.get(sym, 0.0)
            last = self.closes[sym][-1] if self.closes[sym] else 0.0
            exit_all = False
            if pos["cost"] > 0 and val < STOP_LOSS * pos["cost"]:
                exit_all = True
            elif (peak > 0 and pos["cost"] > 0
                    and val > TRAIL_ARM * pos["cost"] * (last / peak if peak else 1)
                    and last < TRAIL_GIVEBACK * peak):
                exit_all = True
            elif sym not in target and (f is None or f["score"] < 0.10
                                        or held >= MAX_HOLD_BARS):
                exit_all = True
            elif held >= MAX_HOLD_BARS and sym not in target:
                exit_all = True
            if exit_all:
                sell(sym, pos["qty"])
                sold.add(sym)
            elif pos["cost"] > 0 and val > TAKE_PROFIT * pos["cost"]:
                sell(sym, pos["qty"] // 2)
                sold.add(sym)

        # Guardrail honesty: the rules demand >=8 trades.  If the model
        # has been too patient deep into a 72-bar window, take small
        # defensive probes rather than failing the minimum outright.
        if self.orders_sent + len(orders) < 6 and self.seq >= 48 and not target:
            for sym in DEFENSIVE:
                if sym in feats and sym not in self.positions:
                    target[sym] = 0.05
                    break

        # Buys: move toward target weights, band + cooldown filtered.
        # Sell proceeds do not fund same-reply buys, so size off cash.
        cash_left = self.cash
        max_weight = int(self.caps.get("max_weight_bps", 2500)) / 10000.0
        for sym in sorted(target, key=lambda s: (-target[s], s)):
            if sym in sold and sym in self.positions:
                continue
            if self.seq - self.last_buy_seq.get(sym, -999) < COOLDOWN_BARS:
                continue
            want = target[sym] - self.weight(sym)
            if want < REBALANCE_BAND:
                continue
            room = (max_weight - 0.01 - self.weight(sym)) * self.equity
            spend = int(min(want * self.equity, room, cash_left * 0.98))
            if spend < MIN_NOTIONAL:
                continue
            orders.append({"side": "buy", "symbol": sym,
                           "notional_quote_units": str(spend),
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            cash_left -= spend
            self.last_buy_seq[sym] = self.seq
        return self._finish(orders)

    def _finish(self, orders):
        cap = int(self.caps.get("max_orders_per_bar", 16) or 16)
        orders = orders[:cap]
        for i, order in enumerate(orders):
            order["client_id"] = "o%d-%d" % (self.seq, i)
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
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot else []
            out.write(json.dumps(
                {"type": "reply", "seq": int(msg["seq"]), "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
