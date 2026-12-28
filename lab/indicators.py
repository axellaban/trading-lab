"""Indicadores técnicos. Cada valor usa solo velas pasadas: nunca miran el futuro."""

from __future__ import annotations

import numpy as np
import pandas as pd

HOURS = {"15min": 0.25, "1h": 1.0, "2h": 2.0, "4h": 4.0}


def ema(series: pd.Series, period: int) -> pd.Series:
    """Media móvil exponencial: promedio que le da más peso a lo reciente."""
    return series.ewm(span=period, adjust=False).mean()


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Average True Range: cuánto se mueve el precio, en promedio, por vela."""
    prev = df["close"].shift().fillna(df["open"])  # la primera vela no tiene cierre anterior
    true_range = np.maximum(df["high"] - df["low"], np.maximum((df["high"] - prev).abs(), (df["low"] - prev).abs()))
    return pd.Series(true_range, index=df.index).ewm(alpha=1 / period, adjust=False).mean()


def rsi(series: pd.Series, period: int) -> pd.Series:
    """De 0 a 100: cerca de 0 = viene cayendo sin parar; cerca de 100 = subiendo sin parar."""
    change = series.diff()
    up = change.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    down = (-change.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    return 100 * up / (up + down)


def full_grid(df: pd.DataFrame, timeframe: str = "15min") -> pd.DataFrame:
    """Completa velas faltantes (sin operaciones) repitiendo el último cierre.

    Sin esto, "hace 4 velas" podría significar hace 1 hora o hace 3.
    """
    if df.empty:
        return df
    grid = pd.date_range(df.index[0], df.index[-1], freq=timeframe)
    if len(grid) == len(df):
        return df
    df = df.reindex(grid)
    close = df["close"].ffill()
    return df.assign(close=close, **{c: df[c].fillna(close) for c in ("open", "high", "low")})


def resample(df: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    """Junta velas chicas en velas más grandes (por ejemplo, 15 minutos -> 2 horas)."""
    rules = {"open": "first", "high": "max", "low": "min", "close": "last"}
    return df.resample(timeframe, label="left", closed="left").agg(rules).dropna()


def align(series: pd.Series, source_tf: str, index: pd.DatetimeIndex, target_tf: str) -> pd.Series:
    """Lleva una serie a otra temporalidad usando solo velas ya CERRADAS en ese momento."""
    closed = series.copy()
    closed.index = closed.index + pd.Timedelta(hours=HOURS[source_tf])
    closes_at = index + pd.Timedelta(hours=HOURS[target_tf])
    return pd.Series(closed.reindex(closes_at, method="ffill").to_numpy(), index=index)
