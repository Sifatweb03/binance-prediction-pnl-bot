"""Telegram bot: Binance Prediction profit by pair (1d/7d/30d/all) + PnL card.

Env vars (set in Railway Variables, never in chat / code):
  TELEGRAM_BOT_TOKEN          from @BotFather
  BINANCE_API_KEY             Binance API key (Prediction Trading ON,
                              Withdrawals OFF)
  BINANCE_API_SECRET          Binance API secret
  ALLOWED_TELEGRAM_USER_ID    owner id, no password needed
  APP_PASSWORD                password other Telegram ids must enter
  SYNC_SECRET                 optional Trade Vault sync key
                              (default: APP_PASSWORD, already on both)
  TRADE_VAULT_URL             optional Trade Vault service URL
  DEMO_MODE=1                 optional: sample data, no Binance keys needed
  WEBAPP_URL                  public Railway URL; enables 📊 Open App
                              Mini App button + HTTP server on PORT

/profit reads settled-position history (Prediction PnL, account-wide).
Auto Trade (Bot PnL, separate ledger) is PAPER by default; live
starts with /autolive + one inline confirmation.
"""
import hmac
import os
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

from binance_client import (BinanceError, BinancePredictionClient,
                            pnl_diagnostics)
from mock_data import mock_positions
from pnl import (DHAKA, RANGE_LABELS, aggregate, available_pairs,
                 day_summary, money, month_summary)
from pnl_card import render_bot_card, render_card
from auto_trade import AutoTrader, ErrorAlerter

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ALLOWED_ID = os.environ.get("ALLOWED_TELEGRAM_USER_ID", "").strip()
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
_unlocked = set()   # other ids that entered the password
_pw_fails = {}      # uid -> (fails, locked_until)
DEMO = os.environ.get("DEMO_MODE", "") == "1"
API = f"https://api.telegram.org/bot{TOKEN}"

WEBAPP_URL = os.environ.get("WEBAPP_URL", "").strip()
TRADE_VAULT_URL = os.environ.get(
    "TRADE_VAULT_URL",
    "https://trade-vault-telegram-production.up.railway.app",
).strip().rstrip("/")
SYNC_KEY = os.environ.get("SYNC_SECRET", "") or APP_PASSWORD
# Process start (Dhaka). Daily report fires only if this process was
# already running before midnight — a restart/deploy after midnight
# must never resend it (dedupe state is ephemeral on Railway).
PROCESS_STARTED_AT = datetime.now(DHAKA)
_cache = {"at": 0, "positions": None}
_state = {}  # chat_id -> {"range": "7d", "pair": None, "pairs": [...]}


def chat_state(chat_id):
    return _state.setdefault(chat_id, {"range": "7d", "pair": None,
                                       "pairs": []})


def positions():
    if DEMO:
        return mock_positions()
    if _cache["positions"] is not None and time.time() - _cache["at"] < 60:
        return _cache["positions"]
    data = BinancePredictionClient().settled_positions()
    _cache.update(at=time.time(), positions=data)
    return data


def tg(method, **kwargs):
    return requests.post(f"{API}/{method}", timeout=35, **kwargs)


def _notify(text):
    """Send one Telegram notification; True only if delivered.

    Checks the sendMessage ok flag (2026-12-22: a result
    message was lost silently) and retries transient failures
    3x with backoff. Callers dedupe by key, so a retry here
    only repeats a send Telegram did not confirm.
    """
    if not ALLOWED_ID:
        return False
    for attempt in range(3):
        try:
            r = tg("sendMessage", json={"chat_id": int(ALLOWED_ID),
                                        "text": text})
            try:
                if r.json().get("ok"):
                    return True
            except Exception:
                if r.ok:
                    return True
            print("notify not ok:", r.status_code)
        except Exception as e:
            print("notify failed:", type(e).__name__, e)
        if attempt < 2:
            time.sleep(1.0 * (attempt + 1))
    return False


# Bot-level errors recorded for /healthz only (Muse checks);
# never sent to Sifat's Telegram.
_ERROR_ALERTER = ErrorAlerter()


def _error_alert(msg):
    _ERROR_ALERTER.alert(msg)


