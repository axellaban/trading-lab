"""El tablero: que cada página se vea, que los números sean los del libro y que los botones dejen su pedido."""

from __future__ import annotations

import json
import shutil
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from lab import runner, strategies
from lab.bootstrap import COMMAND
from lab.config import RESULTS, ROOT, is_etf, load_config
from lab.panel import data, estrategias, examenes, laboratorio
from lab.store import Store, iso, utcnow
from lab.strategies import BY_KEY, STRATEGIES
from lab.text import num, pct

from . import pide_bolsa

END = datetime(2026, 10, 21, 12, tzinfo=timezone.utc)  # un momento con compras abiertas de cripto y de ETF, y la bolsa cerrada


@pytest.fixture(scope="module")
def historia(tmp_path_factory):
    pide_bolsa()
    path = tmp_path_factory.mktemp("libro") / "demo.db"
    runner.run_replay(load_config(), path, days=30, end=END).close()
    return path


@pytest.fixture
def libros(tmp_path, monkeypatch):
    """Una carpeta de datos vacía, para que las pruebas no toquen la de verdad."""
    for mode in list(runner.DATABASES):
        monkeypatch.setitem(runner.DATABASES, mode, tmp_path / f"{mode}.db")
    data.curves.clear()
    return runner.DATABASES


@pytest.fixture
def demo(historia, libros):
    shutil.copy(historia, libros["demo"])
    return libros["demo"]


@pytest.fixture
def prendido(historia, libros):
    """El mismo libro, pero como si el bot estuviera andando ahora."""
    shutil.copy(historia, libros["paper"])
    store = Store(libros["paper"])
    store.set("latido", iso(utcnow()))
    store.set("prendido", "1")
    store.close()
    return libros["paper"]


def abrir(page: str, mode: str = "demo") -> AppTest:
    def app(page, mode):
        import importlib

        import streamlit as st

        st.session_state["mode"] = mode
        importlib.import_module(f"lab.panel.{page}").page()

    at = AppTest.from_function(app, args=(page, mode), default_timeout=60).run()
    assert not at.exception, at.exception[0].value
    return at


def numeros(at: AppTest) -> dict[str, str]:
    return {m.label: m.value for m in at.metric}


def test_un_libro_vacio_no_tapa_la_demo(libros):
    """`revisar` crea el libro de Alpaca antes de que haya algo para mostrar."""
    libros["simulado"].touch()
    store = Store(libros["paper"])
    assert data.modes() == []
    store.log(utcnow(), "info", "Bot encendido.")
    store.close()
    assert data.modes() == ["paper"]


def test_sin_libros_ofrece_la_demo(libros):
    at = AppTest.from_file(str(ROOT / "tablero.py"), default_timeout=60).run()
    assert not at.exception
    assert [b.label for b in at.button] == ["Crear la demo"]


def test_la_demo_anda_sin_los_precios_de_bolsa(libros, monkeypatch):
    """Así queda recién bajado de GitHub: juegan las de cripto, el tablero avisa por qué faltan las otras y nada se rompe."""
    monkeypatch.setattr(runner, "available", lambda cfg: cfg.symbols)
    runner.run_replay(load_config(), libros["demo"], days=30, end=END).close()
    at = abrir("vivo")
    cuentas = tablas_de_cuentas(at)[0].set_index("Estrategia")
    assert {s.name for s in STRATEGIES if s.market == "bolsa"} == set(cuentas.index[cuentas["Ahora"] == "Sin precios"])
    assert cuentas["Oper."].sum() > 0 and any("no vienen en el repositorio" in c.value for c in at.caption)
    for page in ("estrategias", "examenes", "laboratorio", "bitacora"):
        abrir(page)


