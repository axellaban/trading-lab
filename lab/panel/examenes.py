"""Página "Exámenes": cómo le fue a cada estrategia en nueve años de historia, con costos incluidos."""

from __future__ import annotations

from collections import Counter

import pandas as pd
import streamlit as st

from ..backtest import LATEST, costs_text
from ..bootstrap import COMMAND
from ..strategies import BY_KEY, STRATEGIES
from ..text import num, pct
from . import data, look

STAR = "★"  # marca un examen: años que nadie había mirado al inventar esa estrategia
BENCHMARK = {"cripto": "BTC/USD", "bolsa": "SPY"}
WHAT = {
    "2017-2021": "Examen para las de cripto: se inventaron sin mirar estos años. Un aviso: las seis monedas se eligieron hoy, sabiendo cuáles "
    "iban a sobrevivir. Con solo BTC y ETH, las tres de tendencia habrían ganado entre 58% y 77%. Las de bolsa se diseñaron con estos años.",
    "2021-2023": "No es examen para ninguna: con estos años se inventaron y se eligieron las reglas. Salir bien acá es fácil y no prueba nada.",
    "2024-2025": "Examen para las de bolsa: sus reglas quedaron escritas antes de mirar estos años. Las de cripto se eligieron con ellos.",
    "2025-2026": "Examen para todas. Es el único período que nadie había mirado al inventar ninguna.",
}
DISCARDED = [
    ("Scalping de minutos en ETF, sin comisión", "13 variantes: ni con un costo casi cero tuvieron ventaja."),
    ("Scalping clásico con EMAs en cripto (velas de 5 y 15 minutos)", "Pierde 0,5% por operación o más: los costos se comen todo."),
    ("Cruce de EMAs 5/13 de 30 minutos en el Nasdaq (TQQQ y SQQQ)", "Reprobó el examen de 2024 a 2026: perdió 65%."),
    ("Seguir la primera hora de Bitcoin en la bolsa (IBIT)", "Reprobó el mismo examen: 0,01% por operación, y pierde si el costo es un poco más alto."),
    ("Rebote relámpago, Rebote de 3 horas y Caída en tendencia", "Eran del equipo original. Al rendir 2017-2021 empataron o perdieron: hoy son suplentes."),
    ("216 combinaciones clásicas de 5 minutos a 1 hora en cripto", "213 pierden después de costos."),
    ("Las reglas originales del bot en velas de 1 hora", "-0,28% por operación, y eso con costos más bajos que los reales. Sin costos habría sido +0,26%."),
    ("Comprar acciones de noche, cerrar o seguir huecos de apertura, la última media hora", "Sin ventaja en los años de diseño."),
    ("Estrategias de tendencia vendiendo a las 24 horas", "Ninguna variante ganó. La tendencia necesita días para pagar los costos."),
    ("Comprar con RSI muy bajo, fuera de las bandas de Bollinger, mechas largas o rupturas", "Negativo o casi cero en cripto."),
    ("Seguir a BTC con demora en las otras monedas", "No hay demora que alcance a pagar los costos."),
]


def verdict(m: dict) -> str:
    """Una lectura honesta del resultado de la cuenta."""
    if not m["operaciones"]:
        return "No operó"
    word = "Ganó" if m["retorno"] > 0.02 else "Perdió" if m["retorno"] < -0.02 else "Empató"
    return word + (" (pocos casos)" if m["operaciones"] < 30 else "")


def exams_of(summary: dict, key: str) -> list[str]:
    """Los períodos que fueron examen para una estrategia. Para el total, los que fueron examen para todas."""
    markets = set(summary["mercados"].values()) if key == "total" else {summary["mercados"][key]}
    return [k for k, p in summary["periodos"].items() if markets <= set(p["examen"])]


def marks(summary: dict, key: str) -> str:
    """Cómo le fue en sus exámenes: "1 ganado, 1 empatado"."""
    count = Counter(verdict(summary["estrategias"][key][k]).split()[0] for k in exams_of(summary, key))
    words = {"Ganó": "ganado", "Empató": "empatado", "Perdió": "perdido"}
    return ", ".join(f"{n} {words[w]}{'s' if n > 1 else ''}" for w in words if (n := count[w]))


def bottom_line(summary: dict) -> str:
    """Qué concluir de los exámenes, dicho sin adornos."""
    total, others = summary["total"][LATEST]["retorno"], {s: r[LATEST]["retorno"] for s, r in summary["referencias"].items()}
    moved = " y ".join(f"{s.split('/')[0]} {'subió' if r > 0 else 'cayó'} {pct(abs(r), sign=False)}" for s, r in others.items())
    good = "Buena señal, pero todavía no alcanza" if total > max(0.02, *others.values()) else "Todavía no alcanza"
    text = f"**{good} para dinero real.** En el último período, el único que es examen para todas, las {len(summary['estrategias'])} juntas "
    text += f"terminaron {pct(total)}. Mientras tanto, {moved}."
    steady = [name_of(k) for k in summary["estrategias"] if {verdict(summary["estrategias"][k][p]) for p in exams_of(summary, k)} == {"Ganó"}]
    if steady:
        text += f" Las que ganaron en todos sus exámenes son las primeras a seguir en vivo, con dinero ficticio: {', '.join(steady)}."
    return text


