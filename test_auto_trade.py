"""Tests: state machine, band retry, paper sim, live gates, API auth,
separate PnL accounting, Mini App tabs + theme toggle.
Run: python3 -m unittest test_auto_trade -v
"""
import json
import os
import tempfile
import threading
import unittest
import urllib.request
import urllib.error

from auto_trade import AutoTrader, PairMachine, entry_allowed  # noqa: E402
import webapp  # noqa: E402
from mock_data import mock_positions  # noqa: E402

TF = 900_000


def candle(start, colour):
    return {"start_ms": start, "colour": colour,
            "open_px": 100.0, "close_px": 101.0 if colour == "green" else 99.0}


def make_trader(**kw):
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    os.unlink(path)
    return AutoTrader(state_file=path, notify=lambda t: None, **kw)


class BandTest(unittest.TestCase):
    def test_15m_band_and_early_rule(self):
        self.assertFalse(entry_allowed("BTC15", 10, 1.95))   # early <2.00
        self.assertTrue(entry_allowed("BTC15", 10, 2.10))
        self.assertTrue(entry_allowed("BTC15", 100, 1.95))
        self.assertFalse(entry_allowed("BTC15", 100, 1.80))  # below band
        self.assertFalse(entry_allowed("BTC15", 100, 3.10))  # above band
        self.assertFalse(entry_allowed("BTC15", 301, 2.10))  # window over

    def test_1h_band(self):
        self.assertFalse(entry_allowed("ETH1H", 60, 1.95))
        self.assertTrue(entry_allowed("ETH1H", 60, 2.00))
        self.assertTrue(entry_allowed("ETH1H", 200, 2.80))
        self.assertFalse(entry_allowed("ETH1H", 200, 2.90))
        self.assertFalse(entry_allowed("ETH1H", 601, 2.10))


class MachineTest(unittest.TestCase):
    def test_signal_and_cooldown(self):
        m = PairMachine("BTC15")  # N=2
        self.assertEqual(m.on_closed_candle(0, "green"), [])
        ev = m.on_closed_candle(TF, "green")
        self.assertEqual(ev[0]["direction"], "DOWN")
        m.round_finished("green")  # stop loss, run not broken
        self.assertEqual(m.on_closed_candle(2 * TF, "green"), [])  # cooldown
        ev = m.on_closed_candle(3 * TF, "red")
        self.assertEqual(ev[0]["type"], "cooldown_end")
        ev = m.on_closed_candle(4 * TF, "red")
        self.assertEqual(ev[0]["direction"], "UP")

    def test_eth5_needs_five(self):
        m = PairMachine("ETH5")
        for i in range(4):
            self.assertEqual(m.on_closed_candle(i * TF, "red"), [])
        ev = m.on_closed_candle(4 * TF, "red")
        self.assertEqual(ev[0]["direction"], "UP")


class PaperSimTest(unittest.TestCase):
    def drive(self, trader, colours, pair="BTC15"):
        """Feed closed candles; tick inside each next candle for entry."""
        trader.start_paper()
        base = 1_700_000_100_000 - (1_700_000_100_000 % TF)
        candles = []
        for i, colour in enumerate(colours):
            candles.append(candle(base + i * TF, colour))
            now = base + (i + 1) * TF + 120_000  # 2 min into next candle
            trader.tick(now, candles_by_pair={pair: list(candles)})
        return trader

    def test_win_round_paper(self):
        t = self.drive(make_trader(), ["green", "green", "red"])
        self.assertEqual(len(t.rounds), 1)
        r = t.rounds[0]
        self.assertEqual(r["result"], "WIN")
        self.assertGreater(r["pnl"], 0)
        self.assertAlmostEqual(t.paper_balance, 50 + r["pnl"], places=3)
        self.assertTrue(r["fills"][0]["simulated"])

    def test_stop_round_max_loss_3(self):
        t = self.drive(make_trader(),
                       ["green", "green", "green", "green"])
        self.assertEqual(len(t.rounds), 1)
        self.assertEqual(t.rounds[0]["result"], "STOP")
        self.assertEqual(t.rounds[0]["pnl"], -3.0)
        self.assertEqual(t.paper_balance, 47.0)

    def test_step2_win(self):
        t = self.drive(make_trader(),
                       ["green", "green", "green", "red"])
        r = t.rounds[0]
        self.assertEqual(r["result"], "WIN")
        self.assertEqual(len(r["fills"]), 2)
        self.assertAlmostEqual(
            r["pnl"], -1 + 2 * (r["fills"][1]["payout"] - 1), places=3)

    def test_no_reentry_same_run(self):
        t = self.drive(make_trader(),
                       ["green"] * 8)
        self.assertEqual(len(t.rounds), 1)  # one STOP, then cooldown

    def test_bot_pnl_separate_ledger(self):
        t = self.drive(make_trader(), ["green", "green", "red"])
        bp = t.bot_pnl("paper")
        self.assertEqual(bp["rounds"], 1)
        self.assertEqual(bp["per_pair"]["BTC15"]["rounds"], 1)
        self.assertEqual(t.bot_pnl("live")["rounds"], 0)


