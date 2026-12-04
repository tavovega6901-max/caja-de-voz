"""Pantallas conectadas por WebSocket. Cuando pasa algo, se les avisa a todas."""

import logging
from typing import Any

from fastapi import WebSocket

log = logging.getLogger(__name__)


class HubPantallas:
    def __init__(self) -> None:
        self._conexiones: set[WebSocket] = set()

    async def conectar(self, ws: WebSocket) -> None:
        await ws.accept()
        self._conexiones.add(ws)

    def desconectar(self, ws: WebSocket) -> None:
        self._conexiones.discard(ws)

    async def difundir(self, mensaje: dict[str, Any]) -> None:
        for ws in list(self._conexiones):
            try:
                await ws.send_json(mensaje)
            except Exception:  # pantalla cerrada a medio envío
                self.desconectar(ws)
