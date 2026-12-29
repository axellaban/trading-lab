"""Página "Bitácora": todo lo que hizo el bot y por qué."""

from __future__ import annotations

import streamlit as st

from ..strategies import STRATEGIES
from . import data, look

LEVELS = {"compra": "Compras", "venta": "Ventas", "aviso": "Avisos", "error": "Errores", "info": "Encendido y apagado"}
ICONS = {"compra": "▲ Compra", "venta": "▼ Venta", "aviso": "● Aviso", "error": "✖ Error", "info": "Bot"}


def page() -> None:
    mode = st.session_state["mode"]
    look.heading("Bitácora", "Todo lo que hizo el bot y por qué, de lo más nuevo a lo más viejo.")
    look.demo_notice(mode)
    a, b = st.columns([3, 1])
    levels = a.pills("Mostrar", list(LEVELS), default=list(LEVELS), format_func=LEVELS.get, selection_mode="multi")
    strategy = b.selectbox("Estrategia", [None, *STRATEGIES], format_func=lambda s: s.name if s else "Todas")
    st.fragment(_events, run_every=None if mode == "demo" else 5)(mode, levels, strategy and strategy.key)


def _events(mode: str, levels: list[str], strategy: str | None) -> None:
    if not levels:
        return
    with data.ledger(mode) as db:
        events = data.events(db, levels, strategy)
    if events.empty:
        st.caption("Nada para mostrar con estos filtros.")
        return
    events["at"] = [f"{look.local(t):%d/%m/%y %H:%M:%S}" for t in events["at"]]
    events["level"] = events["level"].map(ICONS)
    shown = events[["at", "level", "text"]].set_axis(["Hora", "Tipo", "Qué pasó"], axis=1)
    st.dataframe(shown, hide_index=True, height=600 if len(shown) > 16 else "content", column_config={"Hora": st.column_config.Column(width=130), "Tipo": st.column_config.Column(width=90)})
    if len(events) == 500:
        st.caption("Se muestran los últimos 500.")
