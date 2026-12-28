"""Un mundo de juguete para probar el bot: un Alpaca falso, un reloj que manejamos nosotros y señales a pedido."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from lab.broker import Quote
from lab.broker_alpaca import AlpacaBroker, AlpacaData, AlpacaStocks
from lab.config import is_etf, load_config
from lab.engine import Engine
from lab.exchange import Exchange
from lab.market import Candle, Market, Signal, last_close
from lab.store import Store, iso
from lab.strategies import Session, Strategy

from .fake_alpaca import OPEN, FakeAlpaca

SYMBOLS = ("BTC/USD", "ETH/USD", "SOL/USD")
ETFS = ("SPY", "SMH", "IBIT")
# Propias de las pruebas, para que cambiar las del sistema no las rompa
REBOTE = Strategy("t_rebote", "Rebote", "Scalping", "", "15min", stop_atr=4, trail_atr=None, max_hours=4, rules=lambda v: [])
CRUCE = Strategy("t_cruce", "Cruce", "Tendencia", "", "2h", stop_atr=5, trail_atr=8, max_hours=None, rules=lambda v: [])
_cierre = Session(symbols=("SPY", "SMH"), at_close=False, size=lambda v: 0.2, leave=None, days=2)
CIERRE = Strategy("t_cierre", "Cierre", "Bolsa", "", "bolsa", rules=lambda v: [], session=_cierre)
NOCHE = Strategy("t_noche", "Noche", "Bolsa", "", "bolsa", rules=lambda v: [], session=replace(_cierre, symbols=("IBIT",), days=1, at_open=True))
START = datetime(2026, 1, 1, 12, 0, 10, tzinfo=timezone.utc)
Plan = dict[tuple[str, datetime], list[Signal]]


class Corte(BaseException):
    """Simula que se corta la luz: nada lo atrapa."""


class ScriptedMarket(Market):
    """Precios del Alpaca falso; las señales las decide la prueba."""

    def __init__(self, data: AlpacaData, plan: Plan):
        super().__init__((REBOTE, CRUCE))
        self.data, self.plan, self.highs = data, plan, []

    def quotes(self) -> dict[str, Quote]:
        return self.data.quotes(SYMBOLS)

    def refresh(self, closed_at: datetime) -> None:
        self.closed_at = closed_at

    def signals(self, strategy, closed_at) -> list[Signal]:
        return self.plan.get((strategy.key, closed_at), [])

    def candles_after(self, strategy, symbol, after) -> list[Candle]:
        return [c for c in self.highs if c.closed_at > after]


class ScriptedExchange(Exchange):
    """La bolsa del Alpaca falso; qué comprar y cuándo vender lo decide la prueba."""

    def __init__(self, data: AlpacaStocks, plan: Plan, leave: set[tuple[str, datetime]], clock: Callable[[], datetime]):
        super().__init__((CIERRE, NOCHE), data.calendar(START - timedelta(days=7), START + timedelta(days=14)))
        self.data, self.plan, self.leave, self.clock = data, plan, leave, clock

    def quotes(self) -> dict[str, Quote]:
        return self.data.quotes(ETFS) if self.is_open(self.clock()) else {}

    def refresh(self, closed_at: datetime) -> None:
        self.closed_at = closed_at

    def latest(self, strategy) -> datetime | None:
        return self.closed_at

    def signals(self, strategy, closed_at) -> list[Signal]:
        return self.plan.get((strategy.key, closed_at), [])

    def candles_after(self, strategy, symbol, after) -> list[Candle]:
        return [Candle(t, 0.0, 0.0, leave=True) for s, t in sorted(self.leave) if s == symbol and after < t <= self.closed_at]


class Mundo:
    """Un Alpaca falso, un reloj que manejamos nosotros y un bot que se puede apagar y prender."""

    def __init__(self, path, days: list[tuple[str, str]] = (), **fake):
        self.alpaca, self.path = FakeAlpaca(**fake), path
        self.alpaca.days = list(days)
        self.now, self.plan, self.leave = START, {}, set()
        self.cfg = replace(load_config(), symbols=SYMBOLS, etfs=ETFS)
        self.encender()

    def encender(self, strategies=(REBOTE, CRUCE, CIERRE, NOCHE), bolsa: bool = True) -> None:
        self.store = Store(self.path)
        broker = AlpacaBroker("PKTEST", "secreto", SYMBOLS + ETFS, url=self.alpaca.url)
        broker._client._retry_wait = 0
        self.market = ScriptedMarket(AlpacaData(url=self.alpaca.url), self.plan)
        stocks = AlpacaStocks("PKTEST", "secreto", url=self.alpaca.url)
        stocks._trading._retry_wait = 0
        clock = lambda: self.now  # noqa: E731
        self.exchange = ScriptedExchange(stocks, self.plan, self.leave, clock) if bolsa else None
        self.engine = Engine(self.cfg, self.store, broker, self.market, self.exchange, clock, strategies, strict=True)

    def apagar(self) -> None:
        self.store.close()

    def cerrar(self) -> None:
        self.apagar()
        self.alpaca.close()

    def ciclo(self, veces: int = 1, segundos: float = 10) -> None:
        for _ in range(veces):
            self.alpaca.set_time(iso(self.now))
            self.engine.tick()
            self.now += timedelta(seconds=segundos)

    def ir_a(self, hora: str) -> None:
        """Salta a ese momento: '01-02 14:30:05'."""
        self.now = datetime.fromisoformat(f"2026-{hora}").replace(tzinfo=timezone.utc)

    def senal(self, symbol: str, strategy=REBOTE, atr: float | None = None, size: float = 0.2) -> None:
        if strategy.session:
            self.plan.setdefault((strategy.key, self.exchange.sessions.last_moment(self.now)), []).append(Signal(symbol, 0.0, size))
        else:
            candle = last_close(self.now, strategy.timeframe)
            self.plan.setdefault((strategy.key, candle), []).append(Signal(symbol, atr or self.alpaca.prices[symbol] * 0.01))

    def comprar(self, symbol: str = "SOL/USD", strategy=REBOTE, **senal) -> dict:
        self.senal(symbol, strategy, **senal)
        self.ciclo(3)
        (p,) = self.posiciones(status="abierta", strategy=strategy.key, symbol=symbol)
        return p

    def posiciones(self, **filtro) -> list[dict]:
        rows = [dict(r) for r in self.store.rows("SELECT * FROM positions ORDER BY id")]
        return [r for r in rows if all(r[k] == v for k, v in filtro.items())]

    def ordenes(self, side: str, type_: str = "market") -> list[dict]:
        return [o for o in self.alpaca.orders.values() if o["side"] == side and o["type"] == type_]

    def esperando(self) -> list[dict]:
        return [o for o in self.alpaca.orders.values() if o["status"] in OPEN]

    def dicho(self) -> list[str]:
        return [e["text"] for e in self.store.rows("SELECT text FROM events ORDER BY id")]


def con_respaldo(p: dict) -> bool:
    """¿Esa posición tiene que tener su stop en Alpaca? De un ETF, solo si hay al menos una acción entera."""
    return not is_etf(p["symbol"]) or p["qty"] >= 1
