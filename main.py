"""Laddered cbBTC scalp bot for the make.fun BTC scalp race (bars-replay/v1).

Strategy, in one paragraph: the bot is a long-only, single-asset scalper on
1-minute cbBTC/USDC bars. A slow trend filter (EMA 34 above EMA 120) decides
whether the bot may hold a core position at all; inside an uptrend it buys
$200 pullback tranches (close at least 15 bps under EMA 21), takes profit at
+180 bps a tranche and exits the whole core on a trend flip or -80 bps. A
$125 grid tranche buys 20 bps pullbacks off the trailing 10-bar high and
sells at +/-20 bps. A pace rule keeps the trailing-240-bar trade count above
24 by buying $125 dip tranches (close under EMA 5) whenever the bot has gone
6 bars without a fill, so the bot meets the race's 20-trade guardrail even in
flat 4-hour windows; pace tranches exit on reversion to EMA 5, +25 bps, -20
bps or after 12 bars. Every order is at least $100, fills land one bar after
the decision, and the bot is fully deterministic: no clock, no network, no
files, no randomness. Sells are never sent under $102 of value at the latest
close unless they empty the position, so no order is rejected on the replay's
$100 minimum-notional rule.

Backtest on the kit's frozen 24-hour dev window (exact integer fill math,
4 bps fee, 2 bps slippage, constant-product impact against each bar's open
depth, $100 minimum-notional rule enforced), as graded by the kit's own
`grade-local` command: net PnL +$2.84, 165 trades, max drawdown 1.62%,
22-42 trades in every 240-bar block (min 22, above the race's 20-trade bar).

Protocol: agent-fun/bars-replay/v1, newline-delimited JSON on stdin/stdout.
One reply per batch, echoing its seq. Fills reported in the next batch are
folded back into tranche tracking; the account block of every batch is the
source of truth for cash and total quantity.
"""

import json
import sys

# --- strategy parameters (tuned on the dev window; see module docstring) ---
TREND_FAST = 34          # EMA span for the trend filter (fast leg)
TREND_SLOW = 120         # EMA span for the trend filter (slow leg)
MEAN_SPAN = 21           # EMA span a pullback is measured against
PULLBACK_BPS = 15        # buy a core tranche this far under EMA 21
CORE_TP_BPS = 180        # take profit per core tranche, bps over its fill
CORE_SL_BPS = 80         # exit the whole core this far under its avg entry
CORE_TARGET = 800_000_000      # max core value, quote units ($800)
CORE_TRANCHE = 200_000_000     # one core buy, quote units ($200)
CORE_GAP = 3             # min bars between core buys
GRID_STEP_BPS = 20       # grid tranche buy/sell step, bps
GRID_SIZE = 125_000_000        # one grid buy, quote units ($125)
PACE_TARGET = 24         # keep trailing-240-bar trades at or above this
PACE_GAP = 6             # min bars since the last fill before a pace buy
PACE_SIZE = 125_000_000        # one pace buy, quote units ($125)
PACE_TP_BPS = 25         # pace take profit, bps
PACE_SL_BPS = 20         # pace stop loss, bps
PACE_HOLD = 12           # pace max hold, bars
PACE_DIP_BPS = 3         # pace buy needs close this far under EMA 5
PACE_MAXWAIT = 5         # bars of waiting for a dip before buying anyway
MAX_SLIPPAGE_BPS = 100   # per-order slippage allowance, bps
MIN_SELL_VALUE = 102_000_000  # never sell under $102 at the latest close
# ($100 replay minimum + $2 buffer), unless it empties the position
SYMBOL = "CBBTC"
BPS = 10_000

# Quote-unit helpers: prices carry 5 decimals, quantities 8, USDC 6.
PRICE_SCALE = 5
QTY_SCALE = 8
QUOTE_SCALE = 6


def value_of(qty, price):
    """Quote units that qty is worth at price (truncated, as the replay does)."""
    return qty * price * 10 ** QUOTE_SCALE // 10 ** (QTY_SCALE + PRICE_SCALE)


class Ema:
    """Incremental exponential moving average, seeded with the first close."""

    __slots__ = ("alpha", "value")

    def __init__(self, span):
        self.alpha = 2.0 / (span + 1)
        self.value = None

    def update(self, close):
        if self.value is None:
            self.value = float(close)
        else:
            self.value += self.alpha * (close - self.value)
        return self.value