AUTO = AutoTrader(notify=_notify, demo=DEMO,
                  live_client_factory=lambda: BinancePredictionClient())


def keyboard(chat_id):
    st = chat_state(chat_id)
    def rbtn(label, key):
        mark = "• " if key == st["range"] else ""
        return {"text": f"{mark}{label}", "callback_data": f"range:{key}"}
    rows = [[rbtn("1D", "1d"), rbtn("Yesterday", "yesterday"),
             rbtn("7D", "7d"), rbtn("30D", "30d"), rbtn("All", "all")]]
    pair_btns = [{"text": ("• " if st["pair"] is None else "") + "All Pairs",
                  "callback_data": "pair:all"}]
    for i, name in enumerate(st["pairs"]):
        short = name.replace(" Up/Down", "")
        mark = "• " if st["pair"] == name else ""
        pair_btns.append({"text": f"{mark}{short}",
                          "callback_data": f"pair:{i}"})
    for i in range(0, len(pair_btns), 2):
        rows.append(pair_btns[i:i + 2])
    rows.append([{"text": "📸 PnL Card", "callback_data": "card"},
                 {"text": "🔄 Refresh", "callback_data": "refresh"}])
    if WEBAPP_URL:
        rows.append([{"text": "📊 Open App",
                      "web_app": {"url": WEBAPP_URL}}])
    return {"inline_keyboard": rows}


def report_text(summary):
    sel = summary["pair"] or "All Pairs"
    lines = [f"<b>Binance Prediction PnL</b> — {summary['label']} · {sel}",
             f"<b>Total: {money(summary['total'])}</b>  "
             f"({summary['count']} settled · {summary['wins']}W/{summary['losses']}L)",
             f"Cost ${summary['cost']:,.2f} · Claim ${summary['claim']:,.2f}",
             ""]
    if summary["pair"] is None:
        if not summary["pairs"]:
            lines.append("No settled trades in this period.")
        for p in summary["pairs"]:
            lines.append(f"{'🟢' if p['pnl'] >= 0 else '🔴'} <b>{p['name']}</b>  "
                         f"{money(p['pnl'])}  <i>({p['count']} trades)</i>")
        lines += ["", "Tap 📸 PnL Card for the all-pairs card."]
    else:
        lines.append("Tap 📸 PnL Card for the all-pairs card, "
                     "or All Pairs to go back.")
    if DEMO:
        lines += ["", "<i>Demo data — not real money.</i>"]
    return "\n".join(lines)


def send_report(chat_id, message_id=None):
    st = chat_state(chat_id)
    try:
        data = positions()
        st["pairs"] = available_pairs(data)
        if st["pair"] is not None and st["pair"] not in st["pairs"]:
            st["pair"] = None
        summary = aggregate(data, st["range"], pair=st["pair"])
    except BinanceError as e:
        _error_alert(f"pnl api: {e}")
        tg("sendMessage", json={"chat_id": chat_id, "text": f"⚠️ {e}"})
        return
    except Exception as e:
        print("send_report error:", type(e).__name__, e, flush=True)
        _error_alert(f"pnl report: {type(e).__name__}: {e}")
        tg("sendMessage", json={"chat_id": chat_id,
                                "text": f"⚠️ Error: {type(e).__name__}: {e}"})
        return
    payload = {"chat_id": chat_id, "text": report_text(summary),
               "parse_mode": "HTML", "reply_markup": keyboard(chat_id)}
    if message_id:
        payload["message_id"] = message_id
        if tg("editMessageText", json=payload).ok:
            return
    tg("sendMessage", json=payload)


def send_card(chat_id):
    st = chat_state(chat_id)
    try:
        # Card is always all pairs combined for the selected range.
        summary = aggregate(positions(), st["range"], pair=None)
    except BinanceError as e:
        _error_alert(f"pnl card api: {e}")
        tg("sendMessage", json={"chat_id": chat_id, "text": f"⚠️ {e}"})
        return
    png = render_card(summary, demo=DEMO)
    # No caption: Sifat wants the card photo clean, no text under it.
    tg("sendPhoto", data={"chat_id": chat_id},
       files={"photo": ("pnl-card.png", png, "image/png")})


