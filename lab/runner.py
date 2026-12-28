"""Arranca el bot: en Alpaca Paper, simulado o repitiendo historia (demo)."""

from __future__ import annotations

import logging
import signal
import socket
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import pandas as pd

from .bootstrap import COMMAND
from .broker import SimBroker
from .config import DATA, Config, is_etf, load_keys
from .engine import PROBE, Engine
from .exchange import LiveExchange, ReplayExchange
from .history import available, load_history
from .market import WARMUP, LiveMarket, Market, ReplayMarket, play_together
from .store import Store, iso, parse, utcnow
from .strategies import STRATEGIES
from .text import length

if TYPE_CHECKING:
    from .broker_alpaca import AlpacaBroker, AlpacaData, AlpacaStocks

COIN_STRATEGIES = tuple(s for s in STRATEGIES if s.market == "cripto")
ETF_STRATEGIES = tuple(s for s in STRATEGIES if s.market == "bolsa")
DATABASES = {"paper": DATA / "paper.db", "simulado": DATA / "simulado.db", "demo": DATA / "demo.db"}
LOCK_PORT = 47291
DEMO_DAYS = 120

Say = Callable[[str], None]


class CannotStart(RuntimeError):
    """El bot no puede arrancar, con una explicación para la persona."""


class AlreadyRunning(CannotStart):
    pass


def single_instance() -> socket.socket:
    """Dos bots a la vez comprarían doble. El sistema operativo libera este candado solo, aunque el bot se caiga."""
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", LOCK_PORT))
    except OSError as error:
        lock.close()
        raise AlreadyRunning("Ya hay un bot corriendo en esta compu.") from error
    return lock


