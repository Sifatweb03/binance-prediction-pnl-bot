"""Group settled positions into per-pair PnL for 1d / 7d / 30d / all."""
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

DHAKA = ZoneInfo("Asia/Dhaka")
# Calendar days in Dhaka time, including today:
# 1d = today 00:00 -> now, 7d = (today-6) 00:00 -> now, etc.
RANGES = {"1d": 1, "yesterday": 1, "7d": 7, "30d": 30, "all": None}
RANGE_LABELS = {"1d": "Today", "yesterday": "Yesterday",
                "7d": "Last 7 days", "30d": "Last 30 days",
                "all": "All time"}


def custom_range_bounds(range_key):
    """Parse custom:YYYY-MM-DD:YYYY-MM-DD (Dhaka calendar days,
    both ends included) -> (start_ms, end_exclusive_ms, label).
    Returns None when the key is not a valid custom range."""
    parts = str(range_key or "").split(":")
    if len(parts) != 3 or parts[0] != "custom":
        return None
    try:
        d1 = datetime.strptime(parts[1], "%Y-%m-%d").date()
        d2 = datetime.strptime(parts[2], "%Y-%m-%d").date()
    except ValueError:
        return None
    if d2 < d1:
        d1, d2 = d2, d1
    start = datetime(d1.year, d1.month, d1.day, tzinfo=DHAKA)
    end = datetime(d2.year, d2.month, d2.day, tzinfo=DHAKA) \
        + timedelta(days=1)
    label = (start.strftime("%b ") + str(d1.day) + " – "
             + end.strftime("%b ")
             + str((end - timedelta(days=1)).day)
             + ("" if d1.year == d2.year
                else f" {d2.year}"))
    return (int(start.timestamp() * 1000),
            int(end.timestamp() * 1000), label)


def range_bounds_ms(range_key, now_ms):
    """(start_ms, end_ms_exclusive or None) for a Dhaka calendar range.

    1d = today 00:00 -> now; yesterday = yesterday 00:00 -> today
    00:00 (the full past day, nothing from today); 7d/30d include
    today; all = everything.
    """
    days = RANGES[range_key]
    if days is None:
        return 0, None
    now_dhaka = datetime.fromtimestamp(now_ms / 1000, DHAKA)
    today = now_dhaka.replace(hour=0, minute=0, second=0, microsecond=0)
    if range_key == "yesterday":
        start = today - timedelta(days=1)
        return int(start.timestamp() * 1000), int(today.timestamp() * 1000)
    start = today - timedelta(days=days - 1)
    return int(start.timestamp() * 1000), None


def range_cutoff_ms(range_key, now_ms):
    return range_bounds_ms(range_key, now_ms)[0]

# Clean pair names, one line per pair: "BTC 15m", "ETH 1H", "NVDA 15m".
# Binance titles look like "Bitcoin Up or Down - December 13,
# 2:00AM-2:15AM" or "Ethereum Up or Down - December 12, 4PM ET" —
# the asset full name + the time span in the title give the pair.
# Every market of the same pair/timeframe groups into ONE line, so
# Sifat can see which pairs he actually profits on.
_ASSET_NAMES = [  # full name (lowercase) -> ticker, longest first
    ("micron technology", "MU"), ("crude oil", "OIL"),
    ("binance coin", "BNB"), ("nvidia corporation", "NVDA"),
    ("nvidia", "NVDA"), ("bitcoin", "BTC"), ("ethereum", "ETH"),
    ("solana", "SOL"), ("ripple", "XRP"), ("dogecoin", "DOGE"),
    ("cardano", "ADA"), ("polkadot", "DOT"), ("chainlink", "LINK"),
    ("litecoin", "LTC"), ("avalanche", "AVAX"), ("polygon", "MATIC"),
    ("apple", "AAPL"), ("tesla", "TSLA"), ("microsoft", "MSFT"),
    ("amazon", "AMZN"), ("alphabet", "GOOGL"), ("google", "GOOGL"),
    ("meta platforms", "META"), ("meta", "META"),
    ("netflix", "NFLX"), ("broadcom", "AVGO"),
    ("advanced micro devices", "AMD"), ("intel", "INTC"),
    ("palantir", "PLTR"), ("coinbase", "COIN"),
    ("microstrategy", "MSTR"),
    ("berkshire hathaway", "BRK"), ("jpmorgan", "JPM"),
    ("walmart", "WMT"), ("costco", "COST"), ("disney", "DIS"),
    ("s&p 500", "SPX"), ("nasdaq", "NDX"), ("gold", "GOLD"),
    ("silver", "SILVER"), ("natural gas", "GAS"),
    ("micron", "MU"), ("oil", "OIL"),
]
_ASSETS = ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "DOT",
           "LINK", "LTC", "AVAX", "MATIC", "NVDA", "AAPL", "TSLA",
           "MSFT", "AMZN", "META", "GOOGL", "NFLX", "SPX", "NDX",
           "GOLD", "XAU", "MU", "OIL", "AVGO", "AMD", "INTC", "PLTR",
           "COIN", "MSTR", "JPM", "WMT", "COST", "DIS"]
