"""A stand-in for Binance's futures API, strict enough to rehearse a demo run against.

It answers the bot's real HTTP requests (see `install`), so signing, parameters, retries
and error handling are all exercised. The rules come from Binance's own documentation and
its Python connector (December 2026), not from what the bot sends: signatures, the
5-second timestamp window, order sizes, margin, request limits and error codes. Anything
the documentation does not list is refused, so a wrong request shows up as a failure.

Time is simulated too. `time.sleep` in the bot moves the clock forward at once.
"""

import datetime as dt
import hashlib
import hmac
import json
import re
import threading
from collections import deque
from decimal import ROUND_DOWN, Decimal
from urllib.parse import parse_qsl, unquote, urlsplit

import numpy as np
import pandas as pd
import requests

KEY, SECRET = "demo-key", "demo-secret"
DEMO, LIVE = "demo-fapi.binance.com", "fapi.binance.com"
DAY_MS = 86_400_000
FEE = Decimal("0.0005")
CLIENT_ID = re.compile(r"^[.A-Z:/a-z0-9_-]{1,36}$")

# Allowed parameters per request, from the documentation. * marks the required ones.
SIGNED = "timestamp* recvWindow signature*"
PARAMETERS = {
    "GET /fapi/v1/time": "",
    "GET /fapi/v1/exchangeInfo": "",
    "GET /fapi/v1/klines": "symbol* interval* startTime endTime limit",
    "GET /fapi/v1/premiumIndex": "symbol",
    "GET /fapi/v1/fundingRate": "symbol startTime endTime limit",
    "GET /fapi/v3/positionRisk": f"symbol {SIGNED}",
    "GET /fapi/v3/account": SIGNED,
    "GET /fapi/v1/positionSide/dual": SIGNED,
    "GET /fapi/v1/openAlgoOrders": f"algoType symbol algoId {SIGNED}",
    "GET /fapi/v1/order": f"symbol* orderId origClientOrderId {SIGNED}",
    "POST /fapi/v1/leverage": f"symbol* leverage* {SIGNED}",
    "POST /fapi/v1/order": "symbol* side* type* positionSide timeInForce reduceOnly quantity "
                           f"price newClientOrderId newOrderRespType {SIGNED}",
    "POST /fapi/v1/algoOrder": "algoType* symbol* side* type* positionSide quantity price "
                               "triggerPrice workingType closePosition priceProtect reduceOnly "
                               f"clientAlgoId newOrderRespType {SIGNED}",
    "DELETE /fapi/v1/algoOrder": f"algoId clientAlgoId {SIGNED}",
}


class Refused(Exception):
    def __init__(self, code: int, message: str, status: int = 400, headers=None):
        self.code, self.message, self.status = code, message, status
        self.headers = headers or {}


class Clock:
    """Takes the place of the `time` module inside the bot."""

    def __init__(self, now: str):
        self.now = pd.Timestamp(now, tz="UTC").timestamp()
        self.error = 0.0        # how far this computer's clock is from Binance's
        self.lock = threading.Lock()

    def sleep(self, seconds):
        with self.lock:
            self.now += seconds

    def time(self):
        return self.now + self.error

    def time_ns(self):
        return int(self.time() * 1e9)

    def monotonic(self):
        return self.now

    def utc_now(self):
        return dt.datetime.fromtimestamp(self.time(), dt.timezone.utc)

    def set(self, moment: str):
        self.now = pd.Timestamp(moment, tz="UTC").timestamp()


