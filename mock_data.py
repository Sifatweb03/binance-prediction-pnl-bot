"""Sample settled positions for DEMO_MODE / card testing. Not real money."""
import time
from decimal import Decimal

# (title, pnl, cost, days_ago)
_ROWS = [
    ("BTC Up or Down 15m", "18.42", "40", 0.2),
    ("BTC Up or Down 15m", "-12.00", "12", 0.5),
    ("ETH Up or Down 15m", "9.75", "25", 0.8),
    ("NVDA Up or Down", "22.10", "50", 1.5),
    ("BTC Up or Down 15m", "31.60", "60", 2.4),
    ("ETH Up or Down 15m", "-20.00", "20", 3.1),
    ("NVDA Up or Down", "-15.00", "15", 4.6),
    ("SOL Up or Down 1h", "7.35", "20", 6.2),
    ("BTC Up or Down 15m", "-30.00", "30", 9.0),
    ("ETH Up or Down 15m", "26.80", "55", 12.5),
    ("NVDA Up or Down", "41.25", "80", 18.0),
    ("BTC Up or Down 5m", "-10.00", "10", 25.0),
    ("ETH Up or Down 1h", "13.90", "35", 40.0),
    ("BTC Up or Down 15m", "55.00", "100", 55.0),
]


def mock_positions():
    now = int(time.time() * 1000)
    return [{
        "title": title, "market_title": "", "outcome": "Up",
        "pnl": Decimal(pnl), "cost": Decimal(cost),
        "claim": Decimal(cost) + Decimal(pnl),
        "is_winner": Decimal(pnl) > 0,
        "settled_ms": now - int(days * 86400_000),
    } for title, pnl, cost, days in _ROWS]


def mock_wallet():
    """Demo wallet balance + open positions (not real money)."""
    from decimal import Decimal as D
    return {"available": D("128.40"), "total": D("131.40"),
            "currency": "USDT", "errors": [],
            "open": [
                {"title": "BTC Up or Down 15m", "outcome": "Down",
                 "cost": D("1.00"), "value": D("1.42"),
                 "pnl": D("0.42"), "status": "OPEN"},
                {"title": "ETH Up or Down 15m", "outcome": "Up",
                 "cost": D("2.00"), "value": D("1.58"),
                 "pnl": D("-0.42"), "status": "OPEN"},
            ]}
