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
RANGES = {"1d": 1, "7d": 7, "30d": 30, "all": None}
RANGE_LABELS = {"1d": "Today", "7d": "Last 7 days",
                "30d": "Last 30 days", "all": "All time"}


def range_cutoff_ms(range_key, now_ms):
    days = RANGES[range_key]
    if days is None:
        return 0
    now_dhaka = datetime.fromtimestamp(now_ms / 1000, DHAKA)
    start = (now_dhaka.replace(hour=0, minute=0, second=0, microsecond=0)
             - timedelta(days=days - 1))
    return int(start.timestamp() * 1000)

# Known up/down assets get a clean pair name, e.g. "BTC 15m Up/Down".
_ASSETS = ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "NVDA", "AAPL",
           "TSLA", "MSFT", "AMZN", "META", "GOOGL", "SPX", "GOLD", "XAU"]
_TF = re.compile(r"\b(5\s*m|15\s*m|30\s*m|1\s*h|4\s*h|1\s*d|daily|hourly)\b", re.I)


def pair_name(title, market_title=""):
    text = f"{title} {market_title}"
    upper = text.upper()
    asset = next((a for a in _ASSETS if re.search(rf"\b{a}\b", upper)), None)
    tf_match = _TF.search(text)
    tf = tf_match.group(1).replace(" ", "").lower() if tf_match else ""
    if asset:
        name = asset + (f" {tf}" if tf else "")
        if "UP" in upper or "DOWN" in upper:
            name += " Up/Down"
        return name
    # Fallback: cleaned topic title (dates / times stripped).
    clean = re.sub(r"\d{4}-\d{2}-\d{2}.*$", "", title).strip(" -–—")
    clean = re.sub(r"\s+", " ", clean)
    return (clean[:42] or "Other").strip()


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
    if range_key == "1d":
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


def available_pairs(positions):
    """All pair names in history, sorted by all-time pnl (for bot buttons)."""
    return [p["name"] for p in aggregate(positions, "all")["pairs"]]


def aggregate(positions, range_key, now_ms=None, pair=None):
    """Return dict: total, cost, claim, wins, losses, count, pairs[].

    pair=None means all pairs; otherwise only positions whose pair_name
    equals `pair` (e.g. "BTC 15m Up/Down") are counted.
    """
    now_ms = now_ms or int(time.time() * 1000)
    days = RANGES[range_key]
    cutoff = range_cutoff_ms(range_key, now_ms)
    pairs = defaultdict(lambda: {"pnl": Decimal(0), "cost": Decimal(0),
                                  "claim": Decimal(0),
                                  "wins": 0, "losses": 0, "count": 0})
    total = cost = claim = Decimal(0)
    wins = losses = count = 0
    for p in positions:
        if p["settled_ms"] and p["settled_ms"] < cutoff:
            continue
        name = pair_name(p["title"], p.get("market_title", ""))
        if pair is not None and name != pair:
            continue
        row = pairs[name]
        row["pnl"] += p["pnl"]; row["cost"] += p["cost"]; row["count"] += 1
        row["claim"] += p.get("claim") or Decimal(0)
        total += p["pnl"]; cost += p["cost"]; count += 1
        claim += p.get("claim") or Decimal(0)
        if p["pnl"] > 0:
            row["wins"] += 1; wins += 1
        elif p["pnl"] < 0:
            row["losses"] += 1; losses += 1
    pair_rows = [{"name": k, **v} for k, v in pairs.items()]
    pair_rows.sort(key=lambda r: r["pnl"], reverse=True)
    # Cumulative PnL time series for the card chart + period bounds.
    in_range = [p for p in positions
                if not (p["settled_ms"] and p["settled_ms"] < cutoff)
                and (pair is None or pair_name(
                    p["title"], p.get("market_title", "")) == pair)]
    in_range.sort(key=lambda p: p["settled_ms"] or now_ms)
    period_start = cutoff if days is not None else (
        min((p["settled_ms"] for p in in_range if p["settled_ms"]),
            default=now_ms))
    series = [(period_start, Decimal(0))]
    running = Decimal(0)
    for p in in_range:
        running += p["pnl"]
        series.append((p["settled_ms"] or now_ms, running))
    if series[-1][0] < now_ms:
        series.append((now_ms, running))
    return {"range": range_key, "label": RANGE_LABELS[range_key],
            "pair": pair,
            "total": total, "cost": cost, "claim": claim,
            "wins": wins, "losses": losses,
            "count": count, "pairs": pair_rows, "series": series,
            "buckets": chart_buckets(in_range, range_key,
                                     period_start, now_ms),
            "period_start_ms": period_start, "period_end_ms": now_ms}


def money(value):
    sign = "+" if value > 0 else ("-" if value < 0 else "")
    return f"{sign}${abs(value):,.2f}"


# ---------- stats / calendar / single-day (Dhaka calendar days) ----------
def _settled_date(p):
    if not p.get("settled_ms"):
        return None
    return datetime.fromtimestamp(p["settled_ms"] / 1000, DHAKA).date()


def day_summary(positions, day):
    """All-pairs summary for ONE Dhaka calendar date (card-compatible).

    day: datetime.date. Period bounds stay inside that date so the card
    title shows the single date. After-fee realizedPnl, as everywhere.
    """
    rows = [p for p in positions if _settled_date(p) == day]
    pairs = defaultdict(lambda: {"pnl": Decimal(0), "cost": Decimal(0),
                                  "claim": Decimal(0), "wins": 0,
                                  "losses": 0, "count": 0})
    total = cost = claim = Decimal(0)
    wins = losses = 0
    for p in rows:
        name = pair_name(p["title"], p.get("market_title", ""))
        r = pairs[name]
        r["pnl"] += p["pnl"]; r["cost"] += p["cost"]; r["count"] += 1
        r["claim"] += p.get("claim") or Decimal(0)
        total += p["pnl"]; cost += p["cost"]
        claim += p.get("claim") or Decimal(0)
        if p["pnl"] > 0:
            r["wins"] += 1; wins += 1
        elif p["pnl"] < 0:
            r["losses"] += 1; losses += 1
    pair_rows = [{"name": k, **v} for k, v in pairs.items()]
    pair_rows.sort(key=lambda r: r["pnl"], reverse=True)
    start = datetime(day.year, day.month, day.day, tzinfo=DHAKA)
    start_ms = int(start.timestamp() * 1000)
    return {"range": "1d", "label": day.isoformat(), "pair": None,
            "date": day.isoformat(), "total": total, "cost": cost,
            "claim": claim, "wins": wins, "losses": losses,
            "count": len(rows), "pairs": pair_rows,
            "period_start_ms": start_ms,
            "period_end_ms": start_ms + 86399_000}


def compute_stats(positions, range_key="all", now_ms=None):
    """Win streak, best/worst day, most profitable pair (after fees).

    Streaks/best-worst are all-time (Dhaka days); most profitable pair
    is given both all-time and for the selected range.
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
    return {"current_streak": current_streak, "best_streak": best_streak,
            "best_day": best_day, "worst_day": worst_day,
            "top_pair_all": top_pair("all"),
            "top_pair_range": top_pair(range_key),
            "range": range_key, "trading_days": len(by_day)}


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
