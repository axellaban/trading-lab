"""El horario de la bolsa de Nueva York y sus velas. Las cripto operan siempre; los ETF, solo con la bolsa abierta.

El día de bolsa se parte en velas de media hora, y la última se corta 5 minutos antes del cierre: ahí se toma la
última decisión del día, con tiempo de sobra para que la orden se ejecute.

    9:30   10:00   10:30   ...   15:30      15:55  16:00
      |------|-------|---- ... ----|----------|------|
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import NamedTuple
from zoneinfo import ZoneInfo

import pandas as pd

NY = ZoneInfo("America/New_York")
HALF_HOUR = timedelta(minutes=30)
LAST_CALL = timedelta(minutes=5)

# Cuánto dura cada vela. Con eso alcanza para saber qué parte del día es.
FULL, BEFORE_LAST, LAST = 30, 25, 5


class Day(NamedTuple):
    """Un día de bolsa, en hora UTC. Hay unos tres por año que cierran a las 13:00."""

    opens: datetime
    closes: datetime

    @property
    def last_call(self) -> datetime:
        return self.closes - LAST_CALL

    def starts(self) -> list[datetime]:
        """Cuándo empieza cada vela. Desde la segunda, también son las horas en que se decide."""
        out, moment = [], self.opens
        while moment < self.last_call:
            out.append(moment)
            moment += HALF_HOUR
        return [*out, self.last_call]


class Sessions:
    """Los días de bolsa que se conocen, en orden."""

    def __init__(self, days: Iterable[Day] = ()):
        self.days = sorted(days)
        self._opens = [d.opens for d in self.days]

    def _latest(self, now: datetime) -> int:
        """Posición del último día que ya abrió (-1 si ninguno)."""
        return bisect_right(self._opens, now) - 1

    def current(self, now: datetime) -> Day | None:
        """El día en curso, si la bolsa está abierta."""
        i = self._latest(now)
        return self.days[i] if i >= 0 and now < self.days[i].closes else None

    def next_open(self, now: datetime) -> datetime | None:
        i = self._latest(now) + 1
        return self._opens[i] if i < len(self.days) else None

    def last_moment(self, now: datetime) -> datetime | None:
        """La última hora de decisión que ya pasó: 10:00, 10:30, ..., 15:30 o 15:55."""
        for i in range(self._latest(now), -1, -1):
            past = [t for t in self.days[i].starts()[1:] if t <= now]
            if past:
                return past[-1]
        return None

    def ahead(self, now: datetime, days: int) -> Day | None:
        """El día de bolsa que viene `days` ruedas después del que está en curso en ese momento."""
        i = self._latest(now)
        return self.days[i + days] if i >= 0 and i + days < len(self.days) else None

    def grid(self, first: datetime, last: datetime) -> pd.DataFrame:
        """Las velas que empiezan entre dos momentos, y cuántos minutos dura cada una."""
        rows = []
        for day in self.days[max(0, self._latest(first)) : self._latest(last) + 1]:
            starts = day.starts()
            rows += [(a, b - a) for a, b in zip(starts, [*starts[1:], day.closes]) if first <= a <= last]
        index = pd.DatetimeIndex([a for a, _ in rows], tz="UTC")
        return pd.DataFrame({"minutes": [length // timedelta(minutes=1) for _, length in rows]}, index=index)


def days_of(bars: pd.DataFrame) -> Sessions:
    """Reconstruye el calendario a partir de velas ya armadas (para el backtest y la demo)."""
    starts = bars.index[trading_day(bars).diff().fillna(1) > 0]
    ends = ends_at(bars)[bars["minutes"] == LAST]
    return Sessions(Day(a.to_pydatetime(), b.to_pydatetime()) for a, b in zip(starts, ends, strict=True))


def condense(df: pd.DataFrame, sessions: Sessions, since: datetime | None = None, until: datetime | None = None) -> pd.DataFrame:
    """Junta velas de 5 minutos en las velas del día, desde `since` y hasta las que empezaron antes de `until`.

    Descarta lo de antes de la apertura y lo de después del cierre. Si en alguna vela no hubo ni una operación,
    repite el último precio.
    """
    grid = sessions.grid(since or df.index[0], until - timedelta(seconds=1) if until else df.index[-1])
    at = grid.index.searchsorted(df.index, side="right") - 1
    inside = (at >= 0) & (df.index < ends_at(grid)[at])
    df, at = df[inside], at[inside]
    groups = df.assign(money=df["vwap"] * df["volume"]).groupby(at)
    out = groups.agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "money": "sum"})
    out = out.reindex(range(len(grid))).set_index(grid.index)
    volume, close = out["volume"].fillna(0.0), out["close"].ffill().fillna(out["open"].bfill())
    out = out.assign(volume=volume, close=close, **{c: out[c].fillna(close) for c in ("open", "high", "low")})
    out["vwap"] = (out.pop("money") / volume.where(volume > 0)).fillna(close)
    return out.assign(minutes=grid["minutes"])


# ------------------------------------------------------------------ cuentas dentro del día


def trading_day(bars: pd.DataFrame) -> pd.Series:
    """A qué día de bolsa pertenece cada vela: 0, 1, 2..."""
    return pd.Series(pd.factorize(bars.index.tz_convert(NY).normalize())[0], index=bars.index)


def ends_at(bars: pd.DataFrame) -> pd.DatetimeIndex:
    """Cuándo cierra cada vela."""
    return bars.index + pd.to_timedelta(bars["minutes"].to_numpy(), unit="min")


def time_of_day(bars: pd.DataFrame) -> pd.Series:
    """Minutos desde la apertura hasta el cierre de cada vela."""
    opened = bars.index.to_series().groupby(trading_day(bars)).transform("first")
    return ((ends_at(bars) - pd.DatetimeIndex(opened)).total_seconds() / 60).to_series(bars.index)


def day_so_far(bars: pd.DataFrame) -> pd.DataFrame:
    """Lo que se sabe del día al cerrar cada vela: apertura, máximo, mínimo, precio promedio (VWAP) y cierre de ayer."""
    day = trading_day(bars)
    money, volume = (bars["vwap"] * bars["volume"]).groupby(day).cumsum(), bars["volume"].groupby(day).cumsum()
    return pd.DataFrame({
        "open": bars["open"].groupby(day).transform("first"),
        "high": bars["high"].groupby(day).cummax(),
        "low": bars["low"].groupby(day).cummin(),
        "vwap": (money / volume.where(volume > 0)).fillna(bars["close"]),
        "before": day.map(bars["close"].groupby(day).last().shift()),
    })  # fmt: skip
