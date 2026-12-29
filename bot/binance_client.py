"""Minimal Binance USDⓈ-M futures REST client (signed with HMAC-SHA256).

Only the calls the bot needs. Works against live or demo depending on base_url.
"""

import hashlib
import hmac
import logging
import time
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import urlencode

import requests

log = logging.getLogger(__name__)


class BinanceError(Exception):
    def __init__(self, message: str, status: int = 0, retry_after: int = 0, code: int = 0):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.code = code        # Binance's own error number


def is_temporary(error: Exception) -> bool:
    """Whether trying again later could work: a network problem, a limit or an outage."""
    if isinstance(error, BinanceError):
        return error.status in (408, 418, 429) or error.status >= 500
    return isinstance(error, requests.RequestException)


def outcome_unknown(error: Exception) -> bool:
    """Whether Binance may have carried out the order that got this error."""
    if isinstance(error, BinanceError):
        return error.code != THROTTLED and (error.status == 408 or error.status >= 500)
    return isinstance(error, requests.RequestException)


@dataclass(frozen=True)
class Position:
    quantity: float    # signed: >0 long, <0 short
    entry: float
    mark: float


ATTEMPTS = 4
MAX_WAIT_S = 60         # give up on a request that would have to wait longer than this
RECV_WINDOW_MS = 5000   # Binance refuses a request that takes longer than this to arrive
FUNDING_PAGE = 200      # larger pages have a five times lower request limit
# Binance error numbers
THROTTLED = -1008       # overloaded; the order was not carried out
BAD_TIMESTAMP = -1021


