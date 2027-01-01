"""Telegram Mini App backend: serves webapp.html + JSON/PNG API.

Runs in a thread alongside bot polling on the same Railway service
(PORT env). Real data requires valid Telegram initData (HMAC with the
bot token) whose user id equals ALLOWED_TELEGRAM_USER_ID. DEMO_MODE
bypasses auth and serves sample data for local testing.

Standalone local test:  DEMO_MODE=1 PORT=8080 python3 webapp.py
"""
import gzip
try:
    import brotli
except ImportError:  # optional: gzip fallback
    brotli = None
import hashlib
import hmac
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlparse, parse_qs

from pnl import (RANGE_LABELS, aggregate, available_pairs,
                 calendar_month, compute_stats,
                 custom_range_bounds, day_summary,
                 history_rows)
from pnl_card import render_bot_card, render_card

HERE = os.path.dirname(os.path.abspath(__file__))

_page_cache = {"mtime": None, "body": b""}
_compressed_cache = {}


def _minified_page():
    """webapp.html minified for slow mobile net, cached by mtime:
    per-line whitespace stripped (no <pre>/<textarea>, JS has no
    template literals), CSS/JS block comments and whole-line JS
    comments removed, CSS whitespace collapsed (calc() +/-
    spacing untouched). Source file stays readable."""
    path = os.path.join(HERE, "webapp.html")
    mtime = os.path.getmtime(path)
    if _page_cache["mtime"] != mtime:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)

        def _css(m):
            css = re.sub(r"\s+", " ", m.group(1))
            css = re.sub(r"\s*([{}:;,>])\s*", r"\1", css)
            css = re.sub(r"\b0px\b", "0", css)
            return "<style>" + css.replace(";}", "}") + "</style>"

        text = re.sub(r"<style>(.*?)</style>", _css, text,
                      flags=re.S)
        text = re.sub(r" {2,}", " ", text)
        body = "\n".join(
            line.strip() for line in text.splitlines()
            if line.strip()
            and not line.strip().startswith("//"))
        body = body.replace(";}", "}").encode()
        _page_cache.update(mtime=mtime, body=body)
    return _page_cache["body"]


def init_user_id(init_data, token):
    """Telegram user id from HMAC-verified initData, else None."""
    if not init_data or not token:
        return None
    fields = dict(parse_qsl(init_data, keep_blank_values=True))
    received = fields.pop("hash", "")
    if not received:
        return None
    check = chr(10).join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(),
                      hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        user = json.loads(fields.get("user", "{}"))
    except ValueError:
        return None
    return str(user.get("id")) if user.get("id") is not None else None


def password_ok(given, password=None):
    if password is None:
        password = os.environ.get("APP_PASSWORD", "")
    return bool(password) and bool(given) and \
        hmac.compare_digest(str(given), str(password))


def auth_state(init_data, given_password, token, allowed_id):
    """'owner' (no password) / 'password' / 'password_required' /
    'unauthorized'. Other ids need APP_PASSWORD (Railway Variable);
    unset means denied (fail closed)."""
    uid = init_user_id(init_data, token)
    if uid is None or not allowed_id:
        return "unauthorized"
    if uid == str(allowed_id):
        return "owner"
    if password_ok(given_password):
        return "password"
    return "password_required"


def valid_init_data(init_data, token, allowed_id):
    """Verify Telegram WebApp initData HMAC + allowed user id."""
    return auth_state(init_data, "", token, allowed_id) == "owner"


def _series_json(summary, max_points=140):
    """Cumulative PnL series for the Mini App chart (downsampled)."""
    pts = [(int(t), float(v)) for t, v in summary.get("series", [])]
    if len(pts) > max_points:
        step = (len(pts) - 1) / (max_points - 1)
        pts = [pts[round(i * step)] for i in range(max_points)]
    return [{"t": t, "v": round(v, 2)} for t, v in pts]