def send_bot_card(chat_id, range_key="1d", mode=None):
    """Bot Trade result card (bot ledger only, paper/live never mixed).

    mode None = live if any live round exists, else paper.
    """
    if range_key not in RANGE_LABELS:
        range_key = "1d"
    if mode not in ("live", "paper"):
        mode = None
    summary = AUTO.bot_card_summary(range_key, mode=mode)
    png = render_bot_card(summary, demo=DEMO)
    tg("sendPhoto", data={"chat_id": chat_id},
       files={"photo": ("bot-trade-card.png", png, "image/png")})


# ---------- Trade Vault daily Prediction PnL sync ----------
_sync_last_run = 0.0


def sync_trade_vault_once(now=None):
    """Push each recent Dhaka day's Prediction PnL total to Trade Vault.

    Source is Prediction PnL (settled history, all pairs, after
    fees) -- the TOTAL PROFIT figure on the Home screen, manual
    trades included (Sifat 2027-01-01: "total profit theke hishab
    hobe", his own trades were missing from the Bot Live ledger
    figure). Never Bot Trade/Demo PnL.

    Trade Vault upserts one p.autofun Trade Ledger row per date
    (deterministic id), so repeat syncs update in place, never
    duplicate; a manual p.autofun row for a date makes it skip.
    Timing (Sifat 2027-01-01): the day's total is written at
    00:10 Dhaka the next night, then a Telegram message confirms
    it. Before 00:10 nothing syncs, so no incomplete row shows
    during the day. The last 7 finished days re-sync (5 min
    cadence) catching late settlements/deploy gaps; only
    yesterday's write is messaged, once (persisted marker).
    Returns [(date, status), ...]. Errors go to healthz only.
    """
    global _sync_last_run
    if DEMO or not SYNC_KEY or not TRADE_VAULT_URL:
        return []
    now_dt = now or datetime.now(DHAKA)
    if (now_dt.hour, now_dt.minute) < (0, 10):
        return []  # write at 00:10 Dhaka, not before
    if now is None and time.time() - _sync_last_run < 290:
        return []  # 5 min cadence; loop wakes every 30s for 00:10
    _sync_last_run = time.time()
    today = now_dt.date()
    yesterday = today - timedelta(days=1)
    try:
        _cache["at"] = 0  # fresh settled history for final totals
        data = positions()
    except Exception as e:
        _error_alert(f"trade vault sync: {type(e).__name__}: {e}")
        return []
    out = []
    for back in range(7, 0, -1):  # finished days only, never today
        day = today - timedelta(days=back)
        summary = day_summary(data, day)
        if not summary["count"]:
            continue
        pnl = float(summary["total"])
        try:
            r = requests.post(
                f"{TRADE_VAULT_URL}/api/sync/binance-live",
                json={"date": day.isoformat(), "pnl": pnl,
                      "rounds": summary["count"],
                      "wins": summary["wins"],
                      "losses": summary["losses"]},
                headers={"X-Sync-Key": SYNC_KEY}, timeout=15)
            status = (r.json().get("status", "?")
                      if r.ok else f"http{r.status_code}")
        except Exception as e:
            status = f"error:{type(e).__name__}"
            _error_alert(f"trade vault sync: {type(e).__name__}: {e}")
        out.append((day.isoformat(), status))
        print(f"trade vault sync {day.isoformat()}: {status}",
              flush=True)
        # Message Sifat once, right after yesterday's total is
        # written (created/updated, or unchanged on a retry after
        # a failed message). Marker persists across restarts.
        if (day == yesterday
                and status in ("created", "updated", "unchanged")
                and AUTO.trade_vault_sync_notified
                < day.isoformat()):
            text = (f"✅ Trade Vault updated — "
                    f"{day.strftime('%B')} {day.day}, {day.year}\n"
                    f"p.autofun: {money(summary['total'])} "
                    f"(Prediction total · "
                    f"{summary['count']} settled)")
            if _notify(text):
                AUTO.mark_trade_vault_sync_notified(day.isoformat())
    return out