def test_los_numeros_son_los_del_libro(demo):
    store, cfg = Store(demo), load_config()
    abiertas = store.live()
    assert len(abiertas) >= 3 and {is_etf(p["symbol"]) for p in abiertas} == {True, False}
    bid = {r["symbol"]: r["bid"] for r in store.rows("SELECT symbol, bid FROM quotes")}
    ganado = store.one("SELECT SUM(pnl) AS n FROM positions WHERE status = 'cerrada'")["n"]
    for p in abiertas:
        comision = 0 if is_etf(p["symbol"]) else cfg.fee  # sale de la moneda; los ETF no pagan
        ganado += p["qty"] * (1 - comision) * bid[p["symbol"]] * (1 - comision) - p["cost"]
    invertido = sum(p["cost"] for p in abiertas)
    store.close()
    vistos = numeros(abrir("vivo"))
    assert vistos["Resultado total"] == f"{num(ganado, sign=True)} USD"
    assert vistos["Invertido ahora"] == f"{num(invertido)} USD"


def test_cada_estrategia_se_puede_ver(demo):
    at = abrir("estrategias")
    assert at.selectbox[0].value.emas  # abre en una de medias móviles
    for i, s in enumerate(STRATEGIES):
        at.selectbox[0].select_index(i).run()
        assert not at.exception, (s.key, at.exception[0].value)
        assert s.idea in [m.value for m in at.markdown]
        assert estrategias.record(s) in [c.value for c in at.caption]
    assert estrategias.record(BY_KEY["zona_ruido"]) == "En sus exámenes: +34,2% (ene 2024 a jun 2025) y +12,4% (jul 2025 a dic 2026)."
    assert estrategias.record(replace(BY_KEY["zona_ruido"], key="nueva")) == ""  # todavía no rindió


@pytest.mark.parametrize("clave", [s.key for s in STRATEGIES if s.session])
def test_cada_etf_se_puede_graficar_en_cada_periodo(demo, clave):
    at = abrir("estrategias")
    at.selectbox[0].select(BY_KEY[clave]).run()
    for activo in at.selectbox[1].options:
        at.selectbox[1].select(activo.split(" · ")[0]).run()
        for dias in estrategias.ZOOMS["bolsa"]:
            at.selectbox[2].select(dias).run()
            assert not at.exception, (activo, dias, at.exception[0].value)
            assert at.get("plotly_chart"), (activo, dias)


def test_las_reglas_escritas_son_las_que_usa_el_bot(demo):
    """La página describe las reglas con precios de relleno: tienen que ser las mismas que el bot evaluó de verdad."""
    with data.ledger("demo") as db:
        for s in STRATEGIES:
            usadas, _ = data.watch(db, s.key)
            escritas = estrategias.conditions(s)[0]
            for fila in usadas.itertuples():
                assert [c["que"] for c in fila.checks] == [c.label for c in escritas.get(fila.Activo, escritas.get(""))]


def test_las_marcas_van_a_la_altura_de_lo_que_se_ve():
    """En Zona de ruido se mira QQQ y se compra SQQQ: la compra se marca al precio que tenía QQQ en ese momento."""
    horas = pd.date_range("2026-10-20 14:00", periods=4, freq="30min", tz="UTC")
    qqq = pd.Series([600.0, 598.0, 596.0, 594.0], index=horas)
    operacion = {"symbol": "SQQQ", "opened_at": horas[1], "closed_at": horas[3] + pd.Timedelta(minutes=2), "entry": 40.0, "exit": 41.0, "pnl": 5.0, "retorno": 0.025}
    nada = pd.DataFrame()
    en_qqq = estrategias.marks_of(pd.DataFrame([operacion]), nada, horas[0], qqq)
    assert list(en_qqq["y"]) == [598.0, 594.0] and list(en_qqq["kind"]) == ["baja", "gana"]
    assert list(en_qqq["text"]) == ["SQQQ a 40,00", "SQQQ a 41,00 (+2,5%)"]
    en_sqqq = estrategias.marks_of(pd.DataFrame([operacion]), nada, horas[2])  # el gráfico empieza después de la compra
    assert list(en_sqqq["y"]) == [41.0] and list(en_sqqq["name"]) == ["Venta con ganancia"]


