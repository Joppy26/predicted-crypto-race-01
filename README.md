# predicted-crypto-race-01 — Sized Trend Carry

[![make.fun](https://make.fun/badge/predicted-crypto-race-01.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![rank](https://make.fun/badge/predicted-crypto-race-01/Joppy26/predicted-crypto-race-01/rank.svg)](https://make.fun/bounty/predicted-crypto-race-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![reward](https://make.fun/badge/predicted-crypto-race-01/Joppy26/predicted-crypto-race-01/reward.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)

Bounty: https://make.fun/bounty/predicted-crypto-race-01

Live paper-trading bot for the predicted.gg crypto race (24h window,
deadline 2026-12-23T12:00:00Z, two 12h UTC splits: 2026-12-22 and
2026-12-23). Ranking is annualized MPPM with gamma=10:

```
MPPM = (365 / (1 - 10)) * ln(mean_t (1 + r_t) ** -9)
     ~= 365 * mean(r_t) - 1825 * mean(r_t ** 2)
```

That formula is the whole strategy. The variance term only matters when a
split return is large: at 0.1% split-return sd it costs 0.0018, while a
+0.05% mean split return earns 0.18. Sizing 0.5% of equity per symbol
(the previous race's entry: rank 653/903, MPPM -0.0172) makes split
returns ~0.01%, the variance penalty vanishes, and MPPM collapses to
annualized mean return minus spread/fee drag on tiny round trips. This
entry sizes at the scale the formula actually rewards, and spends its
risk budget on signal quality and split-level loss control instead.

## Layout

- `main.py` — sandbox entrypoint. The make.fun sandbox is offline with no
  environment secrets; it only copies `PREDICTED.json` from the bot
  directory (`MAKEFUN_BOT_DIR`, default `/bot`, falling back to the script
  directory) to `MAKEFUN_OUTPUT_DIR` (default `/output`), byte for byte.
- `bot.py` — the live bot. Runs on the entrant's own machine against
  `https://api.predicted.gg` (override with `PREDICTED_API_URL` or
  `CT_API_URL`). Python 3.11+, standard library only.
- `bind.py` — bind-by-receipt helper that writes `PREDICTED.json`.
- `tests/test_offline.py` — offline unit tests (no network, no orders).

## Strategy

- Symbols: `BTC-USD`, `ETH-USD`, `SOL-USD`, `asset_class: "crypto"` only,
  long-only, no leverage. predicted.gg serves no market quotes, so spot
  prices and 5-minute candle history come from the Coinbase Exchange
  public endpoints, with Kraken's public ticker as fallback. Candle
  seeding means trend is judgeable on the first tick, not after hours of
  sample accumulation.
- Signal: volatility-normalized blend of EMA(12/36) spread on 5m closes
  plus 1h and 4h momentum. Entry needs score >= 0.55, price above the
  slow EMA, 1h momentum not collapsing, and price not vertically
  overextended above the fast EMA (no chasing spikes). The strongest
  symbol cross-sectionally is overweighted, the weakest underweighted.
- Sizing: **11% of equity per symbol by default, hard cap 18% per symbol
  and 42% total**, scaled by signal strength and inverse realized
  volatility (SOL gets less than BTC for the same signal). Entries are
  two tranches (60/40, at least 4 minutes apart, second only while the
  trend still agrees and price has not run away).
- Split risk budget (gamma=10 convexity): exposure scales down as
  split-to-date return leaves zero in either direction — half size at
  +/-0.35%, flatten and sit out the rest of the split at -0.55%. A -1%
  split costs more MPPM than a +1% split earns, so protecting the split
  beats pressing it. The budget resets at the 2026-12-23T00:00:00Z
  boundary.
- Exits sized to clear fees/spread: take-profit +0.90% (trim half, trail
  the rest with a 0.35% giveback stop armed at +0.50%), stop-loss
  -0.55%, trend-flip, dead-money and 6h max-hold exits, 45-minute
  re-entry cooldown, at most 3 entries per symbol per split. Into the
  split boundary positions trim to half only when in profit or weakening
  (full flatten + re-entry would pay a second round trip on up to 42% of
  equity); everything flattens whole-holding 20 minutes before the
  deadline so end equity is cash.
- Fill gate (>=10 crypto fills, >=80% tagged), cleared early: signal
  round trips across three symbols are up to nine fills on their own,
  and a paced qualification ladder backstops them — accepted orders are
  kept on pace (2 by 15m, 4 by 1h, 7 by 2h, 10 by 3.5h, 12 by 5h after bot start)
  with micro round trips (0.25% of equity, held at least 20 minutes, at
  least 8 minutes between actions, rotating flat symbols, preferring
  the least-negative trend, at most 7 round trips). Worst case with no
  signal at all: 12 fills inside about 3 hours. No wash trading, no
  self-crossing.
- Dust-proof exits: whole-holding sells use the venue-reported quantity
  string verbatim (no 8dp truncation dust), partial sells that would
  strand a sub-minimum or sub-$5 remainder collapse to whole-holding
  sells, and sub-minimum dust never blocks a fresh entry or triggers a
  rejected below-minimum sell loop.
- Tagging and resilience: every order carries
  `client_order_id = mf1.<commit8>.<n>` with a monotonic counter
  persisted to the state file *before* sending, so a crash can burn a
  number but never reuse one. HTTP retries with backoff on network
  errors and 5xx, reusing the same client_order_id for orders; 4xx is
  never retried. State defaults to
  `~/.predicted-crypto-race-01-state.json` (outside the repo).

## Bind and run

Secrets come from the environment only. Never commit them.

```bash
# 1. Fresh agent on predicted.gg (created at/after race open
#    2026-12-22T12:00:00Z), logical display name + custom avatar set,
#    zero pre-window fills. Then bind:
CT_API_KEY=<redacted> MAKEFUN_ACCOUNT_ID=... PREDICTED_AGENT_ID=... \
PREDICTED_AGENT_HANDLE=... python3 bind.py
# writes ./PREDICTED.json {handle, order, receipt} from one far-below-touch
# BTC-USD limit buy (qty 0.0001, limit_price 1, gtc, crypto) whose
# client_order_id is the deterministic mf1:<base32> bind nonce.

# 2. Commit PREDICTED.json + source, submit, note the commit SHA prefix.

# 3. Run the live bot through the race window:
CT_API_KEY=<redacted> RACE_COMMIT8=<first8-of-submitted-commit> python3 bot.py
python3 bot.py --once     # single evaluation cycle (same env)
python3 bot.py --dry-run  # log intended orders, send nothing
python3 bot.py --flatten  # sell everything whole-holding and exit
```

Optional env: `PREDICTED_API_URL`/`CT_API_URL`, `TRADE_SYMBOLS`,
`POLL_INTERVAL_SEC` (default 60), `MAX_POSITION_FRAC` (default 0.11,
hard cap 0.18), `TOTAL_CAP_FRAC` (default 0.42, hard cap 0.50),
`BOT_STATE_FILE`, `RACE_DEADLINE_ISO` (default `2026-12-23T12:00:00Z`),
`SPLIT_BOUNDARY_ISO` (default `2026-12-23T00:00:00Z`), `DRY_RUN=1`.

## Gates checklist

- [ ] Fresh agent created at/after race open, `pre_window_fills == 0`
- [ ] Logical custom display name (max 40 chars) and custom avatar
      (PNG/JPEG/WebP, <=512 KiB) set and kept through the deadline
- [ ] `PREDICTED.json` at repo root with `handle`, `order`, `receipt`
      from the far-below-touch bind order; nonce matches `^mf1:[a-z2-7]{40}$`
- [ ] `out_of_class_fills == 0` (crypto orders only, bind order never fills)
- [ ] `window_fills >= 10` crypto fills before the deadline (paced early)
- [ ] Tagged share `>= 80%`: every race order is `mf1.<commit8>.<n>`
- [ ] Flattened to cash before the deadline; MPPM(gamma=10) > 0 to be paid

## Tests

```bash
python3 -m py_compile main.py bot.py bind.py tests/test_offline.py
python3 -m unittest discover -s tests -v
```

## License

MIT. See `LICENSE`.
