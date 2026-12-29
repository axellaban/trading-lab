"""Página "Cómo funciona": qué hace el bot, cuándo, y las palabras difíciles. También el glosario de las otras páginas."""

from __future__ import annotations

import streamlit as st

from ..config import load_config
from ..text import num
from . import look

WORDS = {
    "Activo": "Lo que se compra: una moneda (como BTC, que es Bitcoin) o un ETF.",
    "ATR": "Cuánto se mueve el precio en una vela típica. Sirve para poner el stop lejos en un mercado nervioso y cerca en uno tranquilo.",
    "Backtest": "Probar una estrategia contra precios del pasado, para ver cómo le habría ido.",
    "EMA": "Un promedio del precio que le da más peso a lo reciente. La EMA 20 mira unas 20 velas; si está arriba de la EMA 50, el precio viene subiendo.",
    "ETF": "Una canasta que se compra como una acción. SPY, por ejemplo, son las 500 empresas más grandes de Estados Unidos.",
    "Examen": "Años que nadie había mirado al inventar la estrategia. Es la única prueba histórica que vale.",
    "Neto por operación": "Lo que deja en promedio cada compra con su venta, después de pagar los costos.",
    "Operación": "Una compra con su venta. Hasta que no se vende, no cuenta.",
    "RSI": "Un número de 0 a 100. Muy bajo quiere decir que el precio cayó rápido.",
    "Stop": "El precio de emergencia: si cae hasta ahí, el bot vende para no perder más.",
    "Vela": "Lo que hizo el precio en un rato (por ejemplo, 2 horas): dónde empezó, dónde terminó y hasta dónde llegó.",
}


def glossary() -> None:
    st.markdown("\n".join(f"- **{word}:** {meaning}" for word, meaning in WORDS.items()))


def words() -> None:
    """El glosario a mano, sin irse de la página."""
    with st.popover("Palabras difíciles", icon=":material/help:"):
        glossary()


def page() -> None:
    cfg = load_config()
    look.heading("Cómo funciona", "Lo que hace el bot, contado sin vueltas.")
    steps = (
        (":material/visibility: Mira", f"Mientras está prendido, revisa los precios cada {num(cfg.tick_seconds)} segundos. Mirar no es comprar."),
        (":material/shopping_cart: Compra", "Solo cuando se cumplen todas las condiciones de una estrategia, a la hora en que esa estrategia decide."),
        (":material/sell: Vende", "Por su cuenta, con lo primero que pase: se cumple la regla de venta, se termina el tiempo o el precio toca el stop."),
    )
    for column, (title, text) in zip(st.columns(3), steps):
        with column.container(border=True, height="stretch"):
            st.markdown(f"**{title}**")
            st.write(text)

    st.subheader("Cuándo trabaja")
    st.markdown(
        "- **Cripto:** las 24 horas, todos los días.\n"
        "- **Bolsa:** solo con la bolsa de Nueva York abierta. Al costado se ve si está abierta y cuándo cambia.\n"
        "- **Con la compu apagada o suspendida:** nada. No compra ni mueve los stops; solo quedan los de respaldo en Alpaca."
    )
    st.subheader("Por qué puede pasar días sin comprar")
    st.write(
        "Es a propósito. Cada compra tiene un costo, y operar todo el tiempo lo multiplica. Por eso cada estrategia espera una situación puntual. "
        "Varias estrategias de cripto, además, no compran mientras Bitcoin está en baja."
    )
    st.subheader("Cómo saber si sirve")
    st.markdown(
        "1. **Exámenes:** cómo le fue con años que nadie había mirado al inventarla.\n"
        "2. **En vivo:** si lo repite ahora con dinero ficticio, durante 2 o 3 meses y al menos 50 operaciones. Con menos, puede ser suerte.\n\n"
        "Nada de esto garantiza ganancias ni es una recomendación de inversión."
    )
    st.subheader("Palabras difíciles")
    glossary()
