"""Auto-trade engine: Sifat's Predict.fun bot rules on Binance Prediction.

Approved 2026-12-17. PAPER mode is the default. Live starts directly
from the Mini App / bot with ONE explicit confirm (Sifat removed the
Railway env gate 2026-12-17). Live is never enabled by default and
never resumes after a restart.

Strategy (exact, from his bot v4.18.6):
- Baked defaults (Sifat's screenshots 2026-12-17 23:53, exact):
  ON: BTC 5m N=7 $1/$2, ETH 5m N=7 $1/$2, ETH5 (15m N=5) $1/$2,
  ETH (15m N=2) $1/$2, BTC 1H N=6 $2/$4, ETH 1H N=6 $2/$4.
  OFF: BTC 5m N=4, BTC15 (15m N=2), ETH3 (15m N=3),
  NVDA 15m N=5 (Yahoo feed, US hours), ETH1H (60m N=2),
  BTC1H (60m N=2), stakes $1/$2. Advance 15m/1H ON, 5m OFF.
  Fresh state produces exactly this; a defaults-version migration
  replaces old saved toggles/stakes/advance switches with these
  defaults ONCE (rounds/balance/other settings preserved). After
  that, his toggles/stakes persist normally.
- N consecutive same-colour closed candles -> trade OPPOSITE next candle.
- Cooldown: no re-entry in the same run; ends only when a closed candle
  of the opposite colour breaks the run.
- Stakes: per-pair editable step1/step2 (default $1/$2, max round
  loss = step1+step2 shown in app). Validation: $0.50-$5 step1,
  $0.50-$10 step2, step2 >= step1. Hard caps in code whatever
  config says. Loss -> step2, then stop.
- Payout band (Sifat 2026-12-21): 1.93x-2.50x for ALL pairs/
  timeframes (5m/15m/1h), both steps, searching the WHOLE candle
  (retry window = full timeframe); no separate early rule since
  the band floor is 1.93x.
- ADVANCE ENTRY (Sifat 2026-12-17, payout rule): when N-1 closed
  candles are the same colour AND the current candle's SAME-direction
  payout is 1.00x-1.04x (market ~96%+ certain the current candle
  closes that colour; checked in the last 60s, 5m last 30s), treat
  the current candle as the Nth and place step 1 for the NEXT candle.
  Both directions. Paper entry (advance + normal) uses a real
  Binance quote for the full stake when a client is configured
  (Sifat 2026-12-24): get-quote fails -9000 when the market lacks
  liquidity, so paper fails/retries like live instead of filling
  on a simulated payout. Simulated payout is only the no-client
  demo/test fallback.
  Advance payout rule (Sifat 2026-12-18 19:26): next-candle
  payout >= 1.92x step 1 (Sifat 2026-12-21; was 1.88x) / >= 1.75x step 2 (Sifat
  2026-12-20: missed step 2 books -$1 certain) and inside
  the band max;
  the normal early rule does NOT apply to advance. Below 1.92x,
  advance is skipped and normal entry still
  tries at candle open. A placed advance round blocks the normal
  trigger (no duplicate); step 2 proceeds normally after a step-1
  loss. If the signal candle flips at close after placement, the
  round continues as placed (cannot cancel) and is noted in the
  ledger + notification. Toggle per timeframe in Bot tab: 15m/1H
  default ON, 5m default OFF.
- STEP 2 ADVANCE (Sifat 2026-12-18 20:54): mirror for step 2.
  When step 1 is filled and its candle is in the last 60s (5m
  30s) and the OPPOSITE direction is ~94%+ certain (step-2
  certainty rules: payout 1.00x-1.06x, no-liquidity = certainty,
  market
  price last only), step 1 is certainly losing, so step 2 is
  placed early on the next candle at the step-2 stake, same
  direction, only at next payout >= 1.75x within band max.
  Timing (2026-12-20 17:53): payout 1.75x-1.80x waits until
  ~2s before candle end before buying; >= 1.80x buys
  immediately as before. Same per-timeframe toggles. Skipped/unfilled -> normal step 2 entry
  proceeds. If step 1 flips and wins anyway, the placed step 2
  trade is real: both steps book honestly, no second step 2.
- Return-based PnL: win credits stake x (payout - 1) per filled step.
  Step1 unfilled -> round ends unfilled (no step2, nothing to recover).
  Step2 unfilled -> round books -$1.

Feed: Binance public spot klines at the NATIVE interval (5m/15m/1h,
~13 rows per fetch — the old 1m grouping asked for 780 rows on 1H and
hit HTTP 500s, 2026-12-18); NVDA 15m candles from Yahoo Finance chart
API (Binance spot has no NVDA; US market hours only, naturally).
Candle colour = close (r[4]) vs OPEN (r[1]) — actual candle colour.
(First-1m-close proxy caused a false BTC5M7 signal 2026-12-17 23:25
Dhaka: two red candles counted green.) Feed fetches retry with
backoff on 5xx/429, fall back to data-api.binance.vision, and serve
last-good candles briefly instead of erroring every tick.
Startup/start/pair-ON sync: history replay only syncs run/cooldown
state, never fires a signal; only a candle closing AFTER sync can
signal (advance may use the synced verified run + current candle).
LIMIT: Binance Prediction resolves on Predict.fun/Chainlink, not on
this feed. Near-flat candles can disagree (his bot has confirmed false
settlements from exactly this). Bookkeeping here follows this feed;
live money follows Chainlink resolution. Reconcile in the app.

Bot PnL is accounted ONLY from this bot's own round ledger, kept
separate from the account-wide Prediction PnL (settled-history).
Paper balance starts at $50. State persists to a JSON file; Railway's
filesystem is ephemeral, so state can reset on redeploy (README warns).
"""
import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

MIN_STAKE = 0.5
# Liquidity-retry floor: Binance rejects orders below its market
# threshold (-9000 "order amount is too small", live 2026-12-19
# 20:15 ETH $0.50 retry), so halving never goes under $1.
RETRY_MIN_STAKE = 1.0
STEP_STAKE_CAPS = {1: 5.0, 2: 10.0}  # hard caps, whatever config says
DEFAULT_STAKES = {1: 1.0, 2: 2.0}
# Bump when baked defaults change: old saved toggles/stakes/advance
# switches are replaced by the baked defaults once on load.
DEFAULTS_VERSION = 2
# Sifat 2026-12-19 22:41-22:43: step-1 certainty bound
# 1.01x -> 1.04x (implied flip ~3.8%); step 2 looser at
# 1.06x (implied flip ~5.7%, actual ~5.4% in flip analysis)
# because a missed step 2 books the step-1 loss certain.
ADVANCE_PAYOUT_RANGE = (1.00, 1.04)  # step 1, same-direction
ADVANCE_STEP2_PAYOUT_RANGE = (1.00, 1.06)  # step 2 certainty
ADVANCE_MIN_PAYOUT = 1.92  # Sifat 2026-12-21: step-1 advance floor (was 1.88x)
ADVANCE_STEP2_MIN_PAYOUT = 1.75  # Sifat 2026-12-20: step-2 advance
# floor lower: a missed step 2 books the step-1 loss certain.
# Timing (Sifat 2026-12-20 17:53, revised 21:03): the lowered
# 1.75x-1.80x band does NOT buy immediately; it waits until the
# last ~20s of the current candle, then tries repeatedly (every
# tick) while certainty holds and next payout stays >= 1.75x, so
# a failed order still has time to retry before candle end
# (21:00 case: single T-2s try failed, no time left).
# Sifat 2026-12-20 21:15: ALL step-2 advance placement waits
# for this window (certainty 1.01x-1.04x shows step 1 losing;
# place step 2 only 10-20s before candle close, retrying).
ADVANCE_STEP2_IMMEDIATE_MIN_PAYOUT = 1.80
ADVANCE_STEP2_LATE_WINDOW_SEC = 20.0  # try inside last ~20s
# Normal-entry band retry cadence (Sifat 2026-12-21 14:31):
# check payout every 2s from candle start until fill/candle
# end, so a brief band touch is not missed between 10s checks.
# Only pairs actually awaiting entry quote at this rate; feed
# scans stay cached (15s closed / 5s current) and idle ticks
# stay 5s.
ENTRY_RETRY_MS = 2_000
# Last-minute normal-entry cutoff (Sifat 2026-12-22): no NEW
# normal entry in the candle's last minutes, both steps.
# Advance entry is unchanged. 5m last 1m, 15m last 2m, 1H last 5m.
NORMAL_ENTRY_CUTOFF_SEC = {300: 60, 900: 120, 3600: 300}

# Per-pair Advance setting (Sifat 2026-12-22): every pair can
# override these in its own Advance setting panel. Unset pairs
# use exactly the global rules above, so defaults are unchanged.
# advance_enabled None = follow the timeframe toggle (5m/15m/1H).
# Weak-signal skip filter (Sifat 2026-12-24): ONLY ETH 15m
# N=2 and BTC15 N=2. Step-1 signal is taken only if at least
# this many of the last 6 closed candles align with the run
# colour (ETH >=4, BTC15 >=5, backtest definition). A skipped
# signal does NOT start cooldown: the next closed candle is
# re-evaluated, exactly as backtested. Step 2 of an open round
# is never filtered. Per-pair On/Off in Advance setting panel,
# default ON for these two pairs.
WEAK_SIGNAL_FILTER = {"ETH": 4, "BTC15": 5}
PAIR_SETTING_DEFAULTS = {
    "advance_enabled": None,
    "weak_filter_enabled": True,
    "advance_step1_min": ADVANCE_MIN_PAYOUT,        # 1.92x
    "advance_step2_min": ADVANCE_STEP2_MIN_PAYOUT,  # 1.75x
    "band_min": 1.93,
    "band_max": 2.50,
    "certainty_step1_max": ADVANCE_PAYOUT_RANGE[1],        # 1.04x
    "certainty_step2_max": ADVANCE_STEP2_PAYOUT_RANGE[1],  # 1.06x
}
_PAIR_SETTING_RANGES = {
    "advance_step1_min": (1.01, 3.00, "Step 1 advance payout"),
    "advance_step2_min": (1.01, 3.00, "Step 2 advance payout"),
    "band_min": (1.01, 3.00, "Normal band min"),
    "band_max": (1.02, 5.00, "Normal band max"),
    "certainty_step1_max": (1.001, 1.20, "Step 1 certainty max"),
    "certainty_step2_max": (1.001, 1.20, "Step 2 certainty max"),
}


