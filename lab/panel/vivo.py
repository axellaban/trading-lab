"""Página "En vivo": cómo van las cuentas ahora y qué hay comprado."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from ..bootstrap import COMMAND
from ..config import Config, is_etf, load_config
from ..store import utcnow
from ..strategies import BY_KEY, STRATEGIES
from ..text import length, num, pct, when
from . import data, estrategias, look

EVIDENCE = 50  # operaciones cerradas desde las que un resultado empieza a decir algo


def page() -> None:
    mode = st.session_state["mode"]
    look.heading("En vivo", "Qué está haciendo el bot y cómo le va a cada estrategia, en dólares ficticios.")
    look.demo_notice(mode)
    # Se actualiza solo cada 5 segundos; la demo no cambia, así que no hace falta
    st.fragment(_board, run_every=None if mode == "demo" else 5)(mode)


def _board(mode: str) -> None:
    cfg = load_config()
    with data.ledger(mode) as db:
        state = data.status(db, mode)
        accounts = data.accounts(db, mode, state, cfg)
        held = data.open_positions(db, cfg)
        distance = data.climate(db)
        news = data.events(db, ["compra", "venta", "aviso", "error", "info"], None, limit=8, cuts=False)
        link = data.connection(db, state)
    history = data.curves(mode, state.snapshot, cfg.capital)

    if mode != "demo":
        _now(mode, accounts, held, state, cfg, link)
    _headline(accounts, held, distance, cfg.capital * len(accounts))
    total = history.sum(axis=1) if len(history) else pd.Series(dtype=float)
    if len(total):
        total.loc[pd.Timestamp(state.now)] = accounts["Resultado"].sum()
    if len(total) > 1 and total.abs().max() >= 0.5:  # una línea en cero no dice nada
        st.subheader(f"Resultado de las {len(accounts)} cuentas juntas", help="En dólares ficticios, con las comisiones ya descontadas.")
        look.show(look.lines({"Resultado": data.thin(total.to_frame("x"), 500)["x"]}), key="total")
        with st.expander("Ver los números por semana"):
            weekly = total.resample("W").last().rename("Resultado").to_frame()
            weekly["Cambio"] = weekly["Resultado"].diff().fillna(weekly["Resultado"])
            weekly.insert(0, "Semana", [f"{d:%d/%m/%Y}" for d in weekly.index])
            st.dataframe(look.table(weekly[::-1], {"Resultado": "usd_sign", "Cambio": "usd_sign"}), hide_index=True)
    elif mode != "demo":
        st.caption("El gráfico con la evolución aparece después de la primera compra.")
    _accounts_table(mode, accounts)
    if "Sin precios" in set(accounts["Ahora"]):
        st.caption("Las de bolsa no juegan en esta demo: sus precios históricos no vienen en el repositorio. En vivo, con tus claves de Alpaca, sí.")
    _positions(mode, held, state, waiting=int((accounts["Ahora"] == data.WAITS_BTC).sum()))
    if len(news):
        st.subheader("Últimos movimientos")
        news["at"] = [f"{look.local(t):%d/%m %H:%M}" for t in news["at"]]
        st.dataframe(news[["at", "text"]].set_axis(["Hora", "Qué pasó"], axis=1), hide_index=True, column_config={"Hora": st.column_config.Column(width=110)})
    if link:
        st.caption(_cuts(link, state))


def _cuts(link: data.Connection, state: data.Status) -> str:
    """Los cortes de conexión del último día, en una línea."""
    text = f"Hubo cortes de conexión con Alpaca; el último, {when(link.last, state.now)}."
    if state.alive:
        text += {"bien": " Ya se recuperó: no hace falta hacer nada.", "reintentando": " El bot está reintentando.", "mal": " Todavía no se recuperó."}[link.state]
    return f"{text} El detalle está en la Bitácora."


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _now(mode: str, accounts: pd.DataFrame, held: pd.DataFrame, state: data.Status, cfg: Config, link: data.Connection | None) -> None:
    """Lo primero que se lee: qué está haciendo el bot, en una frase."""
    if not state.alive:
        st.warning(f"**El bot está apagado.** No compra ni mueve los stops. Para prenderlo: `{command(mode)}`", icon=":material/power_off:")
        return
    if link and link.state == "mal":
        risk = " Mientras tanto puede no vender a tiempo." if len(held) else ""
        risk += " Cada compra abierta tiene su stop de respaldo en Alpaca." if len(held) and mode == "paper" else ""
        st.warning(
            f"**Alpaca no está contestando bien.** El bot sigue prendido y reintenta solo.{risk} Si no se arregla en unos minutos, revisá tu internet.",
            icon=":material/wifi_off:",
        )
        return
    doing = accounts["Ahora"].value_counts()
    waits = [
        _count(doing[label], one, many)
        for label, one, many in (
            ("Buscando entrada", "estrategia busca el momento de comprar", "estrategias buscan el momento de comprar"),
            (data.WAITS_BTC, "espera que suba Bitcoin", "esperan que suba Bitcoin"),
            ("Bolsa cerrada", "espera que abra la bolsa", "esperan que abra la bolsa"),
        )
        if label in doing
    ]
    bought = f"Tiene {_count(len(held), 'compra abierta', 'compras abiertas')}." if len(held) else "Todavía no hay nada comprado."
    with st.container(border=True, gap="xsmall"):
        if state.paused:
            st.markdown("**:material/pause: Las compras están en pausa**")
            st.write(f"{bought} El bot cuida lo que está abierto, pero no compra hasta que toques *Reanudar compras*.")
            return
        st.markdown("**:material/visibility: El bot está mirando el mercado**")
        st.write(" ".join([bought, *([f"{'; '.join(waits)}."] if waits else [])]))
        st.caption(f"Revisa los precios cada {num(cfg.tick_seconds)} segundos y compra solo cuando se cumplen las reglas. Puede pasar días sin comprar.")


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
            "Clima del mercado", "BTC en baja" if falling else "BTC en suba", f"{distance} vs. su promedio", border=True,
            help="Distancia de BTC a su media de 50 días. Las estrategias que compran cripto a favor de la tendencia "
            "esperan a que esté arriba, con la media subiendo.",
        )  # fmt: skip


def _accounts_table(mode: str, accounts: pd.DataFrame) -> None:
    title = st.container(horizontal=True, vertical_alignment="center", horizontal_alignment="distribute")
    title.subheader(f"Las {len(accounts)} cuentas", help="Cada estrategia maneja su propia cuenta virtual, como si las otras no existieran.")
    everything = title.toggle("Ver todos los números", key="todo")
    shown = accounts.drop(columns=["clave", "24 h"])
    shown.insert(shown.columns.get_loc("Oper.") + 1, "Evidencia", shown["Oper."].clip(upper=EVIDENCE))
    formats = {"Resultado": "usd_sign", "%": "pct", "Aciertos": "share", "Neto/oper.": "pct2", "Oper.": "count"}
    extra = {
        "%": st.column_config.Column(),
        "Oper.": st.column_config.Column(help="Operaciones cerradas: compra y venta completas."),
        "Aciertos": st.column_config.Column(help="Qué parte de las operaciones terminó en ganancia."),
        "Neto/oper.": st.column_config.Column(help="Lo que deja en promedio cada operación, después de pagar comisiones."),
    }
    picked = st.dataframe(
        look.table(shown, formats, tinted=("Resultado", "%", "Neto/oper.")),
        hide_index=True,
        placeholder="-",
        on_select="rerun",
        selection_mode="single-row",
        key="cuentas",
        column_config={
            "Ahora": st.column_config.Column("Qué hace ahora", width=138 if everything else 150),
            "Resultado": st.column_config.Column("Resultado" if everything else "Resultado (USD)"),
            "Evidencia": st.column_config.ProgressColumn(
                min_value=0, max_value=EVIDENCE, format=f"%d de {EVIDENCE}", width=120,
                help=f"Operaciones cerradas. Con menos de {EVIDENCE}, un buen (o mal) resultado puede ser suerte.",
            ),
            "Evolución": st.column_config.LineChartColumn(width=70 if everything else 90, color="gray"),
            **(extra | {"Evidencia": None} if everything else dict.fromkeys(extra)),  # con todo a la vista, "Oper." ya lo dice
        },
    ).selection.rows  # fmt: skip
    if picked and picked[0] < len(accounts):
        _explain(mode, accounts.iloc[picked[0]]["clave"])
    else:
        st.caption("Marcá una fila para ver qué hace esa estrategia y qué le falta para comprar.")


def _explain(mode: str, key: str) -> None:
    """La estrategia elegida, contada en pocas líneas."""
    s = next((s for s in STRATEGIES if s.key == key), None)
    if s is None:
        st.caption("Esa estrategia ya no opera. Sigue en la tabla porque sus resultados cuentan.")
        return
    with data.ledger(mode) as db:
        checks, _ = data.watch(db, s.key)
    with st.container(border=True):
        st.markdown(f"**{s.name}** · {s.market}, {s.style.lower()}")
        st.write(s.idea)
        st.write(" ".join(filter(None, [estrategias.rhythm(s), estrategias.closest(checks)])))
        if exams := estrategias.record(s):
            st.caption(exams)
        if st.button("Ver sus reglas y el gráfico", icon=":material/candlestick_chart:"):
            st.session_state["estrategia"] = s
            st.switch_page(st.Page(estrategias.page, title="Estrategias", url_path="estrategias"))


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
    hidden = {} if st.session_state.get("todo") else dict.fromkeys(("Compra", "Ahora", "Stop", "Desde"))
    formats = {"Invertido": "usd", "Compra": "price", "Ahora": "price", "Resultado": "usd_sign", "%": "pct", "Stop": "price", "Hasta el stop": "pct"}
    style = look.table(shown, formats, tinted=("Resultado", "%"))
    if not state.alive:
        st.dataframe(style, hide_index=True, column_config=hidden)
        return
    picked = st.dataframe(style, hide_index=True, on_select="rerun", selection_mode="single-row", key="abiertas", column_config=hidden).selection.rows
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


def command(mode: str) -> str:
    return f"{COMMAND} bot{' --simulado' if mode == 'simulado' else ''}"


def sidebar(mode: str) -> None:
    """Estado del bot y botones. Siempre a la vista."""
    with data.ledger(mode) as db:
        state = data.status(db, mode)
    if mode == "demo":
        st.badge("Historia repetida", icon=":material/history:", color="gray")
        st.caption(f"El bot revivió el mercado del {look.local(state.started):%d/%m/%Y} al {look.local(state.now):%d/%m/%Y}. No opera en vivo.")
        return
    if not state.alive:
        st.badge("Bot apagado", icon=":material/power_off:", color="red")
        away = f" Miró el mercado por última vez hace {length(utcnow() - state.beat)}." if state.beat else ""
        st.caption(f"Para prenderlo: `{command(mode)}`.{away}")
        if mode == "paper":
            st.caption("Mientras tanto, cada compra abierta tiene su stop de respaldo en Alpaca.")
        return
    if state.paused:
        st.badge("En pausa", icon=":material/pause:", color="orange")
        st.caption("Cuida lo que está abierto, pero no compra.")
    else:
        st.badge("Bot prendido", icon=":material/check:", color="green")
    st.caption(f"Miró el mercado hace {_count(max(round((utcnow() - state.beat).total_seconds()), 0), 'segundo', 'segundos')}.")
    if state.exchange_text:
        st.caption(state.exchange_text)
    if state.pending:
        st.caption("Esperando que el bot cumpla el pedido...")
    if state.paused:
        if st.button("Reanudar compras", icon=":material/play_arrow:", width="stretch"):
            data.ask_bot(mode, "reanudar")
    elif st.button("Pausar compras", icon=":material/pause:", width="stretch"):
        data.ask_bot(mode, "pausar")
    if st.button("Orden de prueba", icon=":material/science:", width="stretch", help="Compra 25 USD ficticios de BTC y los vende al minuto."):
        data.ask_bot(mode, "probar")
        st.toast("Orden de prueba enviada. Seguila en la Bitácora.")
    if st.button("Vender todo y pausar", icon=":material/front_hand:", type="tertiary", width="stretch", help="Para una emergencia. Antes de vender te pide confirmación."):
        _confirm_close_all(mode)


@st.dialog("¿Vender todo?")
def _confirm_close_all(mode: str) -> None:
    with data.ledger(mode) as db:
        held = data.open_positions(db, load_config())
    if len(held):
        verb, bought = ("vende", "compra") if len(held) == 1 else ("venden", "compras")
        st.write(f"Se {verb} **{len(held)} {bought}** al precio de ahora, con un resultado de {num(held['Resultado'].sum(), sign=True)} USD hasta este momento.")
        st.write("El bot deja de comprar hasta que lo reanudes. Los ETF solo se pueden vender con la bolsa abierta: si está cerrada, salen apenas abra.")
    else:
        st.write("Ahora no hay nada comprado. El bot solo deja de comprar, hasta que lo reanudes.")
    if st.button("Sí, vender todo" if len(held) else "Sí, pausar", type="primary"):
        data.ask_bot(mode, "cerrar_todo")
        st.rerun()
