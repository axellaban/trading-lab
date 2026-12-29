"""Página "Estrategias": las reglas de cada una, qué está esperando y dónde compró y vendió."""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd
import streamlit as st

from ..config import Config, load_config
from ..indicators import HOURS, ema
from ..sessions import trading_day
from ..strategies import STRATEGIES, Check, DayView, Strategy, View
from ..text import num, pct, price
from . import ayuda, data, look
from .examenes import exams_of

TIMEFRAMES = {"15min": "15 minutos", "1h": "1 hora", "2h": "2 horas", "4h": "4 horas", "bolsa": "media hora", "día": "un día"}
# Días que se muestran -> velas con las que se dibujan
ZOOMS = {"cripto": {2: "15min", 7: "1h", 30: "2h", 90: "4h"}, "bolsa": {7: "bolsa", 30: "bolsa", 120: "día"}}
ETFS = {
    "SPY": "S&P 500", "QQQ": "Nasdaq 100", "IWM": "empresas chicas", "DIA": "Dow Jones", "SMH": "chips",
    "TQQQ": "Nasdaq x3", "SQQQ": "Nasdaq x3, al revés", "IBIT": "Bitcoin",
}  # fmt: skip
INVERSE = ("SQQQ",)  # ganan cuando el mercado baja


def page() -> None:
    mode, cfg = st.session_state["mode"], load_config()
    look.heading("Estrategias", "Qué espera cada una para comprar, sus reglas y dónde compró y vendió.")
    look.demo_notice(mode)
    a, b, c = st.columns([2, 1, 1])
    # Abre en la que se eligió en "En vivo" o, si no, en la primera de medias móviles
    st.session_state.setdefault("estrategia", next((s for s in STRATEGIES if s.emas), STRATEGIES[0]))
    strategy = a.selectbox("Estrategia", STRATEGIES, key="estrategia", format_func=lambda s: f"{s.name} · {s.market}, {s.style.lower()}")
    with data.ledger(mode) as db:
        trades, held = data.closed_trades(db, strategy.key), data.open_positions(db, cfg)
        checks, seen_at = data.watch(db, strategy.key)
        state = data.status(db, mode)
    held = held[held["clave"] == strategy.key] if len(held) else held
    # De entrada, lo que mira la estrategia o el activo donde pasó algo más recientemente
    options, guide = assets(strategy, cfg), strategy.session.guide if strategy.session else None
    recent = guide or (held["Activo"].iloc[0] if len(held) else trades["symbol"].iloc[0] if len(trades) else options[0])
    symbol = b.selectbox(
        "Activo", options, index=options.index(recent) if recent in options else 0, key=f"activo-{mode}-{strategy.key}",
        format_func=lambda s: f"{s} · {ETFS[s]}" if s in ETFS else s,
    )  # fmt: skip
    # Y un período que alcance a mostrarlo
    last = held["Desde"].iloc[0] if len(held) else trades["closed_at"].iloc[0] if len(trades) else state.now
    zooms = ZOOMS[strategy.market]
    enough = 30 if not strategy.session else 120 if strategy.session.at_close else 7
    wide = next((i for i, d in enumerate(zooms) if d >= enough and state.now - last < timedelta(days=d)), len(zooms) - 1)
    days = c.selectbox("Período", list(zooms), index=wide, format_func=lambda d: f"Últimos {d} días", key=f"dias-{mode}-{strategy.key}")

    _idea(strategy)
    _waiting(checks, seen_at)
    _rules(strategy)
    draw = _etf_chart if strategy.session else _coin_chart
    draw(mode, strategy, symbol, days, trades, held, state.now)
    _trades(trades)


def assets(s: Strategy, cfg: Config) -> list[str]:
    """Lo que se puede graficar: lo que la estrategia compra y, si mira otra cosa, también eso."""
    if not s.session:
        return list(cfg.symbols)
    return list(dict.fromkeys([s.session.guide or s.session.symbols[0], *s.session.symbols]))


# ------------------------------------------------------------------ reglas en palabras


