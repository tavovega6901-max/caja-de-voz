"""Reloj de la app en segundos Unix (igual que Pey). Las pruebas lo pueden reemplazar."""

import time


def ahora() -> int:
    return int(time.time())