def test_examenes_se_ven_todos(libros):
    at = abrir("examenes")
    guardado = json.loads((RESULTS / "resumen.json").read_text(encoding="utf-8"))

    def esperado(k: str) -> list[str]:
        total, refs = guardado["total"][k], [r[k]["retorno"] for r in guardado["referencias"].values()]
        return [*map(pct, [total["retorno"], *refs]), num(total["operaciones"])]

    assert list(numeros(at).values()) == esperado("2025-2026")
    assert at.warning[0].value == examenes.bottom_line(guardado)
    boletin = at.dataframe[0].value.set_index("Cuenta")
    assert len(boletin) == len(STRATEGIES) + 3  # todas, el conjunto, BTC y SPY
    for k in guardado["periodos"]:
        examen = boletin[k].str.startswith(examenes.STAR)
        assert set(boletin.index[examen]) == {BY_KEY[s].name for s in BY_KEY if s in guardado["mercados"] and k in examenes.exams_of(guardado, s)} | (
            {examenes.everyone(guardado)} if k == "2025-2026" else set()
        )
        at.segmented_control[0].set_value(k).run()
        assert not at.exception and list(numeros(at).values()) == esperado(k)
        for cuenta in at.selectbox[0].options:
            at.selectbox[0].select_index(at.selectbox[0].options.index(cuenta)).run()
            assert not at.exception, (k, cuenta, at.exception[0].value)


@pytest.mark.parametrize(
    "retorno, n, dice",
    [(0.05, 100, "Ganó"), (-0.05, 100, "Perdió"), (0.01, 100, "Empató"), (0.05, 12, "Ganó (pocos casos)"), (0.0, 0, "No operó")],
)
def test_lectura_del_examen(retorno, n, dice):
    assert examenes.verdict({"retorno": retorno, "operaciones": n}) == dice


@pytest.mark.parametrize("clima", [True, False])
@pytest.mark.parametrize("nombre", laboratorio.FAMILIES)
def test_el_codigo_para_pegar_hace_lo_que_se_probo(nombre, clima):
    familia, cfg = laboratorio.FAMILIES[nombre], load_config()
    perillas = [k.default for k in familia.knobs]
    btc = laboratorio._history(cfg.symbols)["BTC/USD"]["2024-01-01":"2024-06-30"]
    base = replace(BY_KEY["cruce_ema"], timeframe="1h")
    vista = strategies.build_view(base, btc, btc, strategies.market_climate(btc))
    probado = strategies.entries(familia.rules(*perillas, clima)(vista))
    pegado = strategies.entries(eval(familia.code(*perillas, clima), vars(strategies))(vista))
    assert probado.equals(pegado)


@pytest.mark.parametrize("total, spy, buena", [(-0.04, 0.20, False), (0.10, 0.20, False), (0.25, 0.20, True), (0.01, -0.20, False)])
def test_conclusion_de_los_examenes(total, spy, buena):
    """Solo es buena señal si ganó algo y más que comprar y esperar. Nunca dice que ya se pueda usar dinero real."""

    def cuenta(primero: float, ultimo: float) -> dict:
        return {"2024-2025": {"retorno": primero, "operaciones": 90}, "2025-2026": {"retorno": ultimo, "operaciones": 90}}

    texto = examenes.bottom_line({
        "periodos": {"2024-2025": {"examen": ["bolsa"]}, "2025-2026": {"examen": ["cripto", "bolsa"]}},
        "mercados": {"cierre_debil": "bolsa", "zona_ruido": "bolsa"},
        "estrategias": {"cierre_debil": cuenta(0.10, 0.10), "zona_ruido": cuenta(0.10, -0.10)},
        "total": cuenta(0.1, total),
        "referencias": {"BTC/USD": cuenta(0, -0.53), "SPY": cuenta(0, spy)},
    })  # fmt: skip
    assert texto.startswith("**Buena señal") == buena and "no alcanza para dinero real" in texto
    assert "BTC cayó 53,0%" in texto and f"SPY {'subió' if spy > 0 else 'cayó'} 20,0%" in texto
    assert "Cierre débil" in texto and "Zona de ruido" not in texto  # una ganó sus dos exámenes; la otra, uno solo


