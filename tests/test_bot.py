"""¿El bot se banca que todo salga mal? Usa el SDK real de Alpaca contra un Alpaca falso."""

from __future__ import annotations

import random
from datetime import timedelta

import pytest

from lab import broker_alpaca
from lab.broker_alpaca import AlpacaBroker
from lab.market import Candle, Signal, last_close
from lab.store import iso

from .mundo import CIERRE, CRUCE, NOCHE, REBOTE, START, SYMBOLS, Corte, Mundo, con_respaldo


@pytest.fixture(params=[True, False], ids=["cobra_comision", "no_cobra_comision"])
def mundo(request, tmp_path):
    m = Mundo(tmp_path / "libro.db", fee_in_asset=request.param)
    yield m
    m.cerrar()


def test_una_estrategia_borrada_no_abandona_su_compra(mundo):
    p = mundo.comprar(strategy=CRUCE)
    mundo.apagar()
    mundo.encender(strategies=(REBOTE,))
    mundo.ciclo(3)
    assert any("ya no está en la lista" in e["text"] for e in mundo.store.rows("SELECT text FROM events"))
    assert mundo.posiciones(status="abierta") and len(mundo.esperando()) == 1  # sigue cuidada, acá y en Alpaca
    mundo.alpaca.set_price("SOL/USD", p["stop"] * 0.999)
    mundo.ciclo(4)
    (cerrada,) = mundo.posiciones(status="cerrada")
    assert cerrada["reason"] == "stop" and mundo.alpaca.held == {}


def test_vida_completa(mundo):
    p = mundo.comprar()
    assert p["stop"] == pytest.approx(p["entry"] * 0.96, rel=1e-3)  # 4 ATR de 1%
    assert p["cost"] == pytest.approx(2000, rel=1e-3)  # 1% de riesgo / 4% de stop = 25%, limitado a 1/5 de la cuenta
    (respaldo,) = mundo.esperando()
    assert respaldo["type"] == "stop_limit" and float(respaldo["stop_price"]) < p["stop"]

    mundo.alpaca.prices["SOL/USD"] = 95.9  # toca el stop del bot, todavía no el de respaldo
    mundo.ciclo(3)
    (cerrada,) = mundo.posiciones(status="cerrada")
    assert cerrada["reason"] == "stop"
    assert mundo.esperando() == []  # no queda ningún stop suelto
    assert mundo.alpaca.held.get("SOL/USD", 0) < p["qty"] * 0.01  # ni moneda olvidada
    esperado = p["qty"] * 0.9975 * cerrada["exit"] * 0.9975 - p["cost"]
    assert cerrada["pnl"] == pytest.approx(esperado)  # las dos comisiones, las cobre Alpaca o no


def test_vence_el_tiempo(mundo):
    mundo.comprar()
    mundo.now = START + timedelta(hours=4)
    mundo.ciclo(3)
    assert mundo.posiciones()[0]["reason"] == "tiempo"


def test_el_stop_sube_y_el_respaldo_lo_sigue(mundo):
    p = mundo.comprar(strategy=CRUCE)
    antes = float(mundo.esperando()[0]["stop_price"])
    mundo.alpaca.prices["SOL/USD"] = 130.0
    mundo.market.highs = [Candle(mundo.now, 130.0, 1.0)]
    mundo.ciclo(4)
    ahora = mundo.posiciones()[0]
    assert ahora["stop"] == pytest.approx(130 - 8) and ahora["stop"] > p["stop"]
    (respaldo,) = mundo.esperando()  # uno solo: el viejo se retiró
    assert float(respaldo["stop_price"]) > antes


