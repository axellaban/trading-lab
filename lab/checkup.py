"""Revisa que todo esté listo antes de prender el bot: cuenta, reloj, monedas, bolsa y precios."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import TYPE_CHECKING, NamedTuple

from .bootstrap import COMMAND
from .broker import BrokerError
from .config import Config
from .engine import QUOTE_TTL
from .store import Store, utcnow
from .strategies import STRATEGIES
from .text import num, pct, when

if TYPE_CHECKING:
    from .runner import Link


class Finding(NamedTuple):
    level: str  # ok | aviso | error (con un error, el bot no arranca)
    text: str


def check_up(cfg: Config, link: Link, store: Store) -> Iterator[Finding]:
    """Hace los controles en orden. Si se corta la conexión, los que siguen no tendrían sentido."""
    try:
        yield from _account(cfg, link, store)
        yield from _clock(link)
        tradable = set(link.broker.tradable())
        yield from _coins(cfg, link, tradable)
        yield from _exchange(cfg, link, tradable)
        yield from _strangers(cfg, link, store)
    except BrokerError as error:
        yield Finding("error", str(error))


def _account(cfg: Config, link: Link, store: Store) -> Iterator[Finding]:
    a = link.broker.account()
    if a.status != "ACTIVE" or a.crypto_status != "ACTIVE":
        yield Finding("error", f"La cuenta paper no puede operar cripto (cuenta: {a.status}, cripto: {a.crypto_status}).")
        return
    needed = sum(cfg.capital + store.realized(s.key) for s in STRATEGIES)
    if a.equity < needed:
        fits = int(a.equity / len(STRATEGIES) / 100) * 100
        yield Finding(
            "error",
            f"La cuenta paper tiene {num(a.equity)} USD y las {len(STRATEGIES)} cuentas virtuales suman {num(needed)}. "
            f"Bajá capital_por_estrategia a {fits} en config.toml, o abrí una cuenta paper nueva en Alpaca.",
        )
    else:
        yield Finding("ok", f"Cuenta paper {a.number} activa, con {num(a.equity)} USD ficticios.")


def _clock(link: Link) -> Iterator[Finding]:
    ahead = (utcnow() - link.broker.clock()).total_seconds()
    if abs(ahead) <= 5:
        yield Finding("ok", "El reloj de la compu está en hora.")
        return
    text = f"El reloj de la compu está {'adelantado' if ahead > 0 else 'atrasado'} {abs(ahead):.0f} segundos. "
    text += "Activá la hora automática: el bot decide según la hora de cierre de cada vela."
    yield Finding("error" if abs(ahead) > 30 else "aviso", text)


def _coins(cfg: Config, link: Link, tradable: set[str]) -> Iterator[Finding]:
    quotes, now = link.coins.quotes(cfg.symbols), utcnow()
    missing = [s for s in cfg.symbols if s not in tradable]
    if missing:
        yield Finding("aviso", f"Alpaca no permite operar {', '.join(missing)}: el bot las ignora.")
    stale = [s for s in cfg.symbols if s in tradable and (s not in quotes or now - quotes[s].at > QUOTE_TTL)]
    if stale:
        yield Finding("aviso", f"Sin precio actual de {', '.join(stale)}: no compra esas monedas hasta que aparezca.")
    fresh = {s: q for s, q in quotes.items() if s in tradable and s not in stale}
    if not fresh:
        yield Finding("error", "Alpaca no está dando precios de ninguna moneda.")
        return
    wide = [s for s, q in fresh.items() if q.spread > cfg.max_spread]
    spreads = ", ".join(f"{s.split('/')[0]} {pct(q.spread, 2, sign=False)}" for s, q in fresh.items())
    yield Finding("ok", f"Precios al día de {len(fresh)} monedas. Diferencia entre compra y venta: {spreads}.")
    if wide:
        yield Finding("aviso", f"Diferencia muy alta en {', '.join(wide)}: no compra mientras siga arriba de {pct(cfg.max_spread, sign=False)}.")


def _exchange(cfg: Config, link: Link, tradable: set[str]) -> Iterator[Finding]:
    missing = [s for s in cfg.etfs if s not in tradable]
    if missing:
        yield Finding("aviso", f"Alpaca no permite operar {', '.join(missing)}: el bot los ignora.")
    now = utcnow()
    days, quotes = link.stocks.calendar(now - timedelta(days=7), now + timedelta(days=14)), link.stocks.quotes(cfg.etfs)
    today = days.current(now)
    if not today:
        yield Finding("ok", f"Bolsa cerrada: abre {when(days.next_open(now), now)}. Hasta entonces operan solo las estrategias de cripto.")
        return
    fresh = [s for s in cfg.etfs if s in quotes and now - quotes[s].at <= QUOTE_TTL]
    if fresh:
        yield Finding("ok", f"Bolsa abierta hasta las {today.closes.astimezone():%H:%M}, con precios al día de {len(fresh)} de {len(cfg.etfs)} ETF.")
    else:
        yield Finding("aviso", "La bolsa está abierta, pero Alpaca no está dando precios de ningún ETF: por ahora no compra ninguno.")


def _strangers(cfg: Config, link: Link, store: Store) -> Iterator[Finding]:
    """Órdenes, monedas o ETF que están en la cuenta pero no salieron de este libro."""
    broker, ours = link.broker, f"lab-{store.get('libro')}-"
    orders = [c for c in broker.open_orders() if not c.startswith(ours)]
    if orders:
        yield Finding(
            "aviso",
            f"La cuenta tiene {len(orders)} órdenes que no son de este bot (¿otra compu con las mismas claves?). "
            f"Pueden trabar compras. Para empezar de cero: {COMMAND} reiniciar",
        )
    in_ledger: dict[str, float] = {}
    for p in store.live():
        in_ledger[p["symbol"]] = in_ledger.get(p["symbol"], 0.0) + p["qty"]
    extra = [s for s, qty in broker.holdings().items() if qty > in_ledger.get(s, 0.0) * 1.03 + broker.rules(s).min_qty]
    if extra:
        yield Finding("aviso", f"La cuenta tiene {', '.join(extra)} que no compró este bot. No las va a tocar.")
