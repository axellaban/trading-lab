"""Las cuentas: señales sin mirar el futuro, costos, tamaño de posición, y que el bot haga lo mismo que el backtest."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from lab.backtest import Period, metrics, prepare, run, run_all
from lab.broker import Quote, round_down
from lab.broker_alpaca import without_spikes
from lab.config import KeysError, load_config, load_keys
from lab.history import load_history
from lab.indicators import full_grid, resample
from lab.market import LiveMarket, NotReady
from lab.risk import ExitPlan, daily_loss_reached, fixed_share, position_size
from lab.runner import COIN_STRATEGIES, run_replay
from lab.store import Store
from lab.strategies import BENCH, BY_KEY, STRATEGIES, Check, Strategy
from lab.text import length, num, pct, price, when

from . import pide_bolsa

SYMBOLS = ("BTC/USD", "ETH/USD", "SOL/USD", "DOGE/USD")
ETFS = load_config().etfs
SPREADS = dict.fromkeys(ETFS, 0.0002) | {"BTC/USD": 0.0005, "ETH/USD": 0.001, "SOL/USD": 0.002, "DOGE/USD": 0.002}
CFG = replace(load_config(), symbols=SYMBOLS, capital=10_000, risk_per_trade=0.01, max_positions=5, fee=0.0025, half_spread=SPREADS)
DE_CRIPTO = (*COIN_STRATEGIES, *BENCH)


@pytest.fixture(scope="module")
def historia() -> dict[str, pd.DataFrame]:
    """Ocho meses con de todo: suba fuerte, caídas de pánico y meses planos."""
    pide_bolsa()
    return {s: df["2023-10-01":"2024-05-31"] for s, df in load_history(SYMBOLS + ETFS).items()}


# ------------------------------------------------------------------ señales


@pytest.mark.parametrize("strategy", BY_KEY.values(), ids=lambda s: s.key)
def test_no_mira_el_futuro(strategy, historia):
    """Si borro todo lo que pasó después de un momento, lo que se decidió antes no puede cambiar."""
    completo = prepare(strategy, historia)
    for corte in ("2024-03-05 20:15", "2024-04-12 19:30", "2024-04-13 21:30", "2024-05-20 13:45"):
        recortado = prepare(strategy, {s: df[df.index < pd.Timestamp(corte, tz="UTC")] for s, df in historia.items()})
        for symbol, antes in recortado.items():
            # La última vela puede estar incompleta por el corte: se compara hasta la anterior
            n, despues = len(antes.signal) - 1, completo[symbol]
            np.testing.assert_array_equal(antes.signal[:n], despues.signal[:n])
            np.testing.assert_allclose(antes.atr[:n], despues.atr[:n], rtol=1e-12)
            if strategy.session:
                np.testing.assert_array_equal(antes.leave[:n], despues.leave[:n])
                np.testing.assert_allclose(antes.size[:n], despues.size[:n], rtol=1e-9)


def test_cada_estrategia_da_senales(historia):
    """Una regla mal escrita que nunca se cumple pasaría todas las otras pruebas sin que nadie lo note."""
    for strategy in BY_KEY.values():
        assert sum(p.signal.sum() for p in prepare(strategy, historia).values()) > 0, strategy.name


class Archivo:
    """Hace de Alpaca con velas del historial, y se hace rogar con la última como el de verdad."""

    def __init__(self, candles):
        self.data, self.late, self.requests = candles, False, []

    def candles(self, symbols, start, end):
        self.requests.append(end - start)
        end = end - timedelta(minutes=15) if self.late else end
        return {s: self.data[s][(self.data[s].index >= pd.Timestamp(start)) & (self.data[s].index < pd.Timestamp(end))].copy() for s in symbols}

    def quotes(self, symbols):
        return {s: Quote(1, 1, datetime.now(timezone.utc)) for s in symbols}


def test_en_vivo_ve_lo_mismo_que_el_backtest(historia, tmp_path, monkeypatch):
    """Bajando velas de a poco, guardándolas y reiniciando en el medio, las señales son idénticas."""
    dias = {s: historia[s]["2023-10-01":"2024-04-14"] for s in SYMBOLS}
    esperado = {s.key: prepare(s, dias) for s in DE_CRIPTO}
    source, ahora = Archivo(dias), pd.Timestamp("2024-04-13 17:00", tz="UTC").to_pydatetime()
    monkeypatch.setattr("lab.market.utcnow", lambda: ahora)
    store = Store(tmp_path / "libro.db")
    market, comparadas, con_senal = LiveMarket(source, store, CFG, DE_CRIPTO), 0, 0
    for i in range(1, 25):  # seis horas de velas de 15 minutos, en pleno desplome del 13 de abril
        cierre = ahora + i * timedelta(minutes=15)
        if i == 8:
            source.late = True  # la vela todavía no está: no puede inventar nada
            with pytest.raises(NotReady):
                market.refresh(cierre)
            source.late = False
        if i == 12:  # se apaga y se prende
            market = LiveMarket(source, store, CFG, DE_CRIPTO)
        market.refresh(cierre)
        for s in DE_CRIPTO:
            hours = pd.Timedelta({"15min": "15min", "1h": "1h", "2h": "2h"}[s.timeframe])
            if pd.Timestamp(cierre).floor(hours) != pd.Timestamp(cierre):
                continue
            vela = pd.Timestamp(cierre) - hours
            deberia = [x for x in SYMBOLS if esperado[s.key][x].signal[esperado[s.key][x].df.index.get_loc(vela)]]
            assert [x.symbol for x in market.signals(s, cierre)] == deberia, (s.key, cierre)
            comparadas, con_senal = comparadas + 1, con_senal + len(deberia)
    assert comparadas > 80 and con_senal > 5
    assert source.requests[0] == timedelta(days=170) and max(source.requests[1:]) < timedelta(hours=3)  # después baja solo lo nuevo
    store.close()


def test_el_bot_hace_lo_mismo_que_el_backtest(tmp_path):
    """La prueba más importante: mismas operaciones, mismos motivos de salida y los mismos precios."""
    pide_bolsa()
    desde, hasta = datetime(2024, 3, 1, tzinfo=timezone.utc), datetime(2024, 4, 20, tzinfo=timezone.utc)
    store = run_replay(CFG, tmp_path / "libro.db", days=50, end=hasta)
    bot = pd.DataFrame([dict(p) for p in store.rows("SELECT * FROM positions WHERE status = 'cerrada'")])
    precios = {q["symbol"]: pd.Timestamp(q["at"]) for q in store.rows("SELECT * FROM quotes")}
    store.close()
    candles = {s: df[: pd.Timestamp(hasta) - pd.Timedelta(seconds=1)] for s, df in load_history(SYMBOLS + ETFS).items()}
    assert set(precios) == set(candles)  # lo que queda abierto se valúa con el último precio, no con uno de días antes
    assert all(precios[s] >= df.index[-1] for s, df in candles.items())
    papel = pd.concat([run(s, prepare(s, candles), CFG, str(desde.date())) for s in STRATEGIES])
    papel = papel[papel["motivo"] != "abierta"]
    bot["apertura"] = pd.to_datetime(bot["signal_at"])
    ambos = papel.merge(bot, left_on=["estrategia", "moneda", "apertura"], right_on=["strategy", "symbol", "apertura"], how="outer", indicator=True)
    assert set(ambos["_merge"]) == {"both"}
    assert ambos["estrategia"].value_counts().min() > 5 and set(ambos["estrategia"]) == {s.key for s in STRATEGIES}
    assert (ambos["motivo"] == ambos["reason"]).all() and set(ambos["motivo"]) == {"stop", "tiempo", "señal"}
    assert (ambos["retorno"] - ambos["pnl_y"] / ambos["cost"]).abs().max() < 1e-4
    assert (ambos["invertido"] / ambos["cost"] - 1).abs().max() < 1e-3


# ------------------------------------------------------------------ cuentas a mano


def mercado(precios: list[float], minimos: dict[int, float] | None = None) -> dict[str, pd.DataFrame]:
    """Velas de 15 minutos donde cada una abre donde cerró la anterior."""
    index = pd.date_range("2024-01-01", periods=len(precios), freq="15min", tz="UTC")
    close = pd.Series(precios, index=index, dtype=float)
    open_ = close.shift().fillna(close)
    df = pd.DataFrame({"open": open_, "high": np.maximum(open_, close), "low": np.minimum(open_, close), "close": close})
    for i, low in (minimos or {}).items():
        df.iloc[i, df.columns.get_loc("low")] = low
    return {"BTC/USD": df}


def cuando(posiciones: set[int], stop_atr: float = 1, trail: float | None = None, horas: float | None = 1) -> Strategy:
    """Una estrategia de juguete que compra en las velas indicadas."""
    regla = lambda v: [Check("", pd.Series([float(i in posiciones) for i in range(len(v.df))], index=v.df.index), ">", 0.5)]  # noqa: E731
    return Strategy("t", "t", "t", "t", "15min", regla, stop_atr, trail, horas)


def simular(estrategia: Strategy, datos: dict[str, pd.DataFrame], atr: float, cfg=CFG) -> list[dict]:
    """Corre el backtest con un ATR fijo, para que las cuentas salgan redondas."""
    preparado = {s: replace(p, atr=np.full(len(p.atr), float(atr))) for s, p in prepare(estrategia, datos).items()}
    return run(estrategia, preparado, cfg).to_dict("records")


def test_ganancia_con_costos():
    # Stop a 4 dólares: arriesgar 1% daría 2.500 USD, pero el tope es un quinto de la cuenta
    (t,) = simular(cuando({3}), mercado([100] * 5 + [110] * 10), atr=4)
    # Compra 0,05% más caro que el precio que se ve y vende 0,05% más barato. La comisión va aparte
    assert (t["entrada"], t["salida"], t["motivo"]) == (pytest.approx(100.05), pytest.approx(109.945), "tiempo")
    assert t["invertido"] == 2000
    assert t["pnl"] == pytest.approx(2000 / (100.05 * 1.0025) * 109.945 * 0.9975 - 2000)
    assert t["cierre"] - t["apertura"] == pd.Timedelta(hours=1)


def test_cada_moneda_paga_su_propia_diferencia_de_precio():
    datos = {s: mercado([100] * 20)["BTC/USD"] for s in ("BTC/USD", "SOL/USD")}
    btc, sol = sorted(simular(cuando({3}), datos, atr=4), key=lambda t: t["moneda"])
    assert btc["retorno"] == pytest.approx(-0.0060, abs=1e-4)  # el precio no se movió: es el puro costo de entrar y salir
    assert sol["retorno"] == pytest.approx(-0.0090, abs=1e-4)


def test_si_abre_debajo_del_stop_vende_al_precio_peor():
    datos = mercado([100, 100, 100, 100, 100, 80, 80, 80])
    datos["BTC/USD"].iloc[5, 0] = 80  # abre directamente en 80, sin pasar por el stop de 96
    (t,) = simular(cuando({3}), datos, atr=4)
    assert (t["salida"], t["motivo"]) == (pytest.approx(80 * 0.9995), "stop")


def test_stop_y_salida_en_la_misma_vela_cuenta_la_peor():
    datos = mercado([100, 100, 100, 100, 120, 120, 120], minimos={4: 95})  # baja a 95 y cierra en 120
    (t,) = simular(cuando({3}), datos, atr=4)
    assert (t["salida"], t["motivo"]) == (pytest.approx(96.05 * 0.9995), "stop")


def test_freno_diario_en_el_backtest():
    precios = [100] * 4 + [50] * 3 + [100] * 100 + [100] * 100
    # Con el stop lejísimos sale por tiempo. Pierde fuerte con la primera: ese día no compra más, al siguiente sí
    trades = simular(cuando({3, 8, 110}, horas=0.75), mercado(precios), atr=90, cfg=replace(CFG, risk_per_trade=0.5, max_positions=1))
    assert [t["apertura"].day for t in trades] == [1, 2]


@pytest.mark.parametrize(
    "precio, stop, libre, dolares",
    [
        (100, 90, 10_000, 1_000),  # 10% de distancia: con 1.000 USD, el stop cuesta 100 = 1% de la cuenta
        (100, 99, 10_000, 2_000),  # stop muy cerca: pediría 10.000, pero el tope es un quinto de la cuenta
        (100, 90, 300, 300),  # no hay más plata
        (100, 90, -50, 0),
        (100, 100, 10_000, 0),  # stop inválido
        (100, 110, 10_000, 0),
    ],
)
def test_tamano_de_posicion(precio, stop, libre, dolares):
    assert position_size(10_000, libre, precio, stop, 0.01, 5) == pytest.approx(dolares)


def test_parte_fija_de_la_cuenta():
    assert fixed_share(10_000, 10_000, 0.2) == pytest.approx(2_000)
    assert fixed_share(10_000, 1_500, 0.2) == pytest.approx(1_500)  # no hay más plata
    assert fixed_share(10_000, -5, 0.2) == 0


def test_cuando_en_palabras():
    ahora = datetime(2026, 12, 25, 15, 0).astimezone()  # un viernes, a la hora de esta compu
    assert when(ahora + timedelta(hours=1), ahora) == "hoy a las 16:00"
    assert when(ahora + timedelta(hours=20), ahora) == "mañana a las 11:00"
    assert when(ahora + timedelta(days=3, hours=-3), ahora) == "el lunes a las 12:00"


def test_freno_diario():
    assert daily_loss_reached(-500, 10_000, 0.05)
    assert not daily_loss_reached(-499, 10_000, 0.05)


def test_el_stop_nunca_baja():
    plan = ExitPlan(stop=90, highest=100, trail_atr=2)
    plan.on_candle_close(110, 5)
    assert plan.stop == 100
    plan.on_candle_close(105, 1)  # máximo sigue en 110, pero el ATR se achicó
    assert plan.stop == 108
    plan.on_candle_close(100, 20)
    assert plan.stop == 108
    fijo = ExitPlan(stop=90, highest=100, trail_atr=None)
    fijo.on_candle_close(200, 5)
    assert fijo.stop == 90


def test_redondeo_nunca_para_arriba():
    assert round_down(0.123456789, 1e-9) == 0.123456789
    assert round_down(1.99999, 0.01) == 1.99
    assert round_down(0.3, 0.1) == pytest.approx(0.3)  # 0.3 / 0.1 da 2.9999999999999996
    assert round_down(50_123.7, 0.5) == 50_123.5


def test_numeros_como_en_argentina():
    assert [price(x) for x in (97123.4, 2092.641, 98.0909, 1.23456, 0.132451, 0.00001234)] == ["97.123", "2.092,64", "98,09", "1,235", "0,13245", "0,00001234"]
    assert (num(-0.3), num(1234567.891, 2, sign=True), num(float("nan"))) == ("0", "+1.234.567,89", "-")
    assert (pct(-0.0004), pct(0.0167, 2), pct(0.5, 0, sign=False)) == ("0,0%", "+1,67%", "50%")
    assert [length(timedelta(minutes=m)) for m in (1, 45, 120, 1800, 4320)] == ["1 minuto", "45 minutos", "2 horas", "30 horas", "3 días"]


def test_velas_faltantes_y_agrupadas():
    df = mercado([1, 2, 3, 4, 5, 6, 7, 8])["BTC/USD"]
    completo = full_grid(df.drop(df.index[[2, 3]]))
    assert completo["close"].tolist() == [1, 2, 2, 2, 5, 6, 7, 8]
    hora = resample(df, "1h")
    assert hora["open"].tolist() == [1, 4] and hora["close"].tolist() == [4, 8] and hora["high"].tolist() == [4, 8]


def test_los_picos_falsos_de_alpaca_se_descartan():
    velas = [
        [7.94, 7.95, 7.89, 7.90],
        [7.90, 9.64, 7.88, 9.64],  # LINK, 25/12/2026: "cerró" 22% arriba y la vela siguiente arranca donde estaba
        [7.89, 7.97, 7.88, 7.95],
        [7.95, 9.75, 7.94, 7.96],  # subió y bajó 22% sin dejar rastro
        [7.96, 7.97, 7.30, 7.70],  # una mecha hacia abajo: puede ser una caída de verdad, no se toca
        [7.70, 8.20, 7.70, 8.19],  # una suba grande que se sostiene: es real
        [8.19, 8.25, 8.15, 8.20],
    ]
    antes = pd.DataFrame(velas, columns=["open", "high", "low", "close"])
    despues = without_spikes(antes)
    assert despues.loc[1].tolist() == [7.90, 7.90, 7.88, 7.89]
    assert despues.loc[3].tolist() == [7.95, 7.96, 7.94, 7.96]
    assert despues.drop([1, 3]).equals(antes.drop([1, 3]))


def test_backtest_completo(historia):
    """El total es la suma de las cuentas, cada período arranca de cero y las referencias son comprar y esperar."""
    periodos = {"a": Period("A", "2024-02-20", "2024-03-20", ("cripto",)), "b": Period("B", "2024-03-20", "2024-04-20", ("bolsa",))}
    elegidas = (BY_KEY["zona_ruido"], BY_KEY["tres_emas"])
    r = run_all(historia, CFG, "prueba", elegidas, periodos)
    resumen, curvas = r["resumen"], r["curvas"].set_index(["cuenta", "periodo"])["valor"]
    assert resumen["mercados"] == {"zona_ruido": "bolsa", "tres_emas": "cripto"} and set(resumen["referencias"]) == {"BTC/USD", "SPY"}
    for p in periodos:
        zona, tres = (resumen["estrategias"][s.key][p] for s in elegidas)
        assert resumen["total"][p]["operaciones"] == zona["operaciones"] + tres["operaciones"] > 0
        assert resumen["total"][p]["retorno"] == pytest.approx((zona["retorno"] + tres["retorno"]) / 2)
        assert curvas["zona_ruido", p].iloc[0] == curvas["SPY", p].iloc[0] == CFG.capital
        assert curvas["zona_ruido", p].iloc[-1] == pytest.approx(CFG.capital * (1 + zona["retorno"]))
    spy = historia["SPY"]["close"]
    assert 1 + resumen["referencias"]["SPY"]["a"]["retorno"] == pytest.approx(spy[:"2024-03-19"].iloc[-1] / spy[:"2024-02-19"].iloc[-1])


def test_metricas():
    dia = pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-03"], utc=True)
    trades = pd.DataFrame({"retorno": [0.10, -0.05, 0.05], "apertura": dia, "cierre": dia + pd.Timedelta(hours=2)})
    m = metrics(trades, pd.Series([100.0, 120.0, 90.0, 110.0]))
    assert m["retorno"] == pytest.approx(0.10) and m["caida_max"] == pytest.approx(-0.25)
    assert m["acierto"] == pytest.approx(2 / 3) and m["factor_ganancia"] == pytest.approx(3) and m["horas"] == 2
    assert metrics(trades.iloc[:0], pd.Series([100.0, 100.0]))["operaciones"] == 0


# ------------------------------------------------------------------ configuración


def test_claves(tmp_path, monkeypatch):
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    env = tmp_path / ".env"
    with pytest.raises(KeysError, match="Faltan"):
        load_keys(env)
    env.write_text("# comentario\nALPACA_API_KEY = 'PKABC'\nALPACA_SECRET_KEY=xyz\n", encoding="utf-8-sig")  # con BOM, como el Bloc de notas
    assert load_keys(env) == ("PKABC", "xyz")
    env.write_text("ALPACA_API_KEY=AKREAL\nALPACA_SECRET_KEY=xyz\n", encoding="utf-8")
    with pytest.raises(KeysError, match="no es de Paper"):
        load_keys(env)
    env.rename(tmp_path / ".env.txt")
    with pytest.raises(KeysError, match=".env.txt"):
        load_keys(env)


def test_config_invalida(tmp_path):
    original = (load_config.__globals__["ROOT"] / "config.toml").read_text(encoding="utf-8")
    archivo = tmp_path / "config.toml"
    archivo.write_text(original, encoding="utf-8-sig")
    assert load_config(archivo) == load_config()
    for viejo, nuevo in (
        ("riesgo_por_operacion = 0.01", "riesgo_por_operacion = 1"), ('"BTC/USD" = 0.0006', ""), ('"ETH/USD" = 0.0006', '"ETH/USD" = 0.06'),
        ("= 10000", "= 0"), ('"SPY" = 0.0001', '"SPY/USD" = 0.0001'), ('"ETH/USD" = 0.0006', '"ETH" = 0.0006'),
    ):  # fmt: skip
        assert viejo in original
        archivo.write_text(original.replace(viejo, nuevo), encoding="utf-8")
        with pytest.raises(ValueError):
            load_config(archivo)