class FuturesClient:
    def __init__(self, base_url: str, api_key: str = "", api_secret: str = ""):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_secret = api_secret.encode()
        self.session = requests.Session()
        if api_key:
            self.session.headers["X-MBX-APIKEY"] = api_key
        self.time_offset_ms = 0
        self.banned_until = 0.0

    # ---------- plumbing ----------
    def _request(self, method: str, path: str, params=None, signed=False):
        """Send a request. Reads are retried after a network problem or an outage.

        Orders are only sent again when Binance refused them because of a request limit
        or a wrong clock. After anything else, such as a lost reply, the order may have
        been carried out."""
        for attempt in range(1, ATTEMPTS + 1):
            try:
                return self._send(method, path, params, signed)
            except (BinanceError, requests.RequestException) as e:
                status, code = getattr(e, "status", 0), getattr(e, "code", 0)
                wait = max(getattr(e, "retry_after", 0), 2 ** attempt)
                if attempt == ATTEMPTS or status == 418 or wait > MAX_WAIT_S:
                    raise
                if signed and code == BAD_TIMESTAMP:
                    self.sync_time()    # this computer's clock was changed
                    continue
                if status != 429 and not (method == "GET" and is_temporary(e)):
                    raise
            time.sleep(wait)

    def _send(self, method: str, path: str, params, signed: bool):
        # Requests sent during a ban make it longer.
        ban = self.banned_until - time.monotonic()
        if ban > 0:
            raise BinanceError(f"Binance has blocked this address for another {ban:.0f} s", 418)
        params = dict(params or {})
        if signed:
            params["timestamp"] = int(time.time() * 1000) + self.time_offset_ms
            params["recvWindow"] = RECV_WINDOW_MS
            query = urlencode(params)
            sig = hmac.new(self.api_secret, query.encode(), hashlib.sha256).hexdigest()
            query += f"&signature={sig}"
        else:
            query = urlencode(params)
        url = f"{self.base_url}{path}"
        if query:
            url += f"?{query}"
        resp = self.session.request(method, url, timeout=10)
        try:
            data = resp.json()
        except ValueError:
            data = resp.text
        if resp.status_code >= 400:
            retry_after = int(resp.headers.get("Retry-After", 0))
            if resp.status_code == 418:
                self.banned_until = time.monotonic() + (retry_after or 120)
            code = data.get("code", 0) if isinstance(data, dict) else 0
            raise BinanceError(f"{method} {path} -> {resp.status_code}: {data}",
                               resp.status_code, retry_after, code)
        return data

    def server_time(self) -> int:
        return self._request("GET", "/fapi/v1/time")["serverTime"]

    def sync_time(self) -> None:
        server = self.server_time()
        self.time_offset_ms = server - int(time.time() * 1000)
        log.info("Clock offset vs Binance: %d ms", self.time_offset_ms)

    # ---------- market data (public) ----------
    def klines(self, symbol: str, interval: str, limit: int = 500,
               start_ms: int | None = None, end_ms: int | None = None) -> list:
        params = {"symbol": symbol, "interval": interval, "limit": limit}
        if start_ms is not None:
            params["startTime"] = start_ms
        if end_ms is not None:
            params["endTime"] = end_ms
        return self._request("GET", "/fapi/v1/klines", params)

    def closes(self, symbol: str, interval: str, limit: int) -> list[float]:
        return [float(k[4]) for k in self.klines(symbol, interval, limit)]

    def candles(self, symbol: str, interval: str, limit: int):
        """[(open_ms, high, low, close)] oldest first; the last may still be open."""
        return [(int(k[0]), float(k[2]), float(k[3]), float(k[4]))
                for k in self.klines(symbol, interval, limit)]

    def exchange_info(self) -> dict:
        return self._request("GET", "/fapi/v1/exchangeInfo")

    def mark_prices(self) -> dict[str, float]:
        rows = self._request("GET", "/fapi/v1/premiumIndex")
        return {r["symbol"]: float(r["markPrice"]) for r in rows}

    def funding_history(self, symbol: str, start_ms: int,
                        limit: int = FUNDING_PAGE) -> list:
        return self._request("GET", "/fapi/v1/fundingRate",
                             {"symbol": symbol, "startTime": start_ms, "limit": limit})

    # ---------- account (signed) ----------
    def positions(self) -> dict[str, Position]:
        """Every open position (one-way mode)."""
        rows = self._request("GET", "/fapi/v3/positionRisk", signed=True)
        return {r["symbol"]: Position(float(r["positionAmt"]), float(r["entryPrice"]),
                                      float(r["markPrice"]))
                for r in rows if float(r["positionAmt"]) != 0}

    def stop_orders(self) -> list[dict]:
        """Every open conditional order on the account."""
        return self._request("GET", "/fapi/v1/openAlgoOrders", signed=True)

    def place_close_stop(self, symbol: str, side: str, trigger: str, client_id: str):
        """A stop, held by Binance, that closes the whole position at the trigger."""
        return self._request("POST", "/fapi/v1/algoOrder", {
            "algoType": "CONDITIONAL", "symbol": symbol, "side": side,
            "type": "STOP_MARKET", "triggerPrice": trigger, "closePosition": "true",
            "workingType": "MARK_PRICE", "clientAlgoId": client_id}, signed=True)

    def cancel_stop(self, algo_id: int):
        return self._request("DELETE", "/fapi/v1/algoOrder", {"algoId": algo_id}, signed=True)

    def account(self) -> dict:
        return self._request("GET", "/fapi/v3/account", signed=True)

    def hedge_mode(self) -> bool:
        data = self._request("GET", "/fapi/v1/positionSide/dual", signed=True)
        return bool(data["dualSidePosition"])

    def balance(self) -> list:
        return self._request("GET", "/fapi/v3/balance", signed=True)

    def set_leverage(self, symbol: str, leverage: int):
        return self._request("POST", "/fapi/v1/leverage",
                             {"symbol": symbol, "leverage": leverage}, signed=True)

    def max_leverage(self, symbol: str) -> int:
        """Highest leverage allowed for the symbol (bracket 1's initialLeverage)."""
        data = self._request("GET", "/fapi/v1/leverageBracket",
                             {"symbol": symbol}, signed=True)
        if isinstance(data, dict):
            data = [data]
        for row in data:
            if row.get("symbol") == symbol:
                return max(int(b["initialLeverage"]) for b in row["brackets"])
        raise BinanceError(f"No leverage brackets returned for {symbol}")

    def position_amount(self, symbol: str) -> float:
        """Signed position size: >0 long, <0 short, 0 flat (one-way mode)."""
        # v3 only lists symbols with a position or open orders; empty means flat.
        rows = self._request("GET", "/fapi/v3/positionRisk",
                             {"symbol": symbol}, signed=True)
        return sum(float(r["positionAmt"]) for r in rows)

    def market_order(self, symbol: str, side: str, quantity: float,
                     reduce_only: bool = False):
        params = {"symbol": symbol, "side": side, "type": "MARKET",
                  "quantity": f"{Decimal(str(quantity)).normalize():f}",
                  "newOrderRespType": "RESULT"}     # reply once it is filled
        if reduce_only:
            params["reduceOnly"] = "true"
        return self._request("POST", "/fapi/v1/order", params, signed=True)