def validate_pair_settings(values):
    """Validate a full per-pair settings dict. Raises ValueError."""
    if not isinstance(values, dict):
        raise ValueError("Settings must be an object.")
    out = {}
    enabled = values.get("advance_enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise ValueError("Advance on/off must be true, false or default.")
    out["advance_enabled"] = enabled
    weak = values.get("weak_filter_enabled", True)
    if not isinstance(weak, bool):
        raise ValueError("Weak signal filter must be on or off.")
    out["weak_filter_enabled"] = weak
    for key, (lo, hi, label) in _PAIR_SETTING_RANGES.items():
        try:
            v = float(values.get(key, PAIR_SETTING_DEFAULTS[key]))
        except (TypeError, ValueError):
            raise ValueError(f"{label} must be a number.")
        if not (lo <= v <= hi):
            raise ValueError(f"{label} must be {lo:g}x-{hi:g}x.")
        out[key] = round(v, 4)
    if out["band_max"] <= out["band_min"]:
        raise ValueError("Normal band max must be above band min.")
    if out["advance_step1_min"] > out["band_max"] or \
            out["advance_step2_min"] > out["band_max"]:
        raise ValueError(
            "Advance payout must not be above normal band max.")
    return out


def effective_pair_settings(overrides=None):
    """Defaults merged with one pair's saved overrides."""
    merged = dict(PAIR_SETTING_DEFAULTS)
    if isinstance(overrides, dict):
        for k in merged:
            if k in overrides:
                merged[k] = overrides[k]
    return validate_pair_settings(merged)


def advance_min_payout(step=1, pair=None, settings=None):
    if settings:
        return (settings["advance_step2_min"] if step == 2
                else settings["advance_step1_min"])
    return (ADVANCE_STEP2_MIN_PAYOUT if step == 2
            else ADVANCE_MIN_PAYOUT)


def advance_certainty_range(step=1, settings=None):
    if settings:
        hi = (settings["certainty_step2_max"] if step == 2
              else settings["certainty_step1_max"])
        return (1.00, hi)
    return (ADVANCE_STEP2_PAYOUT_RANGE if step == 2
            else ADVANCE_PAYOUT_RANGE)


def weak_filter_aligned(pair_key, machine, run_colour,
                        include_current=False):
    """Aligned count of last 6 candles, or None if not applicable.

    Normal signal: machine.recent_colours already ends with the
    signal candle. Advance: current candle is the presumed Nth,
    so last 5 closed + current (run colour). Fewer than 6 known
    candles returns None (unknown; sync normally supplies 16).
    """
    if pair_key not in WEAK_SIGNAL_FILTER or not run_colour:
        return None
    recent = list(getattr(machine, "recent_colours", []) or [])
    window = (recent[-5:] + [run_colour]) if include_current \
        else recent[-6:]
    if len(window) < 6:
        return None
    return sum(1 for c in window if c == run_colour)


def weak_filter_blocks(pair_key, machine, run_colour,
                       settings=None, include_current=False):
    """(blocked, aligned, need) for a step-1 signal. Pure/tested."""
    need = WEAK_SIGNAL_FILTER.get(pair_key)
    if need is None:
        return (False, None, None)
    if settings is not None and not settings.get(
            "weak_filter_enabled", True):
        return (False, None, need)
    aligned = weak_filter_aligned(
        pair_key, machine, run_colour,
        include_current=include_current)
    if aligned is None:
        return (False, None, need)
    return (aligned < need, aligned, need)
PAPER_START_BALANCE = 50.0
DHAKA = timezone(timedelta(hours=6))

# One-time approved ledger correction (Sifat 2026-12-18 16:25
# Dhaka): the 16:10 BTC5M7 Up live round was booked WIN +1.29
# although Binance showed Buy Failed and no entry filled (the
# fill-verification fix deployed 16:24 prevents repeats). On
# first load this exact round becomes UNFILLED pnl 0; exactly
# one strict match is required, anything else changes nothing.
LEDGER_CORRECTION_ID = "btc5m7-2026-12-18-1610-false-win"
_LEDGER_CORRECTION_WINDOW_MS = (
    int(datetime(2026, 12, 18, 16, 10, tzinfo=DHAKA).timestamp()
        * 1000),
    int(datetime(2026, 12, 18, 16, 20, tzinfo=DHAKA).timestamp()
        * 1000))

# Second approved ledger correction (Sifat 2026-12-21 15:19
# Dhaka): ETH Up round, step-1 candle 14:30-14:45 near-flat
# (+$0.04). Binance settled Up WIN +1.13 (cost $1 claim $2.13,
# single position in History), but Past Markets result was not
# in yet and spot fallback read red, so bot booked step-1 loss
# and wrongly took step 2 ($2, lost). Booked STOP -3.00; real
# round PnL -0.87. Correction adds +2.13 to Bot PnL. The
# near-flat settle-wait guard (deployed 15:01 same day)
# prevents repeats.
LEDGER_CORRECTION2_ID = "eth-2026-12-21-1430-nearflat-step2"
_LEDGER_CORRECTION2_WINDOW_MS = (
    int(datetime(2026, 12, 21, 14, 59, tzinfo=DHAKA).timestamp()
        * 1000),
    int(datetime(2026, 12, 21, 15, 10, tzinfo=DHAKA).timestamp()
        * 1000))

ERROR_ALERT_DEDUPE_SEC = 30 * 60  # max 1 alert per same error / 30 min


def sanitize_error_text(msg):
    """Short, secret-free error text for Telegram alerts.

    Strips URLs (query strings can carry signatures), bot-token
    shapes, key=value secrets and long hex/base64 blobs; collapses
    whitespace and truncates. Never include credentials in alerts.
    """
    text = str(msg)
    text = re.sub(r"https?://\S+", "[url]", text)
    text = re.sub(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b", "[token]", text)
    text = re.sub(
        r"(?i)\b(api[-_ ]?key|api[-_ ]?secret|secret|signature|"
        r"token|password|private[-_ ]?key)\b\s*[:=]\s*\S+",
        r"\1=[redacted]", text)
    text = re.sub(r"\b[0-9a-fA-F]{32,}\b", "[redacted]", text)
    text = re.sub(r"\b[A-Za-z0-9+/=_-]{40,}\b", "[redacted]", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:180]


class ErrorAlerter:
    """Sanitized deduped error log for /healthz ONLY.

    Sifat 2026-12-18: errors must NOT come to his Telegram. They are
    recorded here (sanitized, deduped, timestamped) and Muse's
    error-watch cron reads them from GET /healthz and fixes the bot.
    Trade entry/result notifications are separate and unchanged.
    Normal band UNFILLED is not an error and is never recorded here.
    The notify argument is accepted for compatibility and ignored.
    """

    def __init__(self, notify=None, dedupe_sec=ERROR_ALERT_DEDUPE_SEC,
                 clock=None):
        self.dedupe_sec = dedupe_sec
        self.clock = clock or time.time
        self._recent = []  # deduped error log for /healthz

    def recent_errors(self, limit=10):
        """Sanitized deduped errors, newest first (for /healthz)."""
        rows = sorted(self._recent, key=lambda r: r["last_at"],
                      reverse=True)[:limit]
        return [{"error": r["error"], "count": r["count"],
                 "first_at": datetime.fromtimestamp(
                     r["first_at"], DHAKA).isoformat(),
                 "last_at": datetime.fromtimestamp(
                     r["last_at"], DHAKA).isoformat()}
                for r in rows]

    def alert(self, msg):
        clean = sanitize_error_text(msg)
        if not clean:
            return False
        now = self.clock()
        for r in self._recent:
            if r["error"] == clean:
                r["count"] += 1
                r["last_at"] = now
                break
        else:
            self._recent.append({"error": clean, "count": 1,
                                 "first_at": now, "last_at": now})
            self._recent = sorted(
                self._recent, key=lambda r: r["last_at"])[-20:]
        return True  # recorded for /healthz; never sent to Telegram


# Sifat 2026-12-21: one band 1.93x-2.50x for every timeframe,
# both steps, searching the whole candle (retry = full timeframe).
# early_sec 0: no separate early rule, the floor is already 1.93x.
_BAND_5M = {"band": (1.93, 2.50), "retry_sec": 300, "early_sec": 0,
            "early_min_payout": 1.93}
_BAND_15M = {"band": (1.93, 2.50), "retry_sec": 900, "early_sec": 0,
             "early_min_payout": 1.93}
_BAND_1H = {"band": (1.93, 2.50), "retry_sec": 3600, "early_sec": 0,
            "early_min_payout": 1.93}
PAIRS = {
    # ON by default (Sifat's current set).
    "BTC15": {"asset": "BTC", "symbol": "BTCUSDT", "tf_sec": 900, "n": 2,
              "default_on": False, "label": "BTC 15m N=2", "title_names": ("bitcoin", "btc"),
              **_BAND_15M},
    "ETH5": {"asset": "ETH", "symbol": "ETHUSDT", "tf_sec": 900, "n": 5,
             "default_on": True, "label": "ETH 15m N=5", "title_names": ("ethereum", "eth"),
             **_BAND_15M},
    "ETH1H": {"asset": "ETH", "symbol": "ETHUSDT", "tf_sec": 3600, "n": 2,
              "default_on": False, "label": "ETH 1H N=2", "title_names": ("ethereum", "eth"),
              **_BAND_1H},
    # OFF by default (added back 2026-12-17; toggle in app to enable).
    # Band 1.93x-2.50x whole candle (Sifat 2026-12-21).
    "BTC": {"asset": "BTC", "symbol": "BTCUSDT", "tf_sec": 300, "n": 4,
            "default_on": False, "label": "BTC 5m N=4", "title_names": ("bitcoin", "btc"),
            **_BAND_5M},
    "ETH": {"asset": "ETH", "symbol": "ETHUSDT", "tf_sec": 900, "n": 2,
            "default_on": True, "label": "ETH 15m N=2", "title_names": ("ethereum", "eth"),
            **_BAND_15M},
    "ETH3": {"asset": "ETH", "symbol": "ETHUSDT", "tf_sec": 900, "n": 3,
             "default_on": False, "label": "ETH 15m N=3", "title_names": ("ethereum", "eth"),
             **_BAND_15M},
    "BTC1H": {"asset": "BTC", "symbol": "BTCUSDT", "tf_sec": 3600, "n": 2,
              "default_on": False, "label": "BTC 1H N=2", "title_names": ("bitcoin", "btc"),
              **_BAND_1H},
    # OFF by default (added 2026-12-17 evening after backtests).
    "ETH5M7": {"asset": "ETH", "symbol": "ETHUSDT", "tf_sec": 300, "n": 7,
               "default_on": True, "label": "ETH 5m N=7",
               "title_names": ("ethereum", "eth"), **_BAND_5M},
    "BTC5M7": {"asset": "BTC", "symbol": "BTCUSDT", "tf_sec": 300, "n": 7,
               "default_on": True, "label": "BTC 5m N=7",
               "title_names": ("bitcoin", "btc"), **_BAND_5M},
    "ETH5M4": {"asset": "ETH", "symbol": "ETHUSDT", "tf_sec": 300, "n": 4,
               "default_on": True, "label": "Eth 5m n=4",
               "title_names": ("ethereum", "eth"), **_BAND_5M},
    "NVDA15": {"asset": "NVDA", "symbol": "NVDA", "tf_sec": 900, "n": 5,
               "default_on": True, "label": "NVDA 15m N=5",
               "title_names": ("nvidia", "nvda"), **_BAND_15M},
    # Added 2026-12-23 at Sifat's order (note 00:26, update 10:36):
    # separate pair beside N=5, same window/band/advance, $1/$2,
    # default OFF so he toggles it on himself.
    "NVDA15N3": {"asset": "NVDA", "symbol": "NVDA", "tf_sec": 900, "n": 3,
               "default_on": False, "label": "NVDA 15m N=3",
               "title_names": ("nvidia", "nvda"), **_BAND_15M},
    "BTC1H6": {"asset": "BTC", "symbol": "BTCUSDT", "tf_sec": 3600, "n": 6,
               "default_on": True, "default_stakes": {1: 2.0, 2: 4.0}, "label": "BTC 1H N=6",
               "title_names": ("bitcoin", "btc"), **_BAND_1H},
    "ETH1H6": {"asset": "ETH", "symbol": "ETHUSDT", "tf_sec": 3600, "n": 6,
               "default_on": True, "default_stakes": {1: 2.0, 2: 4.0}, "label": "ETH 1H N=6",
               "title_names": ("ethereum", "eth"), **_BAND_1H},
}


def pair_label(pair_key):
    cfg = PAIRS[pair_key]
    return cfg.get("label") or f"{pair_key}"


def validate_stakes(step1, step2):
    """Per-pair stake validation. Returns (s1, s2) floats or raises."""
    try:
        s1, s2 = float(step1), float(step2)
    except (TypeError, ValueError):
        raise ValueError("Stakes must be numbers.")
    if not (MIN_STAKE <= s1 <= STEP_STAKE_CAPS[1]):
        raise ValueError(
            f"Step 1 stake must be ${MIN_STAKE:g}-${STEP_STAKE_CAPS[1]:g}.")
    if not (MIN_STAKE <= s2 <= STEP_STAKE_CAPS[2]):
        raise ValueError(
            f"Step 2 stake must be ${MIN_STAKE:g}-${STEP_STAKE_CAPS[2]:g}.")
    if s2 < s1:
        raise ValueError("Step 2 stake must be >= step 1 stake.")
    return round(s1, 2), round(s2, 2)


def entry_allowed(pair_key, elapsed_sec, payout, advance=False,
                  step=1, settings=None):
    """Band + early-entry rule. Pure function, unit-tested.

    Advance: step 1 payout >= 1.92x (Sifat 2026-12-21),
    step 2 >= 1.75x, within band max 2.50x, every timeframe.
    Normal: band 1.93x-2.50x, whole candle, both steps.
    """
    cfg = PAIRS[pair_key]
    lo, hi = ((settings["band_min"], settings["band_max"])
              if settings else cfg["band"])
    if payout is None or payout > hi:
        return False
    if advance:
        return payout >= advance_min_payout(step, pair_key, settings)
    if payout < lo:
        return False
    if elapsed_sec > cfg["retry_sec"]:
        return False
    cutoff = NORMAL_ENTRY_CUTOFF_SEC.get(cfg["tf_sec"], 0)
    if cfg["retry_sec"] - elapsed_sec <= cutoff:
        return False
    if elapsed_sec < cfg["early_sec"] and \
            payout < cfg.get("early_min_payout", 2.00):
        return False
    return True


def entry_block_reason(pair_key, elapsed_sec, payout, advance=False,
                       step=1, settings=None):
    """Why an entry did not fill, for UNFILLED notifications.

    Sifat asked 2026-12-17: fill na hole reason dite hobe.
    """
    cfg = PAIRS[pair_key]
    lo, hi = ((settings["band_min"], settings["band_max"])
              if settings else cfg["band"])
    if payout is None:
        return "no payout quote"
    if payout > 10.0 or payout <= 1.0:
        return (f"quote sanity rejected payout {payout:.2f}x "
                "(wrong/expired market suspected); no order")
    if advance and payout < advance_min_payout(
            step, pair_key, settings):
        return (f"payout {payout:.2f}x below "
                f"{advance_min_payout(step, pair_key, settings):.2f}x "
                "advance rule")
    if payout < lo:
        return f"payout {payout:.2f}x below {lo:.2f}x band"
    if payout > hi:
        return f"payout {payout:.2f}x above {hi:.2f}x band max"
    early_min = (settings["band_min"] if settings
                 else cfg.get("early_min_payout", 2.00))
    if elapsed_sec < cfg["early_sec"] and payout < early_min:
        mins = cfg["early_sec"] / 60
        return (f"payout {payout:.2f}x below {early_min:.2f}x early rule "
                f"(first {mins:g} min)")
    if elapsed_sec > cfg["retry_sec"]:
        return "entry window passed"
    cutoff = NORMAL_ENTRY_CUTOFF_SEC.get(cfg["tf_sec"], 0)
    if not advance and cfg["retry_sec"] - elapsed_sec <= cutoff:
        return (f"last {cutoff // 60} min: normal entry closed")
    return ""


def candle_colour(open_px, close_px):
    return "green" if close_px >= open_px else "red"


# NVDA trades 17:00-03:00 Dhaka on US trading days (Sifat
# 2026-12-22, replacing both the 2026-12-18 regular-hours-only
# rule and the 2026-12-21 always-ON change that lost ~$5
# off-hours in 12h). Implemented as 06:00-16:00 America/
# New_York Mon-Fri, which is 17:00-03:00 Dhaka in winter and
# 16:00-02:00 in summer (DST handled by the ET conversion).
# US holidays are not modelled; no fresh bars/market then
# simply means no signal.
US_EASTERN = ZoneInfo("America/New_York")


def us_market_open(now_ms):
    """True during the NVDA window 06:00-16:00 ET Mon-Fri."""
    et = datetime.fromtimestamp(now_ms / 1000, US_EASTERN)
    if et.weekday() >= 5:  # Sat/Sun
        return False
    mins = et.hour * 60 + et.minute
    return 6 * 60 <= mins < 16 * 60


def pair_market_open(pair_key, now_ms):
    """NVDA15 only during US regular hours; crypto always open.

    Restored 2026-12-22 at Sifat's order after the always-ON
    change (2026-12-21) lost ~$5 in off-hours rounds within
    12 hours: NVDA signals/advance only 17:00-03:00 Dhaka
    on US trading days (06:00-16:00 ET Mon-Fri). An already
    open round is exempt at the call sites (settlement and
    step 2 proceed), the Bot tab shows "Market closed"
    outside hours, and the manual toggle is never flipped.
    """
    if PAIRS[pair_key]["asset"] == "NVDA":
        return us_market_open(now_ms)
    return True


def is_balance_error(exc):
    """Binance -9000 balance variant (2026-12-25): get-quote
    checks the REAL account USDT balance even for a quote, so
    Demo failed every entry when the real balance was low.
    This is NOT liquidity and must never halve stake, count
    as advance certainty, or block Demo (own balance)."""
    text = str(exc).lower()
    return ("enough usdt" in text or "insufficient balance" in text
            or "insufficient funds" in text
            or "not enough balance" in text)


def is_amount_too_small_error(exc):
    """Binance -9000 amount variant (2026-12-25): the $0.10 /
    $0.01 Demo probe quotes are below the market threshold, so
    they always fail this way. NOT liquidity and NOT certainty:
    Demo must fall through to the market outcome price instead
    of retrying the same failing probe forever (3 entries sat
    pending 01:00-01:21 Dhaka)."""
    text = str(exc).lower()
    return ("order amount is too small" in text
            or "amount is too small" in text
            or "meet the market threshold" in text)


def is_liquidity_error(exc):
    """Binance -9000 liquidity variant: market lacks liquidity.

    A market condition, not a bot malfunction: retry faster and
    never count it toward the 3-error live auto-stop. The
    balance and amount-too-small variants of -9000 are excluded.
    """
    if is_balance_error(exc) or is_amount_too_small_error(exc):
        return False
    text = str(exc).lower()
    return "-9000" in text or "lacks enough liquidity" in text


def net_payout_from_price(price):
    """Net payout x from outcome price: shares 1/p per $1,
    minus 2% fee on min(p, 1-p) x shares (win claim only)."""
    if not price or not (0 < price < 1):
        return None
    return (1.0 / price) * (1.0 - 0.02 * min(price, 1.0 - price))


# Advance entry per timeframe: check window before candle close.
# Trigger is the current candle's same-direction payout being
# 1.00x-1.04x step 1 / 1.00x-1.06x step 2, not price move.
ADVANCE_RULES = {
    300: {"window_sec": 30},
    900: {"window_sec": 60},
    3600: {"window_sec": 60},
}
ADVANCE_SETTING_KEYS = {300: "advance_5m", 900: "advance_15m",
                        3600: "advance_1h"}


def advance_ready(pair_key, machine, current, now_ms):
    """Opposite direction if advance COULD fire, else None.

    Everything except the payout condition: exactly N-1 closed
    same-colour candles immediately before the current candle, not
    in a round/cooldown, inside the last seconds, current candle
    still that colour. Pure/tested.
    """
    cfg = PAIRS[pair_key]
    rule = ADVANCE_RULES.get(cfg["tf_sec"])
    if not rule or not current:
        return None
    if machine.in_round or machine.cooldown_colour is not None:
        return None
    if machine.run_count != cfg["n"] - 1 or not machine.run_colour:
        return None
    tf_ms = cfg["tf_sec"] * 1000
    start = current["start_ms"]
    # Run must be the candles immediately before the current one;
    # a stale/gapped sync must never advance-fire.
    if machine.last_candle_start is not None \
            and machine.last_candle_start != start - tf_ms:
        return None
    remaining = (start + tf_ms - now_ms) / 1000.0
    if remaining <= 0 or remaining > rule["window_sec"]:
        return None
    if not current["open_px"]:
        return None
    if candle_colour(current["open_px"],
                     current["close_px"]) != machine.run_colour:
        return None
    return "DOWN" if machine.run_colour == "green" else "UP"


def advance_signal(pair_key, machine, current, now_ms,
                   same_payout=None, settings=None):
    """Direction for an advance step-1 entry, or None. Pure/tested.

    Fires only when advance_ready AND the current candle's
    same-direction payout is 1.00x-1.04x (Sifat 2026-12-17,
    bound raised 1.01x -> 1.04x 2026-12-19: market ~96%+
    certain, so count the current candle as the Nth). Both
    directions; >1.04x (or no quote) never advances.
    """
    direction = advance_ready(pair_key, machine, current, now_ms)
    if not direction or same_payout is None:
        return None
    lo, hi = advance_certainty_range(step=1, settings=settings)
    if not (lo <= same_payout <= hi):
        return None
    return direction


class PairMachine:
    """Pure signal/cooldown state machine for one pair.

    Feed closed candles in order via on_closed_candle(start_ms, colour).
    Returns event dicts: {"type": "signal", direction, run_colour} when a
    round should start on the NEXT candle, {"type": "cooldown_end"}.
    Round step progression is driven by the engine calling
    round_step_result(won) after each settled step candle.
    """

    def __init__(self, pair_key):
        self.pair = pair_key
        self.n = PAIRS[pair_key]["n"]
        self.run_colour = None
        self.run_count = 0
        self.cooldown_colour = None  # run colour we must break
        self.in_round = False
        self.last_candle_start = None
        self.recent_colours = []  # last closed colours, cap 12

    def on_closed_candle(self, start_ms, colour):
        if self.last_candle_start is not None and start_ms <= self.last_candle_start:
            return []  # duplicate / out of order guard
        tf_ms = PAIRS[self.pair]["tf_sec"] * 1000
        if self.last_candle_start is not None \
                and start_ms > self.last_candle_start + tf_ms \
                and not self.in_round:
            # Gap in feed: candles are not consecutive, old run and
            # cooldown cannot carry across it.
            self.run_colour, self.run_count = None, 0
            self.cooldown_colour = None
            self.recent_colours = []
        self.last_candle_start = start_ms
        self.recent_colours = (self.recent_colours + [colour])[-12:]
        events = []
        if self.in_round:
            # Engine settles the step first (round_step_result); candle
            # colour still updates run tracking below once round ends.
            return events
        if self.cooldown_colour is not None:
            if colour != self.cooldown_colour:
                self.cooldown_colour = None
                self.run_colour, self.run_count = colour, 1
                events.append({"type": "cooldown_end"})
            else:
                self.run_colour, self.run_count = colour, self.run_count + 1
            return events
        if colour == self.run_colour:
            self.run_count += 1
        else:
            self.run_colour, self.run_count = colour, 1
        if self.run_count >= self.n:
            direction = "DOWN" if colour == "green" else "UP"
            events.append({"type": "signal", "direction": direction,
                           "run_colour": colour})
            self.in_round = True
            self.cooldown_colour = colour
        return events

    def signal_skipped(self):
        """Weak-filter skip: no round, no cooldown.

        Run stays counted, so if the next candle is the same
        colour the signal is re-evaluated (backtest behaviour);
        an opposite candle resets the run as usual.
        """
        self.in_round = False
        self.cooldown_colour = None

    def round_finished(self, last_colour, candle_start_ms=None):
        """Call when a round ends (win/stop/unfilled) after settlement.

        Cooldown stays until a closed candle breaks the run colour.
        If the settling candle already broke it, cooldown ends now and
        that candle counts as run_count=1 of the new colour.
        """
        self.in_round = False
        if candle_start_ms is not None and (
                self.last_candle_start is None
                or candle_start_ms > self.last_candle_start):
            # Settling candle already counted here; feed replay of the
            # same candle must not count it again (false next signal).
            self.last_candle_start = candle_start_ms
            self.recent_colours = \
                (self.recent_colours + [last_colour])[-12:]
        if self.cooldown_colour is not None and last_colour != self.cooldown_colour:
            self.cooldown_colour = None
            self.run_colour, self.run_count = last_colour, 1
        elif last_colour == self.cooldown_colour:
            self.run_colour = last_colour
            self.run_count = max(self.run_count, self.n)


def _yahoo_buckets(payload, tf_sec):
    """Yahoo bars grouped by timeframe bucket, time-ordered.

    Yahoo appends an extra bar stamped at the latest trade time
    (unaligned, open == close == latest price) after the real
    still-open bar. It must never replace the real candle: the
    bucket open comes from the first (real) bar and only the
    close is refreshed from the latest bar. A bucket holding
    only that extra bar is not a real candle. (2026-12-31:
    NVDA Down trade showed Losing because the extra bar made
    the current candle always green.)
    """
    try:
        result = payload["chart"]["result"][0]
        stamps = result["timestamp"]
        quote = result["indicators"]["quote"][0]
        opens, closes = quote["open"], quote["close"]
    except (KeyError, IndexError, TypeError):
        return {}
    tf_ms = tf_sec * 1000
    buckets = {}
    for t, o, c in zip(stamps, opens, closes):
        if o is None or c is None:
            continue
        t_ms = int(t) * 1000
        start_ms = t_ms - t_ms % tf_ms
        buckets.setdefault(start_ms, []).append(
            (t_ms, float(o), float(c)))
    out = {}
    for start_ms, bars in buckets.items():
        bars.sort()
        if all(t_ms % tf_ms for t_ms, _, _ in bars):
            continue  # only Yahoo's extra latest-price bar
        out[start_ms] = {"start_ms": start_ms,
                         "open_px": bars[0][1],
                         "close_px": bars[-1][2]}
    return out


def parse_yahoo_candles(payload, tf_sec=900, now_ms=None):
    """Closed candles from a Yahoo Finance chart payload (NVDA).

    Pure function, unit-tested with a mocked payload. Bars with
    missing open/close or still-open bars are dropped, never guessed.
    """
    now_ms = now_ms or int(time.time() * 1000)
    out = []
    for start_ms, candle in sorted(
            _yahoo_buckets(payload, tf_sec).items()):
        if start_ms + tf_sec * 1000 > now_ms:
            continue  # still open
        out.append({**candle,
                    "colour": candle_colour(candle["open_px"],
                                            candle["close_px"])})
    return out


def parse_yahoo_current(payload, tf_sec=900, now_ms=None):
    """Still-open candle from a Yahoo payload, or None (NVDA advance)."""
    now_ms = now_ms or int(time.time() * 1000)
    bucket = now_ms - now_ms % (tf_sec * 1000)
    return _yahoo_buckets(payload, tf_sec).get(bucket)


def parse_klines_candles(rows, tf_sec, now_ms):
    """Closed bucket candles from Binance 1m kline rows. Pure/tested.

    Bucket open = first 1m OPEN (r[1]), close = last 1m close (r[4]).
    """
    minutes = tf_sec // 60
    buckets = {}
    for r in rows:
        start = int(r[0])
        bucket = start - (start % (tf_sec * 1000))
        buckets.setdefault(bucket, []).append(
            (start, float(r[1]), float(r[4])))
    out = []
    for bucket in sorted(buckets):
        mins = sorted(buckets[bucket])
        if bucket + tf_sec * 1000 > now_ms:
            continue  # still open
        if len(mins) < minutes * 0.8:
            continue  # incomplete data, do not guess
        open_px, close_px = mins[0][1], mins[-1][2]
        out.append({"start_ms": bucket, "open_px": open_px,
                    "close_px": close_px,
                    "colour": candle_colour(open_px, close_px)})
    return out


def parse_klines_current(rows, tf_sec, now_ms):
    """Still-open bucket candle from 1m rows, or None. Pure/tested."""
    bucket = now_ms - (now_ms % (tf_sec * 1000))
    mins = sorted(
        (int(r[0]), float(r[1]), float(r[4])) for r in rows
        if bucket <= int(r[0]) < bucket + tf_sec * 1000)
    if not mins:
        return None
    return {"start_ms": bucket, "open_px": mins[0][1],
            "close_px": mins[-1][2]}


NATIVE_INTERVALS = {300: "5m", 900: "15m", 3600: "1h"}
FEED_HOSTS = ("https://api.binance.com",
              "https://data-api.binance.vision")
# Serve last-good closed candles this long while the feed is down
# (duplicate/out-of-order guards make stale closed candles safe: no
# new signal can fire from them). Current candle: same bucket only.
STALE_CLOSED_SEC = 900
STALE_CURRENT_SEC = 60
# After a failed fetch, wait this long before hitting the feed again
# for the same key (stale cache is served meanwhile).
FEED_FAIL_COOLDOWN_SEC = 20


def parse_native_candles(rows, tf_sec, now_ms):
    """Closed candles from native-interval kline rows. Pure/tested.

    Each row IS one candle: open r[1], close r[4]. Still-open last
    row dropped; rows not aligned to the timeframe dropped.
    """
    tf_ms = tf_sec * 1000
    out = []
    for r in rows or []:
        try:
            start = int(r[0])
            open_px, close_px = float(r[1]), float(r[4])
        except (TypeError, ValueError, IndexError):
            continue
        if start % tf_ms or start + tf_ms > now_ms:
            continue
        out.append({"start_ms": start, "open_px": open_px,
                    "close_px": close_px,
                    "colour": candle_colour(open_px, close_px)})
    dedup = {c["start_ms"]: c for c in out}
    return [dedup[k] for k in sorted(dedup)]


def parse_native_current(rows, tf_sec, now_ms):
    """Still-open candle from native-interval rows, or None."""
    bucket = now_ms - (now_ms % (tf_sec * 1000))
    for r in rows or []:
        try:
            if int(r[0]) == bucket:
                return {"start_ms": bucket, "open_px": float(r[1]),
                        "close_px": float(r[4])}
        except (TypeError, ValueError, IndexError):
            continue
    return None


class FeedError(Exception):
    """Concise feed failure (no URL dump for the app toast)."""


class BinanceFeed:
    """Closed candles: Binance public spot klines at the native
    interval (5m/15m/1h); NVDA from Yahoo Finance 15m bars.

    Resilience (2026-12-18 feed 500): small native-interval requests,
    retry with backoff on 5xx/429/connection errors, fallback host
    data-api.binance.vision, last-good cache served briefly on
    failure, and a per-key failure cooldown so a down feed is not
    hammered (or toasted) every tick.
    """

    def __init__(self, session=None, sleep_fn=None, now_fn=None):
        self.session = session or requests.Session()
        self._sleep = sleep_fn or time.sleep
        self._now = now_fn or time.time
        self._cache = {}   # key -> (fetched_at, value)
        self._failed = {}  # key -> (failed_at, FeedError)

    # -- low-level fetch with retry + host fallback --
    def _get_json(self, urls_params, headers=None):
        """GET JSON trying each (url, params); retry 5xx/429/conn.

        Two attempts per URL with backoff (0.5s, then next URL);
        Retry-After honoured up to 5s. Raises FeedError (concise).
        """
        last = None
        for url, params in urls_params:
            for attempt in range(2):
                try:
                    resp = self.session.get(
                        url, params=params, headers=headers,
                        timeout=15)
                except requests.RequestException as e:
                    last = FeedError(
                        f"feed unreachable ({type(e).__name__})")
                    if attempt == 0:
                        self._sleep(0.5)
                        continue
                    break
                if resp.status_code == 200:
                    try:
                        return resp.json()
                    except ValueError:
                        last = FeedError("feed returned bad JSON")
                        break
                last = FeedError(f"feed HTTP {resp.status_code}")
                if resp.status_code in (429, 500, 502, 503, 504) \
                        and attempt == 0:
                    delay = 0.5
                    if resp.status_code == 429:
                        try:
                            delay = min(5.0, max(0.5, float(
                                resp.headers.get("Retry-After", 0.5))))
                        except (TypeError, ValueError):
                            delay = 1.0
                    self._sleep(delay)
                    continue
                break  # other statuses: try next host, no retry
        raise last or FeedError("feed unavailable")

    def _klines(self, symbol, tf_sec, limit):
        interval = NATIVE_INTERVALS[tf_sec]
        params = {"symbol": symbol, "interval": interval,
                  "limit": limit}
        return self._get_json(
            [(f"{h}/api/v3/klines", params) for h in FEED_HOSTS])

    def _yahoo(self, range_):
        return self._get_json(
            [("https://query1.finance.yahoo.com/v8/finance/chart/NVDA",
              {"interval": "15m", "range": range_})],
            headers={"User-Agent": "Mozilla/5.0"})

    def _cached_or_fetch(self, key, fresh_sec, stale_sec, fetch,
                         stale_ok=None, valid_fn=None):
        """Fresh cache -> fetch -> stale cache on failure -> raise.

        valid_fn(value) False = cached value is missing data that
        must exist by now (e.g. the just-closed candle right after
        a boundary): refetch instead of serving it for fresh_sec.
        """
        now = self._now()
        hit = self._cache.get(key)
        if hit and now - hit[0] < fresh_sec \
                and (valid_fn is None or valid_fn(hit[1])):
            return hit[1]
        failed = self._failed.get(key)
        if failed and now - failed[0] < FEED_FAIL_COOLDOWN_SEC:
            if hit and now - hit[0] < stale_sec \
                    and (stale_ok is None or stale_ok(hit[1])):
                return hit[1]
            raise failed[1]
        try:
            out = fetch()
        except FeedError as e:
            self._failed[key] = (now, e)
            if hit and now - hit[0] < stale_sec \
                    and (stale_ok is None or stale_ok(hit[1])):
                return hit[1]  # last-good, briefly
            raise
        self._failed.pop(key, None)
        self._cache[key] = (self._now(), out)
        return out

    def closed_candles(self, symbol, tf_sec, limit_buckets=12):
        # Several pairs share symbol+timeframe; cache briefly so a
        # tick does not refetch identical klines per pair.
        def fetch():
            now_ms = int(self._now() * 1000)
            if symbol == "NVDA":
                return parse_yahoo_candles(
                    self._yahoo("5d"), tf_sec, now_ms)[-limit_buckets:]
            rows = self._klines(symbol, tf_sec, limit_buckets + 1)
            return parse_native_candles(
                rows, tf_sec, now_ms)[-limit_buckets:]
        def has_latest_closed(candles):
            # First check within ~3s of candle start (Sifat
            # 2026-12-19): a cache fetched before the boundary
            # lacks the just-closed candle and must not hide the
            # signal for the 15s fresh window.
            if not candles:
                return False
            bucket = int(self._now() * 1000)
            bucket -= bucket % (tf_sec * 1000)
            return candles[-1]["start_ms"] >= bucket - tf_sec * 1000
        return self._cached_or_fetch(
            (symbol, tf_sec, limit_buckets), fresh_sec=15,
            stale_sec=STALE_CLOSED_SEC, fetch=fetch,
            valid_fn=has_latest_closed)

    def current_candle(self, symbol, tf_sec):
        """Still-open candle {start_ms, open_px, close_px=latest}."""
        bucket = int(self._now() * 1000)
        bucket -= bucket % (tf_sec * 1000)

        def fetch():
            now_ms = int(self._now() * 1000)
            if symbol == "NVDA":
                return parse_yahoo_current(
                    self._yahoo("1d"), tf_sec, now_ms)
            rows = self._klines(symbol, tf_sec, 2)
            return parse_native_current(rows, tf_sec, now_ms)
        return self._cached_or_fetch(
            ("current", symbol, tf_sec), fresh_sec=5,
            stale_sec=STALE_CURRENT_SEC, fetch=fetch,
            stale_ok=lambda v: bool(v)
            and v.get("start_ms") == bucket)


def simulated_payout(round_id, pair_key=None):
    """Deterministic simulated payout inside the band, labelled.

    1.93x-2.30x for every timeframe (Sifat 2026-12-21 band
    1.93x-2.50x), so paper entries still fill inside the band.
    """
    h = int(hashlib.sha256(round_id.encode()).hexdigest()[:8], 16)
    return round(1.93 + (h % 38) / 100.0, 2)  # 1.93x - 2.30x


# Live advance quotes cluster below the normal band (Dec 24
# live: step-1 quotes mostly 1.73x-1.89x, median 1.852x, fills
# at the 1.92x floor; advance fills avg 1.867x). Demo advance
# with a low REAL balance cannot get a next-candle quote or
# market price, so it uses this deterministic, labelled
# simulated payout drawn from that observed cluster instead
# of never filling (Dec 25: 0 advance fills, 78 balance-low
# records). Floors still apply: step 1 at 1.92x fills rarely,
# step 2 at 1.75x usually fills, like live.
SIMULATED_ADVANCE_PAYOUTS = (1.73, 1.76, 1.79, 1.82, 1.85,
                             1.8853, 1.8853, 1.89, 1.92)


def simulated_advance_payout(round_id, step=1):
    h = int(hashlib.sha256(
        f"{round_id}-advance-s{step}".encode()
    ).hexdigest()[:8], 16)
    return SIMULATED_ADVANCE_PAYOUTS[
        h % len(SIMULATED_ADVANCE_PAYOUTS)]


def default_state_file():
    """Persistent state path (Sifat 2026-12-18: update-e data
    chole jay). STATE_FILE env wins; else Railway Volume mount
    (RAILWAY_VOLUME_MOUNT_PATH, default /data) when mounted;
    else local auto_state.json beside the code."""
    env = os.environ.get("STATE_FILE") \
        or os.environ.get("AUTO_STATE_FILE")
    if env:
        return env
    mount = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or "/data"
    if os.path.isdir(mount) and os.access(mount, os.W_OK):
        return os.path.join(mount, "state.json")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "auto_state.json")


class AutoTrader:
    """Engine: Live and Demo are independent toggles (Sifat
    2026-12-26). Either runs alone; both run only when he turns
    both ON separately. Separate machines/active rounds per mode,
    separate pair ON/OFF per mode, shared custom settings/stakes,
one tick thread, Live first."""

    @property
    def pairs_on(self):
        # Legacy view = Demo map. Live/Demo maps are separate
        # (Sifat 2026-12-29); use pair_on()/pairs_on_by_mode.
        return self._pairs_on_by_mode["paper"]

    @pairs_on.setter
    def pairs_on(self, value):
        self._pairs_on_by_mode = {
            mode: {k: bool((value or {}).get(k, False))
                   for k in PAIRS}
            for mode in ("live", "paper")}

    def pair_on(self, pair, mode=None):
        return bool(self._pairs_on_by_mode[mode or self._ctx_mode]
                    .get(pair))

    @property
    def pairs_on_by_mode(self):
        return self._pairs_on_by_mode

    @property
    def mode(self):
        running = getattr(self, "running_modes", set())
        if running == {"live", "paper"}:
            return "both"
        if running == {"live"}:
            return "live"
        if running == {"paper"}:
            return "paper"
        return "stopped"

    @mode.setter
    def mode(self, value):
        if value == "stopped":
            self.running_modes = set()
        elif value in ("live", "paper"):
            self.running_modes = {value}
            if hasattr(self, "_contexts"):
                self._activate_ctx(value)
        elif value == "both":
            self.running_modes = {"live", "paper"}
        else:
            raise ValueError(f"Unknown mode {value}")

    def _activate_ctx(self, mode):
        ctx = self._contexts[mode]
        self._ctx_mode = mode
        self.machines = ctx["machines"]
        self.active = ctx["active"]
        self._needs_sync = ctx["needs_sync"]
        self._fed_candles = ctx["fed_candles"]
        self._advance_certainty = ctx["advance_certainty"]
        self._step2_advance_certainty = \
            ctx["step2_advance_certainty"]

    def _ctx_running(self):
        return self._ctx_mode in self.running_modes

    def _all_active(self):
        out = []
        for mode in ("live", "paper"):
            out.extend(self._contexts[mode]["active"].values())
        return out

    def __init__(self, state_file=None, notify=None, demo=False,
                 feed=None, live_client_factory=None):
        self.state_file = state_file or default_state_file()
        self._migrate_state_file()
        self.notify = notify or (lambda text: print("[auto]", text))
        self.demo = demo
        self.feed = feed or BinanceFeed()
        self.live_client_factory = live_client_factory
        self.lock = threading.RLock()
        self.running_modes = set()  # subset of {"live", "paper"}
        self._ctx_mode = "paper"
        # Baked defaults first (Sifat 2026-12-17 23:53 screenshots);
        # saved state overlays in _load_state, except a one-time
        # defaults-version migration replaces toggles/stakes/advance.
        _defaults = {k: bool(cfg["default_on"])
                     for k, cfg in PAIRS.items()}
        self._pairs_on_by_mode = {"live": dict(_defaults),
                                  "paper": dict(_defaults)}
        # Per-pair editable stakes (baked default per pair); saved
        # state overlays in _load_state after the one-time migration.
        self.pair_stakes = {k: dict(cfg.get("default_stakes",
                                        DEFAULT_STAKES))
                           for k, cfg in PAIRS.items()}
        # Per-pair Advance setting overrides (Sifat 2026-12-22);
        # empty = global defaults exactly as before.
        self.pair_settings = {k: {} for k in PAIRS}
        # Per-mode contexts: machines/active/sync/caches never
        # shared between Live and Demo, so neither can block,
        # duplicate or settle the other's round.
        self._contexts = {
            mode: {"machines": {k: PairMachine(k) for k in PAIRS},
                   "active": {}, "needs_sync": set(PAIRS),
                   "fed_candles": {}, "advance_certainty": {},
                   "step2_advance_certainty": {}}
            for mode in ("live", "paper")}
        self._activate_ctx("paper")
        self.entered = set()   # duplicate-entry guard keys
        self.finished_rounds = set()  # round ids already in ledger
        self.notified = set()  # entry/result notification dedupe keys
        self.rounds = []       # bot ledger (paper + live, tagged by mode)
        self.paper_balance = PAPER_START_BALANCE
        # Display/planner only (Sifat 2026-12-27): never changes
        # real Binance balance or trading safety checks.
        self.live_balance = 50.0
        self.live_errors = 0
        self.last_error = ""
        self.started_at = time.time()
        self.last_tick_at = None  # epoch of last engine tick
        self.error_alerter = ErrorAlerter()  # /healthz only, no Telegram
        self.feed_source = {}  # pair -> binance-past | spot-fallback
        # Last advance decision per pair + latest overall, for
        # /healthz diagnosis without Telegram (no stakes/secrets).
        self.last_advance = None
        self.advance_by_pair = {}
        # Entry-decision log for Muse in /healthz ONLY (Sifat
        # 2026-12-18; never his Telegram): bounded recent list,
        # sanitized (no stake/balance/PnL/user id/secrets).
        self.entry_decisions = []
        self._decision_skip_logged = set()
        self._decision_throttle = {}
        # Past Markets correction tracking: colours already fed to
        # each machine, so a late authoritative colour can re-sync
        # run counting without duplicate signals.
        # Sanitized structured candidate fields from the last
        # market no-match, for /healthz diagnosis.
        self.last_market_debug = None
        # Tick latency measurement for /healthz.
        self.tick_duration_ms = None
        self.tick_max_ms = None
        self._last_entry_try = {}
        # Advance retry: certainty result cached per current candle
        # so tick retries (every ~5s until candle start) re-try the
        # next-candle market search without re-quoting certainty.
        # Same cache for step-2 advance certainty (certain step-1
        # loss), keyed pair -> (candle_end_ms, round_id, certainty).
        self._client_cache = None
        # User settings (persisted): daily midnight report ON by
        # default; paper trade notifications OFF (spam), live trade
        # notifications always ON.
        self.settings = {"daily_report": True,
                         "paper_notifications": False,
                         # Live trade notifications On/Off (Sifat
                         # Dec28 note; default ON, as before).
                         "live_notifications": True,
                         # Blur only the N=.. part of pair names
                         # in the app (Sifat Dec28; default OFF).
                         "blur_n": False,
                         "sound": True, "sound_style": "soft",
                         "ring_color": "auto",
                         # Advance entry: 15m/1H ON, 5m OFF (Sifat
                         # 2026-12-17); toggles in Bot tab.
                         "advance_5m": False, "advance_15m": True,
                         "advance_1h": True,
                         # Step-1 entry miss -> $1 step-2 try
                         # (Sifat Dec30 note; default ON, Bot tab
                         # On/Off). Only when the missed step-1
                         # candle would have lost.
                         "miss_step2_try": True,
                         # UI Live/Demo view selection (persisted,
                         # Sifat Dec26): reopen opens same mode.
                         "view_mode": "demo"}
        self.daily_report_last_sent = ""  # YYYY-MM-DD reported
        self.monthly_report_last_sent = ""  # YYYY-MM reported
        self.trade_vault_sync_notified = ""  # YYYY-MM-DD messaged
        # Message id of the bot's own pinned daily PnL photo, so
        # only that pin is replaced next day (never his other pins).
        self.daily_pinned_message_id = None
        # Latest current candle per pair (open-trade live view).
        self._current_candles = {}
        # guard -> True when the last entry failure was liquidity
        # (-9000): retry on the same 2s entry cadence.
        self._entry_liquidity_retry = {}
        # guard -> stake scale after liquidity failures (Sifat
        # 2026-12-19): each -9000 / confirmed Buy Failed halves
        # the retry stake (floor $1, Binance minimum) inside the entry
        # window, so a thin book can still fill part of the
        # intended stake instead of missing the entry entirely.
        self._liquidity_stake_scale = {}
        # guard -> placed live order awaiting fill verification
        # (2026-12-18 BTC5M7 incident: place reply OK, bundle
        # failed later, bot booked a false WIN). Persisted in
        # state so a restart/deploy mid-round resumes checking
        # and never re-places blindly or books unverified PnL.
        self.pending_verify = {}
        # Pending Telegram notifications (2026-12-22): entry/result
        # messages whose send failed, retried with dedupe so a
        # retry can never duplicate a delivered message.
        self.pending_notifications = {}
        self._notify_retry_at = 0.0
        # Stale-feed guard state per pair (2026-12-22).
        self.feed_stale = {}
        # Applied one-time ledger correction ids (healthz count
        # only) + ids already processed, so a correction can
        # never re-run or touch a later legitimate round.
        self.ledger_corrections = []
        self._ledger_corrections_done = set()
        self._load_state()
        self._load_decision_log()
        self._thread = None
        self._stop_thread = threading.Event()

    # ---------- persistence ----------
    def _migrate_state_file(self):
        """First boot on the volume: copy the old local state so
        rounds/settings survive the move. Never overwrites."""
        try:
            if os.path.exists(self.state_file):
                return
            legacy = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "auto_state.json")
            if os.path.abspath(legacy) == os.path.abspath(
                    self.state_file) or not os.path.exists(legacy):
                return
            os.makedirs(os.path.dirname(self.state_file),
                        exist_ok=True)
            import shutil
            shutil.copyfile(legacy, self.state_file)
            print(f"state migrated {legacy} -> {self.state_file}")
        except OSError as e:
            print("state migration failed:", e)

    def _load_state(self):
        try:
            with open(self.state_file) as f:
                s = json.load(f)
            self.paper_balance = float(s.get("paper_balance",
                                             PAPER_START_BALANCE))
            self.live_balance = float(s.get("live_balance", 50.0))
            self.rounds = s.get("rounds", [])
            self.entered = set(s.get("entered", []))
            self.finished_rounds = set(s.get("finished_rounds", []))
            self.finished_rounds.update(
                r["id"] for r in self.rounds if r.get("id"))
            self.notified = set(s.get("notified", []))
            # Preserve current set in BOTH modes on migration:
            # old shared pairs_on copies to Live and Demo, then
            # saved per-mode maps overlay independently.
            for k, v in (s.get("pairs_on") or {}).items():
                if k in PAIRS:
                    for mode in ("live", "paper"):
                        self._pairs_on_by_mode[mode][k] = bool(v)
            for mode, saved in (s.get("pairs_on_by_mode")
                                or {}).items():
                if mode in self._pairs_on_by_mode \
                        and isinstance(saved, dict):
                    for k, v in saved.items():
                        if k in PAIRS:
                            self._pairs_on_by_mode[mode][k] = bool(v)
            for k, v in (s.get("pair_stakes") or {}).items():
                if k in self.pair_stakes and isinstance(v, dict):
                    try:
                        s1, s2 = validate_stakes(
                            v.get("1", v.get("step1", 1.0)),
                            v.get("2", v.get("step2", 2.0)))
                        self.pair_stakes[k] = {1: s1, 2: s2}
                    except ValueError:
                        pass  # invalid saved stakes -> keep $1/$2
            for k, v in (s.get("pair_settings") or {}).items():
                if k in self.pair_settings and isinstance(v, dict):
                    try:
                        self.pair_settings[k] = \
                            validate_pair_settings(
                                effective_pair_settings(v))
                    except ValueError:
                        pass  # invalid saved -> global defaults
            self._merge_settings(s.get("settings") or {})
            self.daily_report_last_sent = str(
                s.get("daily_report_last_sent") or "")
            self.monthly_report_last_sent = str(
                s.get("monthly_report_last_sent") or "")
            self.trade_vault_sync_notified = str(
                s.get("trade_vault_sync_notified") or "")
            pv = s.get("pending_verify") or {}
            if isinstance(pv, dict):
                self.pending_verify = {
                    str(k): v for k, v in pv.items()
                    if isinstance(v, dict) and v.get("pair") in PAIRS
                    and isinstance(v.get("round"), dict)}
            pn = s.get("pending_notifications") or {}
            if isinstance(pn, dict):
                self.pending_notifications = {
                    str(k): v for k, v in pn.items()
                    if isinstance(v, dict) and v.get("text")}
            self._saved_active_rounds = (
                s.get("active_rounds")
                if isinstance(s.get("active_rounds"), dict) else {})
            pin_id = s.get("daily_pinned_message_id")
            self.daily_pinned_message_id = (
                int(pin_id) if str(pin_id or "").isdigit() else None)
            self.ledger_corrections = [
                str(x) for x in (s.get("ledger_corrections") or [])
                if isinstance(x, str)]
            self._ledger_corrections_done = {
                str(x)
                for x in (s.get("ledger_corrections_done") or [])
                if isinstance(x, str)}
            self._apply_ledger_correction()
            self._apply_ledger_correction2()
            if s.get("defaults_version") != DEFAULTS_VERSION:
                # One-time reset to Sifat's baked defaults (23:53
                # screenshots): toggles, stakes, advance switches.
                # Rounds, balance, other settings are preserved.
                _d = {k: bool(cfg["default_on"])
                      for k, cfg in PAIRS.items()}
                self._pairs_on_by_mode = {"live": dict(_d),
                                          "paper": dict(_d)}
                self.pair_stakes = {
                    k: dict(cfg.get("default_stakes", DEFAULT_STAKES))
                    for k, cfg in PAIRS.items()}
                self.settings["advance_5m"] = False
                self.settings["advance_15m"] = True
                self.settings["advance_1h"] = True
                self._save_state()
        except (OSError, ValueError):
            pass
        # Restore rounds with an unverified placed order: they
        # stay awaiting_verify (duplicate guard held, no new
        # order) and tick verification resumes checking Binance
        # even while stopped, so real money is never lost track
        # of across a deploy.
        self._activate_ctx("live")
        for guard, rec in self.pending_verify.items():
            pair = rec["pair"]
            rnd = self._restore_pending_round(rec, guard)
            self.active[pair] = rnd
            self.entered.add(guard)
            m = self.machines[pair]
            m.in_round = True
            m.cooldown_colour = rnd.get("run_colour")
        # Restore active rounds (2026-12-22): a deploy/restart no
        # longer forgets a filled/awaiting round. Restored rounds
        # stay frozen until Sifat presses Start (mode stays
        # stopped; never auto-resume LIVE), then settlement /
        # step 2 / entry resume from the saved state. Exception
        # (2026-12-30): settlement bookkeeping of an already-
        # filled restored round runs without Start; no new order.
        for key, rnd in (getattr(self, "_saved_active_rounds", {})
                         or {}).items():
            pair = key.split(":", 1)[-1]
            if pair not in PAIRS or not isinstance(rnd, dict):
                continue
            ctx = self._contexts.get(rnd.get("mode"))
            if ctx is None or pair in ctx["active"]:
                continue
            self._activate_ctx(rnd["mode"])
            if not isinstance(rnd, dict):
                continue
            if rnd.get("state") not in ("awaiting_entry",
                                        "awaiting_settle",
                                        "awaiting_verify"):
                continue
            if not rnd.get("id") or rnd["id"] in self.finished_rounds:
                continue
            if rnd.get("mode") not in ("paper", "live"):
                continue
            rnd = json.loads(json.dumps(rnd))
            rnd["restored"] = True
            self.active[pair] = rnd
            m = self.machines[pair]
            m.in_round = True
            m.cooldown_colour = rnd.get("run_colour")
            self._needs_sync.discard(pair)
        # Never resume trading after restart. Live and Demo both
        # start stopped; Sifat turns each ON again himself.
        self.running_modes = set()
        self._activate_ctx("paper")

    @staticmethod
    def _is_step2_advance_rec(rec):
        """Pending-verify record for a step-2 advance order."""
        rnd = rec.get("round") or {}
        fill = rec.get("fill") or {}
        return bool(rnd.get("step2_advance")
                    and fill.get("step") == 2)

    @classmethod
    def _restore_pending_round(cls, rec, guard):
        """Active-round form of a pending-verify snapshot.

        A step-2 advance placed before step 1 settled restores as
        the step-1 round awaiting settlement (step-2 order still
        pending-verify), so the step-1 candle still settles and
        no duplicate step 2 can be placed after a restart.
        """
        rnd = dict(rec["round"])
        if cls._is_step2_advance_rec(rec) \
                and not rnd.get("step1_settled"):
            rnd["step"] = 1
            rnd["candle_start_ms"] = rnd.get(
                "step1_candle_start_ms", rnd["candle_start_ms"])
            rnd["state"] = "awaiting_settle"
            rnd["step2_advance_pending_guard"] = guard
            return rnd
        rnd["state"] = "awaiting_verify"
        return rnd

    @staticmethod
    def _is_false_win_round(r):
        """Strict identity of the one approved correction target:
        live BTC5M7 Up WIN pnl ~+1.29 finished 2026-12-18
        16:10-16:20 Dhaka, single step-1 fill stake ~$1 payout
        ~2.29x when fills are present. Anything else: no match."""
        if not isinstance(r, dict) or r.get("corrected_from"):
            return False
        if (r.get("pair") != "BTC5M7" or r.get("mode") != "live"
                or str(r.get("direction") or "").upper() != "UP"
                or r.get("result") != "WIN"):
            return False
        try:
            if abs(float(r.get("pnl")) - 1.29) > 0.005:
                return False
            finished = int(r.get("finished_ms") or 0)
        except (TypeError, ValueError):
            return False
        lo, hi = _LEDGER_CORRECTION_WINDOW_MS
        if not lo <= finished < hi:
            return False
        fills = r.get("fills")
        if fills:
            if not isinstance(fills, list) or len(fills) != 1:
                return False
            fill = fills[0]
            if not isinstance(fill, dict):
                return False
            if fill.get("step") not in (None, 1):
                return False
            try:
                if abs(float(fill.get("stake")) - 1.0) > 0.005:
                    return False
                if fill.get("payout") is not None and abs(
                        float(fill["payout"]) - 2.29) > 0.005:
                    return False
            except (TypeError, ValueError):
                return False
        return True

    def _apply_ledger_correction(self):
        """One-time, idempotent: correct the single false WIN to
        UNFILLED pnl 0. Zero/multiple matches change nothing and
        leave a sanitized /healthz note. Marked done in state
        either way so it never re-runs."""
        if LEDGER_CORRECTION_ID in self._ledger_corrections_done:
            return
        matches = [r for r in self.rounds
                   if self._is_false_win_round(r)]
        self._ledger_corrections_done.add(LEDGER_CORRECTION_ID)
        if len(matches) != 1:
            self.error_alerter.alert(
                f"ledger correction {LEDGER_CORRECTION_ID}: "
                f"{len(matches)} matches, no change")
            self._save_state()
            return
        r = matches[0]
        r["corrected_from"] = {
            "correction_id": LEDGER_CORRECTION_ID,
            "result": r.get("result"), "pnl": r.get("pnl"),
            "reason": r.get("reason", ""),
            "fills": r.get("fills") or []}
        r["result"] = "UNFILLED"
        r["pnl"] = 0.0
        r["reason"] = "order failed (fill not verified; corrected)"
        # No fill ever happened: clearing fills keeps Bot card
        # staked/count and History bot-matching honest too. The
        # original fill stays in corrected_from for audit.
        r["fills"] = []
        if LEDGER_CORRECTION_ID not in self.ledger_corrections:
            self.ledger_corrections.append(LEDGER_CORRECTION_ID)
        self._save_state()

    @staticmethod
    def _is_nearflat_step2_round(r):
        """Strict identity of the second approved correction
        target: live ETH Up STOP pnl -3.00 finished 2026-12-21
        14:59-15:10 Dhaka, fills step1 $1 @~2.087x and step2
        $2 @~2.00x. Anything else: no match."""
        if not isinstance(r, dict) or r.get("corrected_from"):
            return False
        if (r.get("pair") != "ETH" or r.get("mode") != "live"
                or str(r.get("direction") or "").upper() != "UP"
                or r.get("result") != "STOP"):
            return False
        try:
            if abs(float(r.get("pnl")) + 3.0) > 0.005:
                return False
            finished = int(r.get("finished_ms") or 0)
        except (TypeError, ValueError):
            return False
        lo, hi = _LEDGER_CORRECTION2_WINDOW_MS
        if not lo <= finished < hi:
            return False
        fills = r.get("fills")
        if not isinstance(fills, list) or len(fills) != 2:
            return False
        by_step = {}
        for fill in fills:
            if not isinstance(fill, dict):
                return False
            by_step[fill.get("step")] = fill
        if set(by_step) != {1, 2}:
            return False
        try:
            if abs(float(by_step[1].get("stake")) - 1.0) > 0.005:
                return False
            if abs(float(by_step[1].get("payout")) - 2.087) > 0.005:
                return False
            if abs(float(by_step[2].get("stake")) - 2.0) > 0.005:
                return False
            if abs(float(by_step[2].get("payout")) - 2.0) > 0.005:
                return False
        except (TypeError, ValueError):
            return False
        return True

    def _apply_ledger_correction2(self):
        """One-time, idempotent: ETH 2026-12-21 14:30 near-flat
        round STOP -3.00 -> -0.87 (step 1 really won +1.13,
        step 2 wrongly taken and lost -2.00). Result stays STOP
        (net negative); fills are real and stay. Zero/multiple
        matches change nothing and leave a /healthz note."""
        if LEDGER_CORRECTION2_ID in self._ledger_corrections_done:
            return
        matches = [r for r in self.rounds
                   if self._is_nearflat_step2_round(r)]
        self._ledger_corrections_done.add(LEDGER_CORRECTION2_ID)
        if len(matches) != 1:
            self.error_alerter.alert(
                f"ledger correction {LEDGER_CORRECTION2_ID}: "
                f"{len(matches)} matches, no change")
            self._save_state()
            return
        r = matches[0]
        r["corrected_from"] = {
            "correction_id": LEDGER_CORRECTION2_ID,
            "result": r.get("result"), "pnl": r.get("pnl"),
            "reason": r.get("reason", ""),
            "fills": r.get("fills") or []}
        r["result"] = "STOP"
        r["pnl"] = -0.87
        r["reason"] = ("corrected: step 1 won +1.13 (near-flat "
                       "feed disagreement), step 2 wrongly taken")
        if LEDGER_CORRECTION2_ID not in self.ledger_corrections:
            self.ledger_corrections.append(LEDGER_CORRECTION2_ID)
        self._save_state()

    def _save_state(self):
        try:
            parent = os.path.dirname(self.state_file)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = self.state_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"defaults_version": DEFAULTS_VERSION,
                           "paper_balance": self.paper_balance,
                           "live_balance": self.live_balance,
                           "rounds": self.rounds[-1000:],
                           "entered": sorted(self.entered)[-2000:],
                           "finished_rounds":
                               sorted(self.finished_rounds)[-2000:],
                           "notified": sorted(self.notified)[-2000:],
                           "pairs_on": dict(self.pairs_on),
                           "pairs_on_by_mode": {
                               m: dict(v) for m, v in
                               self._pairs_on_by_mode.items()},
                           "pair_stakes": {
                               k: {"1": v[1], "2": v[2]}
                               for k, v in self.pair_stakes.items()},
                           "pair_settings": self.pair_settings,
                           "settings": self.settings,
                           "daily_report_last_sent":
                               self.daily_report_last_sent,
                           "monthly_report_last_sent":
                               self.monthly_report_last_sent,
                           "trade_vault_sync_notified":
                               self.trade_vault_sync_notified,
                           "daily_pinned_message_id":
                               self.daily_pinned_message_id,
                           "pending_verify": self.pending_verify,
                           "active_rounds": {
                               f"{mode}:{k}":
                                   json.loads(json.dumps(v))
                               for mode in ("live", "paper")
                               for k, v in self._contexts[mode][
                                   "active"].items()
                               if v.get("state") in (
                                   "awaiting_entry",
                                   "awaiting_settle",
                                   "awaiting_verify")},
                           "pending_notifications":
                               self.pending_notifications,
                           "ledger_corrections":
                               self.ledger_corrections,
                           "ledger_corrections_done":
                               sorted(
                                   self._ledger_corrections_done)},
                          f)
            os.replace(tmp, self.state_file)
        except OSError as e:
            print("auto state save failed:", e)
            self.error_alerter.alert(f"state save: {e}")

    # Entry-decision log persistence (2026-12-18 night): the log
    # was memory-only, so every deploy/restart wiped it and a
    # "why no advance?" question minutes later had no exact
    # answer. It now lives beside the state file (same Railway
    # Volume, so /data/state.json.entry-decisions.json), in its
    # own small file so a log write can never corrupt main
    # state. Entries are already sanitized (no stake/balance/
    # PnL/user id/secrets). Keep 1000 stored; /healthz shows 100.
    DECISION_LOG_KEEP = 1000  # Sifat 2026-12-21: 100 -> 1000

    def _decision_log_file(self):
        return self.state_file + ".entry-decisions.json"

    def _load_decision_log(self):
        try:
            with open(self._decision_log_file()) as f:
                s = json.load(f)
            if not isinstance(s, dict):
                return
            decisions = [d for d in (s.get("entry_decisions") or [])
                         if isinstance(d, dict)
                         and d.get("pair") in PAIRS]
            self.entry_decisions = \
                decisions[-self.DECISION_LOG_KEEP:]
            by_pair = s.get("advance_by_pair") or {}
            if isinstance(by_pair, dict):
                self.advance_by_pair = {
                    k: v for k, v in by_pair.items()
                    if k in PAIRS and isinstance(v, dict)}
            last = s.get("last_advance")
            self.last_advance = last if isinstance(last, dict) \
                else None
        except (OSError, ValueError):
            pass  # missing/corrupt log -> start empty, never crash

    def _save_decision_log(self):
        try:
            parent = os.path.dirname(self._decision_log_file())
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = self._decision_log_file() + ".tmp"
            with open(tmp, "w") as f:
                json.dump({
                    "entry_decisions":
                        self.entry_decisions[
                            -self.DECISION_LOG_KEEP:],
                    "last_advance": self.last_advance,
                    "advance_by_pair": self.advance_by_pair}, f)
            os.replace(tmp, self._decision_log_file())
        except OSError as e:
            # Log persistence must never break trading.
            print("decision log save failed:", e)

    # ---------- control ----------
    def live_available(self):
        # No env gate (removed at Sifat's request): live is available
        # whenever not in demo mode; one explicit confirm still required.
        return not self.demo

    def _request_sync(self, pairs=None):
        """Next tick re-syncs these pairs from history, no signals.

        Pairs with an active round keep their machine (settlement
        bookkeeping must not reset mid-round).
        """
        for pair in (pairs if pairs is not None else PAIRS):
            if pair not in self.active:
                self._needs_sync.add(pair)

    def _resume_restored(self, mode):
        for rnd in self._contexts[mode]["active"].values():
            rnd.pop("restored", None)

    def start_paper(self):
        """Turn Demo ON only. Live state is untouched."""
        with self.lock:
            self._activate_ctx("paper")
            self._resume_restored("paper")
            self._request_sync()
            self.running_modes.add("paper")
            self._ensure_thread()
            return self.status()

    def start_live(self, confirm=False):
        """Turn Live ON only. Demo state is untouched."""
        with self.lock:
            if self.demo:
                raise RuntimeError("Live is not available in demo mode.")
            if not confirm:
                raise RuntimeError("Live needs explicit confirmation.")
            self._activate_ctx("live")
            self._resume_restored("live")
            self._request_sync()
            was_live = "live" in self.running_modes
            self.running_modes.add("live")
            self.live_errors = 0
            self._ensure_thread()
            if not was_live:
                self._notify_safe("🔴 Auto Trade LIVE started "
                            "(per-pair stakes). /autostop to stop.")
            return self.status()

    def stop_mode(self, mode, reason=""):
        """Turn one mode OFF only; the other keeps running."""
        with self.lock:
            if mode not in ("live", "paper"):
                raise ValueError(f"Unknown mode {mode}.")
            was = mode in self.running_modes
            self.running_modes.discard(mode)
            _lbl = "Live " if mode == "live" else "Demo "
            if self.last_error.startswith(_lbl):
                self.last_error = ""
            for rnd in self._contexts[mode]["active"].values():
                if rnd["state"] == "awaiting_entry":
                    rnd["state"] = "cancelled"
            self._save_state()
            if was:
                label = "LIVE" if mode == "live" else "Demo"
                self._notify_safe(
                    f"⏹ Auto Trade {label} stopped. {reason}".strip())
            return self.status()

    def stop(self, reason=""):
        """Stop both modes (kill switch)."""
        with self.lock:
            was = self.mode
            self.running_modes = set()
            if self.last_error.startswith(("Live ", "Demo ")):
                self.last_error = ""
            for rnd in self._all_active():
                if rnd["state"] == "awaiting_entry":
                    rnd["state"] = "cancelled"
            self._save_state()
            if was != "stopped":
                self._notify_safe(f"⏹ Auto Trade stopped ({was}). {reason}".strip())
            return self.status()

    def reset_paper(self, confirm=False):
        """Clear paper data only (Sifat 2026-12-24): paper rounds,
        paper balance back to start, open paper rounds dropped.
        Live rounds/active/settings are untouched. Needs confirm."""
        with self.lock:
            if not confirm:
                raise RuntimeError("Paper reset needs confirmation.")
            paper_ids = {r.get("id") for r in self.rounds
                         if r.get("mode") == "paper"}
            cleared_pairs = []
            self._activate_ctx("paper")
            for pair, rnd in list(self.active.items()):
                if rnd.get("mode") == "paper":
                    paper_ids.add(rnd.get("id"))
                    del self.active[pair]
                    cleared_pairs.append(pair)
            self.rounds = [r for r in self.rounds
                           if r.get("mode") != "paper"]
            self.paper_balance = PAPER_START_BALANCE
            def _paper_key(k):
                return any(k == pid or k.startswith(str(pid) + "-")
                           or k.endswith(":" + str(pid) + "-s1")
                           or k.endswith(":" + str(pid) + "-s2")
                           for pid in paper_ids if pid)
            self.entered = {k for k in self.entered
                            if not _paper_key(k)}
            self.finished_rounds = {
                k for k in self.finished_rounds
                if k not in paper_ids}
            self.notified = {k for k in self.notified
                             if not _paper_key(k)}
            for pair in cleared_pairs:
                self.machines[pair] = PairMachine(pair)
                self._needs_sync.add(pair)
            self._save_state()
            return self.status()

    def set_paper_balance(self, amount):
        """Edit paper balance only (Sifat 2026-12-24)."""
        with self.lock:
            try:
                amount = float(amount)
            except (TypeError, ValueError):
                raise ValueError("Paper balance must be a number.")
            if not (0 < amount <= 100000):
                raise ValueError(
                    "Paper balance must be above $0.")
            self.paper_balance = round(amount, 2)
            self._save_state()
            return self.status()

    def set_live_balance(self, amount):
        """Edit displayed live balance only; no Binance/trading effect."""
        with self.lock:
            try:
                amount = float(amount)
            except (TypeError, ValueError):
                raise ValueError("Live balance must be a number.")
            if not (0 < amount <= 100000):
                raise ValueError("Live balance must be above $0.")
            self.live_balance = round(amount, 2)
            self._save_state()
            return self.status()

    def set_pairs(self, pairs_on, mode=None):
        """Toggle pairs for ONE mode only (Sifat 2026-12-29).
        Custom settings/stakes stay shared. Legacy callers with
        no mode update both (old tests/tools only); the app
        always sends its selected Live/Demo mode."""
        with self.lock:
            modes = [mode] if mode in ("live", "paper") \
                else ["live", "paper"]
            for m in modes:
                target = self._pairs_on_by_mode[m]
                for k, v in (pairs_on or {}).items():
                    if k in target:
                        if bool(v) and not target[k]:
                            ctx = self._contexts[m]
                            if k not in ctx["active"]:
                                ctx["needs_sync"].add(k)
                        target[k] = bool(v)
            self._save_state()
            return self.status()

    def set_stakes(self, pair, step1, step2):
        """Edit one pair's stakes. Raises ValueError on bad input."""
        with self.lock:
            if pair not in self.pair_stakes:
                raise ValueError(f"Unknown pair {pair}.")
            s1, s2 = validate_stakes(step1, step2)
            self.pair_stakes[pair] = {1: s1, 2: s2}
            self._save_state()
            return self.status()

    def pair_settings_for(self, pair):
        """Effective per-pair settings (defaults + overrides)."""
        return effective_pair_settings(
            self.pair_settings.get(pair) or {})

    def advance_enabled_for(self, pair):
        override = (self.pair_settings.get(pair) or {}).get(
            "advance_enabled")
        if override is not None:
            return bool(override)
        return bool(self.settings.get(
            ADVANCE_SETTING_KEYS[PAIRS[pair]["tf_sec"]]))

    def weak_filter_block(self, pair, machine, run_colour,
                          include_current=False):
        return weak_filter_blocks(
            pair, machine, run_colour,
            settings=self.pair_settings_for(pair),
            include_current=include_current)

    def set_pair_settings(self, pair, values=None, reset=False):
        """Save one pair's Advance setting. Raises ValueError."""
        with self.lock:
            if pair not in self.pair_settings:
                raise ValueError(f"Unknown pair {pair}.")
            if reset:
                self.pair_settings[pair] = {}
            else:
                merged = self.pair_settings_for(pair)
                for k, v in (values or {}).items():
                    if k in PAIR_SETTING_DEFAULTS:
                        merged[k] = v
                self.pair_settings[pair] = \
                    validate_pair_settings(merged)
            self._save_state()
            return self.status()

    def stake_for(self, pair, step):
        stake = self.pair_stakes[pair][step]
        return min(stake, STEP_STAKE_CAPS[step])

    def _entry_stake(self, pair, rnd):
        """Intended stake, reduced after liquidity failures."""
        # Miss step-2 try is always $1 (Sifat Dec30), whatever
        # the pair's normal step-2 stake is.
        base = (1.0 if rnd.get("miss_step2")
                and rnd["step"] == 2
                else self.stake_for(pair, rnd["step"]))
        guard = f"{rnd['id']}-s{rnd['step']}"
        scale = self._liquidity_stake_scale.get(guard, 1.0)
        if scale >= 1.0:
            return base
        # Floor $1 (Binance minimum); never above the intended
        # stake, so a $1 step retries at $1, $2 -> $1, $4 -> $2.
        return min(base, max(RETRY_MIN_STAKE,
                             round(base * scale, 2)))

    def _halve_liquidity_stake(self, guard):
        scale = self._liquidity_stake_scale.get(guard, 1.0)
        self._liquidity_stake_scale[guard] = max(0.125, scale / 2)
        self._entry_liquidity_retry[guard] = True

    def _merge_settings(self, new):
        for k, v in (new or {}).items():
            if k == "sound_style":
                if v in ("soft", "arcade", "minimal"):
                    self.settings[k] = v
            elif k == "view_mode":
                if v in ("live", "demo"):
                    self.settings[k] = v
            elif k == "ring_color":
                if v in ("auto", "gold", "green", "blue",
                         "purple", "pink", "red", "orange",
                         "cyan", "teal", "lime", "white") or (
                    isinstance(v, str)
                    and re.fullmatch(r"#[0-9a-fA-F]{6}", v)):
                    self.settings[k] = v
            elif k in self.settings:
                self.settings[k] = bool(v)

    def set_settings(self, new):
        with self.lock:
            self._merge_settings(new)
            self._save_state()
            return self.status()

    def mark_daily_report_sent(self, date_str):
        with self.lock:
            self.daily_report_last_sent = date_str
            self._save_state()

    def mark_monthly_report_sent(self, month_str):
        with self.lock:
            self.monthly_report_last_sent = month_str
            self._save_state()

    def mark_trade_vault_sync_notified(self, date_str):
        with self.lock:
            self.trade_vault_sync_notified = date_str
            self._save_state()

    def set_daily_pinned_message_id(self, message_id):
        with self.lock:
            self.daily_pinned_message_id = (
                int(message_id) if message_id else None)
            self._save_state()

    def _notify_safe(self, text, mode=None):
        """Trade notification; never breaks trading, paper is opt-in.

        Returns True only when delivered (or intentionally
        suppressed for paper). A notify callable returning False
        or raising counts as failure (2026-12-22: a lost result
        message was marked notified before send and never retried).
        """
        if mode == "paper" and not self.settings.get(
                "paper_notifications"):
            return True
        if mode == "live" and not self.settings.get(
                "live_notifications", True):
            return True
        try:
            return self.notify(text) is not False
        except Exception as e:
            print("notify failed:", type(e).__name__, e)
            self._log_error_healthz(f"notify failed: {e}")
            return False

    def _notify_keyed(self, key, text, mode=None):
        """Entry/result notification with retry + dedupe.

        Marked notified ONLY after a confirmed send; failures go
        to a persisted queue retried from tick. A key already
        notified or already queued is never sent again, so
        retries cannot duplicate a Telegram message.
        """
        if key in self.notified or key in self.pending_notifications:
            return False
        if self._notify_safe(text, mode=mode):
            self.notified.add(key)
            self._save_state()
            return True
        self.pending_notifications[key] = {
            "text": text, "mode": mode, "attempts": 1,
            "queued_ms": int(time.time() * 1000)}
        self._log_error_healthz(f"notify queued for retry: {key}")
        self._save_state()
        return False

    def _retry_pending_notifications(self, now_ms):
        if not self.pending_notifications:
            return
        if now_ms / 1000.0 < self._notify_retry_at:
            return
        self._notify_retry_at = now_ms / 1000.0 + 30
        for key in list(self.pending_notifications):
            rec = self.pending_notifications[key]
            if key in self.notified:
                self.pending_notifications.pop(key, None)
                continue
            if self._notify_safe(rec["text"], mode=rec.get("mode")):
                self.notified.add(key)
                self.pending_notifications.pop(key, None)
            else:
                rec["attempts"] = int(rec.get("attempts", 1)) + 1
                if rec["attempts"] > 20:
                    self.pending_notifications.pop(key, None)
                    self._log_error_healthz(
                        f"notify dropped after retries: {key}")
        self._save_state()

    def bot_day_result(self, day, mode):
        """Bot-ledger result for one Dhaka date + mode (daily report)."""
        return self.bot_period_result(day, day, mode)

    def bot_period_result(self, first_day, last_day, mode):
        """Bot-ledger result for a Dhaka date range + mode.

        Used by the monthly report (full previous calendar month);
        bot ledger only, never summed with Prediction PnL.
        """
        rows = []
        for r in self.rounds:
            if r["mode"] != mode or not r.get("finished_ms"):
                continue
            d = datetime.fromtimestamp(
                r["finished_ms"] / 1000, DHAKA).date()
            if first_day <= d <= last_day:
                rows.append(r)
        staked = sum(f.get("stake", 0) for r in rows
                     for f in r.get("fills", []))
        return {"mode": mode, "rounds": len(rows),
                "pnl": round(sum(r["pnl"] for r in rows), 2),
                "wins": sum(1 for r in rows if r["pnl"] > 0),
                "losses": sum(1 for r in rows if r["pnl"] < 0),
                "staked": round(staked, 2)}

    def _ensure_thread(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_thread.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _tick_wait_sec(self, now=None):
        """Seconds until the next tick, aligned to candle starts.

        Sifat 2026-12-19: first entry check within ~3s of candle
        start (case BTC15 12:30 first decision at 12:30:09: 5s
        unaligned tick + sequential pairs). All timeframes divide
        5 min, so boundaries are every 300s: tick at boundary
        +0.3s, then +1.3s/+2.3s while the just-closed candle may
        still be missing from the feed, else the normal 5s tick.
        Entry quote checks retry every 2s per awaiting round in
        _try_entry (Sifat 2026-12-21); while any round awaits
        entry the tick itself is capped at 2s so the retry is
        real, otherwise the normal cadence below applies.
        Ticks faster in
        the last ~20s so step-2 advance (1.75x-1.80x band) can
        try repeatedly from ~15s before candle end.
        """
        now = time.time() if now is None else now
        into = now % 300
        if into < 2.6:
            return 1.0
        awaiting = any(
            r.get("state") == "awaiting_entry"
            for r in self._all_active()) \
            if hasattr(self, "_contexts") else False
        to_boundary = 300 - into
        # Sifat 2026-12-20 21:03: step-2 advance tries from
        # ~20s before candle end and retries on failure instead
        # of one last-second try. Tick every ~3s inside the
        # last 25s, landing a tick near boundary-20.3s.
        if 20.3 < to_boundary <= 25.3:
            return to_boundary - 20.3
        if 2.3 < to_boundary <= 20.3:
            return 3.0
        if to_boundary <= 5:
            return to_boundary + 0.3
        # 2s entry retry (Sifat 2026-12-21): only while a round
        # is actually awaiting entry; idle stays 5s.
        return 2.0 if awaiting else 5.0

    def _loop(self):
        while not self._stop_thread.wait(self._tick_wait_sec()):
            try:
                self.tick(int(time.time() * 1000))
            except Exception as e:  # engine must not die silently
                print("auto tick error:", type(e).__name__, e)
                self._set_error(
                    f"tick loop: {type(e).__name__}: {e}")

    def _client(self):
        if getattr(self, "_client_cache", None) is None:
            self._client_cache = self.live_client_factory()
        return self._client_cache

    def _set_error(self, msg):
        # Dedupe: identical repeated errors keep the first one, so
        # status/toast do not spam the same failure every tick.
        # Errors are recorded for /healthz only (Muse checks);
        # they are never sent to Sifat's Telegram.
        clean = sanitize_error_text(msg)
        if clean != self.last_error:
            self.last_error = clean
        self.error_alerter.alert(clean)

    def _entry_error(self, msg, exc, mode=None):
        # Liquidity (-9000) is a market condition, not a fault:
        # healthz/decision log only, never an app toast (Demo
        # toast Dec26 confused Sifat: Live was not even on).
        # Other entry errors toast with clear Demo/Live label.
        if is_liquidity_error(exc) or (
                mode and mode not in self.running_modes):
            # OFF mode: healthz only, never a toast (Dec31:
            # Live-off balance error kept toasting).
            self._log_error_healthz(msg)
        elif mode:
            label = "Demo" if mode != "live" else "Live"
            self._set_error(f"{label} {msg}")
        else:
            self._set_error(msg)

    def _log_error_healthz(self, msg):
        # Log-only variant: recorded in /healthz last_errors for
        # Muse's checks, but last_error (which the app toasts) is
        # NOT set. For normal advance skips / market-matching
        # misses (NVDA15 2026-12-18 22:30 toast): a skipped
        # advance is a decision, not a user-facing error.
        self.error_alerter.alert(sanitize_error_text(msg))

    def _clear_feed_error(self, pair):
        if self.last_error.startswith((f"feed {pair}:",
                                       f"feed current {pair}:")):
            self.last_error = ""

    def _candles_for(self, pair, cfg, now_ms):
        """Spot/Yahoo candles, overridden by Binance Past Markets.

        Authoritative settled outcomes (where the API exposes them)
        replace spot colour for the same window and fill gaps;
        otherwise spot/Yahoo is the labelled fallback.
        """
        # A filled round stuck awaiting settlement (e.g. its mode
        # was OFF while the other mode ran, 2026-12-30 ETH5M4
        # Live step 2) can outlive the normal 12-candle window;
        # fetch back far enough to include its settlement candle
        # so bookkeeping can still close it. Cap keeps one fetch
        # bounded (Binance klines limit is 1000).
        tf_ms = cfg["tf_sec"] * 1000
        oldest_active = min(
            (r["candle_start_ms"] for r in self._all_active()
             if r.get("pair") == pair
             and r.get("state") in ("awaiting_settle",
                                    "awaiting_verify")),
            default=None)
        limit_buckets = 12
        if oldest_active is not None:
            needed = int((now_ms - oldest_active) // tf_ms) + 2
            limit_buckets = max(12, min(needed, 500))
        if limit_buckets > 12:
            candles = self.feed.closed_candles(
                cfg["symbol"], cfg["tf_sec"],
                limit_buckets=limit_buckets)
        else:
            candles = self.feed.closed_candles(
                cfg["symbol"], cfg["tf_sec"])
        for c in candles:
            c.setdefault("source", "spot-fallback")
        self.feed_source[pair] = "spot-fallback"
        if not self.live_client_factory:
            return candles
        try:
            key = (cfg["asset"], cfg["tf_sec"])
            cache = getattr(self, "_past_tick_cache", None)
            if cache is not None and key in cache:
                past = cache[key]
            else:
                past = self._client().past_candles(cfg, now_ms)
                if cache is not None:
                    cache[key] = past
        except Exception as e:
            self._set_error(f"past markets {pair}: {e}")
            return candles
        if not past:
            return candles
        by_start = {c["start_ms"]: dict(c) for c in candles}
        for p in past:
            if p["start_ms"] in by_start:
                by_start[p["start_ms"]]["colour"] = p["colour"]
                by_start[p["start_ms"]]["source"] = "binance-past"
            else:
                by_start[p["start_ms"]] = dict(p)
        self.feed_source[pair] = "binance-past"
        # Keep the widened window when an old active round needs
        # its settlement candle; normal ticks keep the last 16.
        keep = max(16, limit_buckets)
        return [by_start[k] for k in sorted(by_start)][-keep:]

    # ---------- core tick ----------
    def tick(self, now_ms, candles_by_pair=None, current_by_pair=None):
        """One engine pass. Candle inputs injectable for tests/demo."""
        _t0 = time.perf_counter()
        try:
            return self._tick_inner(now_ms, candles_by_pair,
                                    current_by_pair)
        finally:
            dur = (time.perf_counter() - _t0) * 1000.0
            self.tick_duration_ms = round(dur, 1)
            self.tick_max_ms = round(
                max(dur, (self.tick_max_ms or 0) * 0.98), 1)

    def _prefetch_feeds(self):
        """Parallel-warm feed cache for ON pairs (independent
        symbol/tf fetches). Errors ignored: main path reports.

        Also warms current candles for pairs that can use them
        this tick (open filled round or advance candidate), so
        the sequential pair loop hits cache instead of fetching
        one by one (speed item, Sifat 2026-12-22)."""
        if self.demo:
            return
        keys = {(cfg["symbol"], cfg["tf_sec"])
                for pair, cfg in PAIRS.items()
                if any(self.pair_on(pair, m)
                       for m in ("live", "paper"))}
        current_keys = set()
        for pair, cfg in PAIRS.items():
            for mode in self.running_modes:
                if not self.pair_on(pair, mode):
                    continue
                ctx = self._contexts[mode]
                rnd = ctx["active"].get(pair)
                m = ctx["machines"][pair]
                if (rnd and rnd["state"] == "awaiting_settle") or (
                        not rnd and not m.in_round
                        and m.cooldown_colour is None
                        and m.run_count == cfg["n"] - 1):
                    current_keys.add((cfg["symbol"], cfg["tf_sec"]))
                    break
        jobs = ([("closed", k) for k in keys]
                + [("current", k) for k in current_keys])
        if len(jobs) < 2:
            return
        from concurrent.futures import ThreadPoolExecutor
        def warm(job):
            kind, key = job
            try:
                if kind == "closed":
                    self.feed.closed_candles(key[0], key[1])
                else:
                    self.feed.current_candle(key[0], key[1])
            except Exception:
                pass
        with ThreadPoolExecutor(max_workers=min(6, len(jobs))) as ex:
            list(ex.map(warm, jobs))

    def _tick_inner(self, now_ms, candles_by_pair=None,
                    current_by_pair=None):
        with self.lock:
            self.last_tick_at = now_ms / 1000.0
            if self.pending_verify:
                self._activate_ctx("live")
                self._process_pending_verify(now_ms)
            self._retry_pending_notifications(now_ms)
            if candles_by_pair is None:
                self._prefetch_feeds()
            self._past_tick_cache = {}
            # Fetch candles/current ONCE, then run each ON mode
            # in its own context on identical inputs. Live first
            # (real money), Demo second. A mode that is OFF is
            # never processed for signals/entries.
            fetched_candles = {}
            fetched_current = {}
            active_pairs = {r["pair"] for r in self._all_active()}
            for pair, cfg in PAIRS.items():
                if candles_by_pair is not None:
                    fetched_candles[pair] = \
                        candles_by_pair.get(pair, [])
                elif self.demo:
                    fetched_candles[pair] = []
                elif not any(self.pair_on(pair, m) for m in
                             ("live", "paper")) \
                        and pair not in active_pairs:
                    fetched_candles[pair] = []
                else:
                    try:
                        fetched_candles[pair] = \
                            self._candles_for(pair, cfg, now_ms)
                        self._clear_feed_error(pair)
                    except Exception as e:
                        self._set_error(f"feed {pair}: {e}")
                        fetched_candles[pair] = []
                candles = fetched_candles[pair]
                stale = self._feed_is_stale(pair, candles, now_ms) \
                    if candles else False
                if stale and not self.feed_stale.get(pair):
                    self._log_error_healthz(
                        f"stale feed {pair}: new entries blocked")
                self.feed_stale[pair] = stale
                if current_by_pair is not None:
                    fetched_current[pair] = \
                        current_by_pair.get(pair)
                elif self.demo or candles_by_pair is not None:
                    fetched_current[pair] = None
                else:
                    fetched_current[pair] = \
                        self._fetch_current(pair, cfg)
                if fetched_current[pair]:
                    self._current_candles[pair] = \
                        dict(fetched_current[pair])
            # Process every running mode PLUS any OFF mode that
            # still holds an active round, so its settlement
            # bookkeeping closes even while the other mode runs
            # (2026-12-30: Live ETH5M4 step 2 stuck at 0s while
            # only Demo ran). An OFF ctx cannot signal/enter:
            # _on_candle, _try_entry and both advance paths all
            # gate on _ctx_running(), and a step-1 loss in an OFF
            # mode finishes STOPPED instead of taking step 2.
            modes = [m for m in ("live", "paper")
                     if m in self.running_modes
                     or self._contexts[m]["active"]]
            if not modes:
                modes = ["paper"]  # sync/health only, no signals
            for mode in modes:
                self._activate_ctx(mode)
                self._process_pairs(now_ms, fetched_candles,
                                    fetched_current)

    def _process_pairs(self, now_ms, candles_by_pair,
                       current_by_pair):
        for pair, cfg in self._pair_order(now_ms):
            if not self.pair_on(pair) \
                    and pair not in self.active:
                continue
            candles = candles_by_pair.get(pair, [])
            if not pair_market_open(pair, now_ms) \
                    and pair not in self.active:
                if candles:
                    self._sync_pair(pair, candles)
                    self._needs_sync.discard(pair)
                    fed = self._fed_candles.setdefault(pair, {})
                    for candle in candles:
                        fed[candle["start_ms"]] = candle["colour"]
                continue
            if pair in self._needs_sync and candles \
                    and pair not in self.active:
                self._sync_pair(pair, candles)
                self._needs_sync.discard(pair)
            elif candles and self._past_correction(pair, candles):
                self._resync_after_correction(
                    pair, candles, now_ms)
            else:
                for candle in candles:
                    self._on_candle(pair, candle, now_ms)
            if candles:
                fed = self._fed_candles.setdefault(pair, {})
                for candle in candles:
                    fed[candle["start_ms"]] = candle["colour"]
                for start in sorted(fed)[:-24]:
                    fed.pop(start, None)
            current = current_by_pair.get(pair)
            self._try_advance(pair, now_ms, current)
            self._try_step2_advance(pair, now_ms, current)
            self._try_entry(pair, now_ms)

    def _feed_is_stale(self, pair, candles, now_ms):
        """True when the latest closed candle is missing too long.

        Stale-feed guard (2026-12-22): if the feed has not
        delivered the just-closed candle well past its boundary
        (30s grace crypto, 180s NVDA/Yahoo), block NEW signals
        and entries for that pair. Settlement of an active round
        still proceeds when its candle arrives.
        """
        if not candles:
            return True
        cfg = PAIRS[pair]
        tf_ms = cfg["tf_sec"] * 1000
        bucket = now_ms - now_ms % tf_ms
        latest = max(c["start_ms"] for c in candles)
        if latest >= bucket - tf_ms:
            return False
        grace = 180_000 if PAIRS[pair]["asset"] == "NVDA" else 30_000
        return now_ms > bucket + grace

    def _pair_order(self, now_ms):
        """ON pairs first by entry urgency (Sifat 2026-12-19).

        A pair awaiting entry, holding a step-1 round (step-2
        advance candidate), with advance certainty cached, or
        one candle short of a signal (run_count == n-1) is
        checked/quoted before idle pairs, so the first entry
        check after a candle boundary is not queued behind
        sequential work for pairs with nothing to do.
        """
        def rank(item):
            pair, cfg = item
            rnd = self.active.get(pair)
            if rnd and rnd["state"] == "awaiting_entry":
                return 0
            if rnd and rnd["state"] == "awaiting_settle":
                return 1
            if pair in self._advance_certainty or \
                    pair in self._step2_advance_certainty:
                return 2
            m = self.machines.get(pair)
            if m and not m.in_round and m.run_count == cfg["n"] - 1:
                return 3
            return 4
        return sorted(PAIRS.items(), key=rank)

    def _sync_pair(self, pair, candles):
        """Sync tracker to latest closed candle WITHOUT firing.

        Replays history through a fresh machine so run/cooldown state
        is truthful (e.g. 6 greens synced -> next green signals; a
        run already >= N synced -> cooldown, no late entry). Signals
        inside history are treated as already consumed.
        """
        m = PairMachine(pair)
        for candle in sorted(candles, key=lambda c: c["start_ms"]):
            for ev in m.on_closed_candle(candle["start_ms"],
                                         candle["colour"]):
                if ev["type"] == "signal":
                    blocked, _, _ = self.weak_filter_block(
                        pair, m, ev["run_colour"])
                    if blocked:
                        m.signal_skipped()
                    else:
                        m.round_finished(ev["run_colour"])
        m.in_round = False
        self.machines[pair] = m

    def _past_correction(self, pair, candles):
        """True if a Past Markets colour differs from what was fed.

        Only when no round is active (an active round continues as
        placed; its settlement candle still uses the corrected
        colour if it arrives before settlement).
        """
        if pair in self.active or not self._ctx_running() \
                or not self.pair_on(pair):
            return False
        fed = self._fed_candles.get(pair) or {}
        return any(c.get("source") == "binance-past"
                   and c["start_ms"] in fed
                   and fed[c["start_ms"]] != c["colour"]
                   for c in candles)

    def _resync_after_correction(self, pair, candles, now_ms):
        """Rebuild run/cooldown from corrected candle history.

        Signals inside history are consumed (no duplicates); a
        signal completed by the corrected LATEST candle creates
        the round only if its entry window is still open and the
        duplicate guards pass.
        """
        cfg = PAIRS[pair]
        ordered = sorted(candles, key=lambda c: c["start_ms"])
        m = PairMachine(pair)
        latest_signal = None
        for i, candle in enumerate(ordered):
            for ev in m.on_closed_candle(candle["start_ms"],
                                         candle["colour"]):
                if ev["type"] == "signal":
                    if i == len(ordered) - 1:
                        latest_signal = (candle, ev)
                    else:
                        blocked, _, _ = self.weak_filter_block(
                            pair, m, ev["run_colour"])
                        if blocked:
                            m.signal_skipped()
                        else:
                            m.round_finished(ev["run_colour"])
        self.machines[pair] = m
        if not latest_signal:
            m.in_round = False
            return
        candle, ev = latest_signal
        blocked, aligned, need = self.weak_filter_block(
            pair, m, ev["run_colour"])
        if blocked:
            m.signal_skipped()
            self._log_decision(
                pair, "normal", "weak_signal_skipped", step=1,
                direction=ev["direction"],
                reason=(f"weak signal filter: {aligned}/6 aligned, "
                        f"need {need}"))
            return
        entry_start = candle["start_ms"] + cfg["tf_sec"] * 1000
        rnd_id = f"{self._ctx_mode}-{pair}-{entry_start}"
        if entry_start + cfg["retry_sec"] * 1000 < now_ms \
                or f"{rnd_id}-s1" in self.entered \
                or rnd_id in self.finished_rounds:
            m.round_finished(ev["run_colour"])
            m.in_round = False
            return
        self.active[pair] = {
            "id": rnd_id, "pair": pair,
            "direction": ev["direction"],
            "run_colour": ev["run_colour"], "step": 1,
            "state": "awaiting_entry",
            "candle_start_ms": entry_start,
            "mode": self._ctx_mode, "pnl": 0.0, "fills": [],
            "started_ms": now_ms,
        }
        self._save_state()

    def _past_health(self):
        """Past Markets cache counts for /healthz (no ids/secrets)."""
        client = getattr(self, "_client_cache", None)
        state = getattr(client, "_past_markets_state", None) \
            if client else None
        if not state:
            return {"tracked": 0, "settled": 0}
        return {"tracked": len(state.get("tracked", {})),
                "settled": len(state.get("settled", {})),
                "last_reason": getattr(client, "last_past_reason",
                                       None),
                "detail_keys": getattr(client, "last_detail_keys",
                                       None)}

    def _fetch_current(self, pair, cfg):
        """Current candle only when a running mode can use it."""
        if not self.running_modes or not any(
                self.pair_on(pair, m) for m in self.running_modes):
            return None
        needed = False
        for mode in self.running_modes:
            if not self.pair_on(pair, mode):
                continue
            ctx = self._contexts[mode]
            rnd = ctx["active"].get(pair)
            if rnd and rnd["state"] == "awaiting_settle":
                needed = True
                break
            if not self.advance_enabled_for(pair):
                continue
            if not pair_market_open(pair, int(time.time() * 1000)):
                continue
            m = ctx["machines"][pair]
            if pair not in ctx["active"] and not m.in_round \
                    and m.cooldown_colour is None \
                    and m.run_count == cfg["n"] - 1:
                needed = True
                break
        if not needed:
            return None
        try:
            return self.feed.current_candle(
                cfg["symbol"], cfg["tf_sec"])
        except Exception as e:
            self._set_error(f"feed current {pair}: {e}")
            return None

    def _rule_text(self, pair, advance, step=1):
        cfg = PAIRS[pair]
        ps = self.pair_settings_for(pair)
        lo, hi = ps["band_min"], ps["band_max"]
        if advance:
            return (f"advance payout >= "
                    f"{advance_min_payout(step, pair, ps):.2f}x, "
                    f"band max {hi:.2f}x")
        return (f"band {lo:.2f}x-{hi:.2f}x, "
                f"search whole candle "
                f"({cfg['retry_sec'] // 60} min)")

    def _log_decision(self, pair, kind, decision, step=1,
                      direction=None, reason="", certainty=None,
                      next_payout=None, payout=None,
                      fill_result=None, throttle=False):
        """One entry decision for Muse's /healthz log.

        Records advance vs normal, why advance was not taken, and
        what the bot saw (run, certainty payout/liquidity/price +
        source, next-candle payout, rule applied, fill result).
        Sanitized: no stake/balance/PnL/user id/secrets. Skip
        decisions can be throttled so per-tick retries do not
        flush the bounded list.
        """
        now = time.time()
        if throttle:
            key = (self._ctx_mode, pair, kind, decision)
            if now - self._decision_throttle.get(key, 0) < 55:
                return None
            self._decision_throttle[key] = now
        m = self.machines.get(pair)
        entry = {
            "pair": pair, "mode": self._ctx_mode,
            "at": datetime.fromtimestamp(now, DHAKA).isoformat(),
            "kind": kind, "step": step, "direction": direction,
            "decision": decision, "reason": str(reason)[:320],
            "run_count": m.run_count if m else None,
            "run_colour": m.run_colour if m else None,
            "certainty_payout": (
                round(certainty["payout"], 4)
                if certainty and certainty.get("payout") else None),
            "certainty_price": (
                round(certainty["price"], 4)
                if certainty and certainty.get("price") else None),
            "certainty_source": (certainty or {}).get("source"),
            "next_payout": (round(next_payout, 4)
                            if next_payout else None),
            "payout": round(payout, 4) if payout else None,
            "rule": self._rule_text(pair, kind == "advance", step),
            "fill_result": fill_result,
        }
        self.entry_decisions.append(entry)
        self.entry_decisions = \
            self.entry_decisions[-self.DECISION_LOG_KEEP:]
        self._save_decision_log()
        return entry

    def _log_advance(self, pair, decision, same_dir=None,
                     certainty=None, reason="", next_payout=None,
                     step=1):
        """Record an advance decision for /healthz (Muse checks).

        Only called once advance_ready passed (a real candidate),
        so this never spams per tick. No stakes/secrets/PnL.
        same_dir is the certainty direction (run colour for step 1,
        opposite-of-trade for step 2); the trade direction logged
        in entry_decisions is its opposite in both cases.
        """
        entry = {
            "pair": pair, "mode": self._ctx_mode, "step": step,
            "at": datetime.fromtimestamp(
                time.time(), DHAKA).isoformat(),
            "same_direction": same_dir,
            "certainty_payout": (
                round(certainty["payout"], 4)
                if certainty and certainty.get("payout") else None),
            "certainty_price": (
                round(certainty["price"], 4)
                if certainty and certainty.get("price") else None),
            "source": (certainty or {}).get("source"),
            "decision": decision,
            "reason": str(reason)[:320],
            # Exact next-candle payout when an advance entry was
            # skipped on payout (Sifat 2026-12-18: the generic
            # reason hid why BTC5M7 advance did not fire).
            "next_payout": (round(next_payout, 4)
                            if next_payout else None),
        }
        self.last_advance = entry
        self.advance_by_pair[pair] = entry
        fill_result = {"fired": "filled",
                       "pending_verify": "pending_verify",
                       "entry_skipped": "unfilled",
                       "entry_error": "unfilled"}.get(decision)
        self._log_decision(
            pair, "advance", decision, step=step,
            direction=("DOWN" if same_dir == "UP" else
                       "UP" if same_dir == "DOWN" else None),
            reason=reason, certainty=certainty,
            next_payout=next_payout, fill_result=fill_result,
            throttle=decision not in ("fired", "pending_verify"))
        # Persist even when the decision entry above was
        # throttled, so last_advance survives a deploy too.
        self._save_decision_log()
        return entry

    def _try_advance(self, pair, now_ms, current):
        """Advance step-1 entry for the NEXT candle (see module doc).

        Commits a round ONLY if the advance order fills; a payout
        below 1.92x skips advance entirely and the normal
        trigger at candle open still tries. No duplicate possible:
        a committed advance sets machine.in_round + active round, so
        the signal candle's close cannot fire the normal trigger.
        """
        cfg = PAIRS[pair]
        if not self._ctx_running() or not self.pair_on(pair):
            return
        if self.feed_stale.get(pair):
            return  # stale feed: no advance entry
        if not pair_market_open(pair, now_ms):
            return  # NVDA outside US hours: no advance
        if not self.advance_enabled_for(pair):
            return
        if pair in self.active:
            return
        direction = advance_ready(pair, self.machines[pair],
                                  current, now_ms)
        if not direction:
            return
        same_dir = "UP" if direction == "DOWN" else "DOWN"
        blocked, aligned, need = self.weak_filter_block(
            pair, self.machines[pair],
            self.machines[pair].run_colour, include_current=True)
        if blocked:
            guard = f"weak-{self._ctx_mode}-{pair}-{current['start_ms']}"
            if guard not in self._decision_skip_logged:
                self._decision_skip_logged.add(guard)
                self._log_advance(
                    pair, "weak_signal_skipped", same_dir,
                    reason=(f"weak signal filter: {aligned}/6 "
                            f"aligned, need {need}"))
            return  # normal signal at close is gated the same way
        # Payout rule: current candle's SAME-direction payout must
        # be 1.00x-1.04x. Needs a real quote/price (live and paper
        # alike when a client is configured).
        if not self.live_client_factory:
            self._log_advance(pair, "skipped", same_dir,
                              reason="no live client")
            return
        # Certainty check must NOT need a full-stake quote: at
        # near-certain pricing the $1 quote failed Binance -9000 liquidity
        # (ETH 2026-12-18 00:29). certainty_payout retries $0.10 /
        # $0.01 quotes, then reads the market outcome price.
        client = self._client()
        end_ms = current["start_ms"] + cfg["tf_sec"] * 1000
        cached = self._advance_certainty.get(pair)
        if cached and cached[0] == end_ms and cached[1]:
            # Certainty already proven for this candle; a previous
            # tick skipped only because the next-candle market was
            # not listed/matched yet. Retry entry (fresh market
            # search in _live_entry) every tick until candle start,
            # then normal entry takes over.
            certainty = cached[1]
            return self._advance_entry(pair, cfg, current, now_ms,
                                       direction, same_dir, certainty)
        try:
            if hasattr(client, "certainty_payout"):
                certainty = client.certainty_payout(
                    pair, same_dir, self.stake_for(pair, 1), end_ms)
            else:
                q = client.quote_for(
                    pair, same_dir, self.stake_for(pair, 1), end_ms,
                    allow_low_payout=True)
                certainty = ({"payout": q["payout"], "price": None,
                              "source": "quote"} if q else None)
        except Exception as e:
            self._entry_error(f"advance quote {pair}: {e}", e)
            self._log_advance(pair, "quote_failed", same_dir,
                              reason=str(e))
            return
        if not certainty:
            # Current-candle market not found / no price: error
            # (deduped, /healthz only); normal entry still tries.
            reason = (getattr(client, "last_market_reason", "")
                      or "market not found or ambiguous")
            self.last_market_debug = getattr(
                client, "last_market_debug", None)
            # Advance skip = normal decision: entry_decisions +
            # /healthz only, never an app toast / Telegram error.
            self._log_error_healthz(
                f"advance market matching {pair} {same_dir}: "
                + reason)
            self._log_advance(pair, "market_not_found", same_dir,
                              reason=reason)
            return
        same_payout = certainty["payout"]
        if advance_signal(pair, self.machines[pair], current,
                          now_ms, same_payout,
                          settings=self.pair_settings_for(pair)
                          ) != direction:
            self._log_advance(
                pair, "payout_outside_1_00_1_04", same_dir,
                certainty=certainty,
                reason=f"same-direction payout {same_payout:.4f}x")
            return  # >1.04x: not certain enough, no advance
        self._advance_certainty[pair] = (end_ms, certainty)
        return self._advance_entry(pair, cfg, current, now_ms,
                                   direction, same_dir, certainty)

    def _advance_entry(self, pair, cfg, current, now_ms, direction,
                       same_dir, certainty):
        """Place advance step 1 for next candle; on market-not-found
        the round is NOT committed and _try_advance retries on the
        next tick (~5s) until the candle starts."""
        same_payout = certainty["payout"]
        entry_start = current["start_ms"] + cfg["tf_sec"] * 1000
        rnd = {"id": f"{self._ctx_mode}-{pair}-{entry_start}", "pair": pair,
               "direction": direction,
               "run_colour": self.machines[pair].run_colour,
               "step": 1, "state": "awaiting_entry",
               "candle_start_ms": entry_start, "mode": self._ctx_mode,
               "pnl": 0.0, "fills": [], "started_ms": now_ms,
               "advance": True, "advance_flip": False,
               "advance_same_payout": same_payout}
        stake = self._entry_stake(pair, rnd)
        guard = f"{rnd['id']}-s1"
        if guard in self.entered or rnd["id"] in self.finished_rounds:
            self._log_advance(pair, "skipped", same_dir,
                              certainty=certainty,
                              reason="duplicate guard")
            return
        try:
            # elapsed=0; advance rule (>=1.92x step 1, band max) applies
            # inside _live_entry/_paper_entry via rnd["advance"].
            if rnd["mode"] == "live":
                fill = self._live_entry(pair, rnd, stake, 0,
                                        now_ms=now_ms, advance=True)
            else:
                fill = self._paper_entry(pair, rnd, stake, 0,
                                         advance=True)
        except Exception as e:
            self._entry_error(f"advance entry {pair}: {e}", e, rnd["mode"])
            self._log_advance(pair, "entry_error", same_dir,
                              certainty=certainty, reason=str(e),
                              next_payout=rnd.get("last_payout"))
            if is_liquidity_error(e):
                self._halve_liquidity_stake(guard)
            elif rnd["mode"] == "live":
                self.live_errors += 1
                if self.live_errors >= 3:
                    self.stop_mode("live", "Auto-stopped after 3 live API errors.")
            return
        if fill is None:
            # Exact reason + payout: _live_entry/_paper_entry set
            # unfilled_reason (entry_block_reason carries the
            # payout, e.g. "payout 1.83x below 1.90x early rule")
            # and last_payout on every skip path.
            self._log_advance(
                pair, "entry_skipped", same_dir,
                certainty=certainty,
                reason=(rnd.get("unfilled_reason")
                        or getattr(self, "last_error", "")
                        or "next-candle payout/market skipped"),
                next_payout=rnd.get("last_payout"))
            return  # payout too low/market missing: normal entry tries
        pending = bool(fill.get("pending_verify"))
        if not pending:
            fill["advance"] = True
            rnd["fills"].append(fill)
        # Pending verify: round is committed (blocks normal
        # trigger + advance retry, so no duplicate order) but no
        # fill is booked and no entry notification is sent until
        # Binance order history/list proves the fill.
        self.entered.add(guard)
        rnd["state"] = "awaiting_verify" if pending else "awaiting_settle"
        self.active[pair] = rnd
        m = self.machines[pair]
        m.in_round = True
        m.cooldown_colour = rnd["run_colour"]
        m.run_count = cfg["n"]
        self.live_errors = 0
        self._log_advance(
            pair, "pending_verify" if pending else "fired", same_dir,
            certainty=certainty,
            reason=(f"advance {direction} step 1 placed, "
                    "verifying fill" if pending else
                    f"advance {direction} step 1 placed"),
            next_payout=(rnd.get("last_payout") if pending
                         else fill.get("payout")))
        self._save_state()
        if not pending:
            self._notify_entry(pair, rnd, fill, stake, guard)

    def _try_step2_advance(self, pair, now_ms, current):
        """Advance step-2 entry for the NEXT candle (Sifat
        2026-12-18 20:54; case BTC5M7 step 1 lost, normal step 2
        payout 1.39x below band).

        Mirror of step-1 advance: step 1 filled, its candle in the
        last 60s (5m 30s), current candle still the run colour
        (step 1 currently losing) and the opposite-of-trade
        direction ~94%+ certain by the step-2 certainty rules
        (payout 1.00x-1.06x / no-liquidity = certainty / market
        price last only). Then step 2 is placed early on the next
        candle, same direction, step-2 stake, only at next payout
        >= 1.75x within band max. Same per-timeframe toggle.
        Skipped/unfilled -> normal step 2 entry proceeds. A placed
        step 2 (filled or pending-verify) blocks any normal step 2
        (guard held); if step 1 flips and wins, both steps book
        honestly in _settle_step.
        """
        cfg = PAIRS[pair]
        if not self._ctx_running() or not self.pair_on(pair):
            return
        if not pair_market_open(pair, now_ms):
            return  # NVDA outside US hours: no advance
        if not self.advance_enabled_for(pair):
            return
        rnd = self.active.get(pair)
        if not rnd or rnd["step"] != 1 \
                or rnd["state"] != "awaiting_settle":
            return
        if rnd.get("step2_advance") \
                or rnd.get("step2_advance_fill") \
                or rnd.get("step2_advance_pending_guard"):
            return  # already placed/pending: never duplicate
        if not any(f.get("step") == 1 for f in rnd.get("fills", [])):
            return  # step 1 must be filled
        if not current or current.get("start_ms") != \
                rnd["candle_start_ms"]:
            return
        tf_ms = cfg["tf_sec"] * 1000
        remaining = (rnd["candle_start_ms"] + tf_ms - now_ms) / 1000.0
        window = ADVANCE_RULES[cfg["tf_sec"]]["window_sec"]
        if remaining <= 0 or remaining > window:
            return
        if not current.get("open_px"):
            return
        # Step 1 currently losing = candle still the run colour.
        if candle_colour(current["open_px"],
                         current["close_px"]) != rnd["run_colour"]:
            return
        certainty_dir = "UP" if rnd["run_colour"] == "green" else "DOWN"
        if not self.live_client_factory:
            self._log_advance(pair, "skipped", certainty_dir,
                              reason="no live client", step=2)
            return
        client = self._client()
        end_ms = rnd["candle_start_ms"] + tf_ms
        cached = self._step2_advance_certainty.get(pair)
        if cached and cached[0] == end_ms \
                and cached[1] == rnd["id"] and cached[2]:
            certainty = cached[2]
            return self._step2_advance_entry(
                pair, cfg, rnd, now_ms, certainty_dir, certainty)
        try:
            if hasattr(client, "certainty_payout"):
                certainty = client.certainty_payout(
                    pair, certainty_dir, self.stake_for(pair, 2),
                    end_ms)
            else:
                q = client.quote_for(
                    pair, certainty_dir, self.stake_for(pair, 2),
                    end_ms, allow_low_payout=True)
                certainty = ({"payout": q["payout"], "price": None,
                              "source": "quote"} if q else None)
        except Exception as e:
            self._entry_error(f"step2 advance quote {pair}: {e}", e)
            self._log_advance(pair, "quote_failed", certainty_dir,
                              reason=str(e), step=2)
            return
        if not certainty:
            reason = (getattr(client, "last_market_reason", "")
                      or "market not found or ambiguous")
            self.last_market_debug = getattr(
                client, "last_market_debug", None)
            # Same log-only rule as step-1 advance skip.
            self._log_error_healthz(
                f"step2 advance market matching {pair} "
                f"{certainty_dir}: " + reason)
            self._log_advance(pair, "market_not_found", certainty_dir,
                              reason=reason, step=2)
            return
        lo, hi = advance_certainty_range(
            step=2, settings=self.pair_settings_for(pair))
        if not (lo <= certainty["payout"] <= hi):
            self._log_advance(
                pair, "payout_outside_1_00_1_06", certainty_dir,
                certainty=certainty,
                reason=(f"opposite-direction payout "
                        f"{certainty['payout']:.4f}x"),
                step=2)
            return  # not certain enough step 1 loses: no advance
        self._step2_advance_certainty[pair] = (
            end_ms, rnd["id"], certainty)
        return self._step2_advance_entry(
            pair, cfg, rnd, now_ms, certainty_dir, certainty)

    def _step2_advance_entry(self, pair, cfg, rnd, now_ms,
                             certainty_dir, certainty):
        """Place advance step 2 for next candle. The active round
        stays step 1 awaiting settlement; the verified fill (or
        pending-verify guard) is stored on it and _settle_step
        transitions to step 2 when the step-1 candle closes."""
        tf_ms = cfg["tf_sec"] * 1000
        entry_rnd = dict(rnd)
        entry_rnd.update({
            "step": 2, "state": "awaiting_entry",
            "candle_start_ms": rnd["candle_start_ms"] + tf_ms,
            "fills": list(rnd.get("fills", [])),
            "step2_advance": True,
            "step1_candle_start_ms": rnd["candle_start_ms"],
            "step1_settled": False,
            "step2_advance_same_payout": certainty["payout"],
        })
        entry_rnd.pop("step2_advance_fill", None)
        entry_rnd.pop("step2_advance_pending_guard", None)
        stake = self._entry_stake(pair, entry_rnd)
        # Late-window timing (Sifat 2026-12-20 17:53, revised
        # 21:03): a next payout in the lowered 1.75x-1.80x band
        # must not buy yet; wait until ~20s before this candle
        # ends, then try every tick so a failed order retries
        # before candle end. Quote the
        # next candle first; >= 1.80x proceeds immediately as
        # before, < 1.80x waits (certainty is cached and the
        # run-colour check re-runs every tick, so each try
        # re-verifies step 1 is still losing before buying).
        remaining = (rnd["candle_start_ms"] + tf_ms - now_ms) / 1000.0
        if remaining > ADVANCE_STEP2_LATE_WINDOW_SEC:
            try:
                q = self._client().quote_for(
                    pair, rnd["direction"], stake,
                    rnd["candle_start_ms"] + 2 * tf_ms)
            except Exception:
                q = None
            next_payout = q.get("payout") if q else None
            self._log_advance(
                pair, "waiting_late_window", certainty_dir,
                certainty=certainty,
                reason=(f"next payout {next_payout:.4f}x; "
                        f"trying from ~20s before candle end"
                        if next_payout is not None else
                        "next payout unknown; waiting for "
                        "late window"),
                next_payout=next_payout, step=2)
            return
        guard = f"{rnd['id']}-s2"
        if guard in self.entered \
                or rnd["id"] in self.finished_rounds:
            self._log_advance(pair, "skipped", certainty_dir,
                              certainty=certainty,
                              reason="duplicate guard", step=2)
            return
        try:
            if entry_rnd["mode"] == "live":
                fill = self._live_entry(pair, entry_rnd, stake, 0,
                                        now_ms=now_ms, advance=True)
            else:
                fill = self._paper_entry(pair, entry_rnd, stake, 0,
                                         advance=True)
        except Exception as e:
            self._entry_error(f"step2 advance entry {pair}: {e}", e, entry_rnd["mode"])
            self._log_advance(pair, "entry_error", certainty_dir,
                              certainty=certainty, reason=str(e),
                              next_payout=entry_rnd.get("last_payout"),
                              step=2)
            if is_liquidity_error(e):
                self._halve_liquidity_stake(guard)
            elif entry_rnd["mode"] == "live":
                self.live_errors += 1
                if self.live_errors >= 3:
                    self.stop_mode("live", "Auto-stopped after 3 live API errors.")
            return
        if fill is None:
            self._log_advance(
                pair, "entry_skipped", certainty_dir,
                certainty=certainty,
                reason=(entry_rnd.get("unfilled_reason")
                        or getattr(self, "last_error", "")
                        or "next-candle payout/market skipped"),
                next_payout=entry_rnd.get("last_payout"), step=2)
            return  # payout too low/market missing: normal step 2
        pending = bool(fill.get("pending_verify"))
        self.entered.add(guard)
        rnd["step2_advance"] = True
        rnd["step2_advance_same_payout"] = certainty["payout"]
        if pending:
            rnd["step2_advance_pending_guard"] = guard
        else:
            fill["advance"] = True
            rnd["step2_advance_fill"] = fill
        self.live_errors = 0
        self._log_advance(
            pair, "pending_verify" if pending else "fired",
            certainty_dir, certainty=certainty,
            reason=(f"advance {rnd['direction']} step 2 placed, "
                    "verifying fill" if pending else
                    f"advance {rnd['direction']} step 2 placed"),
            next_payout=(entry_rnd.get("last_payout") if pending
                         else fill.get("payout")),
            step=2)
        self._save_state()
        if not pending:
            self._notify_entry(pair, entry_rnd, fill, stake, guard)

    def _on_candle(self, pair, candle, now_ms):
        rnd = self.active.get(pair)
        if rnd and rnd.get("restored") and not self._ctx_running():
            # Restored round waits for Start (never auto) EXCEPT
            # settlement bookkeeping of an already-filled round
            # that can no longer take a step 2: step 2 itself, a
            # step-2 advance already placed, or a step-1 candle
            # whose step-2 candle has also closed. That places no
            # new order, and without it a deploy would re-freeze
            # the very stuck round this fix closes. A just-closed
            # step 1 still waits for Start so step 2 can resume.
            tf_ms = PAIRS[pair]["tf_sec"] * 1000
            bookkeeping_only = (
                rnd["state"] == "awaiting_settle"
                and candle["start_ms"] == rnd["candle_start_ms"]
                and (rnd["step"] == 2
                     or rnd.get("step2_advance_fill")
                     or rnd.get("step2_advance_pending_guard")
                     or now_ms >= rnd["candle_start_ms"]
                     + 2 * tf_ms))
            if not bookkeeping_only:
                return
        if rnd and rnd["state"] == "awaiting_verify":
            # Placed order not yet verified: pending-verify
            # processor final-checks at candle end and either
            # applies the fill (then settlement) or finishes
            # UNFILLED. Never settle/book from candle colour.
            # Record an advance flip silently; it is notified
            # only if the fill is later verified.
            if rnd.get("advance") and rnd["step"] == 1 \
                    and candle["start_ms"] == rnd["candle_start_ms"] \
                    - PAIRS[pair]["tf_sec"] * 1000 \
                    and candle["colour"] != rnd["run_colour"]:
                rnd["advance_flip"] = True
                self._save_state()
            return
        if rnd and rnd.get("advance") and rnd["step"] == 1 \
                and candle["start_ms"] == rnd["candle_start_ms"] \
                - PAIRS[pair]["tf_sec"] * 1000:
            # Signal candle closed after advance placement. It must
            # NOT fire the normal trigger (no duplicate). A flip
            # invalidates the signal but the order cannot cancel:
            # note it, round continues as placed.
            m = self.machines[pair]
            if m.last_candle_start is None \
                    or candle["start_ms"] > m.last_candle_start:
                m.last_candle_start = candle["start_ms"]
                m.recent_colours = \
                    (m.recent_colours + [candle["colour"]])[-12:]
            if candle["colour"] != rnd["run_colour"] \
                    and not rnd.get("advance_flip"):
                rnd["advance_flip"] = True
                self._save_state()
                self._notify_safe(
                    f"⚠️ {pair} advance signal flipped at close"
                    f" ({rnd['run_colour']} run broke) — advance"
                    f" {rnd['direction'].title()} trade already placed,"
                    f" round continues.",
                    mode=rnd["mode"])
            return
        if rnd and rnd["state"] == "awaiting_settle" \
                and candle["start_ms"] == rnd["candle_start_ms"]:
            # Near-flat spot candle, authoritative Past Markets
            # winner not in yet (2026-12-21 14:30 ETH: spot red
            # -$0.22, Binance settled Up WIN; bot settled loss
            # on spot fallback and wrongly took step 2). Wait up
            # to 180s for the binance-past colour before booking
            # settle/step 2; then fall back to spot. Step-2
            # advance already placed is a real trade either way,
            # so never delay that transition.
            cfg = PAIRS[pair]
            candle_end = (candle["start_ms"]
                          + cfg["tf_sec"] * 1000)
            o, c = candle.get("open_px"), candle.get("close_px")
            near_flat = bool(o and c and o > 0
                             and abs(c - o) / o < 0.0005)
            if (near_flat
                    and candle.get("source") != "binance-past"
                    and not rnd.get("step2_advance_fill")
                    and not rnd.get("step2_advance_pending_guard")
                    and now_ms < candle_end + 180_000):
                if not rnd.get("settle_wait_logged"):
                    rnd["settle_wait_logged"] = True
                    self._log_decision(
                        pair, "normal", "settle_waiting",
                        step=rnd["step"],
                        direction=rnd["direction"],
                        reason=("near-flat spot candle; waiting "
                                "for Past Markets result"))
                return
            self._settle_step(pair, rnd, candle)
            return
        if rnd and rnd["state"] == "awaiting_entry" \
                and candle["start_ms"] >= rnd["candle_start_ms"]:
            # Entry window candle already closed without a fill.
            # Miss step-2 try (Sifat Dec30, On/Off, default ON):
            # a clean step-1 miss whose candle would have LOST
            # goes to step 2 on the next candle at $1, same
            # direction, normal band. A would-win miss ends the
            # round as before (no step 2 owed). Never for an
            # unverified placed order (that path never reaches
            # awaiting_entry at close) and never while stopped.
            would_lose = (rnd["direction"] == "UP") != \
                (candle["colour"] == "green")
            if (rnd["step"] == 1 and not rnd["fills"]
                    and candle["start_ms"]
                    == rnd["candle_start_ms"]
                    and would_lose
                    and self.settings.get("miss_step2_try", True)
                    and rnd["mode"] in self.running_modes
                    and rnd["mode"] == self._ctx_mode):
                rnd["step"] = 2
                rnd["miss_step2"] = True
                rnd["step1_miss"] = True
                rnd["candle_start_ms"] += \
                    PAIRS[pair]["tf_sec"] * 1000
                rnd.pop("unfilled_reason", None)
                self._log_decision(
                    pair, "normal", "miss_step2_try", step=2,
                    direction=rnd["direction"],
                    reason=("step 1 missed and would have lost; "
                            "$1 step 2 try"))
                self._save_state()
                return
            self._finish_round(pair, rnd, filled=False,
                               last_colour=candle["colour"],
                               miss_colour=candle["colour"])
            return
        if self.feed_stale.get(pair) and not rnd:
            return  # stale feed: no new signal from old candles
        if not self.pair_on(pair) or not self._ctx_running():
            # While stopped/OFF never signal; force a history sync
            # before this pair may signal again (Start / toggle ON).
            self._request_sync([pair])
            m = self.machines[pair]
            if m.last_candle_start is None or \
                    candle["start_ms"] > m.last_candle_start:
                m.last_candle_start = candle["start_ms"]
            return
        for ev in self.machines[pair].on_closed_candle(
                candle["start_ms"], candle["colour"]):
            if ev["type"] == "signal":
                cfg = PAIRS[pair]
                blocked, aligned, need = self.weak_filter_block(
                    pair, self.machines[pair], ev["run_colour"])
                if blocked:
                    # No round, no cooldown: next closed candle
                    # re-evaluates, exactly as backtested.
                    self.machines[pair].signal_skipped()
                    self._log_decision(
                        pair, "normal", "weak_signal_skipped",
                        step=1, direction=ev["direction"],
                        reason=(f"weak signal filter: {aligned}/6 "
                                f"aligned, need {need}"))
                    continue
                entry_start = candle["start_ms"] + cfg["tf_sec"] * 1000
                if entry_start + cfg["retry_sec"] * 1000 < now_ms:
                    # Stale signal from feed history replay (e.g. right
                    # after a restart, closed_candles returns ~12 old
                    # buckets). Entry window already passed: never
                    # create the round, so no phantom UNFILLED ledger
                    # rows or duplicate result notifications.
                    self.machines[pair].round_finished(ev["run_colour"])
                    continue
                self.active[pair] = {
                    "id": f"{self._ctx_mode}-{pair}-{entry_start}",
                    "pair": pair, "direction": ev["direction"],
                    "run_colour": ev["run_colour"], "step": 1,
                    "state": "awaiting_entry",
                    "candle_start_ms": entry_start,
                    "mode": self._ctx_mode, "pnl": 0.0, "fills": [],
                    "started_ms": now_ms,
                }
                self._save_state()

    def _try_entry(self, pair, now_ms):
        rnd = self.active.get(pair)
        if not rnd or rnd["state"] != "awaiting_entry":
            return
        if not self._ctx_running() or rnd["mode"] != self._ctx_mode:
            return
        if rnd.get("restored"):
            return
        if self.feed_stale.get(pair):
            rnd["unfilled_reason"] = "stale feed: entry blocked"
            return
        cfg = PAIRS[pair]
        elapsed = (now_ms - rnd["candle_start_ms"]) / 1000.0
        if elapsed < 0:
            return
        cutoff = NORMAL_ENTRY_CUTOFF_SEC.get(cfg["tf_sec"], 0)
        if cfg["retry_sec"] - elapsed <= cutoff:
            # Last-minute cutoff, both steps (Sifat 2026-12-22).
            rnd["unfilled_reason"] = (
                f"last {cutoff // 60} min: normal entry closed")
            guard0 = f"{rnd['id']}-s{rnd['step']}"
            if guard0 not in self._decision_skip_logged:
                self._decision_skip_logged.add(guard0)
                self._log_decision(
                    pair, "normal", "entry_skipped",
                    step=rnd["step"], direction=rnd["direction"],
                    reason=rnd["unfilled_reason"],
                    payout=rnd.get("last_payout"),
                    fill_result="unfilled")
            return
        if elapsed > cfg["retry_sec"]:
            # Window passed; settlement candle close will finish it,
            # or finish now if candle already over.
            if now_ms >= rnd["candle_start_ms"] + cfg["tf_sec"] * 1000:
                self._finish_round(pair, rnd, filled=False,
                                   last_colour=rnd["run_colour"])
            return
        stake = self._entry_stake(pair, rnd)
        guard = f"{rnd['id']}-s{rnd['step']}"
        if guard in self.entered:
            return
        # Band retry every 2s (Sifat 2026-12-21) from candle
        # start until fill or candle end; first try immediate.
        # Liquidity failures retry on the same 2s cadence.
        last_try = self._last_entry_try.get(guard, 0)
        wait_ms = ENTRY_RETRY_MS
        if now_ms - last_try < wait_ms:
            return
        self._last_entry_try[guard] = now_ms
        try:
            if rnd["mode"] == "live":
                fill = self._live_entry(pair, rnd, stake, elapsed,
                                        now_ms=now_ms)
            else:
                fill = self._paper_entry(pair, rnd, stake, elapsed)
        except Exception as e:
            self._entry_error(f"entry {pair}: {e}", e, rnd["mode"])
            rnd["unfilled_reason"] = f"API error: {str(e)[:100]}"
            if guard not in self._decision_skip_logged:
                self._decision_skip_logged.add(guard)
                self._log_decision(
                    pair, "normal", "entry_error", step=rnd["step"],
                    direction=rnd["direction"],
                    reason=rnd["unfilled_reason"],
                    payout=rnd.get("last_payout"),
                    fill_result="unfilled")
            if is_liquidity_error(e):
                # Market condition, not a malfunction: retry in
                # 2s and do NOT count toward the 3-error live
                # auto-stop (repeated -9000 in one round would
                # otherwise stop the whole bot).
                self._halve_liquidity_stake(guard)
            elif rnd["mode"] == "live":
                self._entry_liquidity_retry[guard] = False
                self.live_errors += 1
                if self.live_errors >= 3:
                    self.stop_mode("live", "Auto-stopped after 3 live API errors.")
            return
        if fill is None:
            # First skip per step only: retries every 2s must
            # not flush the bounded decision log.
            if guard not in self._decision_skip_logged:
                self._decision_skip_logged.add(guard)
                self._log_decision(
                    pair, "normal", "entry_skipped",
                    step=rnd["step"], direction=rnd["direction"],
                    reason=(rnd.get("unfilled_reason")
                            or "entry skipped"),
                    payout=rnd.get("last_payout"),
                    fill_result="unfilled")
            return  # payout outside band / order failed; retry
        self._entry_liquidity_retry[guard] = False
        self.entered.add(guard)
        if fill.get("pending_verify"):
            # Order placed, fill not yet proven: hold the guard
            # (no duplicate), book nothing, notify nothing yet.
            rnd["state"] = "awaiting_verify"
            self._log_decision(
                pair, "normal", "pending_verify", step=rnd["step"],
                direction=rnd["direction"],
                reason="order placed, verifying fill",
                payout=rnd.get("last_payout"),
                fill_result="pending_verify")
            self._save_state()
            return
        rnd["fills"].append(fill)
        rnd["state"] = "awaiting_settle"
        self.live_errors = 0
        self._log_decision(
            pair, "normal", "filled", step=rnd["step"],
            direction=rnd["direction"], reason="entry filled",
            payout=fill.get("payout"), fill_result="filled")
        self._save_state()
        self._notify_entry(pair, rnd, fill, stake, guard)

    def _notify_entry(self, pair, rnd, fill, stake, guard):
        now_dhaka = datetime.now(DHAKA).strftime("%I:%M %p").lstrip("0")
        notify_key = f"entry:{guard}"
        self._notify_keyed(
            notify_key,
            f"{'🔴 LIVE trade' if rnd['mode'] == 'live' else '📄 Paper trade'}"
            f"{' · ⏩ ADVANCE' if fill.get('advance') else ''}"
            f" · {pair_label(pair)} {rnd['direction'].title()}"
            f" · step {rnd['step']} · ${stake:g}"
            f" @ {fill['payout']:.2f}x · {now_dhaka} Dhaka"
            f"{' (simulated payout)' if fill.get('simulated') else ''}",
            mode=rnd["mode"])

    def _paper_entry(self, pair, rnd, stake, elapsed, advance=False):
        # advance=True only for an advance placement (step 1 or
        # step 2); a normal step 2 after an advance step 1 uses
        # the normal band/early rules.
        # Liquidity check (Sifat 2026-12-24): with a client
        # configured, paper takes a REAL Binance get-quote for the
        # full stake, exactly like live before placing. No seller /
        # thin book -> Binance -9000 liquidity error propagates, so
        # the caller logs the skip and retries on the same 2s
        # cadence at halved stake, like live. A quote alone is not
        # a fill guarantee (live order can still fail after quote),
        # but paper never fills on a simulated payout anymore.
        # Simulated payout remains only when no client exists
        # (demo/tests), labelled simulated.
        if self.live_client_factory:
            client = self._client()
            end_ms = (rnd["candle_start_ms"]
                      + PAIRS[pair]["tf_sec"] * 1000)
            try:
                q = client.quote_for(pair, rnd["direction"],
                                     stake, end_ms)
            except Exception as e:
                if not (is_balance_error(e)
                        or is_amount_too_small_error(e)):
                    raise  # liquidity etc: caller retries/halves
                # Balance -9000: Demo must not depend on the real
                # balance. Smaller quotes first (prove liquidity
                # + real payout if any USDT remains), then the
                # market outcome price (no balance needed).
                q = None
                for amt in (0.10, 0.01):
                    if amt >= stake:
                        continue
                    try:
                        q = client.quote_for(
                            pair, rnd["direction"], amt, end_ms)
                    except Exception as e2:
                        if (is_balance_error(e2)
                                or is_amount_too_small_error(e2)):
                            continue  # probe below threshold
                        raise
                    if q:
                        break
                if not q:
                    price = None
                    if hasattr(client, "outcome_price_for"):
                        price = client.outcome_price_for(
                            pair, rnd["direction"], end_ms)
                    payout = net_payout_from_price(price)
                    if payout is None and advance:
                        # Next-candle market exists (the quote
                        # reached Binance's balance check) but
                        # its price is not in any payload and
                        # the real balance is too low to quote
                        # it. Demo advance fills on a labelled
                        # simulated payout from the live advance
                        # quote cluster (Sifat 2026-12-26);
                        # advance floors/certainty/weak filter
                        # already applied upstream. Normal Demo
                        # entry keeps retrying for a real price.
                        payout = simulated_advance_payout(
                            rnd["id"], step=rnd["step"])
                        rnd["last_payout"] = payout
                        if not entry_allowed(
                                pair, elapsed, payout,
                                advance=True, step=rnd["step"],
                                settings=self.pair_settings_for(
                                    pair)):
                            rnd["unfilled_reason"] = (
                                entry_block_reason(
                                    pair, elapsed, payout,
                                    advance=True,
                                    step=rnd["step"],
                                    settings=(
                                        self.pair_settings_for(
                                            pair)))
                                + " (simulated advance payout)")
                            return None
                        return {"step": rnd["step"],
                                "stake": stake,
                                "payout": payout,
                                "simulated": True,
                                "source": "simulated-advance",
                                "liquidity_checked": False,
                                "payout_estimated": True}
                    if payout is None:
                        rnd["unfilled_reason"] = (
                            "demo: real balance low and no market "
                            "price; retrying")
                        return None
                    rnd["last_payout"] = payout
                    if not entry_allowed(
                            pair, elapsed, payout, advance=advance,
                            step=rnd["step"],
                            settings=self.pair_settings_for(pair)):
                        rnd["unfilled_reason"] = entry_block_reason(
                            pair, elapsed, payout, advance=advance,
                            step=rnd["step"],
                            settings=self.pair_settings_for(pair))
                        return None
                    return {"step": rnd["step"], "stake": stake,
                            "payout": payout, "simulated": False,
                            "source": "market-price",
                            "liquidity_checked": False,
                            "payout_estimated": True}
            if q is None:
                rnd["unfilled_reason"] = (
                    getattr(client, "last_market_reason", "")
                    or "market not found or ambiguous")
                return None
            rnd["last_payout"] = q["payout"]
            if not entry_allowed(pair, elapsed, q["payout"],
                                 advance=advance, step=rnd["step"],
                                 settings=self.pair_settings_for(pair)):
                rnd["unfilled_reason"] = entry_block_reason(
                    pair, elapsed, q["payout"], advance=advance,
                    step=rnd["step"],
                    settings=self.pair_settings_for(pair))
                return None
            return {"step": rnd["step"], "stake": stake,
                    "payout": q["payout"], "simulated": False,
                    "source": "binance-quote",
                    "liquidity_checked": True}
        payout = simulated_payout(f"{rnd['id']}-s{rnd['step']}", pair)
        if not entry_allowed(pair, elapsed, payout, advance=advance,
                              step=rnd["step"],
                              settings=self.pair_settings_for(pair)):
            rnd["last_payout"] = payout
            rnd["unfilled_reason"] = entry_block_reason(
                pair, elapsed, payout, advance=advance,
                step=rnd["step"],
                settings=self.pair_settings_for(pair))
            return None
        return {"step": rnd["step"], "stake": stake, "payout": payout,
                "simulated": True, "source": "simulated"}

    def _live_entry(self, pair, rnd, stake, elapsed, now_ms=None,
                    advance=False):
        if self.demo:
            raise RuntimeError("demo mode; refusing live order")
        if stake > STEP_STAKE_CAPS[rnd["step"]]:
            raise RuntimeError("stake above hard cap; refusing")
        if not self.live_client_factory:
            raise RuntimeError("live client not configured")
        client = self._client()
        end_ms = rnd["candle_start_ms"] + PAIRS[pair]["tf_sec"] * 1000
        # Advance / first seconds of a candle: next-candle market
        # may list late, so quote_for does one fresh re-search
        # (bypassing topics cache) if the first search finds none.
        fresh = advance or elapsed < 30 \
            or bool(rnd.get("sanity_retry"))
        try:
            q = client.quote_for(pair, rnd["direction"], stake,
                                 end_ms, fresh_retry=fresh)
        except TypeError:
            q = client.quote_for(pair, rnd["direction"], stake,
                                 end_ms)
        if q is None:
            # market not found/ambiguous: skip, never guess.
            # This is an error (not a normal band UNFILLED), so it
            # also sends a deduped Telegram error alert.
            rnd["unfilled_reason"] = (
                getattr(client, "last_market_reason", "")
                or "market not found or ambiguous")
            self.last_market_debug = getattr(
                client, "last_market_debug", None)
            # Sanity reject / market not found is transient: keep
            # retrying with a fresh market search every tick until
            # the retry window ends (step 1 and step 2 alike);
            # never end the round on the first reject.
            rnd["sanity_retry"] = True
            self._set_error(
                f"market matching {pair} {rnd['direction']}: "
                f"{rnd['unfilled_reason']}")
            self._entry_liquidity_retry[
                f"{rnd['id']}-s{rnd['step']}"] = False
            return None
        rnd["last_payout"] = q["payout"]
        if not entry_allowed(pair, elapsed, q["payout"],
                             advance=advance, step=rnd["step"],
                             settings=self.pair_settings_for(pair)):
            rnd["unfilled_reason"] = entry_block_reason(
                pair, elapsed, q["payout"], advance=advance,
                step=rnd["step"],
                settings=self.pair_settings_for(pair))
            self._entry_liquidity_retry[
                f"{rnd['id']}-s{rnd['step']}"] = False
            return None
        # Every live order attempt is logged before placement.
        print(f"LIVE ORDER ATTEMPT {pair} {rnd['direction']} "
              f"step{rnd['step']} stake=${stake} payout={q['payout']:.4f} "
              f"quoteId={q.get('quote_id')}")
        order = client.place_market_order(q, stake)
        # A place reply is NOT proof of fill (2026-12-18 16:10
        # BTC5M7: reply OK, bundle failed later, false WIN booked).
        # Persist a pending-verify record BEFORE checking, then
        # verify against Binance order history/list. Only a
        # verified fill is returned as a fill; confirmed failure
        # returns None for retry inside the window; unknown
        # returns a pending marker (guard held, no duplicate, no
        # notification, no booked PnL) checked every tick.
        from binance_client import (extract_order_ids,
                                    extract_order_status)
        placed_ms = int(now_ms or time.time() * 1000)
        guard = f"{rnd['id']}-s{rnd['step']}"
        order_ids = extract_order_ids(order)
        fill = {"step": rnd["step"], "stake": stake,
                "payout": q["payout"], "simulated": False,
                "source": "binance-live",
                "order_id": order_ids[0] if order_ids else "",
                "quote_id": q.get("quote_id", "")}
        if advance:
            fill["advance"] = True
        self.pending_verify[guard] = {
            "guard": guard, "pair": pair,
            "round": json.loads(json.dumps(rnd)),
            "fill": fill, "stake": stake,
            "direction": rnd["direction"],
            "order_ids": order_ids,
            "place_status": extract_order_status(order),
            "market_topic_id": str(q.get("market_topic_id") or ""),
            "market_id": str(q.get("market_id") or ""),
            "market_title": str(q.get("market_title") or ""),
            "placed_ms": placed_ms, "attempts": 0,
            "last_check_ms": 0}
        self._save_state()
        verdict = self._verify_pending(guard, placed_ms)
        if verdict["state"] == "filled":
            self.pending_verify.pop(guard, None)
            self._save_state()
            return self._booked_fill(fill, verdict)
        if verdict["state"] == "failed":
            self.pending_verify.pop(guard, None)
            rnd["unfilled_reason"] = (
                "order failed"
                + (f" ({verdict['status'].lower()})"
                   if verdict.get("status") else "")
                + "; retrying at reduced stake")
            # Confirmed failure is a market condition like
            # liquidity: retry on the ~5s cadence inside the
            # entry window at half stake (thin book may fill a
            # smaller order), never counts toward auto-stop.
            self._halve_liquidity_stake(guard)
            self._save_state()
            return None
        return {"pending_verify": True, "guard": guard}

    @staticmethod
    def _booked_fill(fill, verdict):
        """Fill dict with only the verified filled amount booked.

        Partial terminal fill books the filled USDT actually
        spent; unknown amount (shares/status evidence only) books
        the intended stake. Never invents an amount above stake.
        """
        out = dict(fill)
        filled = verdict.get("filled_usdt")
        if filled is not None and 0 < filled < out["stake"] * 0.98:
            out["stake"] = round(float(filled), 4)
            out["partial"] = True
        out["filled_usdt"] = (round(float(filled), 4)
                              if filled is not None else None)
        out["fill_verified"] = True
        return out

    def _verify_pending(self, guard, now_ms):
        """One verification check for a pending placed order."""
        rec = self.pending_verify[guard]
        rec["attempts"] = int(rec.get("attempts") or 0) + 1
        rec["last_check_ms"] = int(now_ms)
        client = self._client() if self.live_client_factory else None
        if client is None or not hasattr(client, "verify_order_fill"):
            return {"state": "pending", "filled_usdt": None,
                    "status": "",
                    "detail": "fill verification unavailable"}
        try:
            return client.verify_order_fill(rec)
        except Exception as e:
            self._set_error(
                f"fill verify {rec['pair']}: {e}")
            return {"state": "pending", "filled_usdt": None,
                    "status": "", "detail": str(e)[:120]}

    def _process_pending_verify(self, now_ms):
        """Tick check of placed-but-unverified live orders.

        Filled -> apply fill + entry notification now (not
        before). Confirmed failed -> release guard for retry
        inside the entry window (advance before candle start
        un-commits so advance retry resumes; step-2 advance
        failure before step 1 settles re-arms advance retry,
        after a step-1 loss falls back to normal step 2, after a
        step-1 flip-win finishes with the step-1 win only).
        Still unknown at candle end -> finish UNFILLED "order
        fill not verified", PnL 0 for the step, sanitized detail
        to /healthz. Runs in every mode.
        """
        for guard in list(self.pending_verify):
            rec = self.pending_verify.get(guard)
            if not rec:
                continue
            pair = rec["pair"]
            cfg = PAIRS[pair]
            s2adv = self._is_step2_advance_rec(rec)
            rnd = self.active.get(pair)
            if rnd is None or rnd["id"] != rec["round"]["id"]:
                rnd = self._restore_pending_round(rec, guard)
                self.active[pair] = rnd
                m = self.machines[pair]
                m.in_round = True
                m.cooldown_colour = rnd.get("run_colour")
            self.entered.add(guard)
            # Step-2 advance: the order's candle is the NEXT
            # candle (snapshot), even while the active round is
            # still step 1 awaiting settlement.
            order_candle_start = rec["round"]["candle_start_ms"] \
                if s2adv else rnd["candle_start_ms"]
            candle_end = order_candle_start + cfg["tf_sec"] * 1000
            last = int(rec.get("last_check_ms") or 0)
            if (now_ms - last < 4_000 and rec.get("attempts")
                    and now_ms < candle_end):
                continue  # ~5s tick cadence; final check at end
            verdict = self._verify_pending(guard, now_ms)
            if verdict["state"] == "filled":
                self.pending_verify.pop(guard, None)
                fill = self._booked_fill(rec["fill"], verdict)
                self.live_errors = 0
                if s2adv and rnd["step"] == 1:
                    # Step 1 not settled yet: stash the verified
                    # step-2 fill; _settle_step transitions.
                    rnd["step2_advance_fill"] = fill
                    rnd.pop("step2_advance_pending_guard", None)
                    rnd["state"] = "awaiting_settle"
                    self._log_decision(
                        pair, "advance", "filled", step=2,
                        direction=rnd["direction"],
                        reason="fill verified in order history/list",
                        payout=fill.get("payout"),
                        next_payout=fill.get("payout"),
                        fill_result="filled")
                    self._save_state()
                    entry_rnd = dict(rnd, step=2)
                    self._notify_entry(pair, entry_rnd, fill,
                                       fill["stake"], guard)
                    continue
                if not any(f.get("step") == fill["step"]
                           for f in rnd["fills"]):
                    rnd["fills"].append(fill)
                rnd.pop("step2_advance_pending_guard", None)
                rnd["state"] = "awaiting_settle"
                is_adv = bool(fill.get("advance")) or (
                    rnd.get("advance") and rnd["step"] == 1) or (
                    rnd.get("step2_advance") and rnd["step"] == 2)
                self._log_decision(
                    pair, "advance" if is_adv else "normal",
                    "filled", step=rnd["step"],
                    direction=rnd["direction"],
                    reason="fill verified in order history/list",
                    payout=fill.get("payout"),
                    next_payout=(fill.get("payout")
                                 if is_adv else None),
                    fill_result="filled")
                self._save_state()
                if rnd.get("advance_flip") and rnd["step"] == 1:
                    self._notify_safe(
                        f"⚠️ {pair} advance signal flipped at close"
                        f" ({rnd['run_colour']} run broke) — advance"
                        f" {rnd['direction'].title()} trade already"
                        " placed, round continues.",
                        mode=rnd["mode"])
                self._notify_entry(pair, rnd, fill, fill["stake"],
                                   guard)
            elif verdict["state"] == "failed":
                self.pending_verify.pop(guard, None)
                self.entered.discard(guard)
                reason = ("order failed"
                          + (f" ({verdict['status'].lower()})"
                             if verdict.get("status") else ""))
                # Retry (advance re-arm or normal) at half stake:
                # thin book may fill a smaller order (2026-12-19).
                if not (s2adv and rnd.get("step2_advance_flip")):
                    self._halve_liquidity_stake(guard)
                if s2adv and rnd["step"] == 1:
                    # Confirmed failed before step 1 settles: no
                    # step-2 trade exists. Re-arm step-2 advance
                    # retry (certainty cached) while the window
                    # lasts; normal step 2 still tries after.
                    rnd["step2_advance"] = False
                    rnd.pop("step2_advance_pending_guard", None)
                    rnd["state"] = "awaiting_settle"
                    self._log_advance(
                        pair, "entry_error",
                        "UP" if rnd["direction"] == "DOWN"
                        else "DOWN",
                        reason=reason + "; step 2 advance retrying",
                        next_payout=rec["round"].get("last_payout"),
                        step=2)
                elif s2adv and rnd.get("step2_advance_flip"):
                    # Step 1 flipped and WON; the step-2 advance
                    # order failed, so no step 2 is owed. Finish
                    # with the step-1 win only.
                    rnd.pop("step2_advance_pending_guard", None)
                    self._log_advance(
                        pair, "entry_error",
                        "UP" if rnd["direction"] == "DOWN"
                        else "DOWN",
                        reason=(reason + "; step 1 won, "
                                "no step 2 owed"),
                        next_payout=rec["round"].get("last_payout"),
                        step=2)
                    self._finish_round(
                        pair, rnd, filled=True,
                        last_colour=("green"
                                     if rnd["direction"] == "UP"
                                     else "red"),
                        result="WIN")
                elif (rnd.get("advance") and rnd["step"] == 1
                        and not rnd["fills"]
                        and now_ms < rnd["candle_start_ms"]):
                    # Advance order confirmed failed before the
                    # candle starts: un-commit so advance retry
                    # (certainty cached) tries again next tick,
                    # still no duplicate possible.
                    self.active.pop(pair, None)
                    m = self.machines[pair]
                    m.in_round = False
                    m.cooldown_colour = None
                    m.run_count = max(0, cfg["n"] - 1)
                    self._log_advance(
                        pair, "entry_error",
                        "UP" if rnd["direction"] == "DOWN"
                        else "DOWN",
                        reason=reason + "; advance retrying",
                        next_payout=rnd.get("last_payout"))
                else:
                    # Includes step-2 advance failed after a
                    # step-1 loss: normal step 2 entry retry.
                    if s2adv:
                        rnd["step2_advance"] = False
                        rnd.pop("step2_advance_pending_guard", None)
                    elapsed = ((now_ms - rnd["candle_start_ms"])
                               / 1000.0)
                    rnd["state"] = "awaiting_entry"
                    rnd["unfilled_reason"] = reason + (
                        "; retrying at reduced stake"
                        if elapsed <= cfg["retry_sec"] else "")
                    self._log_decision(
                        pair, "normal", "order_failed",
                        step=rnd["step"], direction=rnd["direction"],
                        reason=rnd["unfilled_reason"],
                        payout=rnd.get("last_payout"),
                        fill_result="unfilled")
                    self._last_entry_try[guard] = now_ms
                self._save_state()
            elif now_ms >= candle_end:
                if s2adv and rnd["step"] == 1:
                    # Step-1 candle colour not fed yet (feed
                    # gap): never finish before step 1 settles.
                    self._save_state()
                    continue
                # Inconclusive through settlement: never book a
                # win/loss from candle colour for an unverified
                # order. Step2 keeps the step1 loss already booked.
                self.pending_verify.pop(guard, None)
                rnd.pop("step2_advance_pending_guard", None)
                rnd["unfilled_reason"] = "order fill not verified"
                is_adv = s2adv or (
                    rnd.get("advance") and rnd["step"] == 1)
                self._log_decision(
                    pair, "advance" if is_adv else "normal",
                    "unfilled", step=rnd["step"],
                    direction=rnd["direction"],
                    reason="order fill not verified",
                    payout=rnd.get("last_payout"),
                    fill_result="unfilled")
                self._set_error(
                    f"fill verify {pair} {rnd['direction']} "
                    f"step{rnd['step']}: inconclusive at settle "
                    f"({verdict.get('detail') or 'unknown'})")
                if s2adv and rnd.get("step2_advance_flip"):
                    # Step 1 win already booked; unverified step 2
                    # books nothing.
                    self._finish_round(
                        pair, rnd, filled=True,
                        last_colour=("green"
                                     if rnd["direction"] == "UP"
                                     else "red"),
                        result="WIN")
                else:
                    self._finish_round(
                        pair, rnd, filled=False,
                        last_colour=rnd["run_colour"])
            else:
                self._save_state()

    def _settle_step(self, pair, rnd, candle):
        fill = next((f for f in rnd["fills"]
                     if f.get("step") == rnd["step"]),
                    rnd["fills"][-1])
        won = (rnd["direction"] == "UP") == (candle["colour"] == "green")
        if rnd["step"] == 1:
            if won:
                rnd["pnl"] += fill["stake"] * (fill["payout"] - 1)
            else:
                rnd["pnl"] -= fill["stake"]
            rnd["step1_settled"] = True
            s2_fill = rnd.pop("step2_advance_fill", None)
            s2_pending = rnd.get("step2_advance_pending_guard")
            if s2_fill or s2_pending:
                # Step-2 advance already placed: it is a real
                # trade either way. Step-1 loss -> normal step 2
                # candle; step-1 flip-win -> both steps book
                # honestly, no second step 2.
                rnd["step2_advance_flip"] = bool(won)
                rnd["step"] = 2
                rnd["candle_start_ms"] += \
                    PAIRS[pair]["tf_sec"] * 1000
                if s2_fill:
                    if not any(f.get("step") == 2
                               for f in rnd["fills"]):
                        rnd["fills"].append(s2_fill)
                    rnd["state"] = "awaiting_settle"
                else:
                    rnd["state"] = "awaiting_verify"
                self._save_state()
                if won:
                    self._notify_safe(
                        f"⚠️ {pair} step 1 won after step 2 advance"
                        f" was placed — advance "
                        f"{rnd['direction'].title()} step 2 trade"
                        " already placed, round continues.",
                        mode=rnd["mode"])
                return
            if won:
                self._finish_round(pair, rnd, filled=True,
                                   last_colour=candle["colour"],
                                   result="WIN")
                return
            if rnd["mode"] not in self.running_modes:
                self._finish_round(pair, rnd, filled=True,
                                   last_colour=candle["colour"],
                                   result="STOPPED")
                return
            # Step 2 on the next candle, same direction.
            rnd["step"] = 2
            rnd["state"] = "awaiting_entry"
            rnd["candle_start_ms"] += PAIRS[pair]["tf_sec"] * 1000
            self._save_state()
            return
        # Step 2 settlement.
        if won:
            rnd["pnl"] += fill["stake"] * (fill["payout"] - 1)
            self._finish_round(pair, rnd, filled=True,
                               last_colour=candle["colour"],
                               result="WIN")
        else:
            rnd["pnl"] -= fill["stake"]
            # Flip case (step 1 won + step 2 advance lost) can
            # still net positive; label by the round result.
            result = "WIN" if rnd["pnl"] > 0 else "STOP"
            self._finish_round(pair, rnd, filled=True,
                               last_colour=candle["colour"],
                               result=result)

    def _finish_round(self, pair, rnd, filled, last_colour, result=None,
                      miss_colour=None):
        if rnd["id"] in self.finished_rounds:
            # Idempotent: duplicate close calls (retry tick, candle
            # replay, state reload) must not add a second ledger row
            # or send a second result notification for one round.
            if self.active.get(pair) is rnd:
                self.active.pop(pair, None)
            return
        self.finished_rounds.add(rnd["id"])
        if result is None:
            result = "UNFILLED" if not filled else "DONE"
            if not filled and rnd["step"] == 2 and rnd["fills"]:
                result = "STEP2_UNFILLED"  # pnl already carries step1 loss
        reason = ""
        if result in ("UNFILLED", "STEP2_UNFILLED"):
            reason = (rnd.get("unfilled_reason")
                      or "entry window passed without fill")
        # Miss-signal PnL (Sifat Dec28): hypothetical amount if
        # the missed step had filled, scored only when the real
        # entry-candle colour is known (miss_colour). Profit
        # amount on a would-win, loss amount on a would-lose.
        # Never booked into PnL/balance; tracked for Observation.
        miss_pnl = None
        if result in ("UNFILLED", "STEP2_UNFILLED") \
                and miss_colour in ("green", "red"):
            stake = (1.0 if rnd.get("miss_step2")
                     else self.pair_stakes[pair][rnd["step"]])
            payout = rnd.get("last_payout") or 1.91
            won = (rnd["direction"] == "UP") == \
                (miss_colour == "green")
            miss_pnl = round(stake * (payout - 1) if won
                             else -stake, 4)
        record = {
            "id": rnd["id"], "pair": pair, "direction": rnd["direction"],
            "miss_pnl": miss_pnl,
            "mode": rnd["mode"], "result": result,
            "reason": reason,
            "advance": bool(rnd.get("advance")
                            or rnd.get("step2_advance")),
            "advance_flip": bool(rnd.get("advance_flip")),
            "advance_step2": bool(rnd.get("step2_advance")),
            "miss_step2": bool(rnd.get("miss_step2")),
            "step1_miss": bool(rnd.get("step1_miss")),
            "step2_advance_flip": bool(
                rnd.get("step2_advance_flip")),
            "last_payout": rnd.get("last_payout"),
            "pnl": round(rnd["pnl"], 4), "fills": rnd["fills"],
            "started_ms": rnd["started_ms"],
            "finished_ms": int(time.time() * 1000),
        }
        self.rounds.append(record)
        if rnd["mode"] == "paper":
            self.paper_balance = round(self.paper_balance + rnd["pnl"], 4)
        self.machines[pair].round_finished(
            last_colour, candle_start_ms=rnd.get("candle_start_ms"))
        self.active.pop(pair, None)
        self._save_state()
        notify_key = f"result:{rnd['id']}"
        icon = "🟢" if rnd["pnl"] > 0 else "🔴" if rnd["pnl"] < 0 else "⚪"
        self._notify_keyed(
            notify_key,
            f"{icon} {'LIVE' if rnd['mode'] == 'live' else 'Paper'} result"
            f"{' · ⏩ ADVANCE' if rnd.get('advance') or rnd.get('step2_advance') else ''}"
            f"{' (signal flipped)' if rnd.get('advance_flip') or rnd.get('step2_advance_flip') else ''}"
            f" · {pair_label(pair)} {rnd['direction'].title()} {result}"
            + (f" · {reason}" if reason else "")
            + f" · round {rnd['pnl']:+.2f} USDT"
            + (f" · paper balance ${self.paper_balance:.2f}"
               if rnd["mode"] == "paper" else ""),
            mode=rnd["mode"])

    # ---------- bot-only PnL (separate from Prediction PnL) ----------
    def bot_pnl(self, mode=None):
        # Dhaka calendar days, same as Prediction PnL ranges:
        # today = today 00:00, 7d = (today-6) 00:00, 30d = (today-29).
        from pnl import range_bounds_ms, range_cutoff_ms
        now_ms = int(time.time() * 1000)
        y_start, y_end = range_bounds_ms("yesterday", now_ms)
        windows = {"today": (range_cutoff_ms("1d", now_ms), None),
                   "yesterday": (y_start, y_end),
                   "7d": (range_cutoff_ms("7d", now_ms), None),
                   "30d": (range_cutoff_ms("30d", now_ms), None),
                   "all": (0, None)}
        out = {}
        for name, (cutoff, end_excl) in windows.items():
            rows = [r for r in self.rounds
                    if r["finished_ms"] >= cutoff
                    and (end_excl is None
                         or r["finished_ms"] < end_excl)
                    and (mode is None or r["mode"] == mode)]
            out[name] = round(sum(r["pnl"] for r in rows), 2)
        per_pair = {}
        for pair in PAIRS:
            rows = [r for r in self.rounds if r["pair"] == pair
                    and (mode is None or r["mode"] == mode)]
            per_pair[pair] = {
                "pnl": round(sum(r["pnl"] for r in rows), 2),
                "rounds": len(rows),
                "wins": sum(1 for r in rows if r["pnl"] > 0),
                "losses": sum(1 for r in rows if r["pnl"] < 0),
                "win_rate": round(100*sum(1 for r in rows if r["pnl"]>0)/len(rows),1) if rows else 0,
            }
        rows = [r for r in self.rounds if mode is None or r["mode"] == mode]
        return {"windows": out, "per_pair": per_pair,
                "wins": sum(1 for r in rows if r["pnl"] > 0),
                "losses": sum(1 for r in rows if r["pnl"] < 0),
                "rounds": len(rows)}

    def demo_positions(self):
        """Paper (Demo) rounds as PnL positions for PnL tab switch.
        Bot ledger only, staked rounds only; never mixed with Real."""
        from decimal import Decimal
        out=[]
        with self.lock:
            rows=list(self.rounds)
        for r in rows:
            if r.get("mode")!="paper" or not r.get("finished_ms"):
                continue
            staked=sum(Decimal(str(f.get("stake",0))) for f in r.get("fills",[]))
            if staked<=0:
                continue
            pnl=Decimal(str(r["pnl"]))
            out.append({"title":pair_label(r["pair"]),"pair_label":pair_label(r["pair"]),
                        "pnl":pnl,"cost":staked,"claim":staked+pnl,
                        "settled_ms":int(r["finished_ms"])})
        return out

    def analytics(self, mode):
        rows=sorted([r for r in self.rounds if r["mode"]==mode],key=lambda r:r.get("finished_ms",0))
        payout=[]; equity=[]; cal={}
        cum=peak=0.0
        for r in rows:
            cum=round(cum+r["pnl"],2); peak=max(peak,cum)
            equity.append({"t":r.get("finished_ms"),"pnl":cum,"dd":round(peak-cum,2)})
            d=datetime.fromtimestamp(r.get("finished_ms",0)/1000,DHAKA).strftime("%Y-%m-%d")
            cal[d]=round(cal.get(d,0)+r["pnl"],2)
            for f in r.get("fills",[]):
                if f.get("payout"): payout.append({"t":r.get("finished_ms"),"pair":r["pair"],"payout":round(float(f["payout"]),4)})
        return {"payout":payout[-1200:],"equity":equity[-2000:],
                "max_dd":max([e["dd"] for e in equity],default=0),
                "calendar":[{"date":k,"pnl":v} for k,v in sorted(cal.items())[-366:]]}
    def bot_card_summary(self, range_key="1d", mode=None, now_ms=None):
        """Bot Trade result-card summary from the bot ledger ONLY.

        range_key: 1d/7d/30d/all, Dhaka calendar days (1d = today
        00:00 -> now), same ranges as Prediction PnL. mode: "live" or
        "paper"; None defaults to live if any live round exists, else
        paper. Paper and live are NEVER mixed in one total, and this
        never includes account-wide Prediction PnL.

        Returns a pnl_card-compatible summary: total PnL, cost = total
        staked (sum of filled step stakes), claim = total return
        (staked + PnL), wins/losses/count over rounds that staked,
        period bounds for the date-range title, and the mode used.
        """
        from decimal import Decimal
        from pnl import RANGE_LABELS, range_bounds_ms
        if range_key not in RANGE_LABELS:
            range_key = "1d"
        if mode not in ("live", "paper"):
            mode = ("live" if any(r["mode"] == "live" for r in self.rounds)
                    else "paper")
        now_ms = now_ms or int(time.time() * 1000)
        cutoff, end_excl = range_bounds_ms(range_key, now_ms)
        with self.lock:
            rows = [r for r in self.rounds
                    if r["mode"] == mode
                    and r.get("finished_ms", 0) >= cutoff
                    and (end_excl is None
                         or r.get("finished_ms", 0) < end_excl)]
        total = Decimal(0)
        staked = Decimal(0)
        wins = losses = count = 0
        for r in rows:
            round_staked = sum(
                (Decimal(str(f.get("stake", 0)))
                 for f in r.get("fills", [])), Decimal(0))
            if round_staked <= 0:
                continue  # unfilled round: nothing staked, not a result
            pnl = Decimal(str(r["pnl"]))
            total += pnl
            staked += round_staked
            count += 1
            if pnl > 0:
                wins += 1
            elif pnl < 0:
                losses += 1
        if range_key == "all":
            finished = [r["finished_ms"] for r in rows
                        if r.get("finished_ms")]
            period_start = min(finished) if finished else now_ms
        else:
            period_start = cutoff
        return {"range": range_key, "label": RANGE_LABELS[range_key],
                "mode": mode, "total": total, "cost": staked,
                "claim": staked + total, "wins": wins, "losses": losses,
                "count": count, "period_start_ms": period_start,
                "period_end_ms": (end_excl - 1 if end_excl else now_ms)}

    def health(self):
        """Read-only public health for GET /healthz (Muse checks).

        NO secrets, NO balances/PnL amounts, NO user ids, NO stakes.
        """
        with self.lock:
            now = time.time()
            def iso(epoch):
                return (None if epoch is None else
                        datetime.fromtimestamp(epoch, DHAKA).isoformat())
            return {
                "ok": True,
                "uptime_sec": int(now - self.started_at),
                "started_at": iso(self.started_at),
                "mode": self.mode,
                "running_modes": sorted(self.running_modes),
                "pairs_on": sorted(k for k in PAIRS if any(
                    self.pair_on(k, m) for m in ("live", "paper"))),
                "pairs_on_by_mode": {
                    m: sorted(k for k, v in
                              self._pairs_on_by_mode[m].items() if v)
                    for m in ("live", "paper")},
                "last_tick_at": iso(self.last_tick_at),
                "last_tick_age_sec": (
                    None if self.last_tick_at is None
                    else int(now - self.last_tick_at)),
                "feed_source": dict(self.feed_source),
                "last_errors": self.error_alerter.recent_errors(),
                "last_advance": self.last_advance,
                "advance_by_pair": dict(self.advance_by_pair),
                "entry_decisions": list(
                    reversed(self.entry_decisions[-100:])),
                "tick_duration_ms": self.tick_duration_ms,
                "tick_max_ms": self.tick_max_ms,
                "last_market_debug": self.last_market_debug,
                "pending_verify": [
                    {"pair": r["pair"],
                     "step": r["round"].get("step"),
                     "attempts": r.get("attempts"),
                     "age_sec": int(now - (r.get("placed_ms")
                                           or 0) / 1000)}
                    for r in self.pending_verify.values()],
                "ledger_corrections": len(self.ledger_corrections),
                "active_rounds": [
                    {"pair": r.get("pair"), "step": r.get("step"),
                     "state": r.get("state"), "mode": r.get("mode"),
                     "restored": bool(r.get("restored"))}
                    for r in self._all_active()],
                "pending_notifications":
                    len(self.pending_notifications),
                "feed_stale": dict(self.feed_stale),
                "past_markets": self._past_health(),
                "state_file": self.state_file,
                "state_persistent": bool(
                    os.environ.get("RAILWAY_VOLUME_MOUNT_PATH"))
                    or self.state_file.startswith("/data/"),
            }

    def _run_state(self, pair, now_ms, mode=None):
        """Live run counter for one pair (Bot tab card).

        Honest states only: OFF pairs and stopped/syncing pairs
        never show a stale count as if it were live.
        """
        cfg = PAIRS[pair]
        mode = mode or self._ctx_mode
        ctx = self._contexts[mode]
        m = ctx["machines"][pair]
        base = {"run_colour": m.run_colour,
                "run_count": m.run_count, "n": cfg["n"],
                "cooldown": m.cooldown_colour is not None,
                "next_direction": None}
        if not self.pair_on(pair, mode):
            return {**base, "state": "off", "label": "Off"}
        if not pair_market_open(pair, now_ms) \
                and pair not in ctx["active"]:
            return {**base, "state": "market_closed",
                    "label": "Market closed"}
        if mode not in self.running_modes:
            return {**base, "state": "stopped", "label": "Stopped"}
        if pair in ctx["needs_sync"]:
            return {**base, "state": "syncing", "label": "Syncing"}
        colour = m.run_colour
        if pair in ctx["active"] or m.in_round:
            label = (f"{m.run_count} {colour} · in trade"
                     if colour else "In trade")
            return {**base, "state": "in_trade", "label": label}
        if m.cooldown_colour is not None:
            label = (f"{m.run_count} {colour} · cooldown"
                     if colour else "Cooldown")
            return {**base, "state": "cooldown", "label": label}
        if colour and m.run_count:
            nxt = "Down" if colour == "green" else "Up"
            return {**base, "state": "watching",
                    "next_direction": nxt,
                    "label": f"{m.run_count} {colour} · next {nxt}"}
        return {**base, "state": "watching", "label": "Watching"}

    def _open_trades(self, now_ms):
        """Open bot rounds for the Bot tab live view.

        Filled rounds awaiting settlement carry stake/payout and
        winning/losing from the current candle colour vs entry
        direction (None until the trade candle is running and a
        current candle for it is known). Entry-pending rounds
        carry live_payout: the latest quoted payout from the 2s
        retry checks (Sifat 2026-12-21), None before any quote.
        Paper/live tagged,
        never mixed into one total.
        """
        out = []
        for rnd in self._all_active():
            pair = rnd["pair"]
            if rnd["state"] not in ("awaiting_settle",
                                    "awaiting_entry",
                                    "awaiting_verify"):
                continue
            cfg = PAIRS[pair]
            settle_ms = rnd["candle_start_ms"] + cfg["tf_sec"] * 1000
            # Stake/payout ONLY for the current step's verified
            # fill (2026-12-18: step-2 pending showed step 1's
            # "$1.00 @ 2.09x" from fills[-1]).
            fill = next(
                (f for f in rnd.get("fills", [])
                 if f.get("step") == rnd["step"]), None)
            if rnd["state"] != "awaiting_settle":
                fill = None
            elapsed = (now_ms - rnd["candle_start_ms"]) / 1000.0
            cutoff = NORMAL_ENTRY_CUTOFF_SEC.get(cfg["tf_sec"], 0)
            window_ended = (
                rnd["state"] == "awaiting_entry"
                and elapsed > cfg["retry_sec"] - cutoff)
            if rnd["state"] == "awaiting_verify":
                label = "Verifying fill"
            elif window_ended:
                label = ("Step 2 unfilled" if rnd["step"] == 2
                         else "Unfilled")
            elif rnd["state"] == "awaiting_entry":
                label = "Entry pending"
            else:
                label = None  # winning/losing/checking in app
            unfilled_reason = None
            if window_ended:
                unfilled_reason = rnd.get("unfilled_reason")
                if not unfilled_reason and rnd.get("last_payout"):
                    unfilled_reason = entry_block_reason(
                        pair, min(elapsed, cfg["retry_sec"]),
                        rnd["last_payout"],
                        settings=self.pair_settings_for(pair)) or (
                        f"payout {rnd['last_payout']:.2f}x, "
                        "entry window passed")
                unfilled_reason = (
                    unfilled_reason
                    or "entry window passed without fill")
            winning = None
            if rnd["state"] == "awaiting_settle" \
                    and now_ms >= rnd["candle_start_ms"]:
                cur = self._current_candles.get(pair)
                if cur and cur.get("start_ms") == \
                        rnd["candle_start_ms"] \
                        and cur.get("open_px"):
                    colour = candle_colour(cur["open_px"],
                                           cur["close_px"])
                    winning = (rnd["direction"] == "UP") == \
                        (colour == "green")
            out.append({
                "pair": pair, "label": pair_label(pair),
                "direction": rnd["direction"],
                "step": rnd["step"], "state": rnd["state"],
                "mode": rnd["mode"],
                "advance": bool(rnd.get("advance")
                                or rnd.get("step2_advance")),
                "stake": fill["stake"] if fill else None,
                "payout": fill["payout"] if fill else None,
                "live_payout": (
                    round(rnd["last_payout"], 4)
                    if rnd["state"] == "awaiting_entry"
                    and not window_ended
                    and rnd.get("last_payout") else None),
                "display_label": label,
                "entry_window_ended": window_ended,
                "unfilled_reason": unfilled_reason,
                "candle_start_ms": rnd["candle_start_ms"],
                "settle_at_ms": settle_ms,
                "tf_sec": cfg["tf_sec"],
                "countdown_sec": max(
                    0, int((settle_ms - now_ms) / 1000)),
                "winning": winning,
            })
        out.sort(key=lambda r: r["settle_at_ms"])
        return out

    def advance_history(self):
        """Per-pair advance payout history for the app (2026-12-22).

        From the persisted decision log: every advance decision
        with a next-candle payout, newest first, plus summary.
        """
        out = {}
        for pair in PAIRS:
            rows = [d for d in self.entry_decisions
                    if d.get("pair") == pair
                    and d.get("kind") == "advance"
                    and d.get("next_payout")]
            payouts = [d["next_payout"] for d in rows]
            out[pair] = {
                "count": len(rows),
                "min": round(min(payouts), 4) if payouts else None,
                "max": round(max(payouts), 4) if payouts else None,
                "avg": (round(sum(payouts) / len(payouts), 4)
                        if payouts else None),
                "recent": [{
                    "at": d.get("at"), "step": d.get("step"),
                    "direction": d.get("direction"),
                    "payout": d.get("next_payout"),
                    "decision": d.get("decision"),
                    "reason": d.get("reason"),
                } for d in reversed(rows[-10:])],
            }
        return out

    def miss_report(self, limit=30, mode=None):
        """Missed entries skipped because of payout only.

        Sifat 2026-12-23: liquidity/error misses are not shown;
        only payout/band skips, newest first.
        """
        rows = []
        for r in self.rounds:
            if mode and r.get("mode")!=mode: continue
            if r.get("result") in ("UNFILLED", "STEP2_UNFILLED") \
                    and "payout" in str(r.get("reason") or "").lower():
                rows.append({
                    "at_ms": r.get("finished_ms"),
                    "pair": r.get("pair"),
                    "label": pair_label(r["pair"])
                    if r.get("pair") in PAIRS else r.get("pair"),
                    "direction": r.get("direction"),
                    "kind": "round",
                    "reason": r.get("reason")
                    or "entry window passed without fill",
                    "payout": r.get("last_payout"),
                    "miss_pnl": r.get("miss_pnl"),
                })
        for d in self.entry_decisions:
            if mode and d.get("mode")!=mode: continue
            if d.get("decision") == "entry_skipped" \
                    and d.get("fill_result") == "unfilled" \
                    and "payout" in str(d.get("reason") or "").lower():
                rows.append({
                    "at": d.get("at"),
                    "pair": d.get("pair"),
                    "label": pair_label(d["pair"])
                    if d.get("pair") in PAIRS else d.get("pair"),
                    "direction": d.get("direction"),
                    "kind": d.get("kind"),
                    "step": d.get("step"),
                    "reason": d.get("reason"),
                    "payout": d.get("next_payout")
                    or d.get("payout"),
                })
        rows.sort(key=lambda r: str(r.get("at") or r.get("at_ms") or ""),
                  reverse=True)
        return rows[:limit]

    def backup_export(self):
        """Settings + ledger backup (2026-12-22). No secrets."""
        with self.lock:
            return {
                "exported_at": datetime.now(DHAKA).isoformat(),
                "pairs_on": dict(self.pairs_on),
                "pairs_on_by_mode": {
                    m: dict(v) for m, v in
                    self._pairs_on_by_mode.items()},
                "pair_stakes": {
                    k: {"step1": v[1], "step2": v[2]}
                    for k, v in self.pair_stakes.items()},
                "pair_settings": {
                    k: self.pair_settings_for(k) for k in PAIRS},
                "settings": dict(self.settings),
                "paper_balance": self.paper_balance,
                "live_balance": self.live_balance,
                "rounds": list(self.rounds),
                "entry_decisions": list(self.entry_decisions),
            }

    # Known paper Drawdown estimates (2026 backtests @1.91x) for
    # Capital planner suggestions only — never auto-applied.
    _PLAN_DD = {"BTC15":31.64,"ETH":48.10,"BTC5M7":25.33,"ETH5M7":20.41,
                "ETH5":19.70,"BTC1H":71.42,"ETH1H":74.90,"BTC1H6":6.0,
                "ETH1H6":22.18,"NVDA15N3":49.26,"NVDA15":12.52,
                "BTC5M4":60.0,"ETH5M4":40.0,"ETH3":45.0}
    def observation(self):
        """Observation tab data (2026-12-26): comparison, survival,
        miss/advance/payout/fill quality, balance curve, regime,
        capital planner, feed disagreement. Read-only; planner is
        suggestion only and never changes pairs/stakes."""
        def fills(mode):
            out=[]
            for r in self.rounds:
                if r.get("mode")!=mode: continue
                for f in r.get("fills",[]):
                    if f.get("payout"): out.append((r,f))
            return out
        def avg(vals):
            vals=[v for v in vals if v]
            return round(sum(vals)/len(vals),4) if vals else None
        comp={}
        for mode in ("live","paper"):
            fl=fills(mode); bp=self.bot_pnl(mode)
            comp[mode]={"pnl_today":bp["windows"]["today"],
                        "pnl_all":bp["windows"]["all"],
                        "rounds":bp["rounds"],"wins":bp["wins"],
                        "losses":bp["losses"],"fills":len(fl),
                        "avg_payout":avg([float(f["payout"]) for _,f in fl])}
        # Payout quality from fills; fill quality from each
        # round/step's FINAL outcome in the ledger (both modes
        # split). Entry-decision retries are attempts, not final
        # misses: a step that misses the band/liquidity several
        # times and then fills is one filled step, and only a
        # settled UNFILLED / STEP2_UNFILLED round is one final
        # unfilled step (Sifat Dec30 — attempt counting showed
        # 47.1% while most steps eventually filled).
        quality={}
        for mode in ("live","paper"):
            fl=fills(mode)
            mode_rounds=[r for r in self.rounds
                         if r.get("mode")==mode]
            filled=sum(
                len({f.get("step") for f in r.get("fills",[])
                     if f.get("step") in (1,2)})
                or (1 if r.get("fills") else 0)
                for r in mode_rounds)
            unfilled=sum(1 for r in mode_rounds
                         if r.get("result") in
                         ("UNFILLED","STEP2_UNFILLED"))
            adv=[float(f["payout"]) for r,f in fl if r.get("advance") or f.get("advance")]
            nor=[float(f["payout"]) for r,f in fl if not (r.get("advance") or f.get("advance"))]
            s1=[float(f["payout"]) for _,f in fl if f.get("step")==1]
            s2=[float(f["payout"]) for _,f in fl if f.get("step")==2]
            quality[mode]={
              "avg_payout":avg([float(f["payout"]) for _,f in fl]),
              "advance_avg":avg(adv),"advance_fills":len(adv),
              "normal_avg":avg(nor),"normal_fills":len(nor),
              "step1_avg":avg(s1),"step2_avg":avg(s2),
              "filled":filled,"unfilled":unfilled,
              "filled_steps":filled,"unfilled_steps":unfilled,
              "final_steps":filled+unfilled,
              "fill_rate":round(100*filled/(filled+unfilled),1) if filled+unfilled else None}
        # advance report
        adv_dec=[d for d in self.entry_decisions if d.get("kind")=="advance"]
        advance={"decisions":len(adv_dec),
                 "fired":sum(1 for d in adv_dec if d.get("decision")=="fired"),
                 "skipped":sum(1 for d in adv_dec if d.get("decision")!="fired"),
                 "avg_quote":avg([d.get("next_payout") for d in adv_dec if d.get("next_payout")]),
                 "by_pair":{}}
        for pair in PAIRS:
            rows=[d for d in adv_dec if d.get("pair")==pair]
            if rows:
                advance["by_pair"][pair]={
                  "decisions":len(rows),
                  "fired":sum(1 for d in rows if d.get("decision")=="fired"),
                  "avg_quote":avg([d.get("next_payout") for d in rows if d.get("next_payout")]),
                  "floor_step1":self.pair_settings_for(pair).get("advance_step1_min"),
                  "floor_step2":self.pair_settings_for(pair).get("advance_step2_min")}
        # miss score: payout misses + reason buckets (would-win unscored
        # in ledger, labelled honestly in UI)
        misses=self.miss_report(50)
        reasons={}
        for d in self.entry_decisions:
            if d.get("fill_result")=="unfilled":
                r=str(d.get("reason") or "unknown").lower()
                key=("payout" if "payout" in r else
                     "liquidity" if "liquid" in r or "-9000" in r else
                     "balance" if "balance" in r else "other")
                reasons[key]=reasons.get(key,0)+1
        def miss_pnl_summary(rows):
            scored=[r["miss_pnl"] for r in rows
                    if r.get("miss_pnl") is not None]
            return {"miss_pnl_total":round(sum(scored),2),
                    "miss_profit_total":round(
                        sum(x for x in scored if x>0),2),
                    "miss_loss_total":round(
                        sum(x for x in scored if x<0),2),
                    "miss_scored":len(scored),
                    "miss_unscored":len(rows)-len(scored)}
        miss_score={"payout_misses":len(misses),"reasons":reasons,
                    "recent":misses[:10],
                    **miss_pnl_summary(
                        [r for r in self.rounds if r.get("result")
                         in ("UNFILLED","STEP2_UNFILLED")])}
        # survival: demo balance vs observed DD + open risk
        open_risk=round(sum(self.pair_stakes[r["pair"]][1]+self.pair_stakes[r["pair"]][2]
                            for r in self._all_active() if r.get("pair") in self.pair_stakes),2)
        dd_demo=self.analytics("paper")["max_dd"]; dd_live=self.analytics("live")["max_dd"]
        bal=round(self.paper_balance,2)
        buffer=round(bal-dd_demo-open_risk,2)
        survival={"demo_balance":bal,"demo_max_dd":dd_demo,
                  "live_max_dd":dd_live,"open_risk":open_risk,
                  "buffer":buffer,
                  "status":("Safe" if buffer>bal*0.4 else
                            "Watch" if buffer>0 else "Danger"),
                  "pairs_on":sum(1 for v in self._pairs_on_by_mode["paper"].values() if v)}
        # regime: aligned run colours + recent STOP rate
        colours=[]
        for mode in ("paper","live"):
            ctx=self._contexts[mode]
            for pair,m in ctx["machines"].items():
                if self.pair_on(pair, mode) and m.run_colour and m.run_count>=2:
                    colours.append(m.run_colour)
        green=colours.count("green"); red=colours.count("red")
        recent=[r for r in self.rounds[-30:] if r.get("fills")]
        stops=sum(1 for r in recent if r.get("pnl",0)<=-2.99)
        regime={"label":("Trending" if max(green,red)>=4 and abs(green-red)>=3
                         else "Sideways" if colours else "Calm"),
                "green_runs":green,"red_runs":red,
                "recent_rounds":len(recent),"recent_stops":stops}
        # feed disagreement: spot-fallback / stale pairs
        feed_alerts=[{"pair":k,"label":pair_label(k),"source":v,
                      "stale":bool(self.feed_stale.get(k))}
                     for k,v in self.feed_source.items()
                     if v!="binance-past" or self.feed_stale.get(k)]
        # capital planner: suggestion only, by balance tiers
        def plan(balance, mode="paper"):
            ranked=sorted(PAIRS,key=lambda k:self._PLAN_DD.get(k,60))
            chosen=[]; used=0.0
            for k in ranked:
                dd=self._PLAN_DD.get(k,60)
                if used+dd*0.55 <= balance*0.85 and len(chosen)<6:
                    chosen.append({"pair":k,"label":pair_label(k),
                                   "est_dd":dd,"on":bool(self.pair_on(k, mode))})
                    used+=dd*0.55
            return {"balance":balance,"suggested":chosen,
                    "est_combined_dd":round(used,2)}
        planner={"demo":plan(bal),"tiers":[plan(x) for x in (50,100,200)]}
        by_mode={}
        for mode in ("live","paper"):
            advd=[d for d in self.entry_decisions if d.get("kind")=="advance" and d.get("mode")==mode]
            advm={"decisions":len(advd),"fired":sum(1 for d in advd if d.get("decision")=="fired"),
                  "skipped":sum(1 for d in advd if d.get("decision")!="fired"),
                  "avg_quote":avg([d.get("next_payout") for d in advd if d.get("next_payout")]),"by_pair":{}}
            for pair in PAIRS:
                rows=[d for d in advd if d.get("pair")==pair]
                if rows: advm["by_pair"][pair]={"decisions":len(rows),"fired":sum(1 for d in rows if d.get("decision")=="fired"),"avg_quote":avg([d.get("next_payout") for d in rows if d.get("next_payout")]),"floor_step1":self.pair_settings_for(pair).get("advance_step1_min"),"floor_step2":self.pair_settings_for(pair).get("advance_step2_min")}
            mm=self.miss_report(50,mode); rr={}
            for d in self.entry_decisions:
                if d.get("mode")==mode and d.get("fill_result")=="unfilled":
                    r=str(d.get("reason") or "unknown").lower();k=("payout" if "payout" in r else "liquidity" if "liquid" in r or "-9000" in r else "balance" if "balance" in r else "other");rr[k]=rr.get(k,0)+1
            ctx=self._contexts[mode]; cols=[m.run_colour for pair,m in ctx["machines"].items() if self.pair_on(pair, mode) and m.run_colour and m.run_count>=2]
            rec=[r for r in self.rounds if r.get("mode")==mode and r.get("fills")][-30:]
            dd=self.analytics(mode)["max_dd"]; mbal=bal if mode=="paper" else round(self.live_balance,2)
            buf=round(mbal-dd-open_risk,2)
            by_mode[mode]={"advance":advm,"miss_score":{"payout_misses":len(mm),"reasons":rr,"recent":mm[:10],**miss_pnl_summary([r for r in self.rounds if r.get("mode")==mode and r.get("result") in ("UNFILLED","STEP2_UNFILLED")])},
              "miss_report":mm,"planner":plan(mbal, mode),
              "survival":{"balance":mbal,"demo_balance":bal,"max_dd":dd,"open_risk":open_risk,"buffer":buf,"status":("Safe" if buf>mbal*0.4 else "Watch" if buf>0 else "Danger"),"pairs_on":sum(1 for v in self._pairs_on_by_mode[mode].values() if v)},
              "regime":{"label":("Trending" if max(cols.count("green"),cols.count("red"))>=4 and abs(cols.count("green")-cols.count("red"))>=3 else "Sideways" if cols else "Calm"),"green_runs":cols.count("green"),"red_runs":cols.count("red"),"recent_rounds":len(rec),"recent_stops":sum(1 for r in rec if r.get("pnl",0)<=-2.99)}}
        # Dec28 notes: heatmap / advance saved / insight (suggestion
        # only, recomputed from ledger+decisions on every status call,
        # never changes pairs/stakes/settings)
        for mode in ("live","paper"):
            rows=[r for r in self.rounds if r.get("mode")==mode]
            heat=[{"hour":h,"pnl":0.0,"rounds":0,"wins":0} for h in range(24)]
            for r in rows:
                if not r.get("finished_ms"): continue
                h=datetime.fromtimestamp(r["finished_ms"]/1000,DHAKA).hour
                heat[h]["pnl"]=round(heat[h]["pnl"]+float(r.get("pnl",0)),2)
                heat[h]["rounds"]+=1
                if r.get("pnl",0)>0: heat[h]["wins"]+=1
            adv_rounds=[r for r in rows if r.get("advance") or r.get("step2_advance")
                        or any(f.get("advance") for f in r.get("fills",[]))]
            s2=[r for r in rows if any(f.get("step")==2 and f.get("advance")
                                       for f in r.get("fills",[]))]
            # vs step-2 lock (-step1 stake) counterfactual, labelled est.
            saved=round(sum(float(r.get("pnl",0))+
                            float((r.get("fills") or [{}])[0].get("stake",1))
                            for r in s2),2)
            dec=[d for d in self.entry_decisions if d.get("mode")==mode]
            liq={}
            for d in dec:
                if d.get("fill_result")!="unfilled": continue
                rs=str(d.get("reason") or "").lower()
                if "liquid" in rs or "-9000" in rs:
                    liq[d.get("pair")]=liq.get(d.get("pair"),0)+1
            q=quality[mode]; fr=q["fill_rate"]
            grade=("—" if fr is None else "A" if fr>=92 else "B" if fr>=85
                   else "C" if fr>=75 else "D")
            mbal=bal if mode=="paper" else round(self.live_balance,2)
            stake_sug=[]
            for k in PAIRS:
                pr=[r for r in rows if r.get("pair")==k]
                if not pr and not self.pair_on(k, mode): continue
                pnl=round(sum(float(r.get("pnl",0)) for r in pr),2)
                wr=round(100*sum(1 for r in pr if r.get("pnl",0)>0)/len(pr),1) if pr else None
                cur=self.pair_stakes[k]
                if len(pr)<8: act,why="Keep","too few rounds"
                elif pnl<0 or (wr is not None and wr<72): act,why="Reduce / OFF?","negative or low win rate"
                elif pnl>5 and wr>=82 and mbal>=80: act,why="Can raise slowly","profitable, balance supports"
                else: act,why="Keep","stable"
                stake_sug.append({"pair":k,"label":pair_label(k),
                    "current":[cur[1],cur[2]],"pnl":pnl,"rounds":len(pr),
                    "win_rate":wr,"action":act,"why":why,
                    "on":bool(self.pair_on(k, mode))})
            scored=[x for x in heat if x["rounds"]>=3]
            best=max(scored,key=lambda x:x["pnl"],default=None)
            worst=min(scored,key=lambda x:x["pnl"],default=None)
            # ledger backtest: actual vs flat 1.91x on filled legs
            flat=0.0; actual=0.0
            for r in rows:
                actual+=float(r.get("pnl",0))
                legs=r.get("fills",[])
                if r.get("pnl",0)>0 and legs:
                    win_leg=legs[-1]
                    flat+=round(float(win_leg.get("stake",1))*0.91
                                -sum(float(f.get("stake",0)) for f in legs[:-1]),2)
                else:
                    flat+=float(r.get("pnl",0))
            # Dec30 notes: Advance on/off per timeframe, advance
            # floor and weak-filter suggestions. All maths stays
            # internal (ledger + decisions); UI shows only the
            # suggestion. Nothing here changes any setting.
            adv_sug=[]; floor_sug=[]
            for tf,tf_label in ((300,"5m"),(900,"15m"),(3600,"1H")):
                pairs_tf=[k for k,c in PAIRS.items()
                          if c["tf_sec"]==tf]
                trows=[r for r in rows if r.get("pair") in pairs_tf]
                tadv=[r for r in trows if r.get("advance")
                      or r.get("step2_advance")
                      or any(f.get("advance")
                             for f in r.get("fills",[]))]
                ts2=[r for r in trows
                     if any(f.get("step")==2 and f.get("advance")
                            for f in r.get("fills",[]))]
                tsaved=sum(float(r.get("pnl",0))+
                           float((r.get("fills") or [{}])[0]
                                 .get("stake",1)) for r in ts2)
                adv_pay=[float(f["payout"]) for r in trows
                         for f in r.get("fills",[])
                         if f.get("advance") and f.get("payout")]
                nor_pay=[float(f["payout"]) for r in trows
                         for f in r.get("fills",[])
                         if not f.get("advance") and f.get("payout")]
                # payout drag: advance wins paid less than normal avg
                drag=0.0
                if adv_pay and nor_pay:
                    gap=max(0.0,avg(nor_pay)-avg(adv_pay))
                    drag=sum(float(f.get("stake",1))*gap
                             for r in tadv if r.get("pnl",0)>0
                             for f in r.get("fills",[])
                             if f.get("advance"))
                net=tsaved-drag
                adv_pnl=sum(float(r.get("pnl",0)) for r in tadv)
                locks=[r for r in trows
                       if r.get("result")=="STEP2_UNFILLED"]
                cur_on=bool(self.settings.get(
                    ADVANCE_SETTING_KEYS[tf]))
                if cur_on:
                    # Sifat Dec30: never suggest OFF on a small
                    # sample; need 100+ advance rounds first.
                    if len(tadv)<100:
                        sug=(f"Collecting data — Keep ON "
                             f"({len(tadv)}/100)")
                    elif net<-5 and adv_pnl<0:
                        sug="Consider turning OFF"
                    else:
                        sug="Keep ON"
                else:
                    sug=(f"Consider turning ON ({len(locks)} locks)"
                         if len(locks)>=3 else "Keep OFF")
                adv_sug.append({"tf":tf_label,"on":cur_on,
                                "advance_rounds":len(tadv),
                                "suggestion":sug})
                tdec=[d for d in dec if d.get("pair") in pairs_tf
                      and d.get("kind")=="advance"]
                near2=[d for d in tdec if d.get("step")==2
                       and d.get("next_payout")
                       and 1.75<=float(d["next_payout"])
                       <self.pair_settings_for(
                           d["pair"])["advance_step2_min"]]
                near1=[float(d["next_payout"]) for d in tdec
                       if d.get("step")==1 and d.get("next_payout")
                       and 0<self.pair_settings_for(
                           d["pair"])["advance_step1_min"]
                       -float(d["next_payout"])<=0.10]
                would_win=sum(1 for r in trows
                              if r.get("result") in
                              ("UNFILLED","STEP2_UNFILLED")
                              and (r.get("miss_pnl") or 0)>0)
                # Thresholds sized per suggestion type (Dec30):
                # floor moves need less data than Advance OFF
                # (100) because the quote/lock mechanism is
                # direct, but never act on a single event.
                if len(near2)>=3 and len(locks)>=2:
                    fsug="Lower step 2 floor to 1.75x"
                elif len(near1)>=8 and would_win>=4:
                    med=sorted(near1)[len(near1)//2]
                    fsug=(f"Consider step 1 floor "
                          f"{max(1.75,round(med,2)):.2f}x")
                elif (len(tadv)>=30 and adv_pay
                      and avg(adv_pay)<1.80 and adv_pnl<-5):
                    fsug="Consider raising floor"
                elif near2 or locks:
                    fsug=(f"Collecting data — Keep floors "
                          f"({len(near2)}/3 quotes, "
                          f"{len(locks)}/2 locks)")
                else:
                    fsug="Keep floors"
                floor_sug.append({"tf":tf_label,"suggestion":fsug})
            filter_sug=[]
            for k in WEAK_SIGNAL_FILTER:
                cur=bool(self.pair_settings_for(k)
                         ["weak_filter_enabled"])
                # No counterfactual outcome is stored for skipped
                # signals, so never suggest OFF on guesswork: the
                # filter is backtest-proven; only flag it if off.
                filter_sug.append({
                    "pair":k,"label":pair_label(k),"on":cur,
                    "suggestion":("Keep ON" if cur
                                  else "Consider turning ON")})
            # Miss step-2 $1 try suggestion (Sifat Dec30):
            # judged only on filled miss-step2 rounds in this
            # mode's ledger; 20 filled rounds before an OFF
            # suggestion (per-type threshold, not one big rule).
            ms_rows=[r for r in rows if r.get("miss_step2")
                     and any(f.get("step")==2
                             for f in r.get("fills",[]))]
            ms_pnl=round(sum(float(r.get("pnl",0))
                             for r in ms_rows),2)
            ms_on=bool(self.settings.get("miss_step2_try",True))
            if len(ms_rows)<20:
                ms_sug=(f"Collecting data — Keep "
                        f"{'ON' if ms_on else 'OFF'} "
                        f"({len(ms_rows)}/20)")
            elif ms_pnl<0:
                ms_sug=("Consider turning OFF" if ms_on
                        else "Keep OFF")
            else:
                ms_sug=("Keep ON" if ms_on
                        else "Consider turning ON")
            miss_step2_sug={"on":ms_on,"rounds":len(ms_rows),
                            "pnl":ms_pnl,"suggestion":ms_sug}
            # Per-pair Drawdown from this mode's own trade
            # history (ledger rounds only, chronological;
            # Sifat Dec30: not backtest/paper estimates).
            pair_dd=[]
            for k in PAIRS:
                pr=sorted([r for r in rows if r.get("pair")==k],
                          key=lambda r:r.get("finished_ms") or 0)
                if not pr and not self.pair_on(k,mode): continue
                cum=peak=mdd=0.0
                for r in pr:
                    cum=round(cum+float(r.get("pnl",0)),2)
                    peak=max(peak,cum); mdd=max(mdd,peak-cum)
                pair_dd.append({"pair":k,"label":pair_label(k),
                    "rounds":len(pr),"pnl":round(cum,2),
                    "max_drawdown":round(mdd,2),
                    "current_drawdown":round(peak-cum,2),
                    "on":bool(self.pair_on(k,mode))})
            pair_dd.sort(key=lambda x:-x["max_drawdown"])
            by_mode[mode].update({
              "pair_drawdown":pair_dd,
              "hour_heatmap":heat,
              "advance_saved":{"advance_rounds":len(adv_rounds),
                "step2_advance_rounds":len(s2),
                "est_saved_vs_lock":saved,
                "advance_pnl":round(sum(float(r.get("pnl",0)) for r in adv_rounds),2)},
              "insight":{"fill_grade":grade,"fill_rate":fr,
                "liquidity":[{"pair":k,"label":pair_label(k),"misses":v}
                             for k,v in sorted(liq.items(),key=lambda x:-x[1])],
                "stake_suggestions":stake_sug,
                "advance_suggestions":adv_sug,
                "advance_floor_suggestions":floor_sug,
                "filter_suggestions":filter_sug,
                "miss_step2_suggestion":miss_step2_sug,
                "best_hour":best,"worst_hour":worst,
                "backtest":{"actual_pnl":round(actual,2),
                            "flat_191_pnl":round(flat,2),
                            "rounds":len(rows)}}})
        schedule=[{"pair":k,"label":pair_label(k),
                   "on":any(self.pair_on(k,m) for m in ("live","paper")),
                   "live_on":self.pair_on(k,"live"),
                   "demo_on":self.pair_on(k,"paper"),
                   "window":("17:00–03:00 Dhaka · US days" if k.startswith("NVDA") else "All day · suggestion only")} for k in PAIRS if any(self.pair_on(k,m) for m in ("live","paper"))]
        return {"compare":comp,"quality":quality,"advance":advance,"by_mode":by_mode,"schedule":schedule,
                "miss_score":miss_score,"survival":survival,
                "regime":regime,"feed_alerts":feed_alerts,
                "planner":planner}

    def status(self, now_ms=None):
        now_ms = now_ms or int(time.time() * 1000)
        with self.lock:
            return {
                "mode": self.mode,
                "running_modes": sorted(self.running_modes),
                "status_label": {"stopped": "Stopped",
                                 "paper": "Demo Running",
                                 "live": "Live Running",
                                 "both": "Live + Demo Running"}[self.mode],
                "live_available": self.live_available(),
                "pairs_on": dict(self.pairs_on),
                "pairs_on_by_mode": {
                    m: dict(v) for m, v in
                    self._pairs_on_by_mode.items()},
                "pair_stakes": {
                    k: {"step1": v[1], "step2": v[2],
                        "max_loss": round(v[1] + v[2], 2)}
                    for k, v in self.pair_stakes.items()},
                "pair_settings": {
                    k: dict(self.pair_settings_for(k),
                            advance_effective=
                            self.advance_enabled_for(k),
                            custom=bool(self.pair_settings.get(k)))
                    for k in PAIRS},
                "pairs_meta": {
                    k: {"label": pair_label(k), "asset": c["asset"],
                        "tf_sec": c["tf_sec"], "n": c["n"],
                        "band": [self.pair_settings_for(k)["band_min"],
                                 self.pair_settings_for(k)["band_max"]],
                        "early_min_payout": c.get("early_min_payout", 2.0),
                        "retry_sec": c["retry_sec"],
                        "early_sec": c["early_sec"]}
                    for k, c in PAIRS.items()},
                "paper_balance": round(self.paper_balance, 2),
                "live_balance": round(self.live_balance, 2),
                "bot_pnl_paper": self.bot_pnl("paper"),
                "bot_pnl_live": self.bot_pnl("live"),
                "active": [{"pair": r["pair"], "direction": r["direction"],
                            "step": r["step"], "state": r["state"],
                            "mode": r["mode"],
                            "advance": bool(r.get("advance")
                                            or r.get("step2_advance"))}
                           for r in self._all_active()],
                "run_state": {k: self._run_state(
                    k, now_ms,
                    "live" if "live" in self.running_modes
                    else "paper") for k in PAIRS},
                "run_state_live": {k: self._run_state(
                    k, now_ms, "live") for k in PAIRS},
                "run_state_paper": {k: self._run_state(
                    k, now_ms, "paper") for k in PAIRS},
                "open_trades": self._open_trades(now_ms),
                "recent_rounds": list(reversed(self.rounds[-10:])),
                "analytics_paper": self.analytics("paper"),
                "analytics_live": self.analytics("live"),
                "advance_history": self.advance_history(),
                "miss_report": self.miss_report(),
                "observation": self.observation(),
                "feed_stale": dict(self.feed_stale),
                "feed_source": dict(self.feed_source),
                "last_error": self.last_error,
                "settings": dict(self.settings),
                "demo": self.demo,
            }
