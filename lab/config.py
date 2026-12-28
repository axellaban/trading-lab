"""Lee config.toml y .env. Es el único lugar que conoce rutas y claves."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import tomllib

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "datos"  # base de datos, velas descargadas y registro (no se sube a git)
RESULTS = ROOT / "resultados"  # backtests ya calculados (sí se suben)


def is_etf(symbol: str) -> bool:
    """Las monedas se escriben con barra (BTC/USD); los ETF, sin barra (SPY)."""
    return "/" not in symbol


@dataclass(frozen=True)
class Config:
    capital: float
    symbols: tuple[str, ...]  # monedas
    etfs: tuple[str, ...]
    half_spread: dict[str, float]  # por activo, lo que se pierde por lado entre el precio que ves y el que te dan
    risk_per_trade: float
    max_positions: int
    max_spread: float
    max_daily_loss: float
    fee: float  # comisión por lado en cripto
    tick_seconds: float

    def fee_for(self, symbol: str) -> float:
        """Alpaca cobra comisión en cripto, y no en ETF."""
        return 0.0 if is_etf(symbol) else self.fee


def load_config(path: Path | None = None) -> Config:
    # utf-8-sig: el Bloc de notas de Windows a veces agrega una marca invisible al principio
    raw = tomllib.loads((path or ROOT / "config.toml").read_text(encoding="utf-8-sig"))
    cfg = Config(
        capital=float(raw["cuenta"]["capital_por_estrategia"]),
        symbols=tuple(raw["monedas"]),
        etfs=tuple(raw["etf"]),
        half_spread={symbol: float(cost) for symbol, cost in (raw["monedas"] | raw["etf"]).items()},
        risk_per_trade=float(raw["riesgo"]["riesgo_por_operacion"]),
        max_positions=int(raw["riesgo"]["max_posiciones"]),
        max_spread=float(raw["riesgo"]["max_spread"]),
        max_daily_loss=float(raw["riesgo"]["perdida_diaria_max"]),
        fee=float(raw["costos"]["comision"]),
        tick_seconds=float(raw["bot"]["segundos_entre_ciclos"]),
    )
    if not 0 < cfg.risk_per_trade <= 0.05:
        raise ValueError("riesgo_por_operacion debe estar entre 0 y 0.05 (5%).")
    if cfg.capital <= 0 or cfg.max_positions < 1 or not cfg.symbols or not cfg.etfs:
        raise ValueError("Revisá config.toml: capital, max_posiciones, monedas y etf no pueden estar vacíos.")
    if not all(0 <= cost < 0.02 for cost in cfg.half_spread.values()):
        raise ValueError("Revisá los costos por lado en config.toml: van como fracción (0,2% se escribe 0.0020).")
    if any(map(is_etf, cfg.symbols)) or not all(map(is_etf, cfg.etfs)):
        raise ValueError("En config.toml, las monedas van en [monedas] y con barra (BTC/USD); los ETF, en [etf] y sin barra (SPY).")
    if "BTC/USD" not in cfg.symbols:
        raise ValueError("BTC/USD tiene que estar en monedas: las estrategias lo usan como termómetro del mercado.")
    return cfg


class KeysError(RuntimeError):
    """Faltan las claves o no son de paper trading."""


def load_keys(path: Path = ROOT / ".env") -> tuple[str, str]:
    """Devuelve (clave, secreto) de Alpaca Paper. Rechaza claves de dinero real."""
    env = dict(os.environ)
    if not path.exists() and path.with_name(".env.txt").exists():
        raise KeysError("El archivo se guardó como .env.txt. Cambiale el nombre a .env (sin .txt).")
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                name, value = line.split("=", 1)
                env[name.strip()] = value.strip().strip("\"'")
    key, secret = env.get("ALPACA_API_KEY", ""), env.get("ALPACA_SECRET_KEY", "")
    if not key or not secret or "tu_clave" in key:
        raise KeysError("Faltan las claves. Copiá .env.example como .env y pegá tus claves de Alpaca Paper.")
    if not key.startswith("PK"):
        raise KeysError(
            "Esa clave no es de Paper Trading (las de paper empiezan con PK). "
            "Este sistema solo opera con dinero ficticio."
        )
    return key, secret