def conditions(s: Strategy) -> tuple[dict[str, list[Check]], list[Check]]:
    """Las condiciones de compra de cada activo y las de venta. Se usan los nombres: los precios son de relleno."""
    index = pd.DatetimeIndex(["2024-01-02 14:30"], tz="UTC")
    bar = pd.DataFrame({c: 1.0 for c in ("open", "high", "low", "close", "volume", "vwap")} | {"minutes": 30}, index=index)
    if not s.session:
        climate = pd.DataFrame({"distance": 0.0, "slope": 0.0}, index=index)
        return {"": s.rules(View(bar, bar, climate, s.timeframe))}, []
    buy = {symbol: s.rules(DayView(bar, symbol)) for symbol in s.session.symbols}
    leave = s.session.leave(DayView(bar, s.session.symbols[0])) if s.session.leave else []
    same = len({tuple(c.label for c in checks) for checks in buy.values()}) == 1
    return ({"": next(iter(buy.values()))} if same else buy), leave


def entrance(s: Strategy) -> str:
    """Cuándo mira si tiene que comprar, en palabras."""
    if not s.session:
        return f"si al cerrar una vela de {TIMEFRAMES[s.timeframe]} se cumple todo esto:"
    if s.session.at_close:
        return "5 minutos antes de que cierre la bolsa, si se cumple esto:"
    return "si al terminar cada media hora de bolsa se cumple todo esto:"


def rhythm(s: Strategy) -> str:
    """Cada cuánto decide, en palabras."""
    if not s.session:
        return f"Decide cada {TIMEFRAMES[s.timeframe].removeprefix('1 ')}, todos los días."
    if s.session.at_close:
        return "Decide una vez por día, 5 minutos antes de que cierre la bolsa."
    return "Decide cada media hora, con la bolsa abierta."


def closest(checks: pd.DataFrame) -> str:
    """Qué tan cerca está de comprar, en una frase. Vacío si el bot todavía no miró nada."""
    if checks.empty:
        return ""
    best = checks[checks["Cumple"] == checks["Cumple"].max()]
    first = best.iloc[0]
    total, met = len(first["checks"]), first["Cumple"]
    if met == total:
        return f"{first['Activo']} cumple todas las condiciones."
    if len(best) > 1:
        return f"Los más cerca de una compra son {', '.join(best['Activo'].iloc[:-1])} y {best['Activo'].iloc[-1]}: cumplen {met} de {total} condiciones."
    missing = "; ".join(c["que"] for c in first["checks"] if not c["ok"])
    return f"El más cerca de una compra es {first['Activo']}: cumple {met} de {total} condiciones. Le falta: {missing}."


def exits(s: Strategy) -> list[str]:
    """Cuándo vende, en palabras."""
    if s.session:
        return _exits_in_session(s)
    out = [f"Si el precio cae {num(s.stop_atr)} ATR desde la compra (el ATR es lo que se mueve la moneda en una vela típica)."]
    if s.trail_atr:
        out.append(f"Ese stop va subiendo: queda siempre a {num(s.trail_atr)} ATR del precio más alto alcanzado.")
    if s.max_hours:
        out.append(f"A las {num(s.max_hours)} horas, pase lo que pase.")
    else:
        out.append("No tiene límite de tiempo: puede durar desde horas hasta semanas.")
    return out


def _exits_in_session(s: Strategy) -> list[str]:
    session, out = s.session, []
    if session.leave:
        asked = " y ".join(f"{c.label[0].lower()}{c.label[1:]}" for c in conditions(s)[1])
        out.append(f"{'5 minutos antes del cierre' if session.at_close else 'Al terminar una media hora'}, la primera vez que se cumpla: {asked}.")
    elif not session.at_close:
        out.append("Al terminar una media hora, si algo de eso dejó de cumplirse.")
    if session.at_open:
        out.append(f"{'Al día siguiente' if session.days == 1 else f'A las {session.days} ruedas (días de bolsa)'}, apenas abre la bolsa, pase lo que pase.")
    elif session.days:
        out.append(f"A las {session.days} ruedas (días de bolsa), pase lo que pase.")
    else:
        out.append("5 minutos antes del cierre, pase lo que pase: nunca se queda de un día para el otro.")
    return [*out, f"Freno de emergencia: si cae {pct(session.stop, 0, sign=False)} desde la compra."]


def record(strategy: Strategy) -> str:
    """Cómo le fue en sus exámenes, en una línea. Vacío si todavía no los rindió."""
    changed = data.exams_changed_at()
    summary = data.exams(changed)[0] if changed else {"estrategias": {}}
    results = summary["estrategias"].get(strategy.key)
    if not results:
        return ""
    marks = [f"{pct(results[k]['retorno'])} ({summary['periodos'][k]['nombre'].lower()})" for k in exams_of(summary, strategy.key)]
    return f"En sus exámenes: {' y '.join(marks)}."


