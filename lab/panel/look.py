"""Colores, gráficos y tablas. Un solo estilo para todo el tablero, en modo claro y oscuro."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from math import ceil

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from ..text import num, pct, price

# Paleta validada para daltonismo en los dos modos. El orden de las series es fijo.
LIGHT = {
    "surface": "#ffffff", "ink": "#191919", "muted": "#666666", "grid": "#ececec", "quiet": "#b4b4b4", "context": "#9a9a9a", "band": "rgba(37, 125, 224, 0.12)",
    "series": ("#257de0", "#f47230", "#00b894"), "good": "#0aac23", "bad": "#dc3c3d",
}  # fmt: skip
DARK = {
    "surface": "#191919", "ink": "#efefef", "muted": "#9c9c9c", "grid": "#2e2e2e", "quiet": "#6b6b6b", "context": "#828282", "band": "rgba(51, 140, 237, 0.18)",
    "series": ("#338ced", "#e76624", "#00a888"), "good": "#0aac23", "bad": "#dc3c3d",
}  # fmt: skip


def colors() -> dict:
    return DARK if st.context.theme.type == "dark" else LIGHT


def local(moment) -> datetime:
    """Pasa una hora UTC a la hora de esta compu."""
    return pd.Timestamp(moment).to_pydatetime().astimezone().replace(tzinfo=None)


def local_index(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    return index.tz_convert(datetime.now().astimezone().tzinfo).tz_localize(None)


def heading(title: str, line: str) -> None:
    """El título de una página y, en una línea, para qué sirve."""
    st.title(title, anchor=False)
    st.caption(line)


def demo_notice(mode: str) -> None:
    if mode == "demo":
        st.info("Esto es la **demo**: el bot reviviendo mercado del pasado. Nada de lo que ves acá está pasando ahora.", icon=":material/history:")


# ------------------------------------------------------------------ gráficos


def _figure(height: int) -> go.Figure:
    c = colors()
    axis = {"gridcolor": c["grid"], "linecolor": c["grid"], "zeroline": False, "tickfont": {"color": c["muted"]}, "title": None}
    fig = go.Figure()
    fig.update_layout(
        height=height, margin={"l": 0, "r": 64, "t": 28, "b": 44}, separators=",.",
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        font={"family": "Source Sans, sans-serif", "size": 13, "color": c["ink"]},
        hovermode="x unified", hoverlabel={"bgcolor": c["surface"], "bordercolor": c["grid"], "font": {"color": c["ink"]}},
        legend={"orientation": "h", "x": 0, "y": 1.0, "yanchor": "bottom", "font": {"color": c["muted"]}, "traceorder": "normal"},
        xaxis={**axis, "showgrid": False, "spikecolor": c["quiet"], "spikethickness": 1, "spikedash": "solid"}, yaxis={**axis, "side": "right"}, dragmode="pan",
    )  # fmt: skip
    return fig


def show(fig: go.Figure, key: str) -> None:
    st.plotly_chart(fig, theme=None, key=key, config={"displayModeBar": False, "scrollZoom": False, "locale": "es"})


def lines(curves: dict[str, pd.Series], height: int = 280, suffix: str = "", quiet: tuple[str, ...] = ()) -> go.Figure:
    """Una o más líneas contra el cero. Las `quiet` van en gris (la segunda, punteada): son la referencia, no el tema."""
    c, fig = colors(), _figure(height)
    loud = iter(c["series"])
    fig.add_hline(y=0, line={"color": c["quiet"], "width": 1})
    for name, series in curves.items():
        color = c["context"] if name in quiet else next(loud)
        dash = "4px,4px" if name in quiet[1:] else "solid"
        fig.add_scatter(
            x=local_index(series.index), y=series, name=name, mode="lines", line={"color": color, "width": 2, "shape": "linear", "dash": dash},
            zorder=0 if name in quiet else 1,
            hovertemplate=f"%{{y:+,.{1 if suffix else 0}f}}{suffix or ' USD'}",
        )  # fmt: skip
    fig.update_layout(showlegend=len(curves) > 1, margin_t=28 if len(curves) > 1 else 8, yaxis={"ticksuffix": suffix, "tickformat": ",.0f"})
    span = max((s.index[-1] - s.index[0] for s in curves.values() if len(s)), default=pd.Timedelta(0))
    fig.update_xaxes(hoverformat="%d/%m/%Y %H:%M", tickformat="%d/%m\n%Y" if span > pd.Timedelta(days=8) else "%H:%M\n%d/%m", nticks=8)
    return fig


def candle_chart(
    df: pd.DataFrame, extra: dict[str, pd.Series | tuple[pd.Series, pd.Series]], trades: pd.DataFrame, stops: dict[str, float],
    height: int = 460, by_day: str | None = None,
) -> go.Figure:  # fmt: skip
    """Velas en gris para que se destaque lo importante: las medias, dónde compró y dónde vendió.

    `trades` trae las marcas ya listas (ver marks_of en estrategias.py). `by_day` es para la bolsa: el formato con que
    se nombra cada vela, en un eje que saltea las noches y los fines de semana.
    """
    c, fig = colors(), _figure(height)
    names = [f"{t:{by_day}}" for t in local_index(df.index)] if by_day else []

    def x(index: pd.DatetimeIndex) -> list[str] | pd.DatetimeIndex:
        return [names[max(i - 1, 0)] for i in df.index.searchsorted(index, side="right")] if by_day else local_index(index)

    fig.add_candlestick(
        x=x(df.index), open=df["open"], high=df["high"], low=df["low"], close=df["close"], name="Precio", showlegend=False,
        increasing={"line": {"color": c["muted"], "width": 1}, "fillcolor": c["surface"]},
        decreasing={"line": {"color": c["muted"], "width": 1}, "fillcolor": c["muted"]},
        text=[f"Precio {price(x)}" for x in df["close"]], hoverinfo="text",
    )  # fmt: skip
    loud = iter(c["series"])
    for name, line in extra.items():
        if isinstance(line, tuple):  # una franja: de tanto a tanto
            low, high = (edge.dropna() for edge in line)
            edge = {"color": c["quiet"], "width": 1}
            fig.add_scatter(x=x(low.index), y=low, mode="lines", line=edge, showlegend=False, hoverinfo="skip")
            fig.add_scatter(
                x=x(high.index), y=high, name=name, mode="lines", line=edge, fill="tonexty", fillcolor=c["band"],
                text=[f"{price(a)} a {price(b)}" for a, b in zip(low, high)], hovertemplate="%{text}",
            )  # fmt: skip
        else:
            fig.add_scatter(
                x=x(line.index), y=line, name=name, mode="lines", line={"color": next(loud), "width": 2},
                text=[price(value) for value in line], hovertemplate="%{text}",
            )  # fmt: skip
    looks = {"compra": ("triangle-up", c["ink"]), "baja": ("diamond", c["ink"]), "gana": ("triangle-down", c["good"]), "pierde": ("x", c["bad"])}
    size = 13 if len(trades) < 40 else 9  # con muchas marcas, chicas: que no tapen las velas
    for (kind, name), rows in sorted(trades.groupby(["kind", "name"]), key=lambda g: list(looks).index(g[0][0])) if len(trades) else ():
        symbol, color = looks[kind]
        fig.add_scatter(
            x=x(pd.DatetimeIndex(rows["at"])), y=rows["y"], name=name, mode="markers",
            marker={"symbol": symbol, "size": size, "color": color, "line": {"color": c["surface"], "width": 2}},
            text=rows["text"], hovertemplate="%{text}",
        )  # fmt: skip
    for name, value in stops.items():
        fig.add_hline(
            y=value, line={"color": c["muted"], "width": 1.5, "dash": "6px,4px"},
            annotation={"text": f"{name} {price(value)}", "font": {"color": c["muted"]}, "xanchor": "left", "x": 0},
        )  # fmt: skip
    value = df["close"].iloc[-1]
    decimals = 0 if value >= 1000 else 1 if value >= 10 else 2 if value >= 1 else 4
    fig.update_layout(xaxis_rangeslider_visible=False, yaxis_tickformat=f",.{decimals}f")
    if by_day:
        days = local_index(df.index)
        firsts = [i for i in range(len(df)) if i == 0 or days[i].date() != days[i - 1].date()]
        ticks = firsts[:: ceil(len(firsts) / 9)]
        fig.update_xaxes(
            type="category", categoryorder="array", categoryarray=names, tickmode="array",
            tickvals=[names[i] for i in ticks], ticktext=[f"{days[i]:%d/%m}" for i in ticks],
        )  # fmt: skip
        fig.update_layout(margin_l=20)  # lugar para la primera fecha
    else:
        fig.update_xaxes(hoverformat="%d/%m/%Y %H:%M", tickformat="%d/%m\n%H:%M", nticks=8)
    return fig


# ------------------------------------------------------------------ tablas

FORMATS: dict[str, Callable] = {
    "usd": lambda x: num(x),
    "usd_sign": lambda x: num(x, 2 if 0.005 <= abs(x) < 10 else 0, sign=True),
    "price": price,
    "pct": lambda x: pct(x),
    "pct2": lambda x: pct(x, 2),
    "share": lambda x: pct(x, 0, sign=False),
    "factor": lambda x: num(x, 2),
    "date": lambda x: "" if pd.isna(x) else f"{local(x):%d/%m/%y %H:%M}",
    "count": lambda x: num(x),
}


def tint(value) -> str:
    """El color de una ganancia o de una pérdida, para una celda."""
    if not isinstance(value, (int, float)) or value != value or abs(value) < 5e-5:
        return ""
    good, bad = ("#4cc96a", "#f08a8a") if st.context.theme.type == "dark" else ("#006c10", "#b3261e")
    return f"color: {good if value > 0 else bad}"


def faded() -> str:
    """Para una celda que está de contexto."""
    return f"color: {colors()['muted']}"


def table(df: pd.DataFrame, formats: dict[str, str], tinted: tuple[str, ...] = (), bold_last: bool = False):
    """Da formato argentino a los números (sin perder el orden al hacer clic) y tiñe ganancias y pérdidas."""
    style = df.style.format({name: FORMATS[f] for name, f in formats.items() if name in df}, na_rep="-")
    if tinted:
        style = style.map(tint, subset=[t for t in tinted if t in df])
    if bold_last:
        style = style.set_properties(subset=pd.IndexSlice[df.index[-1:], :], **{"font-weight": "600"})
    return style
