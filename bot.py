"""Live paper-trading bot for predicted-crypto-race-01 (Python 3.11+, stdlib only).

Runs OUTSIDE the make.fun sandbox, on the entrant's own machine, against the
predicted.gg paper venue. The sandbox entrypoint (``main.py``) never trades.

Why this sizing (the race-02 lesson)
------------------------------------
Ranking is annualized MPPM(gamma=10) over two 12h UTC splits:

    MPPM = (365 / (1 - 10)) * ln(mean_t (1 + r_t) ** -9)
         ~= 365 * mean(r_t) - 1825 * mean(r_t ** 2)      (small r_t)

The variance term only bites when a split return is large: at a split-return
sd of 0.1% it costs 0.0018, while a +0.05% mean split return earns 0.18.
Race-02 sized 0.5% of equity per symbol (1.5% total), so its split returns
were ~0.01% in magnitude, the variance penalty was effectively zero, and
MPPM was just annualized mean return -- which spread/fee drag on many tiny
round trips pushed negative (rank 653/903, MPPM -0.0172). The starter kit's
own default is 15% per symbol. This bot therefore sizes like it means it,
while still respecting gamma=10 convexity on the downside:

* base target 11% of equity per symbol, hard cap 18% per symbol and 42%
  total, scaled by signal strength and inverse realized volatility
  (SOL is higher-beta than BTC, so it gets less, not the same);
* a split risk budget: as split-to-date return moves away from zero in
  either direction, target exposure scales down (protect a good split,
  stop digging in a bad one -- a -1% split costs more MPPM than a +1%
  split earns). At -0.55% split return it flattens and sits out the rest
  of that split except micro qualification trades;
* fewer, larger, longer trades so a round trip can clear fees/spread:
  take-profit +0.90% (trim half, trail the rest), stop -0.55%, trailing
  giveback exit, max hold 6h, 45-minute re-entry cooldown. A 0.35%
  take-profit (race-02) cannot beat a realistic 0.1-0.3% round-trip cost.

Signal (predicted.gg serves no quotes)
--------------------------------------
External spot from Coinbase Exchange public endpoints (Kraken ticker as
fallback). History is seeded instantly from Coinbase 5-minute candles, so
the bot can judge trend on tick one instead of waiting hours to accumulate
samples (another race-02 flaw: it was blind for its first ~2 hours).
Score = vol-normalized blend of EMA(12/36) spread on 5m closes, 1h and 4h
momentum. Entries need score >= 0.55, price above the slow EMA, 1h momentum
not collapsing, and price not vertically overextended above the fast EMA
(no chasing spikes). Cross-sectionally the strongest symbol is overweighted
and the weakest underweighted.

Fill gate without churn (>=10 crypto fills, >=80% tagged)
---------------------------------------------------------
Signal entries are two tranches (60/40, >=4 minutes apart) and exits are
whole-holding sells, so one round trip across three symbols is up to nine
fills. On top of that a paced qualification ladder guarantees the gate
early: if accepted orders lag the pace targets (2 by 15m, 4 by 1h, 7 by 2h, 10 by
3.5h, 12 by 5h after bot start) the bot runs micro round trips (0.25% of
equity, held >=20 minutes, >=8 minutes between actions, rotating flat
symbols, preferring the least-negative trend). Worst case (no signal at
all) that is 12 fills inside ~3 hours, each with real market exposure.
No wash trading, no self-crossing, stops as soon as pace is met.

Dust-proof exits (the other race-02 bug)
----------------------------------------
Race-02 truncated sell quantities to 8dp, leaving 1e-8 dust that then
blocked re-entry (qty > 0 looked like a position) and produced rejected
below-minimum sells. Here: sells of a whole holding use the exact quantity
string reported by the venue; partial sells that would leave a sub-minimum
or sub-$5 remainder become whole-holding sells; sub-minimum dust is ignored
for entry purposes (a new buy simply adds to it and the next whole-holding
sell clears it) and is never sell-attempted in a rejection loop.

Split boundary and deadline
---------------------------
Flattening fully at the 00:00Z split boundary and re-entering would pay a
second round trip of spread/fees on up to 42% of equity. Instead the bot
trims to at most half size in the last 30 minutes of split 1 when a
position is in profit or its trend has weakened, keeps a strong-trend core,
and re-judges exposure on fresh split-2 signal with the split risk budget
reset. Everything is flattened whole-holding 20 minutes before the
deadline so end equity is cash.

Tagging / idempotency / resilience
----------------------------------
Every order carries ``client_order_id = mf1.<commit8>.<n>`` with ``n``
persisted to the state file (outside the repo) *before* sending: a crash
burns a number, never reuses one. HTTP calls retry with backoff on network
errors and 5xx; order retries reuse the same client_order_id so a timeout
after acceptance cannot double-fill. A position that appears after an
ambiguous order failure is adopted and managed by the normal exit rules.

Environment (secrets from the environment only, never committed):
  CT_API_KEY                    required, predicted.gg agent API key
  RACE_COMMIT8                  required, first 8 hex chars of submitted commit
  PREDICTED_API_URL/CT_API_URL  API base (default https://api.predicted.gg)
  TRADE_SYMBOLS                 default BTC-USD,ETH-USD,SOL-USD
  POLL_INTERVAL_SEC             default 60
  MAX_POSITION_FRAC             default 0.11, hard-capped at 0.18
  TOTAL_CAP_FRAC                default 0.42, hard-capped at 0.50
  BOT_STATE_FILE                default ~/.predicted-crypto-race-01-state.json
  RACE_DEADLINE_ISO             default 2026-12-23T12:00:00Z
  SPLIT_BOUNDARY_ISO            default 2026-12-23T00:00:00Z
  DRY_RUN=1                     log intended orders, send nothing

Usage:  python3 bot.py [--once] [--dry-run] [--flatten]
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
DEFAULT_API_BASE = "https://api.predicted.gg"
DEFAULT_DEADLINE = "2026-12-23T12:00:00Z"
DEFAULT_SPLIT_BOUNDARY = "2026-12-23T00:00:00Z"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")

# Sizing / risk constants (see module docstring for the reasoning).
HARD_CAP_FRAC = 0.18           # never more than 18% of equity in one symbol
TOTAL_HARD_CAP_FRAC = 0.50     # never more than 50% of equity exposed
DEFAULT_BASE_FRAC = 0.11
QUAL_FRAC = 0.0025             # qualification micro-trade: 0.25% of equity
MIN_NOTIONAL_USD = 10.00       # skip orders below this notional
DUST_NOTIONAL_USD = 5.00       # remainders below this are dust: sell whole
FILL_TARGET = 14               # accepted-order target (gate is 10 fills;
                               # buffer for the untagged bind order + rejects)
MAX_QUAL_ROUND_TRIPS = 7
QUAL_MIN_HOLD_SEC = 20 * 60
QUAL_MIN_INTERVAL_SEC = 8 * 60
TRANCHE_INTERVAL_SEC = 4 * 60
TAKE_PROFIT = 0.0090           # +0.90%: trim half, trail the rest
STOP_LOSS = -0.0055            # -0.55%
TRAIL_ARM = 0.0050             # trailing stop arms after +0.50% peak gain
TRAIL_GIVEBACK = 0.0035        # exit if gain falls 0.35% from peak
MAX_HOLD_SEC = 6 * 3600
REENTRY_COOLDOWN_SEC = 45 * 60
MAX_ENTRIES_PER_SPLIT = 3
FLATTEN_BEFORE_DEADLINE_SEC = 20 * 60
SPLIT_TRIM_WINDOW_SEC = 30 * 60
ENTRY_SCORE = 0.55
EXIT_SCORE = -0.35
REF_VOL_5M = 0.0009            # reference 5m realized vol for scaling
HISTORY_CAP = 400              # 5m closes kept (~33 hours)
CANDLE_GRANULARITY_SEC = 300

# Conservative venue minimum quantities. The bind order itself uses
# 0.0001 BTC, so BTC's minimum is at most that. Sells below these are
# never attempted (they would only be rejected); buys are bumped above.
MIN_QTY = {"BTC-USD": Decimal("0.0001"), "ETH-USD": Decimal("0.001"),
           "SOL-USD": Decimal("0.01")}
DEFAULT_MIN_QTY = Decimal("0.0001")

KRAKEN_PAIRS = {"BTC-USD": "XBTUSD", "ETH-USD": "ETHUSD", "SOL-USD": "SOLUSD"}


# --------------------------------------------------------------------------
# Pure helpers (unit-tested offline)
# --------------------------------------------------------------------------

def ema(values: list[float], span: int) -> float:
    if not values:
        raise ValueError("ema of empty series")
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for value in values[1:]:
        out = alpha * value + (1.0 - alpha) * out
    return out


def realized_vol(prices: list[float]) -> float:
    """Stdev of log returns between consecutive samples (0 if too short)."""
    if len(prices) < 3:
        return 0.0
    returns = [math.log(b / a) for a, b in zip(prices, prices[1:]) if a > 0 and b > 0]
    if len(returns) < 2:
        return 0.0
    mean = sum(returns) / len(returns)
    return math.sqrt(sum((r - mean) ** 2 for r in returns) / len(returns))


@dataclass
class Signal:
    score: float = 0.0
    vol_5m: float = 0.0
    mom_1h: float = 0.0
    mom_4h: float = 0.0
    overextended: bool = False
    above_slow_ema: bool = False
    ready: bool = False


def compute_signal(closes: list[float]) -> Signal:
    """Vol-normalized trend score from 5m closes. Needs >= 49 closes (4h)."""
    if len(closes) < 49 or closes[-1] <= 0:
        return Signal(vol_5m=realized_vol(closes[-49:]) if len(closes) >= 3 else 0.0)
    price = closes[-1]
    vol = max(realized_vol(closes[-49:]), 1e-6)
    fast = ema(closes[-49:], 12)
    slow = ema(closes[-49:], 36)
    vol_1h = vol * math.sqrt(12)
    ema_norm = ((fast - slow) / slow) / vol_1h if slow > 0 else 0.0
    mom_1h = math.log(price / closes[-13])
    mom_4h = math.log(price / closes[-49])
    score = (0.5 * ema_norm + 0.3 * (mom_1h / vol_1h)
             + 0.2 * (mom_4h / (vol * math.sqrt(48))))
    score = max(-3.0, min(3.0, score))
    # Overextension = a vertical 15-minute spike, not mere distance above
    # the fast EMA (a smooth trend sits above its EMA structurally).
    spike_15m = math.log(price / closes[-4])
    overextended = spike_15m > max(0.006, 3.0 * vol * math.sqrt(3))
    return Signal(score=score, vol_5m=vol, mom_1h=mom_1h, mom_4h=mom_4h,
                  overextended=overextended,
                  above_slow_ema=price > slow, ready=True)


def entry_ok(sig: Signal) -> bool:
    return (sig.ready and sig.score >= ENTRY_SCORE and sig.above_slow_ema
            and sig.mom_1h > -0.002 and not sig.overextended)


def vol_scalar(vol_5m: float) -> float:
    """Inverse-vol sizing: calm markets may scale up a little, wild ones
    scale down a lot. Bounded so one quiet hour cannot lever the book."""
    if vol_5m <= 0:
        return 1.0
    return max(0.45, min(1.15, REF_VOL_5M / vol_5m))


def signal_scalar(score: float) -> float:
    """0 at the entry threshold edge cases aside: full size needs a
    genuinely strong score, marginal signals get roughly half size."""
    return max(0.45, min(1.0, 0.45 + 0.35 * score))


def target_fraction(base_frac: float, sig: Signal, cross_rank: int = 1,
                    n_symbols: int = 3) -> float:
    """Per-symbol equity fraction before the total cap and split budget."""
    base = min(max(base_frac, 0.0), HARD_CAP_FRAC)
    frac = base * vol_scalar(sig.vol_5m) * signal_scalar(sig.score)
    if n_symbols > 1:
        if cross_rank == 0:
            frac *= 1.15          # strongest trend gets the overweight
        elif cross_rank == n_symbols - 1:
            frac *= 0.80          # weakest trend is underweighted
    return min(frac, HARD_CAP_FRAC)


def split_risk_scale(split_return: float) -> float:
    """Exposure multiplier from split-to-date return.

    Gamma=10 convexity: protect a winning split and stop digging in a
    losing one. 1.0 near zero, 0.5 at +/-0.35%, 0 at -0.55% (sit out),
    floored at 0.35 on the winning side so a good split can still add a
    little on fresh strong signal in its second half."""
    if split_return <= -0.0055:
        return 0.0
    if split_return < 0:
        return max(0.0, 1.0 + split_return / 0.007)      # -0.35% -> 0.5
    return max(0.35, 1.0 - split_return / 0.007)         # +0.35% -> 0.5


def exit_reason(entry_price: float, price: float, peak_price: float,
                held_sec: float, score: float) -> str | None:
    if entry_price <= 0 or price <= 0:
        return None
    pnl = price / entry_price - 1.0
    peak_gain = (peak_price / entry_price - 1.0) if peak_price > 0 else pnl
    if pnl <= STOP_LOSS:
        return "stop-loss"
    if peak_gain >= TRAIL_ARM and pnl <= peak_gain - TRAIL_GIVEBACK:
        return "trailing-stop"
    if held_sec >= MAX_HOLD_SEC:
        return "max-hold"
    if score <= EXIT_SCORE:
        return "trend-flip"
    if held_sec >= 3 * 3600 and abs(pnl) < 0.0008 and score < 0.3:
        return "dead-money"
    return None


def min_qty(symbol: str) -> Decimal:
    return MIN_QTY.get(symbol, DEFAULT_MIN_QTY)


def is_dust(symbol: str, qty: Decimal, price: float) -> bool:
    """A holding too small to sell or to matter: never blocks entry,
    never gets a sell attempt that the venue would reject."""
    if qty <= 0:
        return True
    return qty < min_qty(symbol) or float(qty) * price < DUST_NOTIONAL_USD


def plan_sell(symbol: str, qty_raw: str, price: float,
              fraction: float = 1.0) -> str | None:
    """Exact sell quantity string, or None if no sell should be attempted.

    Whole-holding sells return the venue-reported quantity string verbatim
    (normalized only in formatting), so no 8dp truncation dust is left.
    Partial sells that would leave a sub-minimum / dust remainder, or are
    themselves sub-minimum, collapse to a whole-holding sell when the
    intent is an exit (fraction >= 0.5) and are skipped for small trims.
    """
    try:
        qty = Decimal(str(qty_raw))
    except InvalidOperation:
        return None
    if qty <= 0 or price <= 0:
        return None
    if qty < min_qty(symbol):
        return None                      # dust: a sell would be rejected
    whole = format_decimal_qty(qty)
    if fraction >= 0.999:
        return whole
    sell = qty * Decimal(str(fraction))
    remainder = qty - sell
    if remainder < min_qty(symbol) or float(remainder) * price < DUST_NOTIONAL_USD:
        return whole                     # never strand a dust remainder
    if sell < min_qty(symbol) or float(sell) * price < MIN_NOTIONAL_USD:
        return whole if fraction >= 0.5 else None
    # Quantize partial sells DOWN to 8dp so we never sell more than held;
    # the remainder check above guarantees what is left is sellable later.
    sell = sell.quantize(Decimal("0.00000001"), rounding="ROUND_DOWN")
    if sell <= 0:
        return whole if fraction >= 0.5 else None
    return format_decimal_qty(sell)


def format_decimal_qty(qty: Decimal) -> str:
    text = format(qty.normalize(), "f") if qty == qty.normalize() else format(qty, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def buy_notional(equity: float, frac: float, symbol: str, price: float) -> float:
    """Notional for a buy, bumped so the resulting quantity clears the
    venue minimum with headroom, floored at the minimum notional."""
    notional = max(equity * frac, MIN_NOTIONAL_USD)
    if price > 0:
        notional = max(notional, float(min_qty(symbol)) * price * 1.25)
    return round(notional, 2)


# Qualification pace: (elapsed hours since bot start, accepted orders wanted)
QUAL_PACE = [(0.25, 2), (1.0, 4), (2.0, 7), (3.5, 10), (5.0, 12)]


def qual_pace_target(elapsed_sec: float, hours_to_deadline: float) -> int:
    target = 0
    for hours, wanted in QUAL_PACE:
        if elapsed_sec >= hours * 3600:
            target = wanted
    if hours_to_deadline < 6.0:
        target = max(target, 12)
    if hours_to_deadline < 3.0:
        target = max(target, FILL_TARGET)
    return target


def parse_coinbase_ticker(doc: dict) -> float | None:
    try:
        price = float(doc["price"])
    except (KeyError, TypeError, ValueError):
        return None
    return price if price > 0 else None


def parse_coinbase_candles(doc: object) -> list[tuple[int, float]]:
    """Coinbase candles: [[time, low, high, open, close, volume], ...]
    newest first. Returns [(bucket_ts, close), ...] oldest first."""
    out: list[tuple[int, float]] = []
    if not isinstance(doc, list):
        return out
    for row in doc:
        try:
            ts, close = int(row[0]), float(row[4])
        except (TypeError, ValueError, IndexError):
            continue
        if close > 0:
            out.append((ts, close))
    out.sort()
    deduped: list[tuple[int, float]] = []
    for ts, close in out:
        if deduped and deduped[-1][0] == ts:
            deduped[-1] = (ts, close)
        else:
            deduped.append((ts, close))
    return deduped[-HISTORY_CAP:]


def parse_kraken_ticker(doc: dict) -> float | None:
    try:
        result = doc["result"]
        key = next(iter(result))  # Kraken renames pairs, e.g. XXBTZUSD
        price = float(result[key]["c"][0])
    except (KeyError, TypeError, ValueError, StopIteration, IndexError):
        return None
    return price if price > 0 else None


def parse_equity(account: dict) -> float | None:
    for key in ("equity", "total_equity", "balance", "cash", "buying_power"):
        try:
            value = float(account[key])
        except (KeyError, TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def parse_positions(doc: object) -> dict[str, dict]:
    """Positions keyed by symbol, keeping the venue's exact qty string."""
    items: list = []
    if isinstance(doc, dict):
        raw = doc.get("items") or doc.get("positions") or []
        items = raw if isinstance(raw, list) else []
    elif isinstance(doc, list):
        items = doc
    out: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict) or "symbol" not in item:
            continue
        qty_raw = "0"
        for key in ("qty", "quantity", "shares"):
            if key in item and item[key] is not None:
                qty_raw = str(item[key])
                break
        try:
            qty = Decimal(qty_raw)
        except InvalidOperation:
            qty = Decimal("0")
            qty_raw = "0"

        def num(*keys: str) -> float | None:
            for key in keys:
                try:
                    return float(item[key])
                except (KeyError, TypeError, ValueError):
                    continue
            return None

        out[str(item["symbol"])] = {
            "qty": qty,
            "qty_raw": qty_raw,
            "avg_entry": num("avg_entry_price", "average_entry_price",
                             "entry_price", "cost_basis"),
            "mark_price": num("mark_price", "current_price", "price"),
        }
    return out


