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

from auto_trade import (AutoTrader, PairMachine, advance_signal,
                        weak_filter_blocks, is_balance_error,
                        is_liquidity_error,
                        is_amount_too_small_error,
                        entry_allowed, entry_block_reason,
                        parse_klines_candles, parse_klines_current,
                        simulated_payout,
                        simulated_advance_payout)  # noqa: E402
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
    kw.setdefault("notify", lambda t: None)
    return AutoTrader(state_file=path, **kw)


class BandTest(unittest.TestCase):
    def test_15m_band_and_early_rule(self):
        # Sifat 2026-12-21: band 1.93x-2.50x, whole candle.
        self.assertTrue(entry_allowed("BTC15", 10, 1.96))
        self.assertTrue(entry_allowed("BTC15", 10, 1.93))
        self.assertFalse(entry_allowed("BTC15", 10, 1.92))  # below band
        self.assertTrue(entry_allowed("BTC15", 10, 2.10))
        self.assertTrue(entry_allowed("BTC15", 100, 1.95))
        self.assertFalse(entry_allowed("BTC15", 100, 1.80))  # below band
        self.assertFalse(entry_allowed("BTC15", 100, 2.51))  # above band
        self.assertTrue(entry_allowed("BTC15", 779, 2.10))  # before cutoff
        self.assertFalse(entry_allowed("BTC15", 899, 2.10))  # last 2m cutoff
        self.assertFalse(entry_allowed("BTC15", 901, 2.10))  # candle over

    def test_1h_band(self):
        self.assertTrue(entry_allowed("ETH1H", 60, 1.96))
        self.assertFalse(entry_allowed("ETH1H", 60, 1.92))  # below band
        self.assertTrue(entry_allowed("ETH1H", 60, 2.00))
        self.assertTrue(entry_allowed("ETH1H", 200, 2.50))
        self.assertFalse(entry_allowed("ETH1H", 200, 2.51))
        self.assertTrue(entry_allowed("ETH1H", 3299, 2.10))  # before cutoff
        self.assertFalse(entry_allowed("ETH1H", 3599, 2.10))  # last 5m cutoff
        self.assertFalse(entry_allowed("ETH1H", 3601, 2.10))

    def test_normal_retry_never_gives_up_before_candle_end(self):
        # Sifat 2026-12-21: normal entry retries again and again
        # for the whole candle until band is hit or candle ends.
        for pair, tf in (("BTC5M7", 300), ("ETH", 900),
                         ("ETH1H", 3600)):
            for elapsed in (0, tf // 2, tf - {300: 61, 900: 121, 3600: 301}[tf]):
                self.assertTrue(
                    entry_allowed(pair, elapsed, 2.00), (pair, elapsed))
                self.assertFalse(
                    entry_allowed(pair, elapsed, 1.92), (pair, elapsed))
            self.assertFalse(entry_allowed(pair, tf + 1, 2.00), pair)

    def test_normal_entry_retries_until_late_candle_band_hit(self):
        # Sifat 2026-12-21: "bar bar retry korbe theme thakbe na"
        # -- below-band skips never give up; a payout entering
        # 1.93x-2.50x near candle end still fills.
        class SeqClient:
            def __init__(self):
                self.payout = 1.50
                self.calls = 0

            def quote_for(self, pair, direction, stake, end_ms):
                self.calls += 1
                return {"payout": self.payout, "quote_id": "q1"}

        client = SeqClient()
        os.environ["PAPER_USE_QUOTES"] = "1"
        self.addCleanup(os.environ.pop, "PAPER_USE_QUOTES", None)
        t = make_trader(notify=lambda x: None,
                        live_client_factory=lambda: client)
        t.set_pairs({"ETH": True})
        t.start_paper()
        base = 1_700_000_100_000
        rnd = {"id": f"ETH-{base}", "pair": "ETH",
               "direction": "DOWN", "run_colour": "green", "step": 1,
               "state": "awaiting_entry", "candle_start_ms": base,
               "mode": "paper", "pnl": 0.0, "fills": [],
               "started_ms": base}
        t.active["ETH"] = rnd
        # Retry repeatedly for almost the whole 15m candle.
        for elapsed in range(0, 770, 10):
            t._try_entry("ETH", base + elapsed * 1000)
            self.assertEqual(rnd["state"], "awaiting_entry")
        self.assertGreater(client.calls, 70)  # kept retrying
        client.payout = 2.00  # enters band late in candle
        t._try_entry("ETH", base + 775_000)
        self.assertIn(rnd["state"],
                      ("awaiting_settle", "awaiting_verify"))
        t.stop()

    def test_entry_retry_every_2_seconds_and_live_payout(self):
        # Sifat 2026-12-21 14:31/14:32: normal retry every 2s
        # from candle start; Bot tab shows live payout while
        # entry pending.
        class SeqClient:
            def __init__(self):
                self.payout = 1.79
                self.calls = 0

            def quote_for(self, pair, direction, stake, end_ms):
                self.calls += 1
                return {"payout": self.payout, "quote_id": "q1"}

        client = SeqClient()
        os.environ["PAPER_USE_QUOTES"] = "1"
        self.addCleanup(os.environ.pop, "PAPER_USE_QUOTES", None)
        t = make_trader(notify=lambda x: None,
                        live_client_factory=lambda: client)
        self.addCleanup(t.stop)
        t.set_pairs({"ETH": True})
        t.start_paper()
        base = 1_700_000_100_000
        rnd = {"id": f"ETH-{base}", "pair": "ETH",
               "direction": "UP", "run_colour": "red", "step": 1,
               "state": "awaiting_entry", "candle_start_ms": base,
               "mode": "paper", "pnl": 0.0, "fills": [],
               "started_ms": base}
        t.active["ETH"] = rnd
        t._try_entry("ETH", base)            # first try immediate
        self.assertEqual(client.calls, 1)
        t._try_entry("ETH", base + 1_000)    # 1s: too soon
        self.assertEqual(client.calls, 1)
        client.payout = 1.85
        t._try_entry("ETH", base + 2_000)    # 2s: retry
        self.assertEqual(client.calls, 2)
        # Live payout exposed for Bot tab Entry pending view.
        rows = t._open_trades(base + 2_000)
        self.assertEqual(rows[0]["display_label"], "Entry pending")
        self.assertEqual(rows[0]["live_payout"], 1.85)
        self.assertIsNone(rows[0]["payout"])


class SettleWaitTest(unittest.TestCase):
    def test_near_flat_spot_waits_for_past_markets(self):
        # 2026-12-21 14:30 ETH: spot red -$0.22 but Binance
        # settled Up WIN; bot must not book loss/step 2 on the
        # spot fallback before the authoritative result lands.
        t = make_trader(notify=lambda x: None)
        self.addCleanup(t.stop)
        t.set_pairs({"ETH": True})
        t.start_paper()
        base = 1_700_000_100_000
        rnd = {"id": f"ETH-{base}", "pair": "ETH",
               "direction": "UP", "run_colour": "red", "step": 1,
               "state": "awaiting_settle", "candle_start_ms": base,
               "mode": "paper", "pnl": 0.0,
               "fills": [{"step": 1, "stake": 1.0,
                          "payout": 2.087}],
               "started_ms": base}
        t.active["ETH"] = rnd
        spot = {"start_ms": base, "colour": "red",
                "open_px": 1506.96, "close_px": 1506.74,
                "source": "spot-fallback"}
        t._on_candle("ETH", spot, base + 901_000)
        self.assertEqual(rnd["state"], "awaiting_settle")
        self.assertEqual(rnd["step"], 1)
        # Authoritative winner arrives: settle as WIN, no step 2.
        past = dict(spot, colour="green", source="binance-past",
                    open_px=0.0, close_px=0.0)
        t._on_candle("ETH", past, base + 960_000)
        self.assertNotIn("ETH", t.active)
        self.assertAlmostEqual(t.rounds[-1]["pnl"], 1.087)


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

    def test_settling_candle_not_counted_twice(self):
        # 2026-12-18 ETH: green,green -> DOWN win on red candle, then
        # feed replay of that red candle must not signal UP (needs
        # a second, distinct red candle).
        m = PairMachine("ETH")
        m.on_closed_candle(0, "green")
        ev = m.on_closed_candle(TF, "green")
        self.assertEqual(ev[0]["direction"], "DOWN")
        m.round_finished("red", candle_start_ms=2 * TF)
        self.assertEqual(m.on_closed_candle(2 * TF, "red"), [])
        ev = m.on_closed_candle(3 * TF, "red")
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
        trader.set_pairs({pair: True})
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

    def test_page_views_nav_and_theme(self):
        code, html = self.req("/")
        self.assertEqual(code, 200)
        for needle in ("view-home", "view-pnl", "view-bot", "view-card",
                       "view-settings", "bottomNav", "Prediction PnL",
                       "Bot Trade", "Bot PnL", "themeBtn", "body.light",
                       "pnlbot-theme", "colorScheme", "btnPaper",
                       "btnLive", "Start Demo", "cardBtn", "sendBtn",
                       "toast", "drawChart", "@keyframes rise",
                       "chartWrap", "chartTip", "chartX", "scrubTo",
                       "pointerdown", "touch-action:pan-y",
                       "Asia/Dhaka", "BTC1H", "ETH3",
                       "botCardBtn", "botCardRanges", "botCardModes",
                       "botSendBtn", "botDlBtn", "botShareBtn",
                       "Bot Trade Card", "/api/auto/card", "homeExtraStats",
                       "calGrid", "calPrev", "calNext", "setDaily",
                       "setPaperNotify", "/api/stats", "/api/calendar",
                       "/api/settings", "Win streak", "Calendar",
                       "view-history", "histList", "histFilters",
                       "/api/history", "homeRiskStats", "ddChart",
                       "Drawdown / Risk · Last 7 days",
                       "Max Drawdown", "setSound", "playSound",
                       "pnlbot-sound", 'range = "1d"',
                       'class="view show" id="view-home"'):
            self.assertIn(needle, html)
        # Prediction Wallet section removed from Home (Sifat 2026-12-17)
        for gone in ("walletCard", "walletOpen", "walletBal",
                     "Prediction Wallet", "/api/wallet", "loadWallet"):
            self.assertNotIn(gone, html)
        # History pair chips removed (Sifat 2026-12-17): only
        # All/Bot/My filter + range selector remain there.
        for gone in ("histPairs", "renderHistPairs", "histPair"):
            self.assertNotIn(gone, html)
        for needle in ("Profit by pair", "soundStyles", "Arcade",
                       "Minimal", "pnlbot-sound-style",
                       '"toggleOn"', '"toggleOff"', '"generate"',
                       '"send"', '"refresh"', '"unfilled"', '"error"',
                       '"calendar"', '"filter"', '"botStart"',
                       '"botStop"', '"liveAlert"', '"range"'):
            self.assertIn(needle, html)

    def test_profit_series_and_card_png_demo(self):
        code, body = self.req("/api/profit?range=7d")
        self.assertEqual(code, 200)
        d = json.loads(body)
        self.assertIn("series", d)
        self.assertGreaterEqual(len(d["series"]), 2)
        self.assertIn("buckets", d)
        self.assertGreaterEqual(len(d["buckets"]), 2)
        for b in d["buckets"]:
            for k in ("t", "end", "v", "change", "count", "kind"):
                self.assertIn(k, b)
        self.assertAlmostEqual(d["buckets"][-1]["v"], d["total"], places=2)
        code, body = self.req("/api/profit?range=1d")
        d1 = json.loads(body)
        self.assertTrue(all(b["kind"] == "hour" for b in d1["buckets"]))
        self.assertIn("win_rate", d)
        self.assertIn("best_pair", d)
        r = urllib.request.Request(self.base + "/api/card?range=7d")
        with urllib.request.urlopen(r, timeout=10) as resp:
            png = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get_content_type(), "image/png")
        self.assertTrue(png.startswith(b"\x89PNG"))
        code, body = self.req("/api/card/send",
                              {"range": "7d", "pair": ""})
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["ok"])
        # Bot Trade result card (demo): PNG + send, mode/range params.
        for path in ("/api/auto/card?range=1d&mode=live",
                     "/api/auto/card?range=7d&mode=paper",
                     "/api/auto/card"):
            r = urllib.request.Request(self.base + path)
            with urllib.request.urlopen(r, timeout=10) as resp:
                png = resp.read()
                self.assertEqual(resp.status, 200, path)
                self.assertEqual(resp.headers.get_content_type(),
                                 "image/png", path)
            self.assertTrue(png.startswith(b"\x89PNG"), path)
        code, body = self.req("/api/auto/card/send",
                              {"range": "1d", "mode": "live"})
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["ok"])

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
                               ("/api/card", None),
                               ("/api/card/send", {"range": "7d"}),
                               ("/api/auto/card?range=1d&mode=live", None),
                               ("/api/auto/card/send",
                                {"range": "1d", "mode": "live"}),
                               ("/api/profit", None),
                               ("/api/stats", None),
                               ("/api/calendar", None),
                               ("/api/card/date?date=2026-12-17", None),
                               ("/api/card/date/send",
                                {"date": "2026-12-17"}),
                               ("/api/settings", None),
                               ("/api/settings",
                                {"settings": {"daily_report": False}}),
                               ("/api/history", None),
                               ("/api/wallet", None)):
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


class PairSetTest(unittest.TestCase):
    def test_defaults_on_off(self):
        # Baked defaults = Sifat's screenshots 2026-12-17 23:53.
        t = make_trader()
        self.assertEqual(
            {k for k, v in t.pairs_on.items() if v},
            {"BTC5M7", "ETH5M7", "ETH5M4", "ETH5", "ETH",
             "BTC1H6", "ETH1H6"})
        # NVDA15 default_on is True but
        # the legacy auto_state.json copied on first boot may
        # carry an older saved toggle; prod state has it ON.
        for k in ("BTC", "BTC15", "ETH3", "ETH1H", "BTC1H"):
            self.assertFalse(t.pairs_on[k], k)
        for k in t.pair_stakes:
            want = {1: 2.0, 2: 4.0} if k in ("BTC1H6", "ETH1H6") \
                else {1: 1.0, 2: 2.0}
            self.assertEqual(t.pair_stakes[k], want, k)
        self.assertTrue(t.settings["advance_15m"])
        self.assertTrue(t.settings["advance_1h"])
        self.assertFalse(t.settings["advance_5m"])

    def test_pair_configs(self):
        from auto_trade import PAIRS
        self.assertEqual((PAIRS["BTC"]["tf_sec"], PAIRS["BTC"]["n"]), (300, 4))
        self.assertEqual((PAIRS["ETH"]["tf_sec"], PAIRS["ETH"]["n"]), (900, 2))
        self.assertEqual((PAIRS["ETH3"]["tf_sec"], PAIRS["ETH3"]["n"]), (900, 3))
        self.assertEqual((PAIRS["BTC1H"]["tf_sec"], PAIRS["BTC1H"]["n"]),
                         (3600, 2))
        # Band 1.93-2.50 whole candle, all timeframes
        # (Sifat 2026-12-21).
        self.assertTrue(entry_allowed("BTC", 100, 1.95))
        self.assertTrue(entry_allowed("BTC", 10, 1.95))
        self.assertFalse(entry_allowed("BTC", 10, 1.92))  # below band
        self.assertFalse(entry_allowed("BTC", 150, 1.80))
        self.assertTrue(entry_allowed("BTC", 239, 1.93))  # before cutoff
        self.assertFalse(entry_allowed("BTC", 299, 1.93))  # last 1m cutoff
        self.assertFalse(entry_allowed("BTC", 150, 2.51))  # above band
        self.assertFalse(entry_allowed("BTC", 301, 1.95))  # candle over
        self.assertFalse(entry_allowed("BTC1H", 200, 2.51))
        self.assertTrue(entry_allowed("BTC1H", 200, 2.50))

    def test_migration_resets_to_baked_defaults_once(self):
        # Old saved state (no defaults_version): toggles/stakes/
        # advance switches replaced by baked defaults ONCE; balance
        # and rounds preserved. After that, changes persist.
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump({"paper_balance": 61.5, "rounds": [], "entered": [],
                       "pairs_on": {"BTC15": True, "ETH5": False,
                                    "ETH1H": True},
                       "pair_stakes": {"BTC1H6": {"1": 1, "2": 2},
                                       "ETH5": {"1": 3, "2": 6}},
                       "settings": {"advance_5m": True,
                                    "advance_15m": False,
                                    "advance_1h": False,
                                    "sound": False}}, f)
        t = AutoTrader(state_file=path, notify=lambda x: None)
        self.assertEqual({k for k, v in t.pairs_on.items() if v},
                         {"BTC5M7", "ETH5M7", "ETH5M4", "ETH5",
                          "ETH", "BTC1H6", "ETH1H6", "NVDA15"})
        self.assertEqual(t.pair_stakes["BTC1H6"], {1: 2.0, 2: 4.0})
        self.assertEqual(t.pair_stakes["ETH1H6"], {1: 2.0, 2: 4.0})
        self.assertEqual(t.pair_stakes["ETH5"], {1: 1.0, 2: 2.0})
        self.assertFalse(t.settings["advance_5m"])
        self.assertTrue(t.settings["advance_15m"])
        self.assertTrue(t.settings["advance_1h"])
        self.assertFalse(t.settings["sound"])  # other settings kept
        self.assertEqual(t.paper_balance, 61.5)
        # His later changes persist (no second reset).
        t.set_pairs({"BTC15": True, "ETH5": False})
        t.set_stakes("ETH5", 3, 6)
        t.set_settings({"advance_5m": True})
        t2 = AutoTrader(state_file=path, notify=lambda x: None)
        self.assertTrue(t2.pairs_on["BTC15"])
        self.assertFalse(t2.pairs_on["ETH5"])
        self.assertEqual(t2.pair_stakes["ETH5"], {1: 3.0, 2: 6.0})
        self.assertTrue(t2.settings["advance_5m"])

    def test_toggle_off_pair_and_persist(self):
        t = make_trader()
        t.set_pairs({"BTC": True, "BTC15": False})
        self.assertTrue(t.pairs_on["BTC"])
        self.assertFalse(t.pairs_on["BTC15"])
        t2 = AutoTrader(state_file=t.state_file, notify=lambda x: None)
        self.assertTrue(t2.pairs_on["BTC"])
        self.assertFalse(t2.pairs_on["BTC15"])

    def test_off_pair_never_trades(self):
        t = make_trader()
        t.start_paper()
        base = 1_700_000_100_000 - (1_700_000_100_000 % 300_000)
        candles = [candle(base + i * 300_000, "green") for i in range(6)]
        t.tick(base + 6 * 300_000 + 120_000,
               candles_by_pair={"BTC": candles})
        self.assertEqual(t.rounds, [])
        self.assertNotIn("BTC", t.active)

    def test_market_duration_matching(self):
        from binance_client import _duration_ok
        # Clock range in title: 5m market must not match 15m pair.
        title = "bitcoin up or down - december 17, 1:15am-1:20am et"
        self.assertTrue(_duration_ok({}, {}, title, 300))
        self.assertFalse(_duration_ok({}, {}, title, 900))
        title15 = "bitcoin up or down - december 17, 1:15am-1:30am et"
        self.assertTrue(_duration_ok({}, {}, title15, 900))
        self.assertFalse(_duration_ok({}, {}, title15, 300))
        # Explicit phrase + start/end fields.
        self.assertTrue(_duration_ok({}, {}, "eth up or down 1 hour", 3600))
        self.assertFalse(_duration_ok({}, {}, "eth up or down 1 hour", 900))
        m = {"startTime": 1_700_000_000_000, "endTime": 1_700_000_900_000}
        self.assertTrue(_duration_ok({}, m, "btc up or down", 900))
        self.assertFalse(_duration_ok({}, m, "btc up or down", 300))
        # Unknown duration: allowed, unique-candidate rule protects.
        self.assertTrue(_duration_ok({}, {}, "btc up or down", 900))


class BotCardTest(unittest.TestCase):
    """Bot Trade result card: bot ledger only, paper/live never mixed."""

    def trader_with_rounds(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        dhaka = ZoneInfo("Asia/Dhaka")

        def ms(y, mo, d, h=12, mi=0):
            return int(datetime(y, mo, d, h, mi, tzinfo=dhaka)
                       .timestamp() * 1000)
        self.ms = ms
        self.now = ms(2026, 12, 17, 13, 57)
        t = make_trader()
        t.rounds = [
            # live today: step1 win +0.92 (staked 1)
            {"id": "a", "pair": "BTC15", "direction": "DOWN", "mode": "live",
             "result": "WIN", "pnl": 0.92,
             "fills": [{"step": 1, "stake": 1.0, "payout": 1.92}],
             "started_ms": ms(2026, 12, 17, 10),
             "finished_ms": ms(2026, 12, 17, 10, 15)},
            # live today: STOP -3 (staked 1+2)
            {"id": "b", "pair": "ETH5", "direction": "UP", "mode": "live",
             "result": "STOP", "pnl": -3.0,
             "fills": [{"step": 1, "stake": 1.0, "payout": 2.0},
                       {"step": 2, "stake": 2.0, "payout": 2.0}],
             "started_ms": ms(2026, 12, 17, 11),
             "finished_ms": ms(2026, 12, 17, 11, 30)},
            # live today: step2 win +1.10 (staked 3, return 4.10)
            {"id": "c", "pair": "ETH1H", "direction": "UP", "mode": "live",
             "result": "WIN", "pnl": 1.10,
             "fills": [{"step": 1, "stake": 1.0, "payout": 2.0},
                       {"step": 2, "stake": 2.0, "payout": 2.05}],
             "started_ms": ms(2026, 12, 17, 12),
             "finished_ms": ms(2026, 12, 17, 13)},
            # paper today: must never mix into the live card
            {"id": "d", "pair": "BTC15", "direction": "UP", "mode": "paper",
             "result": "WIN", "pnl": 5.0,
             "fills": [{"step": 1, "stake": 1.0, "payout": 6.0}],
             "started_ms": ms(2026, 12, 17, 12),
             "finished_ms": ms(2026, 12, 17, 12, 15)},
            # live yesterday 23:15: in 7d/30d/all, not in 1d (Dhaka day)
            {"id": "e", "pair": "BTC15", "direction": "UP", "mode": "live",
             "result": "WIN", "pnl": 0.85,
             "fills": [{"step": 1, "stake": 1.0, "payout": 1.85}],
             "started_ms": ms(2026, 12, 16, 23),
             "finished_ms": ms(2026, 12, 16, 23, 15)},
            # live today unfilled: nothing staked, not counted
            {"id": "f", "pair": "BTC15", "direction": "UP", "mode": "live",
             "result": "UNFILLED", "pnl": 0.0, "fills": [],
             "started_ms": ms(2026, 12, 17, 9),
             "finished_ms": ms(2026, 12, 17, 9, 15)},
        ]
        return t

    def test_live_today_aggregation(self):
        from decimal import Decimal
        t = self.trader_with_rounds()
        s = t.bot_card_summary("1d", now_ms=self.now)  # mode auto -> live
        self.assertEqual(s["mode"], "live")
        self.assertEqual(s["total"], Decimal("-0.98"))
        self.assertEqual(s["cost"], Decimal("7.0"))    # total staked
        self.assertEqual(s["claim"], Decimal("6.02"))  # total return
        self.assertEqual((s["wins"], s["losses"], s["count"]), (2, 1, 3))
        self.assertEqual(s["period_start_ms"], self.ms(2026, 12, 17, 0, 0))

    def test_ranges_and_paper_separate(self):
        from decimal import Decimal
        t = self.trader_with_rounds()
        week = t.bot_card_summary("7d", mode="live", now_ms=self.now)
        self.assertEqual(week["total"], Decimal("-0.13"))
        self.assertEqual(week["count"], 4)
        self.assertEqual(week["period_start_ms"], self.ms(2026, 12, 11, 0, 0))
        month = t.bot_card_summary("30d", mode="live", now_ms=self.now)
        self.assertEqual(month["total"], Decimal("-0.13"))
        self.assertEqual(month["period_start_ms"],
                         self.ms(2026, 11, 18, 0, 0))
        allr = t.bot_card_summary("all", mode="live", now_ms=self.now)
        self.assertEqual(allr["total"], Decimal("-0.13"))
        self.assertEqual(allr["period_start_ms"],
                         self.ms(2026, 12, 16, 23, 15))
        paper = t.bot_card_summary("1d", mode="paper", now_ms=self.now)
        self.assertEqual(paper["mode"], "paper")
        self.assertEqual(paper["total"], Decimal("5.0"))
        self.assertEqual(paper["count"], 1)

    def test_default_paper_when_no_live_rounds(self):
        t = make_trader()
        self.assertEqual(t.bot_card_summary("1d")["mode"], "paper")
        self.assertEqual(t.bot_card_summary("1d")["count"], 0)

    def test_bot_card_title_and_png(self):
        from pnl_card import _title, render_bot_card
        t = self.trader_with_rounds()
        s = t.bot_card_summary("1d", now_ms=self.now)
        self.assertEqual(_title(s, "Bot Trade PnL"),
                         "Bot Trade PnL - December 17, 2026")
        s7 = t.bot_card_summary("7d", mode="paper", now_ms=self.now)
        self.assertEqual(_title(s7, "Bot Trade PnL"),
                         "Bot Trade PnL - December 11 - 17, 2026")
        for summary in (s, s7):
            png = render_bot_card(summary)
            self.assertTrue(png.startswith(b"\x89PNG"))
            self.assertGreater(len(png), 20000)  # real card, big text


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

    def test_chart_buckets_hourly_daily(self):
        from datetime import datetime
        from decimal import Decimal
        from zoneinfo import ZoneInfo
        from pnl import aggregate
        dhaka = ZoneInfo("Asia/Dhaka")

        def ms(y, mo, d, h, mi=0):
            return int(datetime(y, mo, d, h, mi, tzinfo=dhaka)
                       .timestamp() * 1000)

        def pos(settled, pnl):
            return {"title": "Bitcoin Up or Down", "market_title": "",
                    "settled_ms": settled, "pnl": Decimal(pnl),
                    "cost": Decimal(1), "claim": Decimal(1)}

        now = ms(2026, 12, 17, 13, 30)
        positions = [pos(ms(2026, 12, 17, 0, 30), "3"),
                     pos(ms(2026, 12, 17, 0, 45), "-1"),
                     pos(ms(2026, 12, 17, 5, 10), "4"),
                     pos(ms(2026, 12, 17, 13, 5), "-2"),
                     pos(ms(2026, 12, 15, 10, 0), "10"),
                     pos(ms(2026, 11, 20, 10, 0), "7")]
        day = aggregate(positions, "1d", now_ms=now)
        buckets = day["buckets"]
        self.assertEqual(len(buckets), 14)          # 00:00..13:00 hours
        self.assertTrue(all(b["kind"] == "hour" for b in buckets))
        self.assertEqual(buckets[0]["t"], ms(2026, 12, 17, 0))
        self.assertEqual(buckets[0]["change"], Decimal("2"))
        self.assertEqual(buckets[0]["count"], 2)
        self.assertEqual(buckets[5]["change"], Decimal("4"))
        self.assertEqual(buckets[13]["change"], Decimal("-2"))
        self.assertEqual(buckets[-1]["v"], day["total"])
        self.assertEqual(sum(b["change"] for b in buckets), day["total"])

        week = aggregate(positions, "7d", now_ms=now)
        wb = week["buckets"]
        self.assertTrue(all(b["kind"] == "6h" for b in wb))
        self.assertEqual(wb[0]["t"], ms(2026, 12, 11, 0))
        self.assertEqual(wb[-1]["v"], week["total"])
        self.assertEqual(sum(b["change"] for b in wb), week["total"])

        month = aggregate(positions, "30d", now_ms=now)
        mb = month["buckets"]
        self.assertEqual(len(mb), 30)
        self.assertTrue(all(b["kind"] == "day" for b in mb))
        self.assertEqual(mb[0]["t"], ms(2026, 11, 18, 0))
        self.assertEqual(mb[-1]["t"], ms(2026, 12, 17, 0))
        self.assertEqual(mb[-1]["v"], month["total"])
        self.assertEqual(sum(b["change"] for b in mb), month["total"])

        allb = aggregate(positions, "all", now_ms=now)["buckets"]
        self.assertEqual(allb[-1]["v"],
                         aggregate(positions, "all", now_ms=now)["total"])

    def test_card_title_date_range_no_pair(self):
        from datetime import datetime
        from decimal import Decimal
        from zoneinfo import ZoneInfo
        from pnl import aggregate
        from pnl_card import _title, render_card
        dhaka = ZoneInfo("Asia/Dhaka")

        def ms(y, mo, d, h=12):
            return int(datetime(y, mo, d, h, tzinfo=dhaka)
                       .timestamp() * 1000)

        def pos(settled, pnl):
            return {"title": "Bitcoin Up or Down", "market_title": "",
                    "settled_ms": settled, "pnl": Decimal(pnl),
                    "cost": Decimal(1), "claim": Decimal(1)}

        now = ms(2026, 12, 17, 13)
        positions = [pos(ms(2026, 12, 17), "3"), pos(ms(2026, 11, 20), "7")]
        self.assertEqual(_title(aggregate(positions, "1d", now_ms=now)),
                         "Prediction PnL - December 17, 2026")
        self.assertEqual(_title(aggregate(positions, "7d", now_ms=now)),
                         "Prediction PnL - December 11 - 17, 2026")
        self.assertEqual(_title(aggregate(positions, "30d", now_ms=now)),
                         "Prediction PnL - November 18 - December 17, 2026")
        self.assertEqual(_title(aggregate(positions, "all", now_ms=now)),
                         "Prediction PnL - November 20 - December 17, 2026")
        # Even a pair-filtered summary never puts a pair name on the card.
        pair_summary = aggregate(positions, "7d", now_ms=now,
                                 pair="BTC")
        self.assertNotIn("BTC", _title(pair_summary))
        self.assertTrue(render_card(pair_summary).startswith(b"\x89PNG"))

    def test_card_uses_bundled_fonts_no_system_fonts(self):
        # Railway has no system fonts; card must render big text from the
        # bundled TTFs alone (regression: tiny invisible text 2026-12-17).
        import pnl_card
        from card_fonts import font_bytes
        for name in ("NotoSans-Bold.ttf", "NotoSans-SemiBold.ttf",
                     "NotoSans-Medium.ttf", "NotoSans-Regular.ttf"):
            self.assertTrue(font_bytes(name), name)
        saved_dirs, saved_cache = pnl_card._FONT_DIRS, pnl_card._FONT_CACHE
        try:
            pnl_card._FONT_DIRS = []  # simulate Railway: no font files at all
            pnl_card._FONT_CACHE = {}
            font = pnl_card._font(pnl_card._SEMI, 138)
            self.assertEqual(font.size, 138)
            self.assertIn("Noto Sans", font.getname()[0])
            from PIL import Image, ImageDraw
            draw = ImageDraw.Draw(Image.new("RGB", (1600, 920)))
            # Big total must be hundreds of px wide, not tiny bitmap text.
            self.assertGreater(draw.textlength("+4.26", font=font), 300)
        finally:
            pnl_card._FONT_DIRS, pnl_card._FONT_CACHE = saved_dirs, saved_cache



class StatsCalendarTest(unittest.TestCase):
    def _pos(self):
        from datetime import datetime
        from decimal import Decimal
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Dhaka")
        def ms(y, mo, d, h=12):
            return int(datetime(y, mo, d, h, tzinfo=tz).timestamp() * 1000)
        rows = [  # (title, pnl, settled)
            ("BTC Up or Down 15m", "5", ms(2026, 12, 15)),
            ("BTC Up or Down 15m", "3", ms(2026, 12, 15, 13)),
            ("ETH Up or Down 15m", "-2", ms(2026, 12, 16)),
            ("ETH Up or Down 15m", "4", ms(2026, 12, 17)),
            ("BTC Up or Down 15m", "6", ms(2026, 12, 17, 14)),
            ("BTC Up or Down 15m", "1", ms(2026, 12, 17, 15)),
        ]
        return [{"title": t, "market_title": "", "pnl": Decimal(v),
                 "cost": Decimal("10"), "claim": Decimal("10") + Decimal(v),
                 "settled_ms": m} for t, v, m in rows]

    def test_streak_best_worst_top_pair(self):
        from pnl import compute_stats
        st = compute_stats(self._pos(), "all")
        self.assertEqual(st["current_streak"], 3)
        self.assertEqual(st["best_streak"], 3)
        self.assertEqual(st["best_day"]["date"], "2026-12-17")
        self.assertEqual(float(st["best_day"]["pnl"]), 11.0)
        self.assertEqual(st["worst_day"]["date"], "2026-12-16")
        self.assertEqual(float(st["worst_day"]["pnl"]), -2.0)
        self.assertEqual(st["top_pair_all"]["name"], "BTC 15m")
        self.assertEqual(float(st["top_pair_all"]["pnl"]), 15.0)

    def test_calendar_grouping_and_day_summary(self):
        from datetime import date
        from pnl import calendar_month, day_summary
        cal = calendar_month(self._pos(), 2026, 12)
        self.assertEqual(len(cal["days"]), 31)
        self.assertEqual(float(cal["total"]), 17.0)
        d17 = [d for d in cal["days"] if d["date"] == "2026-12-17"][0]
        self.assertEqual(float(d17["pnl"]), 11.0)
        self.assertEqual((d17["wins"], d17["losses"], d17["count"]), (3, 0, 3))
        self.assertEqual(d17["best_pair"]["name"], "BTC 15m")
        s = day_summary(self._pos(), date(2026, 12, 17))
        self.assertEqual(float(s["total"]), 11.0)
        self.assertEqual(s["count"], 3)
        from pnl_card import _date_range
        self.assertEqual(_date_range(s), "December 17, 2026")


class DailyReportTest(unittest.TestCase):
    def test_due_logic(self):
        os.environ.setdefault("TELEGRAM_BOT_TOKEN", "")
        import bot as botmod
        from datetime import datetime
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Dhaka")
        running = datetime(2026, 12, 17, 22, 0, tzinfo=tz)
        # Just after midnight, running since before midnight: send once.
        now = datetime(2026, 12, 18, 0, 1, tzinfo=tz)
        self.assertEqual(
            str(botmod.daily_report_due(now, "", started_at=running)),
            "2026-12-17")
        # Already sent (in-state dedupe): no duplicate.
        self.assertIsNone(botmod.daily_report_due(
            now, "2026-12-17", started_at=running))
        # Window edge 00:09 still sends; 00:10 does not.
        now = datetime(2026, 12, 18, 0, 9, tzinfo=tz)
        self.assertEqual(
            str(botmod.daily_report_due(now, "", started_at=running)),
            "2026-12-17")
        now = datetime(2026, 12, 18, 0, 10, tzinfo=tz)
        self.assertIsNone(botmod.daily_report_due(
            now, "", started_at=running))
        # Restart/update at 00:08, dedupe state lost: NO resend.
        now = datetime(2026, 12, 18, 0, 8, tzinfo=tz)
        self.assertIsNone(botmod.daily_report_due(
            now, "", started_at=now))
        # Restart at 00:01 after midnight send: no resend either.
        now = datetime(2026, 12, 18, 0, 1, tzinfo=tz)
        self.assertIsNone(botmod.daily_report_due(
            now, "", started_at=now))
        # No startup catch-up later in the day.
        for hour in (1, 9, 13):
            now = datetime(2026, 12, 18, hour, 0, tzinfo=tz)
            self.assertIsNone(botmod.daily_report_due(
                now, "2026-12-16", started_at=running))
        # Disabled: never.
        now = datetime(2026, 12, 18, 0, 1, tzinfo=tz)
        self.assertIsNone(botmod.daily_report_due(
            now, "", enabled=False, started_at=running))

    def test_summary_text_and_bot_day(self):
        import bot as botmod
        from datetime import date
        from pnl import day_summary
        pos = StatsCalendarTest()._pos()
        text = botmod.daily_summary_text(
            day_summary(pos, date(2026, 12, 17)), date(2026, 12, 17))
        self.assertIn("Daily Report", text)
        self.assertIn("+$11.00", text)
        self.assertIn("3W/0L", text)
        self.assertIn("Best pair", text)


class NotificationTest(unittest.TestCase):
    def test_paper_off_by_default_live_always(self):
        msgs = []
        t = make_trader(notify=msgs.append)
        self.assertTrue(t.settings["daily_report"])
        self.assertFalse(t.settings["paper_notifications"])
        t._notify_safe("paper entry", mode="paper")
        self.assertEqual(msgs, [])
        t._notify_safe("live entry", mode="live")
        self.assertEqual(msgs, ["live entry"])
        t.set_settings({"paper_notifications": True})
        t._notify_safe("paper entry", mode="paper")
        self.assertEqual(msgs[-1], "paper entry")
        # Persisted across restart; trading mode still stopped.
        t2 = AutoTrader(state_file=t.state_file, notify=lambda x: None)
        self.assertTrue(t2.settings["paper_notifications"])
        self.assertEqual(t2.mode, "stopped")

    def test_notify_failure_never_breaks(self):
        def boom(_):
            raise RuntimeError("telegram down")
        t = make_trader(notify=boom)
        t._notify_safe("live entry", mode="live")  # must not raise
        t.set_settings({"paper_notifications": True})
        t._notify_safe("paper entry", mode="paper")

    def test_paper_round_no_notification_by_default(self):
        msgs = []
        t = make_trader(notify=msgs.append)
        PaperSimTest().drive(t, ["green", "green", "red"])
        self.assertEqual(len(t.rounds), 1)
        self.assertEqual(msgs, [])  # paper entry+result muted
        msgs2 = []
        t2 = make_trader(notify=msgs2.append)
        t2.set_settings({"paper_notifications": True})
        PaperSimTest().drive(t2, ["green", "green", "red"])
        self.assertTrue(any("Paper trade" in m for m in msgs2), msgs2)
        self.assertTrue(any("Paper result" in m for m in msgs2), msgs2)

    def test_duplicate_finish_one_ledger_one_notification(self):
        # Regression 2026-12-17: duplicate "LIVE result ETH1H Down
        # UNFILLED" sent twice in one minute.
        msgs = []
        t = make_trader(notify=msgs.append)
        t.start_live(confirm=True)
        msgs.clear()
        rnd = {"id": "ETH1H-123", "pair": "ETH1H", "direction": "DOWN",
               "run_colour": "green", "step": 1,
               "state": "awaiting_entry", "candle_start_ms": 123,
               "mode": "live", "pnl": 0.0, "fills": [],
               "started_ms": 123}
        t.active["ETH1H"] = rnd
        t._finish_round("ETH1H", rnd, filled=False, last_colour="green")
        t._finish_round("ETH1H", rnd, filled=False, last_colour="green")
        t._finish_round("ETH1H", rnd, filled=False, last_colour="green")
        self.assertEqual(len(t.rounds), 1)
        results = [m for m in msgs if "LIVE result" in m]
        self.assertEqual(len(results), 1, msgs)
        # Dedupe survives restart via persisted state.
        msgs2 = []
        t2 = AutoTrader(state_file=t.state_file, notify=msgs2.append)
        t2._finish_round("ETH1H", dict(rnd), filled=False,
                         last_colour="green")
        self.assertEqual(len(t2.rounds), 1)
        self.assertEqual(msgs2, [])

    def test_stale_history_replay_no_phantom_unfilled(self):
        # After restart the feed returns ~12 old buckets at once; old
        # signals whose entry window passed must not become UNFILLED
        # rounds/notifications (the 16:47 duplicate's root cause).
        msgs = []
        t = make_trader(notify=msgs.append)
        t.set_pairs({"BTC15": True})
        t.set_settings({"paper_notifications": True})
        t.start_paper()
        base = 1_700_000_100_000 - (1_700_000_100_000 % TF)
        colours = ["green", "green", "red", "red",
                   "green", "green", "red", "red"]
        candles = [candle(base + i * TF, c)
                   for i, c in enumerate(colours)]
        now = base + 20 * TF  # long after every entry window
        t.tick(now, candles_by_pair={"BTC15": candles})
        self.assertEqual(t.rounds, [])
        self.assertEqual([m for m in msgs if "result" in m], [])

    def test_unfilled_reason_formatting(self):
        self.assertEqual(entry_block_reason("ETH1H", 300, 1.62),
                         "payout 1.62x below 1.93x band")
        self.assertEqual(entry_block_reason("ETH1H", 300, 3.10),
                         "payout 3.10x above 2.50x band max")
        self.assertIn("below 1.93x band",
                      entry_block_reason("ETH1H", 60, 1.92))
        self.assertEqual(entry_block_reason("ETH1H", 300, 2.10), "")

    def test_live_unfilled_notification_includes_reason(self):
        msgs = []

        class FakeClient:
            def quote_for(self, pair, direction, stake, end_ms):
                return {"payout": 1.62, "quote_id": "q1"}

        t = make_trader(notify=msgs.append,
                        live_client_factory=lambda: FakeClient())
        t.start_live(confirm=True)
        msgs.clear()
        base = 1_700_000_100_000
        rnd = {"id": f"ETH1H-{base}", "pair": "ETH1H",
               "direction": "DOWN", "run_colour": "green", "step": 1,
               "state": "awaiting_entry", "candle_start_ms": base,
               "mode": "live", "pnl": 0.0, "fills": [],
               "started_ms": base}
        t.active["ETH1H"] = rnd
        t._try_entry("ETH1H", base + 300_000)  # payout below band
        self.assertEqual(rnd["state"], "awaiting_entry")
        t._finish_round("ETH1H", rnd, filled=False, last_colour="green")
        results = [m for m in msgs if "LIVE result" in m]
        self.assertEqual(len(results), 1, msgs)
        self.assertIn("UNFILLED · payout 1.62x below 1.93x band",
                      results[0])
        self.assertEqual(t.rounds[0]["reason"],
                         "payout 1.62x below 1.93x band")
        self.assertEqual(t.rounds[0]["last_payout"], 1.62)


class StatsCalendarApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.auto = make_trader(demo=True)
        os.environ["PORT"] = "18097"
        cls.srv = webapp.start_webapp_thread(
            mock_positions, demo=True, token="", allowed_id="",
            auto=cls.auto)
        cls.base = "http://127.0.0.1:18097"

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
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_stats_calendar_settings_date_card(self):
        code, body = self.req("/api/stats?range=7d")
        self.assertEqual(code, 200)
        st = json.loads(body)
        for k in ("current_streak", "best_streak", "best_day",
                  "worst_day", "top_pair_all", "top_pair_range"):
            self.assertIn(k, st)
        code, body = self.req("/api/calendar")
        self.assertEqual(code, 200)
        cal = json.loads(body)
        self.assertGreaterEqual(len(cal["days"]), 28)
        self.assertAlmostEqual(
            sum(d["pnl"] for d in cal["days"]), cal["total"], places=2)
        code, body = self.req("/api/calendar?month=2026-12")
        self.assertEqual(json.loads(body)["month"], 12)
        code, body = self.req("/api/settings")
        self.assertTrue(json.loads(body)["settings"]["daily_report"])
        code, body = self.req(
            "/api/settings", {"settings": {"daily_report": False,
                                           "paper_notifications": True}})
        s = json.loads(body)["settings"]
        self.assertFalse(s["daily_report"])
        self.assertTrue(s["paper_notifications"])
        code, png = self.req("/api/card/date?date=2026-12-17")
        self.assertEqual(code, 200)
        self.assertTrue(png.startswith(b"\x89PNG"))
        code, body = self.req("/api/card/date/send",
                              {"date": "2026-12-17"})
        self.assertTrue(json.loads(body)["ok"])




class StakeEditTest(unittest.TestCase):
    """Per-pair editable stakes (Sifat 2026-12-17)."""

    def test_validate_and_caps(self):
        from auto_trade import validate_stakes
        self.assertEqual(validate_stakes(1, 2), (1.0, 2.0))
        self.assertEqual(validate_stakes(0.5, 10), (0.5, 10.0))
        self.assertEqual(validate_stakes(5, 5), (5.0, 5.0))
        for bad in [(0.4, 2), (5.5, 6), (1, 10.5), (2, 1), ("x", 2),
                    (None, 2)]:
            with self.assertRaises(ValueError, msg=str(bad)):
                validate_stakes(*bad)

    def test_set_stakes_persist_and_status(self):
        t = make_trader()
        st = t.set_stakes("ETH5M7", 1.5, 3)
        self.assertEqual(st["pair_stakes"]["ETH5M7"],
                         {"step1": 1.5, "step2": 3.0, "max_loss": 4.5})
        # Other pairs untouched.
        self.assertEqual(st["pair_stakes"]["BTC15"]["step1"], 1.0)
        t2 = AutoTrader(state_file=t.state_file, notify=lambda x: None)
        self.assertEqual(t2.pair_stakes["ETH5M7"], {1: 1.5, 2: 3.0})
        with self.assertRaises(ValueError):
            t.set_stakes("NOPE", 1, 2)
        with self.assertRaises(ValueError):
            t.set_stakes("BTC15", 3, 2)  # step2 < step1

    def test_paper_round_uses_pair_stakes(self):
        t = make_trader()
        t.set_pairs({"BTC15": True})
        t.set_stakes("BTC15", 2, 4)
        t.start_paper()
        base = 1_700_000_100_000 - (1_700_000_100_000 % TF)
        # 2 green -> DOWN signal; entry candle green (loss step1),
        # next green again (loss step2) -> STOP at edited stakes.
        seq = ["green", "green", "green", "green"]
        candles = []
        for i, colour in enumerate(seq):
            candles.append(candle(base + i * TF, colour))
            now = base + (i + 1) * TF + 120_000
            t.tick(now, candles_by_pair={"BTC15": list(candles)})
        self.assertEqual(len(t.rounds), 1)
        r = t.rounds[0]
        self.assertEqual(r["result"], "STOP")
        self.assertEqual([f["stake"] for f in r["fills"]], [2.0, 4.0])
        self.assertEqual(r["pnl"], -6.0)


class NewPairsTest(unittest.TestCase):
    """ETH/BTC 5m N=7, NVDA 15m N=5, BTC/ETH 1H N=6."""

    def test_configs_distinct_keys(self):
        from auto_trade import PAIRS, pair_label
        expect = {"ETH5M7": (300, 7, "ETH 5m N=7"),
                  "BTC5M7": (300, 7, "BTC 5m N=7"),
                  "NVDA15": (900, 5, "NVDA 15m N=5"),
                  "BTC1H6": (3600, 6, "BTC 1H N=6"),
                  "ETH1H6": (3600, 6, "ETH 1H N=6"),
                  "ETH5M4": (300, 4, "Eth 5m n=4")}
        for k, (tf, n, label) in expect.items():
            self.assertEqual((PAIRS[k]["tf_sec"], PAIRS[k]["n"]), (tf, n), k)
            # All ON by default here (Eth 5m n=4 added ON,
            # Sifat 2026-12-21; NVDA toggle ON, US-hours gated).
            self.assertTrue(PAIRS[k]["default_on"], k)
            self.assertEqual(pair_label(k), label)
        # Existing pairs unchanged and distinct from the new ones.
        self.assertEqual(PAIRS["BTC"]["n"], 4)
        self.assertEqual(PAIRS["ETH1H"]["n"], 2)
        self.assertEqual(PAIRS["BTC1H"]["n"], 2)
        # One band 1.93-2.50 on every pair (Sifat 2026-12-21).
        for k in ("ETH5M7", "BTC", "NVDA15", "BTC1H6", "ETH"):
            self.assertEqual(PAIRS[k]["band"], (1.93, 2.50), k)
            self.assertEqual(PAIRS[k]["retry_sec"],
                             PAIRS[k]["tf_sec"], k)

    def test_5m_priority_reason(self):
        r = entry_block_reason("ETH5M7", 30, 1.80)
        self.assertIn("below 1.93x band", r)
        self.assertIn("below 1.93x band",
                      entry_block_reason("BTC5M7", 150, 1.60))
        self.assertEqual(entry_block_reason("BTC5M7", 230, 2.00), "")
        self.assertIn("last 1 min", entry_block_reason("BTC5M7", 290, 2.00))

    def test_nvda_yahoo_parse_mocked(self):
        from auto_trade import parse_yahoo_candles
        base = 1_700_000_100  # epoch sec, 15m aligned-ish
        base -= base % 900
        payload = {"chart": {"result": [{
            "timestamp": [base, base + 900, base + 1800, base + 2700],
            "indicators": {"quote": [{
                "open": [100.0, 101.0, None, 102.0],
                "close": [101.0, 100.5, 101.0, 103.0]}]}}]}}
        now_ms = (base + 2700) * 1000  # last bar still open
        out = parse_yahoo_candles(payload, 900, now_ms=now_ms)
        self.assertEqual(len(out), 2)  # None bar + open bar dropped
        self.assertEqual(out[0]["colour"], "green")
        self.assertEqual(out[1]["colour"], "red")
        self.assertEqual(parse_yahoo_candles({}, 900), [])
        self.assertEqual(parse_yahoo_candles(None, 900), [])

    def test_nvda_yahoo_extra_bar_keeps_real_open(self):
        # 2026-12-31: Yahoo appends an unaligned latest-price bar
        # (open == close) after the real still-open bar; it made
        # the current candle always green (Down showed Losing).
        from auto_trade import parse_yahoo_candles, parse_yahoo_current
        base = 1_700_000_100
        base -= base % 900
        payload = {"chart": {"result": [{
            "timestamp": [base, base + 617],
            "indicators": {"quote": [{
                "open": [135.82, 135.56],
                "close": [135.60, 135.56]}]}}]}}
        now_ms = (base + 700) * 1000
        cur = parse_yahoo_current(payload, 900, now_ms=now_ms)
        self.assertEqual(cur["open_px"], 135.82)
        self.assertEqual(cur["close_px"], 135.56)  # latest price
        closed = parse_yahoo_candles(
            payload, 900, now_ms=(base + 900) * 1000)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["colour"], "red")
        # Extra bar alone is not a candle.
        only_extra = {"chart": {"result": [{
            "timestamp": [base + 617],
            "indicators": {"quote": [{
                "open": [135.56], "close": [135.56]}]}}]}}
        self.assertIsNone(
            parse_yahoo_current(only_extra, 900, now_ms=now_ms))
        self.assertEqual(parse_yahoo_candles(
            only_extra, 900, now_ms=(base + 900) * 1000), [])