_TF = re.compile(
    r"\b(5|15|30)\s*(?:m|min|mins|minute|minutes)\b"
    r"|\b(1|4)\s*(?:h|hr|hrs|hour|hours)\b"
    r"|\b(1)\s*(?:d|day)\b|\b(daily|hourly)\b", re.I)
# "2:00AM-2:15AM", "2AM-2:15", "11:45AM-12:00PM", "1:45PM-2"
_TIME_RANGE = re.compile(
    r"\b(\d{1,2})(?::(\d{2}))?\s*(AM|PM)\s*[-–—]\s*"
    r"(\d{1,2})(?::(\d{2}))?\s*(AM|PM)?", re.I)
# Single clock time with ET = hourly market ("December 12, 4PM ET").
_ET_TIME = re.compile(r"\b\d{1,2}(?::\d{2})?\s*(?:AM|PM)\s+ET\b", re.I)
_MONTHS = ("january|february|march|april|may|june|july|august|"
           "september|october|november|december|jan|feb|mar|apr|jun|"
           "jul|aug|sep|sept|oct|nov|dec")
_DATE = re.compile(rf"\b(?:{_MONTHS})\.?\s+\d{{1,2}}\b|\b\d{{4}}-\d{{2}}-\d{{2}}\b",
                   re.I)


def _span_label(minutes):
    if minutes in (5, 15, 30):
        return f"{minutes}m"
    if minutes == 60:
        return "1H"
    if minutes == 240:
        return "4H"
    if minutes == 1440:
        return "1D"
    if 0 < minutes < 60:
        return f"{minutes}m"
    if minutes and minutes % 60 == 0:
        return f"{minutes // 60}H"
    return ""


def _timeframe(text):
    """Timeframe label from a market title, or '' if none found."""
    m = _TIME_RANGE.search(text)
    if m:
        def mins(h, mi, ap):
            h = int(h) % 12
            if ap and ap.upper() == "PM":
                h += 12
            return h * 60 + int(mi or 0)
        start = mins(m.group(1), m.group(2), m.group(3))
        # End without AM/PM inherits the start's; "11:45AM-12" means
        # 12:00 noon, which the inherit rule already gives (720).
        end = mins(m.group(4), m.group(5), m.group(6) or m.group(3))
        span = end - start
        if span <= 0:
            span += 12 * 60  # e.g. "12:45PM-1" -> 1:00PM, 15 minutes
        label = _span_label(span)
        if label:
            return label
    m = _TF.search(text)
    if m:
        if m.group(1):
            return f"{m.group(1)}m"
        if m.group(2):
            return f"{m.group(2)}H"
        if m.group(3):
            return "1D"
        return "1D" if m.group(4).lower() == "daily" else "1H"
    if _ET_TIME.search(text):
        return "1H"
    if _DATE.search(text):
        return "1D"  # dated market with no clock time = daily
    return ""


def _asset_of(text):
    low = text.lower()
    for full, ticker in _ASSET_NAMES:
        if re.search(rf"\b{re.escape(full)}\b", low):
            return ticker
    upper = text.upper()
    return next((a for a in _ASSETS
                 if re.search(rf"\b{a}\b", upper)), None)


# Market-type suffixes that are not part of the match/topic name.
_SUFFIX = re.compile(
    r"\s*[-–—]\s*(?:exact score|more markets|moneyline|over/under|"
    r"both teams to score|btts|spread|total goals|first half|"
    r"second half|anytime scorer|to win|draw no bet)\s*$", re.I)


