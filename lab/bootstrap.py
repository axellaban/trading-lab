"""La primera vez prepara todo solo: instala lo que falta en la carpeta .venv y sigue desde ahí.

Así alcanza con un comando para abrir el tablero, sin crear ni activar nada a mano.
Usa únicamente lo que Python ya trae, porque corre antes de que haya algo instalado.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = ROOT / ".venv"
NEEDS = ROOT / "requirements.txt"
WINDOWS = os.name == "nt"
COMMAND = f"{'py' if WINDOWS else 'python3'} -m lab"  # cómo se llama al laboratorio desde una terminal
ALREADY = "LAB_PREPARADO"  # se lo pasa al segundo arranque, para no quedar dando vueltas si la instalación está rota


def _numbers(text: str) -> list[int]:
    return [int(n) for n in re.findall(r"\d+", text)[:3]]


def missing() -> list[str]:
    """Los paquetes de requirements.txt que no están, o que son de otra versión."""
    out = []
    asked = re.findall(r"^([A-Za-z][\w.-]*)(?:>=([\d.]+))?(?:,<([\d.]+))?", NEEDS.read_text(encoding="utf-8"), re.MULTILINE)
    for name, low, high in asked:
        try:
            have = _numbers(version(name) or "")
        except PackageNotFoundError:
            out.append(name)
            continue
        if have < _numbers(low) or (high and have >= _numbers(high)):
            out.append(name)
    return out


def _install(python: Path) -> None:
    if not python.exists():
        ours = not ENV.exists()
        try:
            subprocess.run([sys.executable, "-m", "venv", str(ENV)], check=True)
        except (OSError, subprocess.CalledProcessError, KeyboardInterrupt):
            if ours:  # a medio hacer no sirve, y la próxima vez parecería listo
                shutil.rmtree(ENV, ignore_errors=True)
            raise
    subprocess.run([str(python), "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-r", str(NEEDS)], check=True)


def run_inside(args: list[str]) -> int:
    """Corre el mismo comando con el Python de .venv. Si todavía no está listo, primero lo prepara."""
    if os.environ.get(ALREADY):
        sys.exit("La instalación quedó a medias. Borrá la carpeta .venv y probá de nuevo.")
    python = ENV / ("Scripts/python.exe" if WINDOWS else "bin/python")
    mark, wanted = ENV / "listo.txt", hashlib.sha256(NEEDS.read_bytes()).hexdigest()
    if not (python.exists() and mark.exists() and mark.read_text() == wanted):
        print("Es la primera vez: instalo lo que hace falta en la carpeta .venv. Puede tardar un par de minutos...", flush=True)
        try:
            _install(python)
        except (OSError, subprocess.CalledProcessError):
            sys.exit("\nNo pude instalarlo. Fijate si hay internet y probá de nuevo. Si sigue igual, borrá la carpeta .venv.")
        except KeyboardInterrupt:
            sys.exit("\nCortado. La próxima vez sigue desde acá.")
        mark.write_text(wanted)
        print("Listo.\n", flush=True)
    order, env = [str(python), "-m", "lab", *args], {**os.environ, ALREADY: "1"}
    os.chdir(ROOT)
    if not WINDOWS:
        os.execve(python, order, env)  # este programa pasa a ser el otro
    child = subprocess.Popen(order, env=env)
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C lo atiende el otro, que necesita un momento para cerrar bien
    return child.wait()
