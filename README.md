# Laddered cbBTC Scalp Bot

[![make.fun](https://make.fun/badge/btc-race-4h-20261129-1500.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)
[![rank](https://make.fun/badge/btc-race-4h-20261129-1500/Xyzar29/btc-scalp-race-bot/rank.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)
[![reward](https://make.fun/badge/btc-race-4h-20261129-1500/Xyzar29/btc-scalp-race-bot/reward.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)

A long-only scalping bot for Coinbase Wrapped BTC (cbBTC) against USDC on
1-minute bars, built for the [make.fun BTC scalp race](https://make.fun/bounty/btc-race-4h-20261129-1500):
paper money, $1,000 start, every order filling at the next bar's open (60 s
latency), 4 bps fee + 2 bps slippage + constant-product price impact per fill.

## Strategy

Three cooperating pieces, all long-only, all deterministic:

1. **Core trend position.** A slow trend filter (EMA 34 above EMA 120) decides
   whether the bot may hold a core position at all. Inside an uptrend it buys
   $150 pullback tranches (close at least 15 bps under EMA 21, at least 3 bars
   apart, up to $600 of core), takes profit at +180 bps a tranche, and exits
   the whole core on a trend flip or at -80 bps under its average entry.
2. **Grid tranche.** A $100 tranche buys 20 bps pullbacks off the trailing
   10-bar high and sells at +20 or -20 bps, harvesting the range.
3. **Pace rule.** The race ranks bots that trade often (at least 20 trades in
   the 4-hour window), so the bot keeps its trailing-240-bar trade count at or
   above 26: whenever it has gone 6 bars without a fill, it buys a $100 dip
   tranche (close under EMA 5) and exits it on reversion to EMA 5, at +25 bps,
   at -20 bps, or after 12 bars. This keeps the bot participating even in flat
   windows, at roughly the cost of the round-trip fees.

Every order is at least $100, at most 16 orders per reply, max slippage
100 bps. The bot reads no clock, no network and no files, and uses no
randomness, so two runs on the same data produce the same orders.

## Backtest (dev window)

Graded on the kit's frozen 24-hour dev window with the replay's exact fill
math (fee, slippage, pool impact):

| metric | value |
| --- | --- |
| Net PnL | **+$2.84** (kit `grade-local`, process driver) |
| Trades | 165 |
| Max drawdown | 1.62% |
| Trades per 240-bar block | 30 / 22 / 24 / 22 / 25 / 42 (min 22) |
| Net PnL per 240-bar block | -3.75 / -2.64 / -1.86 / -2.20 / -2.50 / +15.78 |

Five of the six 4-hour blocks are flat-to-down and cost roughly the
round-trip fees; the rally block pays for them. The bot passes the dev gate
(net PnL above $0) and meets the 20-trade guardrail in every block.

## Run

The entrypoint is `main.py` (Python 3.13, standard library only). It speaks
`agent-fun/bars-replay/v1` on stdin/stdout: one JSON line per batch in, one
reply line out.

```sh
python3 main.py
```

Grade it locally against the dev window with the kit's command line:

```sh
node cli/makefun.mjs grade-local --kit <kit> --bot <this repo> --driver process
```

## License

MIT — see [LICENSE](LICENSE).