def pair_name(title, market_title=""):
    title = str(title or "")
    market_title = str(market_title or "")
    asset = _asset_of(title) or _asset_of(market_title)
    if asset:
        # Timeframe may live in either title (topic date + market
        # clock range); search the market title first for a clock
        # range, then the topic title.
        tf = ""
        for text in (market_title, title):
            if text and _TIME_RANGE.search(text):
                tf = _timeframe(text)
                break
        if not tf:
            tf = _timeframe(f"{title} {market_title}")
        return asset + (f" {tf}" if tf else "")
    # Football / other topics: group by match/topic, dropping the
    # date/time and market-type suffixes.
    clean = _SUFFIX.sub("", title)
    clean = re.split(rf"\s*[-–—]\s*(?=(?:{_MONTHS})\.?\s+\d)", clean,
                     flags=re.I)[0]
    clean = re.sub(r"\d{4}-\d{2}-\d{2}.*$", "", clean)
    clean = re.sub(r"\s+", " ", clean).strip(" -–—")
    return (clean[:48] or "Other").strip()


def _bucket_starts(range_key, period_start_ms, now_ms, in_range):
    """Bucket boundaries (Dhaka) for the interactive chart.

    1d: hourly today; 7d: 6-hour buckets; 30d: daily;
    all: daily <=31d span, weekly <=26w, else monthly.
    Returns (starts_ms list, bucket_kind).
    """
    start = datetime.fromtimestamp(period_start_ms / 1000, DHAKA)
    start = start.replace(hour=0, minute=0, second=0, microsecond=0)
    now = datetime.fromtimestamp(now_ms / 1000, DHAKA)
    starts = []
    if range_key in ("1d", "yesterday"):
        cur = start
        while cur <= now:
            starts.append(cur)
            cur += timedelta(hours=1)
        kind = "hour"
    elif range_key == "7d":
        cur = start
        while cur <= now:
            starts.append(cur)
            cur += timedelta(hours=6)
        kind = "6h"
    elif range_key == "30d":
        cur = start
        while cur.date() <= now.date():
            starts.append(cur)
            cur += timedelta(days=1)
        kind = "day"
    else:
        span_days = max(1, (now.date() - start.date()).days + 1)
        if span_days <= 31:
            step, kind = timedelta(days=1), "day"
            cur = start
            while cur.date() <= now.date():
                starts.append(cur)
                cur += step
        elif span_days <= 182:
            step, kind = timedelta(days=7), "week"
            cur = start
            while cur.date() <= now.date():
                starts.append(cur)
                cur += step
        else:
            kind = "month"
            cur = start.replace(day=1)
            while cur.date() <= now.date():
                starts.append(cur)
                cur = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
    if not starts:
        starts = [start]
    return [int(s.timestamp() * 1000) for s in starts], kind


def chart_buckets(in_range, range_key, period_start_ms, now_ms):
    """Cumulative PnL per time bucket with bucket change + count.

    Each bucket: t=start ms, end=end ms (exclusive, capped at now for
    the live bucket), v=cumulative PnL through bucket end,
    change=PnL settled inside bucket, count=trades inside bucket.
    """
    starts, kind = _bucket_starts(range_key, period_start_ms, now_ms,
                                   in_range)
    buckets = []
    running = Decimal(0)
    idx = 0
    ordered = sorted(in_range, key=lambda p: p["settled_ms"] or now_ms)
    for i, start_ms in enumerate(starts):
        end_ms = starts[i + 1] if i + 1 < len(starts) else None
        change = Decimal(0)
        count = 0
        while idx < len(ordered):
            settled = ordered[idx]["settled_ms"] or now_ms
            if end_ms is not None and settled >= end_ms:
                break
            if settled < start_ms:
                # Settled before first bucket (all-time start rounding):
                # count it in the first bucket so totals still match.
                if i > 0:
                    idx += 1
                    continue
            change += ordered[idx]["pnl"]
            count += 1
            idx += 1
        running += change
        buckets.append({
            "t": start_ms,
            "end": end_ms if end_ms is not None else now_ms,
            "v": running, "change": change, "count": count,
            "kind": kind,
        })
    return buckets


def pair_drawdown(events):
    """Max peak-to-trough fall of cumulative settled profit.

    events: (settled_ms, pnl) for ONE pair inside the selected
    timeframe, pnl after fees (the sheet's own basis). Sorted
    chronologically here; cumulative profit starts at 0 at the
    timeframe start, the same convention as compute_risk and the
    Observation Drawdown-by-pair. Empty / all-win -> Decimal(0).
    """
    cum = peak = max_dd = Decimal(0)
    for _settled_ms, pnl in sorted(events, key=lambda e: e[0]):
        cum += pnl
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
    return max_dd


