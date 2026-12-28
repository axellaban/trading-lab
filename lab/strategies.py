"""Las estrategias.

Cada una es una función que recibe lo que se ve en el mercado y devuelve una lista de
condiciones (Check). Compra cuando se cumplen TODAS al cierre de una vela. Las salidas
(stop, trailing, tiempo máximo) se declaran al lado.

Hay dos clases: las de cripto operan a toda hora, y las de bolsa (las que tienen `session`)
compran ETF solo con la bolsa de Nueva York abierta.

El backtest y el bot en vivo usan exactamente estas mismas funciones.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
import pandas as pd

from .indicators import HOURS, align, ema, resample, rsi
from .sessions import BEFORE_LAST, LAST, day_so_far, time_of_day, trading_day
from .text import swap


@dataclass(frozen=True)
class Check:
    """Una condición: el valor actual contra lo que hace falta. El tablero la muestra tal cual."""

    label: str
    value: pd.Series
    op: str  # ">" o "<"
    limit: float
    fmt: str = "{:+.1%}"

    @property
    def ok(self) -> pd.Series:
        return self.value > self.limit if self.op == ">" else self.value < self.limit

    @property
    def asked(self) -> str:
        """Lo que hace falta, en palabras: "más de 80%"."""
        return f"{'más' if self.op == '>' else 'menos'} de {swap(self.fmt.format(self.limit)) if self.limit else 0}"


@dataclass(frozen=True)
class View:
    """Lo que ve una estrategia de cripto: las velas de una moneda, las de BTC y el clima general."""

    df: pd.DataFrame
    btc: pd.DataFrame
    climate: pd.DataFrame  # columnas: distance, slope (BTC contra su media de 50 días)
    timeframe: str


@dataclass(frozen=True)
class DayView:
    """Lo que ve una estrategia de bolsa: las velas del ETF que mira y cuál compraría."""

    df: pd.DataFrame
    symbol: str


@dataclass(frozen=True)
class Session:
    """Lo propio de las estrategias de bolsa: qué compran, a qué hora deciden, cuánto ponen y cuándo venden."""

    symbols: tuple[str, ...]  # los ETF que puede comprar
    at_close: bool  # True = decide una vez por día, 5 minutos antes del cierre; False = cada media hora
    size: Callable[[DayView], pd.Series | float]  # qué parte de la cuenta pone en cada compra
    leave: Callable[[DayView], list[Check]] | None  # vende si se cumplen (None = cuando dejan de cumplirse las de compra)
    days: int  # a más tardar vende esta cantidad de ruedas después (0 = el mismo día), 5 minutos antes del cierre...
    at_open: bool = False  # ...o apenas abre la bolsa
    stop: float = 0.15  # freno de emergencia, lejos a propósito: en Cierre débil, cuanto más cerca, peor resultado dio
    guide: str | None = None  # el ETF cuyas velas mira (None = el mismo que compra)
    lines: Callable[[DayView], dict[str, pd.Series | tuple[pd.Series, pd.Series]]] | None = None  # líneas o franjas para el tablero


@dataclass(frozen=True)
class Strategy:
    key: str
    name: str
    style: str
    idea: str
    timeframe: str  # "bolsa" = las velas de media hora de sessions.py
    rules: Callable[[View], list[Check]] | Callable[[DayView], list[Check]]
    stop_atr: float = 0.0  # distancia del stop inicial, en ATR
    trail_atr: float | None = None  # el stop sigue al máximo a esta distancia (None = stop fijo)
    max_hours: float | None = None  # cierra sí o sí después de este tiempo (None = sin límite)
    emas: tuple[int, ...] = ()  # medias móviles que el tablero dibuja sobre las velas
    session: Session | None = None  # solo en las de bolsa

    @property
    def market(self) -> str:
        return "bolsa" if self.session else "cripto"


def market_climate(btc_1h: pd.DataFrame) -> pd.DataFrame:
    """Clima del mercado: ¿BTC está arriba de su media de 50 días, y esa media sube?"""
    mean = ema(btc_1h["close"], 50 * 24)
    return pd.DataFrame({"distance": btc_1h["close"] / mean - 1, "slope": mean / mean.shift(5 * 24) - 1})


def build_view(strategy: Strategy, df_base: pd.DataFrame, btc_base: pd.DataFrame, climate_1h: pd.DataFrame) -> View:
    """Prepara las velas en la temporalidad de la estrategia a partir de velas de 15 minutos."""
    tf = strategy.timeframe
    df = resample(df_base, tf)
    return View(
        df=df,
        btc=resample(btc_base, tf).reindex(df.index, method="ffill"),
        climate=pd.DataFrame({c: align(climate_1h[c], "1h", df.index, tf) for c in climate_1h}),
        timeframe=tf,
    )


def entries(checks: list[Check]) -> pd.Series:
    """Hay señal de compra donde se cumplen todas las condiciones."""
    signal = checks[0].ok.copy()
    for check in checks[1:]:
        signal &= check.ok
    return signal.fillna(False).astype(bool)


# ---------------------------------------------------------------- piezas comunes


def _change(df: pd.DataFrame, hours: float, timeframe: str) -> pd.Series:
    """Cuánto cambió el precio en las últimas `hours` horas."""
    return df["close"] / df["close"].shift(int(hours / HOURS[timeframe])) - 1


def _off_low(df: pd.DataFrame) -> pd.Series:
    """0 = la vela cerró en su mínimo; 1 = cerró en su máximo."""
    size = df["high"] - df["low"]
    return ((df["close"] - df["low"]) / size.where(size > 0)).fillna(0.5)


def _bounce_started(v: View) -> Check:
    return Check("La vela cerró lejos de su mínimo", _off_low(v.df), ">", 0.3, "{:.0%}")


def _uptrend(v: View, active: bool = True) -> list[Check]:
    """Filtro de clima: las estrategias de tendencia solo compran si BTC está en suba."""
    if not active:
        return []
    return [
        Check("BTC sobre su media de 50 días", v.climate["distance"], ">", 0),
        Check("Esa media está subiendo", v.climate["slope"], ">", 0, "{:+.2%}"),
    ]


# ---------------------------------------------------------------- familias de reglas


def rebound(drop: float, btc_drop: float, hours: int) -> Callable[[View], list[Check]]:
    """Comprar el pánico: cayó muy fuerte y muy rápido, junto con todo el mercado."""

    def rules(v: View) -> list[Check]:
        return [
            Check(f"Cayó más de {drop:.0%} en {hours} h", _change(v.df, hours, v.timeframe), "<", -drop),
            Check(f"BTC también cayó más de {btc_drop:.0%}", _change(v.btc, hours, v.timeframe), "<", -btc_drop),
            _bounce_started(v),
        ]

    return rules


def dip_in_uptrend(drop: float, climate: bool = True) -> Callable[[View], list[Check]]:
    """Comprar una caída fuerte cuando el mercado viene en suba."""

    def rules(v: View) -> list[Check]:
        fall = Check(f"Cayó más de {drop:.0%} en 1 h", _change(v.df, 1, v.timeframe), "<", -drop)
        return [fall, _bounce_started(v), *_uptrend(v, climate)]

    return rules


def ema_cross(fast: int, slow: int, climate: bool = True) -> Callable[[View], list[Check]]:
    """La clásica: la media rápida cruza hacia arriba a la lenta."""

    def rules(v: View) -> list[Check]:
        close = v.df["close"]
        gap = ema(close, fast) / ema(close, slow) - 1
        return [
            Check(f"EMA {fast} arriba de EMA {slow}", gap, ">", 0, "{:+.2%}"),
            Check("Recién cruzó (la vela anterior estaba abajo)", gap.shift(), "<", 0, "{:+.2%}"),
            *_uptrend(v, climate),
        ]

    return rules


def triple_ema_pullback(fast: int, mid: int, slow: int, climate: bool = True) -> Callable[[View], list[Check]]:
    """La idea del bot original: tres medias ordenadas, retroceso a la rápida y vela verde."""

    def rules(v: View) -> list[Check]:
        df, close = v.df, v.df["close"]
        e1, e2, e3 = ema(close, fast), ema(close, mid), ema(close, slow)
        return [
            Check(f"Precio arriba de EMA {fast}", close / e1 - 1, ">", 0, "{:+.2%}"),
            Check(f"EMA {fast} arriba de EMA {mid}", e1 / e2 - 1, ">", 0, "{:+.2%}"),
            Check(f"EMA {mid} arriba de EMA {slow}", e2 / e3 - 1, ">", 0, "{:+.2%}"),
            Check(f"EMA {slow} subiendo", e3 / e3.shift(10) - 1, ">", 0, "{:+.2%}"),
            Check(f"Retrocedió hasta la EMA {fast}", (df["low"] / e1 - 1).rolling(4).min(), "<", 0, "{:+.2%}"),
            Check(f"Sin tocar la EMA {slow}", (df["low"] / e3 - 1).rolling(4).min(), ">", 0, "{:+.2%}"),
            Check("Vela verde", close / df["open"] - 1, ">", 0, "{:+.2%}"),
            *_uptrend(v, climate),
        ]

    return rules


def rsi_pullback(level: float, trend: int, climate: bool = True) -> Callable[[View], list[Check]]:
    """Comprar el respiro: dentro de una tendencia de suba, un par de velas de baja seguidas."""

    def rules(v: View) -> list[Check]:
        close = v.df["close"]
        return [
            Check(f"Precio arriba de EMA {trend}", close / ema(close, trend) - 1, ">", 0),
            Check(f"RSI(2) debajo de {level:.0f}", rsi(close, 2), "<", level, "{:.0f}"),
            *_uptrend(v, climate),
        ]

    return rules


# ---------------------------------------------------------------- reglas de bolsa


def _place_in_day(v: DayView) -> pd.Series:
    """0 = está en el mínimo del día; 1 = está en el máximo."""
    day = day_so_far(v.df)
    size = day["high"] - day["low"]
    return ((v.df["close"] - day["low"]) / size.where(size > 0)).fillna(0.5)


def weak_close(level: float) -> Callable[[DayView], list[Check]]:
    """Comprar un índice cuando termina el día cerca de su mínimo."""
    return lambda v: [Check(f"Está en el {level:.0%} más bajo del recorrido del día", _place_in_day(v), "<", level, "{:.0%}")]


def strong_close(level: float) -> Callable[[DayView], list[Check]]:
    return lambda v: [Check(f"Está en el {1 - level:.0%} más alto del recorrido del día", _place_in_day(v), ">", level, "{:.0%}")]


def normal_zone(v: DayView, days: int = 14) -> tuple[pd.Series, pd.Series]:
    """Hasta dónde es normal que se aleje de la apertura a esta hora, según lo que se movió los últimos días."""
    day = day_so_far(v.df)
    move = (v.df["close"] / day["open"] - 1).abs()
    usual = move.groupby(time_of_day(v.df)).transform(lambda same_hour: same_hour.rolling(days).mean().shift())
    top = np.maximum(day["open"], day["before"]) * (1 + usual)
    bottom = np.minimum(day["open"], day["before"]) * (1 - usual)
    return bottom, top


def out_of_normal(up: str, down: str) -> Callable[[DayView], list[Check]]:
    """Seguir al Nasdaq cuando sale de su zona normal: `up` gana cuando sube, `down` gana cuando baja."""

    def rules(v: DayView) -> list[Check]:
        (bottom, top), mean, close = normal_zone(v), day_so_far(v.df)["vwap"], v.df["close"]
        if v.symbol == up:
            return [
                Check("QQQ arriba de su zona normal", close / top - 1, ">", 0, "{:+.2%}"),
                Check("QQQ arriba del precio promedio del día", close / mean - 1, ">", 0, "{:+.2%}"),
            ]
        assert v.symbol == down
        return [
            Check("QQQ debajo de su zona normal", close / bottom - 1, "<", 0, "{:+.2%}"),
            Check("QQQ debajo del precio promedio del día", close / mean - 1, "<", 0, "{:+.2%}"),
        ]

    return rules


def steady_risk(daily: float, leverage: int, days: int = 14) -> Callable[[DayView], pd.Series]:
    """Cuánto poner para que un día típico mueva la cuenta más o menos `daily`: con el mercado nervioso, pone menos."""

    def size(v: DayView) -> pd.Series:
        day = trading_day(v.df)
        closes = v.df["close"][v.df["minutes"] == LAST]
        nerves = closes.pct_change().rolling(days).std()
        nerves.index = day[nerves.index] + 1  # vale para el día siguiente
        return (daily / (leverage * day.map(nerves))).clip(upper=1.0)

    return size


def daily_mean(v: DayView, days: int) -> pd.Series:
    """Media móvil exponencial del precio de cada día, tomado 5 minutos antes del cierre."""
    prices = v.df["close"][v.df["minutes"] == BEFORE_LAST]
    return prices.ewm(span=days, min_periods=21).mean().reindex(v.df.index).ffill()


def above_daily_mean(days: int) -> Callable[[DayView], list[Check]]:
    return lambda v: [Check(f"Está arriba de su media de {days} días", v.df["close"] / daily_mean(v, days) - 1, ">", 0)]


# ---------------------------------------------------------------- las estrategias que corren
# Para sumar una, agregala a esta lista con su propia key. Cada una recibe su cuenta virtual.

STRATEGIES: tuple[Strategy, ...] = (
    Strategy(
        key="cierre_debil",
        name="Cierre débil",
        style="Rebote",
        idea="Cuando un índice termina el día cerca de su mínimo, los días siguientes suele recuperar. Compra 5 minutos "
        "antes del cierre y vende el primer día que cierra fuerte. Reparte la cuenta entre cinco ETF.",
        timeframe="bolsa",
        rules=weak_close(0.20),
        session=Session(
            symbols=("SPY", "QQQ", "IWM", "DIA", "SMH"),
            at_close=True,
            size=lambda v: 1 / 5,
            leave=strong_close(0.80),
            days=10,
        ),
    ),
    Strategy(
        key="zona_ruido",
        name="Zona de ruido",
        style="Day trading",
        idea="La mayoría de los movimientos del día son ruido. Cuando el Nasdaq se aleja de la apertura más de lo normal para "
        "esa hora, sigue el movimiento: si sube, compra TQQQ; si baja, compra SQQQ (que gana cuando el Nasdaq cae). "
        "Decide cada media hora y nunca se queda de un día para el otro.",
        timeframe="bolsa",
        rules=out_of_normal(up="TQQQ", down="SQQQ"),
        session=Session(
            symbols=("TQQQ", "SQQQ"),
            guide="QQQ",
            at_close=False,
            size=steady_risk(daily=0.02, leverage=3),
            leave=None,
            days=0,
            lines=lambda v: {"Zona normal": normal_zone(v), "Precio promedio del día": day_so_far(v.df)["vwap"]},
        ),
    ),
    Strategy(
        key="noche_btc",
        name="Noche de Bitcoin",
        style="De un día para el otro",
        idea="Desde 2017, Bitcoin hizo toda su suba con la bolsa de Nueva York cerrada. Si viene en alza, compra IBIT (el ETF "
        "de Bitcoin, sin comisión) 5 minutos antes del cierre y lo vende en la apertura siguiente. Pone la mitad de la "
        "cuenta, porque de noche ningún stop funciona.",
        timeframe="bolsa",
        rules=above_daily_mean(35),
        session=Session(
            symbols=("IBIT",),
            at_close=True,
            size=lambda v: 1 / 2,
            leave=None,
            days=1,
            at_open=True,
            lines=lambda v: {"Media de 35 días": daily_mean(v, 35)},
        ),
    ),
    Strategy(
        key="cruce_ema",
        name="Cruce de EMAs 20/50",
        style="Tendencia",
        idea="La clásica de medias móviles: compra cuando la EMA 20 cruza arriba de la EMA 50 y "
        "deja correr la ganancia con un stop que sube solo.",
        timeframe="2h",
        stop_atr=5,
        trail_atr=8,
        max_hours=None,
        rules=ema_cross(20, 50),
        emas=(20, 50),
    ),
    Strategy(
        key="tres_emas",
        name="3 EMAs con retroceso",
        style="Tendencia",
        idea="La idea del bot original (EMAs 30/50/100): tendencia ordenada, el precio retrocede "
        "hasta la EMA rápida y vuelve a subir.",
        timeframe="2h",
        stop_atr=5,
        trail_atr=8,
        max_hours=None,
        rules=triple_ema_pullback(30, 50, 100),
        emas=(30, 50, 100),
    ),
    Strategy(
        key="respiro_rsi",
        name="Respiro en tendencia",
        style="Tendencia",
        idea="En plena suba, compra después de un par de velas de baja seguidas (RSI de 2 períodos "
        "muy bajo) apostando a que la tendencia sigue.",
        timeframe="2h",
        stop_atr=5,
        trail_atr=8,
        max_hours=None,
        rules=rsi_pullback(level=10, trend=200),
        emas=(200,),
    ),
    Strategy(
        key="panico_dia",
        name="Pánico del día",
        style="Day trading",
        idea="Espera los días de pánico (12 horas de caída fuerte en todo el mercado) y compra "
        "cuando la venta se empieza a agotar. Aguanta hasta un día.",
        timeframe="1h",
        stop_atr=5,
        trail_atr=None,
        max_hours=24,
        rules=rebound(drop=0.12, btc_drop=0.04, hours=12),
    ),
)

# Suplentes: no operan, porque perdieron o empataron en años que nadie había mirado al inventarlas (ver Exámenes).
# Quedan para el Laboratorio y el backtest. Para que una vuelva a operar, pasala a STRATEGIES.
BENCH: tuple[Strategy, ...] = (
    Strategy(
        key="rebote_1h",
        name="Rebote relámpago",
        style="Scalping",
        idea="Compra cuando una moneda se desploma en una hora junto con todo el mercado. "
        "Las liquidaciones forzadas exageran la caída y el precio suele rebotar enseguida.",
        timeframe="15min",
        stop_atr=4,
        trail_atr=None,
        max_hours=4,
        rules=rebound(drop=0.06, btc_drop=0.02, hours=1),
    ),
    Strategy(
        key="rebote_3h",
        name="Rebote de 3 horas",
        style="Scalping",
        idea="Igual que el relámpago, pero para caídas que se arman en tres horas en vez de una.",
        timeframe="15min",
        stop_atr=4,
        trail_atr=None,
        max_hours=4,
        rules=rebound(drop=0.08, btc_drop=0.03, hours=3),
    ),
    Strategy(
        key="caida_tendencia",
        name="Caída en tendencia",
        style="Day trading",
        idea="Cuando el mercado viene en suba, una caída brusca de una hora suele ser una oferta. "
        "Aguanta hasta 12 horas.",
        timeframe="15min",
        stop_atr=6,
        trail_atr=None,
        max_hours=12,
        rules=dip_in_uptrend(drop=0.05),
    ),
)

BY_KEY = {s.key: s for s in (*STRATEGIES, *BENCH)}
if len(BY_KEY) < len(STRATEGIES) + len(BENCH):
    raise ValueError("Hay dos estrategias con la misma key. Cada una necesita la suya.")


def retired(key: str) -> Strategy:
    """Una estrategia que se sacó de la lista pero dejó compras abiertas: se cuidan con el último stop que tenían."""
    return Strategy(key, key, "Retirada", "Ya no está en la lista.", "15min", lambda v: [], stop_atr=5)
