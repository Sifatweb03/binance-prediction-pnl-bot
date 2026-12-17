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
            "period_start_ms": period_start, "period_end_ms": now_ms}


def money(value):
    sign = "+" if value > 0 else ("-" if value < 0 else "")
    return f"{sign}${abs(value):,.2f}"
