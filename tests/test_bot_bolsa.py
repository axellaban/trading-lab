"""El bot y la bolsa: qué hace cuando abre, cuando cierra y mientras está cerrada."""

from __future__ import annotations

from datetime import timedelta

import pytest

from lab.store import iso

from .mundo import CIERRE, NOCHE, REBOTE, Mundo

# Jueves y viernes normales, y un lunes que cierra a las 13:00 de Nueva York (18:00 UTC)
DIAS = [("2026-01-01T14:30:00Z", "2026-01-01T21:00:00Z"), ("2026-01-02T14:30:00Z", "2026-01-02T21:00:00Z"), ("2026-01-05T14:30:00Z", "2026-01-05T18:00:00Z")]
ULTIMA = "01-01 20:55:08"  # la última decisión del jueves


@pytest.fixture
def mundo(tmp_path):
    m = Mundo(tmp_path / "libro.db", DIAS)
    m.ir_a(ULTIMA)
    yield m
    m.cerrar()


def ventas(m: Mundo, symbol: str) -> list[dict]:
    return [o for o in m.ordenes("sell") if o["symbol"] == symbol]


def test_compra_al_cierre_y_vende_cuando_lo_dice_su_regla(mundo):
    p = mundo.comprar("SPY", CIERRE)
    assert p["cost"] == pytest.approx(2000, rel=1e-3) and p["stop"] == pytest.approx(p["entry"] * 0.85)
    assert p["deadline"] == "2026-01-05T17:55:00Z"  # dos ruedas después, cinco minutos antes de un cierre temprano
    (respaldo,) = mundo.esperando()
    assert (respaldo["qty"], respaldo["time_in_force"]) == ("2.0", "gtc")  # tiene 2,85 acciones: solo acepta enteras
    assert float(respaldo["limit_price"]) < float(respaldo["stop_price"]) * 0.75  # con tal de vender, acepta un salto grande

    mundo.leave.add(("SPY", mundo.exchange.sessions.days[1].last_call))
    mundo.alpaca.prices["SPY"] = 707.0
    mundo.ir_a("01-02 20:54:50")
    mundo.ciclo(1)
    assert mundo.posiciones()[0]["status"] == "abierta"
    mundo.ciclo(4)
    (cerrada,) = mundo.posiciones(status="cerrada")
    assert cerrada["reason"] == "señal" and mundo.alpaca.held == {} and mundo.esperando() == []
    assert cerrada["pnl"] == pytest.approx(p["qty"] * (cerrada["exit"] - p["entry"]))  # en los ETF no hay comisión
    assert "se cumplió su regla de venta" in mundo.dicho()[-1]


def test_vende_apenas_abre_y_ni_un_segundo_antes(mundo):
    p = mundo.comprar("IBIT", NOCHE, size=0.5)
    assert p["deadline"] == "2026-01-02T14:30:00Z"
    mundo.ir_a("01-02 14:29:45")
    mundo.ciclo(1, segundos=16)
    assert ventas(mundo, "IBIT") == []
    mundo.alpaca.prices["IBIT"] = 31.5
    mundo.ciclo(2)
    (cerrada,) = mundo.posiciones()
    assert cerrada["reason"] == "tiempo" and cerrada["exit"] == pytest.approx(31.5 * 0.9995)
    assert mundo.store.one("SELECT created_at FROM orders WHERE kind = 'venta'")["created_at"] == "2026-01-02T14:30:01Z"


def test_no_compra_cuando_la_bolsa_esta_por_cerrar(mundo):
    """La orden quedaría esperando toda la noche y se ejecutaría a cualquier precio."""
    mundo.senal("SPY", CIERRE)
    mundo.ir_a("01-01 20:59:40")
    mundo.ciclo(2)
    assert mundo.posiciones() == [] and "la bolsa ya está cerrando" in mundo.dicho()[-1]


def test_las_senales_de_ayer_no_sirven_hoy(mundo):
    mundo.senal("SPY", CIERRE)
    mundo.ir_a("01-02 14:30:05")
    mundo.ciclo(5)
    assert mundo.posiciones() == []


