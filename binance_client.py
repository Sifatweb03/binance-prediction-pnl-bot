"""Binance W3W Prediction (Predict.fun inside Binance) read-only client.

Verified from Binance public docs / official connector references (2026-12-17):
- Base URL: https://api.binance.com
- Signed SAPI: X-MBX-APIKEY header + timestamp + HMAC-SHA256 `signature`
  over the query string (standard Binance signed-request scheme).
- GET /sapi/v1/w3w/wallet/prediction/wallet/list
    List Prediction Wallets (PREDICTION_TRADE). Only optional recvWindow.
- GET /sapi/v1/w3w/wallet/prediction/position/settled-history
    Query Settled Position History (PREDICTION_TRADE).
    Params: walletAddress (required), startDate, endDate, l1Category,
    result, offset, limit, recvWindow.
    Response: { totalCount, positions[] } where each position carries
    marketTopicTitle, marketTitle, outcomeName, totalCost, claimAmount,
    realizedPnl, pnl, isWinner, settledDate (ms), endDate, ...
- Eligibility (Binance announcement): KYC + Prediction Account in the
  Binance app + Prediction SAS authorization + "Prediction Trading"
  permission enabled on the API key.

UNVERIFIED (flagged, handled defensively):
- Exact field names inside wallet/list response `wallets[]`
  (we accept walletAddress / address / wallet_address).
- Settled-history misses positions sold BEFORE settlement (confirmed
  live 2026-12-18: NVDA bought $3, sold $5.07, +$2.07 absent).
  Early-sell PnL is therefore rebuilt from order/history
  (GET .../order/history; orders[] carry side, outcome,
  filledUsdtAmount, filledShareQty, marketTopicId, marketId,
  createTime/terminalTime) and merged without double-counting
  settled rows. filledUsdtAmount is treated as net cash in/out
  (app showed sold-bought = total PnL exactly).
- startDate/endDate format: assumed yyyy-MM-dd (same as transfer/list).
  We therefore fetch without date params and filter locally by
  settledDate, so a wrong date format cannot break totals.
- A "Query PnL" operation exists in official connectors
  (totalRealizedPnl / totalUnrealizedPnl / pnlList) but its exact REST
  path could not be verified from public pages, so it is NOT used.

Settled-history reads are read-only. Live order methods exist at the
bottom of this file but are only reachable through auto_trade.py
after explicit user confirmation in app/bot.
"""
import hashlib
import hmac
import os
import re
import threading
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

import requests

BASE_URL = os.environ.get("BINANCE_BASE_URL", "https://api.binance.com")


class BinanceError(Exception):
    pass


# Sanitized sold-merge diagnostics for /healthz ONLY (Muse checks;
# never Sifat's Telegram). Counts + last error + fetch time only:
# NO PnL/balance/stake amounts, NO wallet/user ids, NO secrets.
# Module-level because a fresh client is built per PnL fetch.
_PNL_DIAG_LOCK = threading.Lock()
_PNL_DIAGNOSTICS = {
    "last_fetch_at_ms": None,
    "settled_rows": None,
    "settled_deduped_dropped": None,
    "order_rows": None,
    "order_deduped_dropped": None,
    "sold_rows_merged": None,
    "last_sold_error": None,
    "sold_by_day": {},
    "guard_counts": {},
    "groups_with_ids": None,
    "groups_without_ids": None,
    "sell_groups": None,
    "sell_zero_time": None,
}


def _sanitize_diag_error(msg):
    s = re.sub(r"0x[0-9a-fA-F]{16,}", "0x...", str(msg))
    s = re.sub(r"(signature|apiKey|api_key|secret|token)=[^\s&]+",
               r"\1=...", s, flags=re.I)
    return s[:200]


def _set_pnl_diagnostics(**kw):
    with _PNL_DIAG_LOCK:
        _PNL_DIAGNOSTICS.update(kw)


def pnl_diagnostics():
    """Copy of the sanitized sold-merge diagnostics (healthz)."""
    with _PNL_DIAG_LOCK:
        return dict(_PNL_DIAGNOSTICS)


