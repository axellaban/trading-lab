"""Alpaca Paper: órdenes con dinero ficticio, y precios reales de cripto y de la bolsa.

Este archivo no tiene forma de operar con dinero real: `paper=True` está fijo a propósito.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests
from alpaca.common.exceptions import APIError
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical import CryptoHistoricalDataClient, StockHistoricalDataClient
from alpaca.data.requests import (
    CryptoBarsRequest,
    CryptoLatestQuoteRequest,
    StockBarsRequest,
    StockLatestQuoteRequest,
    StockLatestTradeRequest,
)
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import AssetClass, AssetStatus, OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import GetAssetsRequest, GetCalendarRequest, GetOrdersRequest, MarketOrderRequest, StopLimitOrderRequest

from .broker import BrokerError, OrderRejected, OrderState, Quote, Rules
from .config import is_etf
from .sessions import NY, Day, Sessions

FINAL = {"filled": "ejecutada", "canceled": "cancelada", "expired": "cancelada", "replaced": "cancelada", "rejected": "rechazada"}


class _Session(requests.Session):
    """El SDK no pone límite de tiempo: sin esto, una conexión colgada frenaría el bot para siempre."""

    def request(self, method, url, **kwargs):
        kwargs.setdefault("timeout", (5, 15))
        return super().request(method, url, **kwargs)


def _detail(error: APIError) -> str:
    try:
        return str(json.loads(str(error))["message"])
    except (ValueError, KeyError, TypeError):
        return str(error)[:200]


@contextmanager
def _calling(ordering: bool = False) -> Iterator[None]:
    """Traduce cualquier problema a BrokerError. Solo un "no" explícito a una orden es OrderRejected."""
    try:
        yield
    except APIError as error:
        status, detail = error.status_code, _detail(error)
        if status == 401:
            raise BrokerError("Alpaca no reconoce las claves. Revisá el archivo .env.") from error
        if ordering and status in (400, 403, 404, 422):
            raise OrderRejected(detail) from error
        raise BrokerError(f"Alpaca respondió {status}: {detail}") from error
    except (requests.RequestException, ValueError) as error:
        raise BrokerError(f"sin conexión con Alpaca ({type(error).__name__})") from error


@dataclass(frozen=True)
class Account:
    number: str
    status: str
    crypto_status: str
    cash: float
    equity: float


class AlpacaBroker:
    name = "Alpaca Paper"
    guards = True  # Alpaca puede dejar un stop de respaldo en sus servidores

    def __init__(self, key: str, secret: str, symbols: tuple[str, ...], url: str | None = None):
        self._client = TradingClient(key, secret, paper=True, url_override=url)
        self._client._session = _Session()
        self._names = {s.replace("/", ""): s for s in symbols}
        self._etfs = tuple(filter(is_etf, symbols))
        self._rules: dict[str, Rules] = {}

    def account(self) -> Account:
        with _calling():
            a = self._client.get_account()
        crypto = getattr(a.crypto_status, "value", a.crypto_status)
        return Account(str(a.account_number), a.status.value, str(crypto), float(a.cash), float(a.equity))

    def clock(self) -> datetime:
        with _calling():
            return self._client.get_clock().timestamp

    def exchange_open(self) -> bool:
        with _calling():
            return self._client.get_clock().is_open

    def tradable(self) -> dict[str, Rules]:
        """Monedas y ETF que Alpaca permite operar hoy, con sus mínimos."""
        with _calling():
            assets = self._client.get_all_assets(GetAssetsRequest(asset_class=AssetClass.CRYPTO, status=AssetStatus.ACTIVE))
        out = {
            a.symbol: Rules(float(a.min_order_size or 1e-9), float(a.min_trade_increment or 1e-9), float(a.price_increment or 1e-9))
            for a in assets
            if a.tradable
        }
        for symbol in self._etfs:  # de a uno: la lista completa de la bolsa tiene más de 11.000
            with _calling():
                try:
                    a = self._client.get_asset(symbol)
                except APIError as error:
                    if error.status_code == 404:
                        continue  # no existe: checkup.py avisa
                    raise
            if a.tradable and a.fractionable:
                # Compra y vende fracciones, pero un stop que dure más de un día solo se acepta por acciones enteras
                out[symbol] = Rules(min_qty=1e-4, step=1e-4, price_step=0.01, guard_step=1)
        return out

    def rules(self, symbol: str) -> Rules:
        if not self._rules:
            self._rules = self.tradable()
        if symbol not in self._rules:
            raise OrderRejected(f"Alpaca no permite operar {symbol}")
        return self._rules[symbol]

    def market(self, client_id: str, symbol: str, side: str, qty: float) -> None:
        # En la bolsa, las fracciones solo se aceptan con órdenes que vencen en el día
        lasts = TimeInForce.DAY if is_etf(symbol) else TimeInForce.GTC
        self._submit(MarketOrderRequest(symbol=symbol, qty=qty, side=OrderSide(side), time_in_force=lasts, client_order_id=client_id))

    def stop_limit(self, client_id: str, symbol: str, qty: float, stop: float, limit: float) -> None:
        request = StopLimitOrderRequest(
            symbol=symbol, qty=qty, side=OrderSide.SELL, time_in_force=TimeInForce.GTC,
            stop_price=stop, limit_price=limit, client_order_id=client_id,
        )  # fmt: skip
        self._submit(request)

    def _submit(self, request) -> None:
        try:
            with _calling(ordering=True):
                self._client.submit_order(request)
        except OrderRejected as error:
            if "client_order_id must be unique" not in str(error):
                raise
            # Alpaca ya la había recibido (un reintento después de un corte): está todo bien

    def order(self, client_id: str) -> OrderState | None:
        found = self._find(client_id)
        if found is None:
            return None
        price = float(found.filled_avg_price) if found.filled_avg_price else None
        return OrderState(FINAL.get(found.status.value, "enviada"), float(found.filled_qty or 0), price)

    def _find(self, client_id: str):
        with _calling():
            try:
                return self._client.get_order_by_client_id(client_id)
            except APIError as error:
                if error.status_code == 404:
                    return None
                raise

    def open_orders(self) -> set[str]:
        with _calling():
            orders = self._client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500))
        return {o.client_order_id for o in orders}

    def cancel(self, client_id: str) -> None:
        found = self._find(client_id)
        if found is None or found.status.value in FINAL:
            return
        with _calling():
            try:
                self._client.cancel_order_by_id(found.id)
            except APIError as error:
                if error.status_code not in (404, 422):  # 422: terminó justo antes de poder cancelarla
                    raise

    def holdings(self) -> dict[str, float]:
        with _calling():
            positions = self._client.get_all_positions()
        return {self._names[p.symbol.replace("/", "")]: float(p.qty) for p in positions if p.symbol.replace("/", "") in self._names}

    def wipe(self) -> None:
        """Cancela todas las órdenes y vende todo lo que haya en la cuenta paper."""
        with _calling():
            self._client.close_all_positions(cancel_orders=True)


SPIKE = 0.025  # una suba así en 15 minutos que no deja rastro es una cotización rota


def without_spikes(df: pd.DataFrame) -> pd.DataFrame:
    """Saca de las velas las subas que no existieron.

    Alpaca arma las velas con el punto medio entre compra y venta. Si por un instante queda una sola oferta de venta
    disparatada, la vela muestra un salto que nadie pagó, y el stop que sigue al máximo vendería en el acto.
    Medido contra Binance (julio a diciembre de 2026): 59 de las 60 mechas hacia arriba de más de 2,5% eran falsas.
    Las mechas hacia abajo no se tocan: casi todas las grandes son caídas de verdad.
    """
    after = df["open"].shift(-1)  # el mercado no cierra: cada vela arranca donde terminó la anterior
    close = df["close"].mask(df["close"] > np.maximum(df["open"], after) * (1 + SPIKE), after)
    body = np.maximum(df["open"], close)
    high = df["high"].mask(df["high"] > body * (1 + SPIKE), body)
    return df.assign(high=high, low=np.minimum(df["low"], close), close=close)


def _moment(raw: dict) -> datetime:
    return pd.Timestamp(raw["t"]).floor("us").to_pydatetime()


class AlpacaData:
    """Velas y precios de cripto. Funciona también sin claves."""

    def __init__(self, key: str | None = None, secret: str | None = None, url: str | None = None):
        self._client = CryptoHistoricalDataClient(key, secret, raw_data=True, url_override=url)
        self._client._session = _Session()

    def quotes(self, symbols: tuple[str, ...]) -> dict[str, Quote]:
        with _calling():
            raw = self._client.get_crypto_latest_quote(CryptoLatestQuoteRequest(symbol_or_symbols=list(symbols)))
        out = {}
        for symbol, q in raw.items():
            if q.get("bp", 0) > 0 and q.get("ap", 0) > 0:
                out[symbol] = Quote(float(q["bp"]), float(q["ap"]), _moment(q))
        return out

    def candles(self, symbols: tuple[str, ...], start: datetime, end: datetime) -> dict[str, pd.DataFrame]:
        """Velas de 15 minutos que empezaron en [start, end). La que está en curso no se incluye."""
        request = CryptoBarsRequest(
            symbol_or_symbols=list(symbols), timeframe=TimeFrame(15, TimeFrameUnit.Minute), start=start, end=end - timedelta(seconds=1)
        )
        with _calling():
            raw = self._client.get_crypto_bars(request)
        out = {}
        for symbol, bars in raw.items():
            df = pd.DataFrame(bars)
            if len(df):
                df.index = pd.to_datetime(df["t"], utc=True)
                df = df[["o", "h", "l", "c"]].astype(float).set_axis(["open", "high", "low", "close"], axis=1)
                out[symbol] = without_spikes(df[df.index < pd.Timestamp(end)])
        return out


WIDE = 0.002  # con más de 0,2% entre compra y venta, la cotización de IEX no sirve para saber el precio


class AlpacaStocks:
    """Calendario, velas y precios de la bolsa. A diferencia de cripto, acá hacen falta las claves."""

    def __init__(self, key: str, secret: str, url: str | None = None):
        self._client = StockHistoricalDataClient(key, secret, raw_data=True, url_override=url)
        self._client._session = _Session()
        self._trading = TradingClient(key, secret, paper=True, url_override=url)
        self._trading._session = _Session()

    def calendar(self, start: datetime, end: datetime) -> Sessions:
        """Días de bolsa, con sus horarios (hay feriados y días que cierran a las 13:00)."""
        with _calling():
            days = self._trading.get_calendar(GetCalendarRequest(start=start.date(), end=end.date()))
        utc = lambda moment: moment.replace(tzinfo=NY).astimezone(timezone.utc)  # noqa: E731
        return Sessions(Day(utc(d.open), utc(d.close)) for d in days)

    def bars(self, symbols: tuple[str, ...], start: datetime, end: datetime, official: bool) -> dict[str, pd.DataFrame]:
        """Velas de 5 minutos que ya habían cerrado en `end`.

        Las oficiales juntan todas las bolsas, y sin suscripción solo se pueden pedir con 15 minutos de demora.
        Las otras son de una sola (IEX, un 2% o 3% de las operaciones), pero están en el acto.
        """
        request = StockBarsRequest(
            symbol_or_symbols=list(symbols), timeframe=TimeFrame(5, TimeFrameUnit.Minute), start=start, end=end - timedelta(seconds=1),
            feed=DataFeed.SIP if official else DataFeed.IEX, adjustment=Adjustment.ALL,
        )  # fmt: skip
        with _calling():
            raw = self._client.get_stock_bars(request)
        names, out = {"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume", "vw": "vwap"}, {}
        for symbol, bars in raw.items():
            df = pd.DataFrame(bars)
            if len(df):
                df.index = pd.to_datetime(df["t"], utc=True)
                df = df[list(names)].astype(float).rename(columns=names)
                df = df[df.index + pd.Timedelta(minutes=5) <= pd.Timestamp(end)]
            if len(df):
                out[symbol] = df
        return out

    def quotes(self, symbols: tuple[str, ...]) -> dict[str, Quote]:
        """Precio de ahora según IEX. Si su cotización está rota o muy abierta, vale su última operación."""
        with _calling():
            raw = self._client.get_stock_latest_quote(StockLatestQuoteRequest(symbol_or_symbols=list(symbols), feed=DataFeed.IEX))
        out = {}
        for symbol, q in raw.items():
            bid, ask = float(q.get("bp") or 0), float(q.get("ap") or 0)
            if 0 < bid <= ask <= bid * (1 + WIDE):
                out[symbol] = Quote(bid, ask, _moment(q))
        missing = [s for s in symbols if s not in out]
        if missing:
            with _calling():
                trades = self._client.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=missing, feed=DataFeed.IEX))
            out |= {s: Quote(float(t["p"]), float(t["p"]), _moment(t)) for s, t in trades.items() if t.get("p")}
        return out