class LiveGateTest(unittest.TestCase):
    def test_live_without_env_with_confirm_works(self):
        # No ALLOW_LIVE env gate (removed 2026-12-17): confirm is enough.
        # Mocked: start only flips mode; no real order is placed.
        t = make_trader()
        t.start_live(confirm=True)
        self.assertEqual(t.mode, "live")
        t.stop()

    def test_live_without_confirm_refused(self):
        t = make_trader()
        with self.assertRaises(RuntimeError):
            t.start_live(confirm=False)
        self.assertEqual(t.mode, "stopped")

    def test_demo_never_live(self):
        t = make_trader(demo=True)
        with self.assertRaises(RuntimeError):
            t.start_live(confirm=True)

    def test_restart_never_resumes(self):
        t = make_trader()
        t.start_paper()
        t2 = AutoTrader(state_file=t.state_file, notify=lambda x: None)
        self.assertEqual(t2.mode, "stopped")


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.auto = make_trader(demo=True)
        os.environ["PORT"] = "18099"
        cls.srv = webapp.start_webapp_thread(
            mock_positions, demo=True, token="", allowed_id="",
            auto=cls.auto)
        cls.base = "http://127.0.0.1:18099"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def req(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(
            self.base + path, data=data,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def test_page_tabs_and_theme(self):
        code, html = self.req("/")
        self.assertEqual(code, 200)
        for needle in ("tabPnl", "tabBot", "Prediction PnL", "Bot Trade",
                       "Bot PnL", "themeBtn", "body.light",
                       "pnlbot-theme", "colorScheme", "btnPaper",
                       "btnLive", "Start Paper"):
            self.assertIn(needle, html)

    def test_auto_status_and_controls_demo(self):
        code, body = self.req("/api/auto/status")
        self.assertEqual(code, 200)
        st = json.loads(body)
        self.assertEqual(st["mode"], "stopped")
        self.assertIn("bot_pnl_paper", st)
        code, body = self.req("/api/auto/start", {"mode": "paper"})
        self.assertEqual(json.loads(body)["mode"], "paper")
        code, body = self.req("/api/auto/pairs",
                              {"pairs_on": {"ETH5": False}})
        self.assertFalse(json.loads(body)["pairs_on"]["ETH5"])
        code, body = self.req("/api/auto/start",
                              {"mode": "live", "confirm": True})
        self.assertEqual(code, 400)  # demo: live refused
        code, body = self.req("/api/auto/stop", {})
        self.assertEqual(json.loads(body)["mode"], "stopped")


class ApiAuthTest(unittest.TestCase):
    def test_403_without_init_data(self):
        auto = make_trader()
        os.environ["PORT"] = "18098"
        srv = webapp.start_webapp_thread(
            mock_positions, demo=False, token="tok", allowed_id="42",
            auto=auto)
        try:
            for path, body in (("/api/auto/status", None),
                               ("/api/auto/start", {"mode": "paper"}),
                               ("/api/auto/stop", {}),
                               ("/api/auto/pairs", {"pairs_on": {}}),
                               ("/api/profit", None)):
                data = json.dumps(body).encode() if body is not None else None
                r = urllib.request.Request(
                    "http://127.0.0.1:18098" + path, data=data,
                    headers={"Content-Type": "application/json"})
                try:
                    urllib.request.urlopen(r, timeout=5)
                    self.fail(f"{path} should be 403")
                except urllib.error.HTTPError as e:
                    self.assertEqual(e.code, 403, path)
        finally:
            srv.shutdown()


class CalendarRangeTest(unittest.TestCase):
    def test_1d_is_dhaka_calendar_day(self):
        from datetime import datetime
        from decimal import Decimal
        from zoneinfo import ZoneInfo
        from pnl import aggregate
        dhaka = ZoneInfo("Asia/Dhaka")

        def ms(y, mo, d, h, mi):
            return int(datetime(y, mo, d, h, mi, tzinfo=dhaka)
                       .timestamp() * 1000)

        def pos(settled, pnl):
            return {"title": "Bitcoin Up or Down", "market_title": "",
                    "settled_ms": settled, "pnl": Decimal(pnl),
                    "cost": Decimal(1), "claim": Decimal(1)}

        now = ms(2026, 12, 17, 13, 30)          # today 13:30 Dhaka
        positions = [pos(ms(2026, 12, 16, 23, 0), "5"),   # yesterday 23:00
                     pos(ms(2026, 12, 17, 0, 30), "3")]   # today 00:30
        day = aggregate(positions, "1d", now_ms=now)
        week = aggregate(positions, "7d", now_ms=now)
        self.assertEqual(day["total"], Decimal("3"))
        self.assertEqual(day["count"], 1)
        self.assertEqual(week["total"], Decimal("8"))
        self.assertEqual(week["count"], 2)
        self.assertEqual(day["period_start_ms"], ms(2026, 12, 17, 0, 0))


if __name__ == "__main__":
    unittest.main()