def _summary_json(summary, pairs_all, breakdown=None):
    roi = (float(summary["total"] / summary["cost"] * 100)
           if summary["cost"] > 0 else 0.0)
    decided = summary["wins"] + summary["losses"]
    rows = breakdown or summary["pairs"]
    best = max(rows, key=lambda p: p["pnl"], default=None)
    return {
        "series": _series_json(summary),
        "buckets": [{"t": int(b["t"]), "end": int(b["end"]),
                     "v": round(float(b["v"]), 2),
                     "change": round(float(b["change"]), 2),
                     "count": b["count"], "kind": b["kind"]}
                    for b in summary.get("buckets", [])],
        "win_rate": round(summary["wins"] / decided * 100, 1) if decided else 0.0,
        "best_pair": ({"name": best["name"], "pnl": float(best["pnl"])}
                      if best else None),
        "period_start_ms": summary.get("period_start_ms"),
        "period_end_ms": summary.get("period_end_ms"),
        "range": summary["range"], "label": summary["label"],
        "pair": summary["pair"],
        "total": float(summary["total"]), "cost": float(summary["cost"]),
        "claim": float(summary["claim"]), "roi": roi,
        "wins": summary["wins"], "losses": summary["losses"],
        "count": summary["count"],
        "pairs": [{"name": p["name"], "pnl": float(p["pnl"]),
                   "cost": float(p["cost"]), "claim": float(p["claim"]),
                   "drawdown": float(p.get("drawdown") or 0),
                   "wins": p["wins"], "losses": p["losses"],
                   "count": p["count"]} for p in summary["pairs"]],
        "available_pairs": pairs_all,
        "breakdown": [{"name": p["name"], "pnl": float(p["pnl"]),
                       "cost": float(p["cost"]), "claim": float(p["claim"]),
                       "drawdown": float(p.get("drawdown") or 0),
                       "wins": p["wins"], "losses": p["losses"],
                       "count": p["count"]}
                      for p in (breakdown or summary["pairs"])],
    }


def _dec(v):
    return None if v is None else round(float(v), 2)


def _stats_json(st):
    def day(d):
        return None if not d else {"date": d["date"], "pnl": _dec(d["pnl"])}
    def pair(p):
        return None if not p else {"name": p["name"], "pnl": _dec(p["pnl"]),
                                   "count": p["count"]}
    risk = st.get("risk") or {}
    def rdec(k):
        v = risk.get(k)
        return None if v is None else round(float(v), 2)
    return {"current_streak": st["current_streak"],
            "best_streak": st["best_streak"],
            "best_day": day(st["best_day"]),
            "worst_day": day(st["worst_day"]),
            "top_pair_all": pair(st["top_pair_all"]),
            "top_pair_range": pair(st["top_pair_range"]),
            "range": st["range"], "trading_days": st["trading_days"],
            "risk": {
                "window": risk.get("window", "last_7_days"),
                "window_start": risk.get("window_start"),
                "window_end": risk.get("window_end"),
                "max_drawdown": rdec("max_drawdown"),
                "max_drawdown_pct": (None if risk.get(
                    "max_drawdown_pct") is None else round(
                    risk["max_drawdown_pct"], 1)),
                "peak_date": risk.get("peak_date"),
                "trough_date": risk.get("trough_date"),
                "current_drawdown": rdec("current_drawdown"),
                "current_drawdown_pct": (None if risk.get(
                    "current_drawdown_pct") is None else round(
                    risk["current_drawdown_pct"], 1)),
                "peak_pnl": rdec("peak_pnl"),
                "cum_pnl": rdec("cum_pnl"),
                "recovered": risk.get("recovered"),
                "recovery_days": risk.get("recovery_days"),
                "longest_losing_streak":
                    risk.get("longest_losing_streak"),
                "current_losing_streak":
                    risk.get("current_losing_streak"),
                "longest_losing_days": risk.get("longest_losing_days"),
                "dd_series": [{"date": s["date"],
                               "cum": _dec(s["cum"]),
                               "dd": _dec(s["dd"])}
                              for s in risk.get("dd_series", [])],
            }}


def _calendar_json(cal):
    return {"year": cal["year"], "month": cal["month"],
            "first_weekday": cal["first_weekday"],
            "total": _dec(cal["total"]), "wins": cal["wins"],
            "losses": cal["losses"], "count": cal["count"],
            "days": [{"date": d["date"], "day": d["day"],
                      "pnl": _dec(d["pnl"]), "wins": d["wins"],
                      "losses": d["losses"], "count": d["count"],
                      "cost": _dec(d["cost"]), "claim": _dec(d["claim"]),
                      "best_pair": (None if not d["best_pair"] else
                                    {"name": d["best_pair"]["name"],
                                     "pnl": _dec(d["best_pair"]["pnl"])})}
                     for d in cal["days"]]}


