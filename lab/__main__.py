"""Comandos del laboratorio. Uso: python3 -m lab <comando> (en Windows, py -m lab <comando>)"""

from __future__ import annotations

import sys

if sys.version_info < (3, 11):
    sys.exit(f"Hace falta Python 3.11 o más nuevo (tenés {sys.version.split()[0]}). Bajalo de python.org.")

from .bootstrap import COMMAND, missing, run_inside

if missing():
    sys.exit(run_inside(sys.argv[1:]))

import argparse
import subprocess

from .backtest import PERIODS, REFERENCES, costs_text, run_all, save
from .broker import BrokerError
from .config import RESULTS, ROOT, KeysError, load_config
from .history import SOURCE, available, load_history
from .runner import DATABASES, DEMO_DAYS, CannotStart, connect, reset_paper, review, run_live, run_probe, run_replay
from .store import Store
from .strategies import BY_KEY, STRATEGIES
from .text import num, pct


def _bar(done: float) -> None:
    filled = int(done * 30)
    print(f"\r  [{'#' * filled}{'.' * (30 - filled)}] {done:4.0%}", end="", flush=True)


def revisar(args) -> int:
    cfg = load_config()
    store = Store(DATABASES["paper"])
    try:
        print("Reviso la conexión con Alpaca Paper:")
        ready = review(cfg, connect(cfg, store), store)
    finally:
        store.close()
    print(f"\nTodo listo. Seguí con: {COMMAND} probar" if ready else "\nHay que resolver los puntos marcados con ERROR.")
    return 0 if ready else 1


def probar(args) -> int:
    return 0 if run_probe(load_config()) else 1


def demo(args) -> int:
    print(f"El bot revive los últimos {args.dias} días de mercado real (tarda menos de un minuto)...")
    cfg = load_config()
    store = run_replay(cfg, DATABASES["demo"], days=args.dias, progress=_bar)
    print("\n")
    for s in STRATEGIES:
        if s.market == "bolsa" and not store.get("bolsa"):
            print(f"  {s.name:<24} sin precios de bolsa (el README explica por qué)")
            continue
        n = store.one("SELECT COUNT(*) AS n FROM positions WHERE strategy = ? AND status = 'cerrada'", s.key)["n"]
        print(f"  {s.name:<24} {n:>4} operaciones {num(store.realized(s.key), sign=True):>10} USD")
    store.close()
    print(f"\nMiralo en el tablero: {COMMAND} tablero")
    return 0


def bot(args) -> int:
    run_live(load_config(), "simulado" if args.simulado else "paper")
    return 0


def tablero(args) -> int:
    try:
        return subprocess.call([sys.executable, "-m", "streamlit", "run", str(ROOT / "tablero.py")], cwd=ROOT)
    except KeyboardInterrupt:
        return 0


def backtest(args) -> int:
    if args.guardar and args.estrategia:
        sys.exit("Para guardar hay que correr todas juntas (sin --estrategia).")
    chosen, show_exams = (BY_KEY[args.estrategia],) if args.estrategia else STRATEGIES, args.final or args.guardar
    cfg = load_config()
    symbols = available(cfg)
    if symbols == cfg.symbols and any(s.market == "bolsa" for s in chosen):
        chosen = tuple(s for s in chosen if s.market != "bolsa")
        if args.guardar or not chosen:
            sys.exit("Faltan los precios de bolsa: no vienen en el repositorio (el README explica por qué).")
        print("Sin precios de bolsa (el README explica por qué): pruebo solo las de cripto.")
    print("Leo el historial y simulo (unos segundos)...")
    result = run_all(load_history(symbols), cfg, SOURCE, chosen)
    summary = result["resumen"]
    print(f"Costos incluidos: {costs_text(summary)}.")
    print("El * marca un examen: años que nadie había mirado al inventar esa estrategia.")
    for key, period in PERIODS.items():
        print(f"\n{period.name}")
        print(f"  {'':<26} {'oper.':>6} {'resultado':>10} {'peor caída':>11} {'aciertos':>9} {'neto/oper.':>11}")
        for s in chosen:
            exam = s.market in period.exam
            label = f"{'*' if exam else ' '} {s.name}"
            if exam and not show_exams:
                print(f"  {label:<26} {'(examen)':>17}")
            else:
                _print_row(label, summary["estrategias"][s.key][key])
        if len(chosen) > 1 and (show_exams or not period.exam):
            _print_row("  TOTAL", summary["total"][key])
        for symbol, results in summary["referencias"].items():
            _print_row(f"  {REFERENCES[symbol]}", results[key])
    if args.guardar:
        save(result, RESULTS)
        print(f"\nGuardado en {RESULTS.name}/. El tablero ya muestra estos números.")
    elif not args.final:
        print("\nLos exámenes no se muestran a propósito: si los mirás mientras ajustás una idea, dejan de ser un examen.")
        print("Cuando termines de probar, y solo entonces, agregá --final")
    return 0