# --------------------------------------------------------------------------
# Config and state
# --------------------------------------------------------------------------

@dataclass
class Config:
    api_key: str
    commit8: str
    base_url: str
    symbols: list[str]
    poll_sec: int
    base_frac: float
    total_cap_frac: float
    state_path: Path
    deadline_ts: float
    split_boundary_ts: float
    dry_run: bool = False


def _parse_iso(raw: str) -> float:
    moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def load_config(dry_run: bool) -> Config:
    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not api_key:
        raise SystemExit("missing required environment variable: CT_API_KEY")
    if not COMMIT8_RE.match(commit8):
        raise SystemExit("RACE_COMMIT8 must be exactly 8 hex characters from the submitted commit SHA")
    base = os.environ.get("PREDICTED_API_URL", "").strip() or os.environ.get("CT_API_URL", "").strip()
    symbols = [s.strip().upper() for s in
               os.environ.get("TRADE_SYMBOLS", "BTC-USD,ETH-USD,SOL-USD").split(",") if s.strip()]
    try:
        poll_sec = max(20, int(os.environ.get("POLL_INTERVAL_SEC", "60")))
    except ValueError:
        poll_sec = 60
    try:
        base_frac = float(os.environ.get("MAX_POSITION_FRAC", str(DEFAULT_BASE_FRAC)))
    except ValueError:
        base_frac = DEFAULT_BASE_FRAC
    try:
        total_cap = float(os.environ.get("TOTAL_CAP_FRAC", "0.42"))
    except ValueError:
        total_cap = 0.42
    state_path = Path(os.environ.get("BOT_STATE_FILE", "").strip()
                      or Path.home() / ".predicted-crypto-race-01-state.json")
    deadline_ts = _parse_iso(os.environ.get("RACE_DEADLINE_ISO", "").strip() or DEFAULT_DEADLINE)
    split_ts = _parse_iso(os.environ.get("SPLIT_BOUNDARY_ISO", "").strip() or DEFAULT_SPLIT_BOUNDARY)
    return Config(api_key, commit8, (base or DEFAULT_API_BASE).rstrip("/"), symbols,
                  poll_sec, min(max(base_frac, 0.0), HARD_CAP_FRAC),
                  min(max(total_cap, 0.0), TOTAL_HARD_CAP_FRAC),
                  state_path, deadline_ts, split_ts,
                  dry_run or os.environ.get("DRY_RUN", "") == "1")


