# Laboratorio de trading

Un bot corre varias estrategias a la vez con dinero ficticio en Alpaca Paper, unas en cripto y otras en ETF de la bolsa, y un tablero local (Streamlit) muestra cómo va cada una. Lo usa alguien que está aprendiendo a programar y a operar: explicá en español simple, de a un paso, y contá qué vas a cambiar antes de cambiarlo.

## Reglas

1. **Solo dinero ficticio.** `load_keys()` en `lab/config.py` rechaza claves reales. No lo saques ni lo esquives.
2. **Nunca leas, muestres ni subas `.env`.** Antes de cada commit comprobá que `.env` y `datos/` queden afuera. Los precios de bolsa tampoco se suben (los `.parquet` de `historial/` que no terminan en `-USD`): Alpaca los da para uso personal, y `.gitignore` ya los deja afuera.
3. **No ajustes reglas mirando los exámenes** (`backtest --final`). Son años que nadie había mirado al inventar cada estrategia; si se usan para elegir, dejan de servir. Para comparar ideas alcanza con lo que muestra `backtest` sin `--final`. El examen se toma una sola vez, al terminar.
4. **Los costos siempre van incluidos.** Un resultado sin comisiones no se presenta como resultado.
5. **Contá los resultados como son.** Si una idea pierde, decilo con el número. Con menos de 50 operaciones no hay conclusión.
6. **Pedí permiso antes de** `reiniciar`, `probar`, vender o apagar el bot: afectan la cuenta paper.
7. **Después de tocar `lab/`,** corré las pruebas. Con el bot prendido no edites `datos/*.db`.

## Comandos

```bash
python3 -m lab demo                        # genera datos/demo.db (unos 15 segundos, sin claves)
python3 -m lab tablero                     # tablero en http://localhost:8501
python3 -m lab revisar                     # controles previos contra Alpaca
python3 -m lab bot [--simulado]            # prende el bot; Ctrl+C lo apaga
python3 -m lab backtest --estrategia CLAVE # una sola estrategia, sin mostrar sus exámenes
python3 -m lab backtest --guardar          # todas; actualiza la página Exámenes
.venv/bin/python -m pytest                 # las pruebas; alrededor de dos minutos
```

En Windows: `py` en lugar de `python3` y `.venv\Scripts\python` en lugar de `.venv/bin/python`. La primera vez, cualquiera de estos comandos crea `.venv` e instala lo de `requirements.txt`; si ese archivo cambia, el siguiente comando instala lo nuevo.

## Mapa

| Archivo | Qué hace |
|---|---|
| `lab/strategies.py` | Las estrategias: reglas de compra, salida y duración. `STRATEGIES` son las que operan; `BENCH`, las suplentes |
| `lab/sessions.py` | El horario de la bolsa: feriados, medias ruedas y velas de media hora |
| `lab/risk.py` | Cuánto comprar y cómo se mueve el stop |
| `lab/backtest.py` | Simulación contra la historia, con costos |
| `lab/engine.py` | El bot: un ciclo cada 10 segundos |
| `lab/market.py`, `lab/exchange.py` | Velas y señales de cripto y de la bolsa, en vivo o repitiendo historia |
| `lab/broker*.py` | Alpaca de verdad y broker simulado |
| `lab/store.py` | El libro: base SQLite en `datos/` |
| `lab/runner.py`, `lab/__main__.py` | Arranque y comandos |
| `lab/bootstrap.py` | La instalación automática de la primera vez |
| `lab/panel/`, `tablero.py` | El tablero. Solo lee el libro; los botones dejan pedidos que cumple el bot |
| `config.toml` | Monedas, capital, riesgo y costos |

El backtest y el bot usan las mismas funciones (`prepare`, `strategies.py`, `risk.py`). Mantenelo así: es lo que hace creíble al backtest.

## Agregar una estrategia

1. Escribí la regla en `lab/strategies.py`: una función que recibe `View` (cripto) o `DayView` (ETF) y devuelve una lista de `Check`. Compra cuando se cumplen todos al cerrar la vela. Usá solo datos hasta esa vela; hay una prueba que detecta si mira el futuro. Las de ETF además llevan `session=Session(...)`: qué compran, cuándo deciden, cuánto ponen y cuándo salen. Copiá la que más se parezca.
2. Sumá un `Strategy(...)` a `STRATEGIES` con una `key` propia. No reutilices la de otra: el libro guarda la historia por `key`.
3. Corré `python3 -m lab backtest --estrategia CLAVE` y contá el neto por operación en cada período que muestra.
4. Corré las pruebas.
5. Reiniciá el bot para que la tome. Las cuentas virtuales sumadas no pueden superar el saldo de la cuenta paper.

## Datos para no reinventar

- Alpaca cripto: solo compra (no hay venta en corto), órdenes a mercado, límite y stop-límite, 0,25% de comisión por lado a mercado (la descuenta en la moneda comprada). Sumando la diferencia entre compra y venta, ida y vuelta cuesta 0,6% en BTC y ETH y 0,9% en SOL y XRP. Está medido moneda por moneda en `config.toml`: antes de sumar una, medila.
- Alpaca rechaza una compra si hay una venta esperando en la misma moneda. Por eso el bot retira los stops de respaldo, compra y los vuelve a poner.
- ETF: sin comisión; el costo es la diferencia entre compra y venta, y en `config.toml` va el doble de lo medido. Alpaca acepta fracciones solo en órdenes del día, así que el stop de respaldo cubre las acciones enteras. Con la bolsa cerrada las órdenes quedan en espera: el bot no manda ninguna hasta que abre.
- El simulador de Alpaca se satura cuando abre la bolsa: a los 6 minutos de abrir, una orden de ETF tardó más de uno en ejecutarse; a los 11, entre 1 y 8 segundos (medido el 28/12/2026). Por eso una orden espera hasta 5 minutos (`ORDER_TTL`): cancelarla y mandar otra la pone al final de la fila. Las de menos de una acción salen al instante.
- Datos de ETF: gratis se ven todas las bolsas hasta hace 15 minutos; lo más nuevo sale de una sola (IEX).
- Un error de conexión significa "no sé", nunca "la posición está cerrada".
- Las velas de Alpaca traen subas falsas por cotizaciones rotas. `without_spikes` las saca al bajarlas; no la quites.
- Ya se probaron más de 3.000 variantes en cripto y unas 150 en ETF. Los cruces de EMAs en 5 y 15 minutos pierden alrededor de 0,5% por operación en cripto, por los costos. El scalping de minutos en ETF tampoco tuvo ventaja. Lo descartado está en la página Exámenes.
- Los textos van en español rioplatense y los números como 1.234,56 (`lab/text.py`).