def setup_logging() -> None:
    DATA.mkdir(exist_ok=True)
    handler = RotatingFileHandler(DATA / "bot.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[handler])


class Link(NamedTuple):
    """La conexión con Alpaca: para operar, y para ver los precios de cripto y los de la bolsa."""

    broker: AlpacaBroker
    coins: AlpacaData
    stocks: AlpacaStocks


def connect(cfg: Config, store: Store) -> Link:
    """Abre la conexión con Alpaca Paper. Cada libro queda atado a una sola cuenta."""
    from .broker_alpaca import AlpacaBroker, AlpacaData, AlpacaStocks

    key, secret = load_keys()
    broker = AlpacaBroker(key, secret, cfg.symbols + cfg.etfs)
    account = broker.account().number
    if store.get("cuenta", account) != account:
        raise CannotStart(f"El libro datos/paper.db es de otra cuenta de Alpaca. Para empezar uno nuevo: {COMMAND} reiniciar")
    store.set("cuenta", account)
    return Link(broker, AlpacaData(key, secret), AlpacaStocks(key, secret))


def review(cfg: Config, link: Link, store: Store, say: Say = print) -> bool:
    """Muestra los controles previos. Devuelve False si alguno impide arrancar."""
    from .checkup import check_up

    ready = True
    for finding in check_up(cfg, link, store):
        say(f"  [{ {'ok': 'OK', 'aviso': 'AVISO', 'error': 'ERROR'}[finding.level] }] {finding.text}")
        ready &= finding.level != "error"
    return ready


def _only_tradable(cfg: Config, broker, store: Store) -> Config:
    """Deja afuera las monedas y los ETF que Alpaca no opera, salvo que haya algo comprado."""
    keep = set(broker.tradable()) | {p["symbol"] for p in store.live()}
    return replace(cfg, symbols=tuple(s for s in cfg.symbols if s in keep), etfs=tuple(s for s in cfg.etfs if s in keep))


def run_live(cfg: Config, mode: str, say: Say = print) -> None:
    """Corre hasta Ctrl+C. Si se corta la luz o internet, al volver retoma donde estaba."""
    lock = single_instance()
    setup_logging()
    store = Store(DATABASES[mode])
    try:
        if mode == "paper":
            link = connect(cfg, store)
            if not review(cfg, link, store, say):
                raise CannotStart("Hay que resolver los puntos marcados con ERROR antes de prender el bot.")
            cfg = _only_tradable(cfg, link.broker, store)
            broker, coins, strategies = link.broker, link.coins, STRATEGIES
            exchange = LiveExchange(link.stocks, store, cfg, ETF_STRATEGIES)
        else:
            from .broker_alpaca import AlpacaData

            coins, strategies, exchange = AlpacaData(), COIN_STRATEGIES, None
            broker = SimBroker(lambda: coins.quotes(cfg.symbols))
            broker.restore(store.rows("SELECT * FROM orders WHERE filled_qty > 0 ORDER BY rowid"))
            say(f"Sin claves de Alpaca no hay precios de la bolsa: corren solo las {len(strategies)} estrategias de cripto.")
        engine = Engine(cfg, store, broker, LiveMarket(coins, store, cfg, COIN_STRATEGIES), exchange, strategies=strategies)
        store.set("broker", broker.name)
        store.set("inicio", iso(utcnow()))
        store.set("prendido", "1")
        store.log(utcnow(), "info", "Bot encendido.")
        say(f"\nBot encendido en modo {broker.name}. Dejá esta ventana abierta; Ctrl+C lo apaga.")
        say(f"El tablero se abre en otra terminal: {COMMAND} tablero\n")
        _loop(engine, cfg, say)
        store.log(utcnow(), "info", "Bot apagado.")
        guarded = broker.guards and store.live()
        say("Bot apagado." + (" Las posiciones abiertas quedan con su stop de respaldo en Alpaca." if guarded else ""))
    finally:
        store.set("prendido", "0")
        store.close()
        lock.close()


def _loop(engine: Engine, cfg: Config, say: Say, until: Callable[[], bool] = lambda: False) -> None:
    """Un ciclo tras otro hasta Ctrl+C (o hasta que se cumpla `until`), mostrando lo que va pasando."""
    store, stopping = engine.store, []
    for name in ("SIGINT", "SIGTERM"):
        signal.signal(getattr(signal, name), lambda *_: stopping.append(True))
    seen = store.one("SELECT IFNULL(MAX(id), 0) AS n FROM events")["n"]
    while not stopping and not until():
        _notice_gap(store)
        busy = engine.tick()
        for e in store.rows("SELECT * FROM events WHERE id > ? ORDER BY id", seen):
            say(f"{parse(e['at']).astimezone():%H:%M:%S}  {e['text']}")
            seen = e["id"]
        wake = time.monotonic() + (2 if busy else cfg.tick_seconds)
        while not stopping and time.monotonic() < wake:
            time.sleep(0.2)  # siestas cortas: así Ctrl+C responde enseguida también en Windows


def _notice_gap(store: Store) -> None:
    """Si pasó un rato sin mirar el mercado (apagado, compu dormida), que quede anotado."""
    last = store.get("latido")
    away = utcnow() - parse(last) if last else timedelta(0)
    if away > timedelta(minutes=5):
        store.log(utcnow(), "aviso", f"El bot estuvo {length(away)} sin mirar el mercado. En ese rato no compró ni movió los stops.")
        store.set("latido", iso(utcnow()))


class _PricesOnly(Market):
    """Precios sin velas ni señales: alcanza para la orden de prueba."""

    def __init__(self, source, symbols: tuple[str, ...]):
        super().__init__(())
        self.source, self.symbols = source, symbols

    def quotes(self):
        return self.source.quotes(self.symbols)

    def refresh(self, closed_at: datetime) -> None:
        self.closed_at = closed_at


def run_probe(cfg: Config, say: Say = print) -> bool:
    """Compra 25 USD de BTC, espera un minuto y los vende. Devuelve True si el camino completo funcionó."""
    store = Store(DATABASES["paper"])
    lock = None
    try:
        first = store.one("SELECT IFNULL(MAX(id), 0) AS n FROM positions")["n"]
        limit = time.monotonic() + 300

        def position():
            return store.one("SELECT * FROM positions WHERE strategy = ? AND id > ?", PROBE.key, first)

        def finished() -> bool:
            p = position()
            return time.monotonic() > limit or bool(p and p["status"] in ("cerrada", "cancelada"))

        try:
            lock = single_instance()
        except AlreadyRunning:
            say("Ya hay un bot prendido: le pido a él que haga la prueba (un minuto y medio).")
            store.insert("commands", at=iso(utcnow()), name="probar")
            while not finished():
                time.sleep(1)
        else:
            setup_logging()
            link = connect(cfg, store)
            if not review(cfg, link, store, say):
                return False
            say("\nOrden de prueba: compro 25 USD de BTC, espero un minuto y los vendo.")
            store.insert("commands", at=iso(utcnow()), name="probar")
            cfg = _only_tradable(cfg, link.broker, store)
            engine = Engine(cfg, store, link.broker, _PricesOnly(link.coins, cfg.symbols), strategies=())
            _loop(engine, cfg, say, finished)
        p = position()
        worked = bool(p and p["status"] == "cerrada")
        say("\nFuncionó: el bot puede comprar y vender en Alpaca." if worked else "\nLa prueba no se completó. Mirá datos/bot.log.")
        return worked
    finally:
        store.close()
        if lock:
            lock.close()


def reset_paper(cfg: Config, say: Say = print) -> None:
    """Empieza de cero: vende todo en la cuenta paper y guarda el libro viejo con otro nombre."""
    from .broker_alpaca import AlpacaBroker

    lock = single_instance()
    try:
        broker = AlpacaBroker(*load_keys(), cfg.symbols + cfg.etfs)
        broker.wipe()
        limit = time.monotonic() + 60
        while time.monotonic() < limit:
            left = broker.holdings()
            only_etfs = bool(left) and all(map(is_etf, left))
            if not (left or broker.open_orders()) or (only_etfs and not broker.exchange_open()):
                break
            time.sleep(1)
        path = DATABASES["paper"]
        if path.exists():
            store = Store(path)
            store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            store.close()
            archived = path.with_name(f"paper-{datetime.now():%Y%m%d-%H%M%S}.db")
            path.rename(archived)
            say(f"El libro anterior quedó guardado en datos/{archived.name}.")
        if left:
            why = "la bolsa está cerrada, y Alpaca los vende apenas abra" if only_etfs else "todavía no terminaron: miralos en la web de Alpaca"
            say(f"Falta vender {', '.join(sorted(left))}: {why}. El bot arranca con un libro nuevo.")
        else:
            say("Listo: la cuenta paper no tiene posiciones ni órdenes, y el bot arranca con un libro nuevo.")
    finally:
        lock.close()


def run_replay(cfg: Config, path: Path | str, days: int = DEMO_DAYS, end: datetime | None = None, progress=None) -> Store:
    """Hace vivir al bot los últimos `days` días de historia en unos segundos."""
    history = load_history(available(cfg))
    end = end or (history["BTC/USD"].index[-1] + pd.Timedelta(minutes=15)).to_pydatetime()
    start = (end - timedelta(days=days)).replace(hour=0, minute=0)
    first, last = pd.Timestamp(start - WARMUP), pd.Timestamp(end) - pd.Timedelta(seconds=1)
    history = {s: df[first:last] for s, df in history.items()}
    coins = ReplayMarket({s: history[s] for s in cfg.symbols}, COIN_STRATEGIES, start, end, cfg.half_spread)
    shares = {s: history[s] for s in cfg.etfs if s in history and len(history[s])}
    exchange = ReplayExchange(shares, ETF_STRATEGIES, start, end, cfg.half_spread) if shares else None
    markets = [market for market in (coins, exchange) if market]
    store = Store(":memory:")  # en memoria va más rápido, y el tablero nunca muestra una demo a medias
    now = start
    broker = SimBroker(lambda: {symbol: quote for market in markets for symbol, quote in market.quotes().items()})
    engine = Engine(cfg, store, broker, coins, exchange, clock=lambda: now, strategies=STRATEGIES if shares else COIN_STRATEGIES, strict=True)
    store.set("broker", "Demo")
    store.set("inicio", iso(start))
    store.log(start, "info", f"Demo: el bot revive los últimos {days} días de mercado real.")

    def stops() -> dict[str, list[float]]:
        out: dict[str, list[float]] = {}
        for p in store.live():
            if p["stop"]:
                out.setdefault(p["symbol"], []).append(p["stop"])
        return out

    shown = -1
    for now in play_together(markets, stops):
        for _ in range(5):  # si vendió algo, sigue en el mismo instante hasta terminar
            if not engine.tick():
                break
        percent = int(100 * ((now - start) / (end - start)))
        if progress and percent > shown:  # de a 1%: dibujar la barra en cada vela tarda más que simular
            shown = percent
            progress(percent / 100)
    with store.tx():
        engine.save_quotes()  # el bot los anota cada 2 segundos, que acá son varios días
        for market in markets:
            for strategy in market.strategies:
                market.save_watch(store, strategy)
        for symbol, df in coins.window.items():
            store.save_candles(symbol, df)
        for symbol, df in shares.items():
            store.save_bars(symbol, df)  # con las de antes: el tablero las necesita para calcular sus líneas
    store.set("latido", iso(now))
    saved = Store(path)
    store.db.backup(saved.db)  # reemplaza de una sola vez lo que hubiera, aunque el tablero lo esté leyendo
    store.close()
    return saved
