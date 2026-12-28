"""La bolsa de Nueva York para el bot: cuándo está abierta, sus velas y sus señales.

Cumple lo mismo que Market (la parte de cripto), con dos diferencias: tiene horario, y las velas del último cuarto
de hora salen de una sola bolsa (IEX), porque sin pagar una suscripción las oficiales llegan 15 minutos tarde.
Medido en tres años de historia, eso cambia 1 de cada 100 decisiones en Zona de ruido y 2 en Cierre débil.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Protocol

import numpy as np
import pandas as pd

from .backtest import Prepared, prepare
from .broker import Quote
from .config import Config
from .market import WARMUP, Candle, Market, NotReady, Prices, Replay, Stops, falls
from .sessions import LAST, LAST_CALL, Sessions, condense, days_of
from .store import Store, iso, utcnow
from .strategies import Strategy

FIVE = timedelta(minutes=5)
DELAY = timedelta(minutes=16)  # demora de las velas oficiales, con un minuto de margen
AHEAD = timedelta(days=45)  # cuánto calendario se pide para adelante
CALENDAR_TTL = timedelta(hours=12)  # a veces la bolsa cierra un día sin que estuviera previsto
LEADERS = ("SPY", "QQQ")  # se operan a cada segundo: si a ellos les falta la última vela, es que no está publicada
SPLIT = 0.02  # si una vela vieja cambió más que esto, el ETF se dividió: hay que bajar todo de nuevo


class StockSource(Protocol):
    def calendar(self, start: datetime, end: datetime) -> Sessions: ...

    def bars(self, symbols: tuple[str, ...], start: datetime, end: datetime, official: bool) -> dict[str, pd.DataFrame]: ...

    def quotes(self, symbols: tuple[str, ...]) -> dict[str, Quote]: ...


class Exchange(Market):
    """Igual que en cripto, pero con horario y decisiones a horas fijas."""

    name = "la bolsa"

    def __init__(self, strategies: tuple[Strategy, ...], sessions: Sessions):
        super().__init__(strategies)
        self.sessions = sessions

    def is_open(self, now: datetime) -> bool:
        return self.sessions.current(now) is not None

    def hours(self, now: datetime) -> str:
        today = self.sessions.current(now)
        until = today.closes if today else self.sessions.next_open(now)
        return f"{'abierta' if today else 'cerrada'} {iso(until) if until else ''}".strip()

    def due(self, now: datetime) -> datetime | None:
        return self.sessions.last_moment(now)

    def latest(self, strategy: Strategy) -> datetime | None:
        """La última hora de decisión de la estrategia, según los datos que hay."""
        ready = self.prepared.get(strategy.key)
        if not ready or self.closed_at is None:
            return None
        moments = next(iter(ready.values())).moments
        i = bisect_right(moments, self.closed_at)
        return moments[i - 1] if i else None

    def deadline(self, strategy: Strategy, signal_at: datetime) -> datetime | None:
        day = self.sessions.ahead(signal_at, strategy.session.days)
        if day is None:
            return None
        return day.opens if strategy.session.at_open else day.last_call

    def _row(self, strategy: Strategy, symbol: str, closed_at: datetime) -> tuple[Prepared, int] | None:
        p = self.prepared.get(strategy.key, {}).get(symbol)
        if p is None:
            return None
        i = p.closes.searchsorted(pd.Timestamp(closed_at))
        return (p, i) if i < len(p.closes) and p.closes[i] == closed_at else None

    def candles_after(self, strategy: Strategy, symbol: str, after: datetime) -> list[Candle]:
        """Las velas en cuyo cierre la estrategia decidió algo después de `after`."""
        p = self.prepared.get(strategy.key, {}).get(symbol)
        if p is None or self.closed_at is None:
            return []
        first, last = bisect_right(p.moments, after), bisect_right(p.moments, self.closed_at)
        if first >= last:
            return []
        rows = np.flatnonzero(p.decides)[first:last]
        return [Candle(p.moments[k], float(p.df["high"].iat[i]), 0.0, bool(p.leave[i])) for k, i in enumerate(rows, first)]


def splice(official: pd.DataFrame, recent: pd.DataFrame) -> pd.DataFrame:
    """Completa las velas oficiales con las de una sola bolsa, llevando su volumen a la escala del total."""
    both = official.index.intersection(recent.index)
    part = recent["volume"][both].sum() / official["volume"][both].sum() if len(both) else 0
    tail = recent[recent.index > official.index[-1]]
    return pd.concat([official, tail.assign(volume=tail["volume"] / part if part else tail["volume"])])


class LiveExchange(Exchange):
    """La bolsa de verdad, a medida que pasa."""

    settle = timedelta(seconds=8)  # tiempo que se le da a Alpaca para publicar la vela

    def __init__(self, source: StockSource, store: Store, cfg: Config, strategies: tuple[Strategy, ...]):
        super().__init__(strategies, Sessions())
        self.source, self.store, self.cfg = source, store, cfg
        self.base = self._load_saved(utcnow() - WARMUP)
        self._read_calendar(utcnow())

    def _read_calendar(self, now: datetime) -> None:
        self.sessions, self._read_at = self.source.calendar(now - WARMUP - AHEAD, now + AHEAD), now

    def quotes(self) -> dict[str, Quote]:
        return self.source.quotes(self.cfg.etfs) if self.is_open(utcnow()) else {}

    def refresh(self, closed_at: datetime) -> None:
        """Baja las velas nuevas y recalcula las señales."""
        now = utcnow()
        if now - self._read_at > CALENDAR_TTL:
            self._read_calendar(now)
        since = self._since(closed_at)
        fresh = self.source.bars(self.cfg.etfs, since, min(closed_at, now - DELAY), official=True)
        if not fresh:
            raise NotReady("Alpaca no devolvió velas de los ETF")
        if now - DELAY < closed_at:
            today = self.sessions.current(closed_at - LAST_CALL)
            recent = self.source.bars(self.cfg.etfs, today.opens, closed_at, official=False)
            if any(s not in recent or recent[s].index[-1] < closed_at - FIVE for s in LEADERS if s in self.cfg.etfs):
                raise NotReady("la última vela todavía no está publicada")
            fresh = {s: splice(df, recent[s]) if s in recent else df for s, df in fresh.items()}
        fresh = {s: condense(df, self.sessions, since, closed_at) for s, df in fresh.items()}
        if any(self._was_split(symbol, df) for symbol, df in fresh.items()):
            self.base = {}
            return self.refresh(closed_at)
        for symbol, new in fresh.items():
            old = self.base.get(symbol)
            df = new if old is None else pd.concat([old[old.index < new.index[0]], new])
            self.base[symbol] = df[df.index >= closed_at - WARMUP]
        self._save(fresh)
        self.closed_at = closed_at
        for strategy in self.strategies:
            self.prepared[strategy.key] = prepare(strategy, self.base)
            self.save_watch(self.store, strategy)

    def _since(self, closed_at: datetime) -> datetime:
        """Desde cuándo pedir velas: vuelve a pedir el día anterior al último guardado, que pudo quedar con velas de IEX."""
        if self.base:
            last = min(df.index[-1] for df in self.base.values()).to_pydatetime()
            before = self.sessions.ahead(last, -1)
            if before:
                return before.opens
        self.base = {}
        return self.sessions.next_open(closed_at - WARMUP)

    def _was_split(self, symbol: str, new: pd.DataFrame) -> bool:
        old = self.base.get(symbol)
        if old is None or new.index[0] not in old.index:
            return False
        return abs(old["close"][new.index[0]] / new["close"].iloc[0] - 1) > SPLIT

    def _load_saved(self, since: datetime) -> dict[str, pd.DataFrame]:
        rows = self.store.rows("SELECT * FROM bars WHERE at >= ? ORDER BY symbol, at", iso(since))
        if not rows:
            return {}
        df = pd.DataFrame([tuple(r) for r in rows], columns=rows[0].keys())
        df["at"] = pd.to_datetime(df["at"], utc=True)
        saved = {s: g.drop(columns="symbol").set_index("at") for s, g in df.groupby("symbol") if s in self.cfg.etfs}
        # Si falta algún ETF (se agregó a config.toml), se baja todo de nuevo
        return saved if set(saved) >= set(self.cfg.etfs) else {}

    def _save(self, fresh: dict[str, pd.DataFrame]) -> None:
        with self.store.tx():
            for symbol, df in fresh.items():
                self.store.save_bars(symbol, df)


class ReplayExchange(Replay, Exchange):
    """La bolsa del pasado, para la demo."""

    def __init__(
        self, bars: dict[str, pd.DataFrame], strategies: tuple[Strategy, ...], start: datetime, end: datetime, half_spread: dict[str, float]
    ):
        super().__init__(strategies, days_of(max(bars.values(), key=len)))
        self.now, self.half_spread, self.prices = start, half_spread, {}
        self.prepared = {s.key: prepare(s, bars) for s in strategies}
        self.window = {s: df[(df.index >= start) & (df.index < end)] for s, df in bars.items()}

    def events(self, stops: Stops) -> Iterator[Prices]:
        """Cada vela pasa por su apertura y los stops tocados; la última del día, también por el cierre."""
        longest = max(self.window.values(), key=len)
        columns = ["open", "low", "close"]
        whole = {s: df[columns].reindex(longest.index).to_numpy() for s, df in self.window.items()}
        for i, (opened, minutes) in enumerate(zip(longest.index.to_pydatetime(), longest["minutes"])):
            bars = {s: b[i] for s, b in whole.items() if b[i, 0] > 0}  # IBIT recién existe desde 2024
            prices = {s: float(b[0]) for s, b in bars.items()}
            yield opened, prices
            for hit in falls({s: (b[0], b[1]) for s, b in bars.items()}, stops()):
                prices = {**prices, **hit}
                yield opened + timedelta(minutes=2), prices
            if minutes == LAST:
                yield opened + timedelta(minutes=4), {s: float(b[2]) for s, b in bars.items()}
