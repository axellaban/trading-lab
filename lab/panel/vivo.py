"""Página "En vivo": cómo van las cuentas ahora y qué hay comprado."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from ..bootstrap import COMMAND
from ..config import is_etf, load_config
from ..store import utcnow
from ..strategies import BY_KEY
from ..text import length, num, pct
from . import data, look

EVIDENCE = 50  # operaciones cerradas desde las que un resultado empieza a decir algo


def page() -> None:
    mode = st.session_state["mode"]
    demo_notice(mode)
    # Se actualiza solo cada 5 segundos; la demo no cambia, así que no hace falta
    st.fragment(_board, run_every=None if mode == "demo" else 5)(mode)


def demo_notice(mode: str) -> None:
    if mode == "demo":
        st.info("Esto es la **demo**: el bot reviviendo mercado del pasado. Nada de lo que ves acá está pasando ahora.", icon=":material/history:")


def _board(mode: str) -> None:
    cfg = load_config()
    with data.ledger(mode) as db:
        state = data.status(db, mode)
        accounts = data.accounts(db, mode, state, cfg)
        held = data.open_positions(db, cfg)
        distance = data.climate(db)
        news = data.events(db, ["compra", "venta", "aviso", "error", "info"], None, limit=8)
    history = data.curves(mode, state.snapshot, cfg.capital)

    _headline(accounts, held, distance, cfg.capital * len(accounts))
    if len(history) > 1:
        total = history.sum(axis=1)
        total.loc[pd.Timestamp(state.now)] = accounts["Resultado"].sum()
        st.subheader(f"Resultado de las {len(accounts)} cuentas juntas", help="En dólares ficticios, con las comisiones ya descontadas.")
        look.show(look.lines({"Resultado": data.thin(total.to_frame("x"), 500)["x"]}), key="total")
        with st.expander("Ver los números por semana"):
            weekly = total.resample("W").last().rename("Resultado").to_frame()
            weekly["Cambio"] = weekly["Resultado"].diff().fillna(weekly["Resultado"])
            weekly.insert(0, "Semana", [f"{d:%d/%m/%Y}" for d in weekly.index])
            st.dataframe(look.table(weekly[::-1], {"Resultado": "usd_sign", "Cambio": "usd_sign"}), hide_index=True)
    elif mode != "demo":
        st.info("El gráfico aparece cuando el bot lleva media hora prendido.")
    _accounts_table(accounts)
    if "Sin precios" in set(accounts["Ahora"]):
        st.caption("Las de bolsa no juegan en esta demo: sus precios históricos no vienen en el repositorio. En vivo, con tus claves de Alpaca, sí.")
    _positions(mode, held, state, waiting=int(accounts["Ahora"].str.startswith("Frenada").sum()))
    if len(news):
        st.subheader("Últimos movimientos")
        news["at"] = [f"{look.local(t):%d/%m %H:%M}" for t in news["at"]]
        st.dataframe(news[["at", "text"]].set_axis(["Hora", "Qué pasó"], axis=1), hide_index=True, column_config={"Hora": st.column_config.Column(width=110)})


def _headline(accounts: pd.DataFrame, held: pd.DataFrame, distance: str | None, capital: float) -> None:
    result, day = accounts["Resultado"].sum(), accounts["24 h"].sum()
    row = st.container(horizontal=True)  # en pantallas angostas bajan de renglón en vez de cortarse
    moved = abs(result) >= 0.5  # una cuenta recién estrenada no va ni para arriba ni para abajo
    row.metric(
        "Resultado total", f"{num(result, sign=True)} USD", f"{pct(result / capital)} de {num(capital)} USD",
        delta_color="normal" if moved else "off", delta_arrow="auto" if moved else "off", border=True,
    )  # fmt: skip
    row.metric("Últimas 24 horas", f"{num(day, sign=True)} USD", pct(day / capital, 2), border=True)
    invested = held["Invertido"].sum() if len(held) else 0
    amount = "1 compra abierta" if len(held) == 1 else f"{len(held)} compras abiertas"
    row.metric("Invertido ahora", f"{num(invested)} USD", amount, delta_color="off", delta_arrow="off", border=True)
    if distance:
        falling = distance.startswith("-")
        row.metric(
            "Clima del mercado", "BTC en baja" if falling else "BTC en suba", f"{distance} vs. 50 días", border=True,
            help="Distancia de BTC a su media de 50 días. Las estrategias que compran cripto a favor de la tendencia "
            "esperan a que esté arriba, con la media subiendo.",
        )  # fmt: skip


def _accounts_table(accounts: pd.DataFrame) -> None:
    st.subheader(f"Las {len(accounts)} cuentas", help="Cada estrategia maneja su propia cuenta virtual, como si las otras no existieran.")
    shown = accounts.drop(columns=["clave", "24 h"])
    shown.insert(shown.columns.get_loc("Oper.") + 1, "Evidencia", shown["Oper."].clip(upper=EVIDENCE))
    formats = {"Resultado": "usd_sign", "%": "pct", "Aciertos": "share", "Neto/oper.": "pct2", "Oper.": "count"}
    st.dataframe(
        look.table(shown, formats, tinted=("Resultado", "%", "Neto/oper.")),
        hide_index=True,
        placeholder="-",
        column_config={
            "Ahora": st.column_config.Column(width=138),
            "Oper.": st.column_config.Column(help="Operaciones cerradas: compra y venta completas."),
            "Evidencia": st.column_config.ProgressColumn(
                min_value=0, max_value=EVIDENCE, format=" ", width=70,
                help=f"Con menos de {EVIDENCE} operaciones cerradas, un buen (o mal) resultado puede ser suerte.",
            ),
            "Evolución": st.column_config.LineChartColumn(width=74, color="gray"),
            "Neto/oper.": st.column_config.Column(help="Lo que deja en promedio cada operación, después de pagar comisiones."),
        },
    )  # fmt: skip


def _positions(mode: str, held: pd.DataFrame, state: data.Status, waiting: int) -> None:
    st.subheader("Compras abiertas")
    if held.empty:
        why = f" {waiting} estrategias esperan que BTC vuelva a estar en suba." if waiting else ""
        why += " Las de bolsa compran recién cuando abre." if state.exchange == "cerrada" else ""
        st.caption(f"Ninguna por ahora, y es normal: cada una espera su momento.{why}")
        return

    def until(p: pd.Series) -> str:
        if p["vendiendo"]:
            return "vendiendo ahora" if state.exchange != "cerrada" or not is_etf(p["Activo"]) else "al abrir la bolsa"
        if pd.notna(p["Vence"]):
            return f"en {length(p['Vence'] - state.now)}"
        s = BY_KEY.get(p["clave"])
        return f"a las {s.session.days} ruedas" if s and s.session else "sin límite"

    shown = held.drop(columns=["id", "clave", "vendiendo"])
    shown["Desde"] = [f"{look.local(t):%d/%m %H:%M}" for t in shown["Desde"]]
    shown["Vence"] = held.apply(until, axis=1)
    formats = {"Invertido": "usd", "Compra": "price", "Ahora": "price", "Resultado": "usd_sign", "%": "pct", "Stop": "price", "Hasta el stop": "pct"}
    style = look.table(shown, formats, tinted=("Resultado", "%"))
    if not state.alive:
        st.dataframe(style, hide_index=True)
        return
    picked = st.dataframe(style, hide_index=True, on_select="rerun", selection_mode="single-row", key="abiertas").selection.rows
    if picked and picked[0] < len(held):
        p = held.iloc[picked[0]]
        if p["vendiendo"]:
            st.caption("Esa ya se está vendiendo.")
        elif st.button(f"Vender ya {p['Activo']} de {p['Estrategia']}", icon=":material/sell:"):
            data.ask_bot(mode, "cerrar", str(p["id"]))
            waits = is_etf(p["Activo"]) and state.exchange == "cerrada"
            st.toast(f"Pedido enviado. El bot la vende {'apenas abra la bolsa' if waits else 'en unos segundos'}.")
    else:
        st.caption("Marcá una fila para poder venderla a mano.")


def sidebar(mode: str) -> None:
    """Estado del bot y botones. Siempre a la vista."""
    with data.ledger(mode) as db:
        state = data.status(db, mode)
        beat = db.execute("SELECT value FROM kv WHERE key = 'latido'").fetchone()
    if mode == "demo":
        st.badge("Historia repetida", icon=":material/history:", color="gray")
        st.caption(f"El bot revivió el mercado del {look.local(state.started):%d/%m/%Y} al {look.local(state.now):%d/%m/%Y}. No opera en vivo.")
        return
    if not state.alive:
        st.badge("Bot apagado", icon=":material/power_off:", color="red")
        away = f" Último ciclo hace {length(utcnow() - data.parse(beat[0]))}." if beat else ""
        st.caption(f"Para prenderlo: `{COMMAND} bot{' --simulado' if mode == 'simulado' else ''}`.{away}")
        if mode == "paper":
            st.caption("Mientras tanto, cada compra abierta tiene su stop de respaldo en Alpaca.")
        return
    if state.paused:
        st.badge("En pausa", icon=":material/pause:", color="orange")
        st.caption("Cuida lo que está abierto, pero no compra.")
    else:
        st.badge("Bot prendido", icon=":material/check:", color="green")
    if state.exchange_text:
        st.caption(state.exchange_text)
    if state.pending:
        st.caption("Esperando que el bot cumpla el pedido...")
    if state.paused:
        if st.button("Reanudar compras", icon=":material/play_arrow:", width="stretch"):
            data.ask_bot(mode, "reanudar")
    elif st.button("Pausar compras", icon=":material/pause:", width="stretch"):
        data.ask_bot(mode, "pausar")
    if st.button("Vender todo y pausar", icon=":material/front_hand:", type="primary", width="stretch"):
        _confirm_close_all(mode)
    if st.button("Orden de prueba", icon=":material/science:", width="stretch", help="Compra 25 USD ficticios de BTC y los vende al minuto."):
        data.ask_bot(mode, "probar")
        st.toast("Orden de prueba enviada. Seguila en la Bitácora.")


@st.dialog("¿Vender todo?")
def _confirm_close_all(mode: str) -> None:
    st.write(
        "El bot vende todas las compras abiertas al precio de ahora y deja de comprar hasta que lo reanudes. "
        "Los ETF solo se pueden vender con la bolsa abierta: si está cerrada, salen apenas abra."
    )
    if st.button("Sí, vender todo", type="primary"):
        data.ask_bot(mode, "cerrar_todo")
        st.rerun()