def available_pairs(positions):
    """All pair names in history, sorted by all-time pnl (for bot buttons)."""
    return [p["name"] for p in aggregate(positions, "all")["pairs"]]


def aggregate(positions, range_key, now_ms=None, pair=None):
    """Return dict: total, cost, claim, wins, losses, count, pairs[].

    pair=None means all pairs; otherwise only positions whose pair_name
    equals `pair` (e.g. "BTC 15m") are counted.
    """
    now_ms = now_ms or int(time.time() * 1000)
    custom = custom_range_bounds(range_key)
    if custom:
        cutoff, end_excl, range_label = custom
        days = 0  # not all-time: period starts at the cutoff
    else:
        days = RANGES[range_key]
        cutoff, end_excl = range_bounds_ms(range_key, now_ms)
        range_label = RANGE_LABELS[range_key]
    # Yesterday/custom past days are finished: chart/period end
    # at the last included instant, never in the future.
    period_end = min(end_excl - 1, now_ms) if end_excl else now_ms
    pairs = defaultdict(lambda: {"pnl": Decimal(0), "cost": Decimal(0),
                                  "claim": Decimal(0),
                                  "drawdown": Decimal(0),
                                  "wins": 0, "losses": 0, "count": 0})
    # Per-pair settled events in this timeframe only, for the
    # pair-detail Drawdown (same rows/basis as pnl/cost/claim).
    pair_events = defaultdict(list)
    total = cost = claim = Decimal(0)
    wins = losses = count = 0
    for p in positions:
        if p["settled_ms"] and (p["settled_ms"] < cutoff or
                                (end_excl and p["settled_ms"] >= end_excl)):
            continue
        name = p.get("pair_label") or pair_name(p["title"], p.get("market_title", ""))
        if pair is not None and name != pair:
            continue
        pair_events[name].append(
            (p["settled_ms"] or period_end, p["pnl"]))
        row = pairs[name]
        row["pnl"] += p["pnl"]; row["cost"] += p["cost"]; row["count"] += 1
        row["claim"] += p.get("claim") or Decimal(0)
        total += p["pnl"]; cost += p["cost"]; count += 1
        claim += p.get("claim") or Decimal(0)
        if p["pnl"] > 0:
            row["wins"] += 1; wins += 1
        elif p["pnl"] < 0:
            row["losses"] += 1; losses += 1
    for name, events in pair_events.items():
        pairs[name]["drawdown"] = pair_drawdown(events)
    pair_rows = [{"name": k, **v} for k, v in pairs.items()]
    pair_rows.sort(key=lambda r: r["pnl"], reverse=True)
    # Cumulative PnL time series for the card chart + period bounds.
    in_range = [p for p in positions
                if not (p["settled_ms"] and (p["settled_ms"] < cutoff or
                        (end_excl and p["settled_ms"] >= end_excl)))
                and (pair is None or (p.get("pair_label") or pair_name(
                    p["title"], p.get("market_title", ""))) == pair)]
    in_range.sort(key=lambda p: p["settled_ms"] or period_end)
    period_start = cutoff if days is not None else (
        min((p["settled_ms"] for p in in_range if p["settled_ms"]),
            default=now_ms))
    series = [(period_start, Decimal(0))]
    running = Decimal(0)
    for p in in_range:
        running += p["pnl"]
        series.append((p["settled_ms"] or period_end, running))
    if series[-1][0] < period_end:
        series.append((period_end, running))
    return {"range": range_key, "label": range_label,
            "pair": pair,
            "total": total, "cost": cost, "claim": claim,
            "wins": wins, "losses": losses,
            "count": count, "pairs": pair_rows, "series": series,
            "buckets": chart_buckets(in_range, range_key,
                                     period_start, period_end),
            "period_start_ms": period_start, "period_end_ms": period_end}


def money(value):
    sign = "+" if value > 0 else ("-" if value < 0 else "")
    return f"{sign}${abs(value):,.2f}"


# ---------- stats / calendar / single-day (Dhaka calendar days) ----------
def _settled_date(p):
    if not p.get("settled_ms"):
        return None
    return datetime.fromtimestamp(p["settled_ms"] / 1000, DHAKA).date()