def _idea(strategy: Strategy) -> None:
    st.write(strategy.idea)
    if exams := record(strategy):
        st.caption(exams)


def _rules(strategy: Strategy) -> None:
    title = st.container(horizontal=True, vertical_alignment="center", horizontal_alignment="distribute")
    title.subheader("Sus reglas")
    with title:
        ayuda.words()
    left, right = st.columns(2)
    with left.container(border=True, height="stretch"):
        st.markdown(f"**Compra** {entrance(strategy)}")
        for symbol, checks in conditions(strategy)[0].items():
            title = f"Para comprar **{symbol}** ({ETFS.get(symbol, 'ETF')}):\n" if symbol else ""
            st.markdown(title + "\n".join(f"- {c.label}" for c in checks))
    with right.container(border=True, height="stretch"):
        st.markdown("**Vende** con lo primero que pase:")
        st.markdown("\n".join(f"- {text}" for text in exits(strategy)))


# ------------------------------------------------------------------ gráficos


def marks_of(trades: pd.DataFrame, held: pd.DataFrame, since: datetime, seen: pd.Series | None = None) -> pd.DataFrame:
    """Dónde va cada compra y cada venta en el gráfico.

    `seen` es para cuando se dibuja otro ETF que el comprado: las marcas van a la altura del precio que se ve.
    """
    rows = []

    def add(symbol: str, at: datetime, paid: float, kind: str, name: str, extra: str = "") -> None:
        if at < since:
            return  # si compró antes de lo que se ve, solo se marca la venta
        height = paid if seen is None else float(seen.iloc[max(seen.index.searchsorted(pd.Timestamp(at), side="right") - 1, 0)])
        rows.append({"at": pd.Timestamp(at), "y": height, "kind": kind, "name": name, "text": f"{symbol if seen is not None else ''} a {price(paid)}{extra}".strip()})

    def bought(symbol: str, at: datetime, paid: float) -> None:
        kind = "baja" if symbol in INVERSE and seen is not None else "compra"
        add(symbol, at, paid, kind, "Compra" if seen is None else f"Compra {symbol} (a la {'baja' if kind == 'baja' else 'suba'})")

    for t in trades.itertuples():
        bought(t.symbol, t.opened_at, t.entry)
        won = t.pnl > 0
        add(t.symbol, t.closed_at, t.exit, "gana" if won else "pierde", f"Venta con {'ganancia' if won else 'pérdida'}", f" ({pct(t.retorno)})")
    for _, p in held.iterrows():
        bought(p["Activo"], p["Desde"], p["Compra"])
    return pd.DataFrame(rows)


def _coin_chart(mode: str, strategy: Strategy, symbol: str, days: int, trades: pd.DataFrame, held: pd.DataFrame, now: datetime) -> None:
    longest = max(strategy.emas, default=0)
    warmup = timedelta(hours=longest * 4 * HOURS[strategy.timeframe])  # velas previas para que las medias sean exactas
    start, frame = now - timedelta(days=days), ZOOMS["cripto"][days]
    with data.ledger(mode) as db:
        candles = data.candles(db, symbol, strategy.timeframe, start - warmup)
        drawn = data.candles(db, symbol, frame, start)  # solo cambia el dibujo, no las reglas
    if drawn.empty:
        st.info("Todavía no hay velas guardadas. El bot las baja al prenderse.")
        return
    first = drawn.index[0]
    emas = {f"EMA {n}": ema(candles["close"], n)[first:] for n in strategy.emas}
    current = held[held["Activo"] == symbol] if len(held) else held
    stops = {"Stop" if len(current) == 1 else f"Stop {i}": s for i, s in enumerate(current["Stop"], 1)} if len(current) else {}
    marks = marks_of(trades[trades["symbol"] == symbol] if len(trades) else trades, current, first)
    st.subheader(f"{symbol}, velas de {TIMEFRAMES[frame]}")
    look.show(look.candle_chart(drawn, emas, marks, stops), key="velas")