def test_laboratorio_de_punta_a_punta(libros):
    at = abrir("laboratorio")
    at.button[0].click().run()
    assert not at.exception, at.exception[0].value
    tabla = at.dataframe[0].value  # diseño: tu variante contra la original
    assert "Costos pagados" in list(tabla.iloc[:, 0]) and tabla.shape == (5, 3)
    assert at.info and at.code[0].value.startswith("Strategy(")
    at.number_input[0].set_value(60)  # rápida más larga que la lenta
    at.button[0].click().run()
    assert "de la más corta a la más larga" in at.error[0].value


@pytest.mark.parametrize("suplente", [True, False])
def test_una_estrategia_que_se_saca_sigue_contando(demo, monkeypatch, suplente):
    """Sacar de la lista a la que pierde no puede mejorar el resultado, ni dejar sus compras sin nombre."""
    antes = numeros(abrir("vivo"))["Resultado total"]
    store = Store(demo)
    clave = store.live()[0]["strategy"]
    store.close()
    nombre = BY_KEY[clave].name if suplente else clave  # la suplente conserva su nombre; la borrada, solo la clave
    if not suplente:
        monkeypatch.delitem(data.BY_KEY, clave)
    monkeypatch.setattr(data, "STRATEGIES", tuple(s for s in STRATEGIES if s.key != clave))
    at = abrir("vivo")
    assert numeros(at)["Resultado total"] == antes
    cuentas, abiertas = tablas_de_cuentas(at)
    assert cuentas.iloc[-1]["Estrategia"] == nombre and "abierta" in cuentas.iloc[-1]["Ahora"]
    assert nombre in set(abiertas["Estrategia"])


def tablas_de_cuentas(at: AppTest) -> list[pd.DataFrame]:
    return [d.value for d in at.dataframe if "Resultado" in d.value and "Estrategia" in d.value]


def test_las_de_bolsa_dicen_por_que_no_compran(prendido, libros):
    """Con la bolsa cerrada esperan; sin claves de Alpaca no corren."""

    def ahora(mode: str) -> dict[str, str]:
        cuentas = tablas_de_cuentas(abrir("vivo", mode))[0]
        return dict(zip(cuentas["Estrategia"], cuentas["Ahora"]))

    def bolsa(estado: str) -> str:
        store = Store(prendido)
        store.set("bolsa", f"{estado} {iso(utcnow() + timedelta(hours=2))}")
        store.close()
        at = AppTest.from_file(str(ROOT / "tablero.py"), default_timeout=60).run()
        return next(c.value for c in at.caption if c.value.startswith("Bolsa"))

    assert bolsa("cerrada").startswith("Bolsa cerrada: abre ")
    assert ahora("paper")["Zona de ruido"] == "Bolsa cerrada"
    assert bolsa("abierta").startswith("Bolsa abierta: cierra ")
    assert ahora("paper")["Zona de ruido"] == "Buscando entrada"
    shutil.copy(prendido, libros["simulado"])
    assert ahora("simulado")["Zona de ruido"] == "Solo con Alpaca"


def test_vender_un_etf_con_la_bolsa_cerrada(prendido):
    """Se ve que la venta está pedida y que sale cuando abra."""
    store = Store(prendido)
    etf = next(p for p in store.live() if is_etf(p["symbol"]))
    store.update("positions", etf["id"], status="vendiendo")
    store.close()
    abiertas = tablas_de_cuentas(abrir("vivo", "paper"))[1].set_index("Activo")
    assert abiertas.loc[etf["symbol"], "Vence"] == "al abrir la bolsa"


def test_bitacora_filtra(demo):
    at = abrir("bitacora")
    todo = at.dataframe[0].value
    at.pills[0].set_value(["venta"]).run()
    ventas = at.dataframe[0].value
    assert 0 < len(ventas) < len(todo) and set(ventas["Tipo"]) == {"▼ Venta"}


def pedidos(path) -> list[str]:
    store = Store(path)
    names = [r["name"] for r in store.rows("SELECT name FROM commands ORDER BY id")]
    store.close()
    return names


