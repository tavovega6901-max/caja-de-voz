"""Defensas comunes a todas las rutas: cabeceras del navegador y límite de tamaño de las peticiones."""

import base64
import hashlib
import re
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse

MAX_CUERPO = 256 * 1024  # Alexa y Pey mandan unos pocos KB

CABECERAS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), geolocation=(), payment=(), microphone=(self)",
    "Strict-Transport-Security": "max-age=31536000",
}


async def leer_cuerpo(request: Request, maximo: int = MAX_CUERPO, mensaje: str = "Petición demasiado grande.") -> bytes:
    """El cuerpo crudo, sin dejar que alguien llene la memoria con una petición enorme."""
    cuerpo = bytearray()
    async for parte in request.stream():
        cuerpo += parte
        if len(cuerpo) > maximo:
            raise HTTPException(413, mensaje)
    return bytes(cuerpo)


def pagina(archivo: Path) -> HTMLResponse:
    """Página con CSP: solo corre el script que viene en el archivo (por su hash); nada inyectado."""
    html = archivo.read_text(encoding="utf-8")  # normaliza saltos de línea, igual que el navegador
    hashes = " ".join(
        f"'sha256-{base64.b64encode(hashlib.sha256(s.encode()).digest()).decode()}'"
        for s in re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    )
    csp = (
        f"default-src 'none'; script-src {hashes}; style-src 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    )
    return HTMLResponse(html, headers={"Cache-Control": "no-store", "Content-Security-Policy": csp})