def _trade_vault_sync_loop():
    time.sleep(10)  # let state restore finish first
    while True:
        try:
            sync_trade_vault_once()
        except Exception as e:  # never crash the bot
            print("trade vault sync error:", type(e).__name__, e,
                  flush=True)
            _error_alert(
                f"trade vault sync: {type(e).__name__}: {e}")
        time.sleep(30)  # wake often so the 00:10 write is on time


# ---------- daily midnight report (Dhaka) ----------
def daily_report_due(now_dhaka, last_sent, enabled=True, started_at=None):
    """Date to report now, or None. Pure function, unit-tested.

    Window-only: fires only 00:00-00:10 Dhaka, for yesterday (the day
    that just ended), once per date (last_sent = last reported date).
    NO startup catch-up: the process must have been running before
    midnight (started_at < today 00:00). A restart/deploy after
    midnight never resends — dedupe state is ephemeral on Railway, so
    catch-up logic caused duplicate reports on every update. If the
    bot was down at midnight, that day's report is simply skipped.
    """
    if not enabled:
        return None
    if not (now_dhaka.hour == 0 and now_dhaka.minute < 10):
        return None  # outside the 00:00-00:10 window
    yesterday = now_dhaka.date() - timedelta(days=1)
    if last_sent and last_sent >= yesterday.isoformat():
        return None
    if started_at is not None:
        midnight = now_dhaka.replace(hour=0, minute=0, second=0,
                                      microsecond=0)
        if started_at >= midnight:
            return None  # restarted after midnight: no resend
    return yesterday


def daily_summary_text(summary, day):
    decided = summary["wins"] + summary["losses"]
    win_rate = (summary["wins"] / decided * 100) if decided else 0.0
    lines = [f"<b>📅 Daily Report — {day.strftime('%B')} {day.day}, "
             f"{day.year}</b>",
             f"<b>Prediction PnL: {money(summary['total'])}</b> "
             f"(after fees · {summary['count']} settled · "
             f"{summary['wins']}W/{summary['losses']}L · "
             f"{win_rate:.1f}% win rate)"]
    if summary["pairs"]:
        best = summary["pairs"][0]
        lines.append(f"Best pair: <b>{best['name']}</b> {money(best['pnl'])}")
    for mode in ("live", "paper"):
        r = AUTO.bot_day_result(day, mode)
        if r["rounds"]:
            lines.append(
                f"🤖 Bot Trade ({mode}): <b>{money(r['pnl'])}</b> · "
                f"{r['rounds']} rounds · {r['wins']}W/{r['losses']}L")
    lines.append("<i>Bot PnL is separate from Prediction PnL.</i>")
    return "\n".join(lines)


def _tg_ok(resp):
    try:
        if resp is not None and not resp.ok:
            return False
        data = resp.json() if resp is not None else {}
        return data.get("ok", True) is not False
    except Exception:
        return False


def pin_daily_message(message_id):
    """Pin today's daily PnL photo, replacing only the bot's own
    previous daily pin. Pin NEW first, unpin old only after success:
    old order unpinned first, so a failed pin left nothing pinned
    (Sifat 2026-12-25: pin at midnight, gone next day)."""
    if not message_id:
        _error_alert("daily pin: no photo message id")
        return False
    chat_id = int(ALLOWED_ID)
    previous = AUTO.daily_pinned_message_id
    if previous == message_id:
        return True
    try:
        resp = tg("pinChatMessage", json={
            "chat_id": chat_id, "message_id": message_id,
            "disable_notification": True})
    except Exception as e:
        _error_alert(f"daily pin: {type(e).__name__}: {e}")
        return False
    if not _tg_ok(resp):
        _error_alert("daily pin: pinChatMessage failed")
        return False
    AUTO.set_daily_pinned_message_id(message_id)
    if previous:
        try:
            resp = tg("unpinChatMessage", json={
                "chat_id": chat_id, "message_id": previous})
            if not _tg_ok(resp):
                _error_alert("daily pin: unpin previous failed")
        except Exception as e:
            _error_alert(f"daily pin unpin: {type(e).__name__}: {e}")
    return True


