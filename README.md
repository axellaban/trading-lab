# Laboratorio de trading

Siete estrategias compitiendo al mismo tiempo con **dinero ficticio** y precios reales: tres operan en la bolsa de Nueva York y cuatro en cripto. Cada una maneja su propia cuenta virtual de 10.000 USD, manda sus órdenes a [Alpaca Paper](https://alpaca.markets) y se compara con las demás en un tablero que corre en tu compu.

![El tablero](docs/tablero.png)

## Verlo andar

Necesitás [Python](https://www.python.org/downloads/) 3.11 o más nuevo. Abrí una terminal en esta carpeta y escribí:

```bash
python3 -m lab tablero     # en Windows: py -m lab tablero
```

La primera vez tarda un par de minutos, porque instala lo que necesita dentro de la carpeta (unos 500 MB). Después se abre el tablero en el navegador. Tocá **Crear la demo** y el bot revive los últimos 120 días de mercado real. No hacen falta claves ni cuenta.

Los precios históricos de la bolsa no vienen en este repositorio, porque Alpaca los da solo para uso personal. Sin ellos, la demo y el backtest usan las cuatro estrategias de cripto. En vivo, con tus claves, el bot corre las siete.

En Windows, todos los comandos de acá abajo van con `py` en lugar de `python3`.

## Conectarlo a Alpaca Paper

1. Creá una cuenta en Alpaca, entrá a la cuenta **Paper** y generá un par de claves en *API Keys*. Empiezan con `PK`.
2. Copiá `.env.example` como `.env` y pegá las dos claves.
3. Corré, en este orden:

```bash
python3 -m lab revisar    # ¿claves, saldo, reloj y precios en orden?
python3 -m lab probar     # compra 25 USD ficticios de BTC y los vende al minuto
python3 -m lab bot        # prende las estrategias; dejá la ventana abierta (Ctrl+C lo apaga)
```

El tablero va en otra terminal. Son dos programas separados a propósito: cerrar el navegador no apaga el bot.

¿Todavía sin cuenta? `python3 -m lab bot --simulado` usa precios en vivo y simula las órdenes. Solo corren las cuatro de cripto: Alpaca pide claves para dar los precios de la bolsa.

## Las estrategias

| Nombre | Opera | Compra cuando… | Dura | Primer examen | Último examen |
|---|---|---|---|---|---|
| **Cierre débil** | 5 ETF de bolsa | un índice está por cerrar en el 20% más bajo de su recorrido del día | unos 5 días | +15,5% | +14,2% |
| **Zona de ruido** | TQQQ y SQQQ | el Nasdaq se aleja de la apertura más de lo normal para esa hora, para arriba o para abajo | 2 horas | +34,2% | +12,4% |
| Noche de Bitcoin | IBIT | Bitcoin viene arriba de su media de 35 días y la bolsa está por cerrar | hasta que reabre | +36,2% | −1,7% |
| **Cruce de EMAs 20/50** | Cripto | la EMA 20 cruza arriba de la EMA 50 | unos 6 días | +198,6% | +3,1% |
| 3 EMAs con retroceso | Cripto | las EMAs 30/50/100 están ordenadas y el precio rebota en la EMA 30 | unos 7 días | +162,8% | −8,5% |
| Respiro en tendencia | Cripto | está arriba de la EMA 200, después de dos o tres velas de baja | unos 7 días | +187,1% | −3,0% |
| Pánico del día | Cripto | una moneda cae más de 12% en 12 horas, junto con BTC, y empieza a rebotar | hasta 24 h | +7,4% | +1,1% |

Un ETF es una canasta que se compra como una acción: SPY son las 500 empresas más grandes de Estados Unidos, TQQQ se mueve el triple que el Nasdaq, SQQQ el triple al revés, IBIT es Bitcoin.

Un **examen** son años que nadie había mirado al inventar esa estrategia, con costos incluidos. El último va de julio de 2025 a diciembre de 2026 y es el mismo para todas. El primero es enero de 2024 a junio de 2025 para las de bolsa, y noviembre de 2017 a febrero de 2021 para las de cripto. Ese segundo número está inflado, porque las monedas se eligieron hoy, sabiendo cuáles sobrevivieron: con solo BTC y ETH, las tres de EMAs habrían ganado entre 58% y 77%.

**En negrita, las tres que ganaron sus dos exámenes.** Son las primeras a seguir de cerca. Pero todavía no alcanza para dinero real: en el último examen las 7 juntas terminaron en +2,5%, mientras comprar SPY y esperar daba +21,8% y Bitcoin caía 53,4%. El detalle está en la página *Exámenes*, junto con todo lo que probamos y no funcionó.

## Antes de pensar en dinero real

Una estrategia tiene que cumplir las dos cosas:

1. Ganar en un backtest con costos, sobre un período que no se usó para ajustarla. Las tres en negrita ya lo hicieron.
2. Repetirlo en vivo con dinero ficticio: 2 o 3 meses y al menos 50 operaciones. El tablero lleva la cuenta en la columna *Evidencia*. Al ritmo de los exámenes, Zona de ruido llega a 50 en unos 3 meses, Cierre débil en 4 o 5, y Cruce de EMAs tarda casi un año.

## Cómo se cuida

- **Tamaño limitado.** En cripto, cada compra arriesga hasta 1% de su cuenta virtual. En bolsa, Cierre débil pone un quinto por ETF, Noche de Bitcoin la mitad, y Zona de ruido pone menos cuanto más nervioso está el mercado. Ninguna pide plata prestada.
- **Dos stops.** Uno lo maneja el bot; el otro queda guardado en Alpaca y vende aunque se corte la luz. Tiene límites: en cripto no sirve si el precio salta de golpe más de 3% por debajo, y en bolsa solo funciona con la bolsa abierta y cubre las acciones enteras, no las fracciones.
- **Freno diario.** La estrategia que pierde 5% en un día no compra más hasta el siguiente.
- **Memoria.** Anota cada orden antes de mandarla. Si se corta en el medio, al volver pregunta qué pasó y sigue; no compra dos veces lo mismo.
- **Solo ficticio.** Rechaza claves que no sean de paper.

## Lo que hay que saber

- **La compu tiene que quedar prendida, sin suspenderse.** Con el bot apagado no hay compras ni stops que suban; solo quedan los de respaldo.
- **La bolsa tiene horario:** de 9:30 a 16 de Nueva York, que en Argentina es de 11:30 a 18 (de marzo a noviembre, de 10:30 a 17). El bot conoce los feriados y los días que cierra antes.
- **Hace unas 12 operaciones por semana** entre las siete, y 7 de cada 10 son de las de bolsa. Con BTC en baja, las de EMAs pueden pasar meses sin comprar: en el último examen, las cuatro de cripto llegaron a estar 85 días quietas.
- **Los costos mandan.** En cripto, ida y vuelta cuesta entre 0,6% (BTC, ETH) y 0,9% (SOL, XRP), sumando la comisión y la diferencia entre compra y venta que tiene Alpaca. En los ETF no hay comisión y cuesta entre 0,02% y 0,05%.
- **El scalping de minutos no funcionó en ningún lado.** En cripto, 213 de 216 combinaciones de entre 5 minutos y 1 hora terminaron en rojo. En ETF, sin comisión, ninguna de 13 variantes tuvo ventaja.
- **El historial de cripto es de Binance**, no de Alpaca, y llega hasta el 26/12/2026. Con velas de Alpaca, de septiembre a diciembre se repiten 61 de las 71 compras. El de los ETF es de Alpaca, con todas las bolsas; en vivo el bot usa los datos gratuitos, que en la historia habrían cambiado 1 o 2 de cada 100 decisiones.
- **Nada de esto garantiza ganancias** ni es una recomendación de inversión.

## Mantenerlo al día

El proyecto vive en GitHub. En tu compu, abrí Claude Code en esta carpeta y pedíselo:

- **Para traer lo último:** "Traé los cambios de GitHub". Es `git pull`. Después cerrá y volvé a abrir el bot y el tablero, que si no siguen con la versión anterior.
- **Para guardar lo tuyo:** "Guardá mis cambios en GitHub".

Tus claves (`.env`) y tus operaciones (`datos/`) no se suben: quedan solo en tu compu, y una actualización no las toca.

## Cambiar cosas

- **Riesgo, monedas y capital:** `config.toml`.
- **Poner a jugar a una suplente:** hay tres (Rebote relámpago, Rebote de 3 horas y Caída en tendencia) que salieron del equipo por perder o empatar en 2017-2021. Están al final de `lab/strategies.py`, en `BENCH`: se pasan a `STRATEGIES` y listo.
- **Probar una idea sin programar:** la página *Laboratorio* del tablero.
- **Sumar una estrategia:** `lab/strategies.py`, o pedíselo a Claude Code con tus palabras (`CLAUDE.md` ya le explica el proyecto).
- **Controlar que nada se rompió:** `.venv/bin/python -m pytest` (en Windows, `.venv\Scripts\python -m pytest`).

| Comando | Para qué |
|---|---|
| `python3 -m lab demo` | Repite historia real en segundos |
| `python3 -m lab tablero` | Abre el tablero |
| `python3 -m lab revisar` | Controla la conexión con Alpaca |
| `python3 -m lab probar` | Orden de prueba de 25 USD ficticios |
| `python3 -m lab bot` | Prende el bot |
| `python3 -m lab backtest` | Prueba las estrategias contra años de historia |
| `python3 -m lab reiniciar` | Vacía la cuenta paper y empieza un libro nuevo |