def _period_summary(rows, period_start_ms, period_end_ms, label,
                    date_str):
    """Card-compatible all-pairs summary over pre-filtered rows."""
    pairs = defaultdict(lambda: {"pnl": Decimal(0), "cost": Decimal(0),
                                  "claim": Decimal(0),
                                  "drawdown": Decimal(0), "wins": 0,
                                  "losses": 0, "count": 0})
    pair_events = defaultdict(list)
    total = cost = claim = Decimal(0)
    wins = losses = 0
    for p in rows:
        name = p.get("pair_label") or pair_name(p["title"], p.get("market_title", ""))
        pair_events[name].append(
            (p.get("settled_ms") or period_end_ms, p["pnl"]))
        r = pairs[name]
        r["pnl"] += p["pnl"]; r["cost"] += p["cost"]; r["count"] += 1
        r["claim"] += p.get("claim") or Decimal(0)
        total += p["pnl"]; cost += p["cost"]
        claim += p.get("claim") or Decimal(0)
        if p["pnl"] > 0:
            r["wins"] += 1; wins += 1
        elif p["pnl"] < 0:
            r["losses"] += 1; losses += 1
    for name, events in pair_events.items():
        pairs[name]["drawdown"] = pair_drawdown(events)
    pair_rows = [{"name": k, **v} for k, v in pairs.items()]
    pair_rows.sort(key=lambda r: r["pnl"], reverse=True)
    return {"range": "1d", "label": label, "pair": None,
            "date": date_str, "total": total, "cost": cost,
            "claim": claim, "wins": wins, "losses": losses,
            "count": len(rows), "pairs": pair_rows,
            "period_start_ms": period_start_ms,
            "period_end_ms": period_end_ms}


def day_summary(positions, day):
    """All-pairs summary for ONE Dhaka calendar date (card-compatible).

    day: datetime.date. Period bounds stay inside that date so the card
    title shows the single date. After-fee realizedPnl, as everywhere.
    """
    rows = [p for p in positions if _settled_date(p) == day]
    start = datetime(day.year, day.month, day.day, tzinfo=DHAKA)
    start_ms = int(start.timestamp() * 1000)
    return _period_summary(rows, start_ms, start_ms + 86399_000,
                           day.isoformat(), day.isoformat())


def month_summary(positions, year, month):
    """All-pairs summary for ONE Dhaka calendar month.

    Card-compatible: period bounds span the full month so the card
    title shows the date range (e.g. December 1 - 31, 2026).
    After-fee realizedPnl, as everywhere; early-sell rows included
    via the same positions list, never summed with Bot PnL.
    """
    rows = []
    for p in positions:
        d = _settled_date(p)
        if d is not None and d.year == year and d.month == month:
            rows.append(p)
    start = datetime(year, month, 1, tzinfo=DHAKA)
    if month == 12:
        nxt = datetime(year + 1, 1, 1, tzinfo=DHAKA)
    else:
        nxt = datetime(year, month + 1, 1, tzinfo=DHAKA)
    label = f"{year:04d}-{month:02d}"
    return _period_summary(
        rows, int(start.timestamp() * 1000),
        int(nxt.timestamp() * 1000) - 1, label, label)


