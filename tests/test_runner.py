"""Los comandos de punta a punta, contra el Alpaca falso: revisar, probar, prender, apagar y reiniciar."""

from __future__ import annotations

import signal
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from lab import __main__ as comandos
from lab import broker_alpaca, engine, runner
from lab.config import is_etf, load_config
from lab.runner import COIN_STRATEGIES, ETF_STRATEGIES
from lab.sessions import NY
from lab.store import Store, iso, utcnow
from lab.strategies import STRATEGIES

from .fake_alpaca import FakeAlpaca

SYMBOLS = ("BTC/USD", "ETH/USD", "SOL/USD")
DIA = timedelta(days=1)


@pytest.fixture
def alpaca(tmp_path, monkeypatch):
    """Todo el sistema apuntando a un Alpaca falso y a una carpeta temporal."""
    fake = FakeAlpaca()
    fake.quote_time = fake.now = iso(utcnow())
    real_broker, real_data, real_stocks = broker_alpaca.AlpacaBroker, broker_alpaca.AlpacaData, broker_alpaca.AlpacaStocks
    monkeypatch.setattr(broker_alpaca, "AlpacaBroker", lambda k, s, symbols: real_broker(k, s, symbols, url=fake.url))
    monkeypatch.setattr(broker_alpaca, "AlpacaData", lambda k=None, s=None: real_data(k, s, url=fake.url))
    monkeypatch.setattr(broker_alpaca, "AlpacaStocks", lambda k, s: real_stocks(k, s, url=fake.url))
    monkeypatch.setattr(runner, "load_keys", lambda: ("PKTEST", "secreto"))
    monkeypatch.setattr(runner, "DATA", tmp_path)
    monkeypatch.setattr(runner, "DATABASES", {m: tmp_path / f"{m}.db" for m in ("paper", "simulado", "demo")})
    monkeypatch.setattr("lab.market.WARMUP", timedelta(days=2))
    monkeypatch.setattr("lab.market.LiveMarket.settle", timedelta(0))
    monkeypatch.setattr("lab.exchange.WARMUP", timedelta(days=4))
    monkeypatch.setattr("lab.exchange.LiveExchange.settle", timedelta(0))
    ahora = utcnow().replace(minute=utcnow().minute // 15 * 15, second=0, microsecond=0)
    # Hoy la bolsa está abierta sea la hora que sea, sin pasar de un día al otro en Nueva York
    medianoche = ahora.astimezone(NY).replace(hour=0, minute=0)
    abre = max(ahora - timedelta(hours=2), medianoche.astimezone(timezone.utc))
    cierra = min(abre + timedelta(hours=6), (medianoche + timedelta(hours=23, minutes=45)).astimezone(timezone.utc))
    dias = [(abre - DIA * i, cierra - DIA * i) for i in range(5, -1, -1)]
    fake.days = [(iso(a), iso(b)) for a, b in dias]
    for s, precio in fake.prices.items():
        if is_etf(s):
            inicios = [a + timedelta(minutes=5 * i) for a, b in dias for i in range((min(b, utcnow()) - a) // timedelta(minutes=5))]
        else:
            inicios = [ahora - timedelta(minutes=15 * i) for i in range(2 * 96 + 8, 0, -1)]
        vela = {"o": precio, "h": precio * 1.001, "l": precio * 0.999, "c": precio, "v": 100, "vw": precio}
        fake.bars[s] = [{"t": iso(t), **vela} for t in inicios]
    yield fake
    fake.close()


def cfg(**cambios):
    return replace(load_config(), **{"symbols": SYMBOLS, "tick_seconds": 0.3, **cambios})


def revisar(fake, **cambios) -> tuple[bool, str]:
    dichos: list[str] = []
    store, c = Store(runner.DATABASES["paper"]), cfg(**cambios)
    listo = runner.review(c, runner.connect(c, store), store, dichos.append)
    store.close()
    return listo, "\n".join(dichos)


def test_revisar_todo_bien(alpaca):
    listo, texto = revisar(alpaca)
    assert listo and "ERROR" not in texto and "AVISO" not in texto
    assert "PA123" in texto and "BTC 0,10%" in texto
    assert "Bolsa abierta hasta las" in texto and "8 de 8 ETF" in texto


def test_revisar_con_la_bolsa_cerrada(alpaca):
    alpaca.days = [("2024-01-02T14:30:00Z", "2024-01-02T21:00:00Z"), (iso(utcnow() + DIA), iso(utcnow() + DIA + timedelta(minutes=5)))]
    listo, texto = revisar(alpaca)
    assert listo and "AVISO" not in texto and "Bolsa cerrada: abre mañana a las" in texto


def test_revisar_encuentra_los_problemas(alpaca):
    alpaca.held["SOL/USD"] = 5.0  # moneda que no compró el bot
    alpaca.submit({"symbol": "SOL/USD", "side": "sell", "qty": 1, "client_order_id": "otra-compu", "type": "stop_limit",
                   "time_in_force": "gtc", "stop_price": 1, "limit_price": 1})  # fmt: skip
    alpaca.now = iso(utcnow() - timedelta(seconds=90))
    listo, texto = revisar(alpaca, capital=20_000, symbols=(*SYMBOLS, "RARA/USD"), etfs=(*load_config().etfs, "RARO"))
    assert not listo
    assert f"capital_por_estrategia a {int(100_000 / len(STRATEGIES) / 100) * 100}" in texto
    assert "adelantado 90 segundos" in texto or "adelantado 91 segundos" in texto
    assert "no permite operar RARA/USD" in texto and "no permite operar RARO" in texto
    assert "1 órdenes que no son de este bot" in texto and "SOL/USD que no compró este bot" in texto


def test_revisar_sin_conexion(alpaca):
    alpaca.fail("GET", "/v2/assets", status=403, message="prohibido")
    listo, texto = revisar(alpaca)
    assert not listo and "Alpaca respondió 403: prohibido" in texto


def test_no_mezcla_dos_cuentas(alpaca):
    store = Store(runner.DATABASES["paper"])
    store.set("cuenta", "PA_OTRA")
    with pytest.raises(runner.CannotStart, match="otra cuenta"):
        runner.connect(cfg(), store)
    store.close()


def test_orden_de_prueba(alpaca, monkeypatch):
    monkeypatch.setattr(engine, "PROBE", replace(engine.PROBE, max_hours=1 / 3600))  # un segundo en vez de un minuto
    dichos: list[str] = []
    assert runner.run_probe(cfg(), dichos.append)
    assert "Funcionó" in dichos[-1]
    lados = [o["side"] for o in alpaca.orders.values() if o["status"] == "filled"]
    assert lados == ["buy", "sell"]


def test_prender_apagar_y_no_prender_dos_veces(alpaca):
    dichos: list[str] = []
    errores: list[Exception] = []

    def segundo_bot():
        try:
            runner.run_live(cfg(), "paper", dichos.append)
        except runner.AlreadyRunning as error:
            errores.append(error)

    threading.Timer(1.0, segundo_bot).start()
    threading.Timer(3.0, lambda: signal.raise_signal(signal.SIGINT)).start()
    antes = signal.getsignal(signal.SIGINT)
    try:
        runner.run_live(cfg(), "paper", dichos.append)
    finally:
        signal.signal(signal.SIGINT, antes)
    assert errores and "Ya hay un bot" in str(errores[0])
    store = Store(runner.DATABASES["paper"])
    assert [e["text"] for e in store.rows("SELECT text FROM events")] == ["Bot encendido.", "Bot apagado."]  # ni un error
    assert store.one("SELECT COUNT(*) AS n FROM equity")["n"] == len(STRATEGIES)
    miradas = len(COIN_STRATEGIES) * len(SYMBOLS) + sum(len(s.session.symbols) for s in ETF_STRATEGIES)
    assert store.one("SELECT COUNT(*) AS n FROM watch")["n"] == miradas
    assert store.one("SELECT COUNT(DISTINCT symbol) AS n FROM candles")["n"] == len(SYMBOLS)
    assert store.one("SELECT COUNT(DISTINCT symbol) AS n FROM bars")["n"] == len(load_config().etfs)
    assert store.one("SELECT COUNT(*) AS n FROM bars WHERE at > ?", iso(utcnow()))["n"] == 0  # ni una vela del futuro
    assert utcnow() - datetime.fromisoformat(store.get("latido")) < timedelta(seconds=5)
    store.close()
    runner.single_instance().close()  # el candado quedó libre


def test_simulado_corre_solo_cripto(alpaca):
    dichos: list[str] = []
    threading.Timer(1.5, lambda: signal.raise_signal(signal.SIGINT)).start()
    antes = signal.getsignal(signal.SIGINT)
    try:
        runner.run_live(cfg(), "simulado", dichos.append)
    finally:
        signal.signal(signal.SIGINT, antes)
    assert "solo las 4 estrategias de cripto" in dichos[0]
    store = Store(runner.DATABASES["simulado"])
    assert {e["strategy"] for e in store.rows("SELECT strategy FROM equity")} == {s.key for s in COIN_STRATEGIES}
    assert [e["text"] for e in store.rows("SELECT text FROM events")] == ["Bot encendido.", "Bot apagado."]
    store.close()


def test_no_arranca_si_la_revision_falla(alpaca):
    with pytest.raises(runner.CannotStart, match="ERROR"):
        runner.run_live(cfg(capital=50_000), "paper", lambda _: None)
    runner.single_instance().close()


def test_reiniciar_guarda_el_libro_viejo(alpaca, tmp_path):
    store = Store(runner.DATABASES["paper"])
    store.log(datetime(2026, 1, 1, tzinfo=timezone.utc), "info", "historia vieja")
    store.close()
    alpaca.held["SOL/USD"] = 5.0
    runner.reset_paper(cfg(), lambda _: None)
    assert alpaca.held == {}
    (archivado,) = tmp_path.glob("paper-*.db")
    assert not runner.DATABASES["paper"].exists()
    viejo = Store(archivado)
    assert viejo.one("SELECT text FROM events")["text"] == "historia vieja"
    viejo.close()


def test_reiniciar_con_la_bolsa_cerrada_dice_la_verdad(alpaca):
    """Los ETF no se pueden vender hasta que abra: no puede decir que ya está."""
    alpaca.days, alpaca.held, dichos = [], {"SPY": 2.5, "SOL/USD": 5.0}, []
    runner.reset_paper(cfg(), dichos.append)
    assert alpaca.held == {"SPY": 2.5} and "Falta vender SPY: la bolsa está cerrada" in dichos[-1]


def test_la_demo_nueva_reemplaza_a_la_vieja_de_una_sola_vez(tmp_path):
    """Con el tablero abierto se ve la vieja entera hasta el final, y después la nueva entera."""
    path = tmp_path / "demo.db"
    tablero = Store(path)
    tablero.log(utcnow(), "info", "la demo vieja")
    vistos = []

    def leer() -> list[str]:
        return [r["text"] for r in tablero.rows("SELECT text FROM events ORDER BY id")]

    runner.run_replay(load_config(), path, days=2, progress=lambda _: vistos.append(leer())).close()
    assert vistos and all(textos == ["la demo vieja"] for textos in vistos)
    assert leer()[0].startswith("Demo:") and "la demo vieja" not in leer()
    tablero.close()


def test_backtest_sin_los_precios_de_bolsa(monkeypatch, capsys):
    """Prueba las de cripto igual, y no pisa los resultados guardados de las siete."""
    monkeypatch.setattr(comandos, "available", lambda cfg: cfg.symbols)
    probadas = []
    monkeypatch.setattr(comandos, "run_all", lambda history, cfg, source, chosen: probadas.append(chosen) or {}["cortar"])
    for args in (["--guardar"], ["--estrategia", "zona_ruido"]):
        monkeypatch.setattr("sys.argv", ["lab", "backtest", *args])
        with pytest.raises(SystemExit, match="Faltan los precios de bolsa"):
            comandos.main()
    monkeypatch.setattr("sys.argv", ["lab", "backtest"])
    with pytest.raises(KeyError, match="cortar"):
        comandos.main()
    assert probadas == [COIN_STRATEGIES] and "pruebo solo las de cripto" in capsys.readouterr().out