def _print_row(label: str, m: dict) -> None:
    row = f"  {label:<26} {num(m['operaciones']) if 'operaciones' in m else '':>6}"
    if m.get("operaciones") == 0:
        print(f"{row} {'no operó':>10}")
        return
    row += f" {pct(m['retorno']):>10} {pct(m['caida_max']):>11}"
    if "operaciones" in m:
        row += f" {pct(m['acierto'], 0, sign=False):>9} {pct(m['neto_por_operacion'], 2):>11}"
    print(row)


def reiniciar(args) -> int:
    if not args.confirmar:
        print("Esto vende TODO lo que haya en la cuenta paper, cancela sus órdenes y guarda el libro actual aparte.")
        print(f"Es dinero ficticio, pero no se puede deshacer. Si estás seguro: {COMMAND} reiniciar --confirmar")
        return 1
    reset_paper(load_config())
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog=COMMAND, description="Laboratorio de trading: siete estrategias a la vez, con dinero ficticio.")
    commands = parser.add_subparsers(dest="comando", required=True, metavar="comando")

    def add(action, text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(action.__name__, help=text, description=text)
        sub.set_defaults(action=action)
        return sub

    add(demo, "el bot revive los últimos meses en segundos (no necesita claves ni internet)").add_argument(
        "--dias", type=int, default=DEMO_DAYS, metavar="N", help=f"cuántos días (por defecto {DEMO_DAYS})"
    )
    add(tablero, "abre el tablero en el navegador")
    add(revisar, "controla claves, cuenta, horario de la bolsa y precios de Alpaca")
    add(probar, "compra y vende 25 USD ficticios de BTC, para ver que el camino funciona")
    add(bot, "prende el bot con todas las estrategias en Alpaca Paper").add_argument(
        "--simulado", action="store_true", help="sin claves ni cuenta de Alpaca (solo las de cripto, con precios reales)"
    )
    sub = add(backtest, "prueba las estrategias contra años de historia")
    sub.add_argument("--estrategia", choices=list(BY_KEY), metavar="CLAVE", help=f"una sola: {', '.join(BY_KEY)}")
    sub.add_argument("--final", action="store_true", help="muestra también los exámenes (una sola vez por idea)")
    sub.add_argument("--guardar", action="store_true", help="reemplaza los resultados que muestra el tablero")
    add(reiniciar, "empieza de cero: vacía la cuenta paper y abre un libro nuevo").add_argument("--confirmar", action="store_true")

    args = parser.parse_args()
    try:
        return args.action(args)
    except PermissionError as error:  # Windows no deja borrar ni renombrar un archivo que otro programa tiene abierto
        print(f"\nNo se pudo: otro programa está usando {error.filename}. Cerrá el tablero y probá de nuevo.", file=sys.stderr)
        return 1
    except (KeysError, CannotStart, BrokerError, FileNotFoundError, ValueError) as error:
        print(f"\nNo se pudo: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCortado.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