def compute_stats(positions, range_key="all", now_ms=None):
    """Win streak, best/worst day, most profitable pair (after fees).

    Streaks/best-worst are all-time (Dhaka days); most profitable pair
    is given both all-time and for the selected range. Drawdown/risk
    is LAST 7 DAYS only (Dhaka calendar: today-6 00:00 -> now),
    cumulative PnL restarting from 0 at the window start.
    """
    now_ms = now_ms or int(time.time() * 1000)
    ordered = sorted((p for p in positions if p.get("settled_ms")),
                     key=lambda p: p["settled_ms"])
    # Streaks by settled order; zero-PnL trades neither extend nor break.
    best_streak = cur = 0
    for p in ordered:
        if p["pnl"] > 0:
            cur += 1
            best_streak = max(best_streak, cur)
        elif p["pnl"] < 0:
            cur = 0
    current_streak = cur
    # Best / worst Dhaka day.
    by_day = defaultdict(lambda: Decimal(0))
    for p in ordered:
        by_day[_settled_date(p)] += p["pnl"]
    best_day = worst_day = None
    if by_day:
        bd = max(by_day, key=lambda d: by_day[d])
        wd = min(by_day, key=lambda d: by_day[d])
        best_day = {"date": bd.isoformat(), "pnl": by_day[bd]}
        worst_day = {"date": wd.isoformat(), "pnl": by_day[wd]}
    def top_pair(rng):
        rows = aggregate(positions, rng, now_ms=now_ms)["pairs"]
        if not rows:
            return None
        t = rows[0]
        return {"name": t["name"], "pnl": t["pnl"], "count": t["count"]}
    # Risk window: last 7 Dhaka calendar days only.
    risk_cutoff = range_cutoff_ms("7d", now_ms)
    risk_ordered = [p for p in ordered
                    if risk_cutoff <= p["settled_ms"] <= now_ms]
    risk_by_day = defaultdict(lambda: Decimal(0))
    for p in risk_ordered:
        risk_by_day[_settled_date(p)] += p["pnl"]
    risk = compute_risk(risk_ordered, risk_by_day)
    risk["window"] = "last_7_days"
    risk["window_start"] = datetime.fromtimestamp(
        risk_cutoff / 1000, DHAKA).date().isoformat()
    risk["window_end"] = datetime.fromtimestamp(
        now_ms / 1000, DHAKA).date().isoformat()
    return {"current_streak": current_streak, "best_streak": best_streak,
            "best_day": best_day, "worst_day": worst_day,
            "top_pair_all": top_pair("all"),
            "top_pair_range": top_pair(range_key),
            "range": range_key, "trading_days": len(by_day),
            "risk": risk}


def calendar_month(positions, year, month):
    """Per-day PnL for one Dhaka calendar month (for calendar view)."""
    import calendar as _cal
    ndays = _cal.monthrange(year, month)[1]
    days = []
    month_total = Decimal(0)
    month_wins = month_losses = month_count = 0
    for dnum in range(1, ndays + 1):
        from datetime import date as _date
        day = _date(year, month, dnum)
        s = day_summary(positions, day)
        best = s["pairs"][0] if s["pairs"] else None
        days.append({
            "date": day.isoformat(), "day": dnum, "pnl": s["total"],
            "wins": s["wins"], "losses": s["losses"], "count": s["count"],
            "cost": s["cost"], "claim": s["claim"],
            "best_pair": ({"name": best["name"], "pnl": best["pnl"]}
                          if best else None),
        })
        month_total += s["total"]
        month_wins += s["wins"]; month_losses += s["losses"]
        month_count += s["count"]
    # Monday-first offset for grid layout.
    from datetime import date as _date
    first_weekday = _date(year, month, 1).weekday()  # Mon=0
    return {"year": year, "month": month, "days": days,
            "first_weekday": first_weekday, "total": month_total,
            "wins": month_wins, "losses": month_losses,
            "count": month_count}


# ---------- trade history (settled + bot-ledger identification) ----------
# Bot pair key -> settled-history pair name it trades.
BOT_PAIR_DISPLAY = {
    "BTC15": "BTC 15m", "ETH5": "ETH 15m", "ETH1H": "ETH 1H",
    "BTC": "BTC 5m", "ETH": "ETH 15m", "ETH3": "ETH 15m",
    "BTC1H": "BTC 1H",
    "ETH5M7": "ETH 5m", "ETH5M4": "ETH 5m", "BTC5M7": "BTC 5m", "NVDA15": "NVDA 15m", "NVDA15N3": "NVDA 15m",
    "BTC1H6": "BTC 1H", "ETH1H6": "ETH 1H",
}
_BOT_TF_MS = {"BTC15": 900_000, "ETH5": 900_000, "ETH1H": 3_600_000,
              "BTC": 300_000, "ETH": 900_000, "ETH3": 900_000,
              "BTC1H": 3_600_000,
              "ETH5M7": 300_000, "ETH5M4": 300_000, "BTC5M7": 300_000, "NVDA15": 900_000, "NVDA15N3": 900_000,
              "BTC1H6": 3_600_000, "ETH1H6": 3_600_000}


def _outcome_label(raw):
    s = str(raw or "").strip().lower()
    if s.startswith("up"):
        return "Up"
    if s.startswith("down"):
        return "Down"
    return str(raw or "").strip().title()


