"""Demo pública (/demo): cualquiera prueba la caja desde el navegador, sin Alexa y sin claves.

Escribe o dice el pedido, se entiende con el mismo código que usa la skill y sale un QR CoDi
real. Para que sea seguro dejarla abierta:
- El cobro siempre es de DEMO_PESOS (1 peso), sin importar el pedido. El navegador no manda montos.
- Los folios empiezan con DM-: no salen en la pantalla del negocio ni en lo que responde Alexa.
- Hay límite por visitante y por día (cada QR es una llamada a Pey).
- No pide datos de quien la usa ni guarda lo que escribe; la IP solo se usa para contar intentos.
"""

import re
from collections import OrderedDict, deque
from decimal import Decimal
from typing import Any

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from . import catalogo, pedidos, tiempo
from .db import Cobro
from .esquemas import CobroEntrada
from .servicio import PREFIJO_DEMO, Contexto, ErrorCobro, a_salida, crear_cobro

DEMO_PESOS = Decimal("1.00")
POR_VISITANTE = 6  # cobros por visitante...
VENTANA_S = 600  # ...cada 10 minutos
POR_DIA = 200  # entre todos
MAX_CUERPO = 2048  # bytes
MAX_VISITANTES = 5000  # para que la memoria no crezca sin límite

_SALUDO = re.compile(
    r"^(?:(?:hola|oye)\W+)?(?:alexa\W+)?(?:dile a mi cajero\s+)?(?:que\s+)?(?:(?:le|me)\s+)?"
    r"(?:(?:cobra|cobre|cobrar|c[oó]brale|c[oó]brame|dame|quiero|agrega)\s+)?",
    re.IGNORECASE,
)
_MONTO = re.compile(r"^(un|[0-9]{1,5}(?:\.[0-9]{1,2})?)\s+pesos?\b(?:\s+(?:al?|para)\s+.*)?$", re.IGNORECASE)
_A_ALGUIEN = re.compile(r"\s+a\s+[^\W\d_]+$")


class PedidoDemo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    texto: str = Field(min_length=1, max_length=120)


class LimiteDemo:
    """Cuenta los cobros de cada visitante en memoria. El tope del día se cuenta en la base."""

    def __init__(self) -> None:
        self._visitantes: OrderedDict[str, deque[int]] = OrderedDict()
        self._en_curso = 0

    def entrar(self, ctx: Contexto, visitante: str) -> None:
        ahora = tiempo.ahora()
        usos = self._visitantes.setdefault(visitante, deque())
        self._visitantes.move_to_end(visitante)
        while len(self._visitantes) > MAX_VISITANTES:
            self._visitantes.popitem(last=False)
        while usos and usos[0] <= ahora - VENTANA_S:
            usos.popleft()
        if len(usos) >= POR_VISITANTE:
            raise ErrorCobro(429, "Ya hiciste varios cobros de prueba. Espera unos minutos e intenta otra vez.")
        with ctx.sesiones() as s:
            hoy = s.scalar(
                select(func.count(Cobro.id)).where(Cobro.folio.like(f"{PREFIJO_DEMO}%"), Cobro.creado_en > ahora - 86400)
            )
        if hoy + self._en_curso >= POR_DIA:
            raise ErrorCobro(429, "La demo llegó a su límite de hoy. Puedes ver el cobro completo en el video.")
        usos.append(ahora)
        self._en_curso += 1

    def salir(self) -> None:
        self._en_curso -= 1


def visitante(request: Request) -> str:
    # En Render todo entra por Cloudflare, que escribe este header y no deja que el visitante lo falsee
    # (X-Forwarded-For sí se puede inventar). En local no existe y se usa la IP directa.
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")


def entender(lista: list[catalogo.Renglon], texto: str) -> tuple[list[dict[str, Any]], Decimal]:
    """Lo que se pidió -> (renglones para mostrar, total). Acepta productos o "50 pesos"."""
    texto = _SALUDO.sub("", " ".join(texto.split()).strip(" .!¡¿?«»\""), count=1)
    if m := _MONTO.match(texto):
        monto = Decimal("1" if m[1].lower() == "un" else m[1]).quantize(Decimal("0.01"))
        if monto <= 0:
            raise pedidos.ErrorPedido("El monto debe ser mayor a cero.")
        return [{"nombre": "Cobro por monto", "cantidad": 1, "precio": str(monto)}], monto
    if not catalogo.contiene(lista, texto):
        texto = _A_ALGUIEN.sub("", texto)
    trozos = pedidos.separar_productos(lista, texto)
    if not trozos:
        raise pedidos.ErrorPedido("Escribe qué quieres cobrar.")
    pedido = pedidos.entender(lista, [("", t) for t in trozos])
    return [{"nombre": r.nombre, "cantidad": n, "precio": str(r.precio)} for r, n in pedido], pedidos.total(pedido)


async def cobrar(ctx: Contexto, limite: LimiteDemo, quien: str, texto: str) -> dict[str, Any]:
    try:
        renglones, total = entender(catalogo.listar(ctx.sesiones), texto)
    except pedidos.ErrorPedido as exc:
        raise ErrorCobro(422, str(exc)) from exc
    limite.entrar(ctx, quien)
    try:
        cobro = await crear_cobro(
            ctx, CobroEntrada(monto=DEMO_PESOS, cliente="Demo", concepto="Prueba Caja de voz", canal="qr"), prefijo=PREFIJO_DEMO
        )
    except ErrorCobro as exc:  # sin detalles de Pey: aquí contesta a desconocidos
        raise ErrorCobro(502, "No se pudo crear el QR en este momento. Intenta de nuevo en un minuto.") from exc
    finally:
        limite.salir()
    return {"pedido": renglones, "total": str(total), "cobro": a_salida(cobro), "ahora": tiempo.ahora(), "modo": ctx.pey.modo}
