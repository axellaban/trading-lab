"""El bot: mira precios, decide y manda órdenes. Un ciclo cada pocos segundos.

Tres reglas evitan los desastres clásicos:
1. Primero se anota en el libro, después se manda la orden. Si el bot se corta en el medio, al volver
   le pregunta al broker por esa orden (tiene un identificador único) y sigue donde estaba.
2. Un error de conexión significa "no sé", nunca "la posición está cerrada".
3. La base no permite dos posiciones vivas de la misma estrategia en la misma moneda (o el mismo ETF).
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from datetime import datetime, timedelta

from .broker import Broker, BrokerError, OrderRejected, Quote, round_down
from .config import Config, is_etf
from .market import Market, NoMarket, NotReady, Signal
from .risk import ExitPlan, daily_loss_reached, fixed_share, net_result, position_size
from .store import Store, iso, parse, utcnow
from .strategies import BY_KEY, STRATEGIES, Strategy, retired
from .text import num, pct, price

logger = logging.getLogger("lab")

SIGNAL_TTL = timedelta(minutes=5)  # una señal más vieja que esto ya no se compra
# Una orden a mercado que no termina en este tiempo se cancela. Va holgado a propósito: el simulador de Alpaca se satura cuando
# abre la bolsa y puede tardar minutos, y cancelar para mandar otra la pone al final de la fila.
ORDER_TTL = timedelta(minutes=5)
QUOTE_TTL = timedelta(minutes=5)  # un precio más viejo que esto no sirve para decidir
BROKEN = 0.03  # con más de 3% entre compra y venta, el punto medio no dice cuánto vale la moneda
COMMAND_TTL = timedelta(minutes=10)  # un botón apretado hace más que esto ya no se cumple
SNAPSHOT = timedelta(minutes=15)  # cada cuánto se guarda el valor de cada cuenta
RECONCILE = timedelta(minutes=5)  # cada cuánto se compara el libro con la cuenta real
GONE_FOR = timedelta(seconds=20)  # cuánto tiene que faltar una moneda para creer que la vendieron por afuera
CLOSING = timedelta(seconds=30)  # con la bolsa a punto de cerrar ya no se compra: la orden quedaría para el otro día
MIN_DOLLARS = 10.0

# Stop de respaldo ("paracaídas"): queda en los servidores de Alpaca y vende aunque la compu esté apagada.
GUARD_GAP = 0.005  # se dispara un poco más abajo que el stop del bot, para que el bot actúe primero
GUARD_SLACK = 0.03  # acepta vender hasta 3% por debajo del disparo, para que se ejecute en una caída rápida
ETF_SLACK = 0.30  # un ETF puede abrir mucho más abajo de donde cerró: con tal de vender, acepta hasta 30% menos

# Compra y vende unos dólares de BTC en un minuto, por el mismo camino que las estrategias.
PROBE = Strategy("prueba", "Orden de prueba", "Prueba", "Verifica la conexión.", "15min", lambda v: [], stop_atr=5, max_hours=1 / 60)


def last_number(order: sqlite3.Row) -> int:
    """Número de intento, que va al final del identificador de la orden."""
    return int(order["client_id"].rsplit("-", 1)[1])


class Engine:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        broker: Broker,
        crypto: Market,
        exchange: Market | None = None,
        clock: Callable[[], datetime] = utcnow,
        strategies: tuple[Strategy, ...] = STRATEGIES,
        strict: bool = False,
    ):
        self.cfg, self.store, self.broker, self.clock = cfg, store, broker, clock
        self.crypto, self.exchange = crypto, exchange or NoMarket()
        self.strategies = strategies
        self.by_key = BY_KEY | {s.key: s for s in (*strategies, PROBE)}
        self.strict = strict  # en las pruebas, un error de programación frena todo en vez de anotarse
        self._complaints: dict[str, datetime] = {}
        # Último precio que se vio de cada cosa: con la bolsa cerrada no hay otro para saber cuánto vale una cuenta
        self._last = {q["symbol"]: Quote(q["bid"], q["ask"], parse(q["at"])) for q in store.rows("SELECT * FROM quotes")}
        self._quotes_saved, self._hours = 0.0, None
        self._missing: set[str] = set()
        self._gone: dict[int, datetime] = {}
        for key in sorted({p["strategy"] for p in store.live()} - set(self.by_key)):
            self.by_key[key] = retired(key)
            text = f"{key} ya no está en la lista de estrategias. No compra más, pero cuido lo que dejó abierto con su último stop."
            store.log(clock(), "aviso", text, key)

    def _market(self, symbol: str) -> Market:
        return self.exchange if is_etf(symbol) else self.crypto

    def _can_trade(self, symbol: str, now: datetime) -> bool:
        return self._market(symbol).is_open(now)

    # ------------------------------------------------------------------ ciclo

    def tick(self) -> bool:
        """Un ciclo completo. Devuelve True si quedó una compra o venta en marcha y conviene volver enseguida."""
        now = self.clock()
        self._safely("comandos", self._run_commands, now)
        self._safely("órdenes", self._sync_orders, now)
        quotes: dict[str, Quote] = {}
        for market in (self.crypto, self.exchange):  # si uno falla, el otro sigue
            quotes |= self._safely(f"los precios de {market.name}", market.quotes) or {}
            self._safely(f"las velas de {market.name}", self._new_candle, market, now)
        self._last |= quotes
        for p in self.store.live():
            self._safely(f"{p['symbol']} de {self.by_key[p['strategy']].name}", self._advance, p, now, quotes)
        for strategy in self.strategies:
            self._safely(f"señales de {strategy.name}", self._look_for_entries, strategy, now, quotes)
        if self.broker.guards:
            live = self.store.live()
            busy = {p["symbol"] for p in live if p["status"] != "abierta"}
            for p in live:
                if p["symbol"] not in busy and p["strategy"] != PROBE.key:
                    self._safely(f"el stop de respaldo de {p['symbol']}", self._place_guard, p, now)
            self._safely("la cuenta real", self._reconcile, now)
        self._safely("fotos", self._snapshot, now, quotes)
        hours = self.exchange.hours(now)
        if hours != self._hours:  # para el tablero
            self.store.set("bolsa", hours)
            self._hours = hours
        self.store.set("latido", iso(now))
        return self._busy(now)

    def _busy(self, now: datetime) -> bool:
        """¿Hay una compra o venta en marcha? Las que esperan a que abra la bolsa no cuentan."""
        return any(p["status"] != "abierta" and self._can_trade(p["symbol"], now) for p in self.store.live())

    def _safely(self, what: str, action: Callable, *args):
        """Un problema en una parte no frena el resto. Se avisa y se reintenta en el próximo ciclo."""
        try:
            return action(*args)
        except BrokerError as error:
            self._complain(what, str(error), "aviso")
        except Exception as error:
            if self.strict:
                raise
            logger.exception("Error inesperado en %s", what)
            self._complain(what, f"error inesperado: {error}", "error")
        return None

    def _complain(self, what: str, detail: str, level: str) -> None:
        """Anota un problema, sin repetir el mismo más de una vez cada 10 minutos."""
        now = self.clock()
        last = self._complaints.get(what)
        if last is None or now - last > timedelta(minutes=10):
            self._complaints[what] = now
            self.store.log(now, level, f"No pude revisar {what}: {detail[:300]}. Reintento solo.")
            logger.warning("%s: %s", what, detail)

    # ------------------------------------------------------------------ órdenes

    def _order(self, position_id: int, kind: str, symbol: str, qty: float, now: datetime, stop: float | None = None) -> str:
        """Anota una orden en el libro, ANTES de mandarla. Devuelve su identificador."""
        number = len(self.store.orders(position_id, kind)) + 1
        client_id = f"lab-{self.store.get('libro')}-{position_id}-{kind}-{number}"
        self.store.insert(
            "orders", client_id=client_id, position_id=position_id, kind=kind, symbol=symbol, qty=qty, stop=stop,
            status="nueva", created_at=iso(now), updated_at=iso(now),
        )  # fmt: skip
        return client_id

    def _send(self, client_id: str, now: datetime) -> None:
        o = self.store.one("SELECT * FROM orders WHERE client_id = ?", client_id)
        # Alpaca rechaza una compra si hay una venta propia esperando en lo mismo, y al revés. Sale en el próximo ciclo.
        if o["kind"] != "paracaidas" and self._crossed(o, now):
            return
        if o["kind"] == "compra" and self._lift_guards(o["symbol"], now):
            return
        try:
            if o["kind"] == "paracaidas":
                step = self.broker.rules(o["symbol"]).price_step
                limit = round_down(o["stop"] * (1 - (ETF_SLACK if is_etf(o["symbol"]) else GUARD_SLACK)), step)
                self.broker.stop_limit(client_id, o["symbol"], o["qty"], round_down(o["stop"], step), limit)
            else:
                self.broker.market(client_id, o["symbol"], "buy" if o["kind"] == "compra" else "sell", o["qty"])
        except OrderRejected as error:
            # Ni siquiera a un "no" se le cree sin verificar: si la orden existe, vale lo que diga la orden.
            if self._refresh(o, now) == "nueva":
                self.store.update("orders", client_id, status="rechazada", note=str(error)[:300], updated_at=iso(now))
                self.store.log(now, "error", f"Alpaca rechazó una orden ({o['kind']}): {str(error)[:300]}", symbol=o["symbol"])
        else:
            self.store.update("orders", client_id, status="enviada", updated_at=iso(now))
        # Con cualquier otro BrokerError queda como 'nueva': no sabemos si llegó, y _sync_orders lo averigua.

    def _crossed(self, o: sqlite3.Row, now: datetime) -> bool:
        """¿Otra estrategia tiene en marcha la orden contraria?"""
        opposite = "venta" if o["kind"] == "compra" else "compra"
        going = self.store.rows("SELECT * FROM orders WHERE symbol = ? AND kind = ? AND status = 'enviada'", o["symbol"], opposite)
        return any(self._refresh(other, now) == "enviada" for other in going)

    def _sync_orders(self, now: datetime) -> None:
        """Le pregunta al broker por cada orden que no terminó."""
        pending = self.store.rows("SELECT * FROM orders WHERE status IN ('nueva', 'enviada') ORDER BY rowid")
        waiting = self.broker.open_orders() if any(o["kind"] == "paracaidas" for o in pending) else set()
        for o in pending:
            if o["kind"] == "paracaidas" and o["client_id"] in waiting:
                self.store.update("orders", o["client_id"], status="enviada")  # sigue esperando: no hay novedades
            else:
                self._safely(f"una orden de {o['symbol']}", self._sync_order, o, now)

    def _sync_order(self, o: sqlite3.Row, now: datetime) -> None:
        if self._refresh(o, now) != "nueva":
            return
        # Nunca llegó. Una compra vieja ya no interesa; el resto se manda de nuevo con el MISMO identificador.
        if o["kind"] == "compra" and now - parse(o["created_at"]) > SIGNAL_TTL:
            self.store.update("orders", o["client_id"], status="cancelada", note="no llegó a tiempo", updated_at=iso(now))
        else:
            self._send(o["client_id"], now)
            self._refresh(o, now)

    def _refresh(self, o: sqlite3.Row, now: datetime) -> str:
        """Copia al libro el estado de una orden según el broker. 'nueva' = el broker no la conoce."""
        state = self.broker.order(o["client_id"])
        if state is None:
            return "nueva"
        self.store.update(
            "orders", o["client_id"], status=state.status, filled_qty=state.filled_qty,
            filled_price=state.filled_price, updated_at=iso(now),
        )  # fmt: skip
        return state.status

    # ------------------------------------------------------------------ stops de respaldo

    def _waiting_guards(self, symbol: str) -> list[sqlite3.Row]:
        return self.store.rows(
            "SELECT * FROM orders WHERE kind = 'paracaidas' AND symbol = ? AND status IN ('nueva', 'enviada')", symbol
        )

    def _lift_guards(self, symbol: str, now: datetime, position_id: int | None = None) -> bool:
        """Retira los stops de respaldo de una moneda (o de una posición). True = todavía queda alguno."""
        for o in self._waiting_guards(symbol):
            if position_id in (None, o["position_id"]):
                self.broker.cancel(o["client_id"])
                if self._refresh(o, now) == "nueva":  # nunca había llegado a Alpaca
                    self.store.update("orders", o["client_id"], status="cancelada", updated_at=iso(now))
        return any(position_id in (None, o["position_id"]) for o in self._waiting_guards(symbol))

    def _place_guard(self, p: sqlite3.Row, now: datetime) -> None:
        """Cada posición abierta tiene que tener su stop en Alpaca, al día. Si falta o quedó viejo, lo pone."""
        previous = self.store.orders(p["id"], "paracaidas")
        last, wanted = previous[-1] if previous else None, p["stop"] * (1 - GUARD_GAP)
        if last and last["status"] in ("nueva", "enviada"):
            if wanted > last["stop"] * 1.005:  # el stop subió: retira el viejo y pone el nuevo
                self._lift_guards(p["symbol"], now, p["id"])
            return
        if last and last["filled_qty"]:
            return  # ya se disparó: _watch_exit cierra la posición
        if last and last["status"] == "rechazada" and now - parse(last["updated_at"]) < timedelta(minutes=10):
            return
        # Por lo que hay de verdad: si Alpaca cobró la comisión en la moneda, es un poco menos que lo comprado
        available = self._available(p["symbol"], now)
        if available < p["qty"] * 0.9:
            return  # la compra todavía no se ve en la cuenta (o la vendieron por afuera, y eso lo mira _reconcile)
        rules = self.broker.rules(p["symbol"])
        qty = round_down(min(p["qty"] * (1 - self.cfg.fee_for(p["symbol"])), available), rules.guard_step or rules.step)
        if qty > 0:  # de un ETF puede haber menos de una acción, y para eso Alpaca no acepta un respaldo que dure
            self._send(self._order(p["id"], "paracaidas", p["symbol"], qty, now, stop=wanted), now)

    def _reconcile(self, now: datetime) -> None:
        """¿La cuenta tiene lo que dice el libro? Si falta en dos controles seguidos, alguien vendió por afuera."""
        last, live = self.store.get("control"), self.store.live()
        if (last and now - parse(last) < RECONCILE) or self._busy(now):
            return
        self.store.set("control", iso(now))
        held = self.broker.holdings()
        waiting = {p["symbol"] for p in live if p["status"] != "abierta"}  # vendió una parte y espera a que abra la bolsa
        for symbol in ({p["symbol"] for p in live} | self._missing) - waiting:
            mine = [p for p in live if p["symbol"] == symbol]
            if held.get(symbol, 0.0) >= sum(p["qty"] for p in mine) * 0.97:
                self._missing.discard(symbol)
            elif symbol not in self._missing:
                self._missing.add(symbol)
            else:
                self._missing.discard(symbol)
                self.store.log(now, "aviso", f"En la cuenta hay menos {symbol} que en el libro. Cierro esas posiciones.", symbol=symbol)
                for p in mine:
                    self._start_sell(p, "afuera")

    # ------------------------------------------------------------------ vida de una posición

    def _advance(self, p: sqlite3.Row, now: datetime, quotes: dict[str, Quote]) -> None:
        if self._market(p["symbol"]).blind:
            return
        if p["status"] == "comprando":
            self._finish_buy(p, now)
        elif p["status"] == "abierta":
            self._watch_exit(p, now, quotes)
        if self.store.one("SELECT status FROM positions WHERE id = ?", p["id"])["status"] == "vendiendo":
            self._finish_sell(p["id"], now, quotes)

    def _finish_buy(self, p: sqlite3.Row, now: datetime) -> None:
        o = self.store.orders(p["id"], "compra")[-1]
        if o["status"] in ("nueva", "enviada"):
            if now - parse(o["created_at"]) > ORDER_TTL:
                self.broker.cancel(o["client_id"])  # si se llenó una parte, nos quedamos con esa parte
            return
        name = self.by_key[p["strategy"]].name
        if not o["filled_qty"]:
            self.store.update("positions", p["id"], status="cancelada", closed_at=iso(now), reason=o["note"] or "no se ejecutó")
            self.store.log(now, "aviso", "La compra no se ejecutó.", p["strategy"], p["symbol"])
            return
        entry = o["filled_price"]
        self.store.update(
            "positions", p["id"], status="abierta", qty=o["filled_qty"], entry=entry, cost=o["filled_qty"] * entry,
            stop=entry - p["distance"], highest=entry, trailed_at=p["signal_at"], opened_at=iso(now),
        )  # fmt: skip
        text = f"{name} compró {num(o['filled_qty'] * entry)} USD de {p['symbol']} a {price(entry)}. Stop en {price(entry - p['distance'])}."
        self.store.log(now, "compra", text, p["strategy"], p["symbol"])

    def _watch_exit(self, p: sqlite3.Row, now: datetime, quotes: dict[str, Quote]) -> None:
        if any(o["filled_qty"] for o in self.store.orders(p["id"], "paracaidas")):
            self._start_sell(p, "paracaidas")
            return
        strategy, quote = self.by_key[p["strategy"]], quotes.get(p["symbol"])
        candles = self._market(p["symbol"]).candles_after(strategy, p["symbol"], parse(p["trailed_at"]))
        if candles and candles[-1].leave:
            self._start_sell(p, "señal")  # antes de anotar la vela como vista: si el bot se corta acá, al volver la ve de nuevo
            return
        plan = ExitPlan(p["stop"], p["highest"], strategy.trail_atr)
        for candle in candles:
            plan.on_candle_close(candle.high, candle.atr)
            self.store.update("positions", p["id"], stop=plan.stop, highest=plan.highest, trailed_at=iso(candle.closed_at))
        if p["deadline"] and now >= parse(p["deadline"]):
            self._start_sell(p, "tiempo")
        elif quote and now - quote.at <= QUOTE_TTL and (quote.mid if quote.spread < BROKEN else quote.ask) <= plan.stop:
            self._start_sell(p, "stop")  # con una cotización rota, solo si hasta el precio de venta está debajo del stop

    def _start_sell(self, p: sqlite3.Row, reason: str) -> None:
        self.store.update("positions", p["id"], status="vendiendo", reason=reason)
        now = self.clock()
        if not self._can_trade(p["symbol"], now):
            self.store.log(now, "aviso", f"La bolsa está cerrada: vendo {p['symbol']} apenas abra.", p["strategy"], p["symbol"])

    def _finish_sell(self, position_id: int, now: datetime, quotes: dict[str, Quote]) -> None:
        """Insiste hasta vender todo. Solo la da por cerrada cuando el broker confirma la venta."""
        p = self.store.one("SELECT * FROM positions WHERE id = ?", position_id)
        can_sell = self._can_trade(p["symbol"], now)
        if can_sell and self.broker.guards and self._lift_guards(p["symbol"], now, p["id"]):
            return  # primero hay que retirar el stop de respaldo, que tiene reservada la moneda
        orders = self.store.orders(p["id"], "venta")
        last = orders[-1] if orders else None
        if last and last["status"] in ("nueva", "enviada"):
            if now - parse(last["created_at"]) > ORDER_TTL:
                self.broker.cancel(last["client_id"])
            return
        orders += self.store.orders(p["id"], "paracaidas")
        sold = sum(o["filled_qty"] for o in orders)
        left = p["qty"] - sold
        if left > p["qty"] * 0.01:
            if not can_sell:
                return  # lo que queda se vende cuando abra la bolsa; el stop de respaldo, si está, sigue puesto
            if last and last["status"] == "rechazada":
                wait = min(300, 10 * 2 ** last_number(last))  # cada rechazo espera un poco más antes de insistir
                if (now - parse(last["updated_at"])).total_seconds() < wait:
                    return
            rules = self.broker.rules(p["symbol"])
            available = self._available(p["symbol"], now)  # si falla, BrokerError: se reintenta
            qty = round_down(max(0.0, min(left, available)), rules.step)
            if qty >= rules.min_qty and qty > p["qty"] * 0.01:
                self._gone.pop(p["id"], None)
                self._send(self._order(p["id"], "venta", p["symbol"], qty, now), now)
            elif now - self._gone.setdefault(p["id"], now) >= GONE_FOR and p["symbol"] in quotes:
                # El broker contesta bien, y hace rato que dice que esa moneda ya no está: la vendieron por afuera.
                self._close(p, orders, now, "afuera", quotes[p["symbol"]].mid)
        else:
            by_guard = any(o["kind"] == "paracaidas" and o["filled_qty"] for o in orders)
            self._close(p, orders, now, "paracaidas" if by_guard else p["reason"], None)

    def _available(self, symbol: str, now: datetime) -> float:
        """Cuánto se puede vender de una moneda, sin tocar lo que reservan los stops de respaldo de las demás."""
        # El orden importa: primero el saldo y después los respaldos. Al revés, un respaldo que se dispara
        # justo en el medio haría creer que no queda nada.
        held = self.broker.holdings().get(symbol, 0.0)
        if self.broker.guards:
            for o in self._waiting_guards(symbol):
                if self._refresh(o, now) == "enviada":
                    held -= o["qty"]
        return held

    def _close(self, p: sqlite3.Row, orders: list, now: datetime, reason: str, outside_price: float | None) -> None:
        sold = sum(o["filled_qty"] for o in orders)
        dollars = sum(o["filled_qty"] * o["filled_price"] for o in orders if o["filled_qty"])
        if outside_price is not None:
            dollars += (p["qty"] - sold) * outside_price
            sold = p["qty"]
        exit_price = dollars / sold
        # La cuenta de paper puede no cobrar comisiones: el libro las descuenta igual, una al comprar y otra al vender.
        pnl = net_result(p["qty"], exit_price, p["cost"], self.cfg.fee_for(p["symbol"]))
        self.store.update("positions", p["id"], status="cerrada", closed_at=iso(now), exit=exit_price, pnl=pnl, reason=reason)
        why = {
            "stop": "tocó el stop", "tiempo": "se cumplió el tiempo", "señal": "se cumplió su regla de venta", "manual": "cierre manual",
            "afuera": "se vendió por fuera del bot", "paracaidas": "saltó el stop de respaldo en Alpaca",
        }.get(reason, reason)  # fmt: skip
        name = self.by_key[p["strategy"]].name
        text = f"{name} vendió {p['symbol']} a {price(exit_price)} ({why}). Resultado: {num(pnl, 2, sign=True)} USD."
        self.store.log(now, "venta", text, p["strategy"], p["symbol"])

    # ------------------------------------------------------------------ entradas

    def _new_candle(self, market: Market, now: datetime) -> None:
        closed = market.due(now)
        if closed is None or market.closed_at == closed or now < closed + market.settle:
            return
        try:
            market.refresh(closed)
        except NotReady:
            if now - closed > timedelta(seconds=90):  # un rato de demora es normal; más, ya hay que avisar
                raise

    def _look_for_entries(self, strategy: Strategy, now: datetime, quotes: dict[str, Quote]) -> None:
        market = self.exchange if strategy.session else self.crypto
        candle = market.latest(strategy)
        if candle is None:
            return
        key = f"vela:{strategy.key}"
        if self.store.get(key, "") >= iso(candle):
            return  # esa vela ya se miró
        if now - candle <= SIGNAL_TTL:
            signals = market.signals(strategy, candle)
            if signals and any(p["status"] == "vendiendo" and p["strategy"] == strategy.key for p in self.store.live()):
                return  # primero termina de vender, después compra
            for signal in signals:
                self._enter(strategy, signal, candle, now, quotes.get(signal.symbol))
        self.store.set(key, iso(candle))

    def _enter(self, strategy: Strategy, signal: Signal, signal_at: datetime, now: datetime, quote: Quote | None) -> None:
        symbol, session = signal.symbol, strategy.session
        mine = [p for p in self.store.live() if p["strategy"] == strategy.key]
        if any(p["symbol"] == symbol for p in mine):
            return
        today = iso(now.replace(hour=0, minute=0, second=0, microsecond=0))
        equity = self.cfg.capital + self.store.realized(strategy.key)
        skip = None
        if self.store.get("pausado") == "1":
            skip = "el bot está en pausa"
        elif not self._can_trade(symbol, now + CLOSING):
            skip = "la bolsa ya está cerrando"
        elif not session and len(mine) >= self.cfg.max_positions:
            skip = f"ya tiene {self.cfg.max_positions} posiciones abiertas"
        elif quote is None or now - quote.at > QUOTE_TTL:
            skip = "no hay un precio actual confiable"
        elif quote.spread > self.cfg.max_spread:
            skip = f"la diferencia entre compra y venta es muy alta ({pct(quote.spread, 2, sign=False)})"
        elif daily_loss_reached(self.store.realized(strategy.key, today), equity, self.cfg.max_daily_loss):
            skip = "llegó a la pérdida máxima del día"
        if skip:
            self.store.log(now, "aviso", f"{strategy.name} vio una señal en {symbol} pero no compró: {skip}.", strategy.key, symbol)
            return
        free = equity - sum(p["cost"] or MIN_DOLLARS for p in mine)
        if session:
            distance, dollars = quote.ask * session.stop, fixed_share(equity, free, signal.size)
        else:
            distance = strategy.stop_atr * signal.atr
            dollars = position_size(equity, free, quote.ask, quote.ask - distance, self.cfg.risk_per_trade, self.cfg.max_positions)
        if not self._buy(strategy, symbol, dollars, distance, signal_at, now, quote):
            text = f"{strategy.name} vio una señal en {symbol} pero no compró: no le queda plata libre suficiente."
            self.store.log(now, "aviso", text, strategy.key, symbol)

    def _buy(self, strategy: Strategy, symbol: str, dollars: float, distance: float, signal_at: datetime, now: datetime, quote: Quote) -> bool:
        rules = self.broker.rules(symbol)
        qty = round_down(dollars / quote.ask, rules.step)
        if dollars < MIN_DOLLARS or qty < rules.min_qty or not 0 < distance < quote.ask:
            return False
        deadline = self._market(symbol).deadline(strategy, signal_at)
        try:
            with self.store.tx():
                position_id = self.store.insert(
                    "positions", strategy=strategy.key, symbol=symbol, status="comprando", signal_at=iso(signal_at),
                    created_at=iso(now), distance=distance, deadline=deadline and iso(deadline), cost=dollars,
                )  # fmt: skip
                client_id = self._order(position_id, "compra", symbol, qty, now)
        except sqlite3.IntegrityError:
            return False  # la base ya tiene esa posición o esa señal: no se compra dos veces
        self._send(client_id, now)
        return True

    # ------------------------------------------------------------------ tablero

    def _run_commands(self, now: datetime) -> None:
        """Botones del tablero."""
        for c in self.store.rows("SELECT * FROM commands WHERE done_at IS NULL ORDER BY id"):
            if now - parse(c["at"]) > COMMAND_TTL:
                self.store.log(now, "aviso", f"Ignoro un pedido viejo del tablero ({c['name']}): se hizo con el bot apagado.")
            elif c["name"] in ("pausar", "reanudar"):
                self.store.set("pausado", "1" if c["name"] == "pausar" else "0")
                self.store.log(now, "info", "Compras en pausa." if c["name"] == "pausar" else "Compras reanudadas.")
            elif c["name"] == "cerrar_todo":
                self.store.set("pausado", "1")
                self.store.log(now, "aviso", "Freno total: vendo todo y dejo las compras en pausa.")
                for p in self.store.live():
                    if p["status"] == "comprando":
                        self.broker.cancel(self.store.orders(p["id"], "compra")[-1]["client_id"])
                        self.store.update("positions", p["id"], deadline=iso(now))  # si igual se compró, se vende ya
                    elif p["status"] == "abierta":
                        self._start_sell(p, "manual")
            elif c["name"] == "cerrar":
                p = self.store.one("SELECT * FROM positions WHERE id = ? AND status = 'abierta'", c["arg"])
                if p:
                    self._start_sell(p, "manual")
            elif c["name"] == "probar":
                quote = self.crypto.quotes()["BTC/USD"]
                if not self._buy(PROBE, "BTC/USD", 25.0, quote.ask * 0.05, now, now, quote):
                    self.store.log(now, "aviso", "Ya hay una orden de prueba en marcha.")
            self.store.update("commands", c["id"], done_at=iso(now))

    def value(self, strategy: str) -> float:
        """Cuánto vale hoy la cuenta de una estrategia si vendiera todo ya, con comisiones."""
        total = self.cfg.capital + self.store.realized(strategy)
        for p in self.store.live():
            if p["strategy"] == strategy and p["qty"]:
                price = self._last[p["symbol"]].bid if p["symbol"] in self._last else p["entry"]
                total += net_result(p["qty"], price, p["cost"], self.cfg.fee_for(p["symbol"]))
        return total

    def save_quotes(self) -> None:
        """Deja anotado el último precio de cada cosa, para el tablero."""
        self._quotes_saved = time.monotonic()
        rows = [(symbol, iso(q.at), q.bid, q.ask) for symbol, q in self._last.items()]
        self.store.db.executemany("INSERT OR REPLACE INTO quotes VALUES (?, ?, ?, ?)", rows)

    def _snapshot(self, now: datetime, quotes: dict[str, Quote]) -> None:
        if not quotes:
            return
        if time.monotonic() - self._quotes_saved > 2:
            self.save_quotes()
        last = self.store.get("foto")
        if last is None or now - parse(last) >= SNAPSHOT:
            for s in self.strategies:
                self.store.db.execute("INSERT OR REPLACE INTO equity VALUES (?, ?, ?)", (iso(now), s.key, self.value(s.key)))
            self.store.set("foto", iso(now))
