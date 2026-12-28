"""Lo que el bot necesita de un broker, y un broker simulado que cumple lo mismo sin internet."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


class BrokerError(RuntimeError):
    """No se pudo saber o hacer algo. Significa "no sé", NUNCA "la posición está cerrada"."""


class OrderRejected(BrokerError):
    """El broker contestó que no: esa orden no existe ni va a existir."""


@dataclass(frozen=True)
class Quote:
    bid: float  # lo que te pagan si vendés ya
    ask: float  # lo que pagás si comprás ya
    at: datetime

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread(self) -> float:
        return (self.ask - self.bid) / self.mid


@dataclass(frozen=True)
class OrderState:
    status: str  # enviada (sigue viva) | ejecutada | cancelada | rechazada
    filled_qty: float
    filled_price: float | None
    note: str = ""


@dataclass(frozen=True)
class Rules:
    """Mínimos que exige el broker para una moneda o un ETF."""

    min_qty: float = 1e-9
    step: float = 1e-9
    price_step: float = 1e-9
    guard_step: float | None = None  # de a cuánto acepta stops de respaldo, si no es igual que `step`


def round_down(value: float, step: float) -> float:
    """Redondea hacia abajo al múltiplo permitido (nunca vender más de lo que hay)."""
    digits = max(0, -math.floor(math.log10(step) + 1e-9))
    return round(math.floor(value / step + 1e-6) * step, digits + 1)


class Broker(Protocol):
    name: str
    guards: bool  # ¿puede dejar un stop de respaldo que funcione aunque el bot esté apagado?

    def market(self, client_id: str, symbol: str, side: str, qty: float) -> None: ...

    def stop_limit(self, client_id: str, symbol: str, qty: float, stop: float, limit: float) -> None: ...

    def order(self, client_id: str) -> OrderState | None:
        """Estado de una orden nuestra. None = el broker nunca la recibió."""

    def open_orders(self) -> set[str]: ...

    def cancel(self, client_id: str) -> None: ...

    def holdings(self) -> dict[str, float]: ...

    def rules(self, symbol: str) -> Rules: ...


class SimBroker:
    """Compra al precio de venta y vende al de compra, al instante. No cobra comisión: la descuenta el libro."""

    name = "Simulado"
    guards = False

    def __init__(self, quotes: Callable[[], dict[str, Quote]]):
        self._quotes = quotes
        self._orders: dict[str, dict] = {}

    def market(self, client_id: str, symbol: str, side: str, qty: float) -> None:
        if client_id in self._orders:
            return
        quote = self._quotes()[symbol]
        price = quote.ask if side == "buy" else quote.bid
        if side == "sell" and qty > self.holdings().get(symbol, 0.0) * (1 + 1e-9):
            raise OrderRejected("no hay suficiente para vender")
        self._orders[client_id] = {"symbol": symbol, "side": side, "state": OrderState("ejecutada", qty, price)}

    def stop_limit(self, client_id: str, symbol: str, qty: float, stop: float, limit: float) -> None:
        raise NotImplementedError("el simulador vive dentro del bot: un stop de respaldo no protegería de nada")

    def restore(self, orders: list) -> None:
        """Al reiniciar, recupera del libro lo que ya se había ejecutado."""
        for o in orders:
            side = "buy" if o["kind"] == "compra" else "sell"
            state = OrderState("ejecutada", o["filled_qty"], o["filled_price"])
            self._orders[o["client_id"]] = {"symbol": o["symbol"], "side": side, "state": state}

    def order(self, client_id: str) -> OrderState | None:
        found = self._orders.get(client_id)
        return found["state"] if found else None

    def open_orders(self) -> set[str]:
        return set()

    def cancel(self, client_id: str) -> None:
        """Acá todo se ejecuta al instante: nunca hay nada para cancelar."""

    def holdings(self) -> dict[str, float]:
        held: dict[str, float] = {}
        for o in self._orders.values():
            sign = 1 if o["side"] == "buy" else -1
            held[o["symbol"]] = held.get(o["symbol"], 0.0) + sign * o["state"].filled_qty
        return {s: q for s, q in held.items() if q > 1e-12}

    def rules(self, symbol: str) -> Rules:
        return Rules()