@dataclass
class State:
    seq: int = 0
    accepted_orders: int = 0
    qual_round_trips: int = 0
    last_qual_action_ts: float = 0.0
    first_tick_ts: float = 0.0
    start_equity: float = 0.0
    split_start_equity: float = 0.0   # equity at current split start
    split_index: int = 0              # 0 before boundary, 1 after
    entries: dict[str, dict] = field(default_factory=dict)
    cooldown_until: dict[str, float] = field(default_factory=dict)
    entries_this_split: dict[str, int] = field(default_factory=dict)
    sell_cooldown_until: dict[str, float] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "State":
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        state = cls()
        for key in ("seq", "accepted_orders", "qual_round_trips", "split_index"):
            if isinstance(raw.get(key), int):
                setattr(state, key, raw[key])
        for key in ("last_qual_action_ts", "first_tick_ts", "start_equity",
                    "split_start_equity"):
            if isinstance(raw.get(key), (int, float)):
                setattr(state, key, float(raw[key]))
        for key in ("entries", "cooldown_until", "entries_this_split",
                    "sell_cooldown_until"):
            if isinstance(raw.get(key), dict):
                setattr(state, key, raw[key])
        return state

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.__dict__), encoding="utf-8")
        tmp.replace(path)  # atomic on POSIX: a crash never leaves torn state