def test_freno_total_con_la_bolsa_cerrada(mundo):
    mundo.ir_a("01-01 20:45:08")
    mundo.comprar("SOL/USD", REBOTE)
    mundo.ir_a(ULTIMA)
    mundo.comprar("SPY", CIERRE)
    mundo.ir_a("01-01 23:00:00")
    mundo.store.insert("commands", at=iso(mundo.now), name="cerrar_todo")
    mundo.ciclo(4)
    estados = {p["symbol"]: p["status"] for p in mundo.posiciones()}
    assert estados == {"SPY": "vendiendo", "SOL/USD": "cerrada"}  # las monedas se venden ya; el ETF espera
    assert ventas(mundo, "SPY") == [] and len(mundo.esperando()) == 1  # y mientras tanto conserva su respaldo
    assert "La bolsa está cerrada: vendo SPY apenas abra." in mundo.dicho()
    assert mundo.engine.tick() is False  # no hace falta mirar cada dos segundos toda la noche
    mundo.ir_a("01-02 14:30:02")
    mundo.ciclo(3)
    assert {p["reason"] for p in mundo.posiciones()} == {"manual"} and mundo.alpaca.held == {} and mundo.esperando() == []


def test_abre_con_un_salto_enorme(mundo):
    """De noche ningún stop funciona. Al abrir, el respaldo vende lo suyo y el bot, la fracción que queda."""
    p = mundo.comprar("SPY", CIERRE)
    mundo.apagar()
    mundo.alpaca.set_time("2026-01-02T02:00:00Z")
    mundo.alpaca.set_price("SPY", 560.0)  # 20% abajo, con la bolsa cerrada: no se dispara nada
    assert mundo.alpaca.held["SPY"] == pytest.approx(p["qty"])
    mundo.alpaca.set_time("2026-01-02T14:30:00Z")
    assert mundo.alpaca.held["SPY"] == pytest.approx(p["qty"] - 2)  # Alpaca vendió las enteras con el bot apagado
    mundo.encender()
    mundo.ir_a("01-02 14:40:00")
    mundo.ciclo(3)
    (cerrada,) = mundo.posiciones()
    assert cerrada["reason"] == "paracaidas" and mundo.alpaca.held == {}
    assert cerrada["pnl"] == pytest.approx(p["qty"] * (560 - p["entry"]), rel=1e-3)


def test_menos_de_una_accion_no_lleva_respaldo(mundo):
    p = mundo.comprar("SPY", CIERRE, size=0.05)
    mundo.ciclo(20)
    assert p["qty"] < 1 and mundo.esperando() == []
    assert not mundo.store.rows("SELECT * FROM orders WHERE kind = 'paracaidas'")  # ni lo intenta: Alpaca lo rechazaría siempre
    mundo.alpaca.prices["SPY"] = 590.0  # igual lo cuida el bot
    mundo.ir_a("01-02 15:00:00")
    mundo.ciclo(3)
    assert mundo.posiciones()[0]["reason"] == "stop"


def test_cierra_antes_de_terminar_de_vender(mundo):
    p = mundo.comprar("SMH", CIERRE)
    mundo.leave.add(("SMH", mundo.exchange.sessions.days[1].last_call))
    mundo.ir_a("01-02 20:55:08")
    mundo.alpaca.partial = 0.4
    mundo.ciclo(3, segundos=100)  # 40%, cancela el resto, 40% de lo que queda...
    mundo.ir_a("01-02 21:00:01")
    mundo.ciclo(20, segundos=1800)
    (a_medias,) = mundo.posiciones()
    assert a_medias["status"] == "vendiendo" and 0 < mundo.alpaca.held["SMH"] < p["qty"]
    intentos = len(ventas(mundo, "SMH"))
    mundo.alpaca.partial = 1
    mundo.ir_a("01-05 14:30:01")
    mundo.ciclo(3)
    (cerrada,) = mundo.posiciones()
    assert cerrada["reason"] == "señal" and mundo.alpaca.held == {} and len(ventas(mundo, "SMH")) == intentos + 1
    assert sum(float(o["filled_qty"]) for o in ventas(mundo, "SMH")) == pytest.approx(p["qty"])


