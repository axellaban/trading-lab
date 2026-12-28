"""Velas, señales y precios de cripto, que opera siempre. La bolsa tiene horario y cumple lo mismo en exchange.py.

La demo y el bot en vivo usan la misma lógica; solo cambia de dónde salen los datos.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from typing import NamedTuple, Protocol

import pandas as pd

from .backtest import Prepared, prepare
from .broker import BrokerError, Quote
from .config import Config
from .indicators import HOURS, full_grid
from .store import Store, iso, utcnow
from .strategies import Strategy
from .text import swap

BASE = timedelta(minutes=15)
WARMUP = timedelta(days=170)  # historia necesaria para que la media de 50 días de BTC sea exacta


class NotReady(BrokerError):
    """La vela recién cerrada todavía no está publicada."""


class Signal(NamedTuple):
    symbol: str
    atr: float
    size: float | None = None  # qué parte de la cuenta poner (None = según el riesgo)


class Candle(NamedTuple):
    closed_at: datetime
    high: float
    atr: float
    leave: bool = False  # la regla de venta dice que hay que salir


def last_close(moment: datetime, timeframe: str) -> datetime:
    """Cuándo cerró la última vela de esa temporalidad (las velas arrancan en horas exactas UTC)."""
    step = int(HOURS[timeframe] * 3600)
    return datetime.fromtimestamp(int(moment.timestamp()) // step * step, timezone.utc)


class Market:
    """Señales y velas ya calculadas para cada estrategia."""

    name = "cripto"
    blind = False  # ¿le faltan precios y horario? Entonces no se puede decidir nada
    settle = timedelta(0)  # cuánto esperar después del cierre para pedir la vela

    def __init__(self, strategies: tuple[Strategy, ...]):
        self.strategies = strategies
        self.prepared: dict[str, dict[str, Prepared]] = {}
        self.closed_at: datetime | None = None  # hasta qué cierre de vela hay datos

    def is_open(self, now: datetime) -> bool:
        return True

    def hours(self, now: datetime) -> str:
        """Para el tablero: "abierta" o "cerrada" y hasta cuándo. Vacío si no tiene horario o no se sabe."""
        return ""

    def due(self, now: datetime) -> datetime | None:
        """El último cierre de vela que ya pasó."""
        return last_close(now, "15min")

    def latest(self, strategy: Strategy) -> datetime | None:
        """Cuándo cerró la última vela que tiene en cuenta esa estrategia, según los datos que hay."""
        return last_close(self.closed_at, strategy.timeframe) if self.closed_at else None

    def deadline(self, strategy: Strategy, signal_at: datetime) -> datetime | None:
        """Hasta cuándo se puede quedar con lo que compre por una señal (None = sin límite)."""
        return signal_at + timedelta(hours=strategy.max_hours) if strategy.max_hours else None

    def _row(self, strategy: Strategy, symbol: str, closed_at: datetime) -> tuple[Prepared, int] | None:
        p = self.prepared.get(strategy.key, {}).get(symbol)
        if p is None:
            return None
        # Las velas no tienen huecos, así que la posición sale de una cuenta: es mucho más rápido que buscarla
        step = HOURS[strategy.timeframe] * 3600
        i = round((closed_at.timestamp() - p.first) / step) - 1
        return (p, i) if 0 <= i < len(p.signal) else None

    def signals(self, strategy: Strategy, closed_at: datetime) -> list[Signal]:
        """Monedas con señal de compra en la vela que cerró en ese momento, en orden de prioridad."""
        found = []
        for symbol in self.prepared.get(strategy.key, {}):
            row = self._row(strategy, symbol, closed_at)
            if row:
                p, i = row
                if p.signal[i]:
                    found.append(Signal(symbol, float(p.atr[i]), None if p.size is None else float(p.size[i])))
        return found

    def candles_after(self, strategy: Strategy, symbol: str, after: datetime) -> list[Candle]:
        """Velas de la estrategia que cerraron después de `after`, para subir el stop o ver si hay que salir."""
        out, step = [], timedelta(hours=HOURS[strategy.timeframe])
        closed = last_close(after, strategy.timeframe) + step
        while self.closed_at and closed <= self.closed_at:
            row = self._row(strategy, symbol, closed)
            if row:
                out.append(Candle(closed, float(row[0].df["high"].iat[row[1]]), float(row[0].atr[row[1]])))
            closed += step
        return out

    def quotes(self) -> dict[str, Quote]:
        raise NotImplementedError

    def refresh(self, closed_at: datetime) -> None:
        raise NotImplementedError

    def save_watch(self, store: Store, strategy: Strategy) -> None:
        """Guarda cómo está cada condición ahora mismo, para que el tablero muestre qué falta para comprar."""
        for symbol, p in self.prepared[strategy.key].items():
            checks = []
            for c in p.checks:
                value = float(c.value.iloc[-1])
                shown = swap(c.fmt.format(value)) if value == value else "sin dato"
                checks.append({"que": c.label, "valor": shown, "pide": c.asked, "ok": bool(c.ok.iloc[-1])})
            store.db.execute(
                "INSERT OR REPLACE INTO watch VALUES (?, ?, ?, ?)",
                (strategy.key, symbol, iso(p.closes[-1]), json.dumps(checks, ensure_ascii=False)),
            )


class NoMarket(Market):
    """La bolsa cuando no se la puede mirar (hacen falta las claves de Alpaca): ni compra ni vende."""

    name = "la bolsa"
    blind = True

    def __init__(self) -> None:
        super().__init__(())

    def is_open(self, now: datetime) -> bool:
        return False

    def due(self, now: datetime) -> datetime | None:
        return None

    def quotes(self) -> dict[str, Quote]:
        return {}


class DataSource(Protocol):
    def candles(self, symbols: tuple[str, ...], start: datetime, end: datetime) -> dict[str, pd.DataFrame]: ...

    def quotes(self, symbols: tuple[str, ...]) -> dict[str, Quote]: ...


class LiveMarket(Market):
    """Precios reales, a medida que pasan."""

    settle = timedelta(seconds=6)  # tiempo que se le da a Alpaca para publicar la vela

    def __init__(self, source: DataSource, store: Store, cfg: Config, strategies: tuple[Strategy, ...]):
        super().__init__(strategies)
        self.source, self.store, self.cfg = source, store, cfg
        self.base = self._load_saved(utcnow() - WARMUP)

    def quotes(self) -> dict[str, Quote]:
        return self.source.quotes(self.cfg.symbols)

    def refresh(self, closed_at: datetime) -> None:
        """Baja las velas nuevas y recalcula las señales de las estrategias cuya vela cerró recién."""
        start = closed_at - WARMUP
        if self.base:
            # Vuelve a pedir las últimas velas: Alpaca puede corregirlas unos segundos después
            start = min(df.index[-1] for df in self.base.values()).to_pydatetime() - 4 * BASE
        fresh = self.source.candles(self.cfg.symbols, start, closed_at)
        last = pd.Timestamp(closed_at - BASE)
        if "BTC/USD" not in fresh or last not in fresh["BTC/USD"].index:
            raise NotReady("la última vela todavía no está publicada")
        for symbol in self.cfg.symbols:
            parts = [df for df in (self.base.get(symbol), fresh.get(symbol)) if df is not None and len(df)]
            if not parts:
                continue
            df = pd.concat(parts)
            df = df[~df.index.duplicated(keep="last")].sort_index()
            if df.index[-1] < last:  # moneda sin operaciones en la última vela: se repite el último precio
                df.loc[last] = df["close"].iloc[-1]
            self.base[symbol] = full_grid(df)[pd.Timestamp(closed_at - WARMUP) :]
        # Siempre en el orden de config.toml, que es el orden de prioridad para comprar
        self.base = {s: self.base[s] for s in self.cfg.symbols if s in self.base}
        self._save(fresh)
        first = self.closed_at is None
        self.closed_at = closed_at
        for strategy in self.strategies:
            if first or last_close(closed_at, strategy.timeframe) == closed_at:
                cut = pd.Timestamp(last_close(closed_at, strategy.timeframe))
                self.prepared[strategy.key] = prepare(strategy, {s: df[df.index < cut] for s, df in self.base.items()})
                self.save_watch(self.store, strategy)

    def _load_saved(self, since: datetime) -> dict[str, pd.DataFrame]:
        rows = self.store.rows("SELECT * FROM candles WHERE at >= ? ORDER BY symbol, at", iso(since))
        if not rows:
            return {}
        df = pd.DataFrame([tuple(r) for r in rows], columns=["symbol", "at", "open", "high", "low", "close"])
        df["at"] = pd.to_datetime(df["at"], utc=True)
        saved = {s: g.drop(columns="symbol").set_index("at") for s, g in df.groupby("symbol") if s in self.cfg.symbols}
        # Si falta alguna moneda (se agregó a config.toml), se baja todo de nuevo
        return saved if set(saved) >= set(self.cfg.symbols) else {}

    def _save(self, fresh: dict[str, pd.DataFrame]) -> None:
        with self.store.tx():
            for symbol, df in fresh.items():
                self.store.save_candles(symbol, df)


class Replay:
    """Lo común a repetir historia: los precios de cada momento los va poniendo play_together()."""

    half_spread: dict[str, float]
    now: datetime
    prices: dict[str, float]

    def quotes(self) -> dict[str, Quote]:
        half = self.half_spread
        return {s: Quote(p * (1 - half[s]), p * (1 + half[s]), self.now) for s, p in self.prices.items()}

    def refresh(self, closed_at: datetime) -> None:
        self.closed_at = closed_at


Prices = tuple[datetime, dict[str, float]]
Stops = Callable[[], dict[str, list[float]]]


def falls(bar: dict[str, tuple[float, float]], stops: dict[str, list[float]]) -> Iterator[dict[str, float]]:
    """Dentro de una vela, el precio cae de la apertura al mínimo pasando por cada stop que haya en el camino."""
    hit = {s: sorted((x for x in xs if s in bar and bar[s][1] <= x < bar[s][0]), reverse=True) for s, xs in stops.items()}
    for k in range(max(map(len, hit.values()), default=0)):
        yield {s: xs[k] * (1 - 1e-9) for s, xs in hit.items() if k < len(xs)}  # un pelo menos, por el redondeo


def play_together(markets: list, stops: Stops) -> Iterator[datetime]:
    """El reloj de la demo: avanza al próximo momento con novedades. Si coinciden dos mercados, avanzan juntos."""
    timelines = [market.events(stops) for market in markets]
    coming = [next(t, None) for t in timelines]
    while any(coming):
        now = min(event[0] for event in coming if event)
        arrived = [i for i, event in enumerate(coming) if event and event[0] == now]
        for i in arrived:
            markets[i].now, markets[i].prices = coming[i]
        yield now
        for i in arrived:
            coming[i] = next(timelines[i], None)


class ReplayMarket(Replay, Market):
    """Repite historia real a toda velocidad. Es la demo, y también la prueba de que el bot hace lo mismo que el backtest."""

    def __init__(
        self, candles: dict[str, pd.DataFrame], strategies: tuple[Strategy, ...], start: datetime, end: datetime, half_spread: dict[str, float]
    ):
        super().__init__(strategies)
        self.start, self.now, self.half_spread, self.prices = start, start, half_spread, {}
        self.prepared = {s.key: prepare(s, candles) for s in strategies}
        self.window = {s: df[pd.Timestamp(start) : pd.Timestamp(end - BASE)] for s, df in candles.items()}

    def events(self, stops: Stops) -> Iterator[Prices]:
        """Cada vela pasa por apertura, stops tocados, mínimo, máximo y cierre (si no hay nada comprado, solo apertura)."""
        bars = {s: df[["open", "high", "low", "close"]].to_numpy() for s, df in self.window.items()}
        for i in range(len(next(iter(bars.values())))):
            opened = self.start + i * BASE
            prices = {s: float(b[i, 0]) for s, b in bars.items()}
            yield opened, prices
            live = {s: xs for s, xs in stops().items() if s in bars}
            if live:
                for hit in falls({s: (b[i, 0], b[i, 2]) for s, b in bars.items()}, live):
                    prices = {**prices, **hit}
                    yield opened + timedelta(minutes=5), prices
                for column, minute in ((2, 7), (1, 10), (3, 14)):
                    yield opened + timedelta(minutes=minute), {s: float(b[i, column]) for s, b in bars.items()}