def send_daily_report(day):
    """Card photo + summary for one Dhaka date. Raises on API failure
    so the scheduler can retry once. The photo is auto-pinned."""
    _cache["at"] = 0  # fresh settled history for the finished day
    summary = day_summary(positions(), day)
    # Sifat 2026-12-25: no live trade / no PnL change that day ->
    # no daily card in Telegram (and no pin change). Demo never
    # triggers a card.
    if not summary["count"] and not AUTO.bot_day_result(day, "live")["rounds"]:
        print(f"daily report {day}: skipped, no live trade")
        return False
    png = render_card(summary, demo=DEMO)
    resp = tg("sendPhoto", data={"chat_id": int(ALLOWED_ID)},
              files={"photo": ("daily-pnl-card.png", png,
                               "image/png")})
    message_id = None
    try:
        message_id = resp.json()["result"]["message_id"]
    except Exception:
        message_id = None
    pin_daily_message(message_id)
    tg("sendMessage", json={"chat_id": int(ALLOWED_ID),
                            "text": daily_summary_text(summary, day),
                            "parse_mode": "HTML"})


# ---------- monthly report (1st, previous month, Dhaka) ----------
def previous_month(day):
    """(year, month) of the calendar month before `day`'s month."""
    if day.month == 1:
        return day.year - 1, 12
    return day.year, day.month - 1


def monthly_report_due(now_dhaka, last_sent, enabled=True,
                       started_at=None):
    """(year, month) to report now, or None. Pure, unit-tested.

    Same dedupe rules as the daily report: only on the 1st in the
    00:00-00:10 Dhaka window, once per reported month, and only
    if this process was running before midnight (no startup
    catch-up, no duplicates on restart/deploy).
    """
    if not enabled or now_dhaka.day != 1:
        return None
    if not (now_dhaka.hour == 0 and now_dhaka.minute < 10):
        return None
    year, month = previous_month(now_dhaka.date())
    label = f"{year:04d}-{month:02d}"
    if last_sent and last_sent >= label:
        return None
    if started_at is not None:
        midnight = now_dhaka.replace(hour=0, minute=0, second=0,
                                      microsecond=0)
        if started_at >= midnight:
            return None
    return year, month


def monthly_summary_text(summary, year, month):
    import calendar as _cal
    decided = summary["wins"] + summary["losses"]
    win_rate = (summary["wins"] / decided * 100) if decided else 0.0
    lines = [f"<b>📅 Monthly Report — {_cal.month_name[month]} "
             f"{year}</b>",
             f"<b>Prediction PnL: {money(summary['total'])}</b> "
             f"(after fees · {summary['count']} settled · "
             f"{summary['wins']}W/{summary['losses']}L · "
             f"{win_rate:.1f}% win rate)"]
    if summary["pairs"]:
        best = summary["pairs"][0]
        lines.append(f"Best pair: <b>{best['name']}</b> {money(best['pnl'])}")
    from datetime import date as _date
    first = _date(year, month, 1)
    last = _date(year, month, _cal.monthrange(year, month)[1])
    for mode in ("live", "paper"):
        r = AUTO.bot_period_result(first, last, mode)
        if r["rounds"]:
            lines.append(
                f"🤖 Bot Trade ({mode}): <b>{money(r['pnl'])}</b> · "
                f"{r['rounds']} rounds · {r['wins']}W/{r['losses']}L")
    lines.append("<i>Bot PnL is separate from Prediction PnL.</i>")
    return "\n".join(lines)


def send_monthly_report(year, month):
    """Previous month's PnL card + summary. Not pinned (only the
    daily pic is pinned, per Sifat). Raises on API failure so the
    scheduler can retry once."""
    _cache["at"] = 0
    summary = month_summary(positions(), year, month)
    png = render_card(summary, demo=DEMO)
    tg("sendPhoto", data={"chat_id": int(ALLOWED_ID)},
       files={"photo": ("monthly-pnl-card.png", png, "image/png")})
    tg("sendMessage", json={
        "chat_id": int(ALLOWED_ID),
        "text": monthly_summary_text(summary, year, month),
        "parse_mode": "HTML"})