@pytest.mark.parametrize("momento", ["antes", "despues"])
def test_se_corta_la_luz_al_comprar(mundo, momento, monkeypatch):
    """Justo antes o justo después de que Alpaca reciba la orden: al volver, hay UNA compra y está en el libro."""
    original = AlpacaBroker.market

    def corte(self, *args):
        if momento == "despues":
            original(self, *args)
        raise Corte

    monkeypatch.setattr(AlpacaBroker, "market", corte)
    mundo.senal("SOL/USD")
    with pytest.raises(Corte):
        mundo.ciclo()
    mundo.apagar()
    monkeypatch.setattr(AlpacaBroker, "market", original)
    mundo.encender()
    mundo.ciclo(4)
    assert len(mundo.ordenes("buy")) == 1
    (p,) = mundo.posiciones()
    assert p["status"] == "abierta" and p["qty"] == pytest.approx(float(mundo.ordenes("buy")[0]["qty"]))


@pytest.mark.parametrize("momento", ["antes", "despues"])
def test_se_corta_la_luz_al_vender(mundo, momento, monkeypatch):
    p = mundo.comprar()
    original = AlpacaBroker.market

    def corte(self, *args):
        if momento == "despues":
            original(self, *args)
        raise Corte

    monkeypatch.setattr(AlpacaBroker, "market", corte)
    mundo.now = START + timedelta(hours=4)
    with pytest.raises(Corte):
        mundo.ciclo(5)
    mundo.apagar()
    monkeypatch.setattr(AlpacaBroker, "market", original)
    mundo.encender()
    mundo.ciclo(4)
    assert len(mundo.ordenes("sell")) == 1
    assert mundo.posiciones()[0]["status"] == "cerrada"
    assert mundo.alpaca.held.get("SOL/USD", 0) < p["qty"] * 0.01


def test_se_corta_internet_justo_al_comprar(mundo):
    """Alpaca recibió la orden pero la respuesta nunca llegó: no hay que comprar de nuevo."""
    mundo.alpaca.fail("POST", "/v2/orders", status=0, when="despues")
    mundo.comprar()
    assert len(mundo.ordenes("buy")) == 1


def test_una_senal_vieja_no_se_compra(mundo):
    """La orden no salió por falta de internet y volvió 10 minutos después: ese precio ya no existe."""
    mundo.alpaca.fail("POST", "/v2/orders", status=0, times=99)
    mundo.senal("SOL/USD")
    mundo.ciclo(2)
    mundo.alpaca.faults.clear()
    mundo.now += timedelta(minutes=10)
    mundo.ciclo(2)
    assert mundo.ordenes("buy") == [] and mundo.posiciones()[0]["status"] == "cancelada"


def test_un_error_no_significa_cerrada(mundo):
    mundo.comprar()
    for metodo, ruta in (("GET", "/v2/positions"), ("GET", "/v2/orders"), ("GET", "/v1beta3")):
        mundo.alpaca.fail(metodo, ruta, status=500, times=10_000)
    mundo.ciclo(80, segundos=30)  # 40 minutos con Alpaca caído
    assert mundo.posiciones()[0]["status"] == "abierta"
    mundo.alpaca.faults.clear()
    mundo.ciclo(80, segundos=30)
    assert mundo.posiciones()[0]["status"] == "abierta"
    assert len(mundo.ordenes("buy")) == 1 and mundo.ordenes("sell") == []


def test_venta_rechazada_insiste(mundo):
    mundo.comprar()
    mundo.now = START + timedelta(hours=4)
    mundo.alpaca.fail("POST", "/v2/orders", status=403, message="cuenta restringida", times=3)
    mundo.ciclo(2)
    assert mundo.posiciones()[0]["status"] == "vendiendo"  # no la da por cerrada
    mundo.ciclo(40)
    assert mundo.posiciones()[0]["status"] == "cerrada"
    rechazos = mundo.store.rows("SELECT * FROM orders WHERE status = 'rechazada'")
    assert len(rechazos) == 3  # insiste, pero sin bombardear


def test_compra_rechazada(mundo):
    mundo.alpaca.fail("POST", "/v2/orders", status=403, message="insufficient balance")
    mundo.senal("SOL/USD")
    mundo.ciclo(5)
    assert mundo.posiciones()[0]["status"] == "cancelada" and mundo.ordenes("buy") == []