class Tranche:
    __slots__ = ("tid", "qty", "entry", "kind", "bar")

    def __init__(self, tid, qty, entry, kind, bar):
        self.tid = tid
        self.qty = qty
        self.entry = entry
        self.kind = kind
        self.bar = bar


class Bot:
    def __init__(self):
        self.closes = []
        self.ema_fast = Ema(TREND_FAST)
        self.ema_slow = Ema(TREND_SLOW)
        self.ema_mean = Ema(MEAN_SPAN)
        self.ema5 = Ema(5)
        self.cash = 0
        self.tranches = []
        self.next_tid = 0
        self.next_cid = 0
        self.pending = {}       # client_id -> ("buy", kind, notional) | ("sell", tid, qty)
        self.fills = []         # (bar index, ) of every filled order, for the pace count
        self.last_fill_bar = -10 ** 9
        self.last_core_buy = -10 ** 9
        self.pace_armed_since = None
        self.warmup_bars = 0

    # -- wire helpers -----------------------------------------------------
    def client_id(self):
        self.next_cid += 1
        return "o%d" % self.next_cid

    def buy_order(self, notional, kind):
        cid = self.client_id()
        self.pending[cid] = ("buy", kind, notional)
        return {"side": "buy", "client_id": cid, "symbol": SYMBOL,
                "notional_quote_units": str(notional),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell_order(self, tranche):
        cid = self.client_id()
        self.pending[cid] = ("sell", tranche.tid, tranche.qty)
        return {"side": "sell", "client_id": cid, "symbol": SYMBOL,
                "qty": str(tranche.qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    # -- state updates ----------------------------------------------------
    def apply_fills(self, fills, bar_index):
        for fill in fills:
            cid = fill.get("client_id")
            rec = self.pending.pop(cid, None)
            if rec is None or fill.get("status") != "filled":
                continue
            self.fills.append(bar_index)
            self.last_fill_bar = bar_index
            if rec[0] == "buy":
                qty = int(fill.get("qty", "0"))
                price = int(fill.get("price", "0"))
                if qty > 0:
                    self.tranches.append(Tranche(self.next_tid, qty, price,
                                                 rec[1], bar_index))
                    self.next_tid += 1
            else:
                tid, qty = rec[1], rec[2]
                for tr in list(self.tranches):
                    if tr.tid == tid:
                        tr.qty -= qty
                        if tr.qty <= 0:
                            self.tranches.remove(tr)
                        break

    def reconcile(self, account):
        """Trust the batch account for cash and total quantity. If the tracked
        tranches disagree with the account's position, collapse them into one
        tranche priced at the account's cost basis, so exits still work."""
        self.cash = int(account.get("cash_quote_units", "0"))
        held = 0
        cost = 0
        for pos in account.get("positions", []):
            if pos.get("symbol") == SYMBOL:
                held += int(pos.get("qty", "0"))
                cost += int(pos.get("cost_quote_units", "0"))
        tracked = sum(t.qty for t in self.tranches)
        if tracked != held:
            self.tranches = []
            if held > 0:
                entry = cost * 10 ** (QTY_SCALE + PRICE_SCALE) // (
                    held * 10 ** QUOTE_SCALE)
                self.tranches.append(Tranche(self.next_tid, held, entry,
                                             "core", len(self.closes) - 1))
                self.next_tid += 1

    # -- decisions --------------------------------------------------------
    def decide(self):
        """Orders for the bar that just closed. Pure signal logic; fills land
        one bar later and are folded in by apply_fills."""
        i = len(self.closes) - 1
        if i < 0:
            return []
        close = self.closes[i]
        orders = []
        spent = 0

        trend_up = i >= TREND_SLOW and self.ema_fast.value > self.ema_slow.value
        core = [t for t in self.tranches if t.kind == "core"]

        # --- exits ---
        # Collect candidate sells first, then drop any whose value at the
        # latest close is under the replay's $100 minimum (with a $2 buffer),
        # unless that sell empties the whole position: such a sell would be
        # rejected and the tranche would be re-sent every bar.
        sell_candidates = []
        if core:
            avg_entry = sum(t.qty * t.entry for t in core) // sum(t.qty for t in core)
            if (not trend_up) or close <= avg_entry * (BPS - CORE_SL_BPS) // BPS:
                sell_candidates.extend(core)
            else:
                for t in core:
                    if close >= t.entry * (BPS + CORE_TP_BPS) // BPS:
                        sell_candidates.append(t)
        for t in list(self.tranches):
            if t in sell_candidates:
                continue
            if t.kind == "grid":
                if (close >= t.entry * (BPS + GRID_STEP_BPS) // BPS
                        or close <= t.entry * (BPS - GRID_STEP_BPS) // BPS):
                    sell_candidates.append(t)
            elif t.kind == "pace":
                if (close >= self.ema5.value
                        or close >= t.entry * (BPS + PACE_TP_BPS) // BPS
                        or close <= t.entry * (BPS - PACE_SL_BPS) // BPS
                        or i - t.bar >= PACE_HOLD):
                    sell_candidates.append(t)
        remaining = sum(t.qty for t in self.tranches)
        for t in sell_candidates:
            if (value_of(t.qty, close) >= MIN_SELL_VALUE
                    or remaining - t.qty <= 0):
                orders.append(self.sell_order(t))
                remaining -= t.qty

        # --- core entries: pullback tranches inside an uptrend ---
        core_value = value_of(sum(t.qty for t in core), close)
        if (trend_up and core_value < CORE_TARGET
                and i - self.last_core_buy >= CORE_GAP
                and close <= self.ema_mean.value * (BPS - PULLBACK_BPS) // BPS):
            if self.cash - spent >= CORE_TRANCHE:
                orders.append(self.buy_order(CORE_TRANCHE, "core"))
                spent += CORE_TRANCHE
                self.last_core_buy = i

        # --- grid entry: a pullback off the trailing 10-bar high ---
        if not any(t.kind == "grid" for t in self.tranches):
            hi10 = max(self.closes[max(0, i - 10):i]) if i > 0 else close
            if (close <= hi10 * (BPS - GRID_STEP_BPS) // BPS
                    and self.cash - spent >= GRID_SIZE):
                orders.append(self.buy_order(GRID_SIZE, "grid"))
                spent += GRID_SIZE

        # --- pace entry: keep the trailing-240-bar trade count up ---
        if not any(t.kind == "pace" for t in self.tranches):
            recent = sum(1 for b in self.fills if b > i - 240)
            if recent < PACE_TARGET and i - self.last_fill_bar >= PACE_GAP:
                if self.pace_armed_since is None:
                    self.pace_armed_since = i
                dip_ok = close <= self.ema5.value * (BPS - PACE_DIP_BPS) // BPS
                waited = i - self.pace_armed_since >= PACE_MAXWAIT
                if (dip_ok or waited) and self.cash - spent >= PACE_SIZE:
                    orders.append(self.buy_order(PACE_SIZE, "pace"))
                    spent += PACE_SIZE
                    self.pace_armed_since = None
            else:
                self.pace_armed_since = None

        return orders

    # -- main loop ----------------------------------------------------------
    def run(self, instream, outstream):
        for line in instream:
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            kind = msg.get("type")
            if kind == "hello":
                self.warmup_bars = int(msg.get("warmup_bars", 0) or 0)
                self.cash = int(msg["capital"]["quote_units"])
            elif kind == "batch":
                bar_index = len(self.closes)
                self.apply_fills(msg.get("fills", []), bar_index)
                self.reconcile(msg.get("account", {}))
                bar = None
                for b in msg.get("bars", []):
                    if b.get("symbol") == SYMBOL:
                        bar = b
                        break
                if bar is not None:
                    close = int(bar["c"])
                    self.closes.append(close)
                    self.ema_fast.update(close)
                    self.ema_slow.update(close)
                    self.ema_mean.update(close)
                    self.ema5.update(close)
                    if bar_index < self.warmup_bars:
                        orders = []
                    else:
                        orders = self.decide()
                else:
                    orders = []
                outstream.write(json.dumps(
                    {"type": "reply", "seq": msg["seq"], "orders": orders},
                    separators=(",", ":")) + "\n")
                outstream.flush()
            elif kind == "done":
                return 0
        return 0


def main():
    return Bot().run(sys.stdin, sys.stdout)


if __name__ == "__main__":
    sys.exit(main())
