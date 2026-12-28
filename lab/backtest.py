"""Backtest: qué habría pasado, con las mismas reglas del bot y pagando todos los costos.

Supuestos, siempre del lado pesimista:
- La señal se decide al cierre de una vela y se compra en la apertura de la siguiente.
- Se compra al precio de venta y se vende al de compra (esa diferencia es un costo), más la comisión en cripto.
- Si el precio abre por debajo del stop, se vende a ese precio peor, no al del stop.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from pathlib import Path
from typing import NamedTuple

import numpy as np
import pandas as pd

from .config import Config, is_etf
from .indicators import HOURS, atr, resample
from .risk import ExitPlan, daily_loss_reached, fixed_share, position_size
from .sessions import BEFORE_LAST, FULL, LAST, ends_at, trading_day
from .strategies import STRATEGIES, Check, DayView, Strategy, build_view, entries, market_climate
from .text import pct


class Period(NamedTuple):
    name: str
    start: str
    end: str
    exam: tuple[str, ...]  # para qué mercados fue examen: nadie había mirado estos años al inventar sus estrategias


PERIODS = {
    "2017-2021": Period("Nov 2017 a feb 2021", "2017-11-01", "2021-02-15", ("cripto",)),
    "2021-2023": Period("Feb 2021 a dic 2023", "2021-02-15", "2024-01-01", ()),
    "2024-2025": Period("Ene 2024 a jun 2025", "2024-01-01", "2025-07-01", ("bolsa",)),
    "2025-2026": Period("Jul 2025 a dic 2026", "2025-07-01", "2026-12-26", ("cripto", "bolsa")),
}
LATEST = list(PERIODS)[-1]  # el que se reserva para examinar las ideas nuevas
REFERENCES = {"BTC/USD": "Comprar BTC y esperar", "SPY": "Comprar SPY y esperar"}


@dataclass
class Prepared:
    """Velas, señales y condiciones de una moneda o un ETF, listas para usar. Una posición por vela en cada lista."""

    df: pd.DataFrame
    closes: pd.DatetimeIndex  # cuándo cierra cada vela
    signal: np.ndarray  # ¿al cerrar esta vela hay que comprar?
    until: np.ndarray  # si se compró por esta señal, en la apertura de qué vela se vende por tiempo
    atr: np.ndarray
    checks: list[Check]
    # Solo en las de bolsa
    decides: np.ndarray | None = None  # ¿al cerrar esta vela se toma una decisión?
    leave: np.ndarray | None = None  # ¿hay que vender lo que haya?
    size: np.ndarray | None = None  # qué parte de la cuenta poner

    @cached_property
    def first(self) -> float:
        """Comienzo de la primera vela, en segundos."""
        return self.df.index[0].timestamp()

    @cached_property
    def moments(self) -> list[datetime]:
        """Las horas en que se decidió algo (solo en las de bolsa)."""
        return list(self.closes[self.decides].to_pydatetime())


def prepare(strategy: Strategy, candles: dict[str, pd.DataFrame]) -> dict[str, Prepared]:
    """Calcula las señales de una estrategia. El bot en vivo llama a esta misma función."""
    if strategy.session:
        return {symbol: _prepare_etf(strategy, symbol, candles) for symbol in strategy.session.symbols if symbol in candles}
    btc = candles["BTC/USD"]
    climate = market_climate(resample(btc, "1h"))
    step = pd.Timedelta(hours=HOURS[strategy.timeframe])
    limit = strategy.max_hours / HOURS[strategy.timeframe] if strategy.max_hours else np.inf
    out = {}
    for symbol, base in candles.items():
        if is_etf(symbol):
            continue
        view = build_view(strategy, base, btc, climate)
        checks = strategy.rules(view)
        until = np.arange(len(view.df)) + 1 + limit
        out[symbol] = Prepared(view.df, view.df.index + step, entries(checks).to_numpy(), until, atr(view.df).to_numpy(), checks)
    return out


def _prepare_etf(strategy: Strategy, symbol: str, bars: dict[str, pd.DataFrame]) -> Prepared:
    session, df = strategy.session, bars[symbol]
    if session.guide and session.guide not in bars:
        raise ValueError(f"{strategy.name} necesita que {session.guide} esté en la sección [etf] de config.toml.")
    view = DayView(bars[session.guide or symbol], symbol)
    if not view.df.index.equals(df.index):
        raise ValueError(f"Las velas de {session.guide} y {symbol} no coinciden.")
    minutes, checks = df["minutes"].to_numpy(), strategy.rules(view)
    decides = minutes == (BEFORE_LAST if session.at_close else FULL)
    buy = entries(checks).to_numpy()
    leave = ~buy if session.leave is None else entries(session.leave(view)).to_numpy()
    # Vende por tiempo en la primera vela de aquel día, o en la última (5 minutos antes del cierre)
    day = trading_day(df).to_numpy()
    target = np.flatnonzero(np.diff(day, prepend=-1)) if session.at_open else np.flatnonzero(minutes == LAST)
    until = np.append(target, [np.inf] * (session.days + 1))[day + session.days]
    size = np.broadcast_to(session.size(view), len(df))
    return Prepared(df, ends_at(df), buy & decides, until, np.zeros(len(df)), checks, decides, leave & decides, size)


def _simulate_exit(strategy: Strategy, p: Prepared, i: int, entry: float, stop: float) -> tuple[int, float, str]:
    """Compró en la apertura de la vela i. Avanza hasta salir y devuelve (vela, precio, motivo)."""
    opens, highs, lows, closes = (p.df[c].to_numpy() for c in ("open", "high", "low", "close"))
    plan = ExitPlan(stop, entry, strategy.trail_atr)
    last = len(opens) - 1
    for j in range(i, last + 1):
        if j == p.until[i - 1]:
            return j, opens[j], "tiempo"
        if opens[j] <= plan.stop:
            return j, opens[j], "stop"
        if lows[j] <= plan.stop:
            return j, plan.stop, "stop"
        plan.on_candle_close(highs[j], p.atr[j])
        if p.leave is not None and p.leave[j] and j < last:
            return j + 1, opens[j + 1], "señal"
    return last, closes[last], "abierta"


def run(
    strategy: Strategy, prepared: dict[str, Prepared], cfg: Config, start: str | None = None, end: str | None = None
) -> pd.DataFrame:
    """Simula la cuenta virtual de una estrategia y devuelve sus operaciones."""
    session = strategy.session
    lo = pd.Timestamp(start or "2000-01-01", tz="UTC")
    hi = pd.Timestamp(end or "2100-01-01", tz="UTC")
    signals = []
    for order, (symbol, p) in enumerate(prepared.items()):
        for i in np.flatnonzero(p.signal[:-1]):
            when = p.closes[i]
            if lo <= when < hi:
                signals.append((when, order, symbol, i))
    signals.sort(key=lambda s: s[:2])

    equity, trades = cfg.capital, []
    open_trades: list[dict] = []
    closed_on = defaultdict(list)  # día -> operaciones que cerraron ese día
    for when, _, symbol, i in signals:
        for t in [t for t in open_trades if t["cierre"] <= when]:
            equity += t["pnl"]
            open_trades.remove(t)
        if any(t["moneda"] == symbol for t in open_trades) or (not session and len(open_trades) >= cfg.max_positions):
            continue
        today = sum(t["pnl"] for t in closed_on[when.floor("D")] if t["cierre"] <= when)
        if daily_loss_reached(today, equity, cfg.max_daily_loss):
            continue
        p = prepared[symbol]
        price = p.df["open"].iat[i + 1] * (1 + cfg.half_spread[symbol])
        distance = price * session.stop if session else strategy.stop_atr * p.atr[i]
        if not 0 < distance < price:
            continue
        stop, fee = price - distance, cfg.fee_for(symbol)
        free = equity - sum(t["invertido"] for t in open_trades)
        if session:
            invested = fixed_share(equity, free, p.size[i])
        else:
            invested = position_size(equity, free, price, stop, cfg.risk_per_trade, cfg.max_positions)
        if invested < 10:
            continue
        j, exit_price, reason = _simulate_exit(strategy, p, i + 1, price, stop)
        exit_price *= 1 - cfg.half_spread[symbol]
        qty = invested / (price * (1 + fee))
        pnl = qty * exit_price * (1 - fee) - invested
        trade = {
            "estrategia": strategy.key,
            "moneda": symbol,
            "apertura": when,
            "cierre": p.df.index[j] if reason in ("tiempo", "señal") else p.closes[j],
            "entrada": price,
            "salida": exit_price,
            "stop_inicial": stop,
            "invertido": invested,
            "cantidad": qty,
            "pnl": pnl,
            "retorno": pnl / invested,
            "motivo": reason,
        }
        open_trades.append(trade)
        trades.append(trade)
        closed_on[trade["cierre"].floor("D")].append(trade)
    return pd.DataFrame(trades)


def daily_equity(trades: pd.DataFrame, prepared: dict[str, Prepared], cfg: Config, start: str, end: str) -> pd.Series:
    """Valor de la cuenta al cierre de cada día, contando también las posiciones abiertas."""
    days = pd.date_range(start, end, freq="D", tz="UTC")
    equity = pd.Series(cfg.capital, index=days, dtype=float)
    # Precio de la última vela cerrada antes de cada medianoche
    before = days - pd.Timedelta(seconds=1)
    midnight = {s: p.df["close"].reindex(before, method="ffill").to_numpy() for s, p in prepared.items()}
    for t in trades.itertuples():
        equity[days >= t.cierre] += t.pnl
        held = (days >= t.apertura) & (days < t.cierre)
        if held.any():
            equity[held] += t.cantidad * midnight[t.moneda][held] * (1 - cfg.half_spread[t.moneda]) * (1 - cfg.fee_for(t.moneda)) - t.invertido
    return equity


def metrics(trades: pd.DataFrame, equity: pd.Series) -> dict[str, float]:
    """Los números que importan de una cuenta."""
    out = {
        "operaciones": len(trades),
        "retorno": float(equity.iloc[-1] / equity.iloc[0] - 1),
        "caida_max": float((equity / equity.cummax() - 1).min()),
        "acierto": float("nan"),
        "neto_por_operacion": float("nan"),
        "factor_ganancia": float("nan"),
        "horas": float("nan"),
        "confianza": float("nan"),
    }
    if trades.empty:
        return out
    ret = trades["retorno"]
    gains, losses = ret[ret > 0].sum(), -ret[ret < 0].sum()
    # t agrupado por día: las monedas se mueven juntas, 5 compras el mismo día no son 5 pruebas
    by_day = ret.groupby(trades["apertura"].dt.floor("D")).sum()
    spread = float(np.sqrt((by_day**2).sum()))
    out.update(
        acierto=float((ret > 0).mean()),
        neto_por_operacion=float(ret.mean()),
        factor_ganancia=float(gains / losses) if losses > 0 else float("inf"),
        horas=float((trades["cierre"] - trades["apertura"]).dt.total_seconds().mean() / 3600),
        confianza=float(ret.sum() / spread) if spread > 0 else float("nan"),
    )
    return out


def _hold(prices: pd.Series, capital: float, start: str, end: str) -> pd.Series:
    """Valor de la cuenta si se hubiera comprado al principio y no se hubiera tocado más."""
    days = pd.date_range(start, end, freq="D", tz="UTC")
    held = prices.reindex(days - pd.Timedelta(seconds=1), method="ffill")
    return pd.Series(held.to_numpy() / held.iloc[0] * capital, index=days)


def run_all(
    history: dict[str, pd.DataFrame],
    cfg: Config,
    source: str,
    strategies: tuple[Strategy, ...] = STRATEGIES,
    periods: dict[str, Period] = PERIODS,
) -> dict:
    """Corre las estrategias en cada período. Todos arrancan de cero, con la cuenta llena."""
    accounts: dict[str, dict[str, pd.Series]] = {s.key: {} for s in strategies}
    trades: dict[str, dict[str, pd.DataFrame]] = {s.key: {} for s in strategies}
    for s in strategies:
        prepared = prepare(s, history)
        for k, p in periods.items():
            trades[s.key][k] = run(s, prepared, cfg, p.start, p.end).assign(periodo=k)
            accounts[s.key][k] = daily_equity(trades[s.key][k], prepared, cfg, p.start, p.end)
    accounts["total"] = {k: sum(accounts[s.key][k] for s in strategies) for k in periods}
    trades["total"] = {k: pd.concat([trades[s.key][k] for s in strategies], ignore_index=True) for k in periods}
    results = {key: {k: metrics(trades[key][k], accounts[key][k]) for k in periods} for key in accounts}
    held = {r: {k: _hold(history[r]["close"], cfg.capital, p.start, p.end) for k, p in periods.items()} for r in REFERENCES if r in history}
    summary = {
        "fuente": source,
        "capital": cfg.capital,
        "costo_por_lado": {s: round(cfg.fee_for(s) + cfg.half_spread[s], 6) for s in cfg.symbols + cfg.etfs},
        "periodos": {k: {"nombre": p.name, "desde": p.start, "hasta": p.end, "examen": list(p.exam)} for k, p in periods.items()},
        "mercados": {s.key: s.market for s in strategies},
        "estrategias": {s.key: results[s.key] for s in strategies},
        "total": results["total"],
        "referencias": {r: {k: _hold_metrics(curve) for k, curve in by_period.items()} for r, by_period in held.items()},
    }
    curves = [
        pd.DataFrame({"fecha": curve.index, "periodo": k, "cuenta": key, "valor": curve.to_numpy()})
        for key, by_period in (accounts | held).items()
        if key != "total"
        for k, curve in by_period.items()
    ]
    return {
        "resumen": summary,
        "operaciones": pd.concat(list(trades["total"].values()), ignore_index=True),
        "curvas": pd.concat(curves, ignore_index=True),
    }


def _hold_metrics(curve: pd.Series) -> dict[str, float]:
    return {"retorno": float(curve.iloc[-1] / curve.iloc[0] - 1), "caida_max": float((curve / curve.cummax() - 1).min())}


def costs_text(summary: dict) -> str:
    """Cuánto cuesta cada lado de una operación, de lo más barato a lo más caro."""
    parts = []
    for kind, chosen in (("cripto", False), ("ETF", True)):
        costs = {s: c for s, c in summary["costo_por_lado"].items() if is_etf(s) == chosen}
        if costs:
            low, high = min(costs, key=costs.get), max(costs, key=costs.get)
            ends = [f"{pct(costs[s], 2, sign=False)} ({s.split('/')[0]})" for s in (low, high)]
            parts.append(f"entre {ends[0]} y {ends[1]} por lado en {kind}")
    return "; ".join(parts)


def save(result: dict, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    text = json.dumps(result["resumen"], ensure_ascii=False, indent=2)
    (folder / "resumen.json").write_text(text, encoding="utf-8")
    for name, decimals in (("operaciones", 6), ("curvas", 2)):
        table = result[name]
        table = table.round({c: decimals for c in table.select_dtypes("number")})
        table.to_csv(folder / f"{name}.csv", index=False, encoding="utf-8")