def _send_report_with_retry(send_fn, label):
    try:
        send_fn()
    except Exception as e:
        print(f"{label} failed, retrying once:", e)
        time.sleep(60)
        try:
            send_fn()
        except Exception as e2:
            print(f"{label} retry failed:", e2)
            _error_alert(f"{label}: {type(e2).__name__}: {e2}")


def _daily_report_loop():
    while True:
        try:
            now = datetime.now(DHAKA)
            enabled = AUTO.settings.get("daily_report", True)
            day = daily_report_due(
                now, AUTO.daily_report_last_sent,
                enabled=enabled,
                started_at=PROCESS_STARTED_AT)
            if day is not None and ALLOWED_ID and not DEMO:
                # Mark BEFORE sending: a crash/restart mid-send must
                # not produce a duplicate (startup guard also blocks).
                AUTO.mark_daily_report_sent(day.isoformat())
                _send_report_with_retry(
                    lambda: send_daily_report(day),
                    f"daily report {day.isoformat()}")
            # Monthly pic on the 1st, in addition to that night's
            # daily report; same report switch and dedupe rules.
            ym = monthly_report_due(
                now, AUTO.monthly_report_last_sent,
                enabled=enabled,
                started_at=PROCESS_STARTED_AT)
            if ym is not None and ALLOWED_ID and not DEMO:
                year, month = ym
                AUTO.mark_monthly_report_sent(
                    f"{year:04d}-{month:02d}")
                _send_report_with_retry(
                    lambda: send_monthly_report(year, month),
                    f"monthly report {year:04d}-{month:02d}")
        except Exception as e:  # scheduler must never crash the bot
            print("daily scheduler error:", type(e).__name__, e)
            _error_alert(f"daily scheduler: {type(e).__name__}: {e}")
        time.sleep(30)



def allowed(user_id):
    return bool(ALLOWED_ID) and (str(user_id) == ALLOWED_ID
                                 or str(user_id) in _unlocked)


def password_ok(given):
    return bool(APP_PASSWORD) and bool(given) and \
        hmac.compare_digest(str(given), str(APP_PASSWORD))


def auto_status_text():
    st = AUTO.status()
    pp, lp = st["bot_pnl_paper"], st["bot_pnl_live"]
    pairs = " · ".join(f"{k} {'ON' if v else 'OFF'}"
                        for k, v in st["pairs_on"].items())
    lines = [f"<b>🤖 Bot Trade</b> — {st['status_label']}",
             f"Pairs: {pairs}",
             f"Paper balance: <b>${st['paper_balance']:.2f}</b>",
             f"<b>Bot PnL (paper):</b> today {money(pp['windows']['today'])}"
             f" · 7d {money(pp['windows']['7d'])}"
             f" · 30d {money(pp['windows']['30d'])}"
             f" · all {money(pp['windows']['all'])}"
             f" ({pp['wins']}W/{pp['losses']}L)",
             f"<b>Bot PnL (live):</b> today {money(lp['windows']['today'])}"
             f" · all {money(lp['windows']['all'])}"
             f" ({lp['wins']}W/{lp['losses']}L)",
             "<i>Bot PnL is bot-ledger only, separate from /profit "
             "Prediction PnL.</i>"]
    for r in st["recent_rounds"][:5]:
        lines.append(f"{'🟢' if r['pnl'] > 0 else '🔴' if r['pnl'] < 0 else '⚪'}"
                     f" {r['pair']} {r['direction']} {r['result']}"
                     f" {money(r['pnl'])} ({r['mode']})")
    if st["last_error"]:
        lines.append(f"⚠️ {st['last_error']}")
    lines.append("/autostart paper · /autostop · /autolive live (confirm)"
                 " · /botcard result card")
    return "\n".join(lines)


def auto_keyboard():
    rows = [[{"text": "📸 Bot Card (Today)", "callback_data": "botcard:1d"},
             {"text": "📸 Bot Card (7D)", "callback_data": "botcard:7d"}]]
    if WEBAPP_URL:
        rows.append([{"text": "📊 Open App",
                      "web_app": {"url": WEBAPP_URL}}])
    return {"inline_keyboard": rows}


