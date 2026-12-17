"""Sample settled positions for DEMO_MODE / card testing. Not real money."""
import time
from decimal import Decimal

# (title, pnl, cost, days_ago)
_ROWS = [
    ("Bitcoin Up or Down - December 17, 2:00PM-2:15PM", "18.42", "40", 0.2),
    ("Bitcoin Up or Down - December 17, 2:00PM-2:15PM", "-12.00", "12", 0.5),
    ("Ethereum Up or Down - December 17, 2:00PM-2:15PM", "9.75", "25", 0.8),
    ("NVIDIA Corporation Up or Down - December 17, 9:45AM-10:00AM ET", "22.10", "50", 1.5),
    ("Bitcoin Up or Down - December 17, 2:00PM-2:15PM", "31.60", "60", 2.4),
    ("Ethereum Up or Down - December 17, 2:00PM-2:15PM", "-20.00", "20", 3.1),
    ("NVIDIA Corporation Up or Down - December 17, 9:45AM-10:00AM ET", "-15.00", "15", 4.6),
    ("Solana Up or Down - December 16, 4PM ET", "7.35", "20", 6.2),
    ("Bitcoin Up or Down - December 17, 2:00PM-2:15PM", "-30.00", "30", 9.0),
    ("Ethereum Up or Down - December 17, 2:00PM-2:15PM", "26.80", "55", 12.5),
    ("NVIDIA Corporation Up or Down - December 17, 9:45AM-10:00AM ET", "41.25", "80", 18.0),
    ("Bitcoin Up or Down - December 15, 2:00PM-2:05PM", "-10.00", "10", 25.0),
    ("Ethereum Up or Down - December 14, 4PM ET", "13.90", "35", 40.0),
    ("Bitcoin Up or Down - December 17, 2:00PM-2:15PM", "55.00", "100", 55.0),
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
                {"title": "Bitcoin Up or Down - December 17, 2:00PM-2:15PM", "outcome": "Down",
                 "cost": D("1.00"), "value": D("1.42"),
                 "pnl": D("0.42"), "status": "OPEN"},
                {"title": "Ethereum Up or Down - December 17, 2:00PM-2:15PM", "outcome": "Up",
                 "cost": D("2.00"), "value": D("1.58"),
                 "pnl": D("-0.42"), "status": "OPEN"},
            ]}