# --------------------------------------------------------------------------
# HTTP with retry/backoff (stdlib only)
# --------------------------------------------------------------------------

RETRY_DELAYS_SEC = (2.0, 5.0, 12.0)


def http_json(url: str, api_key: str | None = None, payload: dict | None = None,
              timeout: float = 30.0, retries: int = 3,
              sleep=time.sleep, opener=None) -> dict:
    """GET/POST JSON, retrying network errors and 5xx with backoff.

    Retrying a POST is safe here only because every order payload carries
    a unique client_order_id that the venue can dedupe; callers must not
    use this for non-idempotent payloads without such an id. 4xx is never
    retried (it will not fix itself and a rejected order must not loop).
    """
    headers = {"Accept": "application/json",
               "User-Agent": "predicted-crypto-race-01-bot/1.0"}
    data = None
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    open_fn = opener or urllib.request.urlopen
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        request = urllib.request.Request(
            url, data=data, headers=headers,
            method="POST" if payload is not None else "GET")
        try:
            with open_fn(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            if exc.code < 500 or attempt == retries:
                raise RuntimeError(f"HTTP {exc.code} {url}: {detail}") from exc
            last_exc = RuntimeError(f"HTTP {exc.code} {url}: {detail}")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if attempt == retries:
                raise RuntimeError(f"network error {url}: {exc}") from exc
            last_exc = exc
        sleep(RETRY_DELAYS_SEC[min(attempt, len(RETRY_DELAYS_SEC) - 1)])
    raise RuntimeError(f"request failed {url}: {last_exc}")  # unreachable


def fetch_price(symbol: str) -> float | None:
    """External spot: Coinbase Exchange public ticker, Kraken fallback.
    predicted.gg serves no market quotes, by design."""
    try:
        price = parse_coinbase_ticker(http_json(
            f"https://api.exchange.coinbase.com/products/{symbol}/ticker",
            timeout=10, retries=1))
        if price:
            return price
    except (RuntimeError, ValueError):
        pass
    pair = KRAKEN_PAIRS.get(symbol)
    if pair:
        try:
            return parse_kraken_ticker(http_json(
                f"https://api.kraken.com/0/public/Ticker?pair={pair}",
                timeout=10, retries=1))
        except (RuntimeError, ValueError):
            return None
    return None


def fetch_candles(symbol: str) -> list[tuple[int, float]]:
    """Seed 5m close history from Coinbase so trend is judgeable at once."""
    try:
        doc = http_json(
            f"https://api.exchange.coinbase.com/products/{symbol}/candles"
            f"?granularity={CANDLE_GRANULARITY_SEC}",
            timeout=15, retries=2)
    except (RuntimeError, ValueError):
        return []
    return parse_coinbase_candles(doc)


# --------------------------------------------------------------------------
# Trading engine
# --------------------------------------------------------------------------

class Bot:
    def __init__(self, config: Config) -> None:
        self.cfg = config
        if config.dry_run:
            # Keep dry-run counters out of the live state file so a
            # rehearsal cannot suppress qualification trades or burn ids.
            config.state_path = config.state_path.with_suffix(
                config.state_path.suffix + ".dryrun")
        self.state = State.load(config.state_path)
        self.candles: dict[str, list[tuple[int, float]]] = {}
        self._seeded: set[str] = set()

    def log(self, message: str) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        print(f"[{stamp}] {message}", flush=True)

    # -- order placement ---------------------------------------------------

    def place_order(self, symbol: str, side: str, *, notional: float | None = None,
                    qty_str: str | None = None, reason: str) -> bool:
        # Persist the sequence number BEFORE sending: gaps are fine, reuse
        # is not. Retries inside http_json reuse this same id.
        self.state.seq += 1
        client_order_id = f"mf1.{self.cfg.commit8}.{self.state.seq}"
        order: dict = {
            "client_order_id": client_order_id,
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "market",
            "time_in_force": TIME_IN_FORCE,
        }
        if notional is not None:
            order["notional"] = f"{notional:.2f}"
        if qty_str is not None:
            order["qty"] = qty_str
        self.state.save(self.cfg.state_path)
        if self.cfg.dry_run:
            self.log(f"DRY-RUN {side} {symbol} {order.get('notional') or order.get('qty')} "
                     f"id={client_order_id} ({reason})")
            self.state.accepted_orders += 1
            self.state.save(self.cfg.state_path)
            return True
        try:
            accepted = http_json(f"{self.cfg.base_url}/v1/orders",
                                 self.cfg.api_key, order, timeout=45)
        except (RuntimeError, ValueError) as exc:
            # Ambiguous failures (timeout after acceptance) leave a
            # position that next tick adopts and manages; the burned seq
            # is never reused either way.
            self.log(f"order failed {client_order_id}: {exc}")
            if side == "sell":
                self.state.sell_cooldown_until[symbol] = time.time() + 1800
                self.state.save(self.cfg.state_path)
            return False
        status = ""
        if isinstance(accepted, dict):
            status = str((accepted.get("order") or {}).get("status", "accepted"))
        self.state.accepted_orders += 1
        self.state.save(self.cfg.state_path)
        self.log(f"{side} {symbol} {order.get('notional') or order.get('qty')} "
                 f"id={client_order_id} status={status} ({reason})")
        return True

    def sell_holding(self, symbol: str, pos: dict, price: float,
                     fraction: float, reason: str) -> bool:
        """Sell via plan_sell: exact whole-holding qty, no dust stranded,
        no below-minimum attempts. Returns True only if an order was sent
        and accepted (or dry-run logged)."""
        qty_str = plan_sell(symbol, pos["qty_raw"], price, fraction)
        if qty_str is None:
            return False
        return self.place_order(symbol, "sell", qty_str=qty_str, reason=reason)

    # -- market data ---------------------------------------------------------

    def update_history(self, symbol: str, price: float, now: float) -> list[float]:
        if symbol not in self._seeded:
            seeded = fetch_candles(symbol)
            if seeded:
                self.candles[symbol] = seeded
                self._seeded.add(symbol)
                self.log(f"seeded {len(seeded)} 5m candles for {symbol}")
        bucket = int(now // CANDLE_GRANULARITY_SEC) * CANDLE_GRANULARITY_SEC
        series = self.candles.setdefault(symbol, [])
        if series and series[-1][0] == bucket:
            series[-1] = (bucket, price)       # live-update current bucket
        elif not series or series[-1][0] < bucket:
            series.append((bucket, price))
        del series[:-HISTORY_CAP]
        return [close for _, close in series]

    # -- main tick -----------------------------------------------------------

    def tick(self, flatten: bool = False) -> None:
        now = time.time()
        account = http_json(f"{self.cfg.base_url}/v1/account", self.cfg.api_key)
        positions = parse_positions(
            http_json(f"{self.cfg.base_url}/v1/positions", self.cfg.api_key))
        equity = parse_equity(account)
        if equity is None:
            raise RuntimeError("account equity unavailable or non-positive")

        state = self.state
        if not state.first_tick_ts:
            state.first_tick_ts = now
            state.start_equity = equity
            state.split_start_equity = equity
            state.split_index = 1 if now >= self.cfg.split_boundary_ts else 0
        # Split rollover: reset the risk budget on boundary equity.
        if state.split_index == 0 and now >= self.cfg.split_boundary_ts:
            state.split_index = 1
            state.split_start_equity = equity
            state.entries_this_split = {}
            self.log(f"split 2 started; boundary equity={equity:.2f}")
        split_return = (equity / state.split_start_equity - 1.0
                        if state.split_start_equity > 0 else 0.0)
        risk_scale = split_risk_scale(split_return)

        near_deadline = now >= self.cfg.deadline_ts - FLATTEN_BEFORE_DEADLINE_SEC
        flatten = flatten or near_deadline
        split_trim = (state.split_index == 0
                      and now >= self.cfg.split_boundary_ts - SPLIT_TRIM_WINDOW_SEC
                      and now < self.cfg.split_boundary_ts)

        prices: dict[str, float] = {}
        signals: dict[str, Signal] = {}
        for symbol in self.cfg.symbols:
            price = fetch_price(symbol)
            if price is None:
                mark = positions.get(symbol, {}).get("mark_price")
                price = mark if mark and mark > 0 else None
            if price is None:
                self.log(f"no external price for {symbol}; skipping this tick")
                continue
            prices[symbol] = price
            signals[symbol] = compute_signal(self.update_history(symbol, price, now))

        ranked = sorted(signals, key=lambda s: signals[s].score, reverse=True)
        rank_of = {symbol: i for i, symbol in enumerate(ranked)}

        # Current gross exposure, for the total cap.
        def held_notional(symbol: str) -> float:
            pos = positions.get(symbol)
            if not pos or symbol not in prices:
                return 0.0
            return float(pos["qty"]) * prices[symbol]

        exposure = sum(held_notional(s) for s in prices)
        acted_qual = False

        for symbol, price in prices.items():
            sig = signals[symbol]
            pos = positions.get(symbol, {"qty": Decimal("0"), "qty_raw": "0",
                                         "avg_entry": None})
            qty: Decimal = pos["qty"]
            entry = state.entries.get(symbol)
            real_position = qty > 0 and not is_dust(symbol, qty, price)

            if real_position:
                if entry is None:
                    entry = {"price": pos.get("avg_entry") or price, "ts": now,
                             "kind": "adopted", "tranches": 2,
                             "last_tranche_ts": now, "peak": price,
                             "tp_trimmed": False}
                    state.entries[symbol] = entry
                entry_price = float(entry.get("price") or pos.get("avg_entry") or price)
                entry["peak"] = max(float(entry.get("peak") or price), price)
                held = now - float(entry.get("ts", now))
                kind = entry.get("kind", "signal")
                sell_blocked = now < float(state.sell_cooldown_until.get(symbol, 0))

                reason: str | None = None
                fraction = 1.0
                if flatten:
                    reason = "flatten"
                elif kind == "qual":
                    if held >= QUAL_MIN_HOLD_SEC:
                        reason = "qual-exit"
                elif risk_scale == 0.0:
                    reason = "split-loss-cap"
                else:
                    pnl = price / entry_price - 1.0 if entry_price > 0 else 0.0
                    if pnl >= TAKE_PROFIT and not entry.get("tp_trimmed"):
                        reason, fraction = "take-profit-trim", 0.5
                    else:
                        reason = exit_reason(entry_price, price,
                                             float(entry["peak"]), held, sig.score)
                    if (reason is None and split_trim
                            and not entry.get("split_trimmed")
                            and (pnl > 0.001 or sig.score < 0.3)):
                        # Halve into the boundary; keep a strong core.
                        reason, fraction = "split-trim", 0.5

                if reason and not sell_blocked:
                    if self.sell_holding(symbol, pos, price, fraction, reason):
                        exposure -= held_notional(symbol) * fraction
                        if fraction >= 0.999 or plan_sell(symbol, pos["qty_raw"], price, fraction) == format_decimal_qty(qty):
                            state.entries.pop(symbol, None)
                            state.cooldown_until[symbol] = now + REENTRY_COOLDOWN_SEC
                        elif reason == "take-profit-trim":
                            entry["tp_trimmed"] = True
                        elif reason == "split-trim":
                            entry["split_trimmed"] = True
                        if reason == "qual-exit":
                            state.last_qual_action_ts = now
                    continue
                if reason:
                    continue  # sell cooling down after a rejection; wait

                # Second entry tranche: only while trend still agrees and
                # price has not run away from the first tranche.
                if (kind == "signal" and int(entry.get("tranches", 1)) < 2
                        and not flatten and not split_trim and risk_scale > 0
                        and sig.score >= 0.4 and not sig.overextended
                        and price <= entry_price * 1.0045
                        and now - float(entry.get("last_tranche_ts", 0)) >= TRANCHE_INTERVAL_SEC):
                    target = equity * target_fraction(
                        self.cfg.base_frac, sig, rank_of[symbol], len(ranked)) * risk_scale
                    room = min(target - held_notional(symbol),
                               equity * self.cfg.total_cap_frac - exposure)
                    if room >= MIN_NOTIONAL_USD:
                        notional = buy_notional(equity, room / equity, symbol, price)
                        if self.place_order(symbol, "buy", notional=notional,
                                            reason="entry-tranche-2"):
                            entry["tranches"] = 2
                            entry["last_tranche_ts"] = now
                            exposure += notional
                continue

            # Flat (or only dust, which never blocks entry).
            if entry is not None and kind_is_stale(entry, now):
                state.entries.pop(symbol, None)
                entry = None
            if entry is not None:
                continue  # buy sent, position not visible yet: do not double up
            if flatten:
                continue

            # Signal entry, tranche 1 (60% of target).
            if (entry_ok(sig) and risk_scale > 0 and not split_trim
                    and now >= float(state.cooldown_until.get(symbol, 0))
                    and int(state.entries_this_split.get(symbol, 0)) < MAX_ENTRIES_PER_SPLIT):
                target_frac = target_fraction(
                    self.cfg.base_frac, sig, rank_of[symbol], len(ranked)) * risk_scale
                room_frac = self.cfg.total_cap_frac - exposure / equity
                tranche_frac = min(target_frac * 0.6, room_frac)
                if tranche_frac * equity >= MIN_NOTIONAL_USD:
                    notional = buy_notional(equity, tranche_frac, symbol, price)
                    if self.place_order(symbol, "buy", notional=notional,
                                        reason=f"entry-tranche-1 score={sig.score:.2f}"):
                        state.entries[symbol] = {
                            "price": price, "ts": now, "kind": "signal",
                            "tranches": 1, "last_tranche_ts": now,
                            "peak": price, "tp_trimmed": False}
                        state.entries_this_split[symbol] = \
                            int(state.entries_this_split.get(symbol, 0)) + 1
                        exposure += notional
                    continue

            # Qualification ladder: keep accepted orders on pace early,
            # in a flat symbol, preferring the least-bad trend. One qual
            # action per tick, spaced, held, capped -- no churn.
            elapsed = now - state.first_tick_ts
            hours_left = (self.cfg.deadline_ts - now) / 3600.0
            pace = qual_pace_target(elapsed, hours_left)
            best_flat = max(
                (s for s in prices
                 if not (positions.get(s, {}).get("qty", Decimal("0")) > 0
                         and not is_dust(s, positions[s]["qty"], prices[s]))),
                key=lambda s: signals[s].score, default=None)
            if (not acted_qual and symbol == best_flat
                    and state.accepted_orders < min(pace, FILL_TARGET)
                    and state.qual_round_trips < MAX_QUAL_ROUND_TRIPS
                    and now - state.last_qual_action_ts >= QUAL_MIN_INTERVAL_SEC
                    and hours_left > 0.75):
                notional = buy_notional(equity, QUAL_FRAC, symbol, price)
                if notional <= equity * 0.02 and self.place_order(
                        symbol, "buy", notional=notional,
                        reason=f"qual-entry pace={pace} score={sig.score:.2f}"):
                    state.entries[symbol] = {
                        "price": price, "ts": now, "kind": "qual",
                        "tranches": 1, "last_tranche_ts": now,
                        "peak": price, "tp_trimmed": False}
                    state.qual_round_trips += 1
                    state.last_qual_action_ts = now
                    acted_qual = True
                    exposure += notional

        state.save(self.cfg.state_path)
        self.log(f"tick equity={equity:.2f} split={state.split_index + 1} "
                 f"split_ret={split_return:+.4%} risk_scale={risk_scale:.2f} "
                 f"accepted={state.accepted_orders} "
                 f"scores={ {s: round(signals[s].score, 2) for s in signals} } "
                 f"positions={ {s: p['qty_raw'] for s, p in positions.items() if p['qty'] > 0} }")

    def run(self, once: bool, flatten: bool) -> int:
        self.log(f"starting symbols={','.join(self.cfg.symbols)} "
                 f"commit8={self.cfg.commit8} base_frac={self.cfg.base_frac} "
                 f"total_cap={self.cfg.total_cap_frac} dry_run={self.cfg.dry_run}")
        while True:
            try:
                self.tick(flatten=flatten)
            except (RuntimeError, ValueError) as exc:
                self.log(f"cycle error: {exc}")
                if once:
                    return 1
            if once or flatten:
                return 0
            if time.time() >= self.cfg.deadline_ts:
                self.log("deadline reached; stopping")
                return 0
            time.sleep(self.cfg.poll_sec)


def kind_is_stale(entry: dict, now: float) -> bool:
    """Entry record with no real position behind it (filled exit, dust
    remainder, or a qual buy that never landed): drop it after a grace
    period so it cannot block fresh entries forever."""
    return now - float(entry.get("ts", now)) > 600


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="run one evaluation cycle and exit")
    parser.add_argument("--dry-run", action="store_true", help="log intended orders, send nothing")
    parser.add_argument("--flatten", action="store_true", help="sell all open positions and exit")
    args = parser.parse_args(argv)
    return Bot(load_config(args.dry_run)).run(once=args.once, flatten=args.flatten)


if __name__ == "__main__":
    sys.exit(main())