class SimulatedBinance:
    def __init__(self, now="2026-12-29 14:00", coins=60, wallet="5000", seed=1):
        self.clock = Clock(now)
        self.lock = threading.RLock()
        rng = np.random.default_rng(seed)
        self.symbols = ["BTCUSDT", "ETHUSDT"] + [f"C{i}USDT" for i in range(coins - 3)] + ["币安人生USDT"]
        first = pd.Timestamp(now).floor("D") - pd.Timedelta(days=1500)
        self.index = pd.date_range(first, periods=1540, freq="D")
        start = np.concatenate([[60000, 3000], 10 ** rng.uniform(-5, 2.5, coins - 2)])
        steps = rng.normal(0, 0.035, (len(self.index), coins))
        steps -= steps.mean(0)
        self.close = pd.DataFrame(start * np.exp(steps.cumsum(0)), self.index, self.symbols)
        self.volume = pd.DataFrame(
            rng.uniform(1, 2, steps.shape) * np.arange(coins, 0, -1) * 1e6, self.index, self.symbols)
        self.funding = pd.DataFrame(rng.normal(3e-5, 5e-5, steps.shape), self.index, self.symbols)
        self.info = {s: self._symbol_info(s, start[i]) for i, s in enumerate(self.symbols)}
        self.moved = {}                         # symbol -> price multiplier
        self.prices = {}
        self.wallet = Decimal(wallet)
        self.held, self.entry = {}, {}          # what the demo account holds
        self.leverage = {}
        self.orders, self.algos = [], {}        # every order; the open stops
        self.next_id = 1000
        self.hedge = False
        self.stops_expire_with_position = False # not documented either way, so test both
        self.log = []                           # (time, method, path, params, status, code)
        self.faults = []
        self.delayed = []                       # requests that reach Binance late
        self.used = {}
        self.banned_until = 0.0
        self.ignored_429 = 0
        self.dead = False                       # the bot's process has crashed

    # ---------- test controls ----------
    def install(self, monkeypatch):
        """Send every HTTP request of this process here, and use the simulated clock."""
        from bot import binance_client, portfolio
        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", self._send)
        monkeypatch.setattr(binance_client, "time", self.clock)
        monkeypatch.setattr(portfolio, "time", self.clock)
        monkeypatch.setattr(portfolio, "utc_now", self.clock.utc_now)

    def fail(self, kind, match="", times=1, skip=0, **details):
        """Break the next `times` requests whose "METHOD path?query" contains `match`.

        offline     the request never leaves
        lost        Binance carries it out, but the reply is lost
        late        as lost, but Binance carries it out only `delay` seconds later
        slow        Binance says at once that it doesn't know, then does it `delay` s later
        partial     a market order fills only `share` of its size
        crash       the bot's process dies after Binance has carried it out
        or an error, given as (status, code, message)"""
        self.faults.append(dict(kind=kind, match=match, times=times, skip=skip, **details))

    def price(self, symbol) -> Decimal:
        """Yesterday's close, times whatever `move` did to it since."""
        key = (symbol, int(self.clock.now // 86_400), self.moved.get(symbol, 1))
        if key not in self.prices:
            day = pd.Timestamp(self.clock.now, unit="s").floor("D") - pd.Timedelta(days=1)
            self.prices[key] = self._to_tick(symbol, self.close.at[day, symbol] * key[2])
        return self.prices[key]

    def move(self, symbol, factor):
        """Move a price now. Stops held by Binance fire straight away."""
        with self.lock:
            self.moved[symbol] = self.moved.get(symbol, 1) * factor
            self.trigger_stops()

    def trigger_stops(self):
        for algo_id, a in list(self.algos.items()):
            symbol = a["symbol"]
            held, price = self.held.get(symbol, Decimal(0)), self.price(symbol)
            trigger = Decimal(a["triggerPrice"])
            if price >= trigger if a["side"] == "BUY" else price <= trigger:
                del self.algos[algo_id]
                if held and (held < 0) == (a["side"] == "BUY"):
                    self._fill(symbol, -held)

    def equity(self) -> Decimal:
        return self.wallet + sum(q * (self.price(s) - self.entry[s])
                                 for s, q in self.held.items() if q)

    def positions(self) -> dict:
        return {s: q for s, q in self.held.items() if q}

    def requests(self, match: str) -> list:
        return [r for r in self.log if match in f"{r[1]} {r[2]}"]

    def problems(self) -> list:
        """Refusals that mean the bot sent a request Binance would never accept."""
        return [r for r in self.log if r[5] in (
            -1022, -1102, -1104, -1106, -1111, -1121, -4003, -4004, -4005, -4014, -4015,
            -4023, -4120, -4137, -4164)]

    # ---------- plumbing ----------
    @staticmethod
    def _symbol_info(symbol, price):
        digits = max(0, 5 - int(np.floor(np.log10(price))) - 1)
        tick = Decimal(1).scaleb(-digits)
        step = {"BTCUSDT": "0.001", "ETHUSDT": "0.001"}.get(
            symbol, "0.01" if price > 100 else "0.1" if price > 10 else "1")
        return {"symbol": symbol, "status": "TRADING", "contractType": "PERPETUAL",
                "quoteAsset": "USDT", "marginAsset": "USDT", "underlyingType": "COIN",
                "maxLeverage": 50,      # not in the real reply; used by the simulator
                "filters": [
                    {"filterType": "PRICE_FILTER", "minPrice": f"{tick:f}",
                     "maxPrice": "10000000", "tickSize": f"{tick:f}"},
                    {"filterType": "LOT_SIZE", "stepSize": step, "minQty": step,
                     "maxQty": "1000000000"},
                    {"filterType": "MARKET_LOT_SIZE", "stepSize": step, "minQty": step,
                     "maxQty": "120" if symbol == "BTCUSDT" else "500000000"},
                    {"filterType": "MAX_NUM_ORDERS", "limit": 200},
                    {"filterType": "MIN_NOTIONAL",
                     "notional": {"BTCUSDT": "50", "ETHUSDT": "20"}.get(symbol, "5")},
                    {"filterType": "PERCENT_PRICE", "multiplierUp": "1.0500",
                     "multiplierDown": "0.9500", "multiplierDecimal": "4"}]}

    def filter(self, symbol, kind) -> dict:
        return next(f for f in self.info[symbol]["filters"] if f["filterType"] == kind)

    def _to_tick(self, symbol, value) -> Decimal:
        tick = Decimal(self.filter(symbol, "PRICE_FILTER")["tickSize"])
        return max(tick, (Decimal(repr(float(value))) / tick).to_integral_value() * tick)

    def _send(self, request, **kwargs):
        with self.lock:
            if self.dead:
                raise SimulatedCrash
            return self._handle(request)

    def _handle(self, request):
        self.clock.now += 0.05
        for moment, late in [d for d in self.delayed if d[0] <= self.clock.now]:
            self.delayed.remove((moment, late))
            self._answer(late, arrived=moment)
        url = urlsplit(request.url)
        text = f"{request.method} {url.path}?{unquote(url.query)}"
        fault = None
        for f in self.faults:
            if f["times"] and f["match"] in text:
                if f["skip"]:
                    f["skip"] -= 1
                    continue
                f["times"] -= 1
                fault = f
                break
        kind = fault["kind"] if fault else None
        if kind == "offline":
            raise requests.ConnectionError("simulated: no internet")
        if kind == "late":
            self.delayed.append((self.clock.now + fault["delay"], request))
            self.clock.now += 10
            raise requests.ReadTimeout("simulated: no reply in 10 s")
        if kind == "slow":
            self.delayed.append((self.clock.now + fault["delay"], request))
            kind = (503, -1000, "Unknown error, please check your request or try again later.")
        if isinstance(kind, tuple):
            status, code, message = kind
            self._note(request, {}, status, code)
            return self._response(request, status, {"code": code, "msg": message},
                                  fault.get("headers", {}))
        response = self._answer(request, share=fault["share"] if kind == "partial" else None)
        if kind == "lost":
            self.clock.now += 10
            raise requests.ReadTimeout("simulated: no reply in 10 s")
        if kind == "crash":
            self.dead = True
            raise SimulatedCrash
        return response

    def _note(self, request, params, status, code):
        self.log.append((self.clock.now, request.method, urlsplit(request.url).path, params,
                         status, code))

    @staticmethod
    def _response(request, status, body, headers):
        r = requests.Response()
        r.status_code, r.url, r.request = status, request.url, request
        r._content = json.dumps(body).encode()
        r.headers.update(headers)
        return r

    def _answer(self, request, share=None, arrived=None):
        url = urlsplit(request.url)
        params = dict(parse_qsl(url.query, keep_blank_values=True))
        try:
            self._check_limits(url, request.method, params)
            self._check_request(url, request, params, arrived or self.clock.now)
            handler = getattr(self, "_" + re.sub(r"\W", "_", f"{request.method.lower()}{url.path}"))
            self.share = share
            body, status, code, headers = handler(params), 200, 0, {}
        except Refused as e:
            body = {"code": e.code, "msg": e.message}
            status, code, headers = e.status, e.code, e.headers
        self._note(request, params, status, code)
        return self._response(request, status, body, headers)

    def _check_limits(self, url, method, params):
        now = self.clock.now
        if now < self.banned_until:
            raise Refused(-1003, "Way too many requests; IP banned", 418,
                          {"Retry-After": str(int(self.banned_until - now) + 1)})
        limit = int(params.get("limit", 500 if url.path.endswith("klines") else 200))
        charges = []        # (counter, cost, allowed, window in seconds)
        if url.path == "/fapi/v1/fundingRate":
            charges.append(("funding-large", 1, 100, 300) if limit > 200
                           else ("funding", 1, 500, 300))
        elif method == "POST" and url.path in ("/fapi/v1/order", "/fapi/v1/algoOrder"):
            charges += [("order10", 1, 300, 10), ("order60", 1, 1200, 60)]
        else:
            cost = {"/fapi/v3/positionRisk": 5, "/fapi/v3/account": 5,
                    "/fapi/v1/positionSide/dual": 30,
                    "/fapi/v1/openAlgoOrders": 1 if "symbol" in params else 40,
                    "/fapi/v1/premiumIndex": 1 if "symbol" in params else 10,
                    "/fapi/v1/klines": 1 if limit < 100 else 2 if limit < 500
                    else 5 if limit <= 1000 else 10}.get(url.path, 1)
            charges.append((f"weight {url.netloc}", cost, 2400, 60))
        for name, cost, allowed, window in charges:
            used = self.used.setdefault(name, deque())
            while used and used[0][0] <= now - window:
                used.popleft()
            if sum(c for _, c in used) + cost > allowed:
                self.ignored_429 += 1
                if self.ignored_429 > 20:
                    self.banned_until = now + 120
                raise Refused(-1003, "Too many requests", 429,
                              {"Retry-After": str(int(used[0][0] + window - now) + 1)})
            used.append((now, cost))

    def _check_request(self, url, request, params, arrived):
        name = f"{request.method} {url.path}"
        assert name in PARAMETERS, f"Binance has no {name}"
        assert url.netloc in (DEMO, LIVE)
        allowed = PARAMETERS[name].split()
        unknown = set(params) - {a.rstrip("*") for a in allowed}
        if unknown:
            raise Refused(-1104, f"Not all sent parameters were read: {unknown}")
        if "signature*" in allowed:
            assert url.netloc == DEMO, "signed request to the real-money exchange"
            if request.headers.get("X-MBX-APIKEY") != KEY:
                raise Refused(-2015, "Invalid API-key, IP, or permissions for action.", 401)
            signed, _, signature = url.query.rpartition("&signature=")
            if hmac.new(SECRET.encode(), signed.encode(), hashlib.sha256).hexdigest() != signature:
                raise Refused(-1022, "Signature for this request is not valid.")
            server, sent = arrived * 1000, int(params["timestamp"])
            if not (sent < server + 1000 and server - sent <= int(params.get("recvWindow", 5000))):
                raise Refused(-1021, "Timestamp for this request is outside of the recvWindow.")
        for a in allowed:
            if a.endswith("*") and not params.get(a[:-1]):
                raise Refused(-1102, f"Mandatory parameter '{a[:-1]}' was not sent")
        if "symbol" in params and params["symbol"] not in self.info:
            raise Refused(-1121, "Invalid symbol.")

    # ---------- market data ----------
    def _get_fapi_v1_time(self, p):
        return {"serverTime": int(self.clock.now * 1000)}

    def _get_fapi_v1_exchangeInfo(self, p):
        return {"symbols": list(self.info.values())}

    def _get_fapi_v1_klines(self, p):
        assert p["interval"] == "1d"
        today = pd.Timestamp(self.clock.now, unit="s").floor("D")
        rows = []
        closes, volumes = self.close[p["symbol"]], self.volume[p["symbol"]]
        for t in self.index[self.index <= today][-int(p.get("limit", 500)):]:
            close = str(closes[t] if t < today else self.price(p["symbol"]))
            start = int(t.timestamp() * 1000)
            rows.append([start, close, close, close, close, "1", start + DAY_MS - 1,
                         str(volumes[t]), 1, "1", "1", "0"])
        return rows

    def _get_fapi_v1_premiumIndex(self, p):
        return [{"symbol": s, "markPrice": f"{self.price(s):f}", "lastFundingRate": "0.0001"}
                for s in self.info]

    def _get_fapi_v1_fundingRate(self, p):
        """Every eight hours, or every four for a third of the coins and hourly for a few."""
        n = self.symbols.index(p["symbol"])
        hours = 1 if n % 10 == 5 else 4 if n % 3 == 0 else 8
        rows, now = [], self.clock.now * 1000
        for t, daily in self.funding[p["symbol"]].items():
            for h in range(0, 24, hours):
                at = int(t.timestamp() * 1000) + h * 3_600_000 + 3
                if int(p["startTime"]) <= at <= now:
                    rows.append({"symbol": p["symbol"], "fundingTime": at,
                                 "fundingRate": f"{daily * hours / 24:.8f}", "markPrice": "1"})
        return rows[:min(int(p.get("limit", 100)), 1000)]

    # ---------- account ----------
    def _get_fapi_v1_positionSide_dual(self, p):
        return {"dualSidePosition": self.hedge}

    def _get_fapi_v3_account(self, p):
        return {"totalWalletBalance": str(self.wallet), "totalMarginBalance": str(self.equity())}

    def _get_fapi_v3_positionRisk(self, p):
        stops = {a["symbol"] for a in self.algos.values()}
        return [{"symbol": s, "positionSide": "BOTH", "positionAmt": f"{q:f}",
                 "entryPrice": f"{self.entry.get(s, 0):f}", "markPrice": f"{self.price(s):f}"}
                for s, q in self.held.items() if q or s in stops]

    def _post_fapi_v1_leverage(self, p):
        if not 1 <= int(p["leverage"]) <= self.info[p["symbol"]]["maxLeverage"]:
            raise Refused(-4028, f"Leverage {p['leverage']} is not valid")
        self.leverage[p["symbol"]] = int(p["leverage"])
        return {"symbol": p["symbol"], "leverage": int(p["leverage"]), "maxNotionalValue": "1000000"}

    # ---------- orders ----------
    def _fill(self, symbol, quantity):
        """Change the position and book the profit and the fee, as an exchange does."""
        price, held = self.price(symbol), self.held.get(symbol, Decimal(0))
        after = held + quantity
        if held * quantity >= 0:
            old = self.entry.get(symbol, Decimal(0))
            self.entry[symbol] = (old * abs(held) + price * abs(quantity)) / abs(after)
        else:
            closed = min(abs(held), abs(quantity))
            self.wallet += closed * (price - self.entry[symbol]) * (1 if held > 0 else -1)
            if held * after < 0:
                self.entry[symbol] = price
        self.wallet -= abs(quantity) * price * FEE
        self.held[symbol] = after
        if not after and self.stops_expire_with_position:
            self.algos = {i: a for i, a in self.algos.items() if a["symbol"] != symbol}

    def _check_tradable(self, symbol):
        if self.info[symbol]["status"] != "TRADING":
            raise Refused(-4140, "Invalid symbol status for opening position.")

    def _post_fapi_v1_order(self, p):
        symbol = p["symbol"]
        self._check_tradable(symbol)
        if p["type"] in ("STOP_MARKET", "TAKE_PROFIT_MARKET", "STOP", "TAKE_PROFIT"):
            raise Refused(-4120, "Order type not supported for this endpoint. Use the Algo Order API.")
        assert p["type"] == "MARKET" and p["side"] in ("BUY", "SELL")
        client_id = p.get("newClientOrderId", f"auto-{self.next_id}")
        if not CLIENT_ID.match(client_id):
            raise Refused(-4015, "Client order id is not valid.")
        quantity, price = Decimal(p["quantity"]), self.price(symbol)
        for kind in ("LOT_SIZE", "MARKET_LOT_SIZE"):
            f = self.filter(symbol, kind)
            if quantity % Decimal(f["stepSize"]):
                raise Refused(-1111, "Precision is over the maximum defined for this asset.")
            if quantity < Decimal(f["minQty"]):
                raise Refused(-4004, "Quantity less than min quantity.")
            if quantity > Decimal(f["maxQty"]):
                raise Refused(-4005, "Quantity greater than max quantity.")
        signed = quantity if p["side"] == "BUY" else -quantity
        held = self.held.get(symbol, Decimal(0))
        reduce_only = p.get("reduceOnly") == "true"
        if reduce_only:
            if held * signed >= 0:
                raise Refused(-2022, "ReduceOnly Order is rejected.")
            signed = max(signed, -held) if signed < 0 else min(signed, -held)
        else:
            if quantity * price < Decimal(self.filter(symbol, "MIN_NOTIONAL")["notional"]):
                raise Refused(-4164, "Order's notional must be no smaller than 5.0 "
                                     "(unless you choose reduce only)")
            margin = sum(abs(q) * self.price(s) / self.leverage.get(s, 20)
                         for s, q in {**self.held, symbol: held + signed}.items())
            if abs(held + signed) > abs(held) and margin > self.equity():
                raise Refused(-2019, "Margin is insufficient.")
        filled = signed
        if self.share is not None:
            step = Decimal(self.filter(symbol, "LOT_SIZE")["stepSize"])
            filled = (signed * Decimal(str(self.share)) / step).to_integral_value(ROUND_DOWN) * step
        if filled:
            self._fill(symbol, filled)
        self.next_id += 1
        order = {"orderId": self.next_id, "clientOrderId": client_id, "symbol": symbol,
                 "side": p["side"], "type": "MARKET", "origQty": f"{quantity:f}",
                 "executedQty": f"{abs(filled):f}", "avgPrice": f"{price:f}",
                 "reduceOnly": reduce_only,
                 "status": "FILLED" if filled == signed else "EXPIRED"}
        self.orders.append(order)
        if p.get("newOrderRespType", "ACK") == "ACK":
            return order | {"status": "NEW", "executedQty": "0", "avgPrice": "0.00"}
        return order

    def _get_fapi_v1_order(self, p):
        for order in reversed(self.orders):
            if order["symbol"] == p["symbol"] and p.get("origClientOrderId") == order["clientOrderId"]:
                return order
        raise Refused(-2013, "Order does not exist.")

    # ---------- stops ----------
    def _get_fapi_v1_openAlgoOrders(self, p):
        return list(self.algos.values())

    def _post_fapi_v1_algoOrder(self, p):
        symbol = p["symbol"]
        self._check_tradable(symbol)
        assert p["algoType"] == "CONDITIONAL" and p["type"] == "STOP_MARKET"
        assert p.get("workingType", "CONTRACT_PRICE") in ("MARK_PRICE", "CONTRACT_PRICE")
        if not CLIENT_ID.match(p.get("clientAlgoId", "x")):
            raise Refused(-4015, "Client order id is not valid.")
        if p.get("closePosition") != "true":
            raise AssertionError("only close-position stops are simulated")
        if "quantity" in p:
            raise Refused(-4137, "Quantity must be zero with closePosition equals true")
        if "reduceOnly" in p:
            raise Refused(-1106, "Parameter 'reduceOnly' sent when not required.")
        trigger = Decimal(p["triggerPrice"])
        if trigger % Decimal(self.filter(symbol, "PRICE_FILTER")["tickSize"]):
            raise Refused(-4014, "Price not increased by tick size.")
        price = self.price(symbol)
        if price >= trigger if p["side"] == "BUY" else price <= trigger:
            raise Refused(-2021, "Order would immediately trigger.")
        # Reported by users rather than documented: one such stop per side of a coin.
        if any(a["symbol"] == symbol and a["side"] == p["side"] for a in self.algos.values()):
            raise Refused(-4130, "An open stop or take profit order with GTE and closePosition "
                                 "in the direction is existing.")
        self.next_id += 1
        self.algos[self.next_id] = {
            "algoId": self.next_id, "clientAlgoId": p.get("clientAlgoId", f"auto-{self.next_id}"),
            "algoType": "CONDITIONAL", "orderType": "STOP_MARKET", "symbol": symbol,
            "side": p["side"], "positionSide": "BOTH", "algoStatus": "NEW",
            # Binance pads prices to the coin's full precision
            "triggerPrice": f"{trigger:f}" + ("0" if "." in f"{trigger:f}" else ".00"),
            "closePosition": True, "workingType": p.get("workingType", "CONTRACT_PRICE")}
        return self.algos[self.next_id]

    def _delete_fapi_v1_algoOrder(self, p):
        if self.algos.pop(int(p["algoId"]), None) is None:
            raise Refused(-2011, "Unknown order sent.")
        return {"algoId": int(p["algoId"]), "code": "200", "msg": "success"}


class SimulatedCrash(BaseException):
    """Ends the bot on the spot, like a power cut. Cleanup code gets no reply either."""
