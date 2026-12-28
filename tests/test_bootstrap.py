"""El primer arranque: que prepare todo solo, una única vez, y que nunca quede dando vueltas."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from lab import bootstrap


class Reemplazado(BaseException):
    """En la compu de verdad, después de execve este programa ya no existe: pasó a ser el otro."""


@pytest.fixture
def compu(tmp_path, monkeypatch):
    """Una compu recién estrenada. Anota lo que se habría ejecutado, sin instalar nada de verdad."""
    needs = tmp_path / "requirements.txt"
    needs.write_text("# comentario\npytest>=1\nno-existe-este-paquete>=1,<2\n", encoding="utf-8")
    ran: list[list[str]] = []

    def run(order, check):
        ran.append(order)
        if "venv" in order:
            for name in ("bin/python", "Scripts/python.exe"):
                (tmp_path / ".venv" / name).parent.mkdir(parents=True, exist_ok=True)
                (tmp_path / ".venv" / name).touch()

    def execve(python, order, env):
        ran.append([*order, env[bootstrap.ALREADY]])
        raise Reemplazado

    monkeypatch.setattr(bootstrap, "NEEDS", needs)
    monkeypatch.setattr(bootstrap, "ENV", tmp_path / ".venv")
    monkeypatch.setattr(bootstrap, "ROOT", tmp_path)
    monkeypatch.setattr(bootstrap, "WINDOWS", False)
    monkeypatch.setattr(bootstrap.subprocess, "run", run)
    monkeypatch.setattr(bootstrap.os, "execve", execve)
    monkeypatch.delenv(bootstrap.ALREADY, raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path, ran


def arrancar(*args) -> None:
    with pytest.raises(Reemplazado):
        bootstrap.run_inside(list(args))


@pytest.mark.parametrize(
    "asked, wrong",
    [("pytest>=1", False), ("pytest", False), ("pytest>=999", True), ("pytest>=1,<2", True), ("no-existe-este-paquete", True), ("# pytest>=999", False)],
)
def test_reconoce_lo_que_falta_y_lo_que_es_de_otra_version(compu, asked, wrong):
    bootstrap.NEEDS.write_text(f"{asked}\n", encoding="utf-8")
    assert bool(bootstrap.missing()) == wrong


def test_lo_que_pide_el_proyecto_esta_bien_escrito():
    """Si una línea de requirements.txt no se entendiera, el arranque no notaría que falta."""
    lines = [x for x in (Path(__file__).parent.parent / "requirements.txt").read_text(encoding="utf-8").splitlines() if x and x[0] != "#"]
    assert len(lines) >= 6 and bootstrap.missing() == []


def test_instala_una_sola_vez_y_corre_lo_que_le_pidieron(compu, monkeypatch):
    folder, ran = compu
    arrancar("demo", "--dias", "30")
    python = str(folder / ".venv/bin/python")
    assert [ran[0][1:3], ran[1][:4]] == [["-m", "venv"], [python, "-m", "pip", "install"]]
    assert ran[2:] == [[python, "-m", "lab", "demo", "--dias", "30", "1"]]

    ran.clear()
    arrancar("tablero")
    assert ran == [[python, "-m", "lab", "tablero", "1"]]

    ran.clear()
    bootstrap.NEEDS.write_text("otro-paquete>=3\n", encoding="utf-8")  # cambió lo que hace falta: instala de nuevo
    arrancar("tablero")
    assert [o[2] for o in ran] == ["pip", "lab"]


def test_sin_internet_lo_dice_y_la_proxima_vez_reintenta(compu, monkeypatch, capsys):
    folder, ran = compu
    works = bootstrap.subprocess.run

    def fails(order, check):
        if "pip" in order:
            raise subprocess.CalledProcessError(1, order)
        works(order, check)

    monkeypatch.setattr(bootstrap.subprocess, "run", fails)
    with pytest.raises(SystemExit, match="Fijate si hay internet"):
        bootstrap.run_inside(["tablero"])
    assert not (folder / ".venv/listo.txt").exists()

    monkeypatch.setattr(bootstrap.subprocess, "run", works)
    ran.clear()
    arrancar("tablero")
    assert [o[2] for o in ran] == ["pip", "lab"]


def test_si_no_puede_crear_la_carpeta_no_la_deja_a_medias(compu, monkeypatch):
    folder, _ = compu

    def half_made(order, check):
        (folder / ".venv/bin").mkdir(parents=True)
        (folder / ".venv/bin/python").touch()
        raise subprocess.CalledProcessError(1, order)

    monkeypatch.setattr(bootstrap.subprocess, "run", half_made)
    with pytest.raises(SystemExit, match="No pude instalarlo"):
        bootstrap.run_inside(["tablero"])
    assert not (folder / ".venv").exists()


def test_si_despues_de_instalar_sigue_faltando_algo_no_da_vueltas(compu, monkeypatch):
    monkeypatch.setenv(bootstrap.ALREADY, "1")
    with pytest.raises(SystemExit, match="Borrá la carpeta .venv"):
        bootstrap.run_inside(["tablero"])
    assert compu[1] == []


def test_en_windows_espera_al_programa_y_devuelve_su_resultado(compu, monkeypatch):
    folder, ran = compu

    class Child:
        def __init__(self, order, env):
            ran.append(order)

        def wait(self):
            return 7

    monkeypatch.setattr(bootstrap, "WINDOWS", True)
    monkeypatch.setattr(bootstrap.subprocess, "Popen", Child)
    monkeypatch.setattr(bootstrap.signal, "signal", lambda *_: None)
    assert bootstrap.run_inside(["bot"]) == 7
    assert ran[-1] == [str(folder / ".venv/Scripts/python.exe"), "-m", "lab", "bot"]
