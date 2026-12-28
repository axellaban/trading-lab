"""Números y tiempos escritos como en Argentina: 1.234,56 y 12,5%."""

from __future__ import annotations

import math
from datetime import datetime, timedelta

WEEKDAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_SWAP = str.maketrans(",.", ".,")


def swap(text: str) -> str:
    """Pasa un número ya escrito en formato inglés (1,234.5) al nuestro (1.234,5)."""
    return text.translate(_SWAP)


def num(value: float, decimals: int = 0, sign: bool = False) -> str:
    if value != value:
        return "-"
    text = f"{value:{'+' if sign else ''},.{decimals}f}"
    if not text.strip("+-0.,"):
        text = text.lstrip("+-")  # nada de "-0"
    return swap(text)


def pct(value: float, decimals: int = 1, sign: bool = True) -> str:
    return "-" if value != value else num(value * 100, decimals, sign) + "%"


def price(value: float) -> str:
    """Con los decimales que hacen falta: 97.123, 2.092,64 o 0,13245."""
    size = abs(value)
    if value != value:
        return "-"
    if size >= 10_000:
        return num(value)
    if size >= 10:
        return num(value, 2)
    if size >= 1 or size == 0:
        return num(value, 3)
    return num(value, 4 - math.floor(math.log10(size))).rstrip("0")  # cinco cifras que importan


def length(delta: timedelta) -> str:
    """Una duración en palabras: 45 minutos, 6 horas, 3 días."""
    minutes = abs(delta.total_seconds()) / 60
    if minutes < 100:
        amount, unit = round(minutes), "minuto"
    elif minutes < 48 * 60:
        amount, unit = round(minutes / 60), "hora"
    else:
        amount, unit = round(minutes / 1440), "día"
    return f"{amount} {unit}{'' if amount == 1 else 's'}"


def when(moment: datetime, now: datetime) -> str:
    """Un momento cercano, en la hora de esta compu: "hoy a las 11:30" o "el lunes a las 11:30"."""
    there, here = moment.astimezone(), now.astimezone()
    day = {0: "hoy", 1: "mañana"}.get((there.date() - here.date()).days, f"el {WEEKDAYS[there.weekday()]}")
    return f"{day} a las {there:%H:%M}"