def handle_message(msg):
    chat_id = msg["chat"]["id"]
    user_id = msg.get("from", {}).get("id")
    text = (msg.get("text") or "").strip().lower()
    if text.startswith("/myid"):
        tg("sendMessage", json={"chat_id": chat_id,
                                "text": f"Your Telegram user id: {user_id}"})
        return
    if not allowed(user_id):
        # Other ids: password gate (owner never sees it). The raw
        # text is used here, so passwords stay case-sensitive.
        raw = (msg.get("text") or "").strip()
        uid = str(user_id)
        fails, until = _pw_fails.get(uid, (0, 0))
        if time.time() < until:
            reply = "Too many tries. Try again later."
        elif password_ok(raw):
            _unlocked.add(uid)
            _pw_fails.pop(uid, None)
            reply = "Unlocked. Send /start to open the app."
        else:
            if raw and not raw.startswith("/"):
                fails += 1
                _pw_fails[uid] = (fails, time.time() + 900
                                  if fails >= 5 else 0)
            reply = ("🔒 This bot is made for personal use only.\n"
                     "Enter password:")
        tg("sendMessage", json={"chat_id": chat_id, "text": reply})
        return
    if text.startswith(("/start", "/app")):
        # Instant welcome + Open App button; never fetch Binance here,
        # so the Mini App entry always appears immediately.
        rows = []
        if WEBAPP_URL:
            rows.append([{"text": "📊 Open App",
                          "web_app": {"url": WEBAPP_URL}}])
        rows.append([{"text": "💰 Prediction PnL",
                      "callback_data": "refresh"}])
        tg("sendMessage", json={
            "chat_id": chat_id, "parse_mode": "HTML",
            "text": "<b>Binance Prediction PnL</b>\n"
                    "Tap 📊 Open App for the Mini App "
                    "(PnL + Bot Trade tabs).\n"
                    "/profit PnL here · /autostatus bot status"
                    " · /botcard bot result card"
                    " · /dailyreport midnight report",
            "reply_markup": {"inline_keyboard": rows}})
    elif text.startswith(("/profit", "/pnl")):
        tg("sendMessage", json={"chat_id": chat_id,
                                "text": "⏳ Loading Binance history..."})
        send_report(chat_id)
    elif text.startswith("/dailyreport"):
        parts = text.split()[1:]
        if parts and parts[0] in ("on", "off"):
            AUTO.set_settings({"daily_report": parts[0] == "on"})
        on = AUTO.settings.get("daily_report", True)
        tg("sendMessage", json={"chat_id": chat_id, "text":
            f"📅 Daily report (midnight Dhaka) is {'ON' if on else 'OFF'}."
            " /dailyreport on|off"})
    elif text.startswith("/papernotify"):
        parts = text.split()[1:]
        if parts and parts[0] in ("on", "off"):
            AUTO.set_settings({"paper_notifications": parts[0] == "on"})
        on = AUTO.settings.get("paper_notifications", False)
        tg("sendMessage", json={"chat_id": chat_id, "text":
            f"📄 Paper trade notifications {'ON' if on else 'OFF'} "
            "(live notifications always on). /papernotify on|off"})
    elif text.startswith("/autostart"):
        AUTO.start_paper()
        tg("sendMessage", json={"chat_id": chat_id, "parse_mode": "HTML",
                                "text": "📄 Paper auto trade started.\n"
                                        + auto_status_text()})
    elif text.startswith("/autostop"):
        parts = text.split()[1:]
        if parts and parts[0] in ("live", "paper", "demo"):
            AUTO.stop_mode("paper" if parts[0] == "demo"
                           else parts[0])
        else:
            AUTO.stop()
        tg("sendMessage", json={"chat_id": chat_id, "parse_mode": "HTML",
                                "text": "⏹ Auto trade stopped.\n"
                                        + auto_status_text()})
    elif text.startswith("/autostatus"):
        tg("sendMessage", json={"chat_id": chat_id, "parse_mode": "HTML",
                                "text": auto_status_text(),
                                "reply_markup": auto_keyboard()})
    elif text.startswith("/botcard"):
        # /botcard [1d|7d|30d|all] [live|paper] — default today,
        # live if any live round exists else paper.
        parts = text.split()[1:]
        range_key = next((p for p in parts if p in RANGE_LABELS), "1d")
        mode = next((p for p in parts if p in ("live", "paper")), None)
        send_bot_card(chat_id, range_key, mode)
    elif text.startswith("/autolive"):
        if AUTO.demo:
            tg("sendMessage", json={"chat_id": chat_id, "text":
                "Live is not available in demo mode. Paper: /autostart"})
        else:
            tg("sendMessage", json={
                "chat_id": chat_id,
                "text": "🔴 Start LIVE auto trade? Real money, $1/$2 cap, "
                        "max $3 loss per round. Confirm:",
                "reply_markup": {"inline_keyboard": [[
                    {"text": "✅ Yes, start LIVE",
                     "callback_data": "autolive:confirm"},
                    {"text": "Cancel", "callback_data": "autolive:cancel"},
                ]]}})
    else:
        tg("sendMessage", json={"chat_id": chat_id, "text":
            "/profit Prediction PnL · /autostatus Bot Trade + Bot PnL"
            " · /botcard bot result card"})