def test_los_botones_dejan_el_pedido(prendido):
    at = AppTest.from_file(str(ROOT / "tablero.py"), default_timeout=60).run()
    assert not at.exception, at.exception[0].value

    def tocar(texto: str) -> None:
        next(b for b in at.button if b.label == texto).click().run()

    tocar("Pausar compras")
    tocar("Orden de prueba")
    tocar("Vender todo y pausar")
    assert pedidos(prendido) == ["pausar", "probar"]  # todavía no: primero pide confirmación
    tocar("Sí, vender todo")
    assert pedidos(prendido) == ["pausar", "probar", "cerrar_todo"]


def test_bot_apagado_no_ofrece_botones(prendido):
    store = Store(prendido)
    store.set("prendido", "0")
    store.close()
    at = AppTest.from_file(str(ROOT / "tablero.py"), default_timeout=60).run()
    assert not at.exception and not at.button
    assert any(f"{COMMAND} bot" in c.value for c in at.caption)


def test_el_tablero_no_puede_tocar_el_libro(demo):
    with data.ledger("demo") as db, pytest.raises(sqlite3.OperationalError, match="readonly"):
        db.execute("DELETE FROM positions")


@pytest.fixture
def cripto(libros, monkeypatch):
    """Un bot prendido solo con las de cripto: no necesita los precios de bolsa."""
    monkeypatch.setattr(runner, "available", lambda cfg: cfg.symbols)
    runner.run_replay(load_config(), libros["paper"], days=30, end=END).close()
    store = Store(libros["paper"])
    store.set("latido", iso(utcnow()))
    store.set("prendido", "1")
    yield store
    store.close()


def test_dice_que_esta_haciendo_el_bot(cripto):
    """Lo primero que se lee cambia con el estado del bot, y no se contradice con las cuentas."""

    def dice() -> str:
        at = abrir("vivo", "paper")
        return " ".join(x.value for x in (*at.markdown, *at.warning))

    abiertas = len(cripto.live())
    assert abiertas and "está mirando el mercado" in dice() and f"Tiene {abiertas} compra" in dice()
    cripto.set("pausado", "1")
    assert "en pausa" in dice() and "está mirando el mercado" not in dice()
    cripto.set("prendido", "0")
    assert "El bot está apagado" in dice() and f"{COMMAND} bot" in dice()


def test_vender_todo_dice_que_se_vende(cripto):
    def confirmar() -> tuple[str, list[str]]:
        at = AppTest.from_file(str(ROOT / "tablero.py"), default_timeout=60).run()
        next(b for b in at.button if b.label == "Vender todo y pausar").click().run()
        assert not at.exception, at.exception[0].value
        return " ".join(m.value for m in at.markdown), [b.label for b in at.button]

    texto, botones = confirmar()
    assert f"**{len(cripto.live())} compra" in texto and "Sí, vender todo" in botones
    for p in cripto.live():
        cripto.update("positions", p["id"], status="cancelada")
    texto, botones = confirmar()
    assert "no hay nada comprado" in texto and "Sí, pausar" in botones and "Sí, vender todo" not in botones


def test_que_le_falta_para_comprar():
    def fila(activo: str, *cumple: bool) -> dict:
        return {"Activo": activo, "Cumple": sum(cumple), "checks": [{"que": f"regla {i}", "ok": ok} for i, ok in enumerate(cumple, 1)]}

    assert estrategias.closest(pd.DataFrame()) == ""
    una = estrategias.closest(pd.DataFrame([fila("BTC/USD", True, False), fila("ETH/USD", False, False)]))
    assert una == "El más cerca de una compra es BTC/USD: cumple 1 de 2 condiciones. Le falta: regla 2."
    varias = estrategias.closest(pd.DataFrame([fila("BTC/USD", True, False), fila("ETH/USD", False, True)]))
    assert varias == "Los más cerca de una compra son BTC/USD y ETH/USD: cumplen 1 de 2 condiciones."
    assert estrategias.closest(pd.DataFrame([fila("BTC/USD", True, True)])) == "BTC/USD cumple todas las condiciones."


def test_estrategias_abre_en_la_elegida(cripto):
    """El botón de "En vivo" deja elegida la estrategia."""

    def app():
        import streamlit as st

        from lab.panel import estrategias
        from lab.strategies import BY_KEY

        st.session_state["mode"] = "paper"
        st.session_state.setdefault("estrategia", BY_KEY["panico_dia"])
        estrategias.page()

    at = AppTest.from_function(app, default_timeout=60).run()
    assert not at.exception, at.exception[0].value
    assert at.selectbox[0].value.key == "panico_dia" and BY_KEY["panico_dia"].idea in [m.value for m in at.markdown]


