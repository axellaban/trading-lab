"""Un Alpaca falso que corre en esta compu, para provocar fallas que en el de verdad no se pueden pedir.

Respeta las reglas reales que importan: identificadores únicos, prohibido comprar con una venta esperando en lo mismo
("wash trade"), no se puede vender lo que está reservado, y la comisión de cripto sale de lo comprado. En la bolsa,
además: horario, las órdenes a mercado esperan a que abra, y un stop que dure más de un día es solo por acciones enteras.
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

NOW = "2026-01-01T00:00:00Z"
OPEN = ("new", "accepted", "partially_filled")


def moment(text: str) -> datetime:
    return datetime.fromisoformat(text)


class FakeAlpaca:
    def __init__(self, fee_in_asset: bool = True):
        self.prices: dict[str, float] = {"BTC/USD": 50_000.0, "ETH/USD": 2_000.0, "SOL/USD": 100.0}
        self.prices |= {"SPY": 700.0, "QQQ": 650.0, "IWM": 250.0, "DIA": 500.0, "SMH": 400.0, "TQQQ": 50.0, "SQQQ": 40.0, "IBIT": 30.0}
        self.spread = 0.001
        self.wide: set[str] = set()  # ETF con la cotización de IEX rota
        self.quote_time = NOW
        self.now = NOW  # hora del servidor
        self.days: list[tuple[str, str]] = []  # días de bolsa: (abre, cierra), en UTC
        self.orders: dict[str, dict] = {}
        self.held: dict[str, float] = {}
        self.bars: dict[str, list[dict]] = {}
        self.fee = 0.0025 if fee_in_asset else 0.0
        self.partial = 1.0  # qué parte de una orden a mercado se ejecuta en el momento
        self.faults: list[dict] = []  # fallas programadas, se usan una vez cada una (o `times` veces)
        self.calls: list[str] = []
        self.lock = threading.RLock()
        handler = type("Handler", (_Handler,), {"alpaca": self})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def fail(self, method: str, path: str, status: int = 500, message: str = "falla de prueba", when: str = "antes", times: int = 1):
        """Programa una falla. status=0 corta la conexión. when='despues': Alpaca procesa el pedido y falla la respuesta."""
        self.faults.append({"method": method, "path": path, "status": status, "message": message, "when": when, "times": times})

    # --- mercado
    def is_open(self) -> bool:
        return any(moment(a) <= moment(self.now) < moment(b) for a, b in self.days)

    def set_time(self, now: str) -> None:
        """Avanza el reloj. Si abrió la bolsa se ejecutan las órdenes que esperaban, y si cerró vencen las del día."""
        with self.lock:
            before, self.now, self.quote_time = self.is_open(), now, now
            for o in list(self.orders.values()):
                if "/" in o["symbol"] or o["status"] not in OPEN:
                    continue
                if o["type"] == "stop_limit":
                    self._stop(o)
                elif self.is_open():
                    self._market(o)
                elif before and o["time_in_force"] == "day":
                    o["status"] = "expired"

    def set_price(self, symbol: str, price: float) -> None:
        with self.lock:
            self.prices[symbol] = price
            for o in list(self.orders.values()):
                if o["status"] in OPEN and o["type"] == "stop_limit" and o["symbol"] == symbol:
                    self._stop(o)

    def reserved(self, symbol: str) -> float:
        waiting = [o for o in self.orders.values() if o["symbol"] == symbol and o["side"] == "sell" and o["status"] in OPEN]
        return sum(float(o["qty"]) - float(o["filled_qty"]) for o in waiting)

    def _stop(self, o: dict) -> None:
        price = self.prices[o["symbol"]]
        if ("/" in o["symbol"] or self.is_open()) and float(o["limit_price"]) <= price <= float(o["stop_price"]):
            self._fill(o, 1.0, price)

    def finish(self) -> None:
        """Alpaca se destraba: se ejecuta todo lo que esperaba."""
        with self.lock:
            self.partial = 1.0
            for o in list(self.orders.values()):
                if o["status"] in OPEN and o["type"] == "market":
                    self._market(o)

    def _market(self, o: dict) -> None:
        if self.partial > 0:
            half = self.spread / 2 * (1 if o["side"] == "buy" else -1)
            self._fill(o, self.partial, self.prices[o["symbol"]] * (1 + half))

    def _fill(self, o: dict, part: float, price: float) -> None:
        amount = float(o["qty"]) * part - float(o["filled_qty"])
        sign = 1 if o["side"] == "buy" else -1
        credited = amount * (1 - self.fee) if o["side"] == "buy" and "/" in o["symbol"] else amount
        self.held[o["symbol"]] = round(self.held.get(o["symbol"], 0.0) + sign * credited, 12)
        if self.held[o["symbol"]] < 1e-9:
            self.held.pop(o["symbol"])
        o.update(filled_qty=str(float(o["filled_qty"]) + amount), filled_avg_price=str(price), status="filled" if part == 1 else "partially_filled")

    def submit(self, body: dict) -> tuple[int, dict]:
        symbol, side, qty = body["symbol"], body["side"], float(body["qty"])
        etf, whole, lasts = "/" not in symbol, qty == int(qty), body["time_in_force"]
        if body["client_order_id"] in self.orders:
            return 422, {"code": 40010001, "message": "client_order_id must be unique"}
        if etf and not whole and lasts != "day":
            return 422, {"code": 42210000, "message": "fractional orders must be DAY orders"}
        if side == "sell" and qty > self.held.get(symbol, 0.0) - self.reserved(symbol) + 1e-9:
            return 403, {"code": 40310000, "message": f"insufficient balance for {symbol} (requested: {qty})"}
        buying = any(o["symbol"] == symbol and o["side"] == "buy" and o["status"] in OPEN for o in self.orders.values())
        if (side == "buy" and self.reserved(symbol) > 0) or (side == "sell" and buying):
            return 403, {"code": 40310000, "message": "potential wash trade detected. use complex orders"}
        o = {
            "id": str(uuid.uuid4()), "client_order_id": body["client_order_id"], "symbol": symbol, "side": side, "qty": str(qty),
            "type": body["type"], "time_in_force": lasts, "status": "accepted" if etf and not self.is_open() else "new",
            "filled_qty": "0", "filled_avg_price": None,
            "stop_price": str(body["stop_price"]) if body.get("stop_price") else None,
            "limit_price": str(body["limit_price"]) if body.get("limit_price") else None,
            "created_at": NOW, "updated_at": NOW, "submitted_at": NOW, "order_class": "simple", "extended_hours": False,
        }  # fmt: skip
        self.orders[o["client_order_id"]] = o
        if o["type"] == "market" and o["status"] == "new":
            self._market(o)
        return 200, o

    def _asset(self, symbol: str) -> dict:
        kind, exchange = ("crypto", "CRYPTO") if "/" in symbol else ("us_equity", "ARCA")
        return {"id": str(uuid.uuid4()), "class": kind, "exchange": exchange, "symbol": symbol, "status": "active", "tradable": True,
                "marginable": False, "shortable": False, "fractionable": True, "min_order_size": "0.0001",
                "min_trade_increment": "0.000000001", "price_increment": "0.0001"}  # fmt: skip

    def answer(self, method: str, path: str, query: dict, body: dict | None) -> tuple[int, object]:
        if path == "/v2/orders" and method == "POST":
            return self.submit(body)
        if path == "/v2/orders":
            return 200, [o for o in self.orders.values() if o["status"] in OPEN]
        if path == "/v2/orders:by_client_order_id":
            o = self.orders.get(query["client_order_id"][0])
            return (200, o) if o else (404, {"code": 40410000, "message": "order not found"})
        if path.startswith("/v2/orders/") and method == "DELETE":
            o = next(o for o in self.orders.values() if o["id"] == path.rsplit("/", 1)[1])
            if o["status"] not in OPEN:
                return 422, {"code": 42210000, "message": "order is not cancelable"}
            o["status"] = "canceled"
            return 204, None
        if path == "/v2/positions" and method == "DELETE":
            for o in self.orders.values():
                if o["status"] in OPEN:
                    o["status"] = "canceled"
            for i, (symbol, qty) in enumerate(list(self.held.items())):
                self.submit({"symbol": symbol, "side": "sell", "qty": qty, "client_order_id": f"liquidar-{len(self.orders)}-{i}", "type": "market", "time_in_force": "day"})
            return 207, []
        if path == "/v2/positions":
            return 200, [
                {"asset_id": str(uuid.uuid4()), "symbol": s.replace("/", ""), "exchange": "CRYPTO" if "/" in s else "ARCA",
                 "asset_class": "crypto" if "/" in s else "us_equity", "avg_entry_price": "1", "qty": str(q), "side": "long", "cost_basis": "1"}
                for s, q in self.held.items()
            ]  # fmt: skip
        if path == "/v2/assets":
            return 200, [self._asset(s) for s in self.prices if "/" in s]
        if path.startswith("/v2/assets/"):
            symbol = path.rsplit("/", 1)[1]
            return (200, self._asset(symbol)) if symbol in self.prices else (404, {"message": f"asset not found for {symbol}"})
        if path == "/v2/account":
            return 200, {"id": str(uuid.uuid4()), "account_number": "PA123", "status": "ACTIVE", "crypto_status": "ACTIVE", "cash": "100000", "equity": "100000"}
        if path == "/v2/clock":
            return 200, {"timestamp": self.now, "is_open": self.is_open(), "next_open": NOW, "next_close": NOW}
        if path == "/v2/calendar":
            ny = [(moment(a).astimezone(ZoneInfo("America/New_York")), moment(b).astimezone(ZoneInfo("America/New_York"))) for a, b in self.days]
            asked = [(a, b) for a, b in ny if query["start"][0] <= f"{a:%Y-%m-%d}" <= query["end"][0]]
            return 200, [{"date": f"{a:%Y-%m-%d}", "open": f"{a:%H:%M}", "close": f"{b:%H:%M}"} for a, b in asked]
        if path in ("/v1beta3/crypto/us/latest/quotes", "/v2/stocks/quotes/latest"):
            half = self.spread / 2
            return 200, {"quotes": {
                s: {"bp": self.prices[s] * (1 - half), "ap": self.prices[s] * (1 + half) * (1.05 if s in self.wide else 1), "bs": 1, "as": 1, "t": self.quote_time}
                for s in query["symbols"][0].split(",") if s in self.prices
            }}  # fmt: skip
        if path == "/v2/stocks/trades/latest":
            return 200, {"trades": {s: {"p": self.prices[s], "s": 1, "t": self.quote_time} for s in query["symbols"][0].split(",") if s in self.prices}}
        if path in ("/v1beta3/crypto/us/bars", "/v2/stocks/bars"):
            if query.get("feed") == ["sip"] and (moment(self.now) - moment(query["end"][0])).total_seconds() < 15 * 60:
                return 403, {"message": "subscription does not permit querying recent SIP data"}
            # Como el de verdad: ordena por símbolo y corta en páginas
            asked, start, end = query["symbols"][0].split(","), query["start"][0][:19], query["end"][0][:19]
            flat = [(s, b) for s in sorted(self.bars) if s in asked for b in self.bars[s] if start <= b["t"][:19] <= end]
            first, size = int(query.get("page_token", ["0"])[0]), 1000
            page: dict[str, list] = {}
            for s, b in flat[first : first + size]:
                page.setdefault(s, []).append(b)
            return 200, {"bars": page, "next_page_token": str(first + size) if first + size < len(flat) else None}
        return 404, {"message": f"ruta desconocida {method} {path}"}


class _Handler(BaseHTTPRequestHandler):
    alpaca: FakeAlpaca
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True  # sin esto, cada respuesta tarda 40 ms de más
    wbufsize = -1

    def _run(self) -> None:
        fake, url = self.alpaca, urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        with fake.lock:
            fake.calls.append(f"{self.command} {url.path}")
            fault = next((f for f in fake.faults if f["method"] == self.command and url.path.startswith(f["path"])), None)
            if fault:
                fault["times"] -= 1
                if fault["times"] <= 0:
                    fake.faults.remove(fault)
            if fault is None or fault["when"] == "despues":
                status, answer = fake.answer(self.command, url.path, parse_qs(url.query), body)
        if fault:
            if fault["status"] == 0:
                self.close_connection = True
                self.connection.close()
                return
            status, answer = fault["status"], {"code": fault["status"], "message": fault["message"]}
        data = b"" if answer is None else json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    do_GET = do_POST = do_DELETE = _run

    def log_message(self, *args) -> None:
        pass