def handle_callback(cb):
    user_id = cb.get("from", {}).get("id")
    tg("answerCallbackQuery", json={"callback_query_id": cb["id"]})
    if not allowed(user_id):
        return
    chat_id = cb["message"]["chat"]["id"]
    message_id = cb["message"]["message_id"]
    st = chat_state(chat_id)
    action, _, key = (cb.get("data") or "").partition(":")
    if action == "autolive":
        chat_id = cb["message"]["chat"]["id"]
        if key == "confirm":
            try:
                AUTO.start_live(confirm=True)
                text = "🔴 LIVE auto trade started. /autostop to stop."
            except RuntimeError as e:
                text = f"🔒 {e}"
        else:
            text = "Live start cancelled."
        tg("sendMessage", json={"chat_id": chat_id, "text": text})
        return
    if action == "card":
        send_card(chat_id)
        return
    if action == "botcard":
        send_bot_card(chat_id, key if key in RANGE_LABELS else "1d")
        return
    if action == "range" and key in RANGE_LABELS:
        st["range"] = key
    elif action == "pair":
        if key == "all":
            st["pair"] = None
        elif key.isdigit() and int(key) < len(st["pairs"]):
            st["pair"] = st["pairs"][int(key)]
    elif action == "refresh":
        _cache["at"] = 0  # re-read Binance
    send_report(chat_id, message_id=message_id)


def main():
    if not TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN not set (Railway Variables).")
    print(f"Bot starting. demo={DEMO} allowed_id_set={bool(ALLOWED_ID)}")
    if WEBAPP_URL:
        from webapp import start_webapp_thread
        def _wallet():
            if DEMO:
                from mock_data import mock_wallet
                return mock_wallet()
            return BinancePredictionClient().wallet_summary()
        start_webapp_thread(positions, demo=DEMO, token=TOKEN,
                            allowed_id=ALLOWED_ID, auto=AUTO,
                            get_wallet=_wallet,
                            health_errors=_ERROR_ALERTER.recent_errors,
                            sold_merge_diagnostics=pnl_diagnostics)
    else:
        print("WEBAPP_URL not set — Mini App button hidden, "
              "buttons-only mode.")
    threading.Thread(target=_daily_report_loop, daemon=True).start()
    threading.Thread(target=_trade_vault_sync_loop,
                     daemon=True).start()
    print("Trade Vault daily Prediction PnL sync started "
          "(00:10 Dhaka final total + message).")
    print("Daily midnight report scheduler started (Asia/Dhaka).")
    offset = None
    while True:
        try:
            r = requests.get(f"{API}/getUpdates",
                             params={"timeout": 30, "offset": offset},
                             timeout=40)
            for update in r.json().get("result", []):
                offset = update["update_id"] + 1
                if "message" in update:
                    handle_message(update["message"])
                elif "callback_query" in update:
                    handle_callback(update["callback_query"])
        except Exception as e:  # keep polling through network blips
            print("poll error:", e)
            _error_alert(f"telegram poll: {type(e).__name__}: {e}")
            time.sleep(5)


if __name__ == "__main__":
    main()
