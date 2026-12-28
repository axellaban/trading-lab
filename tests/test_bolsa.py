"""La bolsa: horarios, velas del día, y que en vivo se decida lo mismo que en el backtest."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from lab.backtest import prepare, run
from lab.broker import BrokerError
from lab.broker_alpaca import AlpacaStocks
from lab.config import load_config
from lab.exchange import DELAY, LiveExchange, splice
from lab.history import load_history
from lab.market import NotReady
from lab.runner import ETF_STRATEGIES
from lab.sessions import Day, Sessions, condense, day_so_far, days_of
from lab.store import Store, iso
from lab.strategies import Session, Strategy, weak_close

from . import pide_bolsa
from .fake_alpaca import FakeAlpaca

CFG = replace(load_config(), capital=10_000, half_spread=dict.fromkeys(load_config().etfs, 0.0002))
FIVE = timedelta(minutes=5)


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def historia() -> dict[str, pd.DataFrame]:
    pide_bolsa()
    return {s: df["2023-10-01":"2024-07-31"] for s, df in load_history(CFG.etfs).items()}


# ------------------------------------------------------------------ horario

# Jueves normal, viernes que cierra a las 13:00 (después de Acción de Gracias) y lunes
SEMANA = Sessions([
    Day(utc("2024-11-27 14:30"), utc("2024-11-27 21:00")),
    Day(utc("2024-11-29 14:30"), utc("2024-11-29 18:00")),
    Day(utc("2024-12-02 14:30"), utc("2024-12-02 21:00")),
])  # fmt: skip


def test_horario():
    assert SEMANA.current(utc("2024-11-29 17:59:59")) == SEMANA.days[1]
    assert SEMANA.current(utc("2024-11-29 18:00")) is None and SEMANA.current(utc("2024-11-28 15:00")) is None
    assert SEMANA.next_open(utc("2024-11-29 18:00")) == utc("2024-12-02 14:30")
    assert SEMANA.next_open(utc("2024-12-02 14:30")) is None  # no se sabe más
    assert SEMANA.ahead(utc("2024-11-27 20:55"), 1) == SEMANA.days[1] and SEMANA.ahead(utc("2024-11-27 20:55"), 3) is None


@pytest.mark.parametrize(
    "ahora, decision",
    [
        ("2024-11-27 14:45", None),  # todavía no decidió nada
        ("2024-11-27 15:00", "2024-11-27 15:00"),
        ("2024-11-27 20:54:59", "2024-11-27 20:30"),
        ("2024-11-28 12:00", "2024-11-27 20:55"),  # feriado: vale la última del miércoles
        ("2024-11-29 14:40", "2024-11-27 20:55"),
        ("2024-11-29 23:00", "2024-11-29 17:55"),  # cerró temprano, decidió 5 minutos antes
    ],
)
def test_horas_de_decision(ahora, decision):
    assert SEMANA.last_moment(utc(ahora)) == (utc(decision) if decision else None)


def test_velas_del_dia():
    grid = SEMANA.grid(utc("2024-11-27 14:30"), utc("2024-12-02 21:00"))
    assert grid["minutes"].tolist() == [30] * 12 + [25, 5] + [30] * 6 + [25, 5] + [30] * 12 + [25, 5]
    assert len(SEMANA.grid(utc("2024-11-29 14:30"), utc("2024-11-29 17:00"))) == 6  # hasta la que empieza a las 12:00


def test_el_calendario_se_reconstruye_de_las_velas(historia):
    dias = days_of(historia["SPY"])
    cambio = [d for d in dias.days if "2024-03-07" < f"{d.opens:%Y-%m-%d}" < "2024-03-12"]
    assert [d.opens.hour for d in cambio] == [14, 13]  # el 10 de marzo cambió la hora en Nueva York
    assert [f"{d.opens:%d/%m}" for d in dias.days if d.closes - d.opens < timedelta(hours=6)] == ["24/11", "03/07"]


def test_juntar_velas_de_cinco_minutos():
    """Sin lo de antes de abrir ni lo de después de cerrar, y con los huecos rellenos."""
    inicio, precio = utc("2024-11-29 14:20"), 100.0
    filas = {}
    for i in range(60):  # hasta las 19:20
        cuando = inicio + i * FIVE
        if cuando.hour == 16 and cuando.minute >= 30:
            continue  # media hora sin operaciones
        filas[cuando] = {"open": precio, "high": precio + 2, "low": precio - 1, "close": precio + 1, "volume": 10.0, "vwap": precio + 0.5}
        precio += 1
    velas = condense(pd.DataFrame.from_dict(filas, orient="index"), SEMANA)
    assert len(velas) == 8 and velas["minutes"].tolist() == [30] * 6 + [25, 5]
    primera = velas.iloc[0]  # arranca en la tercera de las de 5 minutos
    assert (primera["open"], primera["high"], primera["low"], primera["close"], primera["volume"], primera["vwap"]) == (102, 109, 101, 108, 60, 105)
    vacia = velas.loc[pd.Timestamp("2024-11-29 16:30", tz="UTC")]
    assert vacia["volume"] == 0 and vacia[["open", "high", "low", "close", "vwap"]].nunique() == 1
    assert velas.iloc[-1]["volume"] == 10  # la de las 12:55 es una sola


def test_velas_de_una_sola_bolsa():
    """Las de IEX completan el final, con su volumen llevado a la escala del total."""
    index = pd.date_range("2024-11-27 14:30", periods=4, freq="5min", tz="UTC")
    todas = pd.DataFrame({"close": [1.0, 2, 3, 4], "volume": [100.0, 200, 300, 400]}, index=index)
    una = todas.assign(volume=todas["volume"] * 0.02)
    junta = splice(todas.iloc[:2], una)
    assert junta["close"].tolist() == [1, 2, 3, 4] and junta["volume"].tolist() == pytest.approx([100, 200, 300, 400])


# ------------------------------------------------------------------ en vivo


class Bolsa:
    """Hace de Alpaca con el historial: las velas oficiales llegan 15 minutos tarde, y las de IEX tienen el 2% del volumen."""

    def __init__(self, velas: dict[str, pd.DataFrame]):
        self.dias, self.late, self.pedidos, self.ahora = days_of(velas["SPY"]), False, [], None
        self.velas = {s: self._partir(df) for s, df in velas.items()}

    @staticmethod
    def _partir(df: pd.DataFrame) -> pd.DataFrame:
        """Velas de 5 minutos que, juntas, dan exactamente la original: todo pasa en la primera y el resto queda quieto."""
        partes = []
        for minuto in range(0, 30, 5):
            parte = df[df["minutes"] > minuto].drop(columns="minutes")
            if minuto:
                parte = parte.assign(open=parte["close"], high=parte["close"], low=parte["close"], volume=0.0, vwap=parte["close"])
            partes.append(parte.set_index(parte.index + pd.Timedelta(minutes=minuto)))
        return pd.concat(partes).sort_index()

    def calendar(self, start, end):
        return Sessions(d for d in self.dias.days if start <= d.opens <= end)

    def bars(self, symbols, start, end, official):
        assert not official or end <= self.ahora - timedelta(minutes=15), "Alpaca no da velas oficiales tan nuevas"
        self.pedidos.append((official, end - start))
        end = end - FIVE if self.late and not official else end
        out = {s: self.velas[s][(self.velas[s].index >= start) & (self.velas[s].index < end)] for s in symbols}
        return {s: df if official else df.assign(volume=df["volume"] * 0.02) for s, df in out.items() if len(df)}


def test_en_vivo_decide_lo_mismo_que_el_backtest(historia, tmp_path, monkeypatch):
    """Una semana y media con feriado y medio día, bajando de a poco, con la última vela demorada y un reinicio."""
    esperado = {s.key: prepare(s, historia) for s in ETF_STRATEGIES}
    fuente, store = Bolsa(historia), Store(tmp_path / "libro.db")
    horas = [t for d in fuente.dias.days if "2024-06-26" <= f"{d.opens:%Y-%m-%d}" <= "2024-07-09" for t in d.starts()[1:]]

    def ir_a(hora) -> None:
        fuente.ahora = hora + timedelta(seconds=8)
        monkeypatch.setattr("lab.exchange.utcnow", lambda: fuente.ahora)

    ir_a(horas[0])
    market, compras, ventas = LiveExchange(fuente, store, CFG, ETF_STRATEGIES), 0, 0
    for i, hora in enumerate(horas):
        ir_a(hora)
        assert market.due(fuente.ahora) == hora
        if i == 5:  # la última vela todavía no está: no puede inventar nada
            fuente.late = True
            with pytest.raises(NotReady):
                market.refresh(hora)
            fuente.late = False
        if i == 40:  # se apaga y se prende
            market = LiveExchange(fuente, store, CFG, ETF_STRATEGIES)
        market.refresh(hora)
        for s in ETF_STRATEGIES:
            for symbol, p in esperado[s.key].items():
                k = p.closes.get_loc(pd.Timestamp(hora))
                visto = next((x for x in market.signals(s, hora) if x.symbol == symbol), None)
                assert (visto is not None) == p.signal[k], (s.key, symbol, hora)
                if visto:
                    assert visto.size == pytest.approx(p.size[k], rel=1e-6)
                    compras += 1
                if p.decides[k]:
                    assert market.latest(s) == hora
                    ultima = market.candles_after(s, symbol, hora - timedelta(minutes=1))[-1]
                    assert (ultima.closed_at, ultima.leave) == (hora, p.leave[k])
                    ventas += p.leave[k]
    assert len(horas) == 13 * 8 + 7 and compras > 30 and ventas > 30
    assert fuente.pedidos[0][1] > timedelta(days=169) and max(largo for _, largo in fuente.pedidos[2:]) < timedelta(days=6)
    store.close()


def test_si_un_etf_se_divide_baja_todo_de_nuevo(historia, tmp_path, monkeypatch):
    """TQQQ se partió 2 a 1: las velas guardadas quedaron al doble de precio que las nuevas."""
    fuente, store = Bolsa(historia), Store(tmp_path / "libro.db")
    for i, dia in enumerate(("2024-07-10", "2024-07-11")):
        hora = next(d for d in fuente.dias.days if f"{d.opens:%Y-%m-%d}" == dia).last_call
        fuente.ahora = hora + timedelta(seconds=8)
        monkeypatch.setattr("lab.exchange.utcnow", lambda: fuente.ahora)
        if i == 1:
            partida = fuente.velas["TQQQ"]
            fuente.velas["TQQQ"] = partida.assign(**{c: partida[c] / 2 for c in ("open", "high", "low", "close", "vwap")})
        market = LiveExchange(fuente, store, CFG, ETF_STRATEGIES)
        market.refresh(hora)
    cierres = market.base["TQQQ"]["close"]
    assert cierres.pct_change().abs().max() < 0.10 and len(cierres) > 1500  # sin saltos, y con toda la historia
    store.close()


def test_que_vence_y_cuando(historia, monkeypatch, tmp_path):
    fuente, store = Bolsa(historia), Store(tmp_path / "libro.db")
    fuente.ahora = utc("2024-07-02 19:55:08")
    monkeypatch.setattr("lab.exchange.utcnow", lambda: fuente.ahora)
    market = LiveExchange(fuente, store, CFG, ETF_STRATEGIES)
    cierre_debil, zona, noche = ETF_STRATEGIES
    assert market.deadline(noche, utc("2024-07-02 19:55")) == utc("2024-07-03 13:30")  # la apertura siguiente
    assert market.deadline(zona, utc("2024-07-03 14:00")) == utc("2024-07-03 16:55")  # el mismo día, que cierra a las 13:00
    assert market.deadline(cierre_debil, utc("2024-07-02 19:55")) == utc("2024-07-17 19:55")  # diez ruedas, salteando el 4 de julio
    store.close()


# ------------------------------------------------------------------ cuentas a mano


def dos_dias(precios: list[float]) -> dict[str, pd.DataFrame]:
    """Velas donde cada una abre donde cerró la anterior, para dos días cortos seguidos."""
    dias = Sessions([Day(utc("2024-11-29 14:30"), utc("2024-11-29 18:00")), Day(utc("2024-12-02 14:30"), utc("2024-12-02 18:00"))])
    grid = dias.grid(dias.days[0].opens, dias.days[1].opens + timedelta(hours=4))
    close = pd.Series(precios, index=grid.index, dtype=float)
    open_ = close.shift().fillna(close)
    return {"SPY": pd.DataFrame({
        "open": open_, "high": np.maximum(open_, close), "low": np.minimum(open_, close), "close": close,
        "volume": 1.0, "vwap": close, "minutes": grid["minutes"],
    })}  # fmt: skip


def comprar_al_cierre(**cambios) -> Strategy:
    campos = {"symbols": ("SPY",), "at_close": True, "size": lambda v: 0.5, "leave": lambda v: weak_close(-1)(v), "days": 1, "at_open": True}
    return Strategy("t", "t", "t", "t", "bolsa", weak_close(0.2), session=Session(**{**campos, **cambios}))


def test_compra_antes_del_cierre_y_vende_en_la_apertura():
    # El primer día cae de 110 a 100 (cierra en su mínimo); al otro abre en 106
    velas = dos_dias([110, 108, 106, 105, 104, 103, 100, 101] + [106] * 8)
    velas["SPY"].iloc[8, 0] = 106.0
    (t,) = run(comprar_al_cierre(), prepare(comprar_al_cierre(), velas), CFG).to_dict("records")
    assert (t["apertura"], t["cierre"]) == (pd.Timestamp("2024-11-29 17:55", tz="UTC"), pd.Timestamp("2024-12-02 14:30", tz="UTC"))
    assert (t["entrada"], t["salida"], t["motivo"]) == (pytest.approx(100 * 1.0002), pytest.approx(106 * 0.9998), "tiempo")
    assert t["invertido"] == 5000 and t["pnl"] == pytest.approx(5000 * (106 * 0.9998 / 100.02 - 1))  # sin comisión


def test_el_freno_de_emergencia_no_salva_de_un_salto():
    """Si de noche se desploma, se vende al precio de apertura, no al del stop."""
    velas = dos_dias([110, 108, 106, 105, 104, 103, 100, 100] + [70] * 8)
    velas["SPY"].iloc[8, 0] = 70.0
    diez_dias = comprar_al_cierre(at_open=False)
    (t,) = run(diez_dias, prepare(diez_dias, velas), CFG).to_dict("records")
    assert (t["salida"], t["motivo"]) == (pytest.approx(70 * 0.9998), "stop")


def test_lo_que_se_sabe_del_dia(historia):
    velas = historia["QQQ"]["2024-07-01":"2024-07-02"]
    dia = day_so_far(velas)
    assert (dia["open"].iloc[0], dia["open"].iloc[-1]) == (velas["open"].iloc[0], velas["open"].iloc[14])
    assert np.isnan(dia["before"].iloc[0]) and dia["before"].iloc[-1] == velas["close"].iloc[13]
    assert dia["low"].iloc[13] == velas["low"].iloc[:14].min() and dia["high"].iloc[14] == velas["high"].iloc[14]
    esperado = (velas["vwap"] * velas["volume"]).iloc[:5].sum() / velas["volume"].iloc[:5].sum()
    assert dia["vwap"].iloc[4] == pytest.approx(esperado)


# ------------------------------------------------------------------ la conexión


@pytest.fixture
def alpaca():
    fake = FakeAlpaca()
    fake.days = [(iso(d.opens), iso(d.closes)) for d in SEMANA.days]
    yield fake
    fake.close()


def test_calendario_de_alpaca(alpaca):
    fuente = AlpacaStocks("PKTEST", "secreto", url=alpaca.url)
    assert fuente.calendar(utc("2024-11-20"), utc("2024-12-10")).days == SEMANA.days
    assert fuente.calendar(utc("2024-11-28"), utc("2024-12-10")).days == SEMANA.days[1:]


def test_precios_de_etf(alpaca):
    fuente = AlpacaStocks("PKTEST", "secreto", url=alpaca.url)
    alpaca.quote_time, alpaca.wide = "2024-11-27T15:00:00Z", {"DIA"}
    q = fuente.quotes(("SPY", "DIA"))
    assert q["SPY"].bid == pytest.approx(700 * 0.9995) and q["SPY"].ask == pytest.approx(700 * 1.0005)
    assert q["DIA"].bid == q["DIA"].ask == 500  # cotización muy abierta: vale la última operación
    assert q["DIA"].at == utc("2024-11-27 15:00")


def test_velas_de_etf(alpaca):
    fuente, ahora = AlpacaStocks("PKTEST", "secreto", url=alpaca.url), utc("2024-11-27 16:00")
    alpaca.now = iso(ahora)
    for s in ("SPY", "QQQ"):
        inicios = [utc("2024-11-27 14:30") + i * FIVE for i in range(18)]
        alpaca.bars[s] = [{"t": iso(t), "o": 1, "h": 3, "l": 1, "c": 2, "v": 10, "vw": 1.5} for t in inicios]
    hasta = ahora - DELAY
    oficiales = fuente.bars(("SPY", "QQQ"), utc("2024-11-27 14:30"), hasta, official=True)
    assert set(oficiales) == {"SPY", "QQQ"} and len(oficiales["SPY"]) == 14  # la de 15:40 cierra a las 15:45: no entra
    assert oficiales["SPY"].iloc[0].to_dict() == {"open": 1, "high": 3, "low": 1, "close": 2, "volume": 10, "vwap": 1.5}
    with pytest.raises(BrokerError, match="recent SIP data"):
        fuente.bars(("SPY",), utc("2024-11-27 14:30"), ahora, official=True)
    assert len(fuente.bars(("SPY",), utc("2024-11-27 14:30"), ahora, official=False)["SPY"]) == 18