def test_la_venta_termina_justo_cuando_cierra(mundo):
    """Se ejecutó un segundo antes del cierre y el bot se entera después: la anota ahí, no al otro día."""
    mundo.comprar("SPY", CIERRE)
    mundo.leave.add(("SPY", mundo.exchange.sessions.days[1].last_call))
    mundo.ir_a("01-02 20:59:55")
    mundo.ciclo(1, segundos=10)
    assert mundo.alpaca.held == {} and mundo.posiciones()[0]["status"] == "vendiendo"
    mundo.ciclo(1)
    (cerrada,) = mundo.posiciones()
    assert (cerrada["reason"], cerrada["closed_at"]) == ("señal", "2026-01-02T21:00:05Z")


def test_la_cotizacion_de_iex_rota_no_dispara_nada(mundo):
    mundo.comprar("SPY", CIERRE)
    mundo.alpaca.wide.add("SPY")
    mundo.ir_a("01-02 15:00:00")
    mundo.ciclo(5)
    assert mundo.posiciones()[0]["status"] == "abierta"


def test_sin_poder_mirar_la_bolsa_no_se_toca_nada(mundo):
    """En la orden de prueba y en modo simulado el bot no ve la bolsa: no puede decidir por los ETF."""
    mundo.comprar("IBIT", NOCHE)
    mundo.apagar()
    mundo.encender(strategies=(REBOTE,), bolsa=False)
    mundo.ir_a("01-02 15:00:00")  # el plazo ya venció
    mundo.ciclo(5)
    assert mundo.posiciones()[0]["status"] == "abierta" and ventas(mundo, "IBIT") == []
    mundo.apagar()
    mundo.encender()
    mundo.ciclo(3)
    assert mundo.posiciones()[0]["reason"] == "tiempo"


def test_si_falla_la_bolsa_las_monedas_siguen(mundo):
    mundo.ir_a("01-01 15:00:10")
    mundo.senal("SOL/USD", REBOTE)
    mundo.comprar("SPY", CIERRE)
    mundo.alpaca.fail("GET", "/v2/stocks", status=500, times=10_000)
    mundo.alpaca.prices["SOL/USD"] = 90.0
    mundo.ciclo(4)
    estados = {p["symbol"]: p["status"] for p in mundo.posiciones()}
    assert estados == {"SPY": "abierta", "SOL/USD": "cerrada"}
    assert any("los precios de la bolsa" in t for t in mundo.dicho())


def test_el_valor_de_noche_usa_el_ultimo_precio(mundo):
    p = mundo.comprar("SPY", CIERRE)
    mundo.alpaca.prices["SPY"] = 714.0
    mundo.engine._quotes_saved = 0  # guarda los precios cada dos segundos de verdad, y acá no llegan a pasar
    mundo.ciclo(1)
    mundo.ir_a("01-01 23:30:00")
    mundo.ciclo(1)
    esperado = 10_000 + p["qty"] * (714 * 0.9995 - p["entry"])
    assert mundo.engine.value(CIERRE.key) == pytest.approx(esperado)
    mundo.apagar()
    mundo.encender()  # y se acuerda aunque se reinicie de noche
    assert mundo.engine.value(CIERRE.key) == pytest.approx(esperado)
    foto = mundo.store.one("SELECT value FROM equity WHERE strategy = ? ORDER BY at DESC", CIERRE.key)
    assert foto["value"] == pytest.approx(esperado)


@pytest.mark.parametrize("antes", [True, False], ids=["antes", "despues"])
def test_se_corta_la_luz_al_vender_un_etf(mundo, antes, monkeypatch):
    from lab.broker_alpaca import AlpacaBroker

    from .mundo import Corte

    p = mundo.comprar("SPY", CIERRE)
    original = AlpacaBroker.market

    def corte(self, *args):
        if not antes:
            original(self, *args)
        raise Corte

    monkeypatch.setattr(AlpacaBroker, "market", corte)
    mundo.leave.add(("SPY", mundo.exchange.sessions.days[1].last_call))
    mundo.ir_a("01-02 20:55:08")
    with pytest.raises(Corte):
        mundo.ciclo(5)
    mundo.apagar()
    monkeypatch.setattr(AlpacaBroker, "market", original)
    mundo.encender()
    mundo.now += timedelta(minutes=2)
    mundo.ciclo(4)
    (cerrada,) = mundo.posiciones()
    assert cerrada["status"] == "cerrada" and cerrada["reason"] == "señal"
    assert mundo.alpaca.held == {} and sum(float(o["filled_qty"]) for o in ventas(mundo, "SPY")) == pytest.approx(p["qty"])
