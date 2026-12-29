"""Lo que el tablero lee del libro. Abre la base en modo solo lectura: no puede romper lo que anota el bot."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

import pandas as pd
import streamlit as st

from ..config import RESULTS, Config, is_etf
from ..engine import PROBE
from ..indicators import resample
from ..risk import net_result
from ..runner import DATABASES
from ..store import Store, iso, parse, utcnow
from ..strategies import BY_KEY, STRATEGIES, Strategy, retired
from ..text import when

MODES = {"paper": "Alpaca Paper", "simulado": "Simulado", "demo": "Demo (historia)"}
WAITS_BTC = "Espera que suba BTC"
ALIVE = timedelta(seconds=90)  # sin latido por más tiempo que esto, el bot se cayó


def modes() -> list[str]:
    """Libros con algo para mostrar, primero el de Alpaca. Los que creó `revisar` están vacíos hasta que se prende el bot."""
    return [mode for mode, path in DATABASES.items() if path.exists() and _used(mode)]


def _used(mode: str) -> bool:
    try:
        with ledger(mode) as db:
            return bool(db.execute("SELECT EXISTS(SELECT 1 FROM events)").fetchone()[0])
    except sqlite3.Error:  # recién creado, todavía sin tablas
        return False


@contextmanager
def ledger(mode: str) -> Iterator[sqlite3.Connection]:
    db = sqlite3.connect(f"{DATABASES[mode].resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        yield db
    finally:
        db.close()


def ask_bot(mode: str, name: str, arg: str | None = None) -> None:
    """Deja un pedido en el libro. El bot lo cumple en su próximo ciclo."""
    store = Store(DATABASES[mode])
    store.insert("commands", at=iso(utcnow()), name=name, arg=arg)
    store.close()


@dataclass(frozen=True)
class Status:
    alive: bool
    paused: bool
    now: datetime  # en la demo, el último momento simulado
    started: datetime | None
    snapshot: str  # cambia cada vez que el bot guarda el valor de las cuentas
    pending: tuple[str, ...]  # pedidos del tablero que el bot todavía no cumplió
    beat: datetime | None  # la última vez que el bot miró el mercado
    exchange: str  # "abierta", "cerrada" o vacío si el bot no mira la bolsa
    exchange_until: datetime | None  # cuándo cierra (o abre)

    @property
    def exchange_text(self) -> str:
        if not self.exchange:
            return ""
        until = f": {'cierra' if self.exchange == 'abierta' else 'abre'} {when(self.exchange_until, self.now)}" if self.exchange_until else ""
        return f"Bolsa {self.exchange}{until}."


def status(db: sqlite3.Connection, mode: str) -> Status:
    kv = {r["key"]: r["value"] for r in db.execute("SELECT * FROM kv")}
    beat = parse(kv["latido"]) if "latido" in kv else None
    demo = mode == "demo"
    exchange, _, until = kv.get("bolsa", "").partition(" ")
    return Status(
        alive=kv.get("prendido") == "1" and beat is not None and utcnow() - beat < ALIVE,
        paused=kv.get("pausado") == "1",
        now=beat if demo and beat else utcnow(),
        started=parse(kv["inicio"]) if "inicio" in kv else None,
        snapshot=kv.get("foto", ""),
        pending=tuple(r["name"] for r in db.execute("SELECT name FROM commands WHERE done_at IS NULL ORDER BY id")),
        beat=beat,
        exchange=exchange,
        exchange_until=parse(until) if until else None,
    )


# ------------------------------------------------------------------ posiciones y operaciones


def name_of(key: str) -> str:
    return PROBE.name if key == PROBE.key else (BY_KEY.get(key) or retired(key)).name


def open_positions(db: sqlite3.Connection, cfg: Config) -> pd.DataFrame:
    """Lo comprado ahora mismo, con el resultado que dejaría vender ya (con comisiones)."""
    quotes = {r["symbol"]: r["bid"] for r in db.execute("SELECT symbol, bid FROM quotes")}
    rows = []
    for p in db.execute("SELECT * FROM positions WHERE status IN ('abierta', 'vendiendo') ORDER BY opened_at DESC"):
        now = quotes.get(p["symbol"], p["entry"])
        result = net_result(p["qty"], now, p["cost"], cfg.fee_for(p["symbol"]))
        rows.append({
            "id": p["id"], "clave": p["strategy"], "vendiendo": p["status"] == "vendiendo",
            "Estrategia": name_of(p["strategy"]), "Activo": p["symbol"],
            "Invertido": p["cost"], "Compra": p["entry"], "Ahora": now, "Resultado": result, "%": result / p["cost"],
            "Stop": p["stop"], "Hasta el stop": p["stop"] / now - 1, "Desde": parse(p["opened_at"]),
            "Vence": parse(p["deadline"]) if p["deadline"] else None,
        })  # fmt: skip
    return pd.DataFrame(rows)


REASONS = {
    "señal": "Regla de venta", "stop": "Tocó el stop", "tiempo": "Por tiempo", "manual": "Cierre manual",
    "paracaidas": "Stop de respaldo", "afuera": "Vendida por fuera",
}  # fmt: skip


def closed_trades(db: sqlite3.Connection, strategy: str | None = None) -> pd.DataFrame:
    sql = "SELECT * FROM positions WHERE status = 'cerrada' AND strategy != 'prueba' AND strategy = IFNULL(?, strategy) ORDER BY closed_at DESC"
    rows = [dict(p) for p in db.execute(sql, (strategy,))]
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df["opened_at"], df["closed_at"] = pd.to_datetime(df["opened_at"]), pd.to_datetime(df["closed_at"])
    df["retorno"] = df["pnl"] / df["cost"]
    return df


# ------------------------------------------------------------------ cuentas


@st.cache_data(ttl=3600, max_entries=20, show_spinner=False)
def curves(mode: str, snapshot: str, capital: float) -> pd.DataFrame:
    """Resultado acumulado de cada cuenta en el tiempo. Se vuelve a leer solo cuando hay una foto nueva."""
    with ledger(mode) as db:
        df = pd.read_sql_query("SELECT at, strategy, value FROM equity", db)
    if df.empty:
        return pd.DataFrame()
    df["at"] = pd.to_datetime(df["at"])
    table = df.pivot(index="at", columns="strategy", values="value") - capital
    return table.fillna(0.0)  # una estrategia agregada después arranca en cero


def thin(df: pd.DataFrame, points: int) -> pd.DataFrame:
    """Deja una cantidad razonable de puntos para dibujar, siempre con el último."""
    step = max(1, len(df) // points)
    return df.iloc[::-1].iloc[::step].iloc[::-1]


def accounts(db: sqlite3.Connection, mode: str, state: Status, cfg: Config) -> pd.DataFrame:
    """Una fila por estrategia, con todo lo que hay que saber de su cuenta.

    Las que se sacaron de la lista siguen apareciendo: borrar a la que pierde no mejora el resultado.
    """
    held, trades, history = open_positions(db, cfg), closed_trades(db), curves(mode, state.snapshot, cfg.capital)
    waiting = climate_blocks(db)
    yesterday = history[: pd.Timestamp(state.now - timedelta(hours=24))].tail(1) if len(history) else history
    past = {r["strategy"] for r in db.execute("SELECT DISTINCT strategy FROM positions WHERE status != 'cancelada'")}
    gone = [BY_KEY.get(key) or retired(key) for key in sorted(past - {s.key for s in STRATEGIES} - {PROBE.key})]

    def idle(s: Strategy) -> str:
        """Qué hace una estrategia que no tiene nada comprado."""
        if s in gone:
            return "Fuera de la lista"
        if s.market == "bolsa" and mode == "simulado":
            return "Solo con Alpaca"
        if s.market == "bolsa" and mode == "demo" and not state.exchange:
            return "Sin precios"
        if mode != "demo" and not state.alive:
            return "Bot apagado"
        if state.paused:
            return "En pausa"
        if s.market == "bolsa" and state.exchange == "cerrada":
            return "Bolsa cerrada"
        return WAITS_BTC if s.key in waiting else "Buscando entrada"

    rows = []
    for s in (*STRATEGIES, *gone):
        mine = trades[trades["strategy"] == s.key] if len(trades) else trades
        live = held[held["clave"] == s.key] if len(held) else held
        result = (mine["pnl"].sum() if len(mine) else 0.0) + (live["Resultado"].sum() if len(live) else 0.0)
        before = float(yesterday[s.key].iloc[0]) if len(yesterday) and s.key in yesterday else 0.0
        doing = f"{len(live)} compra{'s' if len(live) > 1 else ''} abierta{'s' if len(live) > 1 else ''}" if len(live) else idle(s)
        rows.append({
            "clave": s.key, "Estrategia": s.name, "Mercado": s.market.capitalize(), "Ahora": doing,
            "Resultado": result, "%": result / cfg.capital,
            "Evolución": thin(history[[s.key]], 60)[s.key].round(0).tolist() if s.key in history else [],
            "Oper.": len(mine),
            "Aciertos": (mine["pnl"] > 0).mean() if len(mine) else float("nan"),
            "Neto/oper.": mine["retorno"].mean() if len(mine) else float("nan"),
            "24 h": result - before,
        })  # fmt: skip
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ mercado


def watch(db: sqlite3.Connection, strategy: str) -> tuple[pd.DataFrame, datetime | None]:
    """Las condiciones de una estrategia en cada moneda o ETF, como estaban en la última vela que miró."""
    rows, at = [], None
    for w in db.execute("SELECT * FROM watch WHERE strategy = ?", (strategy,)):
        checks, at = json.loads(w["checks"]), parse(w["at"])
        rows.append({"Activo": w["symbol"], "Cumple": sum(c["ok"] for c in checks), "checks": checks})
    return pd.DataFrame(rows), at


def climate_blocks(db: sqlite3.Connection) -> set[str]:
    """Estrategias que hoy no compran porque BTC no está en suba."""
    blocked = set()
    for w in db.execute("SELECT strategy, checks FROM watch WHERE symbol = 'BTC/USD'"):
        if any(c["que"] in ("BTC sobre su media de 50 días", "Esa media está subiendo") and not c["ok"] for c in json.loads(w["checks"])):
            blocked.add(w["strategy"])
    return blocked


def climate(db: sqlite3.Connection) -> str | None:
    """Distancia de BTC a su media de 50 días, según la última vela mirada."""
    for w in db.execute("SELECT checks FROM watch WHERE symbol = 'BTC/USD'"):
        for c in json.loads(w["checks"]):
            if c["que"] == "BTC sobre su media de 50 días":
                return c["valor"]
    return None


def candles(db: sqlite3.Connection, symbol: str, timeframe: str, since: datetime) -> pd.DataFrame:
    df = pd.read_sql_query(
        "SELECT at, open, high, low, close FROM candles WHERE symbol = ? AND at >= ? ORDER BY at", db, params=(symbol, iso(since))
    )
    if df.empty:
        return df
    df["at"] = pd.to_datetime(df["at"])
    return resample(df.set_index("at"), timeframe)


def bars(db: sqlite3.Connection, symbol: str) -> pd.DataFrame:
    """Las velas de un ETF que tiene guardadas el bot (ver sessions.py)."""
    df = pd.read_sql_query("SELECT * FROM bars WHERE symbol = ? ORDER BY at", db, params=(symbol,))
    df["at"] = pd.to_datetime(df["at"], utc=True)
    return df.drop(columns="symbol").set_index("at")


def events(db: sqlite3.Connection, levels: list[str], strategy: str | None, limit: int = 500, cuts: bool = True) -> pd.DataFrame:
    """Lo que anotó el bot, de lo más nuevo a lo más viejo. Con `cuts=False`, sin los cortes de conexión (ver `connection`)."""
    marks = ", ".join("?" * len(levels))
    skip = "" if cuts else f"AND NOT {CUT}"
    sql = f"SELECT * FROM events WHERE level IN ({marks}) AND (? IS NULL OR strategy = ?) {skip} ORDER BY id DESC LIMIT ?"
    rows = [dict(e) for e in db.execute(sql, (*levels, strategy, strategy, limit))]
    for row in rows:  # "real" por estar en Alpaca, pero se lee como si fuera plata de verdad
        row["text"] = row["text"].replace("No pude revisar la cuenta real:", "No pude revisar la cuenta de Alpaca Paper:")
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ conexión con Alpaca

# Cortes que se arreglan reintentando. Los que afectan una orden, un stop o una compra puntual no entran: esos se muestran siempre.
CUT = """(text LIKE 'No pude revisar %: sin conexión con Alpaca (%' AND (
    text LIKE 'No pude revisar los precios de %' OR text LIKE 'No pude revisar las velas de %' OR text LIKE 'No pude revisar la cuenta real:%'))"""
QUIET = timedelta(minutes=16)  # un problema que sigue se vuelve a anotar antes: cada 10 minutos, y la cuenta se mira cada 5


@dataclass(frozen=True)
class Connection:
    last: datetime  # el último corte anotado
    state: str  # "bien", "reintentando" o "mal" (hace rato que no anda)


def connection(db: sqlite3.Connection, state: Status) -> Connection | None:
    """Cómo quedó la conexión después de los cortes de las últimas 24 horas. None si no hubo."""
    cuts: dict[str, list[datetime]] = {}
    for e in db.execute(f"SELECT at, text FROM events WHERE {CUT} AND at >= ? ORDER BY id", (iso(state.now - timedelta(hours=24)),)):
        cuts.setdefault(e["text"].partition(": ")[0], []).append(parse(e["at"]))
    if not cuts:
        return None
    seen = {True: [], False: []}  # cuándo es el último precio de los ETF (True) y de las monedas (False)
    for q in db.execute("SELECT symbol, at FROM quotes"):
        seen[is_etf(q["symbol"])].append(parse(q["at"]))

    def how(what: str, times: list[datetime]) -> str:
        etf = what.endswith("la bolsa")
        silence = state.now - times[-1]
        if "los precios de" in what and (not etf or state.exchange == "abierta"):  # se comprueba: ¿llegó un precio después del corte?
            if any(at > times[-1] for at in seen[etf]):
                return "bien"
            return "mal" if silence > timedelta(minutes=1) else "reintentando"
        if silence > QUIET:
            return "bien"
        return "mal" if len(times) > 1 and times[-1] - times[-2] <= QUIET else "reintentando"

    states = {how(what, times) for what, times in cuts.items()}
    return Connection(max(t[-1] for t in cuts.values()), next(s for s in ("mal", "reintentando", "bien") if s in states))


# ------------------------------------------------------------------ backtests guardados


@st.cache_data(show_spinner=False)
def exams(changed_at: float) -> tuple[dict, pd.DataFrame, pd.DataFrame]:
    """Resultados de los backtests (carpeta resultados/)."""
    summary = json.loads((RESULTS / "resumen.json").read_text(encoding="utf-8"))
    trades = pd.read_csv(RESULTS / "operaciones.csv", parse_dates=["apertura", "cierre"])
    values = pd.read_csv(RESULTS / "curvas.csv", parse_dates=["fecha"])
    return summary, trades, values


def exams_changed_at() -> float | None:
    path = RESULTS / "resumen.json"
    return path.stat().st_mtime if path.exists() else None