class YesterdayTest(unittest.TestCase):
    """Yesterday PnL: full Dhaka calendar day before today."""

    def _positions(self):
        from datetime import datetime, timedelta
        from decimal import Decimal
        from zoneinfo import ZoneInfo
        dhaka = ZoneInfo("Asia/Dhaka")
        now = datetime(2026, 12, 17, 13, 30, tzinfo=dhaka)
        def ms(dt):
            return int(dt.timestamp() * 1000)
        def pos(pnl, dt):
            return {"title": "Bitcoin Up or Down - December 16, "
                    "2:00PM-2:15PM", "market_title": "", "outcome": "Up",
                    "pnl": Decimal(pnl), "cost": Decimal("10"),
                    "claim": Decimal("10") + Decimal(pnl),
                    "settled_ms": ms(dt)}
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        rows = [
            pos("5", today - timedelta(hours=1)),      # yesterday 23:00
            pos("-2", today - timedelta(days=1)),      # yesterday 00:00
            pos("7", today + timedelta(hours=1)),      # today
            pos("9", today - timedelta(days=1, seconds=1)),  # day before
        ]
        return rows, ms(now)

    def test_yesterday_aggregate_bounds(self):
        from decimal import Decimal
        from pnl import aggregate
        rows, now_ms = self._positions()
        y = aggregate(rows, "yesterday", now_ms=now_ms)
        self.assertEqual(y["label"], "Yesterday")
        self.assertEqual(y["total"], Decimal("3"))   # 5 - 2 only
        self.assertEqual((y["wins"], y["losses"], y["count"]), (1, 1, 2))
        self.assertTrue(all(b["kind"] == "hour" for b in y["buckets"]))
        self.assertEqual(y["buckets"][-1]["v"], Decimal("3"))
        t = aggregate(rows, "1d", now_ms=now_ms)
        self.assertEqual(t["total"], Decimal("7"))

    def test_yesterday_history_and_bot_windows(self):
        from pnl import history_rows
        rows, now_ms = self._positions()
        h = history_rows(rows, [], range_key="yesterday", now_ms=now_ms)
        self.assertEqual(h["total"], 2)
        t = make_trader()
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        dhaka = ZoneInfo("Asia/Dhaka")
        today = datetime.now(dhaka).replace(
            hour=0, minute=0, second=0, microsecond=0)
        t.rounds = [
            {"id": "a", "pair": "BTC15", "direction": "DOWN",
             "mode": "paper", "result": "WIN", "pnl": 0.92,
             "fills": [{"step": 1, "stake": 1.0, "payout": 1.92}],
             "started_ms": 0,
             "finished_ms": int((today - timedelta(hours=2))
                                .timestamp() * 1000)},
            {"id": "b", "pair": "BTC15", "direction": "DOWN",
             "mode": "paper", "result": "WIN", "pnl": 0.92,
             "fills": [{"step": 1, "stake": 1.0, "payout": 1.92}],
             "started_ms": 0,
             "finished_ms": int((today + timedelta(hours=1))
                                .timestamp() * 1000)},
        ]
        bp = t.bot_pnl("paper")
        self.assertEqual(bp["windows"]["yesterday"], 0.92)
        self.assertEqual(bp["windows"]["today"], 0.92)
        card = t.bot_card_summary("yesterday", mode="paper")
        self.assertEqual(card["count"], 1)
        self.assertEqual(card["label"], "Yesterday")


class ObservationTest(unittest.TestCase):
    def test_observation_items(self):
        t=make_trader(); o=t.status()["observation"]
        for k in ("compare","quality","advance","miss_score","survival","regime","feed_alerts","planner"):
            self.assertIn(k,o)
        html=open("webapp.html").read()
        for txt in ("view-observation","Live vs Demo","Survival meter","Capital planner","Observe"):
            self.assertIn(txt,html)
        self.assertEqual(html.count('id="payoutGraph"'),1)
        self.assertEqual(html.count('id="missReport"'),1)

    def test_fill_quality_counts_final_steps_not_attempts(self):
        # Sifat Dec30: Fill Quality showed 47.1% because every
        # 2s retry attempt counted as unfilled. It must count
        # each round/step once by its final ledger outcome.
        t=make_trader()
        t.rounds=[
            {"id":"a","pair":"ETH","mode":"paper","result":"WIN",
             "pnl":0.92,"finished_ms":1700000000000,
             "fills":[{"step":1,"stake":1.0,"payout":1.92}]},
            {"id":"b","pair":"ETH","mode":"paper","result":"STOP",
             "pnl":-3.0,"finished_ms":1700000000000,
             "fills":[{"step":1,"stake":1.0,"payout":1.92},
                      {"step":2,"stake":2.0,"payout":1.92}]},
            {"id":"c","pair":"ETH","mode":"paper",
             "result":"UNFILLED","pnl":0.0,
             "finished_ms":1700000000000,"fills":[]},
            {"id":"d","pair":"ETH","mode":"paper",
             "result":"STEP2_UNFILLED","pnl":-1.0,
             "finished_ms":1700000000000,
             "fills":[{"step":1,"stake":1.0,"payout":1.92}]},
        ]
        # Retry attempts must not move the final-step rate.
        t.entry_decisions=(
            [{"mode":"paper","pair":"ETH","kind":"normal",
              "fill_result":"unfilled"}]*100
            +[{"mode":"paper","pair":"ETH","kind":"normal",
               "fill_result":"filled"}]*3)
        q=t.observation()["quality"]["paper"]
        self.assertEqual(q["filled_steps"],4)
        self.assertEqual(q["unfilled_steps"],2)
        self.assertEqual(q["final_steps"],6)
        self.assertEqual(q["fill_rate"],66.7)
        html=open("webapp.html").read()
        self.assertIn("Final filled / unfilled steps",html)

    def test_pair_drawdown_from_trade_history_by_mode(self):
        t=make_trader()
        def r(pair,mode,pnl,ms):
            return {"pair":pair,"mode":mode,"pnl":pnl,
                    "result":"WIN" if pnl>0 else "STOP",
                    "finished_ms":ms,
                    "fills":[{"step":1,"stake":1,"payout":2.0}]}
        t.rounds=[r("ETH","paper",5,1),r("ETH","paper",-3,2),
                  r("ETH","paper",-4,3),r("ETH","paper",1,4),
                  r("BTC15","paper",-2,5),
                  r("ETH","live",10,1),r("ETH","live",-1,2)]
        o=t.observation()["by_mode"]
        demo={x["pair"]:x for x in o["paper"]["pair_drawdown"]}
        live={x["pair"]:x for x in o["live"]["pair_drawdown"]}
        self.assertEqual(demo["ETH"]["max_drawdown"],7.0)
        self.assertEqual(demo["ETH"]["current_drawdown"],6.0)
        self.assertEqual(demo["ETH"]["pnl"],-1.0)
        self.assertEqual(demo["BTC15"]["max_drawdown"],2.0)
        self.assertEqual(live["ETH"]["max_drawdown"],1.0)
        self.assertEqual(o["paper"]["pair_drawdown"][0]["pair"],"ETH")
        html=open("webapp.html",encoding="utf-8").read()
        for txt in ("Drawdown by pair","obsPairDd","pair_drawdown"):
            self.assertIn(txt,html)

if __name__ == "__main__":
    unittest.main()


class HistoryWalletRiskTest(unittest.TestCase):
    def _setup(self):
        from datetime import datetime
        from decimal import Decimal
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Dhaka")
        def ms(d, h=12, mi=0):
            return int(datetime(2026, 12, d, h, mi,
                                tzinfo=tz).timestamp() * 1000)
        def pos(title, outcome, pnl, cost, t):
            return {"title": title, "market_title": "",
                    "outcome": outcome, "pnl": Decimal(pnl),
                    "cost": Decimal(cost),
                    "claim": Decimal(cost) + Decimal(pnl),
                    "settled_ms": t}
        positions = [
            pos("BTC Up or Down 15m", "Down", "0.92", "1", ms(17, 14, 15)),
            pos("BTC Up or Down 15m", "Up", "-5", "5", ms(17, 15)),
            pos("ETH Up or Down 15m", "Up", "3", "4", ms(16)),
        ]
        rounds = [
            {"id": "BTC15-1", "pair": "BTC15", "direction": "DOWN",
             "mode": "live", "result": "WIN", "pnl": 0.92,
             "fills": [{"step": 1, "stake": 1.0, "payout": 1.92}],
             "started_ms": ms(17, 14), "finished_ms": ms(17, 14, 15)},
            {"id": "ETH5-1", "pair": "ETH5", "direction": "UP",
             "mode": "paper", "result": "WIN", "pnl": 0.9,
             "fills": [{"step": 1, "stake": 1.0, "payout": 1.9}],
             "started_ms": ms(17, 13), "finished_ms": ms(17, 13, 15)},
        ]
        return positions, rounds, ms(17, 16)

    def test_history_bot_mine_matching_and_pagination(self):
        from pnl import history_rows
        positions, rounds, now = self._setup()
        h = history_rows(positions, rounds, "all", "all", now_ms=now)
        # 3 settled + 1 paper bot row
        self.assertEqual(h["total"], 4)
        bot = history_rows(positions, rounds, "all", "bot", now_ms=now)
        self.assertEqual(bot["total"], 2)  # live matched + paper
        modes = sorted(r["mode"] for r in bot["rows"])
        self.assertEqual(modes, ["live", "paper"])
        live_row = [r for r in bot["rows"] if r["mode"] == "live"][0]
        self.assertEqual(live_row["bot_pair"], "BTC15")
        self.assertEqual(live_row["outcome"], "Down")
        real = history_rows(positions, rounds, "all", "all",
                            now_ms=now, mode_key="real")
        self.assertEqual(real["total"], 3)
        self.assertTrue(all(r["mode"] != "paper" for r in real["rows"]))
        demo = history_rows(positions, rounds, "all", "all",
                            now_ms=now, mode_key="demo")
        self.assertEqual(demo["total"], 1)
        self.assertEqual(demo["rows"][0]["mode"], "paper")
        mine = history_rows(positions, rounds, "all", "mine",
                            now_ms=now)
        self.assertEqual(mine["total"], 2)
        self.assertTrue(all(r["source"] == "mine" for r in mine["rows"]))
        # Range + pair filter + pagination
        today = history_rows(positions, rounds, "1d", "all",
                             now_ms=now)
        self.assertEqual(today["total"], 3)  # Dec16 row excluded
        pair = history_rows(positions, rounds, "all", "all",
                            pair="BTC 15m", now_ms=now)
        self.assertEqual(pair["total"], 2)
        page = history_rows(positions, rounds, "all", "all",
                            offset=0, limit=2, now_ms=now)
        self.assertEqual(len(page["rows"]), 2)
        self.assertTrue(page["has_more"])
        # newest first
        self.assertGreaterEqual(h["rows"][0]["t"], h["rows"][-1]["t"])

    def test_drawdown_and_recovery(self):
        from datetime import datetime
        from decimal import Decimal
        from zoneinfo import ZoneInfo
        from pnl import compute_stats
        tz = ZoneInfo("Asia/Dhaka")
        def ms(d):
            return int(datetime(2026, 12, d, 12,
                                tzinfo=tz).timestamp() * 1000)
        # cum: +10, +4, -2 (dd 12 from peak 10), +3, +11 (recovered)
        pnls = [("10", 10), ("-6", 11), ("-6", 12), ("5", 13),
                ("8", 15)]
        positions = [{"title": "BTC Up or Down 15m", "market_title": "",
                      "outcome": "Up", "pnl": Decimal(v),
                      "cost": Decimal("10"),
                      "claim": Decimal("10") + Decimal(v),
                      "settled_ms": ms(d)} for v, d in pnls]
        r = compute_stats(positions, "all", now_ms=ms(15))["risk"]
        self.assertEqual(float(r["max_drawdown"]), 12.0)
        self.assertAlmostEqual(r["max_drawdown_pct"], 120.0)
        self.assertEqual(r["peak_date"], "2026-12-10")
        self.assertEqual(r["trough_date"], "2026-12-12")
        self.assertTrue(r["recovered"])
        self.assertEqual(r["recovery_days"], 3)  # Dec12 -> Dec15
        self.assertEqual(float(r["current_drawdown"]), 0.0)
        self.assertEqual(r["longest_losing_streak"], 2)
        self.assertEqual(r["longest_losing_days"], 2)
        self.assertEqual(len(r["dd_series"]), 5)
        # Not recovered variant
        r2 = compute_stats(positions[:4], "all", now_ms=ms(13))["risk"]
        self.assertFalse(r2["recovered"])
        self.assertIsNone(r2["recovery_days"])
        self.assertEqual(float(r2["current_drawdown"]), 7.0)
        # Window is last 7 Dhaka days: an older huge peak/trough must
        # NOT affect drawdown. Old: +100 (Dec1) then -90 (Dec2);
        # recent window (Dec11-17): +5, -2, +1 -> max DD 2.
        old_pos = [
            {"title": "BTC Up or Down 15m", "market_title": "",
             "outcome": "Up", "pnl": Decimal(v), "cost": Decimal("10"),
             "claim": Decimal("10") + Decimal(v),
             "settled_ms": ms(d)}
            for v, d in [("100", 1), ("-90", 2), ("5", 15),
                         ("-2", 16), ("1", 17)]]
        r3 = compute_stats(old_pos, "all", now_ms=ms(17))["risk"]
        self.assertEqual(r3["window"], "last_7_days")
        self.assertEqual(r3["window_start"], "2026-12-11")
        self.assertEqual(r3["window_end"], "2026-12-17")
        self.assertEqual(float(r3["max_drawdown"]), 2.0)
        self.assertEqual(r3["peak_date"], "2026-12-15")
        self.assertEqual(r3["trough_date"], "2026-12-16")
        self.assertTrue(all(s["date"] >= "2026-12-11"
                            for s in r3["dd_series"]))
        # Boundary: trade exactly at window start 00:00 Dhaka counts,
        # one ms before does not.
        from datetime import datetime as _dt
        start_ms = int(_dt(2026, 12, 11, tzinfo=tz).timestamp() * 1000)
        edge = [
            {"title": "BTC Up or Down 15m", "market_title": "",
             "outcome": "Up", "pnl": Decimal("50"),
             "cost": Decimal("10"), "claim": Decimal("60"),
             "settled_ms": start_ms - 1},
            {"title": "BTC Up or Down 15m", "market_title": "",
             "outcome": "Up", "pnl": Decimal("4"),
             "cost": Decimal("10"), "claim": Decimal("14"),
             "settled_ms": start_ms},
            {"title": "BTC Up or Down 15m", "market_title": "",
             "outcome": "Up", "pnl": Decimal("-1"),
             "cost": Decimal("10"), "claim": Decimal("9"),
             "settled_ms": ms(17)}]
        r4 = compute_stats(edge, "all", now_ms=ms(17))["risk"]
        self.assertEqual(float(r4["max_drawdown"]), 1.0)
        self.assertEqual(float(r4["peak_pnl"]), 4.0)

    def test_wallet_parsing(self):
        from binance_client import normalize_open_order, normalize_wallet
        w = normalize_wallet({"walletAddress": "0x1",
                              "availableBalance": "42.50",
                              "totalBalance": "50"})
        self.assertEqual(float(w["available"]), 42.5)
        self.assertEqual(float(w["total"]), 50.0)
        w = normalize_wallet({"assets": [
            {"asset": "BNB", "free": "1"},
            {"asset": "USDT", "free": "7.25"}]})
        self.assertEqual(float(w["available"]), 7.25)
        w = normalize_wallet({"walletAddress": "0x1"})
        self.assertIsNone(w["available"])  # never invent a balance
        o = normalize_open_order({"marketTitle": "BTC Up or Down 15m",
                                  "outcomeName": "Down",
                                  "totalCost": "1",
                                  "currentValue": "1.42"})
        self.assertEqual(float(o["pnl"]), 0.42)
        self.assertEqual(o["outcome"], "Down")

    def test_sound_setting_default_on_and_persist(self):
        trader = make_trader(demo=True)
        self.assertTrue(trader.settings["sound"])
        trader.set_settings({"sound": False})
        self.assertFalse(trader.settings["sound"])
        trader2 = AutoTrader(state_file=trader.state_file,
                             notify=lambda t: None, demo=True)
        self.assertFalse(trader2.settings["sound"])


class PairGroupingTest(unittest.TestCase):
    """Sifat 2026-12-17: one PnL line per pair, e.g. BTC 15m = +$3."""

    def test_pair_name_from_binance_titles(self):
        from pnl import pair_name
        cases = {
            "Bitcoin Up or Down - December 13, 2:00AM-2:15AM": "BTC 15m",
            "Bitcoin Up or Down - December 13, 2AM-2:15": "BTC 15m",
            "Bitcoin Up or Down - August 11, 11:45AM-12:00PM": "BTC 15m",
            "Bitcoin Up or Down - December 12, 1:45PM-2": "BTC 15m",
            "Bitcoin Up or Down - December 12, 4PM ET": "BTC 1H",
            "Ethereum Up or Down - December 12, 4PM ET": "ETH 1H",
            "Ethereum Up or Down - December 13, 2:00AM-2:15AM": "ETH 15m",
            "NVIDIA Corporation Up or Down - December 1, "
            "9:45AM-10:00AM ET": "NVDA 15m",
            "NVIDIA Corporation Up or Down - December 1": "NVDA 1D",
            "Solana Up or Down - December 13, 2:00AM-2:05AM": "SOL 5m",
            "Apple Up or Down - December 13, 3:30PM-3:45PM": "AAPL 15m",
            "BTC Up or Down 15m": "BTC 15m",
            "ETH Up or Down 1h": "ETH 1H",
            "NVDA Up or Down": "NVDA",
            "Argentina vs. Austria - Exact Score":
                "Argentina vs. Austria",
            "Atalanta BC vs. Genoa CFC - More Markets":
                "Atalanta BC vs. Genoa CFC",
            "Arsenal FC vs. AFC Bournemouth":
                "Arsenal FC vs. AFC Bournemouth",
        }
        for title, want in cases.items():
            self.assertEqual(pair_name(title), want, title)
        # Timeframe may live in the market title, asset in the topic.
        self.assertEqual(
            pair_name("NVIDIA Corporation Up or Down - December 1",
                      "NVIDIA Up or Down - December 1, 9:45AM-10:00AM ET"),
            "NVDA 15m")

    def test_per_pair_aggregation_sums_to_total(self):
        from datetime import datetime
        from decimal import Decimal
        from zoneinfo import ZoneInfo
        from pnl import aggregate
        tz = ZoneInfo("Asia/Dhaka")
        now = int(datetime(2026, 12, 17, 16, tzinfo=tz).timestamp()
                  * 1000)
        def pos(title, pnl, h):
            t = int(datetime(2026, 12, 17, h, tzinfo=tz).timestamp()
                    * 1000)
            return {"title": title, "market_title": "", "outcome": "Up",
                    "pnl": Decimal(pnl), "cost": Decimal("10"),
                    "claim": Decimal("10") + Decimal(pnl),
                    "settled_ms": t}
        positions = [
            pos("Bitcoin Up or Down - December 17, 2:00AM-2:15AM", "3", 3),
            pos("Bitcoin Up or Down - December 17, 3:00AM-3:15AM", "-1", 4),
            pos("Ethereum Up or Down - December 17, 4PM ET", "-3", 5),
            pos("NVIDIA Corporation Up or Down - December 17, "
                "9:45AM-10:00AM ET", "5", 6),
            pos("Argentina vs. Austria - Exact Score", "2", 7),
            pos("Argentina vs. Austria - More Markets", "1", 8),
        ]
        s = aggregate(positions, "1d", now_ms=now)
        by_name = {p["name"]: p for p in s["pairs"]}
        self.assertEqual(set(by_name), {"BTC 15m", "ETH 1H", "NVDA 15m",
                                        "Argentina vs. Austria"})
        self.assertEqual(float(by_name["BTC 15m"]["pnl"]), 2.0)
        self.assertEqual(by_name["BTC 15m"]["count"], 2)
        self.assertEqual((by_name["BTC 15m"]["wins"],
                          by_name["BTC 15m"]["losses"]), (1, 1))
        self.assertEqual(float(by_name["ETH 1H"]["pnl"]), -3.0)
        self.assertEqual(float(by_name["NVDA 15m"]["pnl"]), 5.0)
        self.assertEqual(float(sum(p["pnl"] for p in s["pairs"])),
                         float(s["total"]))
        # Sorted by profit desc: NVDA first, ETH 1H last.
        self.assertEqual(s["pairs"][0]["name"], "NVDA 15m")
        self.assertEqual(s["pairs"][-1]["name"], "ETH 1H")

    def test_sound_style_setting_persist(self):
        trader = make_trader(demo=True)
        self.assertEqual(trader.settings["sound_style"], "soft")
        trader.set_settings({"sound_style": "arcade", "sound": False})
        self.assertEqual(trader.settings["sound_style"], "arcade")
        self.assertFalse(trader.settings["sound"])
        trader.set_settings({"sound_style": "bogus"})
        self.assertEqual(trader.settings["sound_style"], "arcade")
        trader2 = AutoTrader(state_file=trader.state_file,
                             notify=lambda t: None, demo=True)
        self.assertEqual(trader2.settings["sound_style"], "arcade")
        self.assertFalse(trader2.settings["sound"])


class _AdvanceQuoteClient:
    """Fake quotes: same-direction certainty + next-candle entry.

    quote_for(pair, direction, stake, end, allow_low_payout=True)
    is the current-candle certainty check; without the flag it is
    the next-candle advance order quote (paper, no order placed).
    """

    def __init__(self, same_payout=1.01, next_payout=2.10):
        self.same_payout = same_payout
        self.next_payout = next_payout
        self.calls = []

    def quote_for(self, pair, direction, stake, end_ms,
                  allow_low_payout=False):
        self.calls.append((pair, direction, end_ms, allow_low_payout))
        payout = self.same_payout if allow_low_payout \
            else self.next_payout
        if payout is None:
            return None
        return {"payout": payout, "quote_id": "q-adv"}


class AdvanceEntryTest(unittest.TestCase):
    """Advance entry payout rule (Sifat 2026-12-17, bound
    1.01x -> 1.04x 2026-12-19): same-direction payout
    1.00x-1.04x counts current candle as the Nth."""

    def setUp(self):
        os.environ["PAPER_USE_QUOTES"] = "1"

    def tearDown(self):
        os.environ.pop("PAPER_USE_QUOTES", None)

    def make_advance_trader(self, same_payout=1.01, next_payout=2.10,
                            **kw):
        client = _AdvanceQuoteClient(same_payout, next_payout)
        t = make_trader(live_client_factory=lambda: client, **kw)
        t._advance_client = client
        return t

    def find_entry(self, pair, tf_ms, pred):
        base = 1_700_000_100_000 - (1_700_000_100_000 % tf_ms)
        for k in range(500):
            entry = base + k * tf_ms
            if pred(simulated_payout(f"{pair}-{entry}-s1", pair)):
                return entry
        raise AssertionError("no entry start found")

    def drive_advance(self, trader, entry, pair="BTC15", tf_ms=TF,
                      run="green", move=0.3):
        """One closed run candle (N=2) + current -> advance check."""
        trader.set_pairs({pair: True})
        trader.start_paper()
        trader.set_settings({"paper_notifications": True})
        closed = [candle(entry - 2 * tf_ms, run)]
        current = {"start_ms": entry - tf_ms, "open_px": 100.0,
                   "close_px": 100.0 + (move if run == "green" else -move)}
        trader.tick(entry - 30_000, candles_by_pair={pair: closed},
                    current_by_pair={pair: current})
        return closed

    def test_signal_detection_payout_rule_both_directions(self):
        # Green run (N=2): current Up payout 1.00-1.04 -> advance DOWN.
        m = PairMachine("BTC15")
        m.on_closed_candle(0, "green")
        cur = {"start_ms": TF, "open_px": 100.0, "close_px": 100.05}
        for payout in (1.00, 1.005, 1.01, 1.02, 1.04):
            self.assertEqual(
                advance_signal("BTC15", m, cur, 2 * TF - 30_000,
                               payout), "DOWN", payout)
        # >1.04x: not certain enough, no advance (weak/strong move).
        # Boundary: 1.04 passes (above), 1.05 fails.
        for payout in (1.05, 1.10, 1.50, None):
            self.assertIsNone(
                advance_signal("BTC15", m, cur, 2 * TF - 30_000,
                               payout), payout)
        strong = {"start_ms": TF, "open_px": 100.0, "close_px": 101.0}
        self.assertIsNone(
            advance_signal("BTC15", m, strong, 2 * TF - 30_000, 1.05))
        # Too early in candle / opposite colour: no advance.
        self.assertIsNone(
            advance_signal("BTC15", m, cur, TF + 60_000, 1.01))
        opp = {"start_ms": TF, "open_px": 100.0, "close_px": 99.95}
        self.assertIsNone(
            advance_signal("BTC15", m, opp, 2 * TF - 30_000, 1.01))
        # Red run: current Down payout 1.00-1.04 -> advance UP.
        m2 = PairMachine("BTC15")
        m2.on_closed_candle(0, "red")
        cur_r = {"start_ms": TF, "open_px": 100.0, "close_px": 99.95}
        self.assertEqual(
            advance_signal("BTC15", m2, cur_r, 2 * TF - 30_000, 1.04),
            "UP")
        self.assertIsNone(
            advance_signal("BTC15", m2, cur_r, 2 * TF - 30_000, 1.05))

    def test_defaults_and_toggle_persist(self):
        t = make_trader(demo=True)
        self.assertTrue(t.settings["advance_15m"])
        self.assertTrue(t.settings["advance_1h"])
        self.assertFalse(t.settings["advance_5m"])
        t.set_settings({"advance_5m": True, "advance_15m": False})
        t2 = AutoTrader(state_file=t.state_file, notify=lambda x: None,
                        demo=True)
        self.assertTrue(t2.settings["advance_5m"])
        self.assertFalse(t2.settings["advance_15m"])
        self.assertTrue(t2.settings["advance_1h"])

    def test_paper_advance_fill_no_duplicate_win(self):
        msgs = []
        t = self.make_advance_trader(notify=msgs.append)
        entry = self.find_entry("BTC15", TF, lambda p: True)
        closed = self.drive_advance(t, entry)
        self.assertIn("BTC15", t.active)
        rnd = t.active["BTC15"]
        self.assertTrue(rnd["advance"])
        self.assertEqual(rnd["state"], "awaiting_settle")
        self.assertEqual(len(rnd["fills"]), 1)
        self.assertTrue(rnd["fills"][0]["advance"])
        self.assertTrue(any("ADVANCE" in m for m in msgs))
        # Signal candle closes green: normal trigger must NOT duplicate.
        closed = closed + [candle(entry - TF, "green")]
        t.tick(entry + 120_000, candles_by_pair={"BTC15": closed})
        self.assertEqual(len(t.active["BTC15"]["fills"]), 1)
        self.assertEqual(len(t.rounds), 0)
        # Entry candle red -> DOWN wins, ledger labelled ADVANCE.
        closed = closed + [candle(entry, "red")]
        t.tick(entry + TF + 120_000, candles_by_pair={"BTC15": closed})
        self.assertEqual(len(t.rounds), 1)
        self.assertEqual(t.rounds[0]["result"], "WIN")
        self.assertTrue(t.rounds[0]["advance"])
        self.assertFalse(t.rounds[0]["advance_flip"])
        t.stop()

    def test_step2_after_advance_loss(self):
        # Step2 paper entry quotes too (PAPER_USE_QUOTES): 2.10x.
        t = self.make_advance_trader()
        entry = self.find_entry("BTC15", TF, lambda p: True)
        closed = self.drive_advance(t, entry)
        closed = closed + [candle(entry - TF, "green"),
                           candle(entry, "green")]  # step1 DOWN loses
        t.tick(entry + TF + 120_000, candles_by_pair={"BTC15": closed})
        rnd = t.active["BTC15"]
        self.assertEqual(rnd["step"], 2)
        self.assertEqual(len(rnd["fills"]), 2)  # step2 entered normally
        closed = closed + [candle(entry + TF, "red")]  # step2 wins
        t.tick(entry + 2 * TF + 120_000,
               candles_by_pair={"BTC15": closed})
        self.assertEqual(t.rounds[0]["result"], "WIN")
        self.assertTrue(t.rounds[0]["advance"])
        self.assertEqual(len(t.rounds[0]["fills"]), 2)
        t.stop()

    def test_flip_at_close_noted_round_continues(self):
        msgs = []
        t = self.make_advance_trader(notify=msgs.append)
        entry = self.find_entry("BTC15", TF, lambda p: True)
        closed = self.drive_advance(t, entry)
        # Signal candle flips red at close: noted, round continues.
        closed = closed + [candle(entry - TF, "red")]
        t.tick(entry + 120_000, candles_by_pair={"BTC15": closed})
        self.assertTrue(t.active["BTC15"]["advance_flip"])
        self.assertTrue(any("flipped" in m for m in msgs))
        closed = closed + [candle(entry, "red")]
        t.tick(entry + TF + 120_000, candles_by_pair={"BTC15": closed})
        self.assertTrue(t.rounds[0]["advance_flip"])
        self.assertEqual(t.rounds[0]["result"], "WIN")
        t.stop()

    def test_low_payout_skips_advance_normal_entry_tries(self):
        # Advance quote 1.91x < 1.92x advance rule: skip advance;
        # normal entry keeps searching and fills once payout is
        # inside the 1.93x-2.50x band (Sifat 2026-12-21).
        t = self.make_advance_trader(next_payout=1.91)
        entry = self.find_entry("BTC15", TF, lambda p: True)
        closed = self.drive_advance(t, entry)
        self.assertNotIn("BTC15", t.active)  # advance skipped (<1.92x)
        # Normal trigger at candle open enters once in band.
        t._advance_client.next_payout = 2.00
        closed = closed + [candle(entry - TF, "green")]
        t.tick(entry + 120_000, candles_by_pair={"BTC15": closed})
        self.assertIn("BTC15", t.active)
        self.assertFalse(t.active["BTC15"].get("advance"))
        self.assertEqual(len(t.active["BTC15"]["fills"]), 1)
        t.stop()

    def test_5m_default_off_then_on(self):
        tf5 = 300_000
        entry = self.find_entry("BTC", tf5, lambda p: True)
        t = self.make_advance_trader()
        t.set_pairs({"BTC": True})
        t.start_paper()
        closed = [candle(entry - 4 * tf5, "green"),
                  candle(entry - 3 * tf5, "green"),
                  candle(entry - 2 * tf5, "green")]  # N-1 = 3
        current = {"start_ms": entry - tf5, "open_px": 100.0,
                   "close_px": 100.2}
        t.tick(entry - 20_000, candles_by_pair={"BTC": closed},
               current_by_pair={"BTC": current})
        self.assertNotIn("BTC", t.active)  # 5m advance OFF by default
        t.set_settings({"advance_5m": True})
        t.tick(entry - 15_000, candles_by_pair={"BTC": closed},
               current_by_pair={"BTC": current})
        self.assertIn("BTC", t.active)
        self.assertTrue(t.active["BTC"]["advance"])
        t.stop()

    def test_same_payout_above_104_no_advance(self):
        # 1.04 passes (signal test); 1.05 is outside certainty.
        t = self.make_advance_trader(same_payout=1.05)
        entry = self.find_entry("BTC15", TF, lambda p: True)
        self.drive_advance(t, entry)
        self.assertNotIn("BTC15", t.active)
        t.stop()

    def test_red_run_advance_up(self):
        t = self.make_advance_trader(same_payout=1.00)
        entry = self.find_entry("BTC15", TF, lambda p: True)
        self.drive_advance(t, entry, run="red")
        self.assertIn("BTC15", t.active)
        self.assertEqual(t.active["BTC15"]["direction"], "UP")
        self.assertTrue(t.active["BTC15"]["advance"])
        # Certainty quote was for DOWN (same direction as red run).
        self.assertIn(("BTC15", "DOWN", entry, True),
                      t._advance_client.calls)
        t.stop()

    def test_last_advance_logged_to_health(self):
        # Fired decision visible on /healthz without Telegram.
        t = self.make_advance_trader(same_payout=1.005)
        entry = self.find_entry("BTC15", TF, lambda p: True)
        self.drive_advance(t, entry)
        h = t.health()
        self.assertEqual(h["last_advance"]["pair"], "BTC15")
        self.assertEqual(h["last_advance"]["decision"], "fired")
        self.assertEqual(h["last_advance"]["same_direction"], "UP")
        self.assertAlmostEqual(
            h["last_advance"]["certainty_payout"], 1.005, places=3)
        self.assertEqual(h["advance_by_pair"]["BTC15"]["decision"],
                         "fired")
        t.stop()
        # Payout >1.04: decision + certainty logged, no advance.
        t2 = self.make_advance_trader(same_payout=1.05)
        self.drive_advance(t2, entry)
        h2 = t2.health()
        self.assertEqual(h2["last_advance"]["decision"],
                         "payout_outside_1_00_1_04")
        self.assertAlmostEqual(
            h2["last_advance"]["certainty_payout"], 1.05, places=3)
        self.assertNotIn("BTC15", t2.active)
        t2.stop()

    def test_paper_without_quotes_skips_advance(self):
        os.environ.pop("PAPER_USE_QUOTES", None)
        t = make_trader()  # no quote client at all
        entry = self.find_entry("BTC15", TF, lambda p: True)
        closed = self.drive_advance(t, entry)
        self.assertNotIn("BTC15", t.active)  # advance skipped
        # Normal paper entry still tries at candle open.
        closed = closed + [candle(entry - TF, "green")]
        t.tick(entry + 120_000, candles_by_pair={"BTC15": closed})
        self.assertIn("BTC15", t.active)
        self.assertFalse(t.active["BTC15"].get("advance"))
        t.stop()