def test_dos_estrategias_en_la_misma_moneda(mundo):
    """Alpaca no deja comprar con un stop esperando: hay que retirarlo, comprar y volver a ponerlo."""
    mundo.comprar(strategy=CRUCE)
    mundo.now = START + timedelta(minutes=15)
    mundo.comprar(strategy=REBOTE)
    mundo.ciclo(3)
    assert len(mundo.posiciones(status="abierta")) == 2
    assert len(mundo.esperando()) == 2  # cada una con su respaldo
    assert mundo.store.rows("SELECT * FROM orders WHERE status = 'rechazada'") == []
    # y cuando una vende, la otra conserva lo suyo y su respaldo
    mundo.now = START + timedelta(hours=4, minutes=15)
    mundo.ciclo(4)
    (queda,) = mundo.posiciones(status="abierta")
    assert queda["strategy"] == CRUCE.key
    assert mundo.alpaca.held["SOL/USD"] == pytest.approx(queda["qty"], rel=0.006)
    assert len(mundo.esperando()) == 1
    assert mundo.store.rows("SELECT * FROM orders WHERE status = 'rechazada'") == []


def test_salta_el_respaldo_con_el_bot_apagado(mundo):
    p = mundo.comprar()
    mundo.apagar()
    mundo.alpaca.set_price("SOL/USD", 94.0)
    mundo.encender()
    mundo.now += timedelta(hours=1)
    mundo.ciclo(3)
    (cerrada,) = mundo.posiciones()
    assert cerrada["status"] == "cerrada" and cerrada["reason"] == "paracaidas"
    assert cerrada["exit"] == pytest.approx(94.0) and cerrada["pnl"] < 0
    assert mundo.ordenes("sell") == [] and mundo.alpaca.held.get("SOL/USD", 0) < p["qty"] * 0.01


def test_alguien_vende_desde_la_web_de_alpaca(mundo):
    mundo.comprar()
    for o in mundo.esperando():
        o["status"] = "canceled"
    mundo.alpaca.held.clear()
    mundo.ciclo(30, segundos=30)
    (p,) = mundo.posiciones()
    assert p["status"] == "cerrada" and p["reason"] == "afuera"


def test_respaldo_ajeno_que_salta_al_mismo_tiempo(mundo):
    """Dos estrategias con ETH: salta el respaldo de una mientras la otra vende. Ninguna deja moneda olvidada."""
    mundo.senal("ETH/USD", CRUCE, atr=10)
    mundo.comprar("ETH/USD", REBOTE)
    respaldos = {o["client_order_id"] for o in mundo.esperando()}
    mundo.engine.broker.open_orders = lambda: respaldos  # la lista de órdenes llega atrasada
    mundo.alpaca.set_price("ETH/USD", 1935.0)  # salta el respaldo de CRUCE; REBOTE todavía no llegó a su stop
    mundo.now = START + timedelta(hours=4)  # pero a REBOTE se le vence el tiempo en este mismo ciclo
    mundo.ciclo(2)
    del mundo.engine.broker.open_orders
    mundo.ciclo(4)
    assert {p["reason"] for p in mundo.posiciones()} == {"paracaidas", "tiempo"}
    assert mundo.alpaca.held.get("ETH/USD", 0) < 0.02


def test_lo_que_no_compro_el_bot_no_se_toca(mundo):
    mundo.alpaca.held["SOL/USD"] = 7.0
    mundo.comprar()
    mundo.now = START + timedelta(hours=4)
    mundo.ciclo(4)
    assert mundo.alpaca.held["SOL/USD"] == pytest.approx(7.0, abs=0.06)


def test_compra_a_medias(mundo):
    mundo.alpaca.partial = 0.4
    mundo.senal("SOL/USD")
    mundo.ciclo(33)  # a los cinco minutos cancela lo que falta
    (p,) = mundo.posiciones()
    assert p["status"] == "abierta" and p["cost"] == pytest.approx(800, rel=1e-2)  # se queda con lo que consiguió