def page() -> None:
    changed = data.exams_changed_at()
    if changed is None:
        st.info(f"No hay resultados guardados. Corré: `{COMMAND} backtest --guardar`")
        return
    summary, trades, values = data.exams(changed)
    look.heading("Exámenes", "Cómo le fue a cada estrategia con precios del pasado, costos incluidos.")
    st.warning(bottom_line(summary), icon=":material/gavel:")
    _report_card(summary)

    st.subheader("Período por período")
    periods = summary["periodos"]
    period = st.segmented_control("Período", list(periods), default=LATEST, format_func=lambda p: periods[p]["nombre"], label_visibility="collapsed") or LATEST
    st.caption(WHAT.get(period, ""))
    _period(summary, period)
    _curve(summary, values, period)
    _trades(trades, period)
    with st.expander("Lo que probamos y no funcionó"):
        st.write(
            "En cripto se probaron más de 3.000 variantes, y en ETF unas 150. Entre tantas, algunas ganan de casualidad: por eso lo que cuenta son los "
            "exámenes. De las cinco ideas para la bolsa que llegaron al suyo, aprobaron tres. "
            "El último período se corrió dos veces para las de cripto: la segunda, después de medir los costos reales de Alpaca, sacar tres monedas caras y "
            "agrandar el stop de Pánico del día, decisiones tomadas mirando otros años. Y las suplentes salieron después de ver sus exámenes, "
            "así que el resultado de las 7 juntas está un poco favorecido."
        )
        st.dataframe(pd.DataFrame(DISCARDED, columns=["Idea", "Qué pasó"]), hide_index=True)
    st.caption(f"Datos: {summary['fuente']}. Costos: {costs_text(summary)}.")


def name_of(key: str) -> str:
    return BY_KEY[key].name if key in BY_KEY else key


def everyone(summary: dict) -> str:
    return f"Las {len(summary['estrategias'])} juntas"


# ------------------------------------------------------------------ el boletín


def _report_card(summary: dict) -> None:
    st.subheader("El boletín")
    st.write(
        f"Una regla siempre se ve bien en los años que se usaron para inventarla. Por eso cada estrategia rindió examen con años que nadie había "
        f"mirado todavía. Esos son los que valen, y están marcados con {STAR}."
    )
    periods = summary["periodos"]
    rows, exams = [], {}

    def add(label: str, market: str, results: dict[str, dict], clean: list[str], note: str = "") -> None:
        exams[len(rows)] = {k: results[k]["retorno"] for k in clean}
        cells = {k: _cell(results[k], k in clean) for k in periods}
        rows.append({"Cuenta": label, "Mercado": market, **cells, "En sus exámenes": note})

    for key, results in summary["estrategias"].items():
        add(name_of(key), summary["mercados"][key].capitalize(), results, exams_of(summary, key), marks(summary, key))
    add(everyone(summary), "", summary["total"], exams_of(summary, "total"))
    for symbol, results in summary["referencias"].items():
        add(f"Comprar {symbol.split('/')[0]} y esperar", "", results, [])

    def paint(cell_row: pd.Series) -> list[str]:
        scores = exams[cell_row.name]
        return [look.tint(scores[c]) if c in scores else look.faded() if c in periods else "" for c in cell_row.index]

    style = pd.DataFrame(rows).style.apply(paint, axis=1).set_properties(subset=pd.IndexSlice[len(summary["estrategias"]), :], **{"font-weight": "600"})
    right = {k: st.column_config.Column(alignment="right", help=p["nombre"]) for k, p in periods.items()}
    st.dataframe(style, hide_index=True, height="content", placeholder="", column_config=right)
    missing = [s.name for s in STRATEGIES if s.key not in summary["estrategias"]]
    if missing:
        st.caption(f"Todavía sin rendir: {', '.join(missing)}. Para sumarlas: `{COMMAND} backtest --guardar`")


def _cell(m: dict, exam: bool) -> str:
    if m.get("operaciones") == 0:
        return "no operó"
    return f"{STAR + ' ' if exam else ''}{pct(m['retorno'])}"


# ------------------------------------------------------------------ un período