class Step2AdvanceTest(unittest.TestCase):
    """Step 2 advance (Sifat 2026-12-18 20:54): step 1 certainly
    losing in last 60s (5m 30s) -> step 2 placed early on next
    candle; certainty 1.00x-1.06x, payout >=1.75x (2026-12-20).
    All timeframes, same toggles."""

    def setUp(self):
        os.environ["PAPER_USE_QUOTES"] = "1"

    def tearDown(self):
        os.environ.pop("PAPER_USE_QUOTES", None)

    def make_step2_trader(self, pair="BTC15", tf_ms=TF,
                          certainty=1.005, next_payout=2.10,
                          toggle=True, msgs=None):
        client = _AdvanceQuoteClient(certainty, next_payout)
        t = make_trader(live_client_factory=lambda: client,
                        notify=(msgs.append if msgs is not None
                                else lambda x: None))
        t._advance_client = client
        t.set_pairs({pair: True})
        t.start_paper()
        t.set_settings({"paper_notifications": True})
        from auto_trade import PAIRS, ADVANCE_SETTING_KEYS
        key = ADVANCE_SETTING_KEYS[PAIRS[pair]["tf_sec"]]
        t.set_settings({key: toggle})
        base = 1_700_000_100_000 - (1_700_000_100_000 % tf_ms)
        stake1 = t.stake_for(pair, 1)
        t.active[pair] = {
            "id": f"{pair}-{base}", "pair": pair,
            "direction": "DOWN", "run_colour": "green", "step": 1,
            "state": "awaiting_settle", "candle_start_ms": base,
            "mode": "paper", "pnl": 0.0,
            "fills": [{"step": 1, "stake": stake1, "payout": 2.0,
                       "simulated": False, "source": "binance-quote"}],
            "started_ms": base}
        m = t.machines[pair]
        m.in_round = True
        m.cooldown_colour = "green"
        m.run_colour, m.run_count = "green", PAIRS[pair]["n"]
        return t, base

    def tick_losing(self, t, pair, base, tf_ms, before_ms=19_000):
        current = {"start_ms": base, "open_px": 100.0,
                   "close_px": 100.3}  # green: DOWN step 1 losing
        t.tick(base + tf_ms - before_ms,
               candles_by_pair={pair: []},
               current_by_pair={pair: current})

    def test_fires_15m_then_step2_wins(self):
        msgs = []
        t, base = self.make_step2_trader(msgs=msgs)
        self.tick_losing(t, "BTC15", base, TF)
        rnd = t.active["BTC15"]
        self.assertTrue(rnd["step2_advance"])
        fill = rnd["step2_advance_fill"]
        self.assertEqual(fill["step"], 2)
        self.assertEqual(fill["stake"], 2.0)
        self.assertAlmostEqual(fill["payout"], 2.10)
        self.assertTrue(fill["advance"])
        self.assertTrue(any("ADVANCE" in m and "step 2" in m
                            for m in msgs))
        h = t.health()
        self.assertEqual(h["last_advance"]["step"], 2)
        self.assertEqual(h["last_advance"]["decision"], "fired")
        dec = [d for d in h["entry_decisions"]
               if d["kind"] == "advance" and d["step"] == 2]
        self.assertTrue(dec)
        self.assertAlmostEqual(dec[0]["next_payout"], 2.10)
        # Step 1 closes green (loss): transition, no normal entry.
        t.tick(base + TF + 120_000,
               candles_by_pair={"BTC15": [candle(base, "green")]})
        rnd = t.active["BTC15"]
        self.assertEqual(rnd["step"], 2)
        self.assertEqual(rnd["state"], "awaiting_settle")
        self.assertEqual(len(rnd["fills"]), 2)
        # Step 2 candle red: DOWN wins. PnL -1 + 2*(2.10-1) = +1.20.
        t.tick(base + 2 * TF + 120_000,
               candles_by_pair={"BTC15": [candle(base, "green"),
                                          candle(base + TF, "red")]})
        self.assertEqual(len(t.rounds), 1)
        self.assertEqual(t.rounds[0]["result"], "WIN")
        self.assertAlmostEqual(t.rounds[0]["pnl"], 1.20)
        self.assertTrue(t.rounds[0]["advance_step2"])
        self.assertFalse(t.rounds[0]["step2_advance_flip"])
        t.stop()

    def test_all_timeframes_fire(self):
        # Sifat 2026-12-18 20:56: 5m, 15m and 1H alike.
        for pair, tf_ms, before in (("BTC5M7", 300_000, 19_000),
                                    ("BTC15", TF, 19_000),
                                    ("BTC1H6", 3_600_000, 19_000)):
            t, base = self.make_step2_trader(pair=pair, tf_ms=tf_ms)
            self.tick_losing(t, pair, base, tf_ms, before)
            rnd = t.active[pair]
            self.assertTrue(rnd.get("step2_advance"), pair)
            self.assertEqual(rnd["step2_advance_fill"]["stake"],
                             t.stake_for(pair, 2), pair)
            self.assertEqual(t.health()["last_advance"]["step"], 2)
            t.stop()

    def test_certainty_106_fires_107_no_fire(self):
        # Step-2 certainty boundary: 1.06 passes, 1.07 fails.
        t, base = self.make_step2_trader(certainty=1.06)
        self.tick_losing(t, "BTC15", base, TF)
        self.assertTrue(t.active["BTC15"].get("step2_advance"))
        t.stop()
        t, base = self.make_step2_trader(certainty=1.07)
        self.tick_losing(t, "BTC15", base, TF)
        rnd = t.active["BTC15"]
        self.assertFalse(rnd.get("step2_advance"))
        self.assertEqual(
            t.health()["last_advance"]["decision"],
            "payout_outside_1_00_1_06")
        # Step 1 loses: normal step 2 entry fills (not advance).
        t.tick(base + TF + 120_000,
               candles_by_pair={"BTC15": [candle(base, "green")]})
        rnd = t.active["BTC15"]
        self.assertEqual(rnd["step"], 2)
        self.assertEqual(len(rnd["fills"]), 2)
        self.assertFalse(rnd["fills"][1].get("advance"))
        t.stop()

    def test_low_next_payout_skips_normal_fallback(self):
        # Sifat 2026-12-20: step-2 advance floor 1.75x, so the
        # skip case is now 1.74x.
        t, base = self.make_step2_trader(next_payout=1.74)
        self.tick_losing(t, "BTC15", base, TF, before_ms=2_000)
        rnd = t.active["BTC15"]
        self.assertFalse(rnd.get("step2_advance"))
        h = t.health()
        self.assertEqual(h["last_advance"]["decision"],
                         "entry_skipped")
        self.assertAlmostEqual(h["last_advance"]["next_payout"],
                               1.74)
        # Normal step 2 fallback tries, but 1.74x is also below
        # the normal 1.85x band: no fill booked.
        t.tick(base + TF + 120_000,
               candles_by_pair={"BTC15": [candle(base, "green")]})
        rnd = t.active["BTC15"]
        self.assertEqual(len(rnd["fills"]), 1)
        t.stop()

    def test_fires_at_175_step2_floor(self):
        # Sifat 2026-12-20: step-2 advance >= 1.75x (was 1.80x);
        # 1.75/1.7886/1.80 are below the normal 1.85x band yet
        # advance fires (1.7886x missed twice on 2026-12-20).
        for payout in (1.75, 1.7886, 1.80):
            t, base = self.make_step2_trader(next_payout=payout)
            # Inside the late window (~2s before candle end):
            # the 1.75x-1.80x band buys here (2026-12-20 17:53).
            self.tick_losing(t, "BTC15", base, TF, before_ms=2_000)
            rnd = t.active["BTC15"]
            self.assertTrue(rnd.get("step2_advance"), payout)
            self.assertAlmostEqual(
                rnd["step2_advance_fill"]["payout"], payout)
            t.stop()

    def test_175_band_waits_until_15s_before_end(self):
        # Sifat 2026-12-20 17:53, revised 21:03: 1.77x at T-30s
        # must NOT buy yet; from T-15s, still >= 1.75x, it buys
        # (earlier than the old T-2s so failures can retry).
        t, base = self.make_step2_trader(next_payout=1.77)
        self.tick_losing(t, "BTC15", base, TF, before_ms=30_000)
        rnd = t.active["BTC15"]
        self.assertFalse(rnd.get("step2_advance"))
        self.assertEqual(len(rnd["fills"]), 1)
        self.assertEqual(t.health()["last_advance"]["decision"],
                         "waiting_late_window")
        self.tick_losing(t, "BTC15", base, TF, before_ms=14_000)
        rnd = t.active["BTC15"]
        self.assertTrue(rnd.get("step2_advance"))
        self.assertAlmostEqual(
            rnd["step2_advance_fill"]["payout"], 1.77)
        t.stop()

    def test_175_band_retries_after_failed_try(self):
        # Sifat 2026-12-20 21:03: a failed try inside the last
        # ~15s must retry on the next tick, not sit idle until
        # candle end (21:00 single T-2s try failed, no retry).
        t, base = self.make_step2_trader(next_payout=None)
        self.tick_losing(t, "BTC15", base, TF, before_ms=14_000)
        self.assertFalse(t.active["BTC15"].get("step2_advance"))
        t._advance_client.next_payout = 1.77
        self.tick_losing(t, "BTC15", base, TF, before_ms=10_000)
        rnd = t.active["BTC15"]
        self.assertTrue(rnd.get("step2_advance"))
        self.assertAlmostEqual(
            rnd["step2_advance_fill"]["payout"], 1.77)
        t.stop()

    def test_182_waits_for_late_window(self):
        # Sifat 2026-12-20 21:15: ALL step-2 advance placement
        # waits until ~20s before candle close, even >= 1.80x.
        t, base = self.make_step2_trader(next_payout=1.82)
        self.tick_losing(t, "BTC15", base, TF, before_ms=30_000)
        self.assertFalse(t.active["BTC15"].get("step2_advance"))
        self.tick_losing(t, "BTC15", base, TF, before_ms=19_000)
        rnd = t.active["BTC15"]
        self.assertTrue(rnd.get("step2_advance"))
        self.assertAlmostEqual(
            rnd["step2_advance_fill"]["payout"], 1.82)
        t.stop()

    def test_payout_drops_below_175_by_late_window_skips(self):
        # 1.77x early (waits), drops to 1.70x by T-2s: no
        # advance buy; normal step 2 fallback proceeds.
        t, base = self.make_step2_trader(next_payout=1.77)
        self.tick_losing(t, "BTC15", base, TF, before_ms=30_000)
        self.assertFalse(t.active["BTC15"].get("step2_advance"))
        t._advance_client.next_payout = 1.70
        self.tick_losing(t, "BTC15", base, TF, before_ms=2_000)
        rnd = t.active["BTC15"]
        self.assertFalse(rnd.get("step2_advance"))
        self.assertEqual(len(rnd["fills"]), 1)
        self.assertEqual(t.health()["last_advance"]["decision"],
                         "entry_skipped")
        # Step 1 loses: normal step 2 entry tries (fills at
        # the mock payout once raised into band).
        t._advance_client.next_payout = 2.10
        t.tick(base + TF + 120_000,
               candles_by_pair={"BTC15": [candle(base, "green")]})
        rnd = t.active["BTC15"]
        self.assertEqual(rnd["step"], 2)
        self.assertEqual(len(rnd["fills"]), 2)
        self.assertFalse(rnd["fills"][1].get("advance"))
        t.stop()

    def test_flip_step1_wins_both_booked(self):
        t, base = self.make_step2_trader()
        self.tick_losing(t, "BTC15", base, TF)
        self.assertTrue(t.active["BTC15"]["step2_advance"])
        # Step 1 candle flips red at close: DOWN wins +$1.00, but
        # the placed step 2 trade is real and continues.
        t.tick(base + TF + 120_000,
               candles_by_pair={"BTC15": [candle(base, "red")]})
        rnd = t.active["BTC15"]
        self.assertEqual(rnd["step"], 2)
        self.assertTrue(rnd["step2_advance_flip"])
        self.assertAlmostEqual(rnd["pnl"], 1.0)
        self.assertEqual(len(rnd["fills"]), 2)
        # Step 2 wins too: +1.00 + 2*(2.10-1) = +3.20, one round.
        t.tick(base + 2 * TF + 120_000,
               candles_by_pair={"BTC15": [candle(base, "red"),
                                          candle(base + TF, "red")]})
        self.assertEqual(len(t.rounds), 1)
        self.assertAlmostEqual(t.rounds[0]["pnl"], 3.20)
        self.assertTrue(t.rounds[0]["step2_advance_flip"])
        t.stop()

    def test_toggle_off_no_fire(self):
        t, base = self.make_step2_trader(toggle=False)
        self.tick_losing(t, "BTC15", base, TF)
        self.assertFalse(t.active["BTC15"].get("step2_advance"))
        self.assertEqual(t._advance_client.calls, [])
        t.stop()

    def test_no_duplicate(self):
        t, base = self.make_step2_trader()
        self.tick_losing(t, "BTC15", base, TF)
        self.tick_losing(t, "BTC15", base, TF, before_ms=20_000)
        self.tick_losing(t, "BTC15", base, TF, before_ms=10_000)
        entry_quotes = [c for c in t._advance_client.calls
                        if not c[3]]
        # 1 entry quote; still exactly one placed step 2.
        self.assertEqual(len(entry_quotes), 1)
        self.assertTrue(t.active["BTC15"].get("step2_advance"))
        t.tick(base + TF + 120_000,
               candles_by_pair={"BTC15": [candle(base, "green")]})
        self.assertEqual(len(t.active["BTC15"]["fills"]), 2)
        t.stop()

    def test_live_pending_verify_then_filled(self):
        class Client(_VerifyClient):
            def certainty_payout(self, pair, direction, stake,
                                 end_ms):
                return {"payout": 1.005, "price": 0.995,
                        "source": "quote"}
        msgs = []
        client = Client([_verdict("pending"),
                         _verdict("filled", 2.0, "FILLED")],
                        payout=2.10)
        t = make_trader(live_client_factory=lambda: client,
                        notify=msgs.append)
        t.set_pairs({"BTC15": True})
        t.mode = "live"
        base = 1_700_000_100_000 - (1_700_000_100_000 % TF)
        t.active["BTC15"] = {
            "id": f"BTC15-{base}", "pair": "BTC15",
            "direction": "DOWN", "run_colour": "green", "step": 1,
            "state": "awaiting_settle", "candle_start_ms": base,
            "mode": "live", "pnl": 0.0,
            "fills": [{"step": 1, "stake": 1.0, "payout": 2.59,
                       "simulated": False,
                       "source": "binance-live"}],
            "started_ms": base}
        current = {"start_ms": base, "open_px": 100.0,
                   "close_px": 100.3}
        t.tick(base + TF - 19_000, candles_by_pair={"BTC15": []},
               current_by_pair={"BTC15": current})
        rnd = t.active["BTC15"]
        self.assertEqual(client.places, 1)
        self.assertTrue(rnd["step2_advance"])
        self.assertNotIn("step2_advance_fill", rnd)
        self.assertEqual(msgs, [])  # nothing notified unverified
        # Retry tick: guard held, never a duplicate order.
        t.tick(base + TF - 20_000, candles_by_pair={"BTC15": []},
               current_by_pair={"BTC15": current})
        self.assertEqual(client.places, 1)
        # Fill verified: stored, notified as ADVANCE step 2.
        t._process_pending_verify(base + TF - 10_000)
        rnd = t.active["BTC15"]
        self.assertIn("step2_advance_fill", rnd)
        self.assertTrue(any("ADVANCE" in m and "step 2" in m
                            for m in msgs))
        # Step 1 loss settles into the advance step 2.
        t.tick(base + TF + 120_000,
               candles_by_pair={"BTC15": [candle(base, "green")]})
        rnd = t.active["BTC15"]
        self.assertEqual(rnd["step"], 2)
        self.assertEqual(rnd["state"], "awaiting_settle")
        self.assertEqual(len(rnd["fills"]), 2)
        self.assertEqual(client.places, 1)
        t.stop()

    def test_live_pending_failed_rearms(self):
        class Client(_VerifyClient):
            def certainty_payout(self, pair, direction, stake,
                                 end_ms):
                return {"payout": 1.005, "price": 0.995,
                        "source": "quote"}
        msgs = []
        client = Client([_verdict("pending"),
                         _verdict("failed", 0.0, "FAILED"),
                         _verdict("filled", 2.0, "FILLED")],
                        payout=2.10)
        t = make_trader(live_client_factory=lambda: client,
                        notify=msgs.append)
        t.set_pairs({"BTC15": True})
        t.mode = "live"
        base = 1_700_000_100_000 - (1_700_000_100_000 % TF)
        t.active["BTC15"] = {
            "id": f"BTC15-{base}", "pair": "BTC15",
            "direction": "DOWN", "run_colour": "green", "step": 1,
            "state": "awaiting_settle", "candle_start_ms": base,
            "mode": "live", "pnl": 0.0,
            "fills": [{"step": 1, "stake": 1.0, "payout": 2.59,
                       "simulated": False,
                       "source": "binance-live"}],
            "started_ms": base}
        current = {"start_ms": base, "open_px": 100.0,
                   "close_px": 100.3}
        t.tick(base + TF - 19_000, candles_by_pair={"BTC15": []},
               current_by_pair={"BTC15": current})
        self.assertEqual(client.places, 1)
        t._process_pending_verify(base + TF - 15_000)
        rnd = t.active["BTC15"]
        self.assertFalse(rnd["step2_advance"])  # re-armed
        self.assertEqual(rnd["state"], "awaiting_settle")
        # Advance retry places again and fills verified.
        t.tick(base + TF - 10_000, candles_by_pair={"BTC15": []},
               current_by_pair={"BTC15": current})
        self.assertEqual(client.places, 2)
        self.assertIn("step2_advance_fill", t.active["BTC15"])
        t.stop()


class MarketMatchingAllPairsTest(unittest.TestCase):
    """All 12 pairs find their market in mocked Binance payloads."""

    def _topics(self):
        # Candle ending 2026-12-17 17:15 UTC = 12:15PM ET.
        def topic(title, token_up, end_ms=None, start_ms=None,
                  status="OPEN"):
            m = {"title": title, "tradingStatus": status,
                 "outcomes": [{"name": "Up", "tokenId": token_up},
                              {"name": "Down",
                               "tokenId": token_up + "-d"}]}
            if end_ms:
                m["endTime"] = end_ms
            if start_ms:
                m["startTime"] = start_ms
            return {"marketTopicTitle": title, "markets": [m]}
        end15 = 1797527700000   # 2026-12-17T17:15:00Z
        return end15, [
            topic("Bitcoin Up or Down - December 17, "
                  "12:10PM-12:15PM ET", "btc5"),
            topic("Ethereum Up or Down - December 17, "
                  "12:10PM-12:15PM ET", "eth5"),
            topic("Bitcoin Up or Down - December 17, "
                  "12:00PM-12:15PM ET", "btc15"),
            topic("Ethereum Up or Down - December 17, "
                  "12:00PM-12:15PM ET", "eth15"),
            topic("NVIDIA Corporation Up or Down - December 17, "
                  "12:00PM-12:15PM ET", "nvda15"),
            topic("Bitcoin Up or Down - December 17, 1PM ET", "btc1h"),
            topic("Ethereum Up or Down - December 17, 1PM ET", "eth1h"),
            topic("Solana Up or Down - December 17, "
                  "12:00PM-12:15PM ET", "sol15"),
            topic("Bitcoin Up or Down - December 17, "
                  "12:00PM-12:15PM ET", "btc15-closed",
                  status="CLOSED"),
        ]

    def test_all_14_pairs_both_directions(self):
        from binance_client import find_market_candidates
        from auto_trade import PAIRS
        end15, topics = self._topics()
        end1h = end15 + 45 * 60_000  # 18:00 UTC = 1PM ET
        want = {"BTC": (end15, "btc5"), "BTC5M7": (end15, "btc5"),
                "ETH5M7": (end15, "eth5"), "ETH5M4": (end15, "eth5"), "BTC15": (end15, "btc15"),
                "ETH5": (end15, "eth15"), "ETH": (end15, "eth15"),
                "ETH3": (end15, "eth15"), "NVDA15": (end15, "nvda15"), "NVDA15N3": (end15, "nvda15"),
                "BTC1H": (end1h, "btc1h"), "BTC1H6": (end1h, "btc1h"),
                "ETH1H": (end1h, "eth1h"), "ETH1H6": (end1h, "eth1h")}
        self.assertEqual(set(want), set(PAIRS))
        for pair, (end, token) in want.items():
            for direction, suffix in (("UP", ""), ("DOWN", "-d")):
                cands, dbg = find_market_candidates(
                    topics, PAIRS[pair], direction, end)
                self.assertEqual(len(cands), 1, (pair, direction, dbg))
                self.assertEqual(cands[0][2], token + suffix)

    def test_utc_title_and_epoch_fields(self):
        from binance_client import find_market_candidates, \
            parse_title_window
        from auto_trade import PAIRS
        end15, _ = self._topics()
        # UTC title, no ET marker: 17:00-17:15 UTC.
        topics = [{"title": "BTC Up or Down - December 17, "
                            "5:00PM-5:15PM",
                   "markets": [{"tradingStatus": "OPEN", "outcomes": [
                       {"name": "Up", "tokenId": "u"},
                       {"name": "Down", "tokenId": "d"}]}]}]
        cands, _ = find_market_candidates(topics, PAIRS["BTC15"],
                                          "UP", end15)
        self.assertEqual(len(cands), 1)
        self.assertEqual(parse_title_window(
            "NVIDIA Corporation Up or Down - December 17, "
            "12:00PM-12:15PM ET", end15),
            (end15 - 900_000, end15))

    def test_missing_and_ambiguous_skip(self):
        from binance_client import find_market_candidates
        from auto_trade import PAIRS
        end15, topics = self._topics()
        cands, dbg = find_market_candidates(
            topics, PAIRS["NVDA15"], "DOWN", end15 + 900_000)
        self.assertEqual(cands, [])
        self.assertGreaterEqual(dbg["asset"], 1)
        dup = topics + [topics[4]]
        cands, _ = find_market_candidates(dup, PAIRS["NVDA15"],
                                          "DOWN", end15)
        self.assertEqual(len(cands), 2)  # caller skips: ambiguous


class QuoteSanityTest(unittest.TestCase):
    """96.00x bug: insane quotes rejected, sane ~1.9x accepted,
    expired/wrong-window markets never matched."""

    END = 1797527700000  # 2026-12-17T17:15:00Z, 12:15PM ET

    def _topic(self, title, token="btc5"):
        return {"marketTopicTitle": title, "markets": [
            {"title": title, "tradingStatus": "OPEN",
             "outcomes": [{"name": "Up", "tokenId": token},
                          {"name": "Down", "tokenId": token + "-d"}]}]}

    def _client(self, topics_seq, quotes):
        from binance_client import BinancePredictionClient
        c = BinancePredictionClient.__new__(BinancePredictionClient)
        seq = list(topics_seq)
        c._market_topics = lambda asset: seq.pop(0) if len(seq) > 1 else seq[0]
        c._wallet_info = lambda: {"walletAddress": "0xabc",
                                  "walletId": "1"}
        pending = list(quotes)
        c._signed_request = lambda m, p, params=None: pending.pop(0)
        return c

    def _quote(self, payout, avg=None, stake=1):
        wei = 10 ** 18
        return {"quoteId": "q1", "amountIn": str(int(stake * wei)),
                "amountOut": str(int(payout * stake * wei)),
                "feeAmount": "0",
                "averagePrice": avg if avg is not None else 1 / payout}

    def test_96x_rejected_then_research_sane_accepted(self):
        bad = [self._topic("Bitcoin Up or Down - December 17, "
                           "12:10PM-12:15PM ET", "wrong")]
        good = [self._topic("Bitcoin Up or Down - December 17, "
                            "12:10PM-12:15PM ET", "btc5")]
        c = self._client([bad, good],
                         [self._quote(96.0), self._quote(1.92)])
        q = c.quote_for("BTC5M7", "DOWN", 1, self.END,
                        now_ms=self.END - 240_000)
        self.assertIsNotNone(q)
        self.assertAlmostEqual(q["payout"], 1.92, places=2)
        self.assertEqual(q["token_id"], "btc5-d")

    def test_96x_only_skips_with_detail_reason(self):
        topics = [self._topic("Bitcoin Up or Down - December 17, "
                              "12:10PM-12:15PM ET")]
        c = self._client([topics],
                         [self._quote(96.0), self._quote(96.0)])
        q = c.quote_for("BTC5M7", "DOWN", 1, self.END,
                        now_ms=self.END - 240_000)
        self.assertIsNone(q)
        self.assertIn("96.00x", c.last_market_reason)
        self.assertIn("Bitcoin Up or Down", c.last_market_reason)
        self.assertIn("UTC", c.last_market_reason)

    def test_correct_19x_accepted_first_try(self):
        topics = [self._topic("Bitcoin Up or Down - December 17, "
                              "12:10PM-12:15PM ET")]
        c = self._client([topics], [self._quote(1.90)])
        q = c.quote_for("BTC5M7", "DOWN", 1, self.END,
                        now_ms=self.END - 240_000)
        self.assertAlmostEqual(q["payout"], 1.90, places=2)

    def test_average_price_inconsistent_rejected(self):
        from binance_client import parse_quote, BinanceError
        with self.assertRaises(BinanceError):
            parse_quote(self._quote(1.92, avg=0.99), 1)
        # Percent / wei scaled averagePrice cross-checks fine.
        q = parse_quote(self._quote(1.92, avg=52.08), 1)
        self.assertAlmostEqual(q["payout"], 1.92, places=2)

    def test_low_payout_quote_only_when_allowed(self):
        # Advance certainty check: 1.01x quote parses only with
        # allow_low_payout; normal entry path still rejects <=1.01x.
        from binance_client import parse_quote, BinanceError
        with self.assertRaises(BinanceError):
            parse_quote(self._quote(1.00), 1)  # <=1x: sanity reject
        q = parse_quote(self._quote(1.01), 1, allow_low_payout=True)
        self.assertAlmostEqual(q["payout"], 1.01, places=2)
        q = parse_quote(self._quote(1.00), 1, allow_low_payout=True)
        self.assertAlmostEqual(q["payout"], 1.00, places=2)

    def test_expired_candle_and_wrong_window_not_matched(self):
        from binance_client import find_market_candidates
        from auto_trade import PAIRS
        topics = [self._topic("Bitcoin Up or Down - December 17, "
                              "12:10PM-12:15PM ET")]
        c = self._client([topics], [])
        q = c.quote_for("BTC5M7", "DOWN", 1, self.END,
                        now_ms=self.END + 1000)
        self.assertIsNone(q)
        self.assertIn("expired", c.last_market_reason)
        # Previous 5m candle (expiring) must not match this candle.
        prev = [self._topic("Bitcoin Up or Down - December 17, "
                            "12:05PM-12:10PM ET", "prev")]
        cands, _ = find_market_candidates(prev, PAIRS["BTC5M7"],
                                          "DOWN", self.END)
        self.assertEqual(cands, [])


class CertaintyPayoutTest(unittest.TestCase):
    """Advance certainty must not need a full-stake quote.

    Live ETH 2026-12-18 00:29: $1 same-direction quote failed
    Binance -9000 liquidity (outcome ~99% priced). Fix: $0.10 /
    $0.01 quote retries, then market outcome-price fallback.
    """

    END = QuoteSanityTest.END

    def _client(self, topics, signed):
        from binance_client import BinancePredictionClient
        c = BinancePredictionClient.__new__(BinancePredictionClient)
        c._market_topics = lambda asset: topics
        c._wallet_info = lambda: {"walletAddress": "0xabc",
                                  "walletId": "1"}
        c._signed_request = signed
        return c

    def _topic(self, up_price=None):
        up = {"name": "Up", "tokenId": "eth-up"}
        if up_price is not None:
            up["price"] = up_price
        title = "Ethereum Up or Down - December 17, 12:00PM-12:15PM ET"
        return [{"marketTopicTitle": title, "markets": [
            {"title": title, "tradingStatus": "OPEN",
             "outcomes": [up, {"name": "Down",
                               "tokenId": "eth-down"}]}]}]

    def test_9000_at_stake_then_small_quote_succeeds(self):
        from binance_client import BinanceError
        amounts = []

        def signed(method, path, params=None):
            amt = int(params["amountIn"]) / 10 ** 18
            amounts.append(round(amt, 2))
            if amt >= 1:
                raise BinanceError(
                    "Binance error -9000: The market lacks enough "
                    "liquidity for this trade. Please try a "
                    "smaller amount.")
            wei = 10 ** 18
            return {"quoteId": "q-small",
                    "amountIn": str(int(amt * wei)),
                    "amountOut": str(int(1.005 * amt * wei)),
                    "feeAmount": "0", "averagePrice": 0.995}

        c = self._client(self._topic(), signed)
        cert = c.certainty_payout("ETH", "UP", 1, self.END,
                                  now_ms=self.END - 30_000)
        self.assertEqual(amounts, [1.0, 0.1])
        self.assertAlmostEqual(cert["payout"], 1.005, places=3)
        self.assertEqual(cert["source"], "quote-small")
        self.assertAlmostEqual(cert["price"], 0.995, places=3)

    def test_all_quotes_9000_no_liquidity_beats_price(self):
        from binance_client import BinanceError

        def signed(method, path, params=None):
            raise BinanceError(
                "Binance error -9000: The market lacks enough "
                "liquidity for this trade.")

        c = self._client(self._topic(), signed)
        # List payload has no price; detail carries Up price 99.5%.
        c._detail_markets = lambda topic: [
            {"tradingStatus": "OPEN", "outcomes": [
                {"name": "Up", "tokenId": "eth-up", "price": 99.5},
                {"name": "Down", "tokenId": "eth-down",
                 "price": 0.5}]}]
        cert = c.certainty_payout("ETH", "UP", 1, self.END,
                                  now_ms=self.END - 30_000)
        # Market price is LAST: -9000 already decided certainty,
        # price (even a confirming 99.5%) is not consulted.
        self.assertEqual(cert["source"], "no-liquidity")
        self.assertIsNone(cert["price"])
        self.assertTrue(1.00 <= cert["payout"] <= 1.04)

    def test_no_liquidity_itself_is_certainty(self):
        # Sifat rule: -9000 on every quote + no price anywhere ->
        # certainty, advance fires (source makes basis explicit).
        from binance_client import BinanceError

        def signed(method, path, params=None):
            raise BinanceError(
                "Binance error -9000: The market lacks enough "
                "liquidity for this trade. Please try a "
                "smaller amount.")

        c = self._client(self._topic(), signed)
        c._detail_markets = lambda topic: []
        cert = c.certainty_payout("ETH", "UP", 1, self.END,
                                  now_ms=self.END - 30_000)
        self.assertEqual(cert["source"], "no-liquidity")
        self.assertTrue(1.00 <= cert["payout"] <= 1.04)
        self.assertIsNone(cert["price"])

    def test_liquidity_beats_contradicting_price(self):
        # Sifat order: quote -> no-liquidity certainty -> market
        # price LAST. -9000 quotes + price 0.90 (1.11x): price
        # must not veto; certainty stands.
        from binance_client import BinanceError

        def signed(method, path, params=None):
            raise BinanceError("Binance error -9000: liquidity")

        c = self._client(self._topic(up_price=0.90), signed)
        cert = c.certainty_payout("ETH", "UP", 1, self.END,
                                  now_ms=self.END - 30_000)
        self.assertEqual(cert["source"], "no-liquidity")
        self.assertTrue(1.00 <= cert["payout"] <= 1.04)

    def test_market_price_last_when_no_liquidity_signal(self):
        # Quotes fail WITHOUT -9000: only then market price.
        from binance_client import BinanceError

        def signed(method, path, params=None):
            raise BinanceError("Binance error -1000: internal")

        c = self._client(self._topic(up_price=0.995), signed)
        cert = c.certainty_payout("ETH", "UP", 1, self.END,
                                  now_ms=self.END - 30_000)
        self.assertEqual(cert["source"], "market-price")
        self.assertAlmostEqual(cert["price"], 0.995, places=3)

    def test_list_price_fallback_no_quote_needed(self):
        # Price already in list payload (wei scale): no detail call.
        c = self._client(self._topic(up_price=str(int(0.99 * 10**18))),
                         lambda *a, **k: (_ for _ in ()).throw(
                             AssertionError("quote must not run")))
        # Force quote path to fail over to price by breaking wallet:
        # certainty tries quote first, so instead test price reader.
        price = c.outcome_price_for("ETH", "UP", self.END,
                                    now_ms=self.END - 30_000)
        self.assertAlmostEqual(price, 0.99, places=3)

    # NVDA15 2026-12-18 22:30 Dhaka toast: advance certainty
    # search crossed candle close; OPEN list held only future
    # NVDA windows (seen 11, window 0). Title/window matching
    # itself is fine — expired candle must skip, not error.
    NVDA_END = 1797611400000  # 2026-12-18 22:30:00 Dhaka

    def _nvda_topics(self, include_current=True):
        def topic(start):
            title = ("NVDA Up or Down 15m NVIDIA Corporation "
                     "Up or Down - December 18, "
                     "11:15AM-11:30AM ET")
            return {"marketTopicTitle": title, "markets": [{
                "title": title, "tradingStatus": "OPEN",
                "symbol": "NVDAUSDT",
                "startTime": start, "endTime": start + 900_000,
                "outcomes": [
                    {"name": "Up", "tokenId": "nvda-up",
                     "price": 0.995},
                    {"name": "Down", "tokenId": "nvda-down",
                     "price": 0.005}]}]}
        starts = [self.NVDA_END + i * 900_000 for i in range(3)]
        if include_current:
            starts.insert(0, self.NVDA_END - 900_000)
        return [topic(s) for s in starts]

    def test_nvda_title_window_matches_before_expiry(self):
        c = self._client(self._nvda_topics(),
                         lambda *a, **k: (_ for _ in ()).throw(
                             AssertionError("quote must not run")))
        price = c.outcome_price_for(
            "NVDA15", "UP", self.NVDA_END,
            now_ms=self.NVDA_END - 30_000)
        self.assertAlmostEqual(price, 0.995, places=3)

    def test_nvda_expired_candle_skips_without_matching_error(self):
        # At/after close the current market is gone from OPEN
        # list; outcome price must report expired, never
        # "0 matching markets".
        c = self._client(
            self._nvda_topics(include_current=False),
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("quote must not run")))
        price = c.outcome_price_for(
            "NVDA15", "UP", self.NVDA_END,
            now_ms=self.NVDA_END + 370)
        self.assertIsNone(price)
        self.assertIn("expired", c.last_market_reason)
        self.assertNotIn("matching markets",
                         c.last_market_reason)
        cert = c.certainty_payout(
            "NVDA15", "UP", 1, self.NVDA_END,
            now_ms=self.NVDA_END + 370)
        self.assertIsNone(cert)
        self.assertIn("expired", c.last_market_reason)

    def test_advance_market_not_found_is_log_only_no_toast(self):
        # Advance skip: entry_decisions + /healthz last_errors,
        # but last_error (app toast) stays empty.
        class Client:
            last_market_reason = (
                "outcome price: 0 matching markets "
                "(seen 11, window 0); skipped")
            last_market_debug = {"pair": "NVDA15"}

            def certainty_payout(self, pair, direction, stake,
                                 end_ms):
                return None
        t = make_trader(live_client_factory=lambda: Client())
        t.set_pairs({"NVDA15": True})
        t.mode = "live"
        m = t.machines["NVDA15"]
        m.run_count = 4  # N-1 for N=5
        m.run_colour = "green"
        m.last_candle_start = self.NVDA_END - 2 * 900_000
        current = {"start_ms": self.NVDA_END - 900_000,
                   "open_px": 100.0, "close_px": 100.5}
        t._try_advance("NVDA15", self.NVDA_END - 30_000, current)
        self.assertEqual(t.last_error, "")  # no app toast
        errs = [e["error"] for e in t.health()["last_errors"]]
        self.assertTrue(any("advance market matching NVDA15"
                            in e for e in errs))
        self.assertEqual(t.last_advance["decision"],
                         "market_not_found")
        t.stop()