def test_venta_a_medias(mundo):
    p = mundo.comprar()
    mundo.now, mundo.alpaca.partial = START + timedelta(hours=4), 0.4
    mundo.ciclo(130, segundos=30)  # vende 40%, a los cinco minutos cancela el resto, vuelve a vender...
    assert mundo.posiciones()[0]["status"] == "cerrada"
    assert mundo.alpaca.held.get("SOL/USD", 0) < p["qty"] * 0.011


def test_espera_a_un_alpaca_lento(mundo):
    """El simulador de Alpaca puede tardar minutos. Cancelar y mandar otra orden la pondría al final de la fila."""
    mundo.alpaca.partial = 0
    mundo.senal("SOL/USD")
    mundo.ciclo(24)  # cuatro minutos
    assert mundo.posiciones()[0]["status"] == "comprando"
    mundo.alpaca.finish()
    mundo.ciclo(2)
    (p,) = mundo.posiciones(status="abierta")
    mundo.alpaca.partial = 0
    mundo.alpaca.set_price("SOL/USD", p["stop"] * 0.999)
    mundo.ciclo(24)
    assert mundo.posiciones()[0]["status"] == "vendiendo"
    mundo.alpaca.finish()
    mundo.ciclo(2)
    assert mundo.posiciones()[0]["status"] == "cerrada" and mundo.alpaca.held == {}
    assert len(mundo.ordenes("buy")) == len(mundo.ordenes("sell")) == 1


def test_una_compra_que_no_sale_se_abandona(mundo):
    mundo.alpaca.partial = 0
    mundo.senal("SOL/USD")
    mundo.ciclo(33)  # cinco minutos y medio
    assert mundo.posiciones()[0]["status"] == "cancelada" and mundo.esperando() == []


@pytest.mark.parametrize("primero", ["vende", "compra"])
def test_no_cruza_sus_propias_ordenes(mundo, primero):
    """Una estrategia compra lo que otra está vendiendo. Alpaca rechazaría la segunda orden, así que espera su turno."""
    stop = mundo.comprar("SOL/USD", REBOTE)["stop"]
    mundo.alpaca.partial = 0
    if primero == "vende":
        mundo.now = START + timedelta(minutes=119)
        mundo.alpaca.set_price("SOL/USD", stop * 0.999)
        mundo.ciclo(3)
    mundo.now = START + timedelta(hours=2)
    mundo.senal("SOL/USD", CRUCE)
    mundo.ciclo(3)
    if primero == "compra":
        mundo.alpaca.set_price("SOL/USD", stop * 0.999)
        mundo.ciclo(3)
    assert len([o for o in mundo.esperando() if o["type"] == "market"]) == 1
    mundo.alpaca.finish()
    mundo.ciclo(4)
    assert mundo.posiciones(strategy=REBOTE.key)[0]["status"] == "cerrada"
    assert mundo.posiciones(strategy=CRUCE.key)[0]["status"] == "abierta"
    assert not any("rechazó" in t for t in mundo.dicho())


def test_reiniciar_no_repite_la_senal(mundo):
    mundo.comprar()
    mundo.apagar()
    mundo.encender()
    mundo.ciclo(5)
    assert len(mundo.ordenes("buy")) == 1


def test_freno_total(mundo):
    mundo.senal("ETH/USD", CRUCE)
    mundo.comprar("SOL/USD")
    assert len(mundo.posiciones(status="abierta")) == 2
    mundo.store.insert("commands", at=iso(mundo.now), name="cerrar_todo")
    mundo.ciclo(4)
    assert {p["status"] for p in mundo.posiciones()} == {"cerrada"} and mundo.esperando() == []
    mundo.now = START + timedelta(minutes=15)
    mundo.senal("SOL/USD")
    mundo.ciclo(3)
    assert len(mundo.posiciones()) == 2  # en pausa no compra
    mundo.now = START + timedelta(minutes=30)
    mundo.store.insert("commands", at=iso(mundo.now), name="reanudar")
    mundo.comprar("SOL/USD")
    mundo.store.insert("commands", at=iso(mundo.now - timedelta(hours=1)), name="cerrar_todo")
    mundo.ciclo(3)  # un botón apretado hace una hora, con el bot apagado, no se cumple de golpe al prenderlo
    assert len(mundo.posiciones(status="abierta")) == 1