def test_la_ayuda_explica_las_palabras(libros):
    at = abrir("ayuda")
    texto = " ".join(m.value for m in at.markdown)
    assert all(f"**{palabra}:**" in texto for palabra in ("ATR", "EMA", "ETF", "Stop"))


PRECIOS = "No pude revisar los precios de cripto: sin conexión con Alpaca (ReadTimeout). Reintento solo."
CUENTA = "No pude revisar la cuenta real: sin conexión con Alpaca (ReadTimeout). Reintento solo."


def test_los_cortes_se_resumen(cripto):
    """No tapan las compras y ventas, y solo se dice que se recuperó cuando se puede comprobar."""

    def precio_de_hace(**hace) -> None:
        cripto.db.execute("UPDATE quotes SET at = ?", (iso(utcnow() - timedelta(**hace)),))

    def estado() -> str | None:
        with data.ledger("paper") as db:
            link = data.connection(db, data.status(db, "paper"))
        return link and link.state

    def dice() -> tuple[str, str, str]:
        at = abrir("vivo", "paper")
        return " ".join(at.dataframe[-1].value["Qué pasó"]), " ".join(c.value for c in at.caption), " ".join(w.value for w in at.warning)

    assert estado() is None and "cortes" not in dice()[1]
    cripto.log(utcnow() - timedelta(minutes=5), "aviso", PRECIOS)

    precio_de_hace(minutes=6)  # el último precio es de antes del corte
    movimientos, notas, alertas = dice()
    assert estado() == "mal" and "Alpaca no está contestando" in alertas and "Todavía no se recuperó" in notas
    precio_de_hace(seconds=5)
    movimientos, notas, alertas = dice()
    assert estado() == "bien" and "Ya se recuperó" in notas and not alertas
    assert "sin conexión" not in movimientos and ("compró" in movimientos or "vendió" in movimientos)

    cripto.log(utcnow() - timedelta(seconds=5), "aviso", PRECIOS)
    precio_de_hace(seconds=20)
    assert estado() == "reintentando"  # recién se cortó: todavía no es para asustarse


def test_un_corte_sin_precios_espera_a_que_no_se_repita(cripto):
    """La cuenta se mira cada 5 minutos y se anota cada 10: que lleguen precios no prueba que ande."""

    def estado() -> str:
        with data.ledger("paper") as db:
            return data.connection(db, data.status(db, "paper")).state

    cripto.db.execute("UPDATE quotes SET at = ?", (iso(utcnow()),))
    cripto.log(utcnow() - timedelta(minutes=40), "aviso", CUENTA)
    assert estado() == "bien"
    cripto.log(utcnow() - timedelta(minutes=14), "aviso", CUENTA)
    assert estado() == "reintentando"  # no tiene que ver con el de antes, pero todavía no se sabe
    cripto.log(utcnow() - timedelta(minutes=3), "aviso", CUENTA)
    assert estado() == "mal"  # se repitió: no se arregló con el primer reintento


def test_los_problemas_serios_siguen_a_la_vista(cripto):
    """Un corte que frena una venta, o unas claves mal puestas, no se esconden en el resumen."""
    serios = [
        "No pude revisar BTC/USD de Pánico del día: sin conexión con Alpaca (ReadTimeout). Reintento solo.",
        "No pude revisar los precios de cripto: Alpaca no reconoce las claves. Revisá el archivo .env.. Reintento solo.",
    ]
    for texto in (*serios, CUENTA):
        cripto.log(utcnow(), "error", texto)
    movimientos = list(abrir("vivo", "paper").dataframe[-1].value["Qué pasó"])
    assert movimientos[:2] == serios[::-1]
    bitacora = list(abrir("bitacora", "paper").dataframe[0].value["Qué pasó"])
    assert bitacora[0].startswith("No pude revisar la cuenta de Alpaca Paper: sin conexión")