class FalseSignalSyncTest(unittest.TestCase):
    """2026-12-17 23:25 false BTC5M7: colour proxy + history replay."""

    def test_bucket_colour_uses_actual_open(self):
        # Real BTC 5m 22:55 + 23:10 Dhaka: open>close (red) but first
        # 1m close < close, so old proxy counted both green -> 7 run.
        base = 1_700_000_100_000 - (1_700_000_100_000 % 300_000)
        rows = []
        for b, (o, c1, close) in enumerate(
                [(45798.86, 45733.02, 45774.96),
                 (46262.69, 46132.04, 46133.81)]):
            for i in range(5):
                rows.append([base + b * 300_000 + i * 60_000,
                             str(o if i == 0 else c1), "0", "0",
                             str(c1 if i == 0 else close)])
        out = parse_klines_candles(rows, 300, base + 2 * 300_000)
        self.assertEqual([c["colour"] for c in out], ["red", "red"])
        cur = parse_klines_current(rows, 300, base + 60_000)
        self.assertEqual(cur["open_px"], 45798.86)

    def test_restart_replay_12_candles_no_signal_then_new_candle(self):
        t = make_trader()
        t.set_pairs({"BTC5M7": True})
        t.start_paper()
        base = 1_700_000_100_000 - (1_700_000_100_000 % 300_000)
        # 12 historical candles incl. a full 7-green run ending at
        # the latest closed candle: sync must not fire Down.
        colours = ["red"] * 5 + ["green"] * 7
        candles = [candle(base + i * 300_000, c)
                   for i, c in enumerate(colours)]
        now = base + 12 * 300_000 + 60_000  # inside entry candle
        t.tick(now, candles_by_pair={"BTC5M7": candles})
        self.assertNotIn("BTC5M7", t.active)
        self.assertEqual(t.rounds, [])
        # Same replay again: still nothing (no double count).
        t.tick(now + 60_000, candles_by_pair={"BTC5M7": candles})
        self.assertNotIn("BTC5M7", t.active)
        # Next candle green (run continues): cooldown, no re-entry.
        candles2 = candles + [candle(base + 12 * 300_000, "green")]
        t.tick(base + 13 * 300_000 + 60_000,
               candles_by_pair={"BTC5M7": candles2})
        self.assertNotIn("BTC5M7", t.active)

    def test_sync_run_then_new_candle_signals(self):
        t = make_trader()
        t.set_pairs({"BTC5M7": True})
        t.start_paper()
        base = 1_700_000_100_000 - (1_700_000_100_000 % 300_000)
        candles = [candle(base + i * 300_000, "green") for i in range(6)]
        t.tick(base + 6 * 300_000 + 60_000,
               candles_by_pair={"BTC5M7": candles})
        self.assertNotIn("BTC5M7", t.active)  # only 6 synced
        candles = candles + [candle(base + 6 * 300_000, "green")]
        t.tick(base + 7 * 300_000 + 60_000,
               candles_by_pair={"BTC5M7": candles})
        self.assertIn("BTC5M7", t.active)  # 7th closes after start
        self.assertEqual(t.active["BTC5M7"]["direction"], "DOWN")
        t.stop()

    def test_advance_after_sync_verified_run_and_stale_gap(self):
        t = make_trader()
        t.set_pairs({"BTC5M7": True})
        t.set_settings({"advance_5m": True})
        t.start_paper()
        base = 1_700_000_100_000 - (1_700_000_100_000 % 300_000)
        closed = [candle(base + i * 300_000, "green") for i in range(6)]
        current = {"start_ms": base + 6 * 300_000, "open_px": 100.0,
                   "close_px": 100.2}
        # Stale current (gap after synced run): no advance.
        stale = dict(current, start_ms=base + 9 * 300_000)
        t.tick(base + 10 * 300_000 - 20_000,
               candles_by_pair={"BTC5M7": closed},
               current_by_pair={"BTC5M7": stale})
        self.assertNotIn("BTC5M7", t.active)
        t.stop()

    def test_state_reload_resync_no_fire(self):
        t = make_trader()
        t.set_pairs({"BTC5M7": True})
        t.start_paper()
        base = 1_700_000_100_000 - (1_700_000_100_000 % 300_000)
        candles = [candle(base + i * 300_000, "green") for i in range(7)]
        t.tick(base + 7 * 300_000 + 60_000,
               candles_by_pair={"BTC5M7": candles})
        t.stop()
        t2 = AutoTrader(state_file=t.state_file, notify=lambda x: None)
        self.assertEqual(t2.mode, "stopped")
        t2.start_paper()
        t2.tick(base + 7 * 300_000 + 120_000,
                candles_by_pair={"BTC5M7": candles})
        self.assertNotIn("BTC5M7", t2.active)
        self.assertEqual(t2.rounds, [])
        t2.stop()


class PastMarketsTest(unittest.TestCase):
    """Binance Past Markets authoritative outcomes, mocked."""

    def _topic(self, title, winner=None, status="CLOSED",
               outcomes=None, end=None):
        m = {"title": title, "tradingStatus": status,
             "outcomes": outcomes or [{"name": "Up", "tokenId": "u"},
                                      {"name": "Down", "tokenId": "d"}]}
        if winner:
            m["winningOutcome"] = winner
        if end:
            m["endTime"] = end
        return {"marketTopicTitle": title, "markets": [m]}

    def test_past_candles_from_topics(self):
        from binance_client import past_candles_from_topics
        from auto_trade import PAIRS
        # 2026-12-17 17:15 UTC end = 12:15PM ET; hourly 1PM ET too.
        topics = [
            self._topic("Bitcoin Up or Down - December 17, "
                        "12:00PM-12:15PM ET", winner="Down"),
            self._topic("Bitcoin Up or Down - December 17, "
                        "11:45AM-12:00PM ET",
                        outcomes=[{"name": "Up", "isWinner": True},
                                  {"name": "Down"}]),
            self._topic("Bitcoin Up or Down - December 17, "
                        "12:15PM-12:30PM ET", winner="Up",
                        status="OPEN"),  # not settled: ignored
            self._topic("Ethereum Up or Down - December 17, "
                        "12:00PM-12:15PM ET", winner="Up"),  # wrong asset
        ]
        now = 1_766_000_000_000  # after Dec 17 2026 windows
        out = past_candles_from_topics(topics, PAIRS["BTC15"], now)
        self.assertEqual([c["colour"] for c in out], ["green", "red"])
        self.assertTrue(all(c["source"] == "binance-past" for c in out))
        self.assertEqual(out[1]["start_ms"] - out[0]["start_ms"], TF)

    def test_conflicting_past_outcomes_dropped(self):
        from binance_client import past_candles_from_topics
        from auto_trade import PAIRS
        title = ("Bitcoin Up or Down - December 17, "
                 "12:00PM-12:15PM ET")
        topics = [self._topic(title, winner="Up"),
                  self._topic(title, winner="Down")]
        out = past_candles_from_topics(
            topics, PAIRS["BTC15"], 1_766_000_000_000)
        self.assertEqual(out, [])

    def test_engine_past_overrides_spot_and_fallback_label(self):
        from auto_trade import PAIRS
        base = 1_700_000_100_000 - (1_700_000_100_000 % TF)

        class Feed:
            def closed_candles(self, symbol, tf):
                return [candle(base, "green")]  # spot says green

        class Client:
            def past_candles(self, cfg, now):
                return [{"start_ms": base, "colour": "red",
                         "open_px": 0.0, "close_px": 0.0,
                         "source": "binance-past"}]

        t = make_trader(feed=Feed(), live_client_factory=lambda: Client())
        out = t._candles_for("BTC15", PAIRS["BTC15"], base + TF)
        self.assertEqual(out[0]["colour"], "red")
        self.assertEqual(t.feed_source["BTC15"], "binance-past")

        class EmptyClient:
            def past_candles(self, cfg, now):
                return []

        t2 = make_trader(feed=Feed(),
                         live_client_factory=lambda: EmptyClient())
        out2 = t2._candles_for("BTC15", PAIRS["BTC15"], base + TF)
        self.assertEqual(out2[0]["colour"], "green")
        self.assertEqual(t2.feed_source["BTC15"], "spot-fallback")


class EnglishOnlyAppTest(unittest.TestCase):
    """App + bot messages: English only, no Bangla/Banglish text."""

    def test_no_bengali_script_in_app_or_bot(self):
        import re
        here = os.path.dirname(os.path.abspath(__file__))
        for name in ("webapp.html", "bot.py", "webapp.py",
                     "auto_trade.py"):
            with open(os.path.join(here, name), encoding="utf-8") as f:
                text = f.read()
            self.assertEqual(re.findall(r"[\u0980-\u09FF]", text), [],
                             name)


class FeedResilienceTest(unittest.TestCase):
    """2026-12-18 feed ETH1H HTTP 500 (1m limit=780): native
    interval, retry/backoff, fallback host, stale last-good."""

    class Resp:
        def __init__(self, status, payload=None, headers=None):
            self.status_code = status
            self._payload = payload
            self.headers = headers or {}

        def json(self):
            return self._payload

    def _feed(self, responses, clock):
        from auto_trade import BinanceFeed
        calls = []

        class Session:
            def get(self, url, params=None, headers=None, timeout=None):
                calls.append((url, dict(params or {})))
                r = responses.pop(0)
                if isinstance(r, Exception):
                    raise r
                return r

        sleeps = []
        feed = BinanceFeed(session=Session(),
                           sleep_fn=sleeps.append,
                           now_fn=lambda: clock[0])
        return feed, calls, sleeps, self.Resp

    def _rows(self, base, tf_ms, n, colour="green"):
        rows = []
        for i in range(n):
            o, c = (100.0, 101.0) if colour == "green" else (101.0, 100.0)
            rows.append([base + i * tf_ms, str(o), "0", "0", str(c)])
        return rows

    def test_native_interval_small_request(self):
        base = 1_700_000_100_000 - (1_700_000_100_000 % 3_600_000)
        clock = [base / 1000 + 13 * 3600 + 60]
        rows = self._rows(base, 3_600_000, 14)  # 13 closed + current
        Resp = self.Resp
        feed, calls, sleeps, _ = self._feed([Resp(200, rows)], clock)
        out = feed.closed_candles("ETHUSDT", 3600)
        self.assertEqual(len(out), 12)
        self.assertEqual(calls[0][1]["interval"], "1h")
        self.assertEqual(calls[0][1]["limit"], 13)  # not 780
        self.assertEqual(out[-1]["colour"], "green")

    def test_500_retry_then_success_same_host(self):
        base = 1_700_000_100_000 - (1_700_000_100_000 % 300_000)
        clock = [base / 1000 + 13 * 300 + 10]
        rows = self._rows(base, 300_000, 14, "red")
        Resp = self.Resp
        feed, calls, sleeps, _ = self._feed(
            [Resp(500), Resp(200, rows)], clock)
        out = feed.closed_candles("BTCUSDT", 300)
        self.assertEqual(out[-1]["colour"], "red")
        self.assertEqual(len(calls), 2)
        self.assertTrue(all("api.binance.com" in u for u, _ in calls))
        self.assertEqual(sleeps, [0.5])

    def test_500s_fall_back_to_vision_host(self):
        base = 1_700_000_100_000 - (1_700_000_100_000 % 900_000)
        clock = [base / 1000 + 13 * 900 + 10]
        rows = self._rows(base, 900_000, 14)
        Resp = self.Resp
        feed, calls, sleeps, _ = self._feed(
            [Resp(500), Resp(503), Resp(200, rows)], clock)
        out = feed.closed_candles("ETHUSDT", 900)
        self.assertEqual(len(out), 12)
        self.assertIn("data-api.binance.vision", calls[2][0])
        self.assertEqual(calls[2][1]["interval"], "15m")

    def test_429_retry_after_honoured(self):
        base = 1_700_000_100_000 - (1_700_000_100_000 % 300_000)
        clock = [base / 1000 + 13 * 300 + 10]
        rows = self._rows(base, 300_000, 14)
        Resp = self.Resp
        feed, calls, sleeps, _ = self._feed(
            [Resp(429, headers={"Retry-After": "2"}),
             Resp(200, rows)], clock)
        feed.closed_candles("BTCUSDT", 300)
        self.assertEqual(sleeps, [2.0])

    def test_stale_last_good_served_on_outage(self):
        from auto_trade import FeedError
        base = 1_700_000_100_000 - (1_700_000_100_000 % 3_600_000)
        clock = [base / 1000 + 13 * 3600 + 60]
        rows = self._rows(base, 3_600_000, 14)
        Resp = self.Resp
        feed, calls, sleeps, _ = self._feed(
            [Resp(200, rows)] + [Resp(500)] * 12, clock)
        good = feed.closed_candles("ETHUSDT", 3600)
        clock[0] += 120  # past fresh cache, feed now down
        stale = feed.closed_candles("ETHUSDT", 3600)
        self.assertEqual(stale, good)
        # Failure cooldown: immediate re-call does not refetch.
        n_calls = len(calls)
        self.assertEqual(feed.closed_candles("ETHUSDT", 3600), good)
        self.assertEqual(len(calls), n_calls)
        # Long outage: stale expires -> concise error, no URL.
        clock[0] += 3600
        with self.assertRaises(FeedError) as ctx:
            feed.closed_candles("ETHUSDT", 3600)
        self.assertNotIn("http", str(ctx.exception))

    def test_current_candle_native_and_stale_bucket_guard(self):
        from auto_trade import FeedError
        base = 1_700_000_100_000 - (1_700_000_100_000 % 900_000)
        clock = [(base + 14 * 900_000 + 60_000) / 1000]
        rows = self._rows(base, 900_000, 15)
        Resp = self.Resp
        feed, calls, sleeps, _ = self._feed(
            [Resp(200, rows)] + [Resp(500)] * 12, clock)
        cur = feed.current_candle("ETHUSDT", 900)
        self.assertEqual(cur["start_ms"], base + 14 * 900_000)
        self.assertEqual(calls[0][1]["limit"], 2)
        clock[0] += 30  # same bucket, feed down -> stale current
        self.assertEqual(feed.current_candle("ETHUSDT", 900), cur)
        clock[0] += 900  # next bucket: stale must not be served
        with self.assertRaises(FeedError):
            feed.current_candle("ETHUSDT", 900)


class ErrorAlertTest(unittest.TestCase):
    """Errors recorded for /healthz only, NEVER Telegram (Sifat)."""

    def test_recorded_deduped_never_sent_to_telegram(self):
        from auto_trade import ErrorAlerter
        sent, clock = [], [1_700_000_000.0]
        a = ErrorAlerter(sent.append, clock=lambda: clock[0])
        self.assertTrue(a.alert("feed ETH1H: feed HTTP 500"))
        clock[0] += 60
        self.assertTrue(a.alert("feed ETH1H: feed HTTP 500"))
        self.assertTrue(a.alert("feed BTC15: feed HTTP 500"))
        self.assertEqual(sent, [])  # nothing to Telegram, ever
        rows = a.recent_errors()
        self.assertEqual(len(rows), 2)  # deduped by text
        eth = [r for r in rows if "ETH1H" in r["error"]][0]
        self.assertEqual(eth["count"], 2)
        self.assertIn("T", eth["first_at"])
        self.assertGreater(eth["last_at"], eth["first_at"])

    def test_sanitize_strips_secrets_and_urls(self):
        from auto_trade import sanitize_error_text
        out = sanitize_error_text(
            "quote failed https://api.binance.com/sapi?signature="
            "abcdef0123456789abcdef0123456789&timestamp=1 "
            "apiKey=XYZSECRET123 token 123456789:AAEabcdefghijklmnopqrstuvwxyz123456")
        self.assertNotIn("abcdef0123456789", out)
        self.assertNotIn("XYZSECRET123", out)
        self.assertNotIn("AAEabcdefghijklmnopqrstuvwxyz", out)
        self.assertNotIn("api.binance.com", out)
        self.assertLessEqual(len(out), 180)

    def test_feed_error_recorded_not_sent_via_set_error(self):
        sent = []
        t = make_trader(notify=sent.append)
        t._set_error("feed ETH1H: feed HTTP 500")
        t._set_error("feed ETH1H: feed HTTP 500")
        self.assertEqual(sent, [])  # no Telegram error message
        rows = t.error_alerter.recent_errors()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["count"], 2)
        self.assertEqual(t.last_error, "feed ETH1H: feed HTTP 500")

    def test_market_matching_alerts_but_band_unfilled_does_not(self):
        sent = []
        t = make_trader(notify=sent.append)

        class NoMarket:
            last_market_reason = "market not found or ambiguous"

            def quote_for(self, *a, **k):
                return None

        t.live_client_factory = lambda: NoMarket()
        t._client_cache = NoMarket()
        rnd = {"id": "BTC15-1", "pair": "BTC15", "direction": "UP",
               "step": 1, "candle_start_ms": 0, "mode": "live"}
        self.assertIsNone(t._live_entry("BTC15", rnd, 1.0, 100))
        self.assertEqual(sent, [])  # recorded only, not Telegram
        self.assertTrue(any(
            "market matching BTC15" in r["error"]
            for r in t.error_alerter.recent_errors()))

        class BandQuote:
            last_market_reason = ""

            def quote_for(self, *a, **k):
                return {"payout": 1.50, "quote_id": "q"}

        sent.clear()
        before = len(t.error_alerter.recent_errors())
        t._client_cache = BandQuote()
        self.assertIsNone(t._live_entry("BTC15", rnd, 1.0, 100))
        self.assertEqual(sent, [])
        # Normal band UNFILLED is not recorded as an error.
        self.assertEqual(len(t.error_alerter.recent_errors()), before)
        self.assertIn("below", rnd["unfilled_reason"])