def _history_json(h):
    return {"rows": [{"t": r["t"], "pair": r["pair"],
                      "outcome": r["outcome"], "cost": _dec(r["cost"]),
                      "claim": _dec(r["claim"]), "pnl": _dec(r["pnl"]),
                      "source": r["source"],
                      "bot_pair": r["bot_pair"], "step": r["step"],
                      "mode": r["mode"]} for r in h["rows"]],
            "total": h["total"], "offset": h["offset"],
            "limit": h["limit"], "has_more": h["has_more"],
            "range": h["range"], "filter": h["filter"],
            "pairs": h["pairs"]}


def _wallet_json(w, bot_active):
    def num(v):
        return None if v is None else round(float(v), 2)
    return {"available": num(w.get("available")),
            "total": num(w.get("total")),
            "currency": w.get("currency") or "USDT",
            "open": [{"title": o["title"], "outcome": o["outcome"],
                      "cost": num(o.get("cost")),
                      "value": num(o.get("value")),
                      "pnl": num(o.get("pnl")),
                      "status": o.get("status") or "OPEN"}
                     for o in w.get("open", [])],
            "bot_active": bot_active,
            "errors": w.get("errors", [])}


def _health_json(auto, health_errors, started_at,
                 sold_merge_diagnostics=None):
    """Public read-only health (GET /healthz, no auth).

    NO secrets, NO balances/PnL amounts, NO user ids, NO stakes.
    Muse's error-watch cron fetches this instead of Telegram Web.
    """
    if auto is not None:
        h = auto.health()
    else:
        h = {"ok": True, "uptime_sec": int(time.time() - started_at),
             "started_at": None, "mode": "stopped", "pairs_on": [],
             "last_tick_at": None, "last_tick_age_sec": None,
             "feed_source": {}, "last_errors": [],
             "last_advance": None, "advance_by_pair": {}}
    errors = list(h.get("last_errors") or [])
    if health_errors is not None:
        try:
            errors += list(health_errors() or [])
        except Exception:
            pass
    by_text = {}
    for e in errors:
        key = e.get("error", "")
        if key and (key not in by_text
                    or e.get("last_at", "") > by_text[key].get(
                        "last_at", "")):
            by_text[key] = e
    h["last_errors"] = sorted(
        by_text.values(), key=lambda e: e.get("last_at", ""),
        reverse=True)[:10]
    # Sanitized sold-merge diagnostics (counts/error/time only,
    # no amounts/ids/secrets) so a silent early-sell fallback is
    # visible to Muse instead of quietly understating totals.
    diag = None
    if sold_merge_diagnostics is not None:
        try:
            diag = sold_merge_diagnostics()
        except Exception:
            diag = None
    if not isinstance(diag, dict):
        diag = {"last_fetch_at_ms": None, "settled_rows": None,
                "settled_deduped_dropped": None, "order_rows": None,
                "order_deduped_dropped": None,
                "sold_rows_merged": None, "last_sold_error": None,
                "sold_by_day": {}, "guard_counts": {},
                "groups_with_ids": None, "groups_without_ids": None,
                "sell_groups": None, "sell_zero_time": None}
    h["sold_merge_diagnostics"] = diag
    return h


