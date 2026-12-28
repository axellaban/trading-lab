import pytest

from lab.config import load_config
from lab.history import available


def pide_bolsa() -> None:
    """Los precios de bolsa no vienen en el repositorio. Sin ellos, las pruebas que los usan se saltean."""
    cfg = load_config()
    if available(cfg) == cfg.symbols:
        pytest.skip("faltan los precios de bolsa: no vienen en el repositorio")
