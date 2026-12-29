"""Página "Laboratorio": armar una variante, probarla contra la historia y compararla con la original."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

import pandas as pd
import streamlit as st

from ..backtest import PERIODS, daily_equity, metrics, prepare, run
from ..bootstrap import COMMAND
from ..config import Config, load_config
from ..history import load_history
from ..indicators import HOURS
from ..strategies import BY_KEY, Strategy, dip_in_uptrend, ema_cross, rebound, rsi_pullback, triple_ema_pullback
from ..text import num, pct
from . import ayuda, look
from .estrategias import TIMEFRAMES

# Los años para probar ideas. Los otros dos períodos no se tocan acá: si se usan para elegir, dejan de ser un examen
YEARS = ("2021-2023", "2024-2025")


@dataclass(frozen=True)
class Knob:
    label: str
    low: int
    high: int
    default: int


@dataclass(frozen=True)
class Family:
    """Un tipo de estrategia y las perillas que se le pueden mover."""

    original: str  # clave de la estrategia del sistema que usa estas reglas
    knobs: tuple[Knob, ...]
    rules: Callable  # recibe las perillas y si usa el filtro de clima
    code: Callable  # cómo se escribe eso en strategies.py
    emas: Callable = lambda *k: ()
    has_climate: bool = True


def _off(climate: bool) -> str:
    return "" if climate else ", climate=False"


FAMILIES = {
    "Cruce de dos EMAs": Family(
        "cruce_ema", (Knob("EMA rápida", 5, 100, 20), Knob("EMA lenta", 10, 300, 50)),
        ema_cross, lambda f, s, c: f"ema_cross({f}, {s}{_off(c)})", lambda f, s: (f, s),
    ),
    "3 EMAs con retroceso": Family(
        "tres_emas", (Knob("EMA rápida", 5, 100, 30), Knob("EMA media", 10, 200, 50), Knob("EMA lenta", 20, 400, 100)),
        triple_ema_pullback, lambda f, m, s, c: f"triple_ema_pullback({f}, {m}, {s}{_off(c)})", lambda f, m, s: (f, m, s),
    ),
    "Respiro con RSI": Family(
        "respiro_rsi", (Knob("RSI(2) menor a", 2, 40, 10), Knob("EMA de tendencia", 50, 400, 200)),
        rsi_pullback, lambda r, t, c: f"rsi_pullback({r}, {t}{_off(c)})", lambda r, t: (t,),
    ),
    "Rebote después de un desplome": Family(
        "rebote_1h", (Knob("Cayó más de (%)", 2, 20, 6), Knob("BTC cayó más de (%)", 0, 10, 2), Knob("En cuántas horas", 1, 24, 1)),
        lambda d, b, h, c: rebound(d / 100, b / 100, h), lambda d, b, h, c: f"rebound({d / 100}, {b / 100}, {h})", has_climate=False,
    ),
    "Caída en tendencia": Family(
        "caida_tendencia", (Knob("Cayó más de (%) en 1 hora", 2, 15, 5),),
        lambda d, c: dip_in_uptrend(d / 100, c), lambda d, c: f"dip_in_uptrend({d / 100}{_off(c)})",
    ),
}  # fmt: skip


@st.cache_resource(show_spinner="Leo el historial...")
def _history(symbols: tuple[str, ...]) -> dict[str, pd.DataFrame]:
    return load_history(symbols)


def evaluate(strategy: Strategy, cfg: Config) -> dict[str, dict]:
    """Backtest en los dos períodos de prueba: números, costos pagados y curva de la cuenta."""
    prepared, out = prepare(strategy, _history(cfg.symbols)), {}
    for years in YEARS:
        start, end = PERIODS[years].start, PERIODS[years].end
        trades = run(strategy, prepared, cfg, start, end)
        equity = daily_equity(trades, prepared, cfg, start, end)
        costs = sum(2 * t.invertido * (cfg.fee_for(t.moneda) + cfg.half_spread[t.moneda]) for t in trades.itertuples())
        out[years] = {**metrics(trades, equity), "costos": costs, "curva": equity}
    return out


@st.cache_data(show_spinner=False)
def _original(key: str, cfg: Config) -> dict[str, dict]:
    return evaluate(BY_KEY[key], cfg)


def reading(result: dict[str, dict]) -> str:
    """Qué se puede (y qué no se puede) concluir."""
    returns, count = [result[y]["retorno"] for y in YEARS], min(result[y]["operaciones"] for y in YEARS)
    if count < 30:
        return f"Muy pocas operaciones ({count} en uno de los períodos) para sacar conclusiones."
    if min(returns) > 0:
        return "Ganó en los dos períodos. Es una buena señal, todavía no una prueba: le falta rendir examen (abajo dice cómo)."
    if max(returns) > 0:
        return "Ganó en un período y perdió en el otro. Lo más probable es que haya sido suerte."
    return "Perdió en los dos períodos. Descartada."


def page() -> None:
    cfg = load_config()
    look.heading("Laboratorio", "Cambiá las perillas, probá la idea contra cuatro años y medio de mercado real y mirá si le gana a la original.")
    ayuda.words()
    name = st.selectbox("Tipo de estrategia", [n for n, f in FAMILIES.items() if f.original in BY_KEY])
    family = FAMILIES[name]
    base = BY_KEY[family.original]
    st.caption(base.idea)
    with st.form(f"perillas-{family.original}"):
        st.markdown("**Cuándo compra**")
        columns = st.columns(len(family.knobs) + 1)
        values = [c.number_input(k.label, k.low, k.high, k.default) for c, k in zip(columns, family.knobs)]
        frame = columns[-1].selectbox("Velas de", list(HOURS), index=list(HOURS).index(base.timeframe), format_func=TIMEFRAMES.get)
        climate = st.toggle("Comprar solo con BTC en suba", value=True) if family.has_climate else True
        st.markdown("**Cuándo vende**")
        a, b, c = st.columns(3)
        stop = a.number_input("Stop (en ATR)", 1.0, 15.0, float(base.stop_atr), 0.5, "%.1f", help="Más chico corta antes, pero salta más seguido.")
        trail = b.number_input("Stop que sube (en ATR, 0 = fijo)", 0.0, 20.0, float(base.trail_atr or 0), 0.5, "%.1f", help="Sigue al precio cuando sube y nunca baja: protege parte de lo ganado.")
        hours = c.number_input("Vende a las (horas, 0 = sin límite)", 0, 720, int(base.max_hours or 0))
        costs = st.toggle("Pagar comisiones", value=True, help="Apagalo para ver cuánto cambia todo. En la realidad se pagan siempre.")
        submitted = st.form_submit_button("Probar", type="primary", icon=":material/science:")

    tests = st.session_state.setdefault("pruebas", [])
    if submitted:
        emas = family.emas(*values)
        if list(emas) != sorted(set(emas)):
            st.error("Las EMAs tienen que ir de la más corta a la más larga.")
            return
        strategy = Strategy(
            key="_".join(map(str, (family.original, *values, frame))), name=f"{name} {'/'.join(map(str, values))}", style="Laboratorio", idea="", timeframe=frame, stop_atr=stop,
            trail_atr=trail or None, max_hours=hours or None, rules=family.rules(*values, climate), emas=emas,
        )  # fmt: skip
        with st.spinner("Simulo cuatro años y medio..."):
            result = evaluate(strategy, cfg if costs else replace(cfg, fee=0.0, half_spread=dict.fromkeys(cfg.symbols, 0.0)))
        label = f"{strategy.name} en velas de {TIMEFRAMES[frame]}, stop {num(stop, 1)}" + (f" que sube a {num(trail, 1)}" if trail else "")
        label += (f", vende a las {hours} h" if hours else "") + ("" if climate else ", sin filtro") + ("" if costs else ", sin comisiones")
        tests.append({"label": label, "result": result, "strategy": strategy, "code": family.code(*values, climate), "base": base, "costs": costs})
    if not tests:
        return
    _result(tests[-1], _original(tests[-1]["base"].key, cfg))
    if len(tests) > 1:
        _attempts(tests)


def _result(test: dict, original: dict[str, dict]) -> None:
    result = test["result"]
    st.subheader(test["label"])
    st.info(f"{reading(result)} La original es *{test['base'].name}*, la que usa el bot.", icon=":material/lightbulb:")
    if not test["costs"]:
        st.warning("Esta prueba no pagó comisiones: sirve para aprender, no para decidir.", icon=":material/warning:")
    for column, years in zip(st.columns(2), YEARS):
        with column.container(border=True):
            st.markdown(f"**{PERIODS[years].name}**")
            columns = {"Tu variante": _numbers(result[years]), "Original": _numbers(original[years])}
            right = {name: st.column_config.Column(alignment="right") for name in columns}
            st.dataframe(pd.DataFrame(columns).rename_axis("").reset_index(), hide_index=True, column_config=right)
            curves = {
                "Tu variante": (result[years]["curva"] / result[years]["curva"].iloc[0] - 1) * 100,
                "Original": (original[years]["curva"] / original[years]["curva"].iloc[0] - 1) * 100,
            }
            look.show(look.lines(curves, height=240, suffix="%", quiet=("Original",)), key=f"lab-{years}")
    s: Strategy = test["strategy"]
    with st.expander("Pasarla al bot"):
        st.write(
            "Pegá esto dentro de `STRATEGIES`, en `lab/strategies.py`. Antes de prender el bot, tomale el examen, una sola vez: "
            f"`{COMMAND} backtest --estrategia {test['strategy'].key} --final`. O pedíselo a Claude Code con tus palabras."
        )
        emas = f"\n    emas={s.emas}," if s.emas else ""
        st.code(
            f'Strategy(\n    key="{s.key}",\n    name="{s.name}",\n    style="{test["base"].style}",\n    idea="Escribí acá por qué debería funcionar.",\n'
            f'    timeframe="{s.timeframe}",\n    stop_atr={s.stop_atr:g},\n    trail_atr={s.trail_atr and f"{s.trail_atr:g}"},\n'
            f"    max_hours={s.max_hours},\n    rules={test['code']},{emas}\n),",
            language="python",
        )


def _numbers(m: dict) -> dict[str, str]:
    return {
        "Resultado": pct(m["retorno"]), "Peor caída": pct(m["caida_max"]), "Operaciones": num(m["operaciones"]),
        "Neto por operación": pct(m["neto_por_operacion"], 2), "Costos pagados": f"{num(m['costos'])} USD",
    }  # fmt: skip


def _attempts(tests: list[dict]) -> None:
    st.subheader("Tus pruebas")
    rows = [
        {"Variante": t["label"], **{PERIODS[y].name: t["result"][y]["retorno"] for y in YEARS},
         "Operaciones": sum(t["result"][y]["operaciones"] for y in YEARS)}
        for t in reversed(tests)
    ]  # fmt: skip
    names = tuple(PERIODS[y].name for y in YEARS)
    st.dataframe(look.table(pd.DataFrame(rows), dict.fromkeys(names, "pct") | {"Operaciones": "count"}, tinted=names), hide_index=True)
    lucky = 1 - 0.75 ** len(tests)
    st.caption(
        f"Van {len(tests)} pruebas. Si ninguna sirviera y ganar fuera tirar una moneda en cada período, "
        f"la chance de que al menos una gane en los dos ya sería de {pct(lucky, 0, sign=False)}. No te enamores de la mejor."
    )
