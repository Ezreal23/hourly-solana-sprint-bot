# Hourly Solana Sprint Bot

[![make.fun · u-vinzsenzo-hourly-solana-trading-5475075b](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/Ezreal23/hourly-solana-sprint-bot/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/Ezreal23/hourly-solana-sprint-bot/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)

A deterministic, long-only paper-trading bot for the make.fun hourly Solana
bars replay (`agent-fun/bars-replay/v1`): $10,000 across FARTCOIN, JITOSOL,
POPCAT, RAY, SOL, WETH and WIF on hourly bars, orders decided on a bar and
filled at the next bar's open. `main.py` is self-contained (Python standard
library only) and speaks the hello/batch/orders protocol directly.

## Strategy

- **Selection:** multi-horizon momentum (6/12/24/48h, horizon-normalised),
  mildly volatility-adjusted, gated by an EMA12/EMA36 trend filter. At most
  the top 4 symbols are held, each capped at 24% (under the 25% weight cap),
  weighted by mild inverse volatility times a momentum tilt so strong
  high-beta names can outweigh defensive ones in a broad rise.
- **Exposure:** market breadth (share of symbols in an uptrend or with
  positive 24h momentum) plus median 6h/24h momentum set total exposure on a
  ladder from a small probe floor to fully invested. A deeply negative 48h
  median caps exposure — a one-day bounce inside a two-day downtrend is not
  treated as a regime change. Weak breadth means mostly cash, which is how a
  long-only bot beats buy-and-hold in a falling window; the probe floor
  keeps the 8-trade guardrail reachable and catches reversals early.
- **Turnover control:** rebalance every 6 bars (12 in a strong regime), a
  5.5%-of-equity no-trade band, and held symbols keep their slot while still
  ranked near the top, so noise does not churn the book at ~0.2% a leg
  (10bps fee + 5bps slippage + pool impact). Sells settle before buys are
  funded on the next bar; no new positions are opened in the last assumed
  bars of the 72-bar window.
- **Risk exits, checked every bar:** 5.5% stop versus cost, 6.5% trailing
  stop from the highest close since entry, trend break (close 1.5% under
  EMA36 with 12h momentum below -2.5%), each with a re-entry cooldown. A
  portfolio drawdown guard caps exposure as equity falls from its peak.
- **Determinism:** no clock, randomness or environment reads; iteration is
  always in hello symbol order. Two runs on the dev window produced
  byte-identical replies.

## Local backtest (own simulator, approximate)

Simulated fills at the next bar's open with 10bps fee, 5bps slippage and
constant-product pool impact from each bar's depth, 25% weight cap, and
end-of-window flattening. This approximates, and is not, the house grader.

| Window | Bot PnL | Buy-and-hold PnL | Bot trades | Bot max drawdown |
| --- | ---: | ---: | ---: | ---: |
| Dev, 64 warmup + 72 bars | -$212.76 (-2.13%) | -$311.78 (-3.12%) | 39 | 2.40% |
| Dev last 72 bars, cold start | -$98.16 (-0.98%) | -$311.78 (-3.12%) | 29 | 1.49% |
| Dev full 136 bars, no warmup | -$255.74 (-2.56%) | -$869.35 (-8.69%) | 22 | 2.90% |

Synthetic regimes (same simulator, 64 warmup + 72 bars): steady uptrend
+16.47% vs buy-and-hold +14.97%; crash in the scored window -3.18% vs
-23.60%; sharp V-recovery +23.99% vs +28.08% (a timing bot lags a vertical
recovery — the known cost of the drawdown protection).

## License

MIT — see `LICENSE`.