def _period(summary: dict, period: str) -> None:
    total = summary["total"][period]
    row = st.container(horizontal=True)

    def metric(label: str, m: dict) -> None:
        row.metric(label, pct(m["retorno"]), f"peor caída {pct(m['caida_max'])}", delta_color="off", delta_arrow="off", border=True)

    metric(everyone(summary), total)
    for symbol, results in summary["referencias"].items():
        metric(f"Comprar {symbol.split('/')[0]} y esperar", results[period])
    row.metric("Operaciones", num(total["operaciones"]), f"{pct(total['neto_por_operacion'], 2)} neto en promedio", delta_color="off", delta_arrow="off", border=True)

    rows = [_row(f"{STAR} {name_of(k)}" if period in exams_of(summary, k) else name_of(k), v[period]) for k, v in summary["estrategias"].items()]
    rows.append(_row(everyone(summary), total))
    formats = {"Resultado": "pct", "Peor caída": "pct", "Neto/oper.": "pct2", "Aciertos": "share", "Factor": "factor", "Horas": "count", "Oper.": "count"}
    st.dataframe(
        look.table(pd.DataFrame(rows), formats, tinted=("Resultado", "Neto/oper."), bold_last=True),
        hide_index=True,
        height="content",
        placeholder="-",
        column_config={
            "Neto/oper.": st.column_config.Column(help="Lo que dejó en promedio cada operación, después de pagar los costos."),
            "Factor": st.column_config.Column(help="Factor de ganancia: cuánto gana por cada dólar que pierde. Debajo de 1, pierde."),
            "Horas": st.column_config.Column(help="Cuánto dura en promedio cada operación."),
            "Peor caída": st.column_config.Column(help="La mayor bajada de la cuenta desde un máximo."),
            "Lectura": st.column_config.Column(help="Ganó o perdió más de 2%; en el medio, empató. Con menos de 30 operaciones son pocos casos.", width=150),
        },
    )


def _row(name: str, m: dict) -> dict:
    idle = not m["operaciones"]
    return {
        "Estrategia": name, "Lectura": verdict(m), "Resultado": float("nan") if idle else m["retorno"],
        "Peor caída": float("nan") if idle else m["caida_max"], "Oper.": m["operaciones"], "Neto/oper.": m["neto_por_operacion"],
        "Aciertos": m["acierto"], "Factor": m["factor_ganancia"], "Horas": m["horas"],
    }  # fmt: skip


def _curve(summary: dict, values: pd.DataFrame, period: str) -> None:
    keys = [k for k, v in summary["estrategias"].items() if v[period]["operaciones"]]
    chosen = st.selectbox("Ver la evolución de", ["total", *keys], format_func=lambda k: everyone(summary) if k == "total" else name_of(k))
    table = values[values["periodo"] == period].pivot(index="fecha", columns="cuenta", values="valor")
    account = table[list(summary["estrategias"])].sum(axis=1) if chosen == "total" else table[chosen]
    against = list(summary["referencias"]) if chosen == "total" else [BENCHMARK[summary["mercados"][chosen]]]
    curves = {everyone(summary) if chosen == "total" else name_of(chosen): account}
    curves |= {f"Comprar {s.split('/')[0]} y esperar": table[s] for s in against if s in table}
    curves = {name: (curve / curve.iloc[0] - 1) * 100 for name, curve in curves.items()}
    look.show(look.lines(curves, height=320, suffix="%", quiet=tuple(curves)[1:]), key="examen")
    with st.expander("Ver los números por mes"):
        monthly = pd.DataFrame(curves).resample("ME").last() / 100
        monthly.insert(0, "Mes", [f"{d:%m/%Y}" for d in monthly.index])
        st.dataframe(look.table(monthly[::-1], {n: "pct" for n in curves}), hide_index=True)


def _trades(trades: pd.DataFrame, period: str) -> None:
    with st.expander("Ver todas las operaciones"):
        t = trades[trades["periodo"] == period].sort_values("apertura", ascending=False)
        shown = pd.DataFrame({
            "Estrategia": t["estrategia"].map(name_of), "Activo": t["moneda"], "Compra": t["apertura"],
            "Venta": t["cierre"], "Compró a": t["entrada"], "Vendió a": t["salida"], "Invertido": t["invertido"], "Resultado": t["pnl"],
            "%": t["retorno"], "Por qué vendió": t["motivo"].map(lambda r: data.REASONS.get(r, "Seguía abierta")),
        })  # fmt: skip
        st.dataframe(shown, hide_index=True, column_config={
            "Compra": st.column_config.DatetimeColumn(format="DD/MM/YY HH:mm"), "Venta": st.column_config.DatetimeColumn(format="DD/MM/YY HH:mm"),
            "Invertido": st.column_config.NumberColumn(format="%.0f"), "Resultado": st.column_config.NumberColumn(format="%+.1f"),
            "%": st.column_config.NumberColumn(format="percent"),
        })  # fmt: skip
