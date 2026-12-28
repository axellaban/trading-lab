"""El libro contable: una base SQLite, única verdad sobre qué compró y vendió cada estrategia.

El bot escribe acá y el tablero lee de acá. Nunca se hablan directamente.
"""

from __future__ import annotations

import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY,
    strategy TEXT NOT NULL,
    symbol TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('comprando', 'abierta', 'vendiendo', 'cerrada', 'cancelada')),
    signal_at TEXT NOT NULL,       -- cierre de la vela que dio la señal
    created_at TEXT NOT NULL,
    distance REAL NOT NULL,        -- distancia del stop inicial, en dólares de precio
    deadline TEXT,                 -- hora límite para vender (vacío = sin límite)
    qty REAL NOT NULL DEFAULT 0,   -- cantidad comprada
    entry REAL,
    cost REAL NOT NULL DEFAULT 0,  -- dólares invertidos
    stop REAL,
    highest REAL,
    trailed_at TEXT,               -- última vela usada para subir el stop
    opened_at TEXT,
    closed_at TEXT,
    exit REAL,
    pnl REAL,
    reason TEXT
);
-- La base misma impide dos posiciones vivas de una estrategia en la misma moneda...
CREATE UNIQUE INDEX IF NOT EXISTS una_viva ON positions (strategy, symbol)
    WHERE status IN ('comprando', 'abierta', 'vendiendo');
-- ...y operar dos veces la misma señal, aunque el bot se reinicie en el peor momento.
CREATE UNIQUE INDEX IF NOT EXISTS una_por_senal ON positions (strategy, symbol, signal_at);

CREATE TABLE IF NOT EXISTS orders (
    client_id TEXT PRIMARY KEY,    -- identificador nuestro: Alpaca rechaza repetidos
    position_id INTEGER NOT NULL REFERENCES positions (id),
    kind TEXT NOT NULL CHECK (kind IN ('compra', 'venta', 'paracaidas')),
    symbol TEXT NOT NULL,
    qty REAL NOT NULL,
    stop REAL,
    status TEXT NOT NULL CHECK (status IN ('nueva', 'enviada', 'ejecutada', 'cancelada', 'rechazada')),
    filled_qty REAL NOT NULL DEFAULT 0,
    filled_price REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    note TEXT
);
CREATE INDEX IF NOT EXISTS ordenes_por_posicion ON orders (position_id);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, level TEXT NOT NULL,
    strategy TEXT, symbol TEXT, text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS equity (
    at TEXT NOT NULL, strategy TEXT NOT NULL, value REAL NOT NULL, PRIMARY KEY (at, strategy)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS candles (
    symbol TEXT NOT NULL, at TEXT NOT NULL, open REAL, high REAL, low REAL, close REAL, PRIMARY KEY (symbol, at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS bars (    -- velas de los ETF: las del día de bolsa (ver sessions.py)
    symbol TEXT NOT NULL, at TEXT NOT NULL, open REAL, high REAL, low REAL, close REAL, volume REAL, vwap REAL, minutes INTEGER,
    PRIMARY KEY (symbol, at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS quotes (symbol TEXT PRIMARY KEY, at TEXT NOT NULL, bid REAL, ask REAL);
CREATE TABLE IF NOT EXISTS watch (strategy TEXT, symbol TEXT, at TEXT, checks TEXT, PRIMARY KEY (strategy, symbol));
CREATE TABLE IF NOT EXISTS commands (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, name TEXT NOT NULL, arg TEXT, done_at TEXT
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""

LIVE = "('comprando', 'abierta', 'vendiendo')"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(text: str) -> datetime:
    return datetime.fromisoformat(text)


class Store:
    def __init__(self, path: Path | str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: cada escritura se guarda sola, salvo dentro de tx()
        self.db = sqlite3.connect(path, timeout=15, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.execute("INSERT OR IGNORE INTO kv VALUES ('libro', ?)", (secrets.token_hex(3),))

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def tx(self) -> Iterator[None]:
        """Todo o nada: si algo falla en el medio, no queda guardado a medias."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    # --- acceso genérico
    def rows(self, sql: str, *args) -> list[sqlite3.Row]:
        return self.db.execute(sql, args).fetchall()

    def one(self, sql: str, *args) -> sqlite3.Row | None:
        return self.db.execute(sql, args).fetchone()

    def insert(self, table: str, **fields) -> int:
        marks = ", ".join("?" * len(fields))
        cur = self.db.execute(f"INSERT INTO {table} ({', '.join(fields)}) VALUES ({marks})", tuple(fields.values()))
        return cur.lastrowid

    def update(self, table: str, key: int | str, **fields) -> None:
        column = "client_id" if table == "orders" else "id"
        sets = ", ".join(f"{name} = ?" for name in fields)
        self.db.execute(f"UPDATE {table} SET {sets} WHERE {column} = ?", (*fields.values(), key))

    # --- ajustes sueltos
    def get(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM kv WHERE key = ?", key)
        return row["value"] if row else default

    def set(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO kv VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value))

    # --- consultas del bot
    def live(self) -> list[sqlite3.Row]:
        return self.rows(f"SELECT * FROM positions WHERE status IN {LIVE} ORDER BY id")

    def orders(self, position_id: int, kind: str) -> list[sqlite3.Row]:
        return self.rows("SELECT * FROM orders WHERE position_id = ? AND kind = ? ORDER BY rowid", position_id, kind)

    def realized(self, strategy: str, since: str = "") -> float:
        """Ganancia o pérdida ya cerrada de una estrategia (desde una fecha, si se indica)."""
        sql = "SELECT TOTAL(pnl) AS t FROM positions WHERE strategy = ? AND status = 'cerrada' AND closed_at >= ?"
        return self.one(sql, strategy, since)["t"]

    # --- velas
    def save_candles(self, symbol: str, df: pd.DataFrame) -> None:
        rows = [(symbol, iso(t), *map(float, v)) for t, *v in df[["open", "high", "low", "close"]].itertuples()]
        self.db.executemany("INSERT OR REPLACE INTO candles VALUES (?, ?, ?, ?, ?, ?)", rows)

    def save_bars(self, symbol: str, df: pd.DataFrame) -> None:
        rows = [(symbol, iso(t), *map(float, v[:-1]), int(v[-1])) for t, *v in df[["open", "high", "low", "close", "volume", "vwap", "minutes"]].itertuples()]
        self.db.executemany("INSERT OR REPLACE INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)

    # --- bitácora
    def log(self, at: datetime, level: str, text: str, strategy: str | None = None, symbol: str | None = None) -> None:
        self.insert("events", at=iso(at), level=level, strategy=strategy, symbol=symbol, text=text)