def test_no_compra_con_diferencia_de_precios_alta(mundo):
    mundo.alpaca.spread = 0.02
    mundo.senal("SOL/USD")
    mundo.ciclo(3)
    assert mundo.posiciones() == []
    assert "diferencia entre compra y venta" in mundo.store.rows("SELECT text FROM events")[-1]["text"]


def test_precio_viejo_no_sirve(mundo):
    mundo.comprar()
    mundo.alpaca.prices["SOL/USD"] = 50.0
    for _ in range(5):  # Alpaca devuelve un precio de hace una hora
        mundo.alpaca.quote_time = iso(mundo.now - timedelta(hours=1))
        mundo.engine.tick()
        mundo.now += timedelta(seconds=10)
    assert mundo.posiciones()[0]["status"] == "abierta"


def test_una_cotizacion_rota_no_dispara_el_stop(mundo):
    p = mundo.comprar()  # compró a 100, con el stop en 96
    mundo.alpaca.prices["SOL/USD"], mundo.alpaca.spread = 95.0, 0.10  # el de compra se fue a 90; el de venta sigue cerca de 100
    mundo.ciclo(4)
    assert mundo.posiciones(status="abierta") and p["stop"] > 95
    mundo.alpaca.prices["SOL/USD"] = 90.0  # ahora sí se desplomó: hasta el precio de venta está debajo del stop
    mundo.ciclo(4)
    assert mundo.posiciones(status="cerrada")[0]["reason"] == "stop"


def test_orden_de_prueba(mundo):
    mundo.store.insert("commands", at=iso(mundo.now), name="probar")
    mundo.ciclo(12)
    (p,) = mundo.posiciones()
    assert p["strategy"] == "prueba" and p["status"] == "cerrada" and p["cost"] == pytest.approx(25, rel=0.01)


def test_conexion_colgada_no_frena_el_bot(mundo, monkeypatch):
    llamadas = []
    monkeypatch.setattr(broker_alpaca.requests.Session, "request", lambda self, *a, **k: llamadas.append(k.get("timeout")) or 1 / 0)
    with pytest.raises(ZeroDivisionError):
        mundo.engine.broker.account()
    assert llamadas == [(5, 15)]


