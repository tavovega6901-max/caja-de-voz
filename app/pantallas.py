"""Pantallas conectadas por WebSocket. Cuando pasa algo, se les avisa a todas."""

import logging
from typing import Any

from fastapi import WebSocket

log = logging.getLogger(__name__)


MAX_PANTALLAS = 200  # la pantalla es pública: que nadie agote la memoria abriendo conexiones


class HubPantallas:
    def __init__(self) -> None:
        self._conexiones: set[WebSocket] = set()

    async def conectar(self, ws: WebSocket) -> bool:
        if len(self._conexiones) >= MAX_PANTALLAS:
            await ws.close(code=1013)  # "intenta más tarde"
            return False
        await ws.accept()
        self._conexiones.add(ws)
        return True

    def desconectar(self, ws: WebSocket) -> None:
        self._conexiones.discard(ws)

    async def difundir(self, mensaje: dict[str, Any]) -> None:
        for ws in list(self._conexiones):
            try:
                await ws.send_json(mensaje)
            except Exception:  # pantalla cerrada a medio envío
                self.desconectar(ws)