def match_bot_positions(positions, bot_rounds):
    """Best-effort match LIVE bot fills to settled positions.

    A settled position is labelled bot only when pair name, Up/Down
    outcome and cost (~stake) agree and its settled time falls inside
    the round window. Greedy closest-match, each position used once.
    Returns {position_index: {bot_pair, step, mode}}.
    """
    matched = {}
    used = set()
    names = [pair_name(p["title"], p.get("market_title", ""))
             for p in positions]
    for rnd in bot_rounds or []:
        if rnd.get("mode") != "live":
            continue
        pair = rnd.get("pair")
        want_name = BOT_PAIR_DISPLAY.get(pair)
        if not want_name:
            continue
        tf = _BOT_TF_MS.get(pair, 900_000)
        started = rnd.get("started_ms") or 0
        finished = rnd.get("finished_ms") or started
        fills = rnd.get("fills") or []
        for fi, fill in enumerate(fills):
            stake = Decimal(str(fill.get("stake", 0)))
            if stake <= 0:
                continue
            # Expected settle: last fill ~ finished, earlier fills one
            # timeframe apart before it.
            expected = finished - tf * (len(fills) - 1 - fi)
            best, best_score = None, None
            for i, p in enumerate(positions):
                if i in used or names[i] != want_name or p.get("sold"):
                    continue
                if _outcome_label(p.get("outcome")) != \
                        _outcome_label(rnd.get("direction")):
                    continue
                if abs(p["cost"] - stake) > Decimal("0.10"):
                    continue
                settled = p.get("settled_ms") or 0
                if not (started - 2 * tf <= settled
                        <= finished + 3_600_000):
                    continue
                score = abs(settled - expected) / 1000.0 \
                    + float(abs(p["cost"] - stake)) * 3600
                if best_score is None or score < best_score:
                    best, best_score = i, score
            if best is not None:
                used.add(best)
                matched[best] = {"bot_pair": pair,
                                 "step": fill.get("step", fi + 1),
                                 "mode": "live"}
    return matched


def history_rows(positions, bot_rounds, range_key="1d", filter_key="all",
                 pair=None, offset=0, limit=50, now_ms=None, mode_key="all"):
    """Trade history rows, newest first, paginated.

    filter_key: all | bot | mine. Settled positions are account-wide;
    matched live fills are labelled bot, the rest mine. Paper bot
    rounds (not in Binance settled history) appear as clearly
    labelled PAPER rows in bot/all filters; they are never summed
    with settled PnL anywhere.
    """
    now_ms = now_ms or int(time.time() * 1000)
    if range_key not in RANGES:
        range_key = "1d"
    if filter_key not in ("all", "bot", "mine"):
        filter_key = "all"
    if mode_key not in ("all", "real", "demo"):
        mode_key = "all"
    cutoff, end_excl = range_bounds_ms(range_key, now_ms)
    matched = match_bot_positions(positions, bot_rounds)
    rows = []
    for i, p in enumerate(positions if mode_key != "demo" else []):
        settled = p.get("settled_ms") or 0
        if settled and (settled < cutoff
                        or (end_excl and settled >= end_excl)):
            continue
        name = p.get("pair_label") or pair_name(p["title"], p.get("market_title", ""))
        if pair and name != pair:
            continue
        m = matched.get(i)
        source = "bot" if m else "mine"
        if filter_key != "all" and source != filter_key:
            continue
        rows.append({
            "t": settled, "pair": name,
            "outcome": _outcome_label(p.get("outcome")),
            "cost": p["cost"], "claim": p.get("claim") or Decimal(0),
            "pnl": p["pnl"], "source": source,
            "bot_pair": m["bot_pair"] if m else None,
            "step": m["step"] if m else None,
            "mode": "live" if m else None,
            "sold": bool(p.get("sold")),
        })
    if filter_key in ("all", "bot") and mode_key != "real":
        for rnd in bot_rounds or []:
            if rnd.get("mode") != "paper":
                continue
            finished = rnd.get("finished_ms") or 0
            if finished < cutoff or (end_excl and finished >= end_excl):
                continue
            name = BOT_PAIR_DISPLAY.get(rnd.get("pair"), rnd.get("pair"))
            if pair and name != pair:
                continue
            staked = sum((Decimal(str(f.get("stake", 0)))
                          for f in rnd.get("fills", [])), Decimal(0))
            if staked <= 0:
                continue
            pnl = Decimal(str(rnd.get("pnl", 0)))
            rows.append({
                "t": finished, "pair": name,
                "outcome": _outcome_label(rnd.get("direction")),
                "cost": staked, "claim": staked + pnl, "pnl": pnl,
                "source": "bot", "bot_pair": rnd.get("pair"),
                "step": None, "mode": "paper",
            })
    rows.sort(key=lambda r: r["t"], reverse=True)
    total = len(rows)
    offset = max(0, int(offset or 0))
    limit = max(1, min(200, int(limit or 50)))
    page = rows[offset:offset + limit]
    pairs = sorted({pair_name(p["title"], p.get("market_title", ""))
                    for p in positions}
                   | {BOT_PAIR_DISPLAY[r["pair"]]
                      for r in (bot_rounds or [])
                      if r.get("pair") in BOT_PAIR_DISPLAY})
    return {"rows": page, "total": total, "offset": offset,
            "limit": limit, "has_more": offset + limit < total,
            "range": range_key, "filter": filter_key, "mode": mode_key, "pairs": pairs}