def make_handler(get_positions, demo, token, allowed_id, auto=None,
                 get_wallet=None, health_errors=None,
                 sold_merge_diagnostics=None):
    _started_at = time.time()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, body, ctype, headers=None):
            # Gzip text/JSON bodies (webapp page ~80KB -> ~22KB on
            # slow mobile net) when the client accepts it.
            headers = dict(headers or {})
            accept = self.headers.get("Accept-Encoding", "").lower()
            if (len(body) > 1024
                    and ctype.startswith(("text/", "application/json"))):
                enc = ("br" if brotli is not None and "br" in accept
                       else "gzip" if "gzip" in accept else None)
                if enc:
                    # Cache compressed page (brotli q11 once, not per hit)
                    key = (hashlib.sha256(body).hexdigest(), enc)
                    if key not in _compressed_cache:
                        if len(_compressed_cache) > 8:
                            _compressed_cache.clear()
                        _compressed_cache[key] = (
                            brotli.compress(body, quality=11)
                            if enc == "br"
                            else gzip.compress(body, compresslevel=9))
                    body = _compressed_cache[key]
                    headers["Content-Encoding"] = enc
                    headers["Vary"] = "Accept-Encoding"
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _auth_state(self):
            if demo:
                return "owner"
            return auth_state(
                self.headers.get("X-Telegram-Init-Data", ""),
                self.headers.get("X-App-Password", ""),
                token, allowed_id)

        def _authed(self):
            return self._auth_state() in ("owner", "password")

        def _selection(self, qs):
            rng = (qs.get("range") or ["7d"])[0]
            if rng not in RANGE_LABELS \
                    and not custom_range_bounds(rng):
                rng = "7d"
            pair = (qs.get("pair") or [""])[0] or None
            mode = (qs.get("mode") or ["real"])[0]
            data = (auto.demo_positions()
                    if mode == "demo" and auto is not None
                    else get_positions())
            pairs_all = available_pairs(data)
            if pair is not None and pair not in pairs_all:
                pair = None
            summary = aggregate(data, rng, pair=pair)
            breakdown = (summary["pairs"] if pair is None
                         else aggregate(data, rng)["pairs"])
            return summary, pairs_all, breakdown

        def _bot_card_png(self, range_key, mode):
            """Bot Trade result card PNG (bot ledger, one mode only)."""
            if range_key not in RANGE_LABELS:
                range_key = "1d"
            if mode not in ("live", "paper"):
                mode = None  # auto: live if any live round, else paper
            summary = auto.bot_card_summary(range_key, mode=mode)
            return render_bot_card(summary, demo=demo)

        def _send_photo(self, png, filename):
            """Deliver card as bot photo (no caption, clean photo)."""
            if demo or not token or not allowed_id:
                self._send(200, b'{"ok":true,"demo":true}',
                           "application/json")
                return
            import requests
            r = requests.post(
                f"https://api.telegram.org/bot{token}/sendPhoto",
                data={"chat_id": int(allowed_id)},
                files={"photo": (filename, png, "image/png")},
                timeout=30)
            if not r.ok:
                self._send(502, b'{"error":"Telegram send failed"}',
                           "application/json")
                return
            self._send(200, b'{"ok":true}', "application/json")

        def _send_png(self, png):
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(png)

        def do_GET(self):
            url = urlparse(self.path)
            qs = parse_qs(url.query)
            try:
                if url.path == "/win-cash.mp3":
                    import base64 as _b64;body=_b64.b64decode(open(os.path.join(HERE,"win-cash.b64")).read())
                    self.send_response(200);self.send_header("Content-Type","audio/mpeg");self.send_header("Content-Length",str(len(body)));self.send_header("Cache-Control","public, max-age=86400");self.end_headers();self.wfile.write(body);return
                elif url.path == "/healthz":
                    body = json.dumps(_health_json(
                        auto, health_errors, _started_at,
                        sold_merge_diagnostics)).encode()
                    self._send(200, body, "application/json",
                               {"Cache-Control": "no-store"})
                elif url.path in ("/", "/index.html"):
                    page = _minified_page()
                    # ETag revalidation: on slow mobile net a repeat
                    # open is a tiny 304 instead of re-downloading
                    # the whole page (blank loading screen, 2026-12-22).
                    etag = '"' + hashlib.sha256(page).hexdigest()[:32] + '"'
                    if self.headers.get("If-None-Match") == etag:
                        self.send_response(304)
                        self.send_header("ETag", etag)
                        self.send_header("Cache-Control", "no-cache")
                        self.end_headers()
                        return
                    self._send(200, page, "text/html; charset=utf-8",
                               {"ETag": etag,
                                "Cache-Control": "no-cache"})
                elif url.path == "/api/auth":
                    st = self._auth_state()
                    if st in ("owner", "password"):
                        self._send(200, json.dumps(
                            {"ok": True,
                             "owner": st == "owner"}).encode(),
                            "application/json")
                    else:
                        self._send(403, json.dumps(
                            {"error": st}).encode(),
                            "application/json")
                elif url.path == "/api/profit":
                    if not self._authed():
                        self._send(403, b'{"error":"unauthorized"}',
                                   "application/json")
                        return
                    summary, pairs_all, breakdown = self._selection(qs)
                    body = json.dumps(
                        _summary_json(summary, pairs_all, breakdown))
                    body = body[:-1] + f',"demo":{str(demo).lower()}}}'
                    self._send(200, body.encode(), "application/json")
                elif url.path == "/api/card":
                    if not self._authed():
                        self._send(403, b'{"error":"unauthorized"}',
                                   "application/json")
                        return
                    try:
                        # Card always all pairs for the selected range.
                        qs = {"range": qs.get("range") or ["7d"], "pair": [""], "mode": ["real"]}
                        summary, _, _ = self._selection(qs)
                        png = render_card(summary, demo=demo)
                    except Exception as e:
                        # Visible, specific error for the app toast
                        # (previously a bare 500 the UI could not show).
                        print("card error:", type(e).__name__, e)
                        self._send(502, json.dumps(
                            {"error": f"Card failed: {e}"}).encode(),
                            "application/json")
                        return
                    self._send_png(png)
                elif url.path == "/api/auto/card":
                    if not self._authed():
                        self._send(403, b'{"error":"unauthorized"}',
                                   "application/json")
                        return
                    if auto is None:
                        self._send(503, b'{"error":"auto trade unavailable"}',
                                   "application/json")
                        return
                    try:
                        png = self._bot_card_png(
                            (qs.get("range") or ["1d"])[0],
                            (qs.get("mode") or [""])[0])
                    except Exception as e:
                        print("bot card error:", type(e).__name__, e)
                        self._send(502, json.dumps(
                            {"error": f"Bot card failed: {e}"}).encode(),
                            "application/json")
                        return
                    self._send_png(png)
                elif url.path == "/api/stats":
                    if not self._authed():
                        self._send(403, b'{"error":"unauthorized"}',
                                   "application/json")
                        return
                    rng = (qs.get("range") or ["all"])[0]
                    if rng not in RANGE_LABELS \
                            and not custom_range_bounds(rng):
                        rng = "all"
                    st = compute_stats(get_positions(), rng)
                    self._send(200, json.dumps(_stats_json(st)).encode(),
                               "application/json")
                elif url.path == "/api/calendar":
                    if not self._authed():
                        self._send(403, b'{"error":"unauthorized"}',
                                   "application/json")
                        return
                    from datetime import datetime
                    from pnl import DHAKA
                    now = datetime.now(DHAKA)
                    raw = (qs.get("month") or [""])[0]
                    try:
                        y, m = (int(x) for x in raw.split("-"))
                        if not (2000 <= y <= 2100 and 1 <= m <= 12):
                            raise ValueError
                    except (ValueError, AttributeError):
                        y, m = now.year, now.month
                    cal = calendar_month(auto.demo_positions() if (qs.get("mode") or [""])[0] == "demo" and auto is not None else get_positions(), y, m)
                    self._send(200,
                               json.dumps(_calendar_json(cal)).encode(),
                               "application/json")
                elif url.path == "/api/card/date":
                    if not self._authed():
                        self._send(403, b'{"error":"unauthorized"}',
                                   "application/json")
                        return
                    try:
                        from datetime import date as _date
                        day = _date.fromisoformat(
                            (qs.get("date") or [""])[0])
                        png = render_card(
                            day_summary(get_positions(), day), demo=demo)
                    except Exception as e:
                        self._send(502, json.dumps(
                            {"error": f"Card failed: {e}"}).encode(),
                            "application/json")
                        return
                    self._send_png(png)
                elif url.path == "/api/history":
                    if not self._authed():
                        self._send(403, b'{"error":"unauthorized"}',
                                   "application/json")
                        return
                    def _int(name, default):
                        try:
                            return int((qs.get(name) or [default])[0])
                        except (TypeError, ValueError):
                            return default
                    # Include still-open rounds so a settled
                    # step-1 position labels BOT, not MINE, while
                    # step 2 is still running (2026-12-21).
                    rounds = (list(auto.rounds)
                              + list(auto.active.values())
                              if auto is not None else [])
                    h = history_rows(
                        get_positions(), rounds,
                        range_key=(qs.get("range") or ["1d"])[0],
                        filter_key=(qs.get("filter") or ["all"])[0],
                        pair=(qs.get("pair") or [""])[0] or None,
                        offset=_int("offset", 0),
                        limit=_int("limit", 50),
                        mode_key=(qs.get("mode") or ["all"])[0])
                    self._send(200, json.dumps(
                        _history_json(h)).encode(), "application/json")
                elif url.path == "/api/wallet":
                    if not self._authed():
                        self._send(403, b'{"error":"unauthorized"}',
                                   "application/json")
                        return
                    bot_active = (auto.status()["active"]
                                  if auto is not None else [])
                    if get_wallet is None:
                        w = {"available": None, "total": None,
                             "open": [],
                             "errors": ["wallet unavailable"]}
                    else:
                        try:
                            w = get_wallet()
                        except Exception as e:
                            print("wallet error:", type(e).__name__, e)
                            w = {"available": None, "total": None,
                                 "open": [], "errors": [str(e)]}
                    self._send(200, json.dumps(
                        _wallet_json(w, bot_active)).encode(),
                        "application/json")
                elif url.path == "/api/settings":
                    if not self._authed():
                        self._send(403, b'{"error":"unauthorized"}',
                                   "application/json")
                        return
                    if auto is None:
                        self._send(503, b'{"error":"auto trade unavailable"}',
                                   "application/json")
                        return
                    self._send(200, json.dumps(
                        {"settings": auto.settings}).encode(),
                        "application/json")
                elif url.path == "/api/auto/backup":
                    if not self._authed():
                        self._send(403, b'{"error":"unauthorized"}',
                                   "application/json")
                        return
                    if auto is None:
                        self._send(503, b'{"error":"auto trade unavailable"}',
                                   "application/json")
                        return
                    body = json.dumps(auto.backup_export(),
                                      indent=1).encode()
                    self._send(200, body, "application/json", {
                        "Content-Disposition":
                            'attachment; filename="binance-bot-backup.json"',
                        "Cache-Control": "no-store"})
                elif url.path == "/api/auto/status":
                    if not self._authed():
                        self._send(403, b'{"error":"unauthorized"}',
                                   "application/json")
                        return
                    if auto is None:
                        self._send(503, b'{"error":"auto trade unavailable"}',
                                   "application/json")
                        return
                    self._send(200, json.dumps(auto.status()).encode(),
                               "application/json")
                else:
                    self._send(404, b"not found", "text/plain")
            except Exception as e:  # never leak internals/secrets
                print("webapp error:", type(e).__name__, e)
                self._send(500, b'{"error":"server error"}',
                           "application/json")

        def do_POST(self):
            url = urlparse(self.path)
            try:
                if url.path == "/api/card/send":
                    # Telegram webview blob/download is unreliable, so the
                    # card can also be delivered as a bot photo message.
                    if not self._authed():
                        self._send(403, b'{"error":"unauthorized"}',
                                   "application/json")
                        return
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length) or b"{}")
                    # Card always all pairs; pair selection ignored.
                    qs = {"range": [body.get("range") or "7d"],
                          "pair": [""]}
                    try:
                        summary, _, _ = self._selection(qs)
                        png = render_card(summary, demo=demo)
                    except Exception as e:
                        print("card send error:", type(e).__name__, e)
                        self._send(502, json.dumps(
                            {"error": f"Card failed: {e}"}).encode(),
                            "application/json")
                        return
                    self._send_photo(png, "pnl-card.png")
                    return
                if url.path == "/api/auto/card/send":
                    if not self._authed():
                        self._send(403, b'{"error":"unauthorized"}',
                                   "application/json")
                        return
                    if auto is None:
                        self._send(503, b'{"error":"auto trade unavailable"}',
                                   "application/json")
                        return
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length) or b"{}")
                    try:
                        png = self._bot_card_png(body.get("range") or "1d",
                                                 body.get("mode") or "")
                    except Exception as e:
                        print("bot card send error:", type(e).__name__, e)
                        self._send(502, json.dumps(
                            {"error": f"Bot card failed: {e}"}).encode(),
                            "application/json")
                        return
                    self._send_photo(png, "bot-trade-card.png")
                    return
                if url.path == "/api/card/date/send":
                    if not self._authed():
                        self._send(403, b'{"error":"unauthorized"}',
                                   "application/json")
                        return
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length) or b"{}")
                    try:
                        from datetime import date as _date
                        day = _date.fromisoformat(body.get("date") or "")
                        png = render_card(
                            day_summary(get_positions(), day), demo=demo)
                    except Exception as e:
                        self._send(502, json.dumps(
                            {"error": f"Card failed: {e}"}).encode(),
                            "application/json")
                        return
                    self._send_photo(png, "pnl-card-date.png")
                    return
                if url.path == "/api/settings":
                    if not self._authed():
                        self._send(403, b'{"error":"unauthorized"}',
                                   "application/json")
                        return
                    if auto is None:
                        self._send(503, b'{"error":"auto trade unavailable"}',
                                   "application/json")
                        return
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length) or b"{}")
                    status = auto.set_settings(body.get("settings") or {})
                    self._send(200, json.dumps(
                        {"settings": status["settings"]}).encode(),
                        "application/json")
                    return
                if not url.path.startswith("/api/auto/"):
                    self._send(404, b"not found", "text/plain")
                    return
                if not self._authed():
                    self._send(403, b'{"error":"unauthorized"}',
                               "application/json")
                    return
                if auto is None:
                    self._send(503, b'{"error":"auto trade unavailable"}',
                               "application/json")
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if url.path == "/api/auto/start":
                    mode = body.get("mode", "paper")
                    if mode == "live":
                        # One confirm dialog in app sends confirm:true.
                        status = auto.start_live(
                            confirm=body.get("confirm") is True)
                    else:
                        status = auto.start_paper()
                elif url.path == "/api/auto/stop":
                    stop_mode = body.get("mode")
                    if stop_mode in ("live", "paper"):
                        status = auto.stop_mode(stop_mode)
                    else:
                        status = auto.stop()
                elif url.path == "/api/auto/paper-balance":
                    status = auto.set_paper_balance(
                        body.get("amount"))
                elif url.path == "/api/auto/live-balance":
                    status = auto.set_live_balance(
                        body.get("amount"))
                elif url.path == "/api/auto/paper-reset":
                    status = auto.reset_paper(
                        confirm=body.get("confirm") is True)
                elif url.path == "/api/auto/pairs":
                    status = auto.set_pairs(body.get("pairs_on") or {},
                                            body.get("mode"))
                elif url.path == "/api/auto/pair-settings":
                    status = auto.set_pair_settings(
                        body.get("pair"), body.get("settings") or {},
                        reset=body.get("reset") is True)
                elif url.path == "/api/auto/stakes":
                    status = auto.set_stakes(body.get("pair"),
                                             body.get("step1"),
                                             body.get("step2"))
                else:
                    self._send(404, b"not found", "text/plain")
                    return
                self._send(200, json.dumps(status).encode(),
                           "application/json")
            except (RuntimeError, ValueError) as e:
                self._send(400, json.dumps({"error": str(e)}).encode(),
                           "application/json")
            except Exception as e:
                print("webapp auto error:", type(e).__name__, e)
                self._send(500, b'{"error":"server error"}',
                           "application/json")

    return Handler