class HealthzTest(unittest.TestCase):
    """GET /healthz public, read-only, no secrets/PnL/user ids."""

    @classmethod
    def setUpClass(cls):
        cls.auto = make_trader(demo=True)
        cls.auto._set_error(
            "feed ETH1H: https://api.binance.com/x?signature="
            "abcdef0123456789abcdef0123456789 apiKey=XYZSECRET123")
        cls.auto.tick(1_700_000_000_000, candles_by_pair={})
        os.environ["PORT"] = "18096"
        from auto_trade import ErrorAlerter
        cls.bot_errors = ErrorAlerter()
        cls.bot_errors.alert("daily scheduler: RuntimeError: boom")
        # demo=False + token/allowed set: /healthz must work WITHOUT
        # Telegram initData auth (Muse cron, no Telegram login).
        cls.srv = webapp.start_webapp_thread(
            mock_positions, demo=False, token="123456:fake-token-value",
            allowed_id="999888777", auto=cls.auto,
            health_errors=cls.bot_errors.recent_errors)
        cls.base = "http://127.0.0.1:18096"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_healthz_shape_and_no_secrets(self):
        with urllib.request.urlopen(self.base + "/healthz",
                                    timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            raw = resp.read().decode()
        h = json.loads(raw)
        self.assertTrue(h["ok"])
        self.assertIn("uptime_sec", h)
        self.assertIn(h["mode"], ("stopped", "paper", "live"))
        self.assertIsInstance(h["pairs_on"], list)
        self.assertIn("ETH5M7", h["pairs_on"])
        self.assertIsNotNone(h["last_tick_at"])
        self.assertIn("last_tick_age_sec", h)
        self.assertIsInstance(h["feed_source"], dict)
        self.assertIn("last_advance", h)
        self.assertIsInstance(h["advance_by_pair"], dict)
        errs = [e["error"] for e in h["last_errors"]]
        self.assertTrue(any("feed ETH1H" in e for e in errs))
        self.assertTrue(any("daily scheduler" in e for e in errs))
        for e in h["last_errors"]:
            self.assertIn("count", e)
            self.assertIn("first_at", e)
            self.assertIn("last_at", e)
        # No secrets / balances / PnL / user ids anywhere.
        for bad in ("XYZSECRET123", "abcdef0123456789", "signature=",
                    "999888777", "fake-token-value", "balance", "pnl",
                    "stake", "token", "secret", "api_key", "user_id",
                    "chat_id", "allowed"):
            self.assertNotIn(bad, raw.lower(), bad)


class AdvanceNextCandleMatchingTest(unittest.TestCase):
    """2026-12-18 00:59 ETH: certainty 1.0096 but next-candle
    (01:00-01:15 Dhaka) market window 0 of 4 open ETH markets."""

    # 01:15 Dhaka Dec 18 = 19:15 UTC Dec 17 = 2:15PM ET Dec 17.
    END = 1797534900000

    def _topic(self, title, token="eth15", **market_kw):
        m = {"title": title, "tradingStatus": "OPEN",
             "outcomes": [{"name": "Up", "tokenId": token},
                          {"name": "Down", "tokenId": token + "-d"}]}
        m.update(market_kw)
        return {"marketTopicTitle": title, "markets": [m]}

    def test_title_variants_match_next_candle(self):
        from binance_client import find_market_candidates
        from auto_trade import PAIRS
        titles = [
            "Ethereum Up or Down - December 17, 2:00PM-2:15PM ET",
            # Bare title, no suffix: ET interpretation must match.
            "Ethereum Up or Down - December 17, 2:00PM-2:15PM",
            "Ethereum Up or Down - December 17, 19:00-19:15 UTC",
            "Ethereum Up or Down - December 18, 1:00AM-1:15AM UTC+6",
            # Bare Dhaka-local title.
            "Ethereum Up or Down - December 18, 1:00AM-1:15AM",
            "ETH Up or Down 15m - 2026-12-17 19:00-19:15 UTC",
            "Ethereum Up or Down - 18 December 2026, "
            "1:00AM-1:15AM Dhaka",
            "Ethereum Up or Down - Dec 17, 2026 2:00-2:15PM ET",
        ]
        for title in titles:
            cands, dbg = find_market_candidates(
                [self._topic(title)], PAIRS["ETH"], "DOWN", self.END)
            self.assertEqual(len(cands), 1, (title, dbg))
            self.assertEqual(cands[0][2], "eth15-d")

    def test_midnight_rollover_and_iso_fields(self):
        from binance_client import find_market_candidates, \
            parse_title_windows
        from auto_trade import PAIRS
        # Dec 17 11:45PM-12:00AM ET ends Dec 18 05:00 UTC.
        end = 1797570000000
        self.assertEqual(
            parse_title_windows(
                "Ethereum Up or Down - December 17, "
                "11:45PM-12:00AM ET", end),
            [(end - 900_000, end)])
        # ISO string epoch fields (no title window needed).
        topic = self._topic(
            "Ethereum Up or Down",
            startTime="2026-12-18T01:00:00+06:00",
            endTime="2026-12-18T01:15:00+06:00")
        cands, dbg = find_market_candidates(
            [topic], PAIRS["ETH"], "DOWN", self.END)
        self.assertEqual(len(cands), 1, dbg)

    def test_no_match_reason_lists_open_titles(self):
        from binance_client import BinancePredictionClient
        c = BinancePredictionClient.__new__(BinancePredictionClient)
        topics = [self._topic(
            "Ethereum Up or Down - December 17, 1:45PM-2:00PM ET",
            "eth-prev")]
        c._market_topics = lambda asset: topics
        c._wallet_info = lambda: {"walletAddress": "0xabc",
                                  "walletId": "1"}
        q = c.quote_for("ETH", "DOWN", 1, self.END,
                        now_ms=self.END - 60_000)
        self.assertIsNone(q)
        self.assertIn("window 0", c.last_market_reason)
        self.assertIn("titles:", c.last_market_reason)
        self.assertIn("1:45PM-2:00PM", c.last_market_reason)

    def test_fresh_retry_finds_late_listed_market(self):
        from binance_client import BinancePredictionClient
        c = BinancePredictionClient.__new__(BinancePredictionClient)
        seq = [[self._topic(
                    "Ethereum Up or Down - December 17, "
                    "1:45PM-2:00PM ET", "eth-prev")],
               [self._topic(
                    "Ethereum Up or Down - December 17, "
                    "2:00PM-2:15PM ET", "eth-next")]]
        calls = []

        def topics(asset):
            calls.append(asset)
            return seq[min(len(calls) - 1, 1)]
        c._market_topics = topics
        c._topics_cache = {"ETH": (0, seq[0])}
        c._wallet_info = lambda: {"walletAddress": "0xabc",
                                  "walletId": "1"}
        wei = 10 ** 18
        c._signed_request = lambda m, p, params=None: {
            "quoteId": "q1", "amountIn": str(wei),
            "amountOut": str(int(2.04 * wei)), "feeAmount": "0",
            "averagePrice": 1 / 2.04}
        q = c.quote_for("ETH", "DOWN", 1, self.END,
                        now_ms=self.END - 960_000, fresh_retry=True)
        self.assertIsNotNone(q)
        self.assertEqual(q["token_id"], "eth-next-d")
        self.assertEqual(len(calls), 2)  # fresh re-search happened
        self.assertNotIn("ETH", c._topics_cache)

    def test_advance_retries_until_market_lists(self):
        # Certainty proven tick 1, next-candle quote missing;
        # tick 2 (5s later, still before candle start) it lists.
        os.environ["PAPER_USE_QUOTES"] = "1"
        try:
            client = _AdvanceQuoteClient(same_payout=1.0096,
                                         next_payout=None)
            t = make_trader(live_client_factory=lambda: client)
            helper = AdvanceEntryTest()
            entry = helper.find_entry("BTC15", TF, lambda p: True)
            closed = helper.drive_advance(t, entry)
            self.assertNotIn("BTC15", t.active)
            self.assertEqual(t.last_advance["decision"],
                             "entry_skipped")
            client.next_payout = 2.10
            current = {"start_ms": entry - TF, "open_px": 100.0,
                       "close_px": 100.3}
            t.tick(entry - 25_000,
                   candles_by_pair={"BTC15": closed},
                   current_by_pair={"BTC15": current})
            self.assertIn("BTC15", t.active)
            self.assertTrue(t.active["BTC15"].get("advance"))
            self.assertEqual(t.last_advance["decision"], "fired")
            # Certainty quoted once, entry retried.
            certainty_calls = [c for c in client.calls if c[3]]
            self.assertEqual(len(certainty_calls), 1)
            t.stop()
        finally:
            os.environ.pop("PAPER_USE_QUOTES", None)


class GzipResponsiveSanityRetryTest(unittest.TestCase):
    def test_gzip_page_and_responsive_css(self):
        import gzip as gz
        auto = make_trader(demo=True)
        os.environ["PORT"] = "18101"
        srv = webapp.start_webapp_thread(
            mock_positions, demo=True, token="", allowed_id="",
            auto=auto)
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:18101/",
                headers={"Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                body = resp.read()
                self.assertEqual(resp.headers.get("Content-Encoding"),
                                 "gzip")
            html = gz.decompress(body).decode()
            # 40200: password gate + Dec31 note batch
            self.assertLess(len(body), 40800)  # +stable scroll Jan 1
            for needle in ("overflow-x:hidden", "max-width:400px",
                           "overflow-wrap:anywhere",
                           "text-size-adjust:100%"):
                self.assertIn(needle, html)
        finally:
            srv.shutdown()

    def test_sanity_reject_retries_fresh_not_end_round(self):
        # Step2 sanity reject (29.04x) must retry fresh search on
        # next tick within retry window, not finish the round.
        calls = []

        class FlakyClient:
            last_market_reason = ""

            def quote_for(self, pair, direction, stake, end_ms,
                          fresh_retry=False):
                calls.append(fresh_retry)
                if len(calls) == 1:
                    self.last_market_reason = (
                        "quote sanity rejected payout 29.04x "
                        "(wrong/expired market suspected); no order")
                    return None
                return {"payout": 2.10, "quote_id": "q2"}

            def place_market_order(self, q, stake):
                return {"orderId": "o1"}
            def verify_order_fill(self, pending):
                return {"state": "filled",
                        "filled_usdt": pending["stake"],
                        "status": "FILLED", "detail": "ok"}

        client = FlakyClient()
        t = make_trader(live_client_factory=lambda: client)
        t.mode = "live"
        entry = 1797534900000
        t.active["ETH"] = {
            "id": f"ETH-{entry}", "pair": "ETH", "direction": "UP",
            "run_colour": "red", "step": 2, "state": "awaiting_entry",
            "candle_start_ms": entry, "mode": "live", "pnl": -1.0,
            "fills": [{"step": 1, "stake": 1, "payout": 2.0}],
            "started_ms": entry}
        t._try_entry("ETH", entry + 60_000)
        self.assertIn("ETH", t.active)  # round NOT ended
        self.assertEqual(t.active["ETH"]["state"], "awaiting_entry")
        t._try_entry("ETH", entry + 70_000)
        self.assertEqual(calls[1], True)  # fresh re-search
        self.assertEqual(t.active["ETH"]["state"], "awaiting_settle")
        t.stop()


class PastDetailFeedTest(unittest.TestCase):
    """Past Markets via market/detail winner (2026-12-18).

    List/search never carries the winner; bot must remember the
    OPEN candle topic id, then read outcomes[].winner from detail
    after close, cache it, retry on resolution delay.
    """

    END = 1797527700000  # 2026-12-17T17:15:00Z
    START = END - TF

    def _client(self, detail_seq):
        from binance_client import BinancePredictionClient
        c = BinancePredictionClient.__new__(BinancePredictionClient)
        title = ("Ethereum Up or Down - December 17, "
                 "12:00PM-12:15PM ET")
        topics = [{"marketTopicId": "topic-eth15",
                   "marketTopicTitle": title,
                   "markets": [{"marketId": "m-eth15",
                                "title": title,
                                "tradingStatus": "OPEN",
                                "symbol": "ETHUSDT",
                                "startTime": self.START,
                                "endTime": self.END,
                                "outcomes": [
                                    {"name": "Up", "tokenId": "u"},
                                    {"name": "Down",
                                     "tokenId": "d"}]}]}]
        c._market_topics = lambda asset: topics
        seq = list(detail_seq)
        calls = []

        def signed_get(path, params=None):
            calls.append((path, dict(params or {})))
            return seq.pop(0) if len(seq) > 1 else seq[0]
        c._signed_get = signed_get
        c._detail_calls = calls
        return c

    def _detail(self, winner=None, status="RESOLVED"):
        outcomes = [{"name": "Up", "tokenId": "u"},
                    {"name": "Down", "tokenId": "d"}]
        if winner:
            for o in outcomes:
                o["winner"] = (o["name"] == winner)
        return {"marketTopicId": "topic-eth15",
                "markets": [{"marketId": "m-eth15",
                             "title": "Ethereum Up or Down",
                             "status": status,
                             "symbol": "ETHUSDT",
                             "startTime": self.START,
                             "endTime": self.END,
                             "outcomes": outcomes}]}

    def test_track_then_detail_winner_cached(self):
        from auto_trade import PAIRS
        c = self._client([self._detail(winner="Down")])
        # Before close: discovery remembers topic, no detail yet.
        out = c.past_candles(PAIRS["ETH"], self.END - 300_000)
        self.assertEqual(out, [])
        self.assertEqual(c._detail_calls, [])
        state = c._past_markets_state
        self.assertIn(("ETH", 900, self.START), state["tracked"])
        # After close: detail winner Down -> red authoritative.
        out = c.past_candles(PAIRS["ETH"], self.END + 5_000)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["colour"], "red")
        self.assertEqual(out[0]["source"], "binance-past")
        self.assertEqual(len(c._detail_calls), 1)
        self.assertEqual(c._detail_calls[0][1]["marketTopicId"],
                         "topic-eth15")
        # Cached: no second detail fetch.
        out2 = c.past_candles(PAIRS["ETH"], self.END + 30_000)
        self.assertEqual(out2, out)
        self.assertEqual(len(c._detail_calls), 1)

    def test_detail_delay_retries_throttled_then_winner(self):
        from auto_trade import PAIRS
        c = self._client([self._detail(winner=None, status="OPEN"),
                          self._detail(winner="Up")])
        c.past_candles(PAIRS["ETH"], self.END - 300_000)
        out = c.past_candles(PAIRS["ETH"], self.END + 5_000)
        self.assertEqual(out, [])  # not resolved yet: spot fallback
        self.assertEqual(len(c._detail_calls), 1)
        # Throttled: immediate re-check does not refetch detail.
        c.past_candles(PAIRS["ETH"], self.END + 10_000)
        self.assertEqual(len(c._detail_calls), 1)
        # After retry interval: winner arrives.
        out = c.past_candles(PAIRS["ETH"], self.END + 25_000)
        self.assertEqual(out[0]["colour"], "green")
        self.assertEqual(len(c._detail_calls), 2)

    def test_price_alone_is_not_a_winner(self):
        from binance_client import detail_winner_candle
        from auto_trade import PAIRS
        rows = [{"markets": [{"title": "Ethereum Up or Down",
                              "symbol": "ETHUSDT",
                              "startTime": self.START,
                              "endTime": self.END,
                              "outcomes": [
                                  {"name": "Up", "price": 0.995},
                                  {"name": "Down",
                                   "price": 0.005}]}]}]
        self.assertIsNone(detail_winner_candle(
            rows, PAIRS["ETH"], self.START))

    def test_engine_correction_resync_no_duplicate(self):
        # Spot fed green+red (no signal); Past Markets corrects the
        # latest candle to green -> run completes, one round only.
        t = make_trader()
        t.set_pairs({"BTC15": True})
        t.start_paper()
        base = 1_700_000_100_000 - (1_700_000_100_000 % TF)
        spot = [candle(base, "green"), candle(base + TF, "red")]
        t.tick(base + 2 * TF + 60_000,
               candles_by_pair={"BTC15": spot})
        self.assertNotIn("BTC15", t.active)
        corrected = [candle(base, "green"),
                     dict(candle(base + TF, "green"),
                          source="binance-past")]
        t.tick(base + 2 * TF + 120_000,
               candles_by_pair={"BTC15": corrected})
        self.assertIn("BTC15", t.active)
        self.assertEqual(t.active["BTC15"]["direction"], "DOWN")
        # Repeat tick: no duplicate round/fill.
        t.tick(base + 2 * TF + 180_000,
               candles_by_pair={"BTC15": corrected})
        self.assertEqual(len(t.active["BTC15"]["fills"]), 1)
        self.assertEqual(t.rounds, [])
        t.stop()


class StructuredMatchingTest(unittest.TestCase):
    """Market recognition: structured fields first, title fallback."""

    END = 1797527700000

    def _topic(self, **market_kw):
        m = {"outcomes": [{"name": "Up", "tokenId": "u"},
                          {"name": "Down", "tokenId": "d"}]}
        m.update(market_kw)
        return {"marketTopicId": "tid-1", "markets": [m]}

    def test_structured_only_no_title_no_status(self):
        from binance_client import find_market_candidates
        from auto_trade import PAIRS
        topic = self._topic(symbol="ETHUSDT", marketId="m1",
                            startTime=self.END - TF,
                            endTime=self.END, interval="15m")
        cands, dbg = find_market_candidates(
            [topic], PAIRS["ETH"], "DOWN", self.END)
        self.assertEqual(len(cands), 1, dbg)
        self.assertEqual(cands[0][2], "d")
        self.assertEqual(dbg["candidates"][0]["topic_id"], "tid-1")
        self.assertEqual(dbg["candidates"][0]["window_source"],
                         "structured")
        self.assertEqual(dbg["candidates"][0]["duration_sec"], 900)

    def test_structured_symbol_overrides_misleading_title(self):
        from binance_client import find_market_candidates
        from auto_trade import PAIRS
        topic = self._topic(
            title="Bitcoin Up or Down - December 17, "
                  "12:00PM-12:15PM ET",
            symbol="SOLUSDT", tradingStatus="OPEN",
            startTime=self.END - TF, endTime=self.END)
        cands, _ = find_market_candidates(
            [topic], PAIRS["BTC15"], "UP", self.END)
        self.assertEqual(cands, [])

    def test_status_aliases_and_resolved_rejected(self):
        from binance_client import find_market_candidates
        from auto_trade import PAIRS
        for status, want in (("TRADING", 1), ("OPEN", 1),
                             ("RESOLVED", 0), ("CLOSED", 0)):
            topic = self._topic(symbol="BTCUSDT", status=status,
                                startTime=self.END - TF,
                                endTime=self.END)
            cands, _ = find_market_candidates(
                [topic], PAIRS["BTC15"], "UP", self.END)
            self.assertEqual(len(cands), want, status)

    def test_5m_15m_1h_separation_same_end(self):
        from binance_client import find_market_candidates
        from auto_trade import PAIRS
        topics = []
        for tf_sec, token in ((300, "5m"), (900, "15m"),
                              (3600, "1h")):
            topics.append({"marketTopicId": f"t-{token}",
                           "markets": [{
                               "symbol": "BTCUSDT",
                               "tradingStatus": "OPEN",
                               "duration": tf_sec,
                               # Listing start early for all: end +
                               # structured duration must separate.
                               "startTime": self.END - 7200_000,
                               "endTime": self.END,
                               "outcomes": [
                                   {"name": "Up", "tokenId": token},
                                   {"name": "Down",
                                    "tokenId": token + "-d"}]}]})
        for pair, token in (("BTC5M7", "5m"), ("BTC15", "15m"),
                            ("BTC1H6", "1h")):
            cands, dbg = find_market_candidates(
                topics, PAIRS[pair], "UP", self.END)
            self.assertEqual(len(cands), 1, (pair, dbg))
            self.assertEqual(cands[0][2], token)

    def test_n_variants_share_market_distinct_pairs(self):
        # Same market serves N variants; pairs stay distinct in
        # the engine (separate machines/guards).
        from binance_client import find_market_candidates
        from auto_trade import PAIRS
        topic = self._topic(symbol="ETHUSDT",
                            tradingStatus="OPEN",
                            startTime=self.END - TF,
                            endTime=self.END)
        for pair in ("ETH", "ETH3", "ETH5"):
            cands, _ = find_market_candidates(
                [topic], PAIRS[pair], "UP", self.END)
            self.assertEqual(len(cands), 1, pair)
            self.assertEqual(cands[0][2], "u")

    def test_nvda_structured_and_title(self):
        from binance_client import find_market_candidates
        from auto_trade import PAIRS
        structured = self._topic(symbol="NVDA",
                                 tradingStatus="OPEN",
                                 startTime=self.END - TF,
                                 endTime=self.END)
        cands, _ = find_market_candidates(
            [structured], PAIRS["NVDA15"], "UP", self.END)
        self.assertEqual(len(cands), 1)
        titled = {"marketTopicId": "t-nvda", "markets": [{
            "title": "NVIDIA Corporation Up or Down - "
                     "December 17, 12:00PM-12:15PM ET",
            "tradingStatus": "OPEN",
            "outcomes": [{"name": "Up", "tokenId": "u"},
                         {"name": "Down", "tokenId": "d"}]}]}
        cands, _ = find_market_candidates(
            [titled], PAIRS["NVDA15"], "DOWN", self.END)
        self.assertEqual(len(cands), 1)

    def test_no_match_debug_sanitized_in_health(self):
        from binance_client import BinancePredictionClient
        c = BinancePredictionClient.__new__(BinancePredictionClient)
        topic = self._topic(symbol="ETHUSDT", marketId="m-eth",
                            tradingStatus="OPEN",
                            startTime=self.END - 2 * TF,
                            endTime=self.END - TF)
        c._market_topics = lambda asset: [topic]
        c._wallet_info = lambda: {"walletAddress": "0xabc",
                                  "walletId": "1"}
        q = c.quote_for("ETH", "DOWN", 1, self.END,
                        now_ms=self.END - 60_000)
        self.assertIsNone(q)
        dbg = c.last_market_debug
        self.assertEqual(dbg["candidates"][0]["topic_id"], "tid-1")
        self.assertEqual(dbg["candidates"][0]["market_id"], "m-eth")
        self.assertEqual(dbg["candidates"][0]["end_ms"],
                         self.END - TF)
        self.assertNotIn("tokenId", str(dbg))


class AdvanceFailureModesTest(unittest.TestCase):
    """Advance audit: -9000, window mismatch, sanity reject,
    no-liquidity integration, step2 normal after advance."""

    def setUp(self):
        os.environ["PAPER_USE_QUOTES"] = "1"

    def tearDown(self):
        os.environ.pop("PAPER_USE_QUOTES", None)

    def test_no_liquidity_certainty_fires_advance(self):
        class Client(_AdvanceQuoteClient):
            def certainty_payout(self, pair, direction, stake,
                                 end_ms):
                return {"payout": 1.005, "price": None,
                        "source": "no-liquidity"}
        client = Client(next_payout=2.10)
        t = make_trader(live_client_factory=lambda: client)
        helper = AdvanceEntryTest()
        entry = helper.find_entry("BTC15", TF, lambda p: True)
        helper.drive_advance(t, entry)
        self.assertIn("BTC15", t.active)
        self.assertTrue(t.active["BTC15"]["advance"])
        self.assertEqual(t.last_advance["source"], "no-liquidity")
        self.assertEqual(t.last_advance["decision"], "fired")
        t.stop()

    def test_advance_sanity_reject_retries_then_fills(self):
        # Next-candle quote sanity-rejected (None + reason) on
        # first tick; retry before candle start fills. Certainty
        # quoted once only.
        client = _AdvanceQuoteClient(same_payout=1.0096,
                                     next_payout=None)
        client.last_market_reason = (
            "quote sanity rejected payout 29.04x "
            "(wrong/expired market suspected); no order")
        t = make_trader(live_client_factory=lambda: client)
        helper = AdvanceEntryTest()
        entry = helper.find_entry("BTC15", TF, lambda p: True)
        closed = helper.drive_advance(t, entry)
        self.assertNotIn("BTC15", t.active)
        self.assertEqual(t.last_advance["decision"],
                         "entry_skipped")
        client.next_payout = 2.10
        current = {"start_ms": entry - TF, "open_px": 100.0,
                   "close_px": 100.3}
        t.tick(entry - 20_000, candles_by_pair={"BTC15": closed},
               current_by_pair={"BTC15": current})
        self.assertIn("BTC15", t.active)
        self.assertTrue(t.active["BTC15"]["advance"])
        certainty_calls = [c for c in client.calls if c[3]]
        self.assertEqual(len(certainty_calls), 1)
        t.stop()

    def test_certainty_window_mismatch_no_advance(self):
        # Current-candle market window does not match (wrong
        # candle listed): certainty returns None, no advance,
        # structured debug recorded.
        from binance_client import BinancePredictionClient
        c = BinancePredictionClient.__new__(BinancePredictionClient)
        end = 1797527700000
        topic = {"marketTopicId": "t-wrong", "markets": [{
            "symbol": "ETHUSDT", "tradingStatus": "OPEN",
            "startTime": end - 2 * TF, "endTime": end - TF,
            "outcomes": [{"name": "Up", "tokenId": "u",
                          "price": 0.995},
                         {"name": "Down", "tokenId": "d"}]}]}
        c._market_topics = lambda asset: [topic]
        c._wallet_info = lambda: {"walletAddress": "0xabc",
                                  "walletId": "1"}
        cert = c.certainty_payout("ETH", "UP", 1, end,
                                  now_ms=end - 30_000)
        self.assertIsNone(cert)
        self.assertEqual(
            c.last_market_debug["candidates"][0]["topic_id"],
            "t-wrong")

    def test_tick_duration_in_health(self):
        t = make_trader(demo=True)
        t.tick(1_700_000_100_000, candles_by_pair={})
        h = t.health()
        self.assertIsNotNone(h["tick_duration_ms"])
        self.assertIsNotNone(h["tick_max_ms"])
        self.assertIn("past_markets", h)
        self.assertIn("last_market_debug", h)
        t.stop()


class AdvanceMarketSearchPaginationTest(unittest.TestCase):
    """2026-12-18 10:44 ETH advance: next 15m topic beyond the
    old 5-page RECOMMENDED list cap (seen 4, window 0)."""

    def _client(self, handler):
        from binance_client import BinancePredictionClient
        c = BinancePredictionClient.__new__(BinancePredictionClient)
        c.calls = []
        def signed_get(path, params=None):
            c.calls.append((path, dict(params or {})))
            return handler(path, params or {})
        c._signed_get = signed_get
        return c

    def _topic(self, tid, title="Other market"):
        return {"marketTopicId": str(tid), "title": title,
                "markets": [{"symbol": "ETHUSDT",
                             "tradingStatus": "OPEN",
                             "outcomes": [{"name": "Up",
                                           "tokenId": "u"},
                                          {"name": "Down",
                                           "tokenId": "d"}]}]}

    def test_search_uses_query_param_and_timeframe_keywords(self):
        c = self._client(lambda p, q: {"marketTopics": []})
        c._market_topics("ETH")
        searches = [q for p, q in c.calls if "search" in p]
        self.assertTrue(searches)
        self.assertTrue(all("query" in q for q in searches))
        self.assertTrue(all(q["limit"] <= 50 for q in searches))
        kws = {q["query"] for q in searches}
        self.assertIn("Ethereum Up or Down 15m", kws)

    def test_list_sorted_newest_and_soonest(self):
        c = self._client(lambda p, q: {"marketTopics": [],
                                       "hasMore": False})
        c._market_topics("ETH")
        lists = [q for p, q in c.calls if "list" in p]
        sorts = {(q.get("sortBy"), q.get("orderBy"))
                 for q in lists}
        self.assertIn(("CREATED_TIME", "DESC"), sorts)
        self.assertIn(("END_DATE", "ASC"), sorts)

    def test_deep_pagination_finds_topic_beyond_page5(self):
        # Next-candle topic only on list page 8 (offset 700).
        nxt = self._topic(999, "Ethereum Up or Down - next")
        def handler(path, q):
            if "search" in path:
                return {"marketTopics": []}
            if q.get("sortBy") == "CREATED_TIME" \
                    and not q.get("l1Category"):
                off = q["offset"]
                if off >= 700:
                    return {"marketTopics": [nxt],
                            "hasMore": False, "total": 701}
                return {"marketTopics": [
                    self._topic(off + i) for i in range(100)],
                    "hasMore": True, "total": 701}
            return {"marketTopics": [], "hasMore": False}
        c = self._client(handler)
        shallow = c._market_topics("ETH")
        self.assertNotIn("999", {t["marketTopicId"]
                                 for t in shallow})
        deep = c._market_topics("ETH", deep=True)
        self.assertIn("999", {t["marketTopicId"] for t in deep})

    def test_pagination_stops_on_total_and_no_new(self):
        def handler(path, q):
            if "search" in path:
                return {"marketTopics": []}
            # Server ignoring offset: same page forever.
            return {"marketTopics": [self._topic(i)
                                     for i in range(100)],
                    "hasMore": True, "total": 100000}
        c = self._client(handler)
        topics = c._market_topics("ETH", deep=True)
        self.assertEqual(len(topics), 100)
        lists = [q for p, q in c.calls if "list" in p]
        self.assertLessEqual(len(lists), 48)  # bounded parallel pages


class PersistentStateTest(unittest.TestCase):
    def test_state_file_env_and_volume_default(self):
        from auto_trade import default_state_file
        old = {k: os.environ.get(k) for k in
               ("STATE_FILE", "AUTO_STATE_FILE",
                "RAILWAY_VOLUME_MOUNT_PATH")}
        try:
            os.environ["STATE_FILE"] = "/data/state.json"
            self.assertEqual(default_state_file(),
                             "/data/state.json")
            del os.environ["STATE_FILE"]
            os.environ.pop("AUTO_STATE_FILE", None)
            with tempfile.TemporaryDirectory() as d:
                os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = d
                self.assertEqual(default_state_file(),
                                 os.path.join(d, "state.json"))
            os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = \
                "/nonexistent-volume-xyz"
            self.assertTrue(default_state_file()
                            .endswith("auto_state.json"))
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_health_reports_state_path(self):
        t = make_trader(demo=True)
        h = t.health()
        self.assertEqual(h["state_file"], t.state_file)
        self.assertIn("state_persistent", h)
        t.stop()


class DetailTimelineNextTest(unittest.TestCase):
    def test_next_topic_from_current_detail_timeline(self):
        from auto_trade import PAIRS
        from binance_client import (BinancePredictionClient,
                                    _past_state, _remember_market,
                                    timeline_topic_ids)
        cfg = PAIRS["ETH"]
        start = 1797571800000
        cur = {"marketTopicId": "cur", "symbol": "ETHUSDT",
               "markets": [{"marketId": "m1", "tradingStatus": "OPEN",
                            "symbol": "ETHUSDT",
                            "startTime": start - 900000,
                            "endTime": start,
                            "outcomes": [{"name": "Up", "tokenId": "cu"},
                                         {"name": "Down", "tokenId": "cd"}]}]}
        nxt_detail = {"marketTopicId": "nxt", "symbol": "ETHUSDT",
                      "title": "Ethereum Up or Down",
                      "markets": [{"marketId": "m2",
                                   "tradingStatus": "OPEN",
                                   "symbol": "ETHUSDT",
                                   "startTime": start,
                                   "endTime": start + 900000,
                                   "outcomes": [
                                       {"name": "Up", "tokenId": "nu"},
                                       {"name": "Down", "tokenId": "nd"}]}]}
        cur_detail = dict(cur, timeline=[
            {"marketTopicId": "cur", "startDate": start - 900000,
             "endDate": start},
            {"marketTopicId": "nxt", "startDate": start,
             "endDate": start + 900000}])
        self.assertEqual(timeline_topic_ids([cur_detail], cfg, start),
                         ["nxt"])
        c = BinancePredictionClient.__new__(BinancePredictionClient)
        _remember_market(c, cfg, cur, start - 900000,
                         market=cur["markets"][0])
        c._signed_get = lambda path, params=None: (
            cur_detail if params["marketTopicId"] == "cur"
            else nxt_detail)
        from binance_client import discover_next_from_detail
        self.assertTrue(discover_next_from_detail(c, cfg, start))
        rec = _past_state(c)["tracked"][("ETH", 900, start)]
        self.assertEqual(rec["tokens"], {"UP": "nu", "DOWN": "nd"})
        self.assertIn("timeline", c.last_detail_keys)


class EarlySellPnlTest(unittest.TestCase):
    def _orders(self, sell_usdt="5.07", sell_shares="6"):
        return [
            {"side": "BUY", "status": "FILLED",
             "marketTopicTitle": "NVIDIA Corporation Up or Down - "
                                 "December 18, 12:00PM-12:15PM ET",
             "marketTitle": "NVIDIA Corporation Up or Down",
             "outcome": "Up", "marketTopicId": 111, "marketId": 222,
             "filledUsdtAmount": "3", "filledShareQty": "6",
             "createTime": 1797570000000},
            {"side": "SELL", "status": "FILLED",
             "marketTopicTitle": "NVIDIA Corporation Up or Down - "
                                 "December 18, 12:00PM-12:15PM ET",
             "marketTitle": "NVIDIA Corporation Up or Down",
             "outcome": "Up", "marketTopicId": 111, "marketId": 222,
             "filledUsdtAmount": sell_usdt,
             "filledShareQty": sell_shares,
             "terminalTime": 1797570600000},
        ]

    def test_fully_sold_missing_from_settled_is_added(self):
        from decimal import Decimal
        from binance_client import merge_sold_positions
        from pnl import aggregate, history_rows
        rows = merge_sold_positions([], self._orders())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pnl"], Decimal("2.07"))
        self.assertEqual(rows[0]["cost"], Decimal("3"))
        self.assertEqual(rows[0]["claim"], Decimal("5.07"))
        self.assertTrue(rows[0]["sold"])
        agg = aggregate(rows, "all", now_ms=1797571000000)
        self.assertEqual(agg["total"], Decimal("2.07"))
        self.assertEqual(agg["pairs"][0]["name"], "NVDA 15m")
        hist = history_rows(rows, [], "all", "all",
                            now_ms=1797571000000)
        self.assertTrue(hist["rows"][0]["sold"])

    def test_partial_sell_plus_settled_remainder_no_double(self):
        from decimal import Decimal
        from binance_client import merge_sold_positions, normalize_position
        settled = [normalize_position({
            "marketTopicTitle": "NVIDIA Corporation Up or Down - "
                                "December 18, 12:00PM-12:15PM ET",
            "marketTitle": "NVIDIA Corporation Up or Down",
            "outcomeName": "Up", "marketTopicId": 111, "marketId": 222,
            "totalCost": "3", "claimAmount": "3",
            "realizedPnl": "0", "shares": "3",
            "settledDate": 1797570900000})]
        # Sold half for 2.535 (basis 1.5); remainder claim 3.
        rows = merge_sold_positions(
            settled, self._orders(sell_usdt="2.535", sell_shares="3"))
        total_pnl = sum(r["pnl"] for r in rows)
        total_cost = sum(r["cost"] for r in rows)
        total_claim = sum(r["claim"] for r in rows)
        self.assertEqual(total_pnl, Decimal("2.535"))
        self.assertEqual(total_cost, Decimal("3"))
        self.assertEqual(total_claim, Decimal("5.535"))

    def test_settled_already_including_sell_not_doubled(self):
        from decimal import Decimal
        from binance_client import merge_sold_positions, normalize_position
        settled = [normalize_position({
            "marketTopicTitle": "NVIDIA Corporation Up or Down - "
                                "December 18, 12:00PM-12:15PM ET",
            "outcomeName": "Up", "marketTopicId": 111, "marketId": 222,
            "totalCost": "3", "claimAmount": "0",
            "realizedPnl": "2.07", "settledDate": 1797570900000})]
        rows = merge_sold_positions(settled, self._orders())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pnl"], Decimal("2.07"))

    def test_fully_sold_settled_loss_replaced(self):
        from decimal import Decimal
        from binance_client import merge_sold_positions, normalize_position
        settled = [normalize_position({
            "marketTopicTitle": "NVIDIA Corporation Up or Down - "
                                "December 18, 12:00PM-12:15PM ET",
            "outcomeName": "Up", "marketTopicId": 111, "marketId": 222,
            "totalCost": "3", "claimAmount": "0",
            "realizedPnl": "-3", "settledDate": 1797570900000})]
        rows = merge_sold_positions(settled, self._orders())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pnl"], Decimal("2.07"))

    def test_client_merges_and_falls_back(self):
        from decimal import Decimal
        from binance_client import BinancePredictionClient
        c = BinancePredictionClient.__new__(BinancePredictionClient)
        c._wallet_address = "0xabc"
        calls = []

        def fake(path, params=None):
            calls.append(path)
            if "settled-history" in path:
                return {"totalCount": 0, "positions": []}
            return {"total": 2, "orders": self._orders()}
        c._signed_get = fake
        rows = c.settled_positions()
        self.assertEqual(rows[0]["pnl"], Decimal("2.07"))
        self.assertTrue(any("order/history" in p for p in calls))

        def boom(path, params=None):
            if "settled-history" in path:
                return {"totalCount": 1, "positions": [{
                    "marketTopicTitle": "Bitcoin Up or Down",
                    "outcomeName": "Up", "totalCost": "1",
                    "claimAmount": "2", "realizedPnl": "1",
                    "settledDate": 1797570900000}]}
            raise RuntimeError("order history down")
        c._signed_get = boom
        rows = c.settled_positions()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pnl"], Decimal("1"))


class BatchNotes20261218Test(unittest.TestCase):
    """Sifat's 8 pending notes, started 2026-12-18 14:57 Dhaka:
    daily pin, monthly pic, advance skip payout log, run counter,
    open trade view, 5s liquidity retry, short names, NVDA hours."""

    # ----- 1. daily pin -----
    def test_daily_pin_replaces_only_own_previous_pin(self):
        import bot as botmod
        calls = []

        class Resp:
            ok = True
            def json(self):
                return {"ok": True, "result": {"message_id": 222}}
        old_tg, old_id = botmod.tg, botmod.ALLOWED_ID
        old_pin = botmod.AUTO.daily_pinned_message_id
        old_set = botmod.AUTO.set_daily_pinned_message_id
        stored = []
        botmod.ALLOWED_ID = "123"
        botmod.AUTO.daily_pinned_message_id = 111
        botmod.AUTO.set_daily_pinned_message_id = stored.append
        botmod.tg = lambda method, **kw: (
            calls.append((method, kw)) or Resp())
        try:
            self.assertTrue(botmod.pin_daily_message(222))
        finally:
            botmod.tg, botmod.ALLOWED_ID = old_tg, old_id
            botmod.AUTO.daily_pinned_message_id = old_pin
            botmod.AUTO.set_daily_pinned_message_id = old_set
        # Pin NEW first, unpin old after (2026-12-25 fix).
        self.assertEqual([c[0] for c in calls],
                         ["pinChatMessage", "unpinChatMessage"])
        self.assertEqual(calls[0][1]["json"]["message_id"], 222)
        self.assertEqual(calls[1][1]["json"]["message_id"], 111)
        self.assertTrue(calls[0][1]["json"]["disable_notification"])
        self.assertEqual(stored, [222])

    def test_daily_pin_failure_never_raises(self):
        import bot as botmod

        class Bad:
            ok = False
            def json(self):
                return {"ok": False}
        old_tg, old_id = botmod.tg, botmod.ALLOWED_ID
        old_pin = botmod.AUTO.daily_pinned_message_id
        botmod.ALLOWED_ID = "123"
        botmod.AUTO.daily_pinned_message_id = None
        botmod.tg = lambda method, **kw: Bad()
        try:
            self.assertFalse(botmod.pin_daily_message(222))
            self.assertFalse(botmod.pin_daily_message(None))
        finally:
            botmod.tg, botmod.ALLOWED_ID = old_tg, old_id
            botmod.AUTO.daily_pinned_message_id = old_pin
        errors = [e["error"] for e in
                  botmod._ERROR_ALERTER.recent_errors()]
        self.assertTrue(any("daily pin" in e for e in errors))

    # ----- 2. monthly pic -----
    def test_monthly_due_logic(self):
        import bot as botmod
        from datetime import datetime
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Dhaka")
        running = datetime(2026, 12, 31, 22, 0, tzinfo=tz)
        now = datetime(2027, 1, 1, 0, 1, tzinfo=tz)
        # Jan 1 -> previous December.
        self.assertEqual(
            botmod.monthly_report_due(now, "", started_at=running),
            (2026, 12))
        # Dedupe + restart-after-midnight + window + disabled.
        self.assertIsNone(botmod.monthly_report_due(
            now, "2026-12", started_at=running))
        self.assertIsNone(botmod.monthly_report_due(
            now, "", started_at=now))
        self.assertIsNone(botmod.monthly_report_due(
            datetime(2027, 1, 1, 0, 10, tzinfo=tz), "",
            started_at=running))
        self.assertIsNone(botmod.monthly_report_due(
            now, "", enabled=False, started_at=running))
        # Not the 1st: never.
        self.assertIsNone(botmod.monthly_report_due(
            datetime(2027, 1, 2, 0, 1, tzinfo=tz), "",
            started_at=running))
        # Mar 1 in a leap year -> February.
        self.assertEqual(
            botmod.monthly_report_due(
                datetime(2028, 3, 1, 0, 5, tzinfo=tz), "2028-01",
                started_at=datetime(2028, 2, 29, 22, 0, tzinfo=tz)),
            (2028, 2))

    def test_month_summary_bounds_and_total(self):
        from datetime import datetime
        from decimal import Decimal
        from zoneinfo import ZoneInfo
        from pnl import month_summary
        from pnl_card import _date_range
        tz = ZoneInfo("Asia/Dhaka")
        def pos(pnl, y, mo, d):
            t = int(datetime(y, mo, d, 12, tzinfo=tz).timestamp()
                    * 1000)
            return {"title": "Bitcoin Up or Down - December 13, "
                    "2:00AM-2:15AM", "market_title": "",
                    "outcome": "Up", "pnl": Decimal(pnl),
                    "cost": Decimal("10"),
                    "claim": Decimal("10") + Decimal(pnl),
                    "settled_ms": t}
        positions = [pos("5", 2026, 12, 1), pos("-2", 2026, 12, 31),
                     pos("9", 2027, 1, 1)]
        s = month_summary(positions, 2026, 12)
        self.assertEqual(float(s["total"]), 3.0)
        self.assertEqual(s["count"], 2)
        self.assertEqual(_date_range(s), "December 1 - 31, 2026")
        feb = month_summary([], 2028, 2)
        self.assertEqual(_date_range(feb), "February 1 - 29, 2028")

    def test_pin_and_monthly_state_persist(self):
        t = make_trader(demo=True)
        t.set_daily_pinned_message_id(4242)
        t.mark_monthly_report_sent("2026-12")
        t2 = AutoTrader(state_file=t.state_file,
                        notify=lambda x: None, demo=True)
        self.assertEqual(t2.daily_pinned_message_id, 4242)
        self.assertEqual(t2.monthly_report_last_sent, "2026-12")

    # ----- 3. advance skip exact payout -----
    def test_advance_skip_logs_exact_next_payout(self):
        os.environ["PAPER_USE_QUOTES"] = "1"
        try:
            client = _AdvanceQuoteClient(same_payout=1.0096,
                                         next_payout=1.83)
            t = make_trader(live_client_factory=lambda: client)
            t.set_pairs({"BTC5M7": True})
            t.set_settings({"advance_5m": True})
            t.start_paper()
            tf = 300_000
            entry = 1_700_000_100_000 - (1_700_000_100_000 % tf)
            closed = [candle(entry - (7 - i) * tf, "red")
                      for i in range(6)]
            current = {"start_ms": entry - tf, "open_px": 100.0,
                       "close_px": 99.0}
            t.tick(entry - 10_000,
                   candles_by_pair={"BTC5M7": closed},
                   current_by_pair={"BTC5M7": current})
        finally:
            os.environ.pop("PAPER_USE_QUOTES", None)
        adv = t.last_advance
        self.assertEqual(adv["decision"], "entry_skipped")
        self.assertEqual(adv["next_payout"], 1.83)
        self.assertIn("1.83x", adv["reason"])
        # Advance rule since 2026-12-21: step 1 >= 1.92x.
        self.assertIn("1.92x advance rule", adv["reason"])
        self.assertEqual(t.health()["last_advance"]["next_payout"],
                         1.83)
        self.assertNotIn("BTC5M7", t.active)

    # ----- 4. run counter -----
    def test_run_counter_states(self):
        t = make_trader()
        t.set_pairs({"BTC5M7": True, "ETH": True, "BTC15": False})
        t.start_paper()
        tf = 300_000
        base = 1_700_000_100_000 - (1_700_000_100_000 % tf)
        closed = [candle(base + i * tf, "red") for i in range(6)]
        t.tick(base + 6 * tf + 60_000,
               candles_by_pair={"BTC5M7": closed})
        st = t.status(now_ms=base + 6 * tf + 60_000)
        self.assertEqual(st["run_state"]["BTC5M7"]["label"],
                         "6 red · next Up")
        self.assertEqual(
            st["run_state"]["BTC5M7"]["next_direction"], "Up")
        # OFF pair never shows a stale count.
        t.machines["BTC15"].run_colour = "green"
        t.machines["BTC15"].run_count = 2
        st = t.status(now_ms=base + 6 * tf + 60_000)
        self.assertEqual(st["run_state"]["BTC15"]["label"], "Off")
        # Cooldown wording.
        m = t.machines["ETH"]
        m.run_colour, m.run_count = "green", 3
        m.cooldown_colour = "green"
        t._needs_sync.discard("ETH")
        st = t.status(now_ms=base + 6 * tf + 60_000)
        self.assertEqual(st["run_state"]["ETH"]["label"],
                         "3 green · cooldown")
        # Stopped is honest, not a live count.
        t.stop()
        st = t.status(now_ms=base + 6 * tf + 60_000)
        self.assertEqual(st["run_state"]["BTC5M7"]["label"],
                         "Stopped")

    # ----- 5. open trade view -----
    def test_open_trade_view(self):
        t = make_trader()
        t.set_pairs({"BTC5M7": True})
        t.start_paper()
        now = 1_700_000_400_000
        t.active["BTC5M7"] = {
            "id": "x", "pair": "BTC5M7", "direction": "UP",
            "run_colour": "red", "step": 1,
            "state": "awaiting_settle",
            "candle_start_ms": now - 60_000, "mode": "live",
            "pnl": 0.0,
            "fills": [{"step": 1, "stake": 1.0, "payout": 2.10}],
            "started_ms": now - 60_000}
        t._current_candles["BTC5M7"] = {
            "start_ms": now - 60_000, "open_px": 100.0,
            "close_px": 101.0}
        rows = t.status(now_ms=now)["open_trades"]
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["direction"], r["step"], r["mode"]),
                         ("UP", 1, "live"))
        self.assertEqual(r["payout"], 2.10)
        self.assertTrue(r["winning"])
        self.assertEqual(r["countdown_sec"], 240)
        self.assertEqual(r["tf_sec"], 300)
        # Same candle, Down entry would be losing.
        t.active["BTC5M7"]["direction"] = "DOWN"
        self.assertFalse(
            t.status(now_ms=now)["open_trades"][0]["winning"])
        # Advance round before its candle starts: not winning yet.
        t.active["BTC5M7"]["direction"] = "UP"
        t.active["BTC5M7"]["candle_start_ms"] = now + 30_000
        t.active["BTC5M7"]["advance"] = True
        r = t.status(now_ms=now)["open_trades"][0]
        self.assertIsNone(r["winning"])
        self.assertTrue(r["advance"])
        # Entry-pending: no payout yet; empty state is an empty list.
        t.active["BTC5M7"]["state"] = "awaiting_entry"
        t.active["BTC5M7"]["fills"] = []
        r = t.status(now_ms=now)["open_trades"][0]
        self.assertIsNone(r["payout"])
        t.active.clear()
        self.assertEqual(t.status(now_ms=now)["open_trades"], [])

    # ----- 6. liquidity retry -----
    def _live_trader_with_client(self, client):
        t = make_trader(live_client_factory=lambda: client)
        t.set_pairs({"BTC15": True})
        t.mode = "live"
        base = 1_700_000_100_000 - (1_700_000_100_000 % TF)
        t.active["BTC15"] = {
            "id": f"BTC15-{base}", "pair": "BTC15",
            "direction": "UP", "run_colour": "red", "step": 1,
            "state": "awaiting_entry", "candle_start_ms": base,
            "mode": "live", "pnl": 0.0, "fills": [],
            "started_ms": base}
        return t, base

    def test_liquidity_retry_2s_and_no_autostop(self):
        class Client:
            def __init__(self):
                self.quotes = 0
            def quote_for(self, pair, direction, stake, end_ms,
                          fresh_retry=False):
                self.quotes += 1
                if self.quotes <= 4:
                    raise RuntimeError(
                        "Binance error -9000: The market lacks "
                        "enough liquidity for this trade.")
                return {"payout": 2.10, "quote_id": "q"}
            def place_market_order(self, q, stake):
                return {"orderId": "o1"}
            def verify_order_fill(self, pending):
                return {"state": "filled",
                        "filled_usdt": pending["stake"],
                        "status": "FILLED", "detail": "ok"}
        client = Client()
        t, base = self._live_trader_with_client(client)
        for offset in (1_000, 6_000, 11_000, 16_000):
            t._try_entry("BTC15", base + offset)
            self.assertEqual(t.mode, "live")  # never auto-stopped
            self.assertEqual(t.live_errors, 0)
        # 5th try fills (2s cadence since 2026-12-21).
        t._try_entry("BTC15", base + 21_000)
        self.assertEqual(client.quotes, 5)
        self.assertEqual(t.active["BTC15"]["state"],
                         "awaiting_settle")

    def test_band_retry_cadence_2s_and_real_errors_stop(self):
        class BandClient:
            def __init__(self):
                self.quotes = 0
            def quote_for(self, pair, direction, stake, end_ms,
                          fresh_retry=False):
                self.quotes += 1
                return {"payout": 1.50, "quote_id": "q"}
        client = BandClient()
        t, base = self._live_trader_with_client(client)
        t._try_entry("BTC15", base + 100_000)
        t._try_entry("BTC15", base + 101_000)  # 1s: too soon
        self.assertEqual(client.quotes, 1)
        t._try_entry("BTC15", base + 102_000)  # 2s: retry
        self.assertEqual(client.quotes, 2)

        class BoomClient:
            def quote_for(self, pair, direction, stake, end_ms,
                          fresh_retry=False):
                raise RuntimeError("boom")
        t2, base2 = self._live_trader_with_client(BoomClient())
        for offset in (1_000, 11_000, 21_000):
            t2._try_entry("BTC15", base2 + offset)
        self.assertEqual(t2.mode, "stopped")  # 3 real errors stop

    # ----- 7. short pair names -----
    def test_short_pair_names(self):
        from pnl import pair_name
        cases = {
            "Micron Technology, Inc. Up or Down - December 18, "
            "2:00PM-2:15PM ET": "MU 15m",
            "Micron Technology, Inc. Up or Down": "MU",
            "Crude Oil Up or Down - December 18, "
            "2:00PM-2:15PM ET": "OIL 15m",
            "Crude Oil Up or Down": "OIL",
            "Apple Inc. Up or Down - December 18, "
            "2:00PM-2:15PM ET": "AAPL 15m",
            "Tesla, Inc. Up or Down - December 18, "
            "2:00PM-2:15PM ET": "TSLA 15m",
            "Meta Platforms, Inc. Up or Down - December 18, "
            "2:00PM-2:15PM ET": "META 15m",
            "Solana Up or Down - December 18, "
            "2:00PM-2:05PM ET": "SOL 5m",
        }
        for title, want in cases.items():
            self.assertEqual(pair_name(title), want, title)

    # ----- 8. NVDA US hours -----
    def test_us_market_hours_dst_and_weekend(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from auto_trade import us_market_open
        dhaka = ZoneInfo("Asia/Dhaka")
        def ms(y, mo, d, h, mi=0):
            return int(datetime(y, mo, d, h, mi,
                                tzinfo=dhaka).timestamp() * 1000)
        # Winter (EST): window 06:00 ET = 17:00 Dhaka,
        # Fri 2026-12-18 (Sifat 2026-12-22: 17:00-03:00).
        self.assertFalse(us_market_open(ms(2026, 12, 18, 16, 59)))
        self.assertTrue(us_market_open(ms(2026, 12, 18, 17, 0)))
        self.assertTrue(us_market_open(ms(2026, 12, 18, 20, 30)))
        # 16:00 ET close = 03:00 Dhaka next day.
        self.assertTrue(us_market_open(ms(2026, 12, 19, 2, 59)))
        self.assertFalse(us_market_open(ms(2026, 12, 19, 3, 0)))
        # Saturday: closed all day.
        self.assertFalse(us_market_open(ms(2026, 12, 19, 21, 0)))
        # Summer (EDT): 06:00 ET = 16:00 Dhaka, Wed 2026-07-01.
        self.assertFalse(us_market_open(ms(2026, 7, 1, 15, 59)))
        self.assertTrue(us_market_open(ms(2026, 7, 1, 16, 0)))
        self.assertTrue(us_market_open(ms(2026, 7, 2, 1, 59)))
        self.assertFalse(us_market_open(ms(2026, 7, 2, 2, 0)))

    def test_nvda_no_signal_outside_us_hours(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        dhaka = ZoneInfo("Asia/Dhaka")
        # Saturday 20:45 Dhaka: market closed.
        entry = int(datetime(2026, 12, 19, 20, 45,
                             tzinfo=dhaka).timestamp() * 1000)
        t = make_trader()
        t.set_pairs({"NVDA15": True})
        t.start_paper()
        closed = [candle(entry - (5 - i) * TF, "red")
                  for i in range(5)]
        # Sync on 4, then the 5th closes outside US hours:
        # US-hours gating restored (Sifat 2026-12-22), so no
        # signal fires and the card shows Market closed.
        t.tick(entry - TF + 60_000,
               candles_by_pair={"NVDA15": closed[:4]})
        t.tick(entry + 60_000, candles_by_pair={"NVDA15": closed})
        self.assertNotIn("NVDA15", t.active)
        self.assertTrue(t.pairs_on["NVDA15"])  # toggle untouched
        st = t.status(now_ms=entry + 60_000)
        self.assertEqual(st["run_state"]["NVDA15"]["label"],
                            "Market closed")
        # Friday 20:45 Dhaka (US open): same run signals.
        entry2 = int(datetime(2026, 12, 18, 20, 45,
                              tzinfo=dhaka).timestamp() * 1000)
        t2 = make_trader()
        t2.set_pairs({"NVDA15": True})
        t2.start_paper()
        closed2 = [candle(entry2 - (5 - i) * TF, "red")
                   for i in range(5)]
        t2.tick(entry2 - TF + 60_000,
                candles_by_pair={"NVDA15": closed2[:4]})
        t2.tick(entry2 + 60_000,
                candles_by_pair={"NVDA15": closed2})
        self.assertIn("NVDA15", t2.active)

    def test_nvda_open_round_settles_and_step2_outside_hours(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        dhaka = ZoneInfo("Asia/Dhaka")
        # Step-1 candle Sat 20:30 Dhaka (closed), settles red:
        # UP loses, round must move to step 2, not vanish.
        start = int(datetime(2026, 12, 19, 20, 30,
                             tzinfo=dhaka).timestamp() * 1000)
        t = make_trader()
        t.set_pairs({"NVDA15": True})
        t.start_paper()
        t.active["NVDA15"] = {
            "id": f"NVDA15-{start}", "pair": "NVDA15",
            "direction": "UP", "run_colour": "red", "step": 1,
            "state": "awaiting_settle", "candle_start_ms": start,
            "mode": "paper", "pnl": 0.0,
            "fills": [{"step": 1, "stake": 1.0, "payout": 2.10,
                       "simulated": True}],
            "started_ms": start}
        t.machines["NVDA15"].in_round = True
        t.machines["NVDA15"].cooldown_colour = "red"
        t.tick(start + TF + 60_000,
               candles_by_pair={"NVDA15": [candle(start, "red")]})
        self.assertIn("NVDA15", t.active)
        self.assertEqual(t.active["NVDA15"]["step"], 2)
        self.assertEqual(t.rounds, [])  # not finished/lost

    def test_ui_labels_present(self):
        with open("webapp.html", encoding="utf-8") as f:
            html = f.read()
        for text in ("Open Trade", "No open trade", "open_trades",
                     "run_state", "Settles in"):
            self.assertIn(text, html)


class _VerifyClient:
    """Live fake: quote + place OK, scripted fill verdicts."""

    def __init__(self, verdicts, payout=2.29):
        self.verdicts = list(verdicts)
        self.payout = payout
        self.quotes = 0
        self.places = 0
        self.verifies = 0
        self.last_market_reason = ""

    def quote_for(self, pair, direction, stake, end_ms,
                  fresh_retry=False):
        self.quotes += 1
        return {"payout": self.payout, "quote_id": "q1",
                "market_topic_id": "topic-btc5",
                "market_id": "m-btc5",
                "market_title": "Bitcoin Up or Down 5m"}

    def place_market_order(self, q, stake):
        self.places += 1
        return {"orderId": f"ord-{self.places}", "status": "SUCCESS"}

    def verify_order_fill(self, pending):
        self.verifies += 1
        if len(self.verdicts) > 1:
            return self.verdicts.pop(0)
        return self.verdicts[0]


def _verdict(state, filled=None, status=""):
    return {"state": state, "filled_usdt": filled,
            "status": status, "detail": state}


class FillVerifyTest(unittest.TestCase):
    """2026-12-18 16:10 BTC5M7 incident: place reply OK, bundle
    failed later (Binance Buy Failed), bot booked false WIN +1.29.
    Entry must be verified in order history/list first."""

    TF5 = 300_000

    def _trader(self, client, msgs):
        t = make_trader(live_client_factory=lambda: client,
                        notify=msgs.append)
        t.set_pairs({"BTC5M7": True})
        t.mode = "live"
        base = 1_700_000_100_000 - (1_700_000_100_000 % self.TF5)
        t.active["BTC5M7"] = {
            "id": f"BTC5M7-{base}", "pair": "BTC5M7",
            "direction": "UP", "run_colour": "red", "step": 1,
            "state": "awaiting_entry", "candle_start_ms": base,
            "mode": "live", "pnl": 0.0, "fills": [],
            "started_ms": base}
        return t, base

    def test_incident_failed_order_retries_no_false_win(self):
        msgs = []
        client = _VerifyClient([
            _verdict("pending"),
            _verdict("failed", 0.0, "FAILED"),
            _verdict("filled", 1.0, "FILLED")])
        t, base = self._trader(client, msgs)
        t._try_entry("BTC5M7", base + 1_000)
        # Placed but unverified: no fill, no entry notification.
        self.assertEqual(t.active["BTC5M7"]["state"],
                         "awaiting_verify")
        self.assertEqual(t.active["BTC5M7"]["fills"], [])
        self.assertEqual(msgs, [])
        # ~60s later Binance shows the order FAILED (incident).
        t._process_pending_verify(base + 61_000)
        self.assertEqual(t.active["BTC5M7"]["state"],
                         "awaiting_entry")
        self.assertIn("order failed",
                      t.active["BTC5M7"]["unfilled_reason"])
        self.assertEqual(msgs, [])
        # Retry inside window (~5s cadence) fills verified.
        t._try_entry("BTC5M7", base + 66_000)
        self.assertEqual(client.places, 2)
        self.assertEqual(t.active["BTC5M7"]["state"],
                         "awaiting_settle")
        self.assertEqual(len([m for m in msgs
                              if "LIVE trade" in m]), 1)
        t.stop()

    def test_failed_after_window_unfilled_no_booked_win(self):
        msgs = []
        client = _VerifyClient([
            _verdict("pending"),
            _verdict("failed", 0.0, "FAILED")])
        t, base = self._trader(client, msgs)
        t._try_entry("BTC5M7", base + 1_000)
        # Failure confirmed after the 240s retry window.
        t._process_pending_verify(base + 250_000)
        self.assertEqual(t.active["BTC5M7"]["state"],
                         "awaiting_entry")
        # Green candle: UP would have won — must NOT book a win.
        t.tick(base + self.TF5 + 1_000,
               candles_by_pair={"BTC5M7": [candle(base, "green")]})
        self.assertEqual(len(t.rounds), 1)
        self.assertEqual(t.rounds[0]["result"], "UNFILLED")
        self.assertEqual(t.rounds[0]["pnl"], 0.0)
        self.assertIn("order failed", t.rounds[0]["reason"])
        t.stop()

    def test_pending_then_filled_notifies_then(self):
        msgs = []
        client = _VerifyClient([
            _verdict("pending"),
            _verdict("filled", 1.0, "FILLED")])
        t, base = self._trader(client, msgs)
        t._try_entry("BTC5M7", base + 1_000)
        self.assertEqual(msgs, [])
        t._process_pending_verify(base + 11_000)
        self.assertEqual(t.active["BTC5M7"]["state"],
                         "awaiting_settle")
        self.assertEqual(len([m for m in msgs
                              if "LIVE trade" in m]), 1)
        t.tick(base + self.TF5 + 1_000,
               candles_by_pair={"BTC5M7": [candle(base, "green")]})
        self.assertEqual(t.rounds[0]["result"], "WIN")
        self.assertAlmostEqual(t.rounds[0]["pnl"], 1.29)
        t.stop()

    def test_unknown_never_duplicates(self):
        msgs = []
        client = _VerifyClient([_verdict("pending")])
        t, base = self._trader(client, msgs)
        t._try_entry("BTC5M7", base + 1_000)
        for off in (11_000, 21_000, 61_000, 121_000):
            t.tick(base + off, candles_by_pair={"BTC5M7": []})
            t._try_entry("BTC5M7", base + off)
        self.assertEqual(client.places, 1)
        self.assertEqual(t.active["BTC5M7"]["fills"], [])
        self.assertEqual(msgs, [])
        t.stop()

    def test_inconclusive_through_settle_unfilled(self):
        msgs = []
        client = _VerifyClient([_verdict("pending")])
        t, base = self._trader(client, msgs)
        t._try_entry("BTC5M7", base + 1_000)
        t.tick(base + self.TF5 + 1_000,
               candles_by_pair={"BTC5M7": [candle(base, "green")]})
        self.assertEqual(len(t.rounds), 1)
        self.assertEqual(t.rounds[0]["result"], "UNFILLED")
        self.assertEqual(t.rounds[0]["reason"],
                         "order fill not verified")
        self.assertEqual(t.rounds[0]["pnl"], 0.0)
        self.assertTrue(any("fill verify" in e["error"]
                            for e in t.health()["last_errors"]))
        t.stop()

    def test_restart_resumes_pending_verify(self):
        msgs = []
        client = _VerifyClient([
            _verdict("pending"),
            _verdict("filled", 1.0, "FILLED")])
        t, base = self._trader(client, msgs)
        t._try_entry("BTC5M7", base + 1_000)
        self.assertEqual(t.active["BTC5M7"]["state"],
                         "awaiting_verify")
        # Deploy/restart: new process, mode stopped, same state.
        msgs2 = []
        t2 = AutoTrader(state_file=t.state_file,
                        notify=msgs2.append,
                        live_client_factory=lambda: client)
        self.assertEqual(t2.mode, "stopped")
        t2._activate_ctx("live")
        self.assertEqual(t2.active["BTC5M7"]["state"],
                         "awaiting_verify")
        t2.tick(base + 31_000, candles_by_pair={"BTC5M7": []})
        self.assertEqual(client.places, 1)  # never re-placed
        self.assertEqual(t2.active["BTC5M7"]["state"],
                         "awaiting_settle")
        self.assertEqual(len([m for m in msgs2
                              if "LIVE trade" in m]), 1)
        t2.stop()

    def test_advance_pending_then_failed_uncommits(self):
        from auto_trade import PAIRS
        msgs = []
        client = _VerifyClient([
            _verdict("pending"),
            _verdict("failed", 0.0, "FAILED"),
            _verdict("filled", 1.0, "FILLED")])
        t = make_trader(live_client_factory=lambda: client,
                        notify=msgs.append)
        t.set_pairs({"BTC5M7": True})
        t.set_settings({"advance_5m": True})
        t.mode = "live"
        base = 1_700_000_100_000 - (1_700_000_100_000 % self.TF5)
        current = {"start_ms": base - self.TF5, "open_px": 100.0,
                   "close_px": 99.0}
        certainty = {"payout": 1.0096, "price": 0.99,
                     "source": "quote"}
        m = t.machines["BTC5M7"]
        m.run_colour, m.run_count = "red", 6
        t._advance_entry("BTC5M7", PAIRS["BTC5M7"], current,
                         base - 20_000, "UP", "DOWN", certainty)
        # Committed pending: blocks duplicate, nothing booked.
        self.assertEqual(t.active["BTC5M7"]["state"],
                         "awaiting_verify")
        self.assertEqual(msgs, [])
        self.assertEqual(t.last_advance["decision"],
                         "pending_verify")
        # Confirmed failed before candle start: un-commit so
        # advance retry can place again.
        t._process_pending_verify(base - 10_000)
        self.assertNotIn("BTC5M7", t.active)
        self.assertFalse(m.in_round)
        t._advance_entry("BTC5M7", PAIRS["BTC5M7"], current,
                         base - 5_000, "UP", "DOWN", certainty)
        self.assertEqual(client.places, 2)
        self.assertEqual(t.active["BTC5M7"]["state"],
                         "awaiting_settle")
        self.assertEqual(len([x for x in msgs
                              if "LIVE trade" in x]), 1)
        t.stop()

    def test_partial_fill_books_filled_amount_only(self):
        msgs = []
        client = _VerifyClient([_verdict("filled", 0.40, "FILLED")])
        t, base = self._trader(client, msgs)
        t._try_entry("BTC5M7", base + 1_000)
        fill = t.active["BTC5M7"]["fills"][0]
        self.assertEqual(fill["stake"], 0.40)
        self.assertTrue(fill["partial"])
        t.tick(base + self.TF5 + 1_000,
               candles_by_pair={"BTC5M7": [candle(base, "green")]})
        self.assertAlmostEqual(t.rounds[0]["pnl"], 0.40 * 1.29)
        t.stop()

    def test_recent_rounds_amount_nowrap(self):
        with open("webapp.html", encoding="utf-8") as f:
            html = f.read()
        self.assertIn(".round-row .amt{", html)
        amt = html.split(".round-row .amt{")[1].split("}")[0]
        self.assertIn("white-space:nowrap", amt)
        self.assertIn("flex:0 0 auto", amt)


class VerifyMatchingTest(unittest.TestCase):
    """binance_client.verify_order_fill strict matching."""

    def _client(self, history, active=None):
        from binance_client import BinancePredictionClient
        c = BinancePredictionClient.__new__(BinancePredictionClient)
        c._wallet_info = lambda: {"walletAddress": "0xabc",
                                  "walletId": "w1"}

        def signed_get(path, params=None):
            if "history" in path:
                return {"orders": history}
            return {"orders": active or []}
        c._signed_get = signed_get
        return c

    def _pending(self, **kw):
        p = {"order_ids": [], "place_status": "SUCCESS",
             "market_topic_id": "topic-btc5",
             "market_id": "m-btc5",
             "market_title": "Bitcoin Up or Down 5m",
             "direction": "UP", "stake": 1.0,
             "placed_ms": 1_700_000_000_000}
        p.update(kw)
        return p

    def _row(self, **kw):
        r = {"side": "BUY", "outcome": "Up", "status": "FAILED",
             "marketTopicId": "topic-btc5", "marketId": "m-btc5",
             "filledUsdtAmount": "0", "amountIn": "1",
             "createTime": 1_700_000_001_000}
        r.update(kw)
        return r

    def test_failed_row_matched_strictly(self):
        c = self._client([self._row()])
        v = c.verify_order_fill(self._pending())
        self.assertEqual(v["state"], "failed")

    def test_other_trades_never_match(self):
        rows = [
            self._row(marketTopicId="topic-other"),
            self._row(createTime=1_699_999_000_000),  # earlier
            self._row(outcome="Down"),
            self._row(amountIn="2", filledUsdtAmount="0"),
            self._row(side="SELL"),
        ]
        for row in rows:
            c = self._client([row])
            v = c.verify_order_fill(self._pending())
            self.assertEqual(v["state"], "pending", row)

    def test_order_id_match_and_filled(self):
        row = self._row(orderId="ord-9", status="FILLED",
                        filledUsdtAmount="1.0",
                        marketTopicId="x", marketId="y")
        c = self._client([row])
        v = c.verify_order_fill(self._pending(order_ids=["ord-9"]))
        self.assertEqual(v["state"], "filled")
        self.assertEqual(v["filled_usdt"], 1.0)

    def test_conflicting_rows_stay_pending(self):
        rows = [self._row(),
                self._row(status="FILLED", filledUsdtAmount="1.0",
                          createTime=1_700_000_002_000)]
        c = self._client(rows)
        v = c.verify_order_fill(self._pending())
        self.assertEqual(v["state"], "pending")

    def test_place_reply_failed_short_circuits(self):
        c = self._client([])
        v = c.verify_order_fill(self._pending(place_status="FAILED"))
        self.assertEqual(v["state"], "failed")


class LedgerCorrectionTest(unittest.TestCase):
    """Approved one-time correction (Sifat 2026-12-18 16:25):
    false BTC5M7 WIN +1.29 (Buy Failed, no fill) -> UNFILLED 0."""

    FINISHED = 1_797_588_900_000  # 2026-12-18 16:15 Dhaka

    def _round(self, **over):
        r = {"id": "r-target", "pair": "BTC5M7", "direction": "UP",
             "mode": "live", "result": "WIN", "reason": "",
             "advance": False, "advance_flip": False,
             "last_payout": 2.29, "pnl": 1.29,
             "fills": [{"step": 1, "stake": 1.0, "payout": 2.29,
                        "simulated": False,
                        "source": "binance-live"}],
             "started_ms": self.FINISHED - 300_000,
             "finished_ms": self.FINISHED}
        r.update(over)
        return r

    def _trader(self, rounds):
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        with open(path, "w") as f:
            json.dump({"defaults_version": 2, "rounds": rounds,
                       "paper_balance": 50.0}, f)
        return AutoTrader(state_file=path, notify=lambda t: None)

    def test_exact_match_corrected_once_and_idempotent(self):
        other = self._round(id="r-other", pair="ETH", pnl=1.04,
                            fills=[{"step": 1, "stake": 1.0,
                                    "payout": 2.04}])
        t = self._trader([other, self._round()])
        r = t.rounds[1]
        self.assertEqual(r["result"], "UNFILLED")
        self.assertEqual(r["pnl"], 0.0)
        self.assertEqual(r["fills"], [])
        self.assertIn("corrected", r["reason"])
        self.assertEqual(r["corrected_from"]["result"], "WIN")
        self.assertEqual(r["corrected_from"]["pnl"], 1.29)
        self.assertEqual(len(t.rounds), 2)  # not deleted
        self.assertEqual(t.rounds[0]["pnl"], 1.04)  # untouched
        self.assertEqual(t.health()["ledger_corrections"], 1)
        # Aggregates: PnL drops by 1.29, win count drops by 1.
        bp = t.bot_pnl("live")
        self.assertEqual(bp["windows"]["all"], 1.04)
        self.assertEqual(bp["wins"], 1)
        self.assertEqual(bp["per_pair"]["BTC5M7"]["wins"], 0)
        self.assertEqual(bp["per_pair"]["BTC5M7"]["pnl"], 0.0)
        card = t.bot_card_summary("all", "live")
        self.assertEqual(float(card["total"]), 1.04)
        self.assertEqual(float(card["cost"]), 1.0)  # target unstaked
        self.assertEqual(card["wins"], 1)
        self.assertEqual(card["count"], 1)
        # Second load: no re-run, no double correction.
        t2 = AutoTrader(state_file=t.state_file,
                        notify=lambda x: None)
        self.assertEqual(t2.rounds[1]["result"], "UNFILLED")
        self.assertEqual(t2.rounds[1]["pnl"], 0.0)
        self.assertEqual(t2.health()["ledger_corrections"], 1)
        self.assertEqual(t2.bot_pnl("live")["windows"]["all"], 1.04)

    def test_near_miss_rounds_untouched(self):
        variants = [
            self._round(id="a", pnl=1.30),
            self._round(id="b", finished_ms=self.FINISHED + 600_000),
            self._round(id="c", pair="ETH5M7"),
            self._round(id="d", result="STOP", pnl=-3.0),
            self._round(id="e", direction="DOWN"),
            self._round(id="f", mode="paper"),
            self._round(id="g", fills=[{"step": 1, "stake": 2.0,
                                        "payout": 2.29}]),
            self._round(id="h", fills=[{"step": 1, "stake": 1.0,
                                        "payout": 2.46}]),
        ]
        for v in variants:
            t = self._trader([v])
            self.assertEqual(t.rounds[0]["result"], v["result"], v)
            self.assertEqual(t.rounds[0]["pnl"], v["pnl"], v)
            self.assertNotIn("corrected_from", t.rounds[0])
            self.assertEqual(t.health()["ledger_corrections"], 0)
            errs = [e["error"]
                    for e in t.health()["last_errors"]]
            self.assertTrue(any("0 matches" in e for e in errs))

    def test_multiple_matches_change_nothing(self):
        t = self._trader([self._round(id="one"),
                          self._round(id="two")])
        for r in t.rounds:
            self.assertEqual(r["result"], "WIN")
            self.assertEqual(r["pnl"], 1.29)
            self.assertNotIn("corrected_from", r)
        self.assertEqual(t.health()["ledger_corrections"], 0)
        errs = [e["error"] for e in t.health()["last_errors"]]
        self.assertTrue(any("2 matches" in e for e in errs))
        # Marked done: a later load does not retry the correction.
        t2 = AutoTrader(state_file=t.state_file,
                        notify=lambda x: None)
        self.assertEqual(t2.rounds[0]["result"], "WIN")
        self.assertEqual(t2.health()["ledger_corrections"], 0)


class LedgerCorrection2Test(unittest.TestCase):
    """Approved correction (Sifat 2026-12-21 15:19): ETH Up
    near-flat round STOP -3.00 -> -0.87 (step1 won +1.13,
    step2 wrongly taken, lost -2.00)."""

    FINISHED = 1_797_843_630_000  # 2026-12-21 15:00:30 Dhaka

    def _round(self, **over):
        r = {"id": "r-eth", "pair": "ETH", "direction": "UP",
             "mode": "live", "result": "STOP", "reason": "",
             "advance": False, "advance_flip": False,
             "last_payout": 2.0, "pnl": -3.0,
             "fills": [{"step": 1, "stake": 1.0, "payout": 2.087},
                       {"step": 2, "stake": 2.0, "payout": 2.0}],
             "started_ms": self.FINISHED - 1_800_000,
             "finished_ms": self.FINISHED}
        r.update(over)
        return r

    def _trader(self, rounds):
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        with open(path, "w") as f:
            json.dump({"defaults_version": 2, "rounds": rounds,
                       "paper_balance": 50.0,
                       "ledger_corrections": [
                           "btc5m7-2026-12-18-1610-false-win"],
                       "ledger_corrections_done": [
                           "btc5m7-2026-12-18-1610-false-win"]}, f)
        return AutoTrader(state_file=path, notify=lambda t: None)

    def test_exact_match_corrected_once(self):
        t = self._trader([self._round()])
        r = t.rounds[0]
        self.assertEqual(r["result"], "STOP")
        self.assertEqual(r["pnl"], -0.87)
        self.assertEqual(len(r["fills"]), 2)  # real fills stay
        self.assertIn("corrected", r["reason"])
        self.assertEqual(r["corrected_from"]["pnl"], -3.0)
        self.assertEqual(t.health()["ledger_corrections"], 2)
        self.assertEqual(t.bot_pnl("live")["windows"]["all"], -0.87)
        self.assertEqual(t.bot_pnl("live")["losses"], 1)
        t2 = AutoTrader(state_file=t.state_file,
                        notify=lambda x: None)
        self.assertEqual(t2.rounds[0]["pnl"], -0.87)
        self.assertEqual(t2.health()["ledger_corrections"], 2)

    def test_near_miss_untouched(self):
        for v in [self._round(pnl=-2.0),
                  self._round(pair="ETH5"),
                  self._round(direction="DOWN"),
                  self._round(finished_ms=self.FINISHED + 3_600_000),
                  self._round(fills=[{"step": 1, "stake": 1.0,
                                      "payout": 2.087}])]:
            t = self._trader([v])
            self.assertEqual(t.rounds[0]["pnl"], v["pnl"], v)
            self.assertNotIn("corrected_from", t.rounds[0])
            self.assertEqual(t.health()["ledger_corrections"], 1)


class FiveItems20261218EveningTest(unittest.TestCase):
    """Sifat's 5 notes started 2026-12-18 19:27 Dhaka: open-trade
    stale fill, PnL dedupe, window-ended label, entry-decision
    log in /healthz, advance payout >= 1.92x (2026-12-21)."""

    def setUp(self):
        os.environ["PAPER_USE_QUOTES"] = "1"

    def tearDown(self):
        os.environ.pop("PAPER_USE_QUOTES", None)

    # ----- 5. advance 1.92x rule, normal band 1.93x-2.50x -----
    def test_advance_payout_rule_unit(self):
        # Advance step 1 (Sifat 2026-12-21): 1.92 fires on every
        # timeframe, 1.91 skips, band max 2.50x applies.
        for pair in ("BTC5M7", "ETH", "ETH1H"):
            self.assertTrue(entry_allowed(pair, 0, 1.92,
                                          advance=True), pair)
            self.assertFalse(entry_allowed(pair, 0, 1.91,
                                           advance=True), pair)
        self.assertFalse(entry_allowed("ETH", 0, 2.51, advance=True))
        self.assertFalse(entry_allowed("BTC5M7", 0, 2.90,
                                       advance=True))
        self.assertIn("1.92x advance rule",
                      entry_block_reason("ETH", 0, 1.85,
                                         advance=True))
        # Normal entry: band 1.93x-2.50x whole candle, both steps.
        self.assertTrue(entry_allowed("ETH", 10, 1.96))
        self.assertFalse(entry_allowed("ETH", 10, 1.92))
        self.assertFalse(entry_allowed("ETH", 800, 1.92))
        self.assertFalse(entry_allowed("ETH", 800, 1.93))  # last 2m cutoff
        self.assertTrue(entry_allowed("ETH", 700, 1.93))
        self.assertFalse(entry_allowed("BTC5M7", 10, 1.85))
        self.assertFalse(entry_allowed("BTC5M7", 290, 1.93))  # last 1m
        self.assertTrue(entry_allowed("BTC5M7", 230, 1.93))

    def _advance_trader(self, next_payout):
        client = _AdvanceQuoteClient(same_payout=1.0096,
                                     next_payout=next_payout)
        t = make_trader(live_client_factory=lambda: client)
        t._advance_client = client
        t.set_pairs({"ETH": True})
        t.start_paper()
        base = 1_700_000_100_000 - (1_700_000_100_000 % TF)
        entry = base + 10 * TF
        closed = [candle(entry - 2 * TF, "red")]
        current = {"start_ms": entry - TF, "open_px": 100.0,
                   "close_px": 99.7}
        t.tick(entry - 30_000, candles_by_pair={"ETH": closed},
               current_by_pair={"ETH": current})
        return t, entry, closed

    def test_advance_fires_at_188_and_decision_logged(self):
        t, entry, _ = self._advance_trader(1.92)
        self.assertIn("ETH", t.active)
        self.assertTrue(t.active["ETH"]["advance"])
        self.assertEqual(t.active["ETH"]["fills"][0]["payout"], 1.92)
        dec = t.health()["entry_decisions"]
        adv = [d for d in dec if d["kind"] == "advance"]
        self.assertTrue(adv)
        self.assertEqual(adv[0]["decision"], "fired")
        self.assertEqual(adv[0]["next_payout"], 1.92)
        self.assertEqual(adv[0]["fill_result"], "filled")
        self.assertEqual(adv[0]["run_colour"], "red")
        self.assertIn("1.92x", adv[0]["rule"])
        # Sanitized: no stake/balance/PnL/user fields anywhere.
        for d in dec:
            for bad in ("stake", "balance", "pnl", "user_id"):
                self.assertNotIn(bad, d)
        t.stop()

    def test_advance_skips_at_187_then_normal_fills_logged(self):
        t, entry, closed = self._advance_trader(1.91)
        self.assertNotIn("ETH", t.active)  # advance skipped <1.92
        dec = t.health()["entry_decisions"]
        adv = [d for d in dec if d["kind"] == "advance"]
        self.assertEqual(adv[0]["decision"], "entry_skipped")
        self.assertEqual(adv[0]["next_payout"], 1.91)
        self.assertIn("1.92x advance rule", adv[0]["reason"])
        # Normal entry keeps searching the whole candle and fills
        # once payout enters the 1.93x-2.50x band; logged normal.
        t._advance_client.next_payout = 2.00
        closed = closed + [candle(entry - TF, "red")]
        t.tick(entry + 120_000, candles_by_pair={"ETH": closed})
        self.assertIn("ETH", t.active)
        self.assertFalse(t.active["ETH"].get("advance"))
        dec = t.health()["entry_decisions"]
        normal = [d for d in dec if d["kind"] == "normal"]
        self.assertTrue(normal)
        self.assertEqual(normal[0]["decision"], "filled")
        self.assertEqual(normal[0]["payout"], 2.00)
        self.assertEqual(normal[0]["fill_result"], "filled")
        t.stop()

    # ----- 1+3. open trade display -----
    def _open_row(self, t, now):
        return t.status(now_ms=now)["open_trades"][0]

    def test_step2_pending_shows_no_stale_step1_fill(self):
        t = make_trader()
        t.set_pairs({"ETH": True})
        t.start_paper()
        now = 1_700_000_400_000
        # Exact case: ETH Up step 2 pending, step 1 filled
        # $1.00 @ 2.09x must NOT show beside step 2.
        t.active["ETH"] = {
            "id": "x", "pair": "ETH", "direction": "UP",
            "run_colour": "red", "step": 2,
            "state": "awaiting_entry",
            "candle_start_ms": now - 60_000, "mode": "live",
            "pnl": -1.0,
            "fills": [{"step": 1, "stake": 1.0, "payout": 2.09}],
            "started_ms": now - 60_000}
        r = self._open_row(t, now)
        self.assertIsNone(r["stake"])
        self.assertIsNone(r["payout"])
        self.assertEqual(r["display_label"], "Entry pending")
        self.assertFalse(r["entry_window_ended"])
        t.stop()

    def test_window_ended_shows_unfilled_with_reason(self):
        t = make_trader()
        t.set_pairs({"ETH": True, "ETH1H": True})
        t.start_paper()
        now = 1_700_000_400_000
        # ETH step 2: whole 15m candle passed without fill.
        t.active["ETH"] = {
            "id": "x", "pair": "ETH", "direction": "UP",
            "run_colour": "red", "step": 2,
            "state": "awaiting_entry",
            "candle_start_ms": now - 16 * 60_000, "mode": "live",
            "pnl": -1.0, "last_payout": 1.50,
            "unfilled_reason": "payout 1.50x below 1.93x band",
            "fills": [{"step": 1, "stake": 1.0, "payout": 2.09}],
            "started_ms": now - 16 * 60_000}
        # ETH1H step 1: whole 1H candle passed, liquidity.
        t.active["ETH1H"] = {
            "id": "y", "pair": "ETH1H", "direction": "UP",
            "run_colour": "red", "step": 1,
            "state": "awaiting_entry",
            "candle_start_ms": now - 61 * 60_000, "mode": "live",
            "pnl": 0.0, "fills": [],
            "unfilled_reason": "API error: Binance error -9000: "
                               "The market lacks enough liquidity",
            "started_ms": now - 61 * 60_000}
        rows = {r["pair"]: r
                for r in t.status(now_ms=now)["open_trades"]}
        self.assertEqual(rows["ETH"]["display_label"],
                         "Step 2 unfilled")
        self.assertTrue(rows["ETH"]["entry_window_ended"])
        self.assertEqual(rows["ETH"]["unfilled_reason"],
                         "payout 1.50x below 1.93x band")
        self.assertIsNone(rows["ETH"]["payout"])
        self.assertEqual(rows["ETH1H"]["display_label"], "Unfilled")
        self.assertIn("-9000", rows["ETH1H"]["unfilled_reason"])
        t.stop()

    # ----- 2. PnL dedupe -----
    def test_duplicate_order_row_counted_once(self):
        from decimal import Decimal
        from binance_client import (dedupe_order_rows,
                                    dedupe_settled_rows,
                                    merge_sold_positions,
                                    normalize_position)
        orders = EarlySellPnlTest()._orders()
        for i, o in enumerate(orders):
            o["orderId"] = f"ord-{i}"
        # Pagination shift: SELL row appears twice.
        dup = orders + [dict(orders[1])]
        rows = merge_sold_positions([], dup)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pnl"], Decimal("2.07"))
        self.assertEqual(rows[0]["claim"], Decimal("5.07"))
        self.assertEqual(len(dedupe_order_rows(dup)), 2)
        # Exact duplicate rows drop even without ids (pagination
        # copy); distinct rows are never dropped (see regression
        # class below for shared bundleId/id BUY+SELL).
        noid = EarlySellPnlTest()._orders()
        self.assertEqual(len(dedupe_order_rows(noid + [noid[1]])), 2)
        # Settled duplicates by position id dropped once.
        raw = {"positionId": "pos-1",
               "marketTopicTitle": "Bitcoin Up or Down",
               "outcomeName": "Up", "totalCost": "1",
               "claimAmount": "2", "realizedPnl": "1",
               "settledDate": 1797570900000}
        self.assertEqual(len(dedupe_settled_rows([raw, dict(raw)])),
                         1)
        settled = [normalize_position(raw),
                   normalize_position(dict(raw))]
        rows = merge_sold_positions(settled, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pnl"], Decimal("1"))

    # ----- 4. decision log bounded + healthz field -----
    def test_decision_log_bounded_and_in_health(self):
        t = make_trader()
        for i in range(1100):
            t._log_decision("ETH", "normal", "filled", step=1,
                            direction="UP", reason=f"r{i}",
                            payout=2.0, fill_result="filled")
        # Sifat 2026-12-21: keep 1000 stored, healthz shows 100.
        self.assertEqual(len(t.entry_decisions), 1000)
        h = t.health()
        self.assertEqual(len(h["entry_decisions"]), 100)
        self.assertEqual(h["entry_decisions"][0]["reason"], "r1099")
        self.assertIn("last_advance", h)
        self.assertIn("advance_by_pair", h)
        t.stop()

    def test_decision_log_survives_restart(self):
        # 2026-12-18 22:45 ETH case: deploy restart wiped the
        # log, so "why no advance?" had no exact answer.
        t = make_trader()
        t._log_advance(
            "ETH", "entry_skipped", same_dir="UP",
            certainty={"payout": 1.0096, "price": 0.9905,
                       "source": "quote"},
            reason="next payout 1.79x below 1.88x advance rule",
            next_payout=1.79)
        t._log_decision("ETH", "normal", "filled", step=1,
                        direction="DOWN", reason="filled 1.96x",
                        payout=1.96, fill_result="filled")
        state_file = t.state_file
        t.stop()
        # Fresh process on the same state file (deploy/restart).
        t2 = AutoTrader(state_file=state_file,
                        notify=lambda x: None)
        h = t2.health()
        reasons = [d["reason"] for d in h["entry_decisions"]]
        self.assertIn("filled 1.96x", reasons)
        self.assertTrue(any("1.79x" in r for r in reasons))
        self.assertEqual(h["last_advance"]["pair"], "ETH")
        self.assertEqual(h["last_advance"]["next_payout"], 1.79)
        self.assertEqual(
            h["advance_by_pair"]["ETH"]["decision"],
            "entry_skipped")
        # Trading still starts stopped after restart.
        self.assertEqual(t2.mode, "stopped")
        t2.stop()

    def test_corrupt_decision_log_ignored(self):
        t = make_trader()
        with open(t._decision_log_file(), "w") as f:
            f.write("{not json")
        state_file = t.state_file
        t.stop()
        t2 = AutoTrader(state_file=state_file,
                        notify=lambda x: None)
        self.assertEqual(t2.health()["entry_decisions"], [])
        self.assertIsNone(t2.health()["last_advance"])
        t2.stop()

class PnlDedupeRegression20261218Test(unittest.TestCase):
    """Dec 17 PnL +$0.85 -> +$1.34 -> +$0.30 regression.

    ID-only dedupe (orderId/bundleId/clientOrderId/id) dropped
    real SELL rows sharing an id with their BUY. Correct Dec 17
    is +$0.85 stable: dedupe must drop exact/identity duplicates
    only, never a distinct trade, and a silent order/history
    failure must be visible in healthz diagnostics.
    """

    def _orders(self):
        return EarlySellPnlTest()._orders()

    def test_buy_sell_sharing_bundle_and_generic_id_both_kept(self):
        from decimal import Decimal
        from binance_client import (dedupe_order_rows,
                                    merge_sold_positions)
        orders = self._orders()
        for o in orders:  # BUY and SELL share every weak id
            o["bundleId"] = "bundle-1"
            o["clientOrderId"] = "client-1"
            o["id"] = 424242
        self.assertEqual(len(dedupe_order_rows(orders)), 2)
        rows = merge_sold_positions([], orders)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pnl"], Decimal("2.07"))
        # Even sharing a real orderId, opposite sides survive.
        for o in orders:
            o["orderId"] = "ord-shared"
        self.assertEqual(len(dedupe_order_rows(orders)), 2)
        rows = merge_sold_positions([], orders)
        self.assertEqual(rows[0]["pnl"], Decimal("2.07"))

    def test_exact_and_identity_duplicate_sell_counted_once(self):
        from decimal import Decimal
        from binance_client import merge_sold_positions
        orders = self._orders()
        for i, o in enumerate(orders):
            o["orderId"] = f"ord-{i}"
        dup = orders + [dict(orders[1])]  # exact pagination copy
        rows = merge_sold_positions([], dup)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pnl"], Decimal("2.07"))
        # Same order reappearing with a moved modifyTime also once.
        shifted = dict(orders[1], modifyTime=1797570999000)
        rows = merge_sold_positions([], orders + [shifted])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["claim"], Decimal("5.07"))
        # A distinct second sell (different amount/time) is kept:
        # proceeds add up instead of being deduped away.
        other = dict(orders[1], orderId="ord-9",
                     filledUsdtAmount="1.00", filledShareQty="1",
                     terminalTime=1797571200000)
        rows = merge_sold_positions([], orders + [other])
        self.assertEqual(rows[0]["claim"], Decimal("6.07"))

    def test_distinct_settled_sharing_generic_id_kept(self):
        from decimal import Decimal
        from binance_client import (dedupe_settled_rows,
                                    merge_sold_positions,
                                    normalize_position)
        base = {"id": 777, "marketTopicTitle": "Bitcoin Up or Down",
                "outcomeName": "Up", "totalCost": "1",
                "claimAmount": "2", "realizedPnl": "1",
                "settledDate": 1797570900000}
        other = dict(base, claimAmount="0", realizedPnl="-1",
                     settledDate=1797571800000)
        self.assertEqual(len(dedupe_settled_rows([base, other])), 2)
        # Exact duplicate settled row counted once.
        self.assertEqual(
            len(dedupe_settled_rows([base, dict(base)])), 1)
        # Same positionId but different amounts: distinct, kept.
        a = dict(base, positionId="pos-1")
        b = dict(other, positionId="pos-1")
        self.assertEqual(len(dedupe_settled_rows([a, b])), 2)
        rows = merge_sold_positions(
            [normalize_position(base), normalize_position(other)],
            [])
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(r["pnl"] for r in rows), Decimal("0"))

    def test_dec17_shape_settled_plus_sell_is_085_stable(self):
        from decimal import Decimal
        from binance_client import (merge_sold_positions,
                                    normalize_position)
        # Settled-only day total +$0.30; one early sell +$0.55
        # (bought $1.00, sold $1.55) in another market.
        settled = [normalize_position({
            "marketTopicTitle": "Bitcoin Up or Down",
            "outcomeName": "Up", "marketTopicId": 1, "marketId": 2,
            "totalCost": "1", "claimAmount": "1.30",
            "realizedPnl": "0.30", "settledDate": 1797570900000})]
        orders = [
            {"side": "BUY", "status": "FILLED", "bundleId": "b1",
             "id": 99, "marketTopicTitle": "Ethereum Up or Down",
             "outcome": "Down", "marketTopicId": 3, "marketId": 4,
             "filledUsdtAmount": "1", "filledShareQty": "2",
             "createTime": 1797570000000},
            {"side": "SELL", "status": "FILLED", "bundleId": "b1",
             "id": 99, "marketTopicTitle": "Ethereum Up or Down",
             "outcome": "Down", "marketTopicId": 3, "marketId": 4,
             "filledUsdtAmount": "1.55", "filledShareQty": "2",
             "terminalTime": 1797570600000},
        ]
        for extra in ([], [dict(orders[1])]):  # refresh / dup page
            rows = merge_sold_positions(settled, orders + extra)
            self.assertEqual(len(rows), 2)
            self.assertEqual(sum(r["pnl"] for r in rows),
                             Decimal("0.85"))

    def test_order_history_failure_recorded_in_diagnostics(self):
        from decimal import Decimal
        from binance_client import (BinancePredictionClient,
                                    pnl_diagnostics)
        c = BinancePredictionClient.__new__(BinancePredictionClient)
        c._wallet_address = "0xabc"

        def boom(path, params=None):
            if "settled-history" in path:
                return {"totalCount": 1, "positions": [{
                    "marketTopicTitle": "Bitcoin Up or Down",
                    "outcomeName": "Up", "totalCost": "1",
                    "claimAmount": "1.30", "realizedPnl": "0.30",
                    "settledDate": 1797570900000}]}
            raise RuntimeError("order history down")
        c._signed_get = boom
        rows = c.settled_positions()
        self.assertEqual(len(rows), 1)  # settled PnL still returns
        self.assertEqual(rows[0]["pnl"], Decimal("0.30"))
        diag = pnl_diagnostics()
        self.assertIn("order history down", diag["last_sold_error"])
        self.assertEqual(diag["settled_rows"], 1)
        self.assertEqual(diag["sold_rows_merged"], 0)
        self.assertIsNotNone(diag["last_fetch_at_ms"])

        # Success path: counts recorded, error cleared.
        orders = self._orders()
        for o in orders:
            o["bundleId"] = "bundle-1"
            o["id"] = 424242

        def ok(path, params=None):
            if "settled-history" in path:
                return {"totalCount": 0, "positions": []}
            return {"total": 3, "orders": orders + [dict(orders[1])]}
        c._signed_get = ok
        rows = c.settled_positions()
        self.assertEqual(rows[0]["pnl"], Decimal("2.07"))
        diag = pnl_diagnostics()
        self.assertIsNone(diag["last_sold_error"])
        self.assertEqual(diag["order_rows"], 3)
        self.assertEqual(diag["order_deduped_dropped"], 1)
        self.assertEqual(diag["sold_rows_merged"], 1)

    def test_healthz_sold_merge_diagnostics_sanitized(self):
        import time as _time
        from binance_client import pnl_diagnostics
        h = webapp._health_json(None, None, _time.time(),
                                pnl_diagnostics)
        self.assertIn("sold_merge_diagnostics", h)
        diag = h["sold_merge_diagnostics"]
        for key in ("last_fetch_at_ms", "settled_rows",
                    "settled_deduped_dropped", "order_rows",
                    "order_deduped_dropped", "sold_rows_merged",
                    "last_sold_error"):
            self.assertIn(key, diag)
        # Counts/error/time only: no amount/id/secret fields.
        for bad in ("pnl", "balance", "stake", "wallet",
                    "user_id", "secret", "token"):
            self.assertNotIn(bad, json.dumps(diag).lower())


class SoldMergeGrouping20261218Test(unittest.TestCase):
    """Dec 16/17 sell profit missing after dedupe deploys.

    Suspects fixed: vacuous id matching (topic-only group vs
    market-only settled row, same outcome, different candle),
    settled identity dedupe dropping distinct rows, generic
    title grouping netting different candles/days together.
    """

    def _order(self, side, usdt, shares, ms, **kw):
        o = {"side": side, "status": "FILLED",
             "marketTopicTitle": kw.pop("title", "Ethereum Up or Down"),
             "outcome": kw.pop("outcome", "Up"),
             "filledUsdtAmount": usdt, "filledShareQty": shares,
             "terminalTime": ms, "createTime": ms}
        o.update(kw)
        return o

    def test_generic_title_different_days_never_net(self):
        from decimal import Decimal
        from binance_client import merge_sold_positions
        d1 = 1797516000000   # 2026-12-17 Dhaka daytime
        d2 = d1 + 86400000   # 2026-12-18
        orders = [
            self._order("BUY", "1", "2", d1),
            self._order("SELL", "1.55", "2", d1 + 600000),
            self._order("BUY", "1", "2", d2),
            self._order("SELL", "0.40", "2", d2 + 600000),
        ]
        stats = {}
        rows = merge_sold_positions([], orders, stats=stats)
        sold = [r for r in rows if r["sold"]]
        self.assertEqual(len(sold), 2)
        self.assertEqual(sorted(r["pnl"] for r in sold),
                         [Decimal("-0.60"), Decimal("0.55")])
        self.assertEqual(len(stats["sold_by_day"]), 2)
        self.assertEqual(stats["groups_without_ids"], 2)
        self.assertEqual(stats["guard_counts"]["appended"], 2)

    def test_disjoint_ids_do_not_match_wrong_candle(self):
        from decimal import Decimal
        from binance_client import (merge_sold_positions,
                                    normalize_position)
        # Settled losing row: marketId only, same outcome/title
        # differs. Sell group: topicId only. Old vacuous match
        # replaced/skipped against this wrong row.
        settled = [normalize_position({
            "marketTopicTitle": "Bitcoin Up or Down - Dec 17 1PM ET",
            "outcomeName": "Up", "marketId": 555,
            "totalCost": "1", "claimAmount": "0",
            "realizedPnl": "-1", "settledDate": 1797516000000})]
        orders = [
            self._order("BUY", "1", "2", 1797516000000,
                        title="Ethereum Up or Down - Dec 17 2PM ET",
                        marketTopicId=999),
            self._order("SELL", "1.55", "2", 1797516600000,
                        title="Ethereum Up or Down - Dec 17 2PM ET",
                        marketTopicId=999),
        ]
        stats = {}
        rows = merge_sold_positions(settled, orders, stats=stats)
        self.assertEqual(len(rows), 2)  # settled kept + sold added
        self.assertEqual(sum(r["pnl"] for r in rows),
                         Decimal("-0.45"))
        self.assertEqual(stats["guard_counts"]["appended"], 1)
        self.assertEqual(stats["guard_counts"]["replaced"], 0)

    def test_settled_exact_only_distinct_rows_kept(self):
        from binance_client import dedupe_settled_rows
        base = {"positionId": "pos-1",
                "marketTopicTitle": "Bitcoin Up or Down - A",
                "outcomeName": "Up", "totalCost": "1",
                "claimAmount": "2", "realizedPnl": "1",
                "marketTopicId": 1, "marketId": 2,
                "settledDate": 1797516000000}
        other = dict(base,
                     marketTopicTitle="Ethereum Up or Down - B")
        # Identity composite would drop `other`; exact-only keeps.
        self.assertEqual(len(dedupe_settled_rows([base, other])), 2)
        self.assertEqual(
            len(dedupe_settled_rows([base, dict(base)])), 1)

    def test_partial_sell_appends_and_stats(self):
        from decimal import Decimal
        from binance_client import (merge_sold_positions,
                                    normalize_position)
        settled = [normalize_position({
            "marketTopicTitle": "NVDA - Dec 18 12PM ET",
            "outcomeName": "Up", "marketTopicId": 111,
            "marketId": 222, "totalCost": "3", "claimAmount": "3",
            "realizedPnl": "0", "shares": "3",
            "settledDate": 1797570900000})]
        orders = EarlySellPnlTest()._orders(
            sell_usdt="2.535", sell_shares="3")
        stats = {}
        rows = merge_sold_positions(settled, orders, stats=stats)
        self.assertEqual(sum(r["pnl"] for r in rows),
                         Decimal("2.535"))
        self.assertEqual(stats["guard_counts"]["partial"], 1)
        self.assertEqual(stats["groups_with_ids"], 1)
        self.assertEqual(sum(stats["sold_by_day"].values()), 1)

    def test_already_includes_guard_counts_and_no_day_row(self):
        from decimal import Decimal
        from binance_client import (merge_sold_positions,
                                    normalize_position)
        settled = [normalize_position({
            "marketTopicTitle": "NVDA - Dec 18 12PM ET",
            "outcomeName": "Up", "marketTopicId": 111,
            "marketId": 222, "totalCost": "3", "claimAmount": "0",
            "realizedPnl": "2.07", "settledDate": 1797570900000})]
        stats = {}
        rows = merge_sold_positions(
            settled, EarlySellPnlTest()._orders(), stats=stats)
        self.assertEqual(len(rows), 1)
        self.assertEqual(stats["guard_counts"]["already_includes"], 1)
        self.assertEqual(stats["sold_by_day"], {})


class Dec19BatchTest(unittest.TestCase):
    """Sifat 2026-12-19 batch: first check within ~3s of candle
    start, liquidity retry at reduced stake, step-2 advance
    threshold 1.75x since 2026-12-20 (step 1 1.92x since
    2026-12-21)."""

    def test_advance_thresholds_by_step(self):
        # Step 1 advance: 1.92x floor (Sifat 2026-12-21).
        self.assertFalse(entry_allowed("BTC15", 0, 1.85,
                                       advance=True, step=1))
        self.assertFalse(entry_allowed("BTC15", 0, 1.91,
                                       advance=True, step=1))
        self.assertTrue(entry_allowed("BTC15", 0, 1.92,
                                      advance=True, step=1))
        # Step 2 advance: 1.75x floor (Sifat 2026-12-20, was
        # 1.80x), all timeframes, band max.
        for pair in ("BTC15", "BTC5M7", "ETH1H"):
            self.assertTrue(entry_allowed(pair, 0, 1.75,
                                          advance=True, step=2),
                            pair)
            self.assertTrue(entry_allowed(pair, 0, 1.7886,
                                          advance=True, step=2),
                            pair)
            self.assertFalse(entry_allowed(pair, 0, 1.74,
                                           advance=True, step=2),
                             pair)
        self.assertFalse(entry_allowed("BTC15", 0, 2.51,
                                       advance=True, step=2))
        self.assertIn("1.75x advance rule",
                      entry_block_reason("BTC15", 0, 1.74,
                                         advance=True, step=2))
        self.assertIn("1.92x advance rule",
                      entry_block_reason("BTC15", 0, 1.86,
                                         advance=True, step=1))
        # Normal: band 1.93x-2.50x whole candle.
        self.assertFalse(entry_allowed("BTC15", 10, 1.92))
        self.assertFalse(entry_allowed("BTC15", 800, 1.92))
        self.assertFalse(entry_allowed("BTC15", 800, 1.93))  # cutoff
        self.assertTrue(entry_allowed("BTC15", 700, 1.93))

    def test_tick_wait_aligned_to_boundary(self):
        t = make_trader()
        self.addCleanup(t.stop)
        w = t._tick_wait_sec
        boundary = 1_700_000_100  # divisible by 300
        self.assertEqual(boundary % 300, 0)
        # Just before boundary: tick at boundary +0.3s.
        self.assertAlmostEqual(w(boundary - 2.0), 2.3)
        # Step-2 advance retry window (Sifat 2026-12-20 21:03):
        # tick lands near boundary-15.3s, then every ~3s so a
        # failed advance order retries before candle end.
        self.assertAlmostEqual(w(boundary - 23.0), 2.7)
        self.assertEqual(w(boundary - 14.0), 3.0)
        self.assertEqual(w(boundary - 5.0), 3.0)
        # Just after: 1s ticks through the first ~3s.
        self.assertEqual(w(boundary + 0.3), 1.0)
        self.assertEqual(w(boundary + 1.3), 1.0)
        self.assertEqual(w(boundary + 2.3), 1.0)
        # Mid-candle: normal 5s tick when idle.
        self.assertEqual(w(boundary + 60), 5.0)
        self.assertEqual(w(boundary + 200), 5.0)
        # Sifat 2026-12-21: while a round awaits entry, tick
        # caps at 2s so normal retry really runs every 2s.
        t.active["ETH"] = {"pair": "ETH", "direction": "UP",
                           "step": 1, "state": "awaiting_entry",
                           "candle_start_ms": 0, "mode": "paper",
                           "pnl": 0.0, "fills": []}
        self.assertEqual(w(boundary + 60), 2.0)
        self.assertEqual(w(boundary + 200), 2.0)

    def test_pair_order_prearmed_first(self):
        t = make_trader()
        t.set_pairs({"BTC15": True, "ETH5": True, "ETH1H": True})
        # ETH5 one candle short of signal (n=5, run 4).
        m = t.machines["ETH5"]
        m.run_colour, m.run_count = "red", 4
        # BTC15 awaiting entry.
        t.active["BTC15"] = {"pair": "BTC15", "direction": "UP",
                             "step": 1, "state": "awaiting_entry",
                             "candle_start_ms": 0, "mode": "paper",
                             "pnl": 0.0, "fills": []}
        order = [p for p, _ in t._pair_order(0)]
        self.assertLess(order.index("BTC15"), order.index("ETH5"))
        self.assertLess(order.index("ETH5"), order.index("ETH1H"))
        t.stop()

    def test_feed_cache_refetches_after_boundary(self):
        from auto_trade import BinanceFeed
        now = [1_700_000_100.0]  # boundary (divisible by 300)
        feed = BinanceFeed(now_fn=lambda: now[0])
        calls = []

        def fake_klines(symbol, tf_sec, limit):
            calls.append(now[0])
            # Rows ending with the just-closed candle.
            start = int(now[0]) - tf_sec
            return [[(start - tf_sec) * 1000, "100", "101", "99",
                     "100.5", "1", (start - 1) * 1000],
                    [start * 1000, "100", "101", "99", "99.5",
                     "1", (start + tf_sec - 1) * 1000],
                    [int(now[0]) * 1000, "100", "101", "99",
                     "100.2", "1", (int(now[0]) + tf_sec - 1) * 1000]]

        feed._klines = fake_klines
        # Cache from before the boundary (missing just-closed).
        feed._cache[("BTCUSDT", 900)] = (
            now[0] - 5,
            [{"start_ms": (int(now[0]) - 1800) * 1000,
              "colour": "red", "open_px": 100.0,
              "close_px": 99.0}])
        out = feed.closed_candles("BTCUSDT", 900)
        self.assertEqual(len(calls), 1)  # refetched, not stale
        self.assertEqual(out[-1]["start_ms"],
                         (int(now[0]) - 900) * 1000)

    def test_liquidity_retry_halves_stake(self):
        class Client:
            def __init__(self):
                self.stakes = []

            def quote_for(self, pair, direction, stake, end_ms,
                          fresh_retry=False):
                self.stakes.append(stake)
                if len(self.stakes) <= 2:
                    raise RuntimeError(
                        "Binance error -9000: The market lacks "
                        "enough liquidity for this trade.")
                return {"payout": 2.10, "quote_id": "q"}

            def place_market_order(self, q, stake):
                return {"orderId": "o1"}

            def verify_order_fill(self, pending):
                return {"state": "filled",
                        "filled_usdt": pending["stake"],
                        "status": "FILLED", "detail": "ok"}

        client = Client()
        t = make_trader(live_client_factory=lambda: client)
        t.set_pairs({"BTC15": True})
        t.mode = "live"
        base = 1_700_000_100_000 - (1_700_000_100_000 % TF)
        t.active["BTC15"] = {
            "id": f"BTC15-{base}", "pair": "BTC15",
            "direction": "UP", "run_colour": "red", "step": 2,
            "state": "awaiting_entry", "candle_start_ms": base,
            "mode": "live", "pnl": 0.0,
            "fills": [{"step": 1, "stake": 1.0, "payout": 2.0}],
            "started_ms": base}
        # Step-2 stake $2 -> liquidity fail -> $1 -> fail -> $1
        # again (floor $1: Binance rejects $0.50, live 2026-12-19
        # 20:15 ETH) and fills.
        for offset in (100_000, 105_000, 110_000):
            t._try_entry("BTC15", base + offset)
        self.assertEqual(client.stakes, [2.0, 1.0, 1.0])
        rnd = t.active["BTC15"]
        self.assertEqual(rnd["state"], "awaiting_settle")
        self.assertEqual(rnd["fills"][-1]["stake"], 1.0)
        self.assertEqual(t.live_errors, 0)
        self.assertEqual(t.mode, "live")
        t.stop()

    def test_confirmed_failed_retry_halves_stake(self):
        msgs = []
        client = _VerifyClient([
            _verdict("failed", 0.0, "FAILED"),
            _verdict("filled", 1.0, "FILLED")], payout=2.10)
        stakes = []
        orig_quote = client.quote_for

        def quote(pair, direction, stake, end_ms,
                  fresh_retry=False):
            stakes.append(stake)
            return orig_quote(pair, direction, stake, end_ms,
                              fresh_retry=fresh_retry)

        client.quote_for = quote
        t = make_trader(live_client_factory=lambda: client,
                        notify=msgs.append)
        t.set_pairs({"BTC15": True})
        t.mode = "live"
        base = 1_700_000_100_000 - (1_700_000_100_000 % TF)
        t.active["BTC15"] = {
            "id": f"BTC15-{base}", "pair": "BTC15",
            "direction": "UP", "run_colour": "red", "step": 1,
            "state": "awaiting_entry", "candle_start_ms": base,
            "mode": "live", "pnl": 0.0, "fills": [],
            "started_ms": base}
        t._try_entry("BTC15", base + 100_000)  # failed, no book
        self.assertEqual(t.active["BTC15"]["fills"], [])
        self.assertEqual(msgs, [])
        t._try_entry("BTC15", base + 105_000)  # $1 floor retry fills
        self.assertEqual(stakes, [1.0, 1.0])
        self.assertEqual(t.active["BTC15"]["fills"][-1]["stake"],
                         1.0)
        t.stop()


class BatchDec21EveningTest(unittest.TestCase):
    """Eth 5m n=4 + error toast cap (NVDA hours restored Dec 22)."""

    def test_eth5m4_pair_and_history_mapping(self):
        from auto_trade import PAIRS, pair_label, entry_allowed
        cfg = PAIRS["ETH5M4"]
        self.assertEqual((cfg["tf_sec"], cfg["n"]), (300, 4))
        self.assertTrue(cfg["default_on"])
        self.assertEqual(pair_label("ETH5M4"), "Eth 5m n=4")
        self.assertEqual(cfg["band"], (1.93, 2.50))
        self.assertTrue(entry_allowed("ETH5M4", 10, 2.00))
        self.assertFalse(entry_allowed("ETH5M4", 10, 1.92))
        self.assertTrue(entry_allowed("ETH5M4", 10, 1.92,
                                     advance=True, step=1))
        self.assertTrue(entry_allowed("ETH5M4", 10, 1.75,
                                     advance=True, step=2))
        import pnl
        self.assertEqual(pnl.BOT_PAIR_DISPLAY["ETH5M4"], "ETH 5m")
        self.assertEqual(pnl._BOT_TF_MS["ETH5M4"], 300_000)
        self.assertEqual(len(PAIRS), 14)

    def test_nvda_market_open_us_hours_only(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from auto_trade import pair_market_open, PAIRS
        dhaka = ZoneInfo("Asia/Dhaka")
        def ms(y, mo, d, h, mi=0):
            return int(datetime(y, mo, d, h, mi,
                                tzinfo=dhaka).timestamp() * 1000)
        # Restored 2026-12-22: NVDA closed outside US hours,
        # crypto pairs always open, toggle default untouched.
        self.assertFalse(pair_market_open(
            "NVDA15", ms(2026, 12, 22, 11, 0)))  # Tue 11:00 Dhaka
        self.assertTrue(pair_market_open(
            "NVDA15", ms(2026, 12, 22, 21, 0)))  # Tue 21:00 Dhaka
        self.assertFalse(pair_market_open(
            "NVDA15", ms(2026, 12, 19, 21, 0)))  # Saturday
        self.assertTrue(pair_market_open(
            "ETH", ms(2026, 12, 22, 11, 0)))
        self.assertTrue(PAIRS["NVDA15"]["default_on"])

    def test_nvda_n3_separate_pair_default_off(self):
        # Sifat 2026-12-23: NVDA n=3 beside n=5, same window,
        # $1/$2, default OFF (he toggles on), n=5 unchanged.
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from auto_trade import PAIRS, pair_label, pair_market_open, entry_allowed
        cfg = PAIRS["NVDA15N3"]
        self.assertEqual((cfg["tf_sec"], cfg["n"], cfg["asset"]), (900, 3, "NVDA"))
        self.assertFalse(cfg["default_on"])
        self.assertEqual(pair_label("NVDA15N3"), "NVDA 15m N=3")
        self.assertEqual(cfg["band"], PAIRS["NVDA15"]["band"])
        self.assertEqual(PAIRS["NVDA15"]["n"], 5)
        self.assertTrue(PAIRS["NVDA15"]["default_on"])
        dhaka = ZoneInfo("Asia/Dhaka")
        def ms(y, mo, d, h, mi=0):
            return int(datetime(y, mo, d, h, mi, tzinfo=dhaka).timestamp() * 1000)
        self.assertFalse(pair_market_open("NVDA15N3", ms(2026, 12, 22, 11, 0)))
        self.assertTrue(pair_market_open("NVDA15N3", ms(2026, 12, 22, 21, 0)))
        self.assertTrue(entry_allowed("NVDA15N3", 10, 2.00))
        self.assertTrue(entry_allowed("NVDA15N3", 10, 1.75, advance=True, step=2))
        import pnl
        self.assertEqual(pnl.BOT_PAIR_DISPLAY["NVDA15N3"], "NVDA 15m")
        self.assertEqual(pnl._BOT_TF_MS["NVDA15N3"], 900_000)
        html = open("webapp.html", encoding="utf-8").read()
        self.assertIn('NVDA15N3: "NVDA 15m N=3"', html)
        t = make_trader()
        self.assertFalse(t.pairs_on["NVDA15N3"])
        self.assertEqual(t.pair_stakes["NVDA15N3"], {1: 1.0, 2: 2.0})

    def test_error_toast_cap_in_webapp(self):
        html = open("webapp.html", encoding="utf-8").read()
        self.assertIn("_errToastAllowed", html)
        self.assertIn("return n <= 5;", html)
        self.assertIn('ETH5M4: "Eth 5m n=4"', html)


class PairAdvanceSettingTest(unittest.TestCase):
    """Sifat 2026-12-22: per-pair Advance setting panel."""

    def test_defaults_unchanged(self):
        t = make_trader()
        ps = t.pair_settings_for("ETH5M7")
        self.assertEqual(ps["advance_step1_min"], 1.92)
        self.assertEqual(ps["advance_step2_min"], 1.75)
        self.assertEqual((ps["band_min"], ps["band_max"]), (1.93, 2.50))
        self.assertEqual(ps["certainty_step1_max"], 1.04)
        self.assertEqual(ps["certainty_step2_max"], 1.06)
        self.assertIsNone(ps["advance_enabled"])
        # 5m advance follows timeframe toggle (off by default),
        # 15m on by default.
        self.assertFalse(t.advance_enabled_for("ETH5M7"))
        self.assertTrue(t.advance_enabled_for("ETH"))

    def test_override_applies_only_to_that_pair(self):
        t = make_trader()
        t.set_pair_settings("ETH5M7", {
            "advance_enabled": True, "advance_step1_min": 1.85,
            "band_min": 1.80, "band_max": 2.20})
        ps = t.pair_settings_for("ETH5M7")
        # Advance 1.88x now allowed for ETH5M7 only.
        self.assertTrue(entry_allowed(
            "ETH5M7", 0, 1.88, advance=True, step=1, settings=ps))
        self.assertFalse(entry_allowed(
            "BTC5M7", 0, 1.88, advance=True, step=1,
            settings=t.pair_settings_for("BTC5M7")))
        # Normal band lowered for ETH5M7 only.
        self.assertTrue(entry_allowed(
            "ETH5M7", 10, 1.85, settings=ps))
        self.assertFalse(entry_allowed(
            "BTC5M7", 10, 1.85,
            settings=t.pair_settings_for("BTC5M7")))
        self.assertIn("1.80x band", entry_block_reason(
            "ETH5M7", 10, 1.75, settings=ps))
        # Per-pair advance on beats timeframe-off for that pair.
        self.assertTrue(t.advance_enabled_for("ETH5M7"))
        self.assertFalse(t.advance_enabled_for("BTC5M7"))

    def test_certainty_override(self):
        t = make_trader()
        t.set_pair_settings("ETH", {"certainty_step1_max": 1.10})
        ps = t.pair_settings_for("ETH")
        m = PairMachine("ETH")
        m.run_count, m.run_colour = 1, "red"
        m.last_candle_start = 0
        cur = {"start_ms": TF, "open_px": 100.0, "close_px": 99.0}
        now = TF + TF - 30_000
        self.assertEqual(advance_signal(
            "ETH", m, cur, now, 1.08, settings=ps), "UP")
        self.assertIsNone(advance_signal("ETH", m, cur, now, 1.08))

    def test_persistence_and_reset(self):
        t = make_trader()
        t.set_pair_settings("NVDA15", {"advance_step1_min": 1.95,
                                       "advance_enabled": False})
        t2 = AutoTrader(state_file=t.state_file,
                        notify=lambda x: None)
        self.assertEqual(
            t2.pair_settings_for("NVDA15")["advance_step1_min"], 1.95)
        self.assertFalse(t2.advance_enabled_for("NVDA15"))
        self.assertEqual(
            t2.pair_settings_for("ETH")["advance_step1_min"], 1.92)
        st = t2.set_pair_settings("NVDA15", reset=True)
        self.assertEqual(
            st["pair_settings"]["NVDA15"]["advance_step1_min"], 1.92)
        self.assertFalse(st["pair_settings"]["NVDA15"]["custom"])

    def test_validation(self):
        t = make_trader()
        with self.assertRaises(ValueError):
            t.set_pair_settings("ETH", {"band_min": 2.60,
                                        "band_max": 2.50})
        with self.assertRaises(ValueError):
            t.set_pair_settings("ETH", {"advance_step1_min": 9})
        with self.assertRaises(ValueError):
            t.set_pair_settings("NOPE", {"band_min": 1.90})

    def test_ui_has_advance_setting(self):
        html = open("webapp.html", encoding="utf-8").read()
        self.assertIn("Advance setting ›", html)
        self.assertIn("openPairSettings", html)
        self.assertIn("/api/auto/pair-settings", html)
        self.assertIn("Normal band min", html)



class WeakSignalFilterTest(unittest.TestCase):
    """Sifat 2026-12-24: weak filter only ETH (>=4/6) + BTC15 (>=5/6)."""

    def _feed(self, t, pair, colours, base=1_700_000_100_000):
        for i, c in enumerate(colours):
            start = base + i * TF
            t._on_candle(pair, candle(start, c), start + TF)

    def test_eth_weak_skipped_then_reevaluated(self):
        t = make_trader(); t.set_pairs({"ETH": True}); t.start_paper()
        # Last 6 at signal: R G R G G G? build weak: G R G R then GG
        # aligned green = 4 -> passes ETH. Use R R G R G G = 3 aligned.
        self._feed(t, "ETH",
                   ["red", "red", "green", "red", "green", "green"])
        self.assertNotIn("ETH", t.active)  # 3/6 < 4 skipped
        m = t.machines["ETH"]
        self.assertFalse(m.in_round)
        self.assertIsNone(m.cooldown_colour)  # no cooldown on skip
        # Next green: last6 = R G R G G G = 4 aligned -> signal fires.
        self._feed(t, "ETH", ["green"],
                   base=1_700_000_100_000 + 6 * TF)
        self.assertIn("ETH", t.active)
        self.assertEqual(t.active["ETH"]["direction"], "DOWN")
        t.stop()

    def test_btc15_needs_5_and_toggle_off(self):
        t = make_trader(); t.set_pairs({"BTC15": True}); t.start_paper()
        # R G G R G G = 4 aligned < 5 -> skipped for BTC15.
        self._feed(t, "BTC15",
                   ["red", "green", "green", "red", "green", "green"])
        self.assertNotIn("BTC15", t.active)
        # Toggle OFF (persisted): next green signals (would be 5/6
        # anyway, so use fresh trader sequence below for proof).
        t.set_pair_settings("BTC15", {"weak_filter_enabled": False})
        t2 = AutoTrader(state_file=t.state_file, notify=lambda x: None)
        self.assertFalse(
            t2.pair_settings_for("BTC15")["weak_filter_enabled"])
        self.assertTrue(
            t2.pair_settings_for("ETH")["weak_filter_enabled"])
        t.stop()
        t2.set_pairs({"BTC15": True}); t2.start_paper()
        self._feed(t2, "BTC15",
                   ["red", "red", "green", "red", "green", "green"])
        self.assertIn("BTC15", t2.active)  # 3/6 but filter OFF
        t2.stop()

    def test_other_pair_not_filtered_and_defaults(self):
        t = make_trader()
        self.assertTrue(t.pair_settings_for("ETH")["weak_filter_enabled"])
        self.assertTrue(
            t.pair_settings_for("BTC15")["weak_filter_enabled"])
        m = PairMachine("ETH5"); m.recent_colours = ["red"] * 4 + ["green"] * 2
        self.assertEqual(weak_filter_blocks("ETH5", m, "green"),
                         (False, None, None))
        # Reset returns default ON.
        t.set_pair_settings("ETH", {"weak_filter_enabled": False})
        st = t.set_pair_settings("ETH", reset=True)
        self.assertTrue(st["pair_settings"]["ETH"]["weak_filter_enabled"])
        with self.assertRaises(ValueError):
            t.set_pair_settings("ETH", {"weak_filter_enabled": "yes"})

    def test_advance_weak_blocked(self):
        t = make_trader(); t.set_pairs({"BTC15": True}); t.start_paper()
        m = t.machines["BTC15"]
        # 5 closed: R R G R G (run green x1), current green presumed
        # -> aligned 3/6 < 5, advance must not quote/place.
        m.recent_colours = ["red", "red", "green", "red", "green"]
        m.run_colour, m.run_count = "green", 1
        base = 1_700_000_100_000
        m.last_candle_start = base - TF
        cur = {"start_ms": base, "open_px": 100.0, "close_px": 101.0}
        t._try_advance("BTC15", base + TF - 30_000, cur)
        self.assertNotIn("BTC15", t.active)
        self.assertEqual(t.last_advance["decision"],
                         "weak_signal_skipped")
        t.stop()

    def test_ui_weak_filter_only_two_pairs(self):
        html = open("webapp.html", encoding="utf-8").read()
        self.assertIn("Weak signal filter", html)
        self.assertIn('k === "ETH" || k === "BTC15"', html)
        self.assertIn("weak_filter_enabled", html)


class Batch20261222Test(unittest.TestCase):
    """Sifat Start 2026-12-22 23:47 noted batch."""

    def test_active_round_persists_and_waits_for_start(self):
        t = make_trader()
        base = 1_700_000_100_000
        t.active["ETH"] = {
            "id": f"ETH-{base}", "pair": "ETH", "direction": "UP",
            "run_colour": "red", "step": 1, "state": "awaiting_settle",
            "candle_start_ms": base, "mode": "live", "pnl": 0.0,
            "fills": [{"step": 1, "stake": 1.0, "payout": 1.92}],
            "started_ms": base}
        t._save_state()
        t2 = AutoTrader(state_file=t.state_file,
                        notify=lambda x: None)
        self.assertEqual(t2.mode, "stopped")  # never auto LIVE
        t2._activate_ctx("live")
        self.assertIn("ETH", t2.active)
        self.assertTrue(t2.active["ETH"].get("restored"))
        # Frozen while stopped: settle candle does not book.
        t2._on_candle("ETH", candle(base, "green"), base + TF)
        self.assertIn("ETH", t2.active)
        self.assertEqual(t2.rounds, [])
        # After Start it settles normally.
        t2._resume_restored("live")
        t2.mode = "live"
        t2._on_candle("ETH", candle(base, "green"), base + TF)
        self.assertEqual(len(t2.rounds), 1)
        self.assertEqual(t2.rounds[0]["result"], "WIN")

    def test_notify_retry_dedupe_no_duplicate(self):
        sent = []
        state = {"fail": True}
        def notify(text):
            if state["fail"]:
                return False
            sent.append(text)
            return True
        t = make_trader(notify=notify)
        self.assertFalse(t._notify_keyed("result:x", "hello",
                                         mode="live"))
        self.assertNotIn("result:x", t.notified)
        self.assertIn("result:x", t.pending_notifications)
        # Same key again: no duplicate queue/send.
        self.assertFalse(t._notify_keyed("result:x", "hello",
                                         mode="live"))
        state["fail"] = False
        t._notify_retry_at = 0
        t._retry_pending_notifications(1_700_000_000_000)
        self.assertEqual(sent, ["hello"])
        self.assertIn("result:x", t.notified)
        # Already notified: never again.
        self.assertFalse(t._notify_keyed("result:x", "hello",
                                         mode="live"))
        self.assertEqual(sent, ["hello"])

    def test_cutoff_both_steps_advance_unchanged(self):
        for pair, tf, cut in (("BTC5M7", 300, 60), ("ETH", 900, 120),
                              ("ETH1H", 3600, 300)):
            self.assertTrue(entry_allowed(pair, tf - cut - 1, 2.0,
                                          step=1))
            self.assertFalse(entry_allowed(pair, tf - cut, 2.0,
                                           step=1))
            self.assertFalse(entry_allowed(pair, tf - cut, 2.0,
                                           step=2))
            # Advance unchanged by cutoff.
            self.assertTrue(entry_allowed(pair, tf - 1, 1.92,
                                          advance=True, step=1))

    def test_stale_feed_guard(self):
        t = make_trader()
        base = 1_700_000_100_000  # 15m bucket aligned
        fresh = [candle(base - TF, "red")]
        self.assertFalse(t._feed_is_stale("ETH", fresh, base + 1000))
        stale = [candle(base - 2 * TF, "red")]
        self.assertTrue(t._feed_is_stale("ETH", stale,
                                         base + 31_000))
        # Within grace: not stale yet.
        self.assertFalse(t._feed_is_stale("ETH", stale,
                                          base + 10_000))

    def test_advance_history_miss_backup(self):
        t = make_trader()
        t.entry_decisions = [
            {"pair": "ETH", "kind": "advance", "step": 1,
             "direction": "UP", "next_payout": 1.79,
             "decision": "entry_skipped", "reason": "payout 1.79x below rule",
             "at": "2026-12-22T10:00:00+06:00",
             "fill_result": "unfilled"},
            {"pair": "ETH", "kind": "advance", "step": 1,
             "direction": "DOWN", "next_payout": 1.92,
             "decision": "fired", "reason": "placed",
             "at": "2026-12-22T11:00:00+06:00",
             "fill_result": "filled"}]
        t.rounds = [{"id": "ETH-1", "pair": "ETH",
                     "direction": "UP", "mode": "live",
                     "result": "UNFILLED", "reason": "liquidity",
                     "pnl": 0.0, "fills": [],
                     "finished_ms": 1_700_000_000_000}]
        h = t.advance_history()["ETH"]
        self.assertEqual((h["count"], h["min"], h["max"]),
                         (2, 1.79, 1.92))
        misses = t.miss_report()
        self.assertFalse(any(m["reason"] == "liquidity"
                             for m in misses))
        self.assertTrue(any("payout" in m["reason"]
                            for m in misses))
        backup = t.backup_export()
        self.assertIn("pair_settings", backup)
        self.assertEqual(len(backup["rounds"]), 1)
        st = t.status()
        self.assertIn("advance_history", st)
        self.assertIn("miss_report", st)

    def test_ui_batch_items(self):
        html = open("webapp.html", encoding="utf-8").read()
        self.assertIn("Miss report", html)
        self.assertNotIn("Advance payout history", html)
        self.assertIn("/api/auto/backup", html)
        self.assertIn("Backup export", html)


class PaperLiquidityResetTest(unittest.TestCase):
    """Sifat 2026-12-24: paper liquidity check + paper reset."""

    def _rnd(self, base=1_700_000_100_000):
        return {"id": f"ETH-{base}", "pair": "ETH",
                "direction": "DOWN", "run_colour": "green",
                "step": 1, "state": "awaiting_entry",
                "candle_start_ms": base, "mode": "paper",
                "pnl": 0.0, "fills": [], "started_ms": base}

    def test_paper_liquidity_fail_retries_not_simulated_fill(self):
        class NoLiq:
            last_market_reason = ""
            def quote_for(self, pair, direction, stake, end_ms):
                raise RuntimeError(
                    "Binance -9000 market lacks enough liquidity")
        t = make_trader(live_client_factory=lambda: NoLiq())
        self.addCleanup(t.stop)
        t.set_pairs({"ETH": True}); t.start_paper()
        rnd = self._rnd(); t.active["ETH"] = rnd
        t._try_entry("ETH", rnd["candle_start_ms"])
        self.assertEqual(rnd["state"], "awaiting_entry")
        self.assertEqual(rnd["fills"], [])
        self.assertIn("liquidity", rnd["unfilled_reason"])
        # halved-stake retry armed like live
        self.assertLess(
            t._liquidity_stake_scale[f"{rnd['id']}-s1"], 1.0)
        # Demo liquidity = market condition: no app toast
        # (last_error empty), still in healthz last_errors.
        self.assertEqual(t.last_error, "")
        self.assertTrue(any(
            "liquidity" in e["error"]
            for e in t.health()["last_errors"]))

    def test_paper_quote_fill_is_liquidity_checked(self):
        class Q:
            last_market_reason = ""
            def quote_for(self, pair, direction, stake, end_ms):
                return {"payout": 2.10, "quote_id": "q"}
        t = make_trader(live_client_factory=lambda: Q())
        rnd = self._rnd()
        fill = t._paper_entry("ETH", rnd, 1.0, 0)
        self.assertTrue(fill["liquidity_checked"])
        self.assertFalse(fill["simulated"])

    def test_paper_market_missing_no_simulated_fill(self):
        class Q:
            last_market_reason = "no market"
            def quote_for(self, pair, direction, stake, end_ms):
                return None
        t = make_trader(live_client_factory=lambda: Q())
        rnd = self._rnd()
        self.assertIsNone(t._paper_entry("ETH", rnd, 1.0, 0))
        self.assertEqual(rnd["unfilled_reason"], "no market")

    def test_reset_paper_only(self):
        t = make_trader()
        t.rounds = [
            {"id": "ETH-1", "pair": "ETH", "mode": "paper",
             "pnl": 5.14, "fills": [], "finished_ms": 1},
            {"id": "ETH-2", "pair": "ETH", "mode": "live",
             "pnl": -3.0, "fills": [], "finished_ms": 2}]
        t.paper_balance = 55.14
        t.active["BTC15"] = dict(self._rnd(), id="BTC15-9",
                                 pair="BTC15")
        t.active["ETH"] = dict(self._rnd(), id="ETH-9",
                               mode="live")
        with self.assertRaises(RuntimeError):
            t.reset_paper()
        t.reset_paper(confirm=True)
        self.assertEqual([r["id"] for r in t.rounds], ["ETH-2"])
        self.assertEqual(t.paper_balance, 50.0)
        self.assertNotIn("BTC15", t.active)
        self.assertIn("ETH", t.active)  # live untouched
        html = open("webapp.html", encoding="utf-8").read()
        self.assertIn("Reset Demo", html)
        self.assertIn("/api/auto/paper-reset", html)


class PaperBalanceEditTest(unittest.TestCase):
    def test_edit_paper_balance_only(self):
        t = make_trader()
        t.set_paper_balance(123.456)
        self.assertEqual(t.paper_balance, 123.46)
        for bad in (0, -5, "x", None):
            with self.assertRaises(ValueError):
                t.set_paper_balance(bad)
        html = open("webapp.html", encoding="utf-8").read()
        self.assertIn("Edit Demo Balance", html)
        self.assertIn("/api/auto/paper-balance", html)


class DemoBalanceErrorTest(unittest.TestCase):
    """2026-12-25: balance -9000 is not liquidity; Demo fills
    without real balance via market price."""

    def _rnd(self, base=1_700_000_100_000):
        return {"id": f"ETH-{base}", "pair": "ETH",
                "direction": "DOWN", "run_colour": "green",
                "step": 1, "state": "awaiting_entry",
                "candle_start_ms": base, "mode": "paper",
                "pnl": 0.0, "fills": [], "started_ms": base}

    def test_balance_error_not_liquidity(self):
        e = RuntimeError("Binance error -9000: Please ensure "
                         "your account has enough USDT.")
        self.assertTrue(is_balance_error(e))
        self.assertFalse(is_liquidity_error(e))
        liq = RuntimeError("-9000 market lacks enough liquidity")
        self.assertTrue(is_liquidity_error(liq))

    def test_demo_fills_via_price_when_balance_low(self):
        class LowBal:
            last_market_reason = ""
            def quote_for(self, pair, direction, stake, end_ms):
                raise RuntimeError(
                    "Binance error -9000: Please ensure your "
                    "account has enough USDT.")
            def outcome_price_for(self, pair, direction, end_ms):
                return 0.47  # net ~2.11x, inside band
        t = make_trader(live_client_factory=lambda: LowBal())
        fill = t._paper_entry("ETH", self._rnd(), 1.0, 0)
        self.assertIsNotNone(fill)
        self.assertEqual(fill["source"], "market-price")
        self.assertTrue(1.93 <= fill["payout"] <= 2.50)

    def test_demo_small_quote_when_balance_partly_low(self):
        class PartBal:
            last_market_reason = ""
            def quote_for(self, pair, direction, stake, end_ms):
                if stake > 0.10:
                    raise RuntimeError(
                        "-9000: ensure your account has enough USDT")
                return {"payout": 2.05, "quote_id": "q"}
        t = make_trader(live_client_factory=lambda: PartBal())
        fill = t._paper_entry("ETH", self._rnd(), 1.0, 0)
        self.assertEqual(fill["payout"], 2.05)
        self.assertTrue(fill["liquidity_checked"])

    def test_demo_probe_too_small_falls_to_price(self):
        # 2026-12-25 live bug: full quote balance error, $0.10
        # probe "order amount is too small" was raised as
        # liquidity and retried forever, entries never filled.
        e = RuntimeError("Binance error -9000: Your order amount "
                         "is too small. Please increase it to "
                         "meet the market threshold.")
        self.assertTrue(is_amount_too_small_error(e))
        self.assertFalse(is_liquidity_error(e))

        class LowBal:
            last_market_reason = ""
            def quote_for(self, pair, direction, stake, end_ms):
                if stake >= 1.0:
                    raise RuntimeError(
                        "-9000: ensure your account has enough USDT")
                raise e
            def outcome_price_for(self, pair, direction, end_ms):
                return 0.47
        t = make_trader(live_client_factory=lambda: LowBal())
        fill = t._paper_entry("ETH", self._rnd(), 1.0, 0)
        self.assertIsNotNone(fill)
        self.assertEqual(fill["source"], "market-price")

    def test_demo_advance_fills_simulated_when_no_price(self):
        # 2026-12-26: Demo advance fill was 0 because the
        # next-candle quote needs real balance and its market
        # price is in no payload. Advance now fills on a
        # labelled simulated payout; normal entry still waits
        # for a real price.
        class LowBal:
            last_market_reason = ""
            def quote_for(self, *a):
                raise RuntimeError(
                    "-9000: ensure your account has enough USDT")
            def outcome_price_for(self, *a):
                return None
        t = make_trader(live_client_factory=lambda: LowBal())
        # Normal entry: no price -> still retrying, no fill.
        self.assertIsNone(t._paper_entry("ETH", self._rnd(),
                                         1.0, 0))
        # Step-2 advance (floor 1.75x): fills simulated.
        for i in range(50):
            rnd = self._rnd(1_700_000_100_000 + i * 900_000)
            rnd["step"] = 2
            if simulated_advance_payout(rnd["id"], step=2) < 1.75:
                continue
            fill = t._paper_entry("ETH", rnd, 2.0, 0,
                                  advance=True)
            self.assertIsNotNone(fill)
            self.assertEqual(fill["source"], "simulated-advance")
            self.assertTrue(fill["simulated"])
            self.assertFalse(fill["liquidity_checked"])
            break
        else:
            self.fail("no step-2 simulated payout >= 1.75x")
        # Simulated cluster: step 1 (1.92x floor) rarely fills,
        # step 2 (1.75x floor) usually fills, like live.
        ids = [f"ETH-{i}" for i in range(900)]
        s1 = sum(simulated_advance_payout(x, step=1) >= 1.92
                 for x in ids)
        s2 = sum(simulated_advance_payout(x, step=2) >= 1.75
                 for x in ids)
        self.assertLess(s1, len(ids) * 0.2)
        self.assertGreater(s2, len(ids) * 0.8)

    def test_demo_price_outside_band_retries(self):
        class LowBal:
            last_market_reason = ""
            def quote_for(self, *a):
                raise RuntimeError("enough USDT")
            def outcome_price_for(self, *a):
                return 0.60  # ~1.65x below band
        t = make_trader(live_client_factory=lambda: LowBal())
        rnd = self._rnd()
        self.assertIsNone(t._paper_entry("ETH", rnd, 1.0, 0))
        self.assertIn("payout", rnd["unfilled_reason"].lower())


class PnlDemoSwitchDailySkip20261225Test(unittest.TestCase):
    def test_demo_positions_paper_only_staked(self):
        t = make_trader()
        t.rounds = [
            {"mode": "paper", "pair": "ETH", "pnl": 0.91,
             "finished_ms": 1766600000000,
             "fills": [{"stake": 1.0}]},
            {"mode": "live", "pair": "ETH", "pnl": 5.0,
             "finished_ms": 1766600000000,
             "fills": [{"stake": 1.0}]},
            {"mode": "paper", "pair": "BTC15", "pnl": 0.0,
             "finished_ms": 1766600000000, "fills": []},
        ]
        pos = t.demo_positions()
        self.assertEqual(len(pos), 1)
        self.assertEqual(pos[0]["pair_label"], "ETH 15m N=2")
        from pnl import aggregate
        agg = aggregate(pos, "all")
        self.assertEqual(float(agg["total"]), 0.91)
        self.assertEqual(agg["pairs"][0]["name"], "ETH 15m N=2")

    def test_daily_card_skipped_no_live_trade(self):
        import bot as botmod
        from datetime import date
        calls = []
        old_pos, old_tg = botmod.positions, botmod.tg
        botmod.positions = lambda: []
        botmod.tg = lambda m, **kw: calls.append(m)
        try:
            self.assertFalse(botmod.send_daily_report(date(2026, 12, 24)))
        finally:
            botmod.positions, botmod.tg = old_pos, old_tg
        self.assertEqual(calls, [])


class ParallelLiveDemo20261226Test(unittest.TestCase):
    """Live/Demo independent toggles: neither auto-starts other."""

    def _client(self):
        class Client:
            def __init__(self):
                self.places = 0
                self.quotes = 0
            def quote_for(self, pair, direction, stake, end_ms,
                          fresh_retry=False):
                self.quotes += 1
                return {"payout": 2.00, "quote_id": "q"}
            def place_market_order(self, q, stake):
                self.places += 1
                return {"orderId": "o1", "status": "SUCCESS"}
            def verify_order_fill(self, pending):
                return {"state": "filled", "filled_usdt": 1.0,
                        "status": "FILLED", "detail": ""}
        return Client()

    def test_toggles_fully_independent(self):
        t = make_trader()
        self.addCleanup(t.stop)
        t.start_paper()
        self.assertEqual(t.running_modes, {"paper"})
        self.assertEqual(t.mode, "paper")
        t.start_live(confirm=True)
        self.assertEqual(t.running_modes, {"paper", "live"})
        self.assertEqual(t.mode, "both")
        t.stop_mode("paper")
        self.assertEqual(t.running_modes, {"live"})
        t.start_paper()
        t.stop_mode("live")
        self.assertEqual(t.running_modes, {"paper"})
        t.stop()
        self.assertEqual(t.running_modes, set())
        t.start_live(confirm=True)
        self.assertEqual(t.running_modes, {"live"})  # no auto Demo

    def test_same_signal_both_modes_one_live_order(self):
        client = self._client()
        t = make_trader(live_client_factory=lambda: client)
        self.addCleanup(t.stop)
        t.set_pairs({"ETH": True})
        for k in list(t.pairs_on):
            if k != "ETH":
                t.pairs_on[k] = False
        t.paper_balance = 100.0
        t.start_paper()
        t.start_live(confirm=True)
        base = 1_700_000_100_000
        candles = [candle(base - TF, "red"),
                   candle(base, "green")]
        # Sync both contexts, then signal candle.
        t.tick(base, candles_by_pair={"ETH": candles},
               current_by_pair={})
        t.tick(base + TF,
               candles_by_pair={"ETH": candles + [
                   candle(base + TF, "green")]},
               current_by_pair={})
        t.tick(base + 2 * TF, candles_by_pair={"ETH": []},
               current_by_pair={})
        self.assertEqual(client.places, 1)  # live only, never demo
        live_rnd = t._contexts["live"]["active"]["ETH"]
        paper_rnd = t._contexts["paper"]["active"]["ETH"]
        self.assertNotEqual(live_rnd["id"], paper_rnd["id"])
        self.assertEqual(live_rnd["state"], "awaiting_settle")
        self.assertEqual(paper_rnd["state"], "awaiting_settle")
        # Verify live, settle both on red (DOWN wins).
        t.tick(base + 2 * TF + 5_000,
               candles_by_pair={"ETH": []}, current_by_pair={})
        t.tick(base + 3 * TF,
               candles_by_pair={"ETH": [
                   candle(base + 2 * TF, "red")]},
               current_by_pair={})
        modes = sorted(r["mode"] for r in t.rounds)
        self.assertEqual(modes, ["live", "paper"])
        self.assertTrue(all(r["result"] == "WIN"
                            for r in t.rounds))
        self.assertAlmostEqual(t.paper_balance, 101.0)
        self.assertEqual(client.places, 1)

    def test_demo_only_places_no_live_order(self):
        client = self._client()
        t = make_trader(live_client_factory=lambda: client)
        self.addCleanup(t.stop)
        t.set_pairs({"ETH": True})
        for k in list(t.pairs_on):
            if k != "ETH":
                t.pairs_on[k] = False
        t.start_paper()
        base = 1_700_000_100_000
        candles = [candle(base - TF, "red"),
                   candle(base, "green")]
        t.tick(base, candles_by_pair={"ETH": candles},
               current_by_pair={})
        t.tick(base + TF,
               candles_by_pair={"ETH": candles + [
                   candle(base + TF, "green")]},
               current_by_pair={})
        self.assertEqual(client.places, 0)
        self.assertNotIn("ETH", t._contexts["live"]["active"])
        self.assertIn("ETH", t._contexts["paper"]["active"])

    def test_both_active_rounds_persist_restart_stopped(self):
        t = make_trader()
        base = 1_700_000_100_000
        for mode in ("live", "paper"):
            t._contexts[mode]["active"]["ETH"] = {
                "id": f"{mode}-ETH-{base}", "pair": "ETH",
                "direction": "UP", "run_colour": "red", "step": 1,
                "state": "awaiting_settle",
                "candle_start_ms": base, "mode": mode, "pnl": 0.0,
                "fills": [{"step": 1, "stake": 1.0,
                           "payout": 2.0}],
                "started_ms": base}
        t.paper_balance = 100.0
        t._save_state()
        t2 = AutoTrader(state_file=t.state_file,
                        notify=lambda x: None)
        self.assertEqual(t2.mode, "stopped")
        self.assertEqual(t2.paper_balance, 100.0)
        for mode in ("live", "paper"):
            rnd = t2._contexts[mode]["active"]["ETH"]
            self.assertTrue(rnd["restored"])
            self.assertEqual(rnd["mode"], mode)
        st = t2.status()
        self.assertEqual(st["running_modes"], [])
        self.assertEqual(len(st["open_trades"]), 2)

class ViewModePersistTest(unittest.TestCase):
    def test_view_mode_persists_and_rejects_bogus(self):
        t = make_trader()
        t.set_settings({"view_mode": "live"})
        self.assertEqual(t.settings["view_mode"], "live")
        t.set_settings({"view_mode": "bogus"})
        self.assertEqual(t.settings["view_mode"], "live")
        t2 = AutoTrader(state_file=t.state_file,
                        notify=lambda x: None)
        self.assertEqual(t2.settings["view_mode"], "live")
        self.assertEqual(t2.status()["settings"]["view_mode"], "live")

class LiveBalanceEditTest(unittest.TestCase):
    def test_edit_live_balance_display_only_persists(self):
        t = make_trader()
        t.set_live_balance(87.654)
        self.assertEqual(t.live_balance, 87.65)
        self.assertEqual(t.status()["live_balance"], 87.65)
        t2 = AutoTrader(state_file=t.state_file, notify=lambda x: None)
        self.assertEqual(t2.live_balance, 87.65)
        for bad in (0, -5, "x", None):
            with self.assertRaises(ValueError):
                t.set_live_balance(bad)
        html = open("webapp.html", encoding="utf-8").read()
        self.assertIn("Edit Live Balance", html)
        self.assertIn("/api/auto/live-balance", html)
        self.assertIn("coinImg(k) + pairNameHtml(BOT_PAIRS[k])", html)
        self.assertNotIn("'<span>' + k + '</span>'", html)

class ObservationDec28Test(unittest.TestCase):
    def test_insight_heatmap_advance_saved_and_ui(self):
        t=make_trader()
        import time as _t
        now=int(_t.time()*1000)
        t.rounds=[{"pair":"ETH","mode":"paper","pnl":0.6,"finished_ms":now,
                   "advance":True,"fills":[{"step":1,"stake":1,"payout":1.9},
                    {"step":2,"stake":2,"payout":1.8,"advance":True}]}]
        t.entry_decisions=[{"mode":"paper","pair":"ETH","fill_result":"unfilled",
                            "reason":"liquidity -9000"}]
        m=t.status()["observation"]["by_mode"]["paper"]
        self.assertEqual(len(m["hour_heatmap"]),24)
        self.assertEqual(m["advance_saved"]["step2_advance_rounds"],1)
        self.assertEqual(m["advance_saved"]["est_saved_vs_lock"],1.6)
        self.assertEqual(m["insight"]["liquidity"][0]["misses"],1)
        self.assertTrue(m["insight"]["stake_suggestions"])
        self.assertIn("backtest",m["insight"])
        html=open("webapp.html",encoding="utf-8").read()
        for txt in ("obsRanges","1Y","All time","obsHeat","INSIGHT",
                    "Stake suggestion by pair","Run ledger backtest",
                    "Advance saved","drawLine"):
            self.assertIn(txt,html)
        self.assertNotIn("spark(k)",html)

class Dec28EveningNotesTest(unittest.TestCase):
    def test_live_notify_blur_and_miss_pnl(self):
        sent=[]
        t=make_trader(notify=lambda m: sent.append(m) or True)
        self.assertTrue(t.settings["live_notifications"])
        self.assertFalse(t.settings["blur_n"])
        t.set_settings({"live_notifications":False,"blur_n":True})
        self.assertTrue(t._notify_safe("live trade",mode="live"))
        self.assertEqual(sent,[])
        t.set_settings({"live_notifications":True})
        t._notify_safe("live trade",mode="live")
        self.assertEqual(sent,["live trade"])
        t2=AutoTrader(state_file=t.state_file,notify=lambda m:None)
        self.assertTrue(t2.settings["blur_n"])
        # miss pnl: would-win profit + would-lose loss, tracked only
        for i,(direction,colour,payout) in enumerate(
                (("UP","green",2.0),("UP","red",2.0))):
            rnd={"id":f"miss-{i}","pair":"ETH","direction":direction,
                 "run_colour":"red","step":1,"state":"awaiting_entry",
                 "candle_start_ms":1700000000000+i*900000,
                 "mode":"paper","pnl":0.0,"fills":[],
                 "started_ms":1700000000000,"last_payout":payout,
                 "unfilled_reason":"payout band"}
            t.active["ETH"]=rnd
            t._finish_round("ETH",rnd,filled=False,
                            last_colour=colour,miss_colour=colour)
        ms=t.status()["observation"]["by_mode"]["paper"]["miss_score"]
        self.assertEqual(ms["miss_profit_total"],1.0)
        self.assertEqual(ms["miss_loss_total"],-1.0)
        self.assertEqual(ms["miss_pnl_total"],0.0)
        self.assertEqual(ms["miss_scored"],2)
        html=open("webapp.html",encoding="utf-8").read()
        for txt in ("setLiveNotify","setBlurN","pairNameHtml",
                    "n-blur","Miss signal PnL","miss_pnl"):
            self.assertIn(txt,html)

class SeparatePairToggle20261229Test(unittest.TestCase):
    def test_live_demo_pair_on_off_independent_persist(self):
        t=make_trader()
        # migration/current: both start from same defaults
        self.assertEqual(t.pairs_on_by_mode["live"],
                         t.pairs_on_by_mode["paper"])
        t.set_pairs({"ETH":False},"live")
        self.assertFalse(t.pair_on("ETH","live"))
        self.assertTrue(t.pair_on("ETH","paper"))
        t.set_pairs({"BTC15":True},"paper")
        self.assertTrue(t.pair_on("BTC15","paper"))
        self.assertFalse(t.pair_on("BTC15","live"))
        # custom settings/stakes remain shared
        t.set_stakes("ETH",2,4)
        t.set_pair_settings("ETH",{"band_max":3.0})
        st=t.status()
        self.assertFalse(st["pairs_on_by_mode"]["live"]["ETH"])
        self.assertTrue(st["pairs_on_by_mode"]["paper"]["ETH"])
        self.assertEqual(st["pair_stakes"]["ETH"]["step1"],2)
        self.assertEqual(st["pair_settings"]["ETH"]["band_max"],3.0)
        t2=AutoTrader(state_file=t.state_file,notify=lambda m:None)
        self.assertFalse(t2.pair_on("ETH","live"))
        self.assertTrue(t2.pair_on("ETH","paper"))
        self.assertTrue(t2.pair_on("BTC15","paper"))
        self.assertFalse(t2.pair_on("BTC15","live"))
        html=open("webapp.html",encoding="utf-8").read()
        self.assertIn("pairs_on_by_mode",html)
        self.assertIn('mode: modeKey',html)

class AdvanceFilterSuggestion20261230Test(unittest.TestCase):
    def test_suggestions_only_no_setting_change(self):
        t=make_trader()
        before=dict(t.settings)
        # step2 lock + near-floor quote -> lower step2 floor (15m)
        t.rounds=[{"pair":"ETH","mode":"paper","pnl":-1.0,
                   "result":"STEP2_UNFILLED","finished_ms":1700000000000,
                   "fills":[{"step":1,"stake":1,"payout":2.0}]}]
        t.set_pair_settings("ETH",{"advance_step2_min":1.82})
        t.entry_decisions=[{"mode":"paper","pair":"ETH","kind":"advance",
                            "step":2,"next_payout":1.80,
                            "decision":"entry_skipped"}]
        ins=t.status()["observation"]["by_mode"]["paper"]["insight"]
        self.assertEqual([x["tf"] for x in ins["advance_suggestions"]],
                         ["5m","15m","1H"])
        floor={x["tf"]:x["suggestion"]
               for x in ins["advance_floor_suggestions"]}
        self.assertTrue(floor["15m"].startswith(
            "Collecting data — Keep floors"))
        # 3 near-floor quotes + 2 locks -> floor suggestion
        t.rounds+= [{"pair":"ETH","mode":"paper","pnl":-1.0,
                     "result":"STEP2_UNFILLED",
                     "finished_ms":1700000001000,
                     "fills":[{"step":1,"stake":1,"payout":2.0}]}]
        t.entry_decisions+= [
            {"mode":"paper","pair":"ETH","kind":"advance","step":2,
             "next_payout":1.79,"decision":"entry_skipped"},
            {"mode":"paper","pair":"ETH","kind":"advance","step":2,
             "next_payout":1.78,"decision":"entry_skipped"}]
        ins=t.status()["observation"]["by_mode"]["paper"]["insight"]
        floor={x["tf"]:x["suggestion"]
               for x in ins["advance_floor_suggestions"]}
        self.assertEqual(floor["15m"],"Lower step 2 floor to 1.75x")
        self.assertEqual(floor["5m"],"Keep floors")
        filt={x["pair"]:x["suggestion"]
              for x in ins["filter_suggestions"]}
        self.assertEqual(filt,{"ETH":"Keep ON","BTC15":"Keep ON"})
        # suggestion only: nothing auto-changed
        self.assertEqual(t.settings,before)
        self.assertEqual(
            t.pair_settings_for("ETH")["advance_step2_min"],1.82)
        # filter off -> suggest on, still no auto change
        t.set_pair_settings("BTC15",{"weak_filter_enabled":False})
        ins=t.status()["observation"]["by_mode"]["paper"]["insight"]
        filt={x["pair"]:x["suggestion"]
              for x in ins["filter_suggestions"]}
        self.assertEqual(filt["BTC15"],"Consider turning ON")
        self.assertFalse(
            t.pair_settings_for("BTC15")["weak_filter_enabled"])
        html=open("webapp.html",encoding="utf-8").read()
        for txt in ("Advance suggestion","Advance floor suggestion",
                    "Filter suggestion","obsAdvSug","obsFloorSug",
                    "obsFilterSug","sugIcon","pair-switch",
                    "#f0b90b","Dec30 Observation new-gen"):
            self.assertIn(txt,html)

    def test_advance_off_needs_100_rounds(self):
        t=make_trader()
        def adv_rounds(n):
            return [{"pair":"ETH","mode":"paper","pnl":-3.0,
                     "result":"STOP","finished_ms":1700000000000+i,
                     "advance":True,"step2_advance":True,
                     "fills":[{"step":1,"stake":1,"payout":2.0},
                              {"step":2,"stake":2,"payout":1.8,
                               "advance":True}]}
                    for i in range(n)]
        t.rounds=adv_rounds(99)
        ins=t.status()["observation"]["by_mode"]["paper"]["insight"]
        sug={x["tf"]:x["suggestion"]
             for x in ins["advance_suggestions"]}
        self.assertEqual(sug["15m"],
                         "Collecting data — Keep ON (99/100)")
        t.rounds=adv_rounds(100)
        ins=t.status()["observation"]["by_mode"]["paper"]["insight"]
        sug={x["tf"]:x["suggestion"]
             for x in ins["advance_suggestions"]}
        self.assertEqual(sug["15m"],"Consider turning OFF")

    def test_observe_sticky_tabs_collapsible(self):
        html=open("webapp.html",encoding="utf-8").read()
        for txt in ("obsTabs","obs-overview","obs-charts","obs-insight",
                    "obs-quality","obs-pairs","obs-card","obsCollapsed",
                    "position:sticky","anim-ic","ic-pulse","ic-bars",
                    "navBlink","sug-keep","live-pulse","adv-tag"):
            self.assertIn(txt,html)


class CrossModeSettlementTest(unittest.TestCase):
    """2026-12-30: Live step-2 round stuck at 0s while only Demo
    ran; OFF mode with an active round must still settle."""

    BASE = 1_700_000_100_000

    def _live_round(self, t, step=2, restored=False):
        rnd = {"id": f"live-ETH-{self.BASE}", "pair": "ETH",
               "direction": "UP", "run_colour": "red", "step": step,
               "state": "awaiting_settle",
               "candle_start_ms": self.BASE, "mode": "live",
               "pnl": -1.0 if step == 2 else 0.0,
               "fills": [{"step": 1, "stake": 1.0, "payout": 2.0}]
               + ([{"step": 2, "stake": 2.0, "payout": 1.76}]
                  if step == 2 else []),
               "started_ms": self.BASE}
        if restored:
            rnd["restored"] = True
        t._activate_ctx("live")
        t.active["ETH"] = rnd
        t.machines["ETH"].in_round = True
        t.machines["ETH"].cooldown_colour = "red"
        t._activate_ctx("paper")
        return rnd

    def test_live_round_settles_while_only_demo_runs(self):
        t = make_trader()
        self.addCleanup(t.stop)
        self._live_round(t)
        t.running_modes = {"paper"}
        t.tick(self.BASE + TF,
               {"ETH": [candle(self.BASE, "green")]}, {})
        self.assertNotIn("ETH", t._contexts["live"]["active"])
        rec = t.rounds[-1]
        self.assertEqual(rec["mode"], "live")
        self.assertEqual(rec["result"], "WIN")
        self.assertAlmostEqual(rec["pnl"], 0.52)

    def test_restored_live_round_settles_without_start(self):
        t = make_trader()
        self.addCleanup(t.stop)
        self._live_round(t, restored=True)
        t.running_modes = {"paper"}
        t.tick(self.BASE + TF,
               {"ETH": [candle(self.BASE, "green")]}, {})
        self.assertNotIn("ETH", t._contexts["live"]["active"])
        self.assertEqual(t.rounds[-1]["result"], "WIN")

    def test_off_mode_step1_loss_finishes_no_step2(self):
        t = make_trader()
        self.addCleanup(t.stop)
        rnd = self._live_round(t, step=1)
        rnd["direction"] = "DOWN"
        rnd["run_colour"] = "green"
        t.running_modes = {"paper"}
        t.tick(self.BASE + TF,
               {"ETH": [candle(self.BASE, "green")]}, {})
        self.assertNotIn("ETH", t._contexts["live"]["active"])
        self.assertEqual(t.rounds[-1]["result"], "STOPPED")
        self.assertAlmostEqual(t.rounds[-1]["pnl"], -1.0)

    def test_old_active_round_widens_candle_fetch(self):
        from auto_trade import PAIRS
        seen = {}

        class FakeFeed:
            def closed_candles(self, symbol, tf_sec,
                               limit_buckets=12):
                seen["limit"] = limit_buckets
                return [candle(CrossModeSettlementTest.BASE,
                               "green")]

        t = make_trader(feed=FakeFeed())
        self.addCleanup(t.stop)
        self._live_round(t)
        out = t._candles_for("ETH", PAIRS["ETH"],
                             self.BASE + 30 * TF)
        self.assertGreater(seen["limit"], 12)
        self.assertEqual(out[0]["start_ms"], self.BASE)

    def test_restored_step1_waits_then_old_settles_stopped(self):
        t = make_trader()
        self.addCleanup(t.stop)
        rnd = self._live_round(t, step=1, restored=True)
        rnd["direction"] = "DOWN"
        rnd["run_colour"] = "green"
        t.running_modes = {"paper"}
        # Just closed: still waits for Start (step 2 can resume).
        t.tick(self.BASE + TF,
               {"ETH": [candle(self.BASE, "green")]}, {})
        self.assertIn("ETH", t._contexts["live"]["active"])
        # Step-2 candle also closed: bookkeeping closes it.
        t.tick(self.BASE + 2 * TF,
               {"ETH": [candle(self.BASE, "green")]}, {})
        self.assertNotIn("ETH", t._contexts["live"]["active"])
        self.assertEqual(t.rounds[-1]["result"], "STOPPED")


class NoteBatch20261230Test(unittest.TestCase):
    """Dec30 notes: Bot button order, edit collapse, Glass Neon
    icons, date-to-date filter, miss step-2 $1 try + suggestion,
    Settings top-right + professional groups."""

    BASE = 1_700_000_100_000

    def _miss_round(self, t):
        t.running_modes = {"paper"}
        t._activate_ctx("paper")
        rnd = {"id": f"paper-ETH-{self.BASE}", "pair": "ETH",
               "direction": "UP", "run_colour": "red", "step": 1,
               "state": "awaiting_entry",
               "candle_start_ms": self.BASE, "mode": "paper",
               "pnl": 0.0, "fills": [], "started_ms": self.BASE}
        t.active["ETH"] = rnd
        return rnd

    def test_miss_step2_try_only_would_lose(self):
        t = make_trader()
        self.addCleanup(t.stop)
        self.assertTrue(t.settings["miss_step2_try"])
        rnd = self._miss_round(t)
        t.pair_stakes["ETH"] = {1: 2.0, 2: 4.0}
        # Missed step-1 candle stayed red: UP would have lost.
        t._on_candle("ETH", candle(self.BASE, "red"),
                     self.BASE + TF)
        self.assertEqual(rnd["step"], 2)
        self.assertTrue(rnd["miss_step2"])
        self.assertEqual(rnd["candle_start_ms"], self.BASE + TF)
        self.assertEqual(t._entry_stake("ETH", rnd), 1.0)
        self.assertEqual(t.rounds, [])
        # Would-win miss: round ends, no step 2.
        t2 = make_trader()
        self.addCleanup(t2.stop)
        self._miss_round(t2)
        t2._on_candle("ETH", candle(self.BASE, "green"),
                      self.BASE + TF)
        self.assertNotIn("ETH", t2.active)
        self.assertEqual(t2.rounds[-1]["result"], "UNFILLED")
        # Toggle OFF: would-lose miss also ends the round.
        t3 = make_trader()
        self.addCleanup(t3.stop)
        t3.set_settings({"miss_step2_try": False})
        self._miss_round(t3)
        t3._on_candle("ETH", candle(self.BASE, "red"),
                      self.BASE + TF)
        self.assertNotIn("ETH", t3.active)
        self.assertEqual(t3.rounds[-1]["result"], "UNFILLED")

    def test_miss_step2_suggestion_threshold(self):
        t = make_trader()
        self.addCleanup(t.stop)
        def rows(n, pnl):
            return [{"pair": "ETH", "mode": "paper", "pnl": pnl,
                     "result": "STOP", "miss_step2": True,
                     "finished_ms": 1700000000000 + i,
                     "fills": [{"step": 2, "stake": 1,
                                "payout": 2.0}]}
                    for i in range(n)]
        t.rounds = rows(19, -1.0)
        ins = t.status()["observation"]["by_mode"]["paper"]["insight"]
        self.assertEqual(
            ins["miss_step2_suggestion"]["suggestion"],
            "Collecting data — Keep ON (19/20)")
        t.rounds = rows(20, -1.0)
        ins = t.status()["observation"]["by_mode"]["paper"]["insight"]
        self.assertEqual(
            ins["miss_step2_suggestion"]["suggestion"],
            "Consider turning OFF")
        # Suggestion only: setting untouched.
        self.assertTrue(t.settings["miss_step2_try"])

    def test_custom_date_range_aggregate(self):
        from decimal import Decimal
        from pnl import aggregate, custom_range_bounds
        self.assertIsNone(custom_range_bounds("custom:bad:2026-01-01"))
        def pos(day_ms, pnl):
            return {"title": "Ethereum Up or Down",
                    "market_title": "", "pair_label": "ETH 15m",
                    "settled_ms": day_ms, "pnl": Decimal(pnl),
                    "cost": Decimal(1), "claim": Decimal(0)}
        # 2026-12-10 and 2026-12-20 Dhaka midday, plus outside.
        inside1 = 1796882400000   # 2026-12-10 12:00 Dhaka
        inside2 = 1797746400000   # 2026-12-20 12:00 Dhaka
        outside = 1798610400000   # 2026-12-30 12:00 Dhaka
        out = aggregate([pos(inside1, "2"), pos(inside2, "-1"),
                         pos(outside, "5")],
                        "custom:2026-12-10:2026-12-20",
                        now_ms=outside)
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["total"], Decimal(1))
        self.assertIn("Dec 10", out["label"])
        self.assertIn("Dec 20", out["label"])

    def test_note_batch_ui(self):
        html = open("webapp.html", encoding="utf-8").read()
        # Bot order Live, Demo, Both Off
        i_live = html.index('id="btnLive"')
        i_demo = html.index('id="btnPaper"')
        i_off = html.index('id="btnStop"')
        self.assertLess(i_live, i_demo)
        self.assertLess(i_demo, i_off)
        self.assertIn("Both Off", html)
        # Edit options hidden until tap
        for txt in ("editBtn", "editWrap", "edit-body",
                    "aria-expanded"):
            self.assertIn(txt, html)
        # Glass Neon icons, old emoji gone
        for txt in ("gnIcon", "gn-check", "gn-cross", "gn-edit",
                    "gnDraw"):
            self.assertIn(txt, html)
        for emoji in ("✅", "❌", "✏️", "🛑"):
            self.assertNotIn(emoji, html)
        # Date filter last in Home + PnL ranges, panels + apply
        self.assertEqual(html.count('data-range="custom"'), 2)
        for txt in ("homeDP", "pnlDP",
                    "homeDA", "pnlDA", "cal-ic",
                    "custom:"):
            self.assertIn(txt, html)
        # Settings top-right, not in bottom nav; grouped layout
        self.assertIn('id="settingsBtn"', html)
        nav = html.split('id="bottomNav"')[1].split("</nav>")[0]
        self.assertNotIn('data-view="settings"', nav)
        self.assertGreaterEqual(html.count('class="set-group"'), 4)
        for txt in ("Appearance", "Notifications", "Data",
                    "set-sub"):
            self.assertIn(txt, html)
        # Miss step-2 toggle + suggestion UI
        for txt in ("missStep2", "miss_step2_try", "obsMissSug",
                    "Miss step 2",
                    "Step 1 miss → Step 2 $1 try"):
            self.assertIn(txt, html)

    def test_note_batch_dec31_ui(self):
        html = open("webapp.html", encoding="utf-8").read()
        nav = html.split('id="bottomNav"')[1].split("</nav>")[0]
        order = [nav.index('data-view="%s"' % v) for v in
                 ("home", "pnl", "bot", "history", "observation")]
        self.assertEqual(order, sorted(order))  # Bot in middle
        # Calendar panel toggles closed, other range closes it
        self.assertIn("const was=$(p+\"DP\")", html)
        self.assertIn('$("homeDP").classList.remove("open")', html)
        self.assertIn('$("pnlDP").classList.remove("open")', html)
        # Settings: animated gear at top, logo sized/centred
        # to match its box (Jan 1 fix)
        self.assertIn("#settingsBtn{display:grid;place-items:center}",
                      html)
        self.assertIn("#settingsBtn svg{width:20px", html)
        self.assertIn("animation:navGear 7s linear infinite", html)
        self.assertIn(
            "@keyframes navGear{from{transform:rotate(0)}", html)
        # History ranges include Yday (backend already supports
        # range=yesterday), between 1D and 7D
        hist = html.split('id="histRanges"')[1].split("</nav>")[0]
        self.assertIn('data-range="yesterday">Yday', hist)
        self.assertLess(hist.index('data-range="1d"'),
                        hist.index('data-range="yesterday"'))
        self.assertLess(hist.index('data-range="yesterday"'),
                        hist.index('data-range="7d"'))
        # Pair toggle ON is yellow/gold, not green (Jan 1)
        self.assertIn(".pair-card .switch.on{background:"
                      "linear-gradient(180deg,#ffd84d,#f0b90b", html)
        self.assertNotIn("#3ddc74", html)
        self.assertNotIn('data-view="settings"', nav)
        # OFF-mode error never toasts in the app
        self.assertIn("_offErr", html)
        # Stable stake editing (Jan 1): 3s refresh pauses while a
        # field is focused / Advance sheet open, unsaved stake
        # values survive a rebuild, scroll position is kept.
        self.assertIn("function editingNow()", html)
        self.assertIn("if (!editingNow() && (view ===", html)
        self.assertIn("data-orig=", html)
        self.assertIn("_dirty[k]", html)
        self.assertIn("window.scrollTo(0, _sy)", html)

    def test_off_mode_entry_error_no_toast(self):
        t = make_trader()
        self.addCleanup(t.stop)
        exc = RuntimeError(
            "Binance error -9000: Please ensure your account "
            "has enough USDT.")
        t._entry_error("entry BTC15: %s" % exc, exc, "live")
        self.assertEqual(t.last_error, "")  # Live OFF: no toast
        errs = [e["error"] for e in t.health()["last_errors"]]
        self.assertTrue(any("BTC15" in e for e in errs))
        # Stale Live error clears when Live is stopped.
        t.last_error = "Live entry BTC15: enough USDT"
        t.stop_mode("live")
        self.assertEqual(t.last_error, "")


class TradeVaultSyncTest(unittest.TestCase):
    def test_sync_prediction_total_at_0010_with_message(self):
        import bot as botmod
        from datetime import datetime as _dt
        from decimal import Decimal
        from pnl import DHAKA as _DH
        calls, msgs = [], []

        class Resp:
            ok = True
            status_code = 200

            def json(self):
                return {"ok": True, "status": "updated",
                        "notify": "sent"}

        def fake_post(url, json=None, headers=None, timeout=None):
            calls.append((url, json, headers))
            return Resp()

        # Prediction settled rows (manual + bot): Dec 31 total
        # -7.93 over 2 rows; Jan 1 incomplete row must not sync.
        def row(day, pnl):
            ts = int(_dt(day.year, day.month, day.day, 12,
                         tzinfo=_DH).timestamp() * 1000)
            return {"settled_ms": ts, "pnl": Decimal(str(pnl)),
                    "cost": Decimal("1"), "claim": Decimal("0"),
                    "title": "BTC 15m", "market_title": "",
                    "pair_label": "BTC 15m"}
        from datetime import date as _date
        data = [row(_date(2026, 12, 31), -8.93),
                row(_date(2026, 12, 31), 1.00),
                row(_date(2027, 1, 1), 0.77)]
        orig = (botmod.requests.post, botmod.positions,
                botmod._notify, botmod.SYNC_KEY, botmod.DEMO,
                botmod.AUTO.trade_vault_sync_notified)
        try:
            botmod.requests.post = fake_post
            botmod.positions = lambda: data
            botmod._notify = lambda text: msgs.append(text) or True
            botmod.SYNC_KEY = "test-key"
            botmod.DEMO = False
            botmod.AUTO.trade_vault_sync_notified = ""
            # Before 00:10 Dhaka: nothing writes, no message.
            out = botmod.sync_trade_vault_once(
                _dt(2027, 1, 1, 0, 5, tzinfo=_DH))
            self.assertEqual(out, [])
            self.assertEqual(calls, [])
            # At/after 00:10: yesterday Prediction total -7.93
            # (manual included), today never; one message.
            out = botmod.sync_trade_vault_once(
                _dt(2027, 1, 1, 0, 10, tzinfo=_DH))
            self.assertEqual(out, [("2026-12-31", "updated")])
            self.assertEqual(len(calls), 1)
            self.assertTrue(calls[0][0].endswith(
                "/api/sync/binance-live"))
            self.assertEqual(calls[0][1]["pnl"], -7.93)
            self.assertEqual(calls[0][1]["rounds"], 2)
            self.assertEqual(calls[0][2]["X-Sync-Key"], "test-key")
            # Message is Trade Vault bot's job: this bot sends
            # none, it only asks via notify=true once.
            self.assertEqual(msgs, [])
            self.assertTrue(calls[0][1]["notify"])
            botmod.sync_trade_vault_once(
                _dt(2027, 1, 1, 0, 15, tzinfo=_DH))
            self.assertEqual(msgs, [])
            self.assertFalse(calls[1][1]["notify"])
        finally:
            (botmod.requests.post, botmod.positions,
             botmod._notify, botmod.SYNC_KEY, botmod.DEMO,
             botmod.AUTO.trade_vault_sync_notified) = orig


class PairDetailDrawdownTest(unittest.TestCase):
    """Sifat 2027-01-01 01:27: Drawdown in the Profit-by-pair
    detail sheet, following the selected timeframe."""

    def _pos(self, settled, pnl, label="BTC 5m N=4"):
        from decimal import Decimal
        return {"title": label, "market_title": "",
                "pair_label": label, "settled_ms": settled,
                "pnl": Decimal(pnl), "cost": Decimal(1),
                "claim": Decimal(1)}

    def _ms(self, y, mo, d, h, mi=0):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return int(datetime(y, mo, d, h, mi,
                            tzinfo=ZoneInfo("Asia/Dhaka"))
                   .timestamp() * 1000)

    def _dd(self, summary, name="BTC 5m N=4"):
        rows = {p["name"]: p for p in summary["pairs"]}
        return rows[name]["drawdown"]

    def test_peak_to_trough_known_sequence_chronological(self):
        from decimal import Decimal
        from pnl import aggregate
        base = self._ms(2026, 12, 31, 10)
        # Chronological cum: 3, 2, -0.5, 3.5, 2.5 -> peak 3,
        # trough -0.5, max Drawdown 3.5. Input shuffled on
        # purpose: settled_ms order must win, not list order.
        seq = [(0, "3"), (1, "-1"), (2, "-2.5"), (3, "4"),
               (4, "-1")]
        positions = [self._pos(base + i * 3600_000, pnl)
                     for i, pnl in (seq[2], seq[4], seq[0],
                                    seq[3], seq[1])]
        # Another pair's losses never enter this pair's curve.
        positions.append(self._pos(base, "-9", "ETH 5m N=7"))
        out = aggregate(positions, "yesterday",
                        now_ms=self._ms(2027, 1, 1, 1, 27))
        self.assertEqual(self._dd(out), Decimal("3.5"))
        self.assertEqual(self._dd(out, "ETH 5m N=7"),
                         Decimal("9"))

    def test_drawdown_follows_selected_timeframe(self):
        from decimal import Decimal
        from pnl import aggregate
        positions = [
            self._pos(self._ms(2026, 12, 31, 10), "5"),
            self._pos(self._ms(2026, 12, 31, 11), "-4"),
            self._pos(self._ms(2027, 1, 1, 0, 30), "-1"),
            self._pos(self._ms(2027, 1, 1, 1), "2"),
        ]
        now = self._ms(2027, 1, 1, 1, 27)
        # Yesterday cum 5 -> 1: DD 4. Today cum -1 -> 1: DD 1.
        # Last 7 days cum 5 -> 1 -> 0 -> 2: DD 5.
        self.assertEqual(
            self._dd(aggregate(positions, "yesterday",
                               now_ms=now)), Decimal("4"))
        self.assertEqual(
            self._dd(aggregate(positions, "1d", now_ms=now)),
            Decimal("1"))
        self.assertEqual(
            self._dd(aggregate(positions, "7d", now_ms=now)),
            Decimal("5"))

    def test_all_win_empty_and_single_trade(self):
        from decimal import Decimal
        from pnl import aggregate, pair_drawdown
        now = self._ms(2027, 1, 1, 1, 27)
        wins = [self._pos(self._ms(2027, 1, 1, 0, 10), "1"),
                self._pos(self._ms(2027, 1, 1, 0, 20), "2")]
        self.assertEqual(
            self._dd(aggregate(wins, "1d", now_ms=now)),
            Decimal("0"))
        self.assertEqual(pair_drawdown([]), Decimal("0"))
        self.assertEqual(
            aggregate([], "1d", now_ms=now)["pairs"], [])
        single_win = [self._pos(self._ms(2027, 1, 1, 0, 10),
                                "1.5")]
        self.assertEqual(
            self._dd(aggregate(single_win, "1d", now_ms=now)),
            Decimal("0"))
        # Cumulative starts at 0 (same convention as
        # compute_risk / Observation Drawdown by pair), so a
        # single losing trade is a Drawdown of its loss.
        single_loss = [self._pos(self._ms(2027, 1, 1, 0, 10),
                                 "-2")]
        self.assertEqual(
            self._dd(aggregate(single_loss, "1d", now_ms=now)),
            Decimal("2"))

    def test_sheet_json_and_ui_carry_drawdown(self):
        from pnl import aggregate
        from webapp import _summary_json
        now = self._ms(2027, 1, 1, 1, 27)
        positions = [self._pos(self._ms(2026, 12, 31, 10), "5"),
                     self._pos(self._ms(2026, 12, 31, 11), "-4")]
        summary = aggregate(positions, "yesterday", now_ms=now)
        out = _summary_json(summary, [], summary["pairs"])
        self.assertEqual(out["breakdown"][0]["drawdown"], 4.0)
        self.assertEqual(out["pairs"][0]["drawdown"], 4.0)
        with open("webapp.html", encoding="utf-8") as f:
            html = f.read()
        self.assertIn('statCard("DRAWDOWN"', html)
        self.assertIn("p.drawdown", html)


class StableScrollRefreshTest(unittest.TestCase):
    def test_refresh_does_not_rebuild_or_shift_page(self):
        with open("webapp.html", encoding="utf-8") as f:
            html = f.read()
        # No guessed-height content-visibility, no scroll anchoring.
        self.assertNotIn("content-visibility:auto", html)
        self.assertIn("overflow-anchor:none", html)
        # Unchanged sections are not rewritten on the 3s refresh.
        self.assertIn("function setHtml(el, html)", html)
        self.assertIn("el._stableHtml === html", html)
        for sec in ('setHtml($("botGrid")', 'setHtml($("openTrades")',
                    'setHtml($("botPairPnl")', 'setHtml($("botRounds")'):
            self.assertIn(sec, html)
        # Pair cards: skipped when unchanged, atomic swap otherwise
        # (never emptied in place, which collapsed page height).
        self.assertIn("box._pairSig !== _pairSig", html)
        self.assertIn("box.replaceChildren(_frag)", html)
        self.assertNotIn('const _dirty = {};\n  box.innerHTML', html)
        # Observation (hidden) is not rebuilt while on Bot tab.
        self.assertIn('if (view === "observation") renderObservation(st);',
                      html)
