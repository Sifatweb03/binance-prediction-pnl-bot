"""Render sample PnL cards from mock data (no keys needed).

Usage: python3 render_sample.py
Writes sample-card-7d.png and sample-card-all.png next to this file.
"""
import os

from mock_data import mock_positions
from pnl import aggregate, money
from pnl_card import render_card

HERE = os.path.dirname(os.path.abspath(__file__))

if __name__ == "__main__":
    positions = mock_positions()
    for key in ("1d", "7d", "30d", "all"):
        s = aggregate(positions, key)
        print(key, money(s["total"]), s["count"], "settled",
              [(p["name"], money(p["pnl"])) for p in s["pairs"]])
    samples = [("sample-card-7d.png", aggregate(positions, "7d")),
               ("sample-card-all.png", aggregate(positions, "all")),
               ("sample-card-btc15m-all.png",
                aggregate(positions, "all", pair="BTC 15m Up/Down"))]
    for name, summary in samples:
        path = os.path.join(HERE, name)
        with open(path, "wb") as f:
            f.write(render_card(summary, demo=True))
        print("wrote", path, money(summary["total"]))