@pytest.mark.parametrize("semilla", range(6))
def test_caos(tmp_path, semilla):
    """Miles de ciclos con fallas, cortes de luz y precios al azar. Al final, el libro y la cuenta dicen lo mismo."""
    azar = random.Random(semilla)
    # Una bolsa que abre dos horas y cierra una, todo el tiempo: así cada cosa llega a pasar justo al abrir o al cerrar
    ruedas = [START.replace(minute=30, second=0) + timedelta(hours=3 * i) for i in range(40)]
    m = Mundo(tmp_path / "libro.db", [(iso(a), iso(a + timedelta(hours=2))) for a in ruedas], fee_in_asset=semilla % 2 == 0)
    enviar = AlpacaBroker.market, AlpacaBroker.stop_limit
    vela = last_close(START, "15min")
    for _ in range(24 * 4 * 2):  # señales al azar para los próximos dos días
        if azar.random() < 0.5:
            m.plan[REBOTE.key, vela] = [Signal(s, m.alpaca.prices[s] * 0.01) for s in azar.sample(SYMBOLS, azar.randint(1, 3))]
        if vela.hour % 2 == 0 and vela.minute == 0 and azar.random() < 0.7:
            m.plan[CRUCE.key, vela] = [Signal(azar.choice(SYMBOLS), 1.0)]
        vela += timedelta(minutes=15)
    for rueda in m.exchange.sessions.days:
        for hora in rueda.starts()[1:]:
            m.plan[CIERRE.key, hora] = [Signal(s, 0.0, 0.2) for s in ("SPY", "SMH") if azar.random() < 0.4]
            m.plan[NOCHE.key, hora] = [Signal("IBIT", 0.0, 0.5)] if azar.random() < 0.4 else []
            m.leave.update((s, hora) for s in ("SPY", "SMH", "IBIT") if azar.random() < 0.3)

    def quizas_cortar(funcion):
        def envuelta(self, *args):
            suerte = azar.random()
            if suerte < 0.06:
                raise Corte
            funcion(self, *args)
            if suerte > 0.94:
                raise Corte

        return envuelta

    rutas = [("POST", "/v2/orders"), ("GET", "/v2/orders"), ("GET", "/v2/positions"), ("DELETE", "/v2/orders"), ("GET", "/v1beta3"), ("GET", "/v2/stocks")]
    AlpacaBroker.market, AlpacaBroker.stop_limit = map(quizas_cortar, enviar)
    cortes = 0
    try:
        for _ in range(900):
            if azar.random() < 0.06:
                m.alpaca.fail(*azar.choice(rutas), status=azar.choice([0, 500, 403, 503]), when=azar.choice(["antes", "despues"]), times=azar.randint(1, 4))
            for s in m.alpaca.prices:
                m.alpaca.set_price(s, m.alpaca.prices[s] * (1 + azar.gauss(0, 0.006)))
            m.alpaca.partial = azar.choice([1, 1, 1, 0.5, 0.0])
            try:
                m.ciclo(segundos=azar.choice([2, 10, 10, 60, 400]))
            except Corte:
                cortes += 1
                m.apagar()
                m.encender()
        AlpacaBroker.market, AlpacaBroker.stop_limit = enviar
        m.alpaca.faults.clear()
        m.alpaca.partial = 1
        m.plan.clear()
        m.ciclo(40, segundos=40)
        m.now = m.exchange.sessions.next_open(m.now) + timedelta(seconds=5)  # lo que esperaba a que abra la bolsa, que se venda
        m.ciclo(10)
        libro = {r["client_id"]: r for r in m.store.rows("SELECT * FROM orders")}
        cerradas = m.posiciones(status="cerrada")
        assert cortes >= 3 and all(sum(p["strategy"] == s.key for p in cerradas) >= 2 for s in (REBOTE, CIERRE, NOCHE))
        assert set(m.alpaca.orders) <= set(libro)  # ninguna orden huérfana en Alpaca
        for i, o in m.alpaca.orders.items():
            assert libro[i]["filled_qty"] == pytest.approx(float(o["filled_qty"]), abs=1e-9)
        assert not m.posiciones(reason="afuera")  # acá nadie vende por afuera: si lo cree, está contando mal
        senales = [(p["strategy"], p["symbol"], p["signal_at"]) for p in m.posiciones()]
        assert len(senales) == len(set(senales))  # ninguna señal comprada dos veces
        for s in m.alpaca.prices:  # la cuenta tiene exactamente lo que dice el libro (salvo el vuelto de las comisiones)
            en_libro = sum(p["qty"] for p in m.posiciones(status="abierta", symbol=s))
            movido = sum(p["qty"] for p in m.posiciones(symbol=s))
            assert abs(m.alpaca.held.get(s, 0) - en_libro) <= 0.011 * movido + 1e-6
        assert all(p["status"] in ("abierta", "cerrada", "cancelada") for p in m.posiciones())
        assert len(m.esperando()) == sum(map(con_respaldo, m.posiciones(status="abierta")))  # cada una tiene su stop de respaldo
    finally:
        AlpacaBroker.market, AlpacaBroker.stop_limit = enviar
        m.cerrar()
