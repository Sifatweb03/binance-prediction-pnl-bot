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
- Whether settled-history includes profit from positions sold BEFORE
  settlement. If Binance only lists resolved positions, early-sell
  profit may be missing. First live run must be compared with the app.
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
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

import requests

BASE_URL = os.environ.get("BINANCE_BASE_URL", "https://api.binance.com")


class BinanceError(Exception):
    pass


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
            url, headers={"X-MBX-APIKEY": self.api_key}, timeout=20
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
        """All settled positions, paged 100 at a time."""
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
        return [normalize_position(p) for p in out]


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
        "outcome": str(p.get("outcomeName") or p.get("finalOutcome") or ""),
        "pnl": _dec(pnl_raw),
        "cost": _dec(p.get("totalCost")),
        "claim": _dec(p.get("claimAmount")),
        "is_winner": bool(p.get("isWinner")),
        "settled_ms": int(settled) if str(settled).isdigit() else 0,
    }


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
                            timeout=20)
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


def _market_topics(self):
    topics, offset = [], 0
    for _ in range(10):
        data = self._signed_get(
            "/sapi/v1/w3w/wallet/prediction/market/list",
            {"l1Category": "crypto", "offset": offset, "limit": 100})
        batch = []
        if isinstance(data, dict):
            batch = (data.get("marketTopics") or data.get("topics")
                     or data.get("data") or [])
        elif isinstance(data, list):
            batch = data
        topics.extend(batch)
        offset += len(batch)
        if not batch or not (isinstance(data, dict) and data.get("hasMore")):
            break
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
    return str(market.get("title") or market.get("marketTitle")
               or topic.get("title") or topic.get("marketTopicTitle")
               or topic.get("name") or "")


def _end_ms_of(topic, market):
    for src in (market, topic):
        for key in ("endTime", "endDate", "closeTime", "expiryTime",
                    "endTimestamp", "resolveTime"):
            v = src.get(key)
            if v:
                try:
                    v = int(float(v))
                except (TypeError, ValueError):
                    continue
                return v if v > 10 ** 12 else v * 1000
    return None


def _start_ms_of(topic, market):
    for src in (market, topic):
        for key in ("startTime", "startDate", "openTime", "startTimestamp"):
            v = src.get(key)
            if v:
                try:
                    v = int(float(v))
                except (TypeError, ValueError):
                    continue
                return v if v > 10 ** 12 else v * 1000
    return None


def _duration_ok(topic, market, title, tf_sec):
    """Market duration must match the pair timeframe when knowable.

    Needed because e.g. a BTC 5m market and a BTC 15m market can end
    at the same time; end-time matching alone would be ambiguous.
    Sources, in order: start/end fields, an explicit "15 minute" /
    "1 hour" phrase, or a clock range in the title
    ("1:15AM-1:20AM"). If none is available, return True and let the
    exactly-one-candidate rule protect us (skip on ambiguity).
    """
    start, end = _start_ms_of(topic, market), _end_ms_of(topic, market)
    if start and end and end > start:
        return abs((end - start) / 1000 - tf_sec) <= 120
    m = _re.search(r"\b(\d+)\s*(m|min|mins|minute|minutes|h|hr|hour|hours)\b",
                   title)
    if m:
        secs = int(m.group(1)) * (3600 if m.group(2).startswith("h") else 60)
        return secs == tf_sec
    m = _re.search(r"(\d{1,2}):(\d{2})\s*(am|pm)?\s*[-–]\s*"
                   r"(\d{1,2}):(\d{2})\s*(am|pm)", title)
    if m:
        def mins(h, mi, ap):
            h = int(h) % 12 + (12 if ap == "pm" else 0)
            return h * 60 + int(mi)
        a = mins(m.group(1), m.group(2), m.group(3) or m.group(6))
        b = mins(m.group(4), m.group(5), m.group(6))
        diff = (b - a) % (24 * 60)
        if diff:
            return diff * 60 == tf_sec
    return True


def _outcome_token(market, direction):
    outcomes = market.get("outcomes") or []
    want = direction.lower()  # up / down
    matches = []
    for o in outcomes:
        if not isinstance(o, dict):
            continue
        name = str(o.get("name") or o.get("outcomeName")
                   or o.get("title") or "").strip().lower()
        token = o.get("tokenId") or o.get("onChainId") or o.get("id")
        if name == want and token:
            matches.append(str(token))
    return matches[0] if len(matches) == 1 else None


def quote_for(self, pair_key, direction, stake_usdt, candle_end_ms):
    """Find the exact market + quote. None = skip (never guess)."""
    from auto_trade import PAIRS
    cfg = PAIRS[pair_key]
    candidates = []
    for topic in self._market_topics():
        if not isinstance(topic, dict):
            continue
        for t, m in _iter_markets(topic):
            title = _title_of(t, m).lower()
            if "up or down" not in title and "up/down" not in title:
                continue
            if not any(_re.search(rf"\b{name}\b", title)
                       for name in cfg["title_names"]):
                continue
            if str(m.get("tradingStatus") or "").upper() != "OPEN":
                continue
            end_ms = _end_ms_of(t, m)
            if end_ms is None or abs(end_ms - candle_end_ms) > 120_000:
                continue  # must be THIS candle's market
            if not _duration_ok(t, m, title, cfg["tf_sec"]):
                continue  # same asset+end, wrong timeframe (5m vs 15m)
            token = _outcome_token(m, direction)
            if token:
                candidates.append((t, m, token))
    if len(candidates) != 1:
        print(f"market mapping {pair_key} {direction}: "
              f"{len(candidates)} candidates, skipping")
        return None
    topic, market, token = candidates[0]
    wallet = self._wallet_info()
    data = self._signed_request(
        "POST", "/sapi/v1/w3w/wallet/prediction/trade/get-quote",
        {"walletAddress": wallet["walletAddress"], "tokenId": token,
         "side": "BUY", "orderType": "MARKET",
         "amountIn": str(int(round(stake_usdt * _WEI))),
         "slippageBps": 100, "chainId": "56"})
    if not isinstance(data, dict) or not data.get("quoteId"):
        raise BinanceError(f"get-quote returned no quoteId: {data!r:.200}")
    amount_in = _dec(data.get("amountIn")) / _WEI
    amount_out = _dec(data.get("amountOut")) / _WEI
    fee_shares = _dec(data.get("feeAmount")) / _WEI
    if amount_in <= 0 or amount_out <= 0:
        raise BinanceError("get-quote amounts missing; refusing to trade")
    # Effective payout multiple after share-denominated BUY fee.
    payout = float((amount_out - fee_shares) / amount_in)
    return {"quote_id": str(data["quoteId"]), "token_id": token,
            "payout": payout, "average_price": data.get("averagePrice"),
            "market_title": _title_of(topic, market),
            "wallet": wallet, "raw": data}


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


def order_history(self, limit=50):
    wallet = self._wallet_info()
    return self._signed_get(
        "/sapi/v1/w3w/wallet/prediction/order/history",
        {"walletAddress": wallet["walletAddress"], "limit": limit})


BinancePredictionClient._signed_request = _signed_request
BinancePredictionClient._wallet_info = _wallet_info
BinancePredictionClient._market_topics = _market_topics
BinancePredictionClient.quote_for = quote_for
BinancePredictionClient.place_market_order = place_market_order
BinancePredictionClient.order_history = order_history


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