def compute_risk(ordered, by_day=None):
    """Drawdown / risk stats from settled cumulative PnL (after fees).

    ordered: positions sorted by settled_ms. Max drawdown is the
    largest peak-to-trough fall of cumulative PnL; % is relative to
    that peak (None when the peak was <= 0, where % is meaningless).
    Recovery = trough date -> first date cumulative reaches the old
    peak again (None = not recovered yet). Losing-day streak counts
    consecutive Dhaka calendar days each with negative PnL.
    """
    if by_day is None:
        by_day = defaultdict(lambda: Decimal(0))
        for p in ordered:
            by_day[_settled_date(p)] += p["pnl"]
    cum = Decimal(0)
    peak = Decimal(0)
    peak_date = None
    max_dd = Decimal(0)
    dd_peak = Decimal(0)
    dd_peak_date = dd_trough_date = None
    trough_cum = None
    daily_cum = {}
    for p in ordered:
        cum += p["pnl"]
        d = _settled_date(p)
        daily_cum[d] = cum
        if cum > peak:
            peak, peak_date = cum, d
        dd = peak - cum
        if dd > max_dd:
            max_dd, dd_peak = dd, peak
            dd_peak_date, dd_trough_date = peak_date, d
            trough_cum = cum
    current_dd = peak - cum if ordered else Decimal(0)
    # Recovery after the max-drawdown trough.
    recovery_days = None
    recovered = max_dd == 0
    if max_dd > 0 and dd_trough_date is not None:
        run = Decimal(0)
        for p in ordered:
            run += p["pnl"]
            d = _settled_date(p)
            if d >= dd_trough_date and run >= dd_peak:
                recovery_days = (d - dd_trough_date).days
                recovered = True
                break
    # Longest losing streaks.
    lose_cur = lose_best = 0
    for p in ordered:
        if p["pnl"] < 0:
            lose_cur += 1
            lose_best = max(lose_best, lose_cur)
        elif p["pnl"] > 0:
            lose_cur = 0
    lose_day_best = lose_day_cur = 0
    prev_day = None
    for d in sorted(by_day):
        if by_day[d] < 0:
            if prev_day is not None and (d - prev_day).days == 1 \
                    and lose_day_cur > 0:
                lose_day_cur += 1
            else:
                lose_day_cur = 1
            lose_day_best = max(lose_day_best, lose_day_cur)
        else:
            lose_day_cur = 0
        prev_day = d
    # Daily drawdown series for the mini chart (dd <= 0).
    series = []
    run_peak = Decimal(0)
    for d in sorted(daily_cum):
        c = daily_cum[d]
        run_peak = max(run_peak, c)
        series.append({"date": d.isoformat(), "cum": c,
                       "dd": c - run_peak})
    def pct(dd, base):
        return float(dd / base * 100) if base and base > 0 else None
    return {
        "max_drawdown": max_dd, "max_drawdown_pct": pct(max_dd, dd_peak),
        "peak_date": dd_peak_date.isoformat() if dd_peak_date else None,
        "trough_date": (dd_trough_date.isoformat()
                        if dd_trough_date else None),
        "current_drawdown": current_dd,
        "current_drawdown_pct": pct(current_dd, peak),
        "peak_pnl": peak, "cum_pnl": cum,
        "recovered": recovered, "recovery_days": recovery_days,
        "longest_losing_streak": lose_best,
        "current_losing_streak": lose_cur,
        "longest_losing_days": lose_day_best,
        "dd_series": series[-120:],
    }
