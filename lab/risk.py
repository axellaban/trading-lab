"""Cuánto comprar y cuándo salir. Lo usan igual el backtest y el bot."""

from __future__ import annotations

from dataclasses import dataclass


def position_size(equity: float, free_cash: float, price: float, stop: float, risk: float, max_positions: int) -> float:
    """Dólares a invertir para que, si salta el stop, se pierda `risk` de la cuenta.

    Nunca pone más de una porción (cuenta / max_positions) ni usa plata que no tiene.
    """
    distance = (price - stop) / price
    if distance <= 0 or equity <= 0:
        return 0.0
    return max(0.0, min(equity * risk / distance, equity / max_positions, free_cash))


def fixed_share(equity: float, free_cash: float, share: float) -> float:
    """Dólares a invertir cuando la estrategia pone siempre una parte de la cuenta (las de bolsa)."""
    return max(0.0, min(equity * share, free_cash)) if share == share else 0.0


def net_result(qty: float, price: float, cost: float, fee: float) -> float:
    """Ganancia o pérdida si se vende a ese precio, descontando la comisión de la compra y la de la venta."""
    return qty * (1 - fee) * price * (1 - fee) - cost


def daily_loss_reached(closed_today: float, equity: float, limit: float) -> bool:
    """Freno diario: ¿lo que se cerró hoy ya perdió más que el límite?"""
    return closed_today <= -limit * equity


@dataclass
class ExitPlan:
    """El stop de una posición y su evolución. Solo se mueve a favor, nunca en contra."""

    stop: float
    highest: float
    trail_atr: float | None

    def on_candle_close(self, high: float, atr: float) -> None:
        """Al cerrar cada vela, el stop sube siguiendo al máximo alcanzado."""
        self.highest = max(self.highest, high)
        if self.trail_atr is not None and atr > 0:
            self.stop = max(self.stop, self.highest - self.trail_atr * atr)