def _dec(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")


class BinancePredictionClient:
    def __init__(self, api_key=None, api_secret=None):
        self.api_key = api_key or os.environ.get("BINANCE_API_KEY", "")
        self.api_secret = api_secret or os.environ.get("BINANCE_API_SECRET", "")
        if not self.api_key or not self.api_secret:
            raise BinanceError("BINANCE_API_KEY / BINANCE_API_SECRET not set")
        self._wallet_address = os.environ.get("BINANCE_PREDICTION_WALLET", "")

    def _signed_get(self, path, params=None):
        params = dict(params or {})
        params["timestamp"] = int(time.time() * 1000)
        params["recvWindow"] = 10000
        query = urlencode(params)
        signature = hmac.new(
            self.api_secret.encode(), query.encode(), hashlib.sha256
        ).hexdigest()
        url = f"{BASE_URL}{path}?{query}&signature={signature}"
        resp = requests.get(
            url, headers={"X-MBX-APIKEY": self.api_key}, timeout=6
        )
        try:
            data = resp.json()
        except ValueError:
            raise BinanceError(f"Binance HTTP {resp.status_code}: non-JSON reply")
        if resp.status_code != 200 or (isinstance(data, dict) and data.get("code") not in (None, 0, 200)):
            msg = data.get("msg") if isinstance(data, dict) else str(data)
            code = data.get("code") if isinstance(data, dict) else resp.status_code
            raise BinanceError(f"Binance error {code}: {msg}")
        return data

    def wallet_address(self):
        if self._wallet_address:
            return self._wallet_address
        data = self._signed_get("/sapi/v1/w3w/wallet/prediction/wallet/list")
        wallets = []
        if isinstance(data, dict):
            wallets = data.get("wallets") or data.get("data") or []
        elif isinstance(data, list):
            wallets = data
        for w in wallets:
            if isinstance(w, dict):
                addr = w.get("walletAddress") or w.get("address") or w.get("wallet_address")
                if addr:
                    self._wallet_address = addr
                    return addr
        raise BinanceError(
            "No prediction wallet found. Open Prediction Account + SAS "
            "authorization in the Binance app first."
        )

    def settled_positions(self, max_pages=50):
        """Settled positions + early-sell positions, paged 100 at a time.

        Settled-history alone misses profit from positions sold before
        settlement, so filled SELL orders from order/history are merged
        in (see merge_sold_positions). If order/history fails, settled
        rows alone are returned rather than breaking PnL entirely.
        """
        wallet = self.wallet_address()
        out, offset = [], 0
        for _ in range(max_pages):
            data = self._signed_get(
                "/sapi/v1/w3w/wallet/prediction/position/settled-history",
                {"walletAddress": wallet, "offset": offset, "limit": 100},
            )
            positions = []
            total = None
            if isinstance(data, dict):
                positions = data.get("positions") or []
                total = data.get("totalCount")
            elif isinstance(data, list):
                positions = data
            out.extend(positions)
            offset += len(positions)
            if not positions or (total is not None and offset >= int(total)):
                break
        deduped_raw = dedupe_settled_rows(out)
        settled = [normalize_position(p) for p in deduped_raw]
        diag = {
            "last_fetch_at_ms": int(time.time() * 1000),
            "settled_rows": len(out),
            "settled_deduped_dropped": len(out) - len(deduped_raw),
        }
        try:
            orders = self._order_history_all(wallet, max_pages=max_pages)
        except Exception as e:  # keep settled PnL working
            # Recorded for /healthz (was silent): settled-only PnL
            # understates early-sell profit, Muse must see why.
            self.last_sold_error = _sanitize_diag_error(e)
            _set_pnl_diagnostics(
                order_rows=None, order_deduped_dropped=None,
                sold_rows_merged=0, sold_by_day={}, guard_counts={},
                groups_with_ids=None, groups_without_ids=None,
                sell_groups=None, sell_zero_time=None,
                last_sold_error=self.last_sold_error, **diag)
            return settled
        self.last_sold_error = None
        deduped_orders = dedupe_order_rows(orders)
        stats = {}
        result = merge_sold_positions(settled, deduped_orders,
                                      stats=stats)
        # Sold rows per Dhaka day, last 7 days (counts only).
        today = _dhaka_date(int(time.time() * 1000))
        by_day = {}
        for day, n in (stats.get("sold_by_day") or {}).items():
            try:
                age = (today - day).days
            except Exception:
                continue
            if 0 <= age < 7:
                by_day[day.isoformat()] = n
        _set_pnl_diagnostics(
            order_rows=len(orders),
            order_deduped_dropped=len(orders) - len(deduped_orders),
            sold_rows_merged=sum(1 for r in result if r.get("sold")),
            sold_by_day=by_day,
            guard_counts=stats.get("guard_counts") or {},
            groups_with_ids=stats.get("groups_with_ids"),
            groups_without_ids=stats.get("groups_without_ids"),
            sell_groups=stats.get("sell_groups"),
            sell_zero_time=stats.get("sell_zero_time"),
            last_sold_error=None, **diag)
        return result

    def _order_history_all(self, wallet, max_pages=50):
        out, offset = [], 0
        for _ in range(max_pages):
            data = self._signed_get(
                "/sapi/v1/w3w/wallet/prediction/order/history",
                {"walletAddress": wallet, "offset": offset, "limit": 100},
            )
            orders, total = [], None
            if isinstance(data, dict):
                orders = data.get("orders") or data.get("data") or []
                total = data.get("total")
                if total is None:
                    total = data.get("totalCount")
            elif isinstance(data, list):
                orders = data
            out.extend(orders)
            offset += len(orders)
            if not orders or (total is not None and offset >= int(total)):
                break
        return out


def normalize_position(p):
    """Map a raw settled-position dict to our internal shape."""
    title = (
        p.get("marketTopicTitle") or p.get("marketTitle")
        or p.get("title") or "Unknown market"
    )
    pnl_raw = p.get("realizedPnl")
    if pnl_raw is None:
        pnl_raw = p.get("pnl")
    settled = p.get("settledDate") or p.get("endDate") or p.get("updatedTime") or 0
    return {
        "title": str(title),
        "market_title": str(p.get("marketTitle") or ""),
        "outcome": str(p.get("outcomeName") or p.get("outcome")
                       or p.get("finalOutcome") or ""),
        "pnl": _dec(pnl_raw),
        "cost": _dec(p.get("totalCost")),
        "claim": _dec(p.get("claimAmount")),
        "is_winner": bool(p.get("isWinner")),
        "settled_ms": _time_ms(settled),
        "shares": _amount_dec(p.get("shares")),
        "market_topic_id": str(p.get("marketTopicId") or ""),
        "market_id": str(p.get("marketId") or ""),
        "position_id": str(p.get("positionId") or p.get("id")
                           or p.get("position_id") or ""),
        "sold": False,
    }


def _amount_dec(value):
    """Decimal amount; wei-scale values (>1e9) are scaled down."""
    v = _dec(value)
    if abs(v) > Decimal("1000000000"):
        v = v / Decimal(10 ** 18)
    return v


def _time_ms(value):
    if value in (None, ""):
        return 0
    s = str(value).strip()
    if s.replace(".", "", 1).isdigit():
        n = float(s)
        if n < 10_000_000_000:  # seconds
            n *= 1000
        return int(n)
    try:
        from datetime import datetime
        return int(datetime.fromisoformat(
            s.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0


_BAD_ORDER_STATUS = ("CANCEL", "REJECT", "FAIL", "EXPIRE",
                     "OPEN", "PENDING", "NEW")


def _order_key(title, market_title, outcome, topic_id, market_id):
    if topic_id or market_id:
        return ("id", str(topic_id), str(market_id),
                str(outcome or "").strip().lower())
    return ("title", str(title or "").strip().lower(),
            str(market_title or "").strip().lower(),
            str(outcome or "").strip().lower())


def _canonical_row(value):
    """Hashable canonical form of a raw row (exact identity).

    Type-tagged so 1, "1" and True stay distinct; dict key order
    ignored. Two rows are exact duplicates only if every field
    matches — a distinct trade can never be dropped by this.
    """
    if isinstance(value, dict):
        return ("dict", tuple(sorted(
            (str(k), _canonical_row(v)) for k, v in value.items())))
    if isinstance(value, (list, tuple)):
        return ("list", tuple(_canonical_row(v) for v in value))
    if isinstance(value, Decimal):
        return ("dec", str(value))
    return (type(value).__name__, repr(value))


def _strong_id(row, keys):
    for k in keys:
        v = row.get(k)
        if v not in (None, "", 0, "0"):
            return str(v)
    return ""


def _order_identity_key(o):
    """Composite identity for a pagination-shifted order row.

    Only a real orderId counts — bundleId/clientOrderId/generic
    id can be SHARED by the BUY and its SELL (2026-12-18 evening
    regression: ID-only dedupe dropped the SELL, Dec 17 PnL fell
    +$0.85 -> +$0.30). Side/amounts/market/time are part of the
    key, so distinct rows sharing an id are always kept; only
    the same order reappearing (even if modifyTime moved) drops.
    """
    oid = _strong_id(o, ("orderId", "order_id"))
    if not oid:
        return None
    return ("order", oid,
            str(o.get("side") or o.get("tradeSide") or "").upper(),
            str(o.get("filledUsdtAmount")
                or o.get("filledAmount") or o.get("amount") or ""),
            str(o.get("filledShareQty")
                or o.get("filledShares") or o.get("shareQty") or ""),
            str(o.get("marketTopicId") or ""),
            str(o.get("marketId") or ""),
            str(o.get("outcome") or o.get("outcomeName") or ""),
            str(o.get("terminalTime") or o.get("createTime")
                or o.get("createdTime") or ""))


def _settled_identity_key(r):
    """Composite identity for a pagination-shifted settled row.

    Only a real positionId counts (generic id can collide across
    distinct positions); amounts/time/outcome/market are part of
    the key so distinct rows sharing an id are always kept.
    """
    pid = _strong_id(r, ("positionId", "position_id"))
    if not pid:
        return None
    return ("position", pid,
            str(r.get("totalCost") or ""),
            str(r.get("claimAmount") or ""),
            str(r.get("realizedPnl") if r.get("realizedPnl")
                is not None else r.get("pnl") or ""),
            str(r.get("outcomeName") or r.get("outcome") or ""),
            str(r.get("marketTopicId") or ""),
            str(r.get("marketId") or ""),
            str(r.get("settledDate") or r.get("endDate") or ""))


def _dedupe_rows(rows, identity_key):
    seen_exact, seen_identity, out = set(), set(), []
    for r in rows or []:
        exact = _canonical_row(r)
        ident = identity_key(r) if isinstance(r, dict) else None
        if exact in seen_exact or (ident is not None
                                   and ident in seen_identity):
            continue
        seen_exact.add(exact)
        if ident is not None:
            seen_identity.add(ident)
        out.append(r)
    return out


def dedupe_order_rows(orders):
    """Drop duplicate order/history rows, never a distinct trade.

    Pagination can shift while paging (new orders arriving), so
    the same row can appear on two pages and a SELL would be
    counted twice in PnL (Yesterday +$0.85 -> +$1.34,
    2026-12-18). A row drops only if it is an exact copy of an
    earlier row or the same orderId+side+amounts+market+time.
    BUY and SELL sharing bundleId/id both survive.
    """
    return _dedupe_rows(orders, _order_identity_key)


def dedupe_settled_rows(rows):
    """Drop duplicate settled-history rows, never a distinct one.

    Exact copy only. The positionId composite identity dropped
    6 live rows on 2026-12-18 (positionId can be shared by
    distinct positions in the same market), so it is NOT used:
    a pagination duplicate is an exact copy of the row.
    """
    return _dedupe_rows(rows, lambda r: None)


def _dhaka_date(ms):
    from datetime import datetime, timedelta, timezone
    return datetime.fromtimestamp(
        ms / 1000, timezone(timedelta(hours=6))).date()


def _strict_settled_match(g, p):
    """True only if settled row p is the same candle as group g.

    Old code: ids_ok was vacuously True when group and settled
    row carried disjoint id types (topic-only vs market-only),
    so a sell group matched the FIRST settled row with the same
    outcome — a different candle — and guards then skipped or
    replaced the wrong row. Now: a shared equal id with no
    conflicting id, or an exact candle-title match.
    """
    if (g["outcome"].strip().lower()
            != str(p.get("outcome") or "").strip().lower()):
        return False
    gt, gm = g["market_topic_id"], g["market_id"]
    pt = str(p.get("market_topic_id") or "")
    pm = str(p.get("market_id") or "")
    conflict = (gt and pt and gt != pt) or (gm and pm and gm != pm)
    if conflict:
        return False
    if (gt and pt and gt == pt) or (gm and pm and gm == pm):
        return True
    # No shared id: exact title (candle titles carry the window).
    return (g["title"].strip().lower()
            == str(p.get("title") or "").strip().lower()
            and g["title"].strip().lower() not in ("", "unknown market"))


def merge_sold_positions(settled, orders, stats=None):
    """Add early-sell PnL from order/history to settled positions.

    Orders group by candle (market ids, else exact title; a
    generic title with no window digits also splits by Dhaka
    day so different candles never net together). Sold rows are
    emitted per sell Dhaka date. Double-count guards, evaluated
    on ALL strictly-matched settled rows aggregated:
    - settled already includes the sell -> skip;
    - fully sold, settled claim ~0 -> replace matched rows;
    - partial sell -> trim matched cost to the remainder basis
      and append the sold portion.
    stats (optional dict) gets sanitized counts for /healthz:
    guard_counts, groups_with/without_ids, sell_groups,
    sell_zero_time, sold_by_day. No amounts.
    """
    if stats is None:
        stats = {}
    guards = {"already_includes": 0, "replaced": 0, "partial": 0,
              "appended": 0, "no_buy_cost": 0}
    stats.update(guard_counts=guards, groups_with_ids=0,
                 groups_without_ids=0, sell_groups=0,
                 sell_zero_time=0, sold_by_day={})
    orders = dedupe_order_rows(orders)
    settled = _dedupe_rows(list(settled or []), lambda r: None)
    groups = {}
    for o in orders or []:
        if not isinstance(o, dict):
            continue
        status = str(o.get("status") or o.get("orderStatus") or "").upper()
        if any(b in status for b in _BAD_ORDER_STATUS):
            continue
        side = str(o.get("side") or o.get("tradeSide") or "").upper()
        if side not in ("BUY", "SELL"):
            continue
        usdt = _amount_dec(o.get("filledUsdtAmount")
                           or o.get("filledAmount")
                           or o.get("amount"))
        shares = _amount_dec(o.get("filledShareQty")
                             or o.get("filledShares")
                             or o.get("shareQty"))
        if usdt <= 0:
            continue
        title = (o.get("marketTopicTitle") or o.get("marketTitle")
                 or o.get("title") or "Unknown market")
        market_title = str(o.get("marketTitle") or "")
        outcome = str(o.get("outcome") or o.get("outcomeName") or "")
        topic_id = str(o.get("marketTopicId") or "")
        market_id = str(o.get("marketId") or "")
        order_ms = _time_ms(o.get("terminalTime")
                            or o.get("modifyTime")
                            or o.get("createTime")
                            or o.get("createdTime"))
        if topic_id or market_id:
            key = ("id", topic_id, market_id, outcome.strip().lower())
        elif any(ch.isdigit() for ch in str(title)):
            # Candle-specific title (carries its window).
            key = ("title", str(title).strip().lower(),
                   market_title.strip().lower(),
                   outcome.strip().lower())
        else:
            # Generic title: split by Dhaka day so sells from
            # different days/candles never net together.
            day = _dhaka_date(order_ms).isoformat() if order_ms else ""
            key = ("title-day", str(title).strip().lower(),
                   market_title.strip().lower(),
                   outcome.strip().lower(), day)
        g = groups.setdefault(key, {
            "title": str(title), "market_title": market_title,
            "outcome": outcome, "buy_cost": Decimal(0),
            "buy_shares": Decimal(0), "sell_proceeds": Decimal(0),
            "sell_shares": Decimal(0), "sells": [],
            "first_buy_ms": 0,
            "market_topic_id": topic_id, "market_id": market_id,
        })
        if side == "BUY":
            g["buy_cost"] += usdt
            g["buy_shares"] += shares
            if order_ms and (not g["first_buy_ms"]
                             or order_ms < g["first_buy_ms"]):
                g["first_buy_ms"] = order_ms
        else:
            g["sell_proceeds"] += usdt
            g["sell_shares"] += shares
            if not order_ms:
                stats["sell_zero_time"] += 1
            g["sells"].append((usdt, shares, order_ms))
    result = [dict(p) for p in settled]
    tol = Decimal("0.02")
    for g in groups.values():
        if g["sell_proceeds"] <= 0:
            continue
        stats["sell_groups"] += 1
        if g["market_topic_id"] or g["market_id"]:
            stats["groups_with_ids"] += 1
        else:
            stats["groups_without_ids"] += 1
        if g["buy_cost"] <= 0:
            guards["no_buy_cost"] += 1
            continue
        if g["buy_shares"] > 0 and g["sell_shares"] > 0:
            frac = min(g["sell_shares"] / g["buy_shares"], Decimal(1))
        else:
            frac = Decimal(1)
        basis = g["buy_cost"] * frac
        matched = [i for i, p in enumerate(result)
                   if not p.get("sold") and _strict_settled_match(g, p)]
        agg_cost = sum((result[i]["cost"] for i in matched),
                       Decimal(0))
        agg_claim = sum((result[i]["claim"] for i in matched),
                        Decimal(0))
        agg_pnl = sum((result[i]["pnl"] for i in matched),
                      Decimal(0))
        # Sold rows per sell Dhaka date (basis split by shares,
        # else by proceeds), so each sell lands on its own date.
        fallback_ms = g["first_buy_ms"] or (
            result[matched[0]].get("settled_ms") if matched else 0)
        by_day = {}
        for usdt, shares, ms in g["sells"]:
            eff_ms = ms or fallback_ms
            day = _dhaka_date(eff_ms) if eff_ms else None
            slot = by_day.setdefault(day, [Decimal(0), Decimal(0), 0])
            slot[0] += usdt
            slot[1] += shares
            slot[2] = max(slot[2], eff_ms)
        sold_rows = []
        for day, (proceeds, shares, ms) in by_day.items():
            if g["sell_shares"] > 0 and shares > 0:
                row_basis = basis * shares / g["sell_shares"]
            elif g["sell_proceeds"] > 0:
                row_basis = basis * proceeds / g["sell_proceeds"]
            else:
                row_basis = basis
            row_pnl = proceeds - row_basis
            sold_rows.append({
                "title": g["title"], "market_title": g["market_title"],
                "outcome": g["outcome"], "pnl": row_pnl,
                "cost": row_basis, "claim": proceeds,
                "is_winner": row_pnl > 0, "settled_ms": ms,
                "shares": shares,
                "market_topic_id": g["market_topic_id"],
                "market_id": g["market_id"], "sold": True,
            })
            if day is not None:
                stats["sold_by_day"][day] = \
                    stats["sold_by_day"].get(day, 0) + 1
        if matched:
            total_pnl = g["sell_proceeds"] + agg_claim - g["buy_cost"]
            if (abs(agg_pnl - total_pnl) <= tol
                    and abs(agg_cost - g["buy_cost"]) <= tol):
                guards["already_includes"] += 1
                # Sold rows were not emitted; undo day counts.
                for day in by_day:
                    if day is not None:
                        stats["sold_by_day"][day] -= 1
                continue
            if frac >= Decimal("0.999") and agg_claim <= tol:
                for i in sorted(matched, reverse=True):
                    del result[i]
                result.extend(sold_rows)
                guards["replaced"] += 1
                continue
            if frac < Decimal("0.999"):
                if abs(agg_cost - g["buy_cost"]) <= tol and agg_cost > 0:
                    keep = (g["buy_cost"] - basis) / agg_cost
                    for i in matched:
                        result[i]["cost"] = result[i]["cost"] * keep
                        result[i]["pnl"] = (result[i]["claim"]
                                            - result[i]["cost"])
                result.extend(sold_rows)
                guards["partial"] += 1
                continue
        result.extend(sold_rows)
        guards["appended"] += 1
    stats["sold_by_day"] = {d: n for d, n in
                             stats["sold_by_day"].items() if n > 0}
    return result

# ---------------------------------------------------------------------------
# Live execution (code only; gated by auto_trade confirm).
#
# Verified from Binance official connector docs (2026-12-17):
# - GET  /sapi/v1/w3w/wallet/prediction/market/list
#     List Prediction Markets. Params: l1Category, l2Category, sortBy,
#     orderBy, offset, limit. Response: {marketTopics[], total, hasMore}
# - GET  /sapi/v1/w3w/wallet/prediction/market/search  (keyword search)
# - GET  /sapi/v1/w3w/wallet/prediction/market/detail?marketTopicId=
#     markets[].tradingStatus OPEN is the ONLY value allowing new orders
#     (use tradingStatus, not status). outcomes[] carry tokenId/name.
# - POST /sapi/v1/w3w/wallet/prediction/trade/get-quote (PREDICTION_TRADE)
#     Required: walletAddress, tokenId, side BUY/SELL, orderType
#     MARKET/LIMIT, amountIn (wei, 18 decimals; 1 USDT =
#     1000000000000000000), slippageBps. Optional: chainId (default 56),
#     feeRateBps (default 200), fundingSource MPC/CEX, priceLimit.
#     Response: quoteId (must be used in place order), amountIn,
#     amountOut, averagePrice, feeAmount (wei; for BUY the fee is in
#     shares), minReceive, expireAt. A quote does NOT guarantee fill.
# - POST /sapi/v1/w3w/wallet/prediction/trade/place-order-bundle
#     (PREDICTION_TRADE, requires SAS authorization)
#     Required: quoteId, walletAddress, walletId, accountType SPOT/
#     FUNDING, orderType, timeInForce (MARKET->FOK, LIMIT->GTC),
#     slippageBps. priceLimit required only for LIMIT.
# - GET  /sapi/v1/w3w/wallet/prediction/order/list    (active orders)
# - GET  /sapi/v1/w3w/wallet/prediction/order/history (all statuses)
# - wallet/list wallets[] fields: walletAddress, walletId, registeredTime.
# Sources: binance.github.io/binance-connector-js (TradeApi,
# GetQuoteRequest/Response, PlaceOrderRequest, MarketDataApiInterface,
# ListPredictionWalletsResponseWalletsInner), binance-connector-cpp
# TradeApi/RestApi, github.com/binance/binance-connector-php example_rest.
#
# UNVERIFIED (fail-safe handling below):
# - Exact marketTopics[]/markets[]/outcomes[] field names for title,
#   start/end time and outcome name. Parsed defensively with aliases;
#   a market is used ONLY if exactly one OPEN candidate matches asset +
#   Up/Down + candle end time. Ambiguous/not found -> return None,
#   engine skips. Never guess-trade.
# - accountType/fundingSource correct values for Sifat's account
#   (SPOT + MPC defaults; first live read-only check must confirm).
# - place-order response field for order id (orderId/id accepted).
# ---------------------------------------------------------------------------
import re as _re

_WEI = 10 ** 18


def _signed_request(self, method, path, params=None):
    params = dict(params or {})
    params["timestamp"] = int(time.time() * 1000)
    params["recvWindow"] = 10000
    query = urlencode(params)
    signature = hmac.new(self.api_secret.encode(), query.encode(),
                         hashlib.sha256).hexdigest()
    url = f"{BASE_URL}{path}?{query}&signature={signature}"
    resp = requests.request(method, url,
                            headers={"X-MBX-APIKEY": self.api_key},
                            timeout=6)
    try:
        data = resp.json()
    except ValueError:
        raise BinanceError(f"Binance HTTP {resp.status_code}: non-JSON reply")
    if resp.status_code != 200 or (isinstance(data, dict)
                                   and data.get("code") not in (None, 0, 200)):
        msg = data.get("msg") if isinstance(data, dict) else str(data)
        code = data.get("code") if isinstance(data, dict) else resp.status_code
        raise BinanceError(f"Binance error {code}: {msg}")
    return data


def _wallet_info(self):
    if getattr(self, "_wallet_info_cache", None):
        return self._wallet_info_cache
    data = self._signed_get("/sapi/v1/w3w/wallet/prediction/wallet/list")
    wallets = []
    if isinstance(data, dict):
        wallets = data.get("wallets") or data.get("data") or []
    elif isinstance(data, list):
        wallets = data
    for w in wallets:
        if isinstance(w, dict) and (w.get("walletAddress") or w.get("address")):
            info = {"walletAddress": w.get("walletAddress") or w.get("address"),
                    "walletId": str(w.get("walletId") or w.get("id") or "")}
            self._wallet_info_cache = info
            self._wallet_address = info["walletAddress"]
            return info
    raise BinanceError("No prediction wallet found. Open Prediction "
                       "Account + SAS authorization in the Binance app.")



# --- Market matching (all 12 pairs, Sifat 2026-12-17) ---
# Root cause of NVDA15 UNFILLED: topics were listed with
# l1Category=crypto only, so stock markets (NVIDIA) never appeared.
# Now: keyword search per asset + list across categories, title
# time-window parsing (ET/UTC), detail fetch when outcomes missing.
_SEARCH_KEYWORDS = {
    "BTC": ("Bitcoin Up or Down", "BTC Up or Down",
            "Bitcoin Up or Down 15m", "BTC Up or Down 5m",
            "Bitcoin Up or Down 1h"),
    "ETH": ("Ethereum Up or Down", "ETH Up or Down",
            "Ethereum Up or Down 15m", "ETH Up or Down 5m",
            "Ethereum Up or Down 1h"),
    "NVDA": ("NVIDIA Up or Down", "NVDA Up or Down",
             "NVIDIA Corporation Up or Down",
             "NVDA Up or Down 15m")}
_LIST_CATEGORIES = (None, "crypto", "stocks", "stock", "finance")
# List sorts (Binance docs): sortBy RECOMMENDED/VOLUME/PARTICIPANTS/
# CREATED_TIME/END_DATE, orderBy ASC/DESC, limit max 100, offset
# pagination, response {marketTopics,total,hasMore}. The default
# RECOMMENDED order buried the next-candle topic beyond page 5
# (advance ETH 2026-12-18 10:44: seen 4, window 0; normal entry
# filled at candle start). Newest-first + soonest-ending surface
# current/next candle topics on the first pages.
_LIST_SORTS = (("CREATED_TIME", "DESC"), ("END_DATE", "ASC"))


def _topics_from(data):
    if isinstance(data, dict):
        for key in ("marketTopics", "topics", "data", "results",
                    "markets"):
            v = data.get(key)
            if isinstance(v, list):
                return v
    if isinstance(data, list):
        return data
    return []


def _market_topics(self, asset=None, deep=False):
    """Topics via PARALLEL search+list, cached 20s per asset.

    Old sequential version made 35+ signed calls per refresh
    (5 keywords x pages + 2 sorts x 5 categories x pages, 20s
    timeout each) -> tick 46s live 2026-12-18, advance window
    missed. Now: 1 page per keyword + list pages for the two
    relevant categories only, all fetched concurrently (8
    workers, 6s timeout). deep=True paginates 12 pages/sort/
    category in parallel to find a buried next-candle topic.
    """
    cache = getattr(self, "_topics_cache", None)
    if cache is None:
        cache = self._topics_cache = {}
    now = time.time()
    hit = cache.get(asset)
    if hit and now - hit[0] < 20 and (hit[2] or not deep):
        return hit[1]
    jobs = []
    for kw in _SEARCH_KEYWORDS.get(asset, ()):
        jobs.append(("/sapi/v1/w3w/wallet/prediction/market/search",
                     {"query": kw, "offset": 0, "limit": 50}))
    cats = (None, "stocks") if asset == "NVDA" else (None, "crypto")
    pages = 12 if deep else 2
    for sort_by, order_by in _LIST_SORTS:
        for cat in cats:
            for page in range(pages):
                params = {"offset": page * 100, "limit": 100,
                          "sortBy": sort_by, "orderBy": order_by}
                if cat:
                    params["l1Category"] = cat
                jobs.append(
                    ("/sapi/v1/w3w/wallet/prediction/market/list",
                     params))
    topics, seen, errors = [], set(), []
    from concurrent.futures import ThreadPoolExecutor
    def fetch(job):
        try:
            return _topics_from(self._signed_get(job[0], job[1])), None
        except Exception as e:
            return [], str(e)
    with ThreadPoolExecutor(max_workers=8) as ex:
        for batch, err in ex.map(fetch, jobs):
            if err:
                errors.append(err)
            for t in batch:
                if not isinstance(t, dict):
                    continue
                key = str(t.get("marketTopicId") or t.get("id")
                          or t.get("title")
                          or t.get("marketTopicTitle") or id(t))
                if key not in seen:
                    seen.add(key)
                    topics.append(t)
    if not topics and errors:
        raise BinanceError("market list/search failed: "
                           + "; ".join(errors)[:200])
    cache[asset] = (now, topics, deep)
    return topics

def _iter_markets(topic):
    markets = topic.get("markets") if isinstance(topic, dict) else None
    if isinstance(markets, list) and markets:
        for m in markets:
            if isinstance(m, dict):
                yield topic, m
    elif isinstance(topic, dict):
        yield topic, topic


def _title_of(topic, market):
    parts = []
    for src in (topic, market):
        for key in ("marketTopicTitle", "title", "marketTitle", "name"):
            v = src.get(key)
            if v and str(v) not in parts:
                parts.append(str(v))
    # Longest part usually carries asset + window; join keeps both.
    return " ".join(parts)


def _epoch_ms(v):
    if isinstance(v, str) and ("T" in v or "-" in v[4:]):
        # ISO datetime field, e.g. "2026-12-18T01:15:00+06:00" / Z.
        try:
            from datetime import datetime, timezone
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            return None
    try:
        v = int(float(v))
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    return v if v > 10 ** 12 else v * 1000


def _field_ms(topic, market, keys):
    for src in (market, topic):
        for key in keys:
            ms = _epoch_ms(src.get(key))
            if ms:
                return ms
    return None


_MONTHS = {m: i + 1 for i, m in enumerate(
    ("january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"))}
_MONTHS.update({m[:3]: n for m, n in list(_MONTHS.items())})


def _title_date(t):
    """(month, day, year|None, end_index) from a market title.

    Handles "December 18", "Dec 18, 2026", "18 December 2026",
    "2026-12-18" and US "12/18/2026". None if no date present.
    """
    months = ("january|february|march|april|may|june|july|august|"
              "september|october|november|december|jan|feb|mar|apr|"
              "jun|jul|aug|sep|sept|oct|nov|dec")
    m = _re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", t)
    if m:
        return int(m.group(2)), int(m.group(3)), int(m.group(1)), m.end()
    m = _re.search(rf"({months})\s+(\d{{1,2}})(?!\d)(?:st|nd|rd|th)?"
                   r"(?:\s*,?\s*(\d{4}))?", t)
    if m:
        name = m.group(1)
        return (_MONTHS.get(name, _MONTHS.get(name[:3])),
                int(m.group(2)),
                int(m.group(3)) if m.group(3) else None, m.end())
    m = _re.search(rf"(?<!\d)(\d{{1,2}})(?:st|nd|rd|th)?\s+({months})"
                   r"(?:\s*,?\s*(\d{4}))?", t)
    if m:
        name = m.group(2)
        return (_MONTHS.get(name, _MONTHS.get(name[:3])),
                int(m.group(1)),
                int(m.group(3)) if m.group(3) else None, m.end())
    m = _re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", t)
    if m and int(m.group(1)) <= 12 and int(m.group(2)) <= 31:
        year = int(m.group(3)) if m.group(3) else None
        if year is not None and year < 100:
            year += 2000
        return int(m.group(1)), int(m.group(2)), year, m.end()
    return None


def _title_tz(rest):
    """Timezone(s) named in a title; list because a bare title with
    no marker is ambiguous (Binance settled titles seen without a
    suffix) — matcher tries UTC, ET and Dhaka (+6), exact-window
    rule decides.
    """
    from datetime import timezone, timedelta
    m = _re.search(r"\b(?:utc|gmt)\s*([+-])\s*(\d{1,2})"
                   r"(?::?(\d{2}))?\b", rest)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        return [timezone(sign * timedelta(
            hours=int(m.group(2)), minutes=int(m.group(3) or 0)))]
    if _re.search(r"\b(et|est|edt|eastern)\b", rest):
        try:
            from zoneinfo import ZoneInfo
            return [ZoneInfo("America/New_York")]
        except Exception:
            return [timezone(timedelta(hours=-5))]
    if _re.search(r"\b(utc|gmt|zulu)\b", rest):
        return [timezone.utc]
    if "dhaka" in rest:
        return [timezone(timedelta(hours=6))]
    try:
        from zoneinfo import ZoneInfo
        return [timezone.utc, ZoneInfo("America/New_York"),
                timezone(timedelta(hours=6))]
    except Exception:
        return [timezone.utc, timezone(timedelta(hours=-5)),
                timezone(timedelta(hours=6))]


def parse_title_windows(title, candle_end_ms):
    """All plausible (start_ms, end_ms) windows from a market title.

    Handles "December 17, 12:00PM-12:15PM ET", 24h
    "December 18, 01:00-01:15 UTC" / "19:00-19:15", offsets
    "UTC+6", hourly "December 17, 4PM ET" (= hour ending 4PM),
    midnight rollover "December 17, 11:45PM-12:00AM ET" (end is
    Dec 18 00:00), and bare titles with no timezone suffix (UTC
    and ET variants; caller exact-matches the candle window).
    Year inferred as the one placing the window nearest the candle.
    """
    from datetime import datetime, timezone, timedelta
    t = title.lower()
    found = _title_date(t)
    if not found:
        return []
    month, day, year, date_end = found
    if not month:
        return []
    rest = t[date_end:]
    rng = _re.search(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*[-–—~]\s*"
                     r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", rest)
    single = None if rng else _re.search(
        r"(\d{1,2})(?::(\d{2}))\s*(am|pm)?\b"
        r"|(\d{1,2})\s*(am|pm)\b", rest)
    if not rng and not single:
        return []

    def hm(h, mi, ap):
        h = int(h)
        if ap:
            if not 1 <= h <= 12:
                return None
            h = h % 12 + (12 if ap == "pm" else 0)
        elif h > 23:
            return None
        return h, int(mi or 0)

    crosses_midnight = False
    if rng:
        ap2 = rng.group(6)
        ap1 = rng.group(3) or ap2
        start_hm = hm(rng.group(1), rng.group(2), ap1)
        end_hm = hm(rng.group(4), rng.group(5), ap2)
        if start_hm is None or end_hm is None:
            return []
        if not rng.group(3) and ap2 and start_hm >= end_hm:
            # "11:45-12:00PM" start is AM, not a midnight crossing.
            alt = hm(rng.group(1), rng.group(2),
                     "am" if ap2 == "pm" else "pm")
            if alt is not None and alt < end_hm:
                start_hm = alt
        span_min = ((end_hm[0] * 60 + end_hm[1])
                    - (start_hm[0] * 60 + start_hm[1])) % (24 * 60)
        crosses_midnight = end_hm <= start_hm and bool(span_min)
    else:
        if single.group(4) is not None:
            end_hm = hm(single.group(4), 0, single.group(5))
        else:
            end_hm = hm(single.group(1), single.group(2),
                        single.group(3))
        if end_hm is None:
            return []
        start_hm = ((end_hm[0] - 1) % 24, end_hm[1])
        span_min = 60
    if not span_min:
        return []
    base_year = datetime.fromtimestamp(
        candle_end_ms / 1000, timezone.utc).year
    years = (year,) if year else (base_year - 1, base_year,
                                  base_year + 1)
    out = []
    for tz in _title_tz(rest):
        best = None
        for y in years:
            try:
                end_dt = datetime(y, month, day, end_hm[0],
                                  end_hm[1], tzinfo=tz)
            except ValueError:
                continue
            if crosses_midnight:
                # Title date is the start date; end is next day.
                end_dt += timedelta(days=1)
            end_ms = int(end_dt.timestamp() * 1000)
            if best is None or abs(end_ms - candle_end_ms) < \
                    abs(best - candle_end_ms):
                best = end_ms
        if best is not None:
            window = (best - span_min * 60_000, best)
            if window not in out:
                out.append(window)
    return out


def parse_title_window(title, candle_end_ms):
    """First (start_ms, end_ms) title window, or (None, None)."""
    windows = parse_title_windows(title, candle_end_ms)
    return windows[0] if windows else (None, None)


_END_KEYS = ("endTime", "endDate", "closeTime", "expiryTime",
             "expirationTime", "endTimestamp", "resolveTime",
             "tradingEndTime", "marketEndTime", "settlementTime",
             "end_time", "end_date", "close_time", "expiry_time",
             "expiration_time", "trading_end_time",
             "market_end_time", "settlement_time", "end")
_START_KEYS = ("startTime", "startDate", "openTime",
               "startTimestamp", "tradingStartTime",
               "marketStartTime", "start_time", "start_date",
               "open_time", "trading_start_time",
               "market_start_time", "start")


def _structured_window(topic, market):
    """(start_ms, end_ms) from structured epoch/ISO fields only.

    Either side may be None. This is the PRIMARY window source;
    title parsing is fallback only (market recognition audit
    2026-12-18: title formats kept breaking matching).
    """
    return (_field_ms(topic, market, _START_KEYS),
            _field_ms(topic, market, _END_KEYS))


def _window_candidates(topic, market, title, candle_end_ms):
    """Plausible (start, end) windows: structured fields first,
    title only to fill a missing side / when no fields at all."""
    start, end = _structured_window(topic, market)
    if end is not None or start is not None:
        if end is None or start is None:
            for t_start, t_end in parse_title_windows(
                    title, candle_end_ms):
                end = end if end is not None else t_end
                start = start if start is not None else t_start
                break
        return [(start, end)]
    return parse_title_windows(title, candle_end_ms)


def _structured_duration_sec(topic, market):
    """Candle duration from structured interval fields, or None.

    Accepts 900 / 900000 (sec/ms), "15m", "15min", "1h", "900s".
    """
    for src in (market, topic):
        if not isinstance(src, dict):
            continue
        for key in ("durationSec", "durationSeconds", "duration",
                    "interval", "timeframe", "timeFrame", "period",
                    "candleInterval", "marketDuration"):
            v = src.get(key)
            if v is None:
                continue
            if isinstance(v, (int, float)) and v > 0:
                return int(v / 1000) if v >= 60_000 else int(v)
            m = _re.fullmatch(r"\s*(\d+)\s*(s|sec|m|min|h|hr)?\s*",
                              str(v).lower())
            if m:
                n = int(m.group(1))
                unit = m.group(2) or "s"
                if unit in ("m", "min"):
                    return n * 60
                if unit in ("h", "hr"):
                    return n * 3600
                return n // 1000 if n >= 60_000 else n
    return None


def _market_id(topic, market):
    for src in (market, topic):
        if isinstance(src, dict):
            for key in ("marketId", "id", "market_id"):
                if src.get(key):
                    return str(src[key])
    return None


def _status_of(topic, market):
    """Trading status from any structured alias, upper or ''."""
    for src in (market, topic):
        if not isinstance(src, dict):
            continue
        for key in ("tradingStatus", "trading_status",
                    "marketStatus", "status", "state"):
            v = src.get(key)
            if v:
                return str(v).strip().upper()
    return ""


_OPEN_STATUSES = ("OPEN", "TRADING", "ACTIVE", "LIVE", "STARTED")


def _asset_matches(topic, market, cfg, title_low):
    """Asset from structured symbol fields first, title fallback."""
    names = tuple(cfg["title_names"]) + (cfg["asset"].lower(),)
    for src in (market, topic):
        if not isinstance(src, dict):
            continue
        for key in ("symbol", "asset", "baseAsset", "underlying",
                    "underlyingAsset", "ticker", "coin",
                    "assetSymbol"):
            v = str(src.get(key) or "").strip().lower()
            if not v:
                continue
            # BTCUSDT / BTC/USDT / bitcoin -> asset match; a
            # structured symbol for ANOTHER asset rejects outright
            # (title must not override structured identity).
            base = _re.split(r"[^a-z]", v)[0]
            if base in names or v in names or \
                    any(v.startswith(n) for n in names):
                return True
            return False
    return any(_re.search(rf"\b{_re.escape(name)}\b", title_low)
               for name in cfg["title_names"])


def _is_updown(topic, market, title_low):
    """Up/Down market: structured outcomes first, title fallback."""
    for src in (market, topic):
        if not isinstance(src, dict):
            continue
        outcomes = src.get("outcomes") or src.get("outcomeList") \
            or []
        names = set()
        for o in outcomes:
            if isinstance(o, dict):
                name = str(o.get("name") or o.get("outcomeName")
                           or o.get("title") or o.get("label")
                           or "").strip().lower()
                if name:
                    names.add(name.split()[0])
        if names:
            return "up" in names and "down" in names
    return "up or down" in title_low or "up/down" in title_low


def _candidate_debug(topic, market, cfg, title):
    """Sanitized structured fields for /healthz no-match diagnosis.

    IDs/status/window only — no tokens, no secrets, title clipped.
    """
    start, end = _structured_window(topic, market)
    clean = _re.sub(r"https?://\S+", "[url]", title)
    clean = _re.sub(r"\b[A-Za-z0-9+/=_-]{32,}\b", "[redacted]",
                    clean)
    return {
        "topic_id": (_topic_id(topic) or "")[:32] or None,
        "market_id": (_market_id(topic, market) or "")[:32] or None,
        "status": _status_of(topic, market) or None,
        "start_ms": start, "end_ms": end,
        "window_source": "structured" if (start or end) else "title",
        "duration_sec": _structured_duration_sec(topic, market),
        "symbol": str(market.get("symbol") or topic.get("symbol")
                      or "")[:16] or None,
        "title": clean[:64],
    }


def _window_of(topic, market, title, candle_end_ms):
    windows = _window_candidates(topic, market, title, candle_end_ms)
    if not windows:
        return None, None
    return min(windows, key=lambda w: abs((w[1] or 0)
                                          - candle_end_ms))


def _duration_ok(topic, market, title, tf_sec, candle_end_ms=0):
    dur = _structured_duration_sec(topic, market)
    if dur:
        return dur == tf_sec
    start, end = _window_of(topic, market, title, candle_end_ms)
    if start and end and end > start:
        return abs((end - start) / 1000 - tf_sec) <= 60
    m = _re.search(r"\b(\d+)\s*(m|min|mins|minute|minutes|h|hr|hour|hours)\b",
                   title.lower())
    if m:
        secs = int(m.group(1)) * (3600 if m.group(2).startswith("h")
                                  else 60)
        return secs == tf_sec
    return True  # unknown: exactly-one rule protects us


def _outcome_token(market, direction):
    outcomes = market.get("outcomes") or market.get("outcomeList") or []
    want = direction.lower()
    matches = []
    for o in outcomes:
        if not isinstance(o, dict):
            continue
        name = str(o.get("name") or o.get("outcomeName")
                   or o.get("title") or o.get("label")
                   or "").strip().lower()
        token = (o.get("tokenId") or o.get("onChainId")
                 or o.get("outcomeId") or o.get("id"))
        if token and (name == want or name.startswith(want + " ")
                      or name.endswith(" " + want)):
            matches.append(str(token))
    return matches[0] if len(matches) == 1 else None


def find_market_candidates(topics, cfg, direction, candle_end_ms):
    """Pure matcher. Returns (candidates, debug_counts).

    Candidate = (topic, market, token). Exactly one required by
    caller; zero/many -> skip with reason, never guess.
    """
    dbg = {"seen": 0, "asset": 0, "open": 0, "window": 0,
           "titles": [], "candidates": []}
    candidates = []
    for topic in topics or []:
        if not isinstance(topic, dict):
            continue
        for t, m in _iter_markets(topic):
            title = _title_of(t, m)
            low = title.lower()
            dbg["seen"] += 1
            # Structured identity first (symbol + Up/Down
            # outcomes); title only when fields are absent.
            if not _is_updown(t, m, low):
                continue
            if not _asset_matches(t, m, cfg, low):
                continue
            dbg["asset"] += 1
            if len(dbg["candidates"]) < 6:
                dbg["candidates"].append(
                    _candidate_debug(t, m, cfg, title))
            status = _status_of(t, m)
            # Explicit non-open status rejects. MISSING status no
            # longer rejects: list payloads may omit tradingStatus
            # (recognition failures with open=0), and the exact
            # window + exactly-one + quote-sanity guards still
            # protect the order.
            if status and status not in _OPEN_STATUSES:
                continue
            dbg["open"] += 1
            if len(dbg["titles"]) < 4:
                clean = _re.sub(r"https?://\S+", "[url]", title)
                clean = _re.sub(r"\b[A-Za-z0-9+/=_-]{32,}\b",
                                "[redacted]", clean)
                dbg["titles"].append(clean[:64])
            # Exact candle window only (5m markets sit 300s apart;
            # a loose tolerance risks matching an expiring candle).
            # Bare titles yield UTC + ET variants; one must match.
            matched = False
            for start, end in _window_candidates(
                    t, m, title, candle_end_ms):
                if end is None or abs(end - candle_end_ms) > 10_000:
                    continue
                if start is not None and abs(
                        start - (candle_end_ms
                                 - cfg["tf_sec"] * 1000)) > 60_000 \
                        and _structured_duration_sec(t, m) \
                        != cfg["tf_sec"]:
                    # Structured start may be listing time, not
                    # candle start; exact end + structured duration
                    # == timeframe still identifies the candle.
                    continue
                matched = True
                break
            if not matched:
                continue
            if not _duration_ok(t, m, title, cfg["tf_sec"],
                                candle_end_ms):
                continue
            dbg["window"] += 1
            token = _outcome_token(m, direction) \
                or _outcome_token(t, direction)
            candidates.append((t, m, token))
    return candidates, dbg


def _topic_id(topic):
    if not isinstance(topic, dict):
        return None
    tid = topic.get("marketTopicId") or topic.get("id") \
        or topic.get("topicId")
    return str(tid) if tid else None


def _detail_rows(self, topic_id):
    """Raw market/detail rows for one topic id.

    Binance docs: after resolution the detail payload carries
    outcomes[].winner and status RESOLVED — this is the Past
    Markets result source (list/search does not carry it).
    """
    if not topic_id:
        return []
    data = self._signed_get(
        "/sapi/v1/w3w/wallet/prediction/market/detail",
        {"marketTopicId": topic_id})
    if isinstance(data, dict) and isinstance(data.get("markets"), list):
        self.last_detail_keys = _detail_keys([data])
        return [data]
    rows = _topics_from(data)
    if rows:
        self.last_detail_keys = _detail_keys(rows)
        return rows
    if isinstance(data, dict) and data:
        return [data]
    return []


def _detail_markets(self, topic):
    out = []
    for row in _detail_rows(self, _topic_id(topic)):
        if isinstance(row, dict):
            out.extend(m for _, m in _iter_markets(row))
    return out


# --- Next-candle topic from current detail timeline ---
# Binance app shows next time tabs beside current; detail docs
# carry timeline[] + variantData. List/search snapshot only had
# current markets (seen 4, 2026-12-18 12:44 ETH advance), so the
# next topic must come from current topic detail. Extract only
# explicit topic ids whose structured window == next candle,
# then fetch that topic detail and verify asset/window/status
# before remembering token. No id guessing.
def _detail_keys(rows):
    def keys(d):
        return sorted(str(k)[:40] for k in d)[:40] if isinstance(d, dict) else []
    out={"top":[],"timeline":[],"variantData":[],"markets":[]}
    for row in rows or []:
        if not isinstance(row,dict): continue
        out["top"]=sorted(set(out["top"])|set(keys(row)))
        for it in row.get("timeline") or []:
            out["timeline"]=sorted(set(out["timeline"])|set(keys(it)))
        vd=row.get("variantData") or row.get("variant_data")
        if isinstance(vd,dict):
            out["variantData"]=sorted(set(out["variantData"])|set(keys(vd)))
        for m in row.get("markets") or []:
            out["markets"]=sorted(set(out["markets"])|set(keys(m)))
    return out


def _walk_dicts(obj, depth=0):
    if depth>6: return
    if isinstance(obj,dict):
        yield obj
        for v in obj.values():
            yield from _walk_dicts(v,depth+1)
    elif isinstance(obj,list):
        for v in obj:
            yield from _walk_dicts(v,depth+1)


def timeline_topic_ids(rows, cfg, start_ms):
    """Explicit topic ids in detail timeline/variant/related
    whose structured window is exactly the candle at start_ms."""
    end_ms=start_ms+cfg["tf_sec"]*1000
    found=[]
    for row in rows or []:
        if not isinstance(row,dict): continue
        pools=[]
        for key in ("timeline","variantData","variant_data",
                    "relatedMarkets","related","series","variants",
                    "nextMarkets","markets"):
            if row.get(key) is not None:
                pools.append(row[key])
        for pool in pools:
            for d in _walk_dicts(pool):
                tid=_topic_id(d)
                if not tid: continue
                st,en=_structured_window(d,{})
                if en is not None and abs(en-end_ms)<=10_000 and \
                        (st is None or abs(st-start_ms)<=60_000):
                    if tid not in found: found.append(tid)
    return found


def discover_next_from_detail(self, cfg, start_ms):
    """Remember next-candle market via current topic detail.

    Returns True if tracked. Current topic must already be
    tracked (discovery/quote remembered it)."""
    state=_past_state(self)
    key=(cfg["asset"],cfg["tf_sec"],int(start_ms))
    if key in state["tracked"]:
        return True
    cur_key=(cfg["asset"],cfg["tf_sec"],
             int(start_ms)-cfg["tf_sec"]*1000)
    cur=state["tracked"].get(cur_key)
    if not cur:
        return False
    try:
        rows=_detail_rows(self,cur["topic_id"])
    except Exception as e:
        self.last_past_reason=f"detail-next {cfg['asset']}: {e}"[:160]
        return False
    self.last_detail_keys=_detail_keys(rows)
    for tid in timeline_topic_ids(rows,cfg,start_ms):
        if tid==cur["topic_id"]: continue
        try:
            nrows=_detail_rows(self,tid)
        except Exception:
            continue
        self.last_detail_keys=_detail_keys(nrows)
        cands,_dbg=find_market_candidates(
            nrows,cfg,"UP",start_ms+cfg["tf_sec"]*1000)
        ids={_topic_id(t) for t,_m,_tok in cands}
        if len(cands)==1 and ids=={tid}:
            t,m,_tok=cands[0]
            _remember_market(self,cfg,t,start_ms,market=m)
            if key in state["tracked"]:
                self.last_past_reason=(
                    f"next market via detail timeline {cfg['asset']}")
                return True
    return False


# --- Quote sanity (96.00x bug, Sifat 2026-12-17 23:25) ---
# BTC5M7 Down quoted payout 96.00x: either an expiring/wrong market
# (Down priced ~1% near resolution) or quote unit mismatch. A real
# entry payout for our bands is ~1.7-3.0x; anything >10x (or <=1x,
# or inconsistent with averagePrice) is treated as a wrong market:
# never ordered, next candidate / fresh re-search tried instead.
MAX_SANE_PAYOUT = 10.0


def _norm_price(v):
    """averagePrice as a 0-1 probability, whatever scale Binance
    sends (0.52, 52 percent, or 0.52e18 wei). None if unusable."""
    d = _dec(v)
    if d <= 0:
        return None
    if d > 10 ** 12:
        d = d / _WEI
    elif d > 1:
        d = d / 100 if d <= 100 else None
        if d is None:
            return None
    return float(d) if 0 < d < 1 else None


def parse_quote(data, stake_usdt, allow_low_payout=False):
    """Validate a get-quote reply; return payout fields.

    Raises BinanceError on insane/inconsistent quotes. Amount units
    are detected against the requested stake (wei 1e18 expected;
    1e6 / plain also accepted) so a unit change cannot fake a
    payout. Cross-check: payout ~= (1/averagePrice) after fee drag.
    """
    if not isinstance(data, dict) or not data.get("quoteId"):
        raise BinanceError(f"get-quote returned no quoteId: {data!r:.200}")
    raw_in = _dec(data.get("amountIn"))
    raw_out = _dec(data.get("amountOut"))
    raw_fee = _dec(data.get("feeAmount"))
    if raw_in <= 0 or raw_out <= 0:
        raise BinanceError("get-quote amounts missing; refusing to trade")
    scale = None
    for cand in (_WEI, 10 ** 6, 1):
        if abs(float(raw_in / cand) - stake_usdt) <= max(0.01, stake_usdt * 0.01):
            scale = cand
            break
    if scale is None:
        raise BinanceError(
            f"quote sanity: amountIn={data.get('amountIn')} does not "
            f"match stake ${stake_usdt:g} in any known unit; skipped")
    amount_in = float(raw_in / scale)
    amount_out = float(raw_out / scale)
    fee_shares = float(raw_fee / scale)
    payout = (amount_out - fee_shares) / amount_in
    avg = _norm_price(data.get("averagePrice"))
    detail = (f"payout {payout:.2f}x avgPrice={data.get('averagePrice')} "
              f"amountIn={amount_in:g} amountOut={amount_out:g} "
              f"fee={fee_shares:g}")
    # allow_low_payout: advance-entry certainty check quotes the
    # current candle's same direction at 1.00x-1.04x step 1 /
    # 1.00x-1.06x step 2 (never ordered).
    sane_lo = 0.99 if allow_low_payout else 1.0
    if not (sane_lo <= payout <= MAX_SANE_PAYOUT
            and (allow_low_payout or payout > 1.0)):
        raise BinanceError(f"quote sanity rejected {detail}; "
                           "wrong/expired market suspected, no order")
    if avg:
        implied = (1.0 / avg) * max(0.0, (amount_out - fee_shares)) / amount_out
        if implied <= 0 or abs(payout - implied) / implied > 0.20:
            raise BinanceError(
                f"quote sanity rejected {detail} implied {implied:.2f}x "
                "from averagePrice; inconsistent quote, no order")
    return {"quote_id": str(data["quoteId"]), "payout": payout,
            "average_price": data.get("averagePrice"),
            "amount_in": amount_in, "amount_out": amount_out,
            "fee_shares": fee_shares}


# --- Advance certainty without a full-stake quote (2026-12-18) ---
# Live ETH 00:29: certainty quote at $1 failed Binance -9000
# "market lacks enough liquidity ... try a smaller amount" — the
# same-direction outcome is near-certain priced, so almost
# nobody sells it
# at size. The certainty check never orders that quote; it only
# reads the payout. So: retry progressively smaller quote amounts
# ($0.10, $0.01), then fall back to the outcome price carried in
# market list/detail payloads (price >= ~0.9615 <=> payout
# 1.00-1.04x step 1, >= ~0.9434 <=> 1.00-1.06x step 2,
# since 2026-12-19; bound checked per step in auto_trade)
# with no quote at all.
# Sifat rule (2026-12-18):
# if the same-direction market has NO liquidity (-9000) near
# candle end, that itself is certainty — nobody sells a
# near-certain
# outcome — so count the current candle as the Nth and advance.
_PRICE_KEYS = ("price", "outcomePrice", "currentPrice", "lastPrice",
               "probability", "prob", "bestAsk", "askPrice", "ask")


def _norm_outcome_price(v):
    """Outcome price as 0-1 (1.00 allowed), any scale Binance may
    send: 0.995, 99.5 percent, or 0.995e18 wei. None if unusable."""
    d = _dec(v)
    if d <= 0:
        return None
    if d > 10 ** 12:
        d = d / _WEI
    elif d > 1:
        if d > 100:
            return None
        d = d / 100
    return float(d) if 0 < d <= 1 else None


def _outcome_price(market, direction):
    """Same-direction outcome price from a market/topic dict, or
    None. Defensive aliases; never guesses a missing price."""
    if not isinstance(market, dict):
        return None
    want = direction.lower()
    outcomes = market.get("outcomes") or market.get("outcomeList") or []
    for o in outcomes:
        if not isinstance(o, dict):
            continue
        name = str(o.get("name") or o.get("outcomeName")
                   or o.get("title") or o.get("label")
                   or "").strip().lower()
        if name == want or name.startswith(want + " ") \
                or name.endswith(" " + want):
            for key in _PRICE_KEYS:
                p = _norm_outcome_price(o.get(key))
                if p:
                    return p
    for key in (f"{want}Price", f"{want}_price",
                f"{direction}Price", f"price{want.title()}"):
        p = _norm_outcome_price(market.get(key))
        if p:
            return p
    return None


def outcome_price_for(self, pair_key, direction, candle_end_ms,
                      now_ms=None):
    """Outcome price from market list/detail, no quote/order.

    Exactly-one candidate rule as quote_for; detail fetched when
    the list payload carries no price. None = unknown, skip.
    """
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if candle_end_ms <= now_ms:
        # Boundary race (NVDA15 2026-12-18 22:30 Dhaka): the tick
        # started inside the advance window but the quote/search
        # crossed candle close; the expired candle's market has
        # left the OPEN list (seen 11 future windows, window 0).
        # That is an expired skip, not a matching failure.
        self.last_market_reason = (
            f"market window already expired (candle ended "
            f"{(now_ms - candle_end_ms) // 1000}s ago); skipped")
        return None
    from auto_trade import PAIRS
    cfg = PAIRS[pair_key]
    topics = _topics_for_cfg(
        self, cfg, self._market_topics(cfg["asset"]))
    candidates, dbg = find_market_candidates(
        topics, cfg, direction, candle_end_ms)
    if len(candidates) != 1:
        # Next-candle market is usually absent from list/search
        # (advance entry): it is tracked via current-detail
        # timeline discovery, so read its detail payload price
        # directly. No balance needed. (2026-12-26: Demo
        # advance never filled because this lookup only
        # searched the list, where the next candle is missing.)
        start_ms = candle_end_ms - cfg["tf_sec"] * 1000
        try:
            discover_next_from_detail(self, cfg, start_ms)
        except Exception:
            pass
        rec = _past_state(self)["tracked"].get(
            (cfg["asset"], cfg["tf_sec"], int(start_ms)))
        if rec and rec.get("topic_id"):
            try:
                for row in _detail_rows(self, rec["topic_id"]):
                    price = _outcome_price(row, direction)
                    if price:
                        return price
                    for _t, dm in _iter_markets(row):
                        price = _outcome_price(dm, direction)
                        if price:
                            return price
            except Exception as e:
                print(f"outcome price tracked detail "
                      f"{pair_key}: {e}")
        self.last_market_reason = (
            f"outcome price: {len(candidates)} matching markets "
            f"(seen {dbg['seen']}, window {dbg['window']}); skipped")
        self.last_market_debug = {
            "pair": pair_key, "direction": direction,
            "candle_end_ms": candle_end_ms, "counts": {
                k: dbg[k] for k in ("seen", "asset", "open",
                                    "window")},
            "candidates": dbg.get("candidates", [])}
        return None
    topic, market, _token = candidates[0]
    _remember_market(self, cfg, topic,
                     candle_end_ms - cfg["tf_sec"] * 1000,
                     market=market)
    price = _outcome_price(market, direction) \
        or _outcome_price(topic, direction)
    if price:
        return price
    try:
        for dm in self._detail_markets(topic):
            price = _outcome_price(dm, direction)
            if price:
                return price
    except Exception as e:
        print(f"outcome price detail {pair_key}: {e}")
    self.last_market_reason = "outcome price not in market payload"
    return None


def certainty_payout(self, pair_key, direction, stake_usdt,
                     candle_end_ms, now_ms=None):
    """Same-direction payout for the advance certainty check.

    Returns {"payout", "price", "source"} or None. Tries the stake
    quote, then $0.10 / $0.01 quotes on liquidity (-9000) or any
    quote error. Order (Sifat, 2026-12-18): 1) quote payout,
    2) -9000 no-liquidity = certainty (source "no-liquidity"),
    3) market outcome price LAST, only when no liquidity signal.
    Never orders. Raises only if every route fails without a
    liquidity signal (caller logs + skips). An already-expired
    candle returns None (expired skip), never an error.
    """
    simulated_now = now_ms is not None
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if candle_end_ms <= now_ms:
        self.last_market_reason = (
            f"market window already expired (candle ended "
            f"{(now_ms - candle_end_ms) // 1000}s ago); skipped")
        return None
    amounts = []
    for amt in (stake_usdt, 0.10, 0.01):
        amt = round(float(amt), 2)
        if amt > 0 and amt not in amounts:
            amounts.append(amt)
    last_err = None
    liquidity_err = False
    for amt in amounts:
        try:
            q = self.quote_for(pair_key, direction, amt,
                               candle_end_ms, now_ms=now_ms,
                               allow_low_payout=True)
        except Exception as e:
            last_err = e
            _t = str(e).lower()
            if ("enough usdt" not in _t
                    and "insufficient" not in _t
                    and "too small" not in _t
                    and "market threshold" not in _t
                    and ("-9000" in _t or "liquidity" in _t)):
                liquidity_err = True
            continue
        if q:
            return {"payout": q["payout"],
                    "price": _norm_outcome_price(
                        q.get("average_price")),
                    "source": "quote" if amt == amounts[0]
                    else "quote-small"}
        # Market not found/ambiguous: smaller amount cannot help,
        # but the price fallback below still can.
        break
    if liquidity_err:
        # Sifat rule (2026-12-18): no liquidity in the
        # same-direction market near candle end = certainty,
        # and market price is the LAST option - it is not even
        # consulted once -9000 was seen, so a stale/contradicting
        # price cannot veto the advance. Payout recorded as the
        # value inside both certainty ranges; source
        # makes the basis explicit in
        # /healthz last_advance.
        return {"payout": 1.005, "price": None,
                "source": "no-liquidity"}
    # Last option only: market outcome price, when quotes failed
    # without any liquidity signal.
    try:
        price = self.outcome_price_for(
            pair_key, direction, candle_end_ms,
            now_ms=now_ms if simulated_now else None)
    except Exception as e:
        last_err = last_err or e
        price = None
    if price:
        return {"payout": 1.0 / price, "price": price,
                "source": "market-price"}
    if not simulated_now \
            and candle_end_ms <= int(time.time() * 1000):
        # Search crossed candle close (NVDA15 22:30 case): the
        # expired market left the OPEN list; skip, not an error.
        self.last_market_reason = (
            "market window already expired during search; skipped")
        return None
    if last_err is not None:
        raise last_err
    return None


def quote_for(self, pair_key, direction, stake_usdt, candle_end_ms,
              now_ms=None, allow_low_payout=False,
              fresh_retry=False):
    """Find the exact market + quote. None = skip (never guess).

    Sets self.last_market_reason (short, for UNFILLED notification).
    Insane quotes (>10x / inconsistent averagePrice) are treated as
    a wrong/expired market: next candidate is tried, then one fresh
    re-search; an order is placed only on exactly one sane quote.
    """
    from auto_trade import PAIRS
    cfg = PAIRS[pair_key]
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if candle_end_ms <= now_ms:
        self.last_market_reason = (
            f"market window already expired (candle ended "
            f"{(now_ms - candle_end_ms) // 1000}s ago); skipped")
        return None
    wallet = self._wallet_info()
    # Fast path: prefetched candidate token (past-market discovery
    # remembers current+next markets before close). One quote call,
    # no topic scan. Sanity reject falls through to full search;
    # liquidity/API errors propagate exactly as the slow path.
    cached_token, cached_rec = _cached_candidate_token(
        self, cfg, direction, candle_end_ms)
    if cached_token:
        data = self._signed_request(
            "POST", "/sapi/v1/w3w/wallet/prediction/trade/get-quote",
            {"walletAddress": wallet["walletAddress"],
             "tokenId": cached_token, "side": "BUY",
             "orderType": "MARKET",
             "amountIn": str(int(round(stake_usdt * _WEI))),
             "slippageBps": 100, "chainId": "56"})
        try:
            q = parse_quote(data, stake_usdt,
                            allow_low_payout=allow_low_payout)
            q.update({"token_id": cached_token,
                      "market_topic_id": cached_rec.get("topic_id", ""),
                      "market_id": cached_rec.get("market_id", ""),
                      "market_title": cached_rec.get("title", ""),
                      "window_start_ms": candle_end_ms
                      - cfg["tf_sec"] * 1000,
                      "window_end_ms": candle_end_ms,
                      "wallet": wallet, "raw": data,
                      "cached_candidate": True})
            return q
        except BinanceError as e:
            print(f"quote sanity cached {pair_key} {direction}: {e}")
            # fall through to full search / fresh re-search
    last_sanity = ""
    rejected_tokens = set()
    for attempt in range(2):
        if attempt:
            cache = getattr(self, "_topics_cache", None)
            if cache is not None:
                cache.pop(cfg["asset"], None)  # fresh re-search
        # Advance / fresh retry: deep-paginate the market list
        # until the next-candle topic appears (it sat beyond the
        # old 5-page RECOMMENDED cap, 2026-12-18 10:44 ETH).
        try:
            raw_topics = self._market_topics(
                cfg["asset"], deep=bool(fresh_retry and attempt))
        except TypeError:
            raw_topics = self._market_topics(cfg["asset"])
        topics = _topics_for_cfg(self, cfg, raw_topics)
        candidates, dbg = find_market_candidates(
            topics, cfg, direction, candle_end_ms)
        filled, seen_tokens = [], set()
        for t, m, token in candidates:
            if not token:
                try:
                    for dm in self._detail_markets(t):
                        token = _outcome_token(dm, direction)
                        if token:
                            m = dm
                            break
                except Exception as e:
                    print(f"market detail {pair_key}: {e}")
            if token and token not in seen_tokens \
                    and token not in rejected_tokens:
                seen_tokens.add(token)
                filled.append((t, m, token))
        if not filled:
            why = (f"no {cfg['asset']} market for this candle "
                   f"(seen {dbg['seen']}, asset {dbg['asset']}, "
                   f"open {dbg['open']}, window {dbg['window']})")
            if dbg["titles"]:
                # Sanitized open-asset titles for /healthz diagnosis
                # (advance next-candle window parse, 2026-12-18).
                why += " titles: " + " | ".join(dbg["titles"])
            self.last_market_reason = last_sanity or why
            self.last_market_debug = {
                "pair": pair_key, "direction": direction,
                "candle_end_ms": candle_end_ms, "counts": {
                    k: dbg[k] for k in ("seen", "asset", "open",
                                        "window")},
                "candidates": dbg.get("candidates", [])}
            print(f"market mapping {pair_key} {direction}: {why}")
            if fresh_retry:
                try:
                    if discover_next_from_detail(
                            self, cfg,
                            candle_end_ms - cfg["tf_sec"] * 1000):
                        tok, rec = _cached_candidate_token(
                            self, cfg, direction, candle_end_ms)
                        if tok:
                            data = self._signed_request(
                                "POST",
                                "/sapi/v1/w3w/wallet/prediction/trade/get-quote",
                                {"walletAddress": wallet["walletAddress"],
                                 "tokenId": tok, "side": "BUY",
                                 "orderType": "MARKET",
                                 "amountIn": str(int(round(stake_usdt * _WEI))),
                                 "slippageBps": 100, "chainId": "56"})
                            q = parse_quote(data, stake_usdt,
                                            allow_low_payout=allow_low_payout)
                            q.update({"token_id": tok,
                                      "market_topic_id": rec.get("topic_id", ""),
                                      "market_id": rec.get("market_id", ""),
                                      "market_title": rec.get("title", ""),
                                      "window_start_ms": candle_end_ms - cfg["tf_sec"] * 1000,
                                      "window_end_ms": candle_end_ms,
                                      "wallet": wallet, "raw": data,
                                      "via_detail_timeline": True})
                            return q
                except Exception as e:
                    print(f"detail-next quote {pair_key}: {e}")
            if attempt < 1 and (last_sanity or fresh_retry):
                # Next-candle market may list late (advance entry
                # 2026-12-18 00:59 ETH: window 0 of 4 open); one
                # fresh re-search bypassing the topics cache.
                continue
            return None
        sane = []
        for topic, market, token in filled[:6]:
            # Remember current/next candle market ids so the Past
            # Markets result can be read from detail after close
            # (advance certainty + entry quotes both land here).
            _remember_market(self, cfg, topic,
                             candle_end_ms - cfg["tf_sec"] * 1000,
                             market=market)
            title = _title_of(topic, market)
            w_start, w_end = _window_of(topic, market, title,
                                        candle_end_ms)
            data = self._signed_request(
                "POST", "/sapi/v1/w3w/wallet/prediction/trade/get-quote",
                {"walletAddress": wallet["walletAddress"],
                 "tokenId": token, "side": "BUY", "orderType": "MARKET",
                 "amountIn": str(int(round(stake_usdt * _WEI))),
                 "slippageBps": 100, "chainId": "56"})
            try:
                q = parse_quote(data, stake_usdt,
                                allow_low_payout=allow_low_payout)
            except BinanceError as e:
                from datetime import datetime, timezone
                fmt = lambda ms: (datetime.fromtimestamp(
                    ms / 1000, timezone.utc).strftime("%H:%M")
                    if ms else "?")
                last_sanity = (f"{e} · market '{title[:70]}' window "
                               f"{fmt(w_start)}-{fmt(w_end)} UTC")
                print(f"quote sanity {pair_key} {direction}: "
                      f"{last_sanity}")
                rejected_tokens.add(token)
                continue
            q.update({"token_id": token, "market_title": title,
                      "market_topic_id": _topic_id(topic) or "",
                      "market_id": _market_id(topic, market) or "",
                      "window_start_ms": w_start,
                      "window_end_ms": w_end,
                      "wallet": wallet, "raw": data})
            sane.append(q)
        if len(sane) == 1:
            return sane[0]
        if len(sane) > 1:
            self.last_market_reason = (
                f"{len(sane)} matching markets with sane quotes "
                "(ambiguous); skipped")
            return None
        # Zero sane quotes: loop once with a fresh re-search.
    self.last_market_reason = last_sanity or "no sane quote; skipped"
    return None


def place_market_order(self, quote, stake_usdt):
    """Place MARKET/FOK order from a quote. Caller enforces caps/gates."""
    wallet = quote.get("wallet") or self._wallet_info()
    if not wallet.get("walletId"):
        raise BinanceError("walletId missing from wallet/list; "
                           "refusing live order")
    data = self._signed_request(
        "POST", "/sapi/v1/w3w/wallet/prediction/trade/place-order-bundle",
        {"quoteId": quote["quote_id"],
         "walletAddress": wallet["walletAddress"],
         "walletId": wallet["walletId"],
         "accountType": os.environ.get("BINANCE_PREDICTION_ACCOUNT_TYPE",
                                       "SPOT"),
         "fundingSource": os.environ.get("BINANCE_PREDICTION_FUNDING",
                                         "MPC"),
         "orderType": "MARKET", "timeInForce": "FOK",
         "slippageBps": 100})
    if not isinstance(data, dict):
        raise BinanceError(f"place-order unexpected reply: {data!r:.200}")
    return data


# --- Order fill verification (Sifat 2026-12-18 incident) ---
# 2026-12-18 16:10 Dhaka BTC5M7 Up $1 @2.29x: place-order-bundle
# replied OK, the bot booked WIN +$1.29, but Binance app showed
# "Buy Failed" and no Buy Success — the bundle failed AFTER the
# reply. A place reply is therefore NEVER proof of fill. Entry is
# only treated as filled after the order is found in order/history
# or order/list with a filled amount / filled status, matched
# strictly (order id first, else topic/market id + outcome + side
# + stake + placement time). Unknown stays pending: no duplicate
# order, no booked win/loss.
_ORDER_ID_KEYS = ("orderId", "order_id", "bundleId", "bundle_id",
                  "clientOrderId", "client_order_id", "id")
_ORDER_STATUS_KEYS = ("status", "orderStatus", "state",
                      "orderState", "bundleStatus")
_TERMINAL_BAD = ("FAIL", "REJECT", "CANCEL", "EXPIRE", "ERROR",
                 "ABORT")
_TERMINAL_GOOD = ("FILL", "COMPLET", "SUCCESS", "SETTL", "CLOSED",
                  "DONE")


def _walk_values(obj, keys, depth=0):
    """All values for `keys` in nested dicts/lists (depth-capped)."""
    out = []
    if depth > 3:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys and v not in (None, "", 0, "0"):
                out.append(str(v))
            out.extend(_walk_values(v, keys, depth + 1))
    elif isinstance(obj, list):
        for v in obj[:20]:
            out.extend(_walk_values(v, keys, depth + 1))
    return out


def extract_order_ids(reply):
    """Order/bundle ids from a place-order reply (any nesting)."""
    seen, out = set(), []
    for v in _walk_values(reply, _ORDER_ID_KEYS):
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


def extract_order_status(reply):
    vals = _walk_values(reply, _ORDER_STATUS_KEYS)
    return vals[0].upper() if vals else ""


def _row_status(o):
    for k in _ORDER_STATUS_KEYS:
        if o.get(k):
            return str(o[k]).upper()
    return ""


def _row_filled_usdt(o):
    """Filled USDT only from explicit filled* fields (None if absent)."""
    for k in ("filledUsdtAmount", "filledAmount", "filledUsdt",
              "filled_amount"):
        if o.get(k) is not None:
            return float(_amount_dec(o[k]))
    return None


def _row_requested_usdt(o):
    for k in ("amountIn", "requestedAmount", "totalAmount",
              "amount", "usdtAmount", "stake"):
        if o.get(k) is not None:
            v = float(_amount_dec(o[k]))
            if v > 0:
                return v
    return None


def _row_filled_shares(o):
    for k in ("filledShareQty", "filledShares", "filledQty"):
        if o.get(k) is not None:
            return float(_amount_dec(o[k]))
    return None


def _row_time_ms(o):
    for k in ("createTime", "createdTime", "create_time",
              "createdAt", "orderTime", "terminalTime",
              "modifyTime", "updateTime", "updatedTime"):
        t = _time_ms(o.get(k))
        if t:
            return t
    return 0


def _row_matches(o, pending):
    """Strict match of an order row to a placed pending order."""
    if not isinstance(o, dict):
        return False
    row_ids = set(extract_order_ids(o))
    want_ids = set(pending.get("order_ids") or [])
    if want_ids and row_ids:
        return bool(want_ids & row_ids)
    side = str(o.get("side") or o.get("tradeSide") or "").upper()
    if side != "BUY":
        return False
    outcome = str(o.get("outcome") or o.get("outcomeName")
                  or "").strip().lower()
    want_dir = str(pending.get("direction") or "").upper()
    if want_dir == "UP" and not outcome.startswith("up"):
        return False
    if want_dir == "DOWN" and not outcome.startswith("down"):
        return False
    topic_id = str(pending.get("market_topic_id") or "")
    market_id = str(pending.get("market_id") or "")
    if topic_id or market_id:
        if topic_id and str(o.get("marketTopicId") or "") != topic_id:
            return False
        if market_id and str(o.get("marketId") or "") != market_id:
            return False
    else:
        title = str(o.get("marketTopicTitle") or o.get("marketTitle")
                    or o.get("title") or "").strip()
        if not title or title != str(
                pending.get("market_title") or "").strip():
            return False
    stake = float(pending.get("stake") or 0)
    amounts = [a for a in (_row_filled_usdt(o),
                           _row_requested_usdt(o)) if a]
    tol = max(0.02, stake * 0.02)
    if not amounts or not any(abs(a - stake) <= tol
                              for a in amounts):
        # A partial fill below stake still counts as this order
        # when ids/title/outcome already matched exactly and the
        # row is terminal; amount check only rejects rows whose
        # amounts are clearly a different stake.
        filled = _row_filled_usdt(o)
        status = _row_status(o)
        terminal = any(b in status for b in
                       _TERMINAL_BAD + _TERMINAL_GOOD)
        if not (filled and 0 < filled < stake and terminal):
            return False
    placed_ms = int(pending.get("placed_ms") or 0)
    row_ms = _row_time_ms(o)
    if placed_ms and row_ms and row_ms < placed_ms - 15_000:
        return False  # an earlier trade in the same market
    return True


def _classify_order_row(o, stake):
    """filled | failed | pending for one matched order row."""
    status = _row_status(o)
    filled = _row_filled_usdt(o)
    shares = _row_filled_shares(o)
    terminal_bad = any(b in status for b in _TERMINAL_BAD)
    terminal_good = any(g in status for g in _TERMINAL_GOOD)
    if filled is not None and filled > 0:
        if filled >= stake * 0.98:
            return "filled", filled, status
        if terminal_bad or terminal_good:
            return "filled", filled, status  # partial, terminal
        return "pending", filled, status  # still filling
    if shares and shares > 0:
        # Shares received prove a fill; USDT amount unknown.
        return "filled", None, status
    if terminal_bad:
        return "failed", 0.0, status
    if terminal_good and filled is None:
        # Filled/completed status but no amount fields at all:
        # status is the only evidence; book the stake upstream.
        return "filled", None, status
    return "pending", filled, status


def verify_order_fill(self, pending):
    """Verify a placed order actually filled.

    pending: {order_ids, place_status, market_topic_id, market_id,
    market_title, direction, stake, placed_ms}. Returns
    {state: filled|failed|pending, filled_usdt, status, detail}.
    Never guesses: no strict match or conflicting matches stay
    pending so the caller neither duplicates nor books PnL.
    """
    stake = float(pending.get("stake") or 0)
    place_status = str(pending.get("place_status") or "").upper()
    if any(b in place_status for b in _TERMINAL_BAD):
        return {"state": "failed", "filled_usdt": 0.0,
                "status": place_status,
                "detail": "place reply status " + place_status}
    wallet = self._wallet_info()
    rows, errors = [], []

    def fetch(path, params):
        try:
            data = self._signed_get(path, params)
        except Exception as e:
            errors.append(str(e)[:120])
            return
        if isinstance(data, dict):
            rows.extend(data.get("orders") or data.get("data")
                        or data.get("positions") or [])
        elif isinstance(data, list):
            rows.extend(data)

    def evaluate():
        matched, seen = [], set()
        for o in rows:
            if not _row_matches(o, pending):
                continue
            key = (tuple(sorted(extract_order_ids(o))),
                   _row_status(o), _row_filled_usdt(o),
                   _row_time_ms(o))
            if key in seen:
                continue
            seen.add(key)
            matched.append(o)
        if not matched:
            return None
        verdicts = [_classify_order_row(o, stake) for o in matched]
        states = {v[0] for v in verdicts}
        if "filled" in states and "failed" in states:
            return {"state": "pending", "filled_usdt": None,
                    "status": ",".join(
                        sorted({v[2] for v in verdicts})),
                    "detail": "conflicting order rows; not guessing"}
        if "filled" in states:
            filled_vals = [v[1] for v in verdicts
                           if v[0] == "filled" and v[1] is not None]
            return {"state": "filled",
                    "filled_usdt": (max(filled_vals)
                                    if filled_vals else None),
                    "status": next(v[2] for v in verdicts
                                   if v[0] == "filled"),
                    "detail": "fill verified in order history/list"}
        if states == {"failed"}:
            return {"state": "failed", "filled_usdt": 0.0,
                    "status": verdicts[0][2],
                    "detail": "order terminal failed in history/list"}
        return {"state": "pending", "filled_usdt": None,
                "status": ",".join(sorted({v[2] for v in verdicts})),
                "detail": "order still pending in history/list"}

    # History first (all statuses); active list only if history
    # has no decisive match, keeping the entry tick fast.
    fetch("/sapi/v1/w3w/wallet/prediction/order/history",
          {"walletAddress": wallet["walletAddress"],
           "offset": 0, "limit": 50})
    verdict = evaluate()
    if verdict is None or verdict["state"] == "pending":
        fetch("/sapi/v1/w3w/wallet/prediction/order/list",
              {"walletAddress": wallet["walletAddress"],
               "limit": 50})
        verdict = evaluate() or verdict
    if verdict is None:
        detail = "order not found in history/list yet"
        if errors:
            detail += "; " + "; ".join(errors)
        return {"state": "pending", "filled_usdt": None,
                "status": "", "detail": detail}
    return verdict


# --- Past Markets authoritative outcomes (Sifat 2026-12-17) ---
# Binance app "Past Markets" shows settled Up/Down results.
# Confirmed 2026-12-18 from Binance docs: the winner is returned
# ONLY by market/detail after resolution (outcomes[].winner,
# status RESOLVED) — list/search never carried it, which is why
# feed_source was always spot-fallback. So: remember the current
# + next candle market topic ids while they are OPEN (discovery
# in past_candles + every quote/price lookup), then after candle
# close fetch detail and read the winner. Settled results are
# cached; detail delay retries throttled; missing winner falls
# back to spot/Yahoo. Only an unambiguous explicit winner +
# exact candle window is accepted, never guessed.
_WINNER_KEYS = ("winningOutcome", "winnerOutcome", "finalOutcome",
                "resolvedOutcome", "winningOutcomeName", "result",
                "outcome", "winner")


def _direction_of(value):
    s = str(value or "").strip().lower()
    if s in ("up", "green", "yes") or s.startswith("up "):
        return "UP"
    if s in ("down", "red", "no") or s.startswith("down "):
        return "DOWN"
    return None


def _winning_direction(topic, market):
    for src in (market, topic):
        for key in _WINNER_KEYS:
            d = _direction_of(src.get(key))
            if d:
                return d
        win_id = src.get("winningOutcomeId") or src.get("winnerId")
        outcomes = src.get("outcomes") or src.get("outcomeList") or []
        winners = []
        for o in outcomes:
            if not isinstance(o, dict):
                continue
            name = o.get("name") or o.get("outcomeName") or o.get("title")
            d = _direction_of(name)
            if not d:
                continue
            flag = (o.get("isWinner") or o.get("winner")
                    or o.get("won") or o.get("isWinning"))
            status = str(o.get("status") or "").upper()
            price = _norm_price(o.get("price") or o.get("lastPrice")
                                or o.get("probability"))
            oid = o.get("outcomeId") or o.get("id") or o.get("tokenId")
            if flag is True or status in ("WINNER", "WON", "WINNING") \
                    or (win_id and str(oid) == str(win_id)) \
                    or (price is not None and price >= 0.99):
                winners.append(d)
        if len(set(winners)) == 1:
            return winners[0]
    return None


def past_candles_from_topics(topics, cfg, now_ms):
    """Settled Up/Down markets -> authoritative closed candles.

    Pure/tested with mocked payloads. Colour: Up=green, Down=red.
    Conflicting duplicates for one window are dropped, never guessed.
    """
    tf_ms = cfg["tf_sec"] * 1000
    found, conflicts = {}, set()
    for topic in topics or []:
        if not isinstance(topic, dict):
            continue
        for t, m in _iter_markets(topic):
            title = _title_of(t, m)
            low = title.lower()
            if "up or down" not in low and "up/down" not in low:
                continue
            if not any(_re.search(rf"\b{_re.escape(name)}\b", low)
                       for name in cfg["title_names"]):
                continue
            status = str(m.get("tradingStatus")
                         or t.get("tradingStatus") or "").upper()
            if status == "OPEN":
                continue  # not settled yet
            # Window: fields first, title parse anchored near now.
            start, end = _window_of(t, m, title, now_ms)
            if end is None or end > now_ms:
                continue
            if start is None:
                start = end - tf_ms
            if abs((end - start) - tf_ms) > 60_000:
                continue
            start = end - tf_ms
            if start % tf_ms:
                continue  # not aligned to a candle boundary
            direction = _winning_direction(t, m)
            if not direction:
                continue
            colour = "green" if direction == "UP" else "red"
            if start in found and found[start]["colour"] != colour:
                conflicts.add(start)
                continue
            found[start] = {"start_ms": start, "colour": colour,
                            "open_px": 0.0, "close_px": 0.0,
                            "source": "binance-past"}
    return [found[k] for k in sorted(found) if k not in conflicts]


def _explicit_winning_direction(topic, market):
    """Winner from EXPLICIT fields only (detail payload).

    outcomes[].winner / isWinner / won, winningOutcome string, or
    winnerId. No price heuristic: a 0.99 price before resolution
    is not a settled result.
    """
    for src in (market, topic):
        if not isinstance(src, dict):
            continue
        for key in ("winningOutcome", "winnerOutcome",
                    "finalOutcome", "resolvedOutcome",
                    "winningOutcomeName"):
            d = _direction_of(src.get(key))
            if d:
                return d
        win_id = src.get("winningOutcomeId") or src.get("winnerId")
        outcomes = src.get("outcomes") or src.get("outcomeList") \
            or []
        winners = []
        for o in outcomes:
            if not isinstance(o, dict):
                continue
            name = o.get("name") or o.get("outcomeName") \
                or o.get("title") or o.get("label")
            d = _direction_of(name)
            if not d:
                continue
            flag = None
            for key in ("winner", "isWinner", "won", "isWinning"):
                if key in o:
                    flag = o[key]
                    break
            oid = o.get("outcomeId") or o.get("id") \
                or o.get("tokenId")
            if flag is True or str(flag).lower() == "true" \
                    or (win_id and oid
                        and str(oid) == str(win_id)):
                winners.append(d)
        if len(set(winners)) == 1:
            return winners[0]
        if len(set(winners)) > 1:
            return None  # conflicting explicit winners: never guess
    return None


def detail_winner_candle(rows, cfg, start_ms, market_id=None):
    """Settled candle from market/detail rows, or None. Pure.

    The topic was tracked by exact window while OPEN, so a single
    explicit-winner Up/Down market in its detail is that candle;
    with several markets, market_id / exact structured-or-title
    window must single one out. Conflicts -> None (spot fallback).
    """
    tf_ms = cfg["tf_sec"] * 1000
    end_ms = start_ms + tf_ms
    found, conflicts = {}, set()
    markets = []
    for row in rows or []:
        if isinstance(row, dict):
            markets.extend(_iter_markets(row))
    for t, m in markets:
        title = _title_of(t, m)
        low = title.lower()
        if not _is_updown(t, m, low):
            continue
        if not _asset_matches(t, m, cfg, low):
            continue
        direction = _explicit_winning_direction(t, m)
        if not direction:
            continue
        # Window check: structured fields first, title fallback.
        # No window info at all is OK only via tracked topic id +
        # single-market rule below.
        windows = _window_candidates(t, m, title, end_ms)
        window_ok = any(
            end is not None and abs(end - end_ms) <= 10_000
            for _s, end in windows)
        has_window = any(end is not None for _s, end in windows)
        if has_window and not window_ok:
            continue
        if market_id and _market_id(t, m) \
                and str(_market_id(t, m)) != str(market_id):
            continue
        colour = "green" if direction == "UP" else "red"
        key = _market_id(t, m) or title
        if key in found and found[key] != colour:
            conflicts.add(key)
        found[key] = colour
    colours = {c for k, c in found.items() if k not in conflicts}
    if len(colours) != 1:
        return None
    return {"start_ms": start_ms, "colour": colours.pop(),
            "open_px": 0.0, "close_px": 0.0,
            "source": "binance-past"}


# Detail retry cadence: resolution can lag candle close; poll the
# tracked topic at most every 15s, give up after max(30min, 3x tf)
# (spot colour already fed by then; engine correction handles a
# late authoritative colour for run counting).
PAST_DETAIL_RETRY_MS = 15_000
PAST_DISCOVERY_RETRY_MS = 20_000


def _past_state(self):
    state = getattr(self, "_past_markets_state", None)
    if state is None:
        state = self._past_markets_state = {
            "tracked": {},    # (asset, tf, start) -> topic record
            "settled": {},    # (asset, tf, start) -> candle
            "discovery": {},  # (asset, tf, start) -> last try ms
        }
    return state


def _remember_market(self, cfg, topic, start_ms, market=None):
    """Track an OPEN candle market id for post-close detail read."""
    tid = _topic_id(topic)
    if not tid:
        return
    state = _past_state(self)
    key = (cfg["asset"], cfg["tf_sec"], int(start_ms))
    if key in state["settled"]:
        return
    rec = state["tracked"].get(key)
    if rec and rec["topic_id"] != tid:
        # Two topics claim one candle: ambiguous, drop tracking
        # rather than guess which settles the candle.
        state["tracked"].pop(key, None)
        state["discovery"][key] = -1  # do not rediscover
        return
    tokens = {}
    for direction in ("UP", "DOWN"):
        tok = _outcome_token(market or {}, direction) \
            or _outcome_token(topic, direction)
        if tok:
            tokens[direction] = tok
    if rec is None:
        state["tracked"][key] = {
            "topic_id": tid,
            "market_id": _market_id(topic, market or {}),
            "tokens": tokens,
            "title": _title_of(topic, market or {}),
            "end_ms": int(start_ms) + cfg["tf_sec"] * 1000,
            "last_try_ms": 0, "attempts": 0}
    elif tokens:
        rec.setdefault("tokens", {}).update(tokens)


def _cached_candidate_token(self, cfg, direction, candle_end_ms):
    """Prefetched next/current candle token, or None.

    Past-market discovery remembers current+next markets before
    candle close, so advance/entry quote can skip the full
    topic scan. Token identity is stable per market; quote
    sanity still validates every quote before any order.
    """
    state = getattr(self, "_past_markets_state", None)
    if not state:
        return None, None
    key = (cfg["asset"], cfg["tf_sec"],
           candle_end_ms - cfg["tf_sec"] * 1000)
    rec = state["tracked"].get(key)
    if rec:
        token = (rec.get("tokens") or {}).get(direction)
        if token:
            return token, rec
    return None, None


def _topics_for_cfg(self, cfg, topics):
    """Asset Up/Down topics only, cached per topics snapshot.

    Topic lists carry ~2k markets; scanning all of them per pair
    per tick was the main tick cost. Prefilter once per asset
    per snapshot (identity-keyed, topics refresh every 8s).
    """
    cache = getattr(self, "_asset_topics_cache", None)
    if cache is None:
        cache = self._asset_topics_cache = {}
    key = (id(topics), cfg["asset"])
    hit = cache.get(key)
    if hit is not None:
        return hit
    out = []
    for topic in topics or []:
        if not isinstance(topic, dict):
            continue
        for t, m in _iter_markets(topic):
            title = _title_of(t, m)
            low = title.lower()
            if _is_updown(t, m, low) \
                    and _asset_matches(t, m, cfg, low):
                out.append(topic)
                break
    if len(cache) > 8:
        cache.clear()
    cache[key] = out
    return out


def past_candles(self, cfg, now_ms):
    """Authoritative settled candles for one pair config (may be []).

    1) List-scan settled topics (bonus, if ever present).
    2) Discover + remember current/next/previous candle markets
       while OPEN (structured window first).
    3) After close, fetch market/detail for tracked topics and
       read outcomes[].winner; cache settled, retry on delay.
    Missing winner -> [] for that candle, engine uses spot.
    Detail errors never raise (fallback), they are recorded in
    self.last_past_reason for diagnosis.
    """
    state = _past_state(self)
    asset, tf_sec = cfg["asset"], cfg["tf_sec"]
    tf_ms = tf_sec * 1000
    topics = _topics_for_cfg(
        self, cfg, self._market_topics(asset))
    scan_cache = getattr(self, "_past_scan_cache", None)
    if scan_cache is None:
        scan_cache = self._past_scan_cache = {}
    scan_key = (id(topics), asset, tf_sec)
    scanned = scan_cache.get(scan_key)
    if scanned is None:
        scanned = past_candles_from_topics(topics, cfg, now_ms)
        if len(scan_cache) > 8:
            scan_cache.clear()
        scan_cache[scan_key] = scanned
    for candle in scanned:
        key = (asset, tf_sec, candle["start_ms"])
        old = state["settled"].get(key)
        if old is None:
            state["settled"][key] = candle
            state["tracked"].pop(key, None)
    # Discover current + next (+ previous, still OPEN briefly
    # after close on a restart) candle markets.
    current_start = now_ms - (now_ms % tf_ms)
    for start in (current_start - tf_ms, current_start,
                  current_start + tf_ms):
        key = (asset, tf_sec, start)
        if key in state["tracked"] or key in state["settled"]:
            continue
        last = state["discovery"].get(key, 0)
        # Next-candle market: prefetch early + retry every 5s so
        # the advance entry has the token cached before close.
        retry_ms = 5_000 if start > current_start \
            else PAST_DISCOVERY_RETRY_MS
        if last == -1 or now_ms - last < retry_ms:
            continue
        state["discovery"][key] = now_ms
        candidates, _dbg = find_market_candidates(
            topics, cfg, "UP", start + tf_ms)
        topic_ids = {_topic_id(t) for t, _m, _tok in candidates}
        topic_ids.discard(None)
        if len(candidates) == 1 and len(topic_ids) == 1:
            t, m, _tok = candidates[0]
            _remember_market(self, cfg, t, start, market=m)
        elif start > current_start and start - now_ms <= 180_000:
            # Next absent from list/search: current detail timeline
            try:
                discover_next_from_detail(self, cfg, start)
            except Exception as e:
                self.last_past_reason = f"detail-next: {e}"[:160]
    # Fetch detail for tracked candles that have closed.
    due = [(key, rec) for key, rec in list(state["tracked"].items())
           if key[0] == asset and key[1] == tf_sec
           and rec["end_ms"] <= now_ms]
    for key, rec in sorted(due, key=lambda kv: kv[0][2])[-4:]:
        give_up = rec["end_ms"] + max(1_800_000, 3 * tf_ms)
        if now_ms > give_up:
            state["tracked"].pop(key, None)
            continue
        if now_ms - rec["last_try_ms"] < PAST_DETAIL_RETRY_MS \
                and rec["attempts"]:
            continue
        rec["last_try_ms"] = now_ms
        rec["attempts"] += 1
        try:
            rows = _detail_rows(self, rec["topic_id"])
        except Exception as e:
            self.last_past_reason = f"detail {asset}: {e}"[:160]
            continue
        candle = detail_winner_candle(
            rows, cfg, key[2], market_id=rec.get("market_id"))
        if candle:
            state["settled"][key] = candle
            state["tracked"].pop(key, None)
        else:
            self.last_past_reason = (
                f"detail {asset} tf{tf_sec} no winner yet "
                f"(attempt {rec['attempts']})")
    # Prune: keep the newest 64 settled per asset/tf.
    mine = sorted(k for k in state["settled"]
                  if k[0] == asset and k[1] == tf_sec)
    for key in mine[:-64]:
        state["settled"].pop(key, None)
    return [dict(state["settled"][k]) for k in mine[-32:]]


def order_history(self, limit=50):
    wallet = self._wallet_info()
    return self._signed_get(
        "/sapi/v1/w3w/wallet/prediction/order/history",
        {"walletAddress": wallet["walletAddress"], "limit": limit})


BinancePredictionClient._signed_request = _signed_request
BinancePredictionClient._wallet_info = _wallet_info
BinancePredictionClient._market_topics = _market_topics
BinancePredictionClient._detail_markets = _detail_markets
BinancePredictionClient.quote_for = quote_for
BinancePredictionClient.outcome_price_for = outcome_price_for
BinancePredictionClient.certainty_payout = certainty_payout
BinancePredictionClient.place_market_order = place_market_order
BinancePredictionClient.verify_order_fill = verify_order_fill
BinancePredictionClient.order_history = order_history
BinancePredictionClient.past_candles = past_candles


# ---------- wallet balance + open orders (read-only, defensive) ----------
_BALANCE_KEYS = ("availableBalance", "available", "free", "balance",
                 "usdtBalance", "availableUsdt", "cashBalance")
_TOTAL_KEYS = ("totalBalance", "total", "equity", "totalEquity",
               "walletBalance", "netAsset")


def _first_dec(d, keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) is not None:
            v = _dec(d.get(k))
            return v
    return None


def normalize_wallet(w):
    """Balance fields from one wallet/list entry (names unverified).

    Accepts flat balance fields or an assets[]/balances[] list with a
    USDT entry. Returns available/total as Decimal or None when the
    response carries no balance field at all (never invents a number).
    """
    if not isinstance(w, dict):
        return {"available": None, "total": None, "currency": "USDT"}
    available = _first_dec(w, _BALANCE_KEYS)
    total = _first_dec(w, _TOTAL_KEYS)
    for key in ("assets", "balances", "assetList", "tokens"):
        rows = w.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            asset = str(row.get("asset") or row.get("symbol")
                        or row.get("currency") or "").upper()
            if asset not in ("USDT", "USD", ""):
                continue
            if available is None:
                available = _first_dec(row, _BALANCE_KEYS + ("amount",))
            if total is None:
                total = _first_dec(row, _TOTAL_KEYS)
            if available is not None:
                break
    if total is None:
        total = available
    return {"available": available, "total": total, "currency": "USDT"}


def normalize_open_order(o):
    """One active-order / open-position row, defensive field aliases."""
    if not isinstance(o, dict):
        return None
    title = (o.get("marketTopicTitle") or o.get("marketTitle")
             or o.get("title") or o.get("market") or "Open position")
    outcome = (o.get("outcomeName") or o.get("outcome")
               or o.get("side") or "")
    cost = _first_dec(o, ("totalCost", "cost", "amountIn", "amount",
                          "stake", "filledAmount"))
    value = _first_dec(o, ("currentValue", "value", "claimAmount",
                           "estimatedValue", "markValue"))
    pnl = _first_dec(o, ("unrealizedPnl", "pnl", "profit"))
    if pnl is None and cost is not None and value is not None:
        pnl = value - cost
    return {"title": str(title), "outcome": str(outcome),
            "cost": cost, "value": value, "pnl": pnl,
            "status": str(o.get("status") or o.get("orderStatus")
                          or "OPEN")}


def _wallet_summary(self):
    """Prediction wallet balance + open orders (active orders list).

    Balance comes from wallet/list fields when present; open rows
    from order/list (active orders). Either part failing is reported
    in "errors" instead of raising, so the app can still show the
    other part. No verified open-position endpoint exists in the
    docs we have, so active orders are labelled as such upstream.
    """
    out = {"available": None, "total": None, "currency": "USDT",
           "open": [], "errors": []}
    try:
        data = self._signed_get(
            "/sapi/v1/w3w/wallet/prediction/wallet/list")
        wallets = []
        if isinstance(data, dict):
            wallets = data.get("wallets") or data.get("data") or []
        elif isinstance(data, list):
            wallets = data
        for w in wallets:
            if isinstance(w, dict) and (w.get("walletAddress")
                                        or w.get("address")):
                out.update(normalize_wallet(w))
                break
    except Exception as e:
        out["errors"].append(f"balance: {e}")
    try:
        wallet = self._wallet_info()
        data = self._signed_get(
            "/sapi/v1/w3w/wallet/prediction/order/list",
            {"walletAddress": wallet["walletAddress"], "limit": 50})
        rows = []
        if isinstance(data, dict):
            rows = (data.get("orders") or data.get("data")
                    or data.get("positions") or [])
        elif isinstance(data, list):
            rows = data
        out["open"] = [r for r in (normalize_open_order(o) for o in rows)
                       if r]
    except Exception as e:
        out["errors"].append(f"open orders: {e}")
    return out


BinancePredictionClient.wallet_summary = _wallet_summary