def _etf_chart(mode: str, strategy: Strategy, symbol: str, days: int, trades: pd.DataFrame, held: pd.DataFrame, now: datetime) -> None:
    session, frame = strategy.session, ZOOMS["bolsa"][days]
    with data.ledger(mode) as db:
        bars = data.bars(db, symbol)
    if bars.empty:
        st.info("Todavía no hay velas guardadas. El bot las baja al prenderse con las claves de Alpaca.")
        return
    watched = symbol == (session.guide or symbol)  # sus líneas solo tienen sentido sobre el ETF que mira
    extra = session.lines(DayView(bars, symbol)) if session.lines and watched and (frame == "bolsa" or session.at_close) else {}
    seen = bars["open"] if session.guide == symbol else None
    if seen is None:
        trades = trades[trades["symbol"] == symbol] if len(trades) else trades
        held = held[held["Activo"] == symbol] if len(held) else held
    day = trading_day(bars)
    drawn = by_day(bars) if frame == "día" else bars
    drawn = drawn[pd.Timestamp(now - timedelta(days=days)) :]
    if drawn.empty:
        st.info("No hay velas de la bolsa en este período.")
        return

    def cut(line: pd.Series) -> pd.Series:
        if frame == "día":
            line = line.groupby(day).last().set_axis(by_day(bars).index)
        return line[drawn.index]

    extra = {name: tuple(map(cut, line)) if isinstance(line, tuple) else cut(line) for name, line in extra.items()}
    st.subheader(f"{symbol}, velas de {TIMEFRAMES[frame]}")
    marks = marks_of(trades, held, drawn.index[0], seen)
    look.show(look.candle_chart(drawn, extra, marks, {}, by_day="%d/%m/%Y" if frame == "día" else "%d/%m/%Y %H:%M"), key="velas")


def by_day(bars: pd.DataFrame) -> pd.DataFrame:
    """Junta las velas de cada día de bolsa en una sola, que se anota en la hora de apertura."""
    days = bars.assign(at=bars.index).groupby(trading_day(bars))
    return days.agg({"at": "first", "open": "first", "high": "max", "low": "min", "close": "last"}).set_index("at")


# ------------------------------------------------------------------ tablas


def _waiting(checks: pd.DataFrame, seen_at: datetime | None) -> None:
    if checks.empty:
        return
    st.subheader("Qué está esperando", help="Compra cuando se cumplen todas las condiciones de un activo a la hora de decidir.")
    st.write(closest(checks))

    def shown(c: dict) -> str:
        return f"{'✓' if c['ok'] else '✗'}  {c['valor']}"

    ordered = list(checks.sort_values("Cumple", ascending=False).itertuples())
    if len({tuple(c["que"] for c in r.checks) for r in ordered}) == 1:  # una columna por condición
        rows = [{"Activo": r.Activo, "Cumple": f"{r.Cumple} de {len(r.checks)}"} | {c["que"]: shown(c) for c in r.checks} for r in ordered]
        columns = {c["que"]: st.column_config.Column(help=f"Se cumple con {c['pide']}.") for c in ordered[0].checks}
    else:  # cada activo pide cosas distintas: una fila por condición
        rows = [{"Para comprar": r.Activo, "Hace falta": c["que"], "Ahora": shown(c)} for r in ordered for c in r.checks]
        columns = {}
    st.dataframe(pd.DataFrame(rows), hide_index=True, column_config=columns)
    st.caption(f"Según la vela que cerró el {look.local(seen_at):%d/%m a las %H:%M}.")


def _trades(trades: pd.DataFrame) -> None:
    st.subheader("Operaciones cerradas")
    if trades.empty:
        st.caption("Todavía ninguna.")
        return
    shown = pd.DataFrame({
        "Activo": trades["symbol"], "Compra": trades["opened_at"], "Venta": trades["closed_at"], "Compró a": trades["entry"],
        "Vendió a": trades["exit"], "Invertido": trades["cost"], "Resultado": trades["pnl"], "%": trades["retorno"],
        "Por qué vendió": trades["reason"].map(lambda r: data.REASONS.get(r, r)),
    })  # fmt: skip
    formats = {"Compra": "date", "Venta": "date", "Compró a": "price", "Vendió a": "price", "Invertido": "usd", "Resultado": "usd_sign", "%": "pct2"}
    st.dataframe(look.table(shown, formats, tinted=("Resultado", "%")), hide_index=True)