def start_webapp_thread(get_positions, demo=False, token="", allowed_id="",
                        auto=None, get_wallet=None, health_errors=None,
                        sold_merge_diagnostics=None):
    port = int(os.environ.get("PORT", "8080"))
    if get_wallet is None and demo:
        from mock_data import mock_wallet
        get_wallet = mock_wallet
    if sold_merge_diagnostics is None:
        from binance_client import pnl_diagnostics
        sold_merge_diagnostics = pnl_diagnostics
    server = ThreadingHTTPServer(
        ("0.0.0.0", port), make_handler(
            get_positions, demo, token, allowed_id, auto=auto,
            get_wallet=get_wallet, health_errors=health_errors,
            sold_merge_diagnostics=sold_merge_diagnostics))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Mini App server listening on port {port} (demo={demo})")
    return server


if __name__ == "__main__":
    from mock_data import mock_positions
    demo = os.environ.get("DEMO_MODE", "") == "1"
    if demo:
        get_pos = mock_positions
    else:
        from binance_client import BinancePredictionClient
        get_pos = lambda: BinancePredictionClient().settled_positions()  # noqa
    from auto_trade import AutoTrader
    srv = start_webapp_thread(
        get_pos, demo=demo, auto=AutoTrader(demo=demo),
        token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        allowed_id=os.environ.get("ALLOWED_TELEGRAM_USER_ID", ""))
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        srv.shutdown()
