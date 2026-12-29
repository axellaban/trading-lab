"""El tablero. Se abre con: python3 -m lab tablero (en Windows, py -m lab tablero)"""

import streamlit as st

from lab.bootstrap import COMMAND
from lab.config import load_config
from lab.panel import ayuda, bitacora, data, estrategias, examenes, laboratorio, vivo
from lab.runner import DATABASES, DEMO_DAYS, run_replay

st.set_page_config(page_title="Laboratorio de trading", page_icon=":material/candlestick_chart:", layout="wide")


def welcome() -> None:
    """Todavía no hay ningún libro: ofrece la demo, que no necesita nada."""
    st.title("Laboratorio de trading")
    st.write(
        "Siete estrategias compitiendo con dinero ficticio y precios reales de la bolsa y de cripto. "
        f"Para verlo funcionar ya mismo, la demo hace que el bot reviva los últimos {DEMO_DAYS} días de mercado."
    )
    if st.button("Crear la demo", type="primary", icon=":material/play_arrow:"):
        bar = st.progress(0.0, "El bot está reviviendo el mercado, vela por vela...")
        run_replay(load_config(), DATABASES["demo"], progress=lambda done: bar.progress(min(done, 1.0))).close()
        st.rerun()
    st.write(f"Para operar en vivo con dinero ficticio, en una terminal: `{COMMAND} bot`")


modes = data.modes()
if modes:
    with st.sidebar:
        st.title("Laboratorio de trading")
        st.caption("Dinero ficticio, precios reales.")
        st.selectbox("Cuenta", modes, format_func=data.MODES.get, key="mode")
        st.fragment(vivo.sidebar, run_every=5)(st.session_state["mode"])
    pages = [
        st.Page(vivo.page, title="En vivo", icon=":material/monitoring:", url_path="vivo", default=True),
        st.Page(estrategias.page, title="Estrategias", icon=":material/candlestick_chart:", url_path="estrategias"),
        st.Page(examenes.page, title="Exámenes", icon=":material/fact_check:", url_path="examenes"),
        st.Page(laboratorio.page, title="Laboratorio", icon=":material/science:", url_path="laboratorio"),
        st.Page(bitacora.page, title="Bitácora", icon=":material/list_alt:", url_path="bitacora"),
        st.Page(ayuda.page, title="Cómo funciona", icon=":material/help:", url_path="ayuda"),
    ]
    st.navigation(pages, position="top").run()
else:
    st.navigation([st.Page(welcome, title="Bienvenida")], position="hidden").run()
