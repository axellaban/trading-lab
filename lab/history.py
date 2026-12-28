"""Velas históricas para el backtest: archivos en historial/, una moneda o un ETF por archivo."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from .config import ROOT, Config, is_etf
from .indicators import full_grid

HISTORY = ROOT / "historial"
SOURCE = "cripto, Binance (pares contra USDT, velas de 15 minutos); ETF, Alpaca (todas las bolsas, velas de media hora)"


def path_for(symbol: str) -> Path:
    return HISTORY / f"{symbol.replace('/', '-')}.parquet"


def available(cfg: Config) -> tuple[str, ...]:
    """Las monedas, y los ETF si están sus precios: no vienen en el repositorio, porque Alpaca los da para uso personal."""
    return cfg.symbols + (cfg.etfs if any(path_for(s).exists() for s in cfg.etfs) else ())


def load_history(symbols: tuple[str, ...]) -> dict[str, pd.DataFrame]:
    """Carga las velas de cada moneda (15 minutos, sin huecos) y de cada ETF (las del día de bolsa, ver sessions.py)."""
    missing = [s for s in symbols if not path_for(s).exists()]
    if missing:
        raise FileNotFoundError(f"No hay historial para {', '.join(missing)}. Sacalas de config.toml o agregá el archivo.")
    out = {}
    for symbol in symbols:
        df = pd.read_parquet(path_for(symbol))
        prices = df.astype(dict.fromkeys(df.columns.drop("minutes", errors="ignore"), "float64"))
        out[symbol] = prices if is_etf(symbol) else full_grid(prices)
    return out
