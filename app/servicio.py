"""Lógica de negocio: crear cobros y aplicar pagos que avisa Pey.

La usan las rutas HTTP hoy y la skill de Alexa en la Etapa 2.
"""

import json
import logging
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from . import tiempo
from .config import Settings
from .db import Cobro, EventoWebhook
from .esquemas import CobroEntrada, CobroSalida
from .pantallas import HubPantallas
from .pey import FirmaInvalida, MontoExcedeTope, PeyClient, PeyError

log = logging.getLogger(__name__)

ALFABETO_FOLIO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # sin 0/O ni 1/I/L para leerlo en voz alta
TIPOS_PAGO = {"codi.qr.payment_received": "qr", "codi.pn.payment_received": "push"}
ESTADOS_PAGADOS = {"pagado", "pago_incompleto"}
PREFIJO_CAJA = "CV-"
PREFIJO_DEMO = "DM-"  # cobros de /demo: no salen en la pantalla del negocio ni en Alexa
DATOS_UTILES_EVENTO = ("type", "transactionId", "codiQrId", "amount", "datePaid", "numRef")


@dataclass
class Contexto:
    settings: Settings
    sesiones: sessionmaker
    pey: PeyClient
    hub: HubPantallas = field(default_factory=HubPantallas)


class ErrorCobro(Exception):
    def __init__(self, status_code: int, mensaje: str):
        super().__init__(mensaje)
        self.status_code = status_code
        self.mensaje = mensaje


# ---------- utilidades ----------


def a_centavos(monto: Decimal) -> int:
    return int((monto * 100).to_integral_value())


def a_pesos(centavos: int) -> Decimal:
    return (Decimal(centavos) / 100).quantize(Decimal("0.01"))


def enmascarar_telefono(telefono: str | None) -> str | None:
    return f"******{telefono[-4:]}" if telefono else None


def enmascarar_id(valor: str | None) -> str | None:
    """La pantalla es pública: con la clave de rastreo completa se puede consultar el SPEI en Banxico."""
    return f"••••{valor[-4:]}" if valor else None


def estado_efectivo(cobro: Cobro, ahora: int | None = None) -> str:
    ahora = tiempo.ahora() if ahora is None else ahora
    if cobro.estado == "pendiente" and ahora >= cobro.expira_en:
        return "expirado"
    return cobro.estado


def a_salida(cobro: Cobro) -> dict[str, Any]:
    return CobroSalida(
        folio=cobro.folio,
        monto=str(a_pesos(cobro.monto_centavos)),
        cliente=cobro.cliente,
        concepto=cobro.concepto,
        canal=cobro.canal,
        telefono=enmascarar_telefono(cobro.telefono),
        estado=estado_efectivo(cobro),
        creado_en=cobro.creado_en,
        expira_en=cobro.expira_en,
        pagado_en=cobro.pagado_en,
        monto_pagado=str(a_pesos(cobro.monto_pagado_centavos)) if cobro.monto_pagado_centavos is not None else None,
        clave_rastreo=enmascarar_id(cobro.clave_rastreo),
        transaccion=enmascarar_id(cobro.pey_transaction_id),
        qr_url=f"/cobros/{cobro.folio}/qr.svg" if cobro.canal == "qr" and cobro.qr_string else None,
    ).model_dump()


def mensaje_pantalla(ctx: Contexto, evento: str, cobro: Cobro | None) -> dict[str, Any]:
    return {
        "evento": evento,
        "cobro": a_salida(cobro) if cobro else None,
        "modo": ctx.pey.modo,
        "ahora": tiempo.ahora(),
    }


def _nuevo_folio(sesion, prefijo: str) -> str:
    while True:
        folio = prefijo + "".join(secrets.choice(ALFABETO_FOLIO) for _ in range(6))
        if sesion.scalar(select(Cobro.id).where(Cobro.folio == folio)) is None:
            return folio


def buscar_por_folio(ctx: Contexto, folio: str) -> Cobro | None:
    with ctx.sesiones() as s:
        return s.scalar(select(Cobro).where(Cobro.folio == folio))


def ultimo_cobro_visible(ctx: Contexto) -> Cobro | None:
    with ctx.sesiones() as s:
        return s.scalar(
            select(Cobro)
            .where(Cobro.estado.in_(["pendiente", *ESTADOS_PAGADOS]), Cobro.folio.like(f"{PREFIJO_CAJA}%"))
            .order_by(Cobro.id.desc())
            .limit(1)
        )


def ultimo_cobro(ctx: Contexto, cliente: str | None = None) -> Cobro | None:
    """El cobro más reciente (opcionalmente de un cliente), para EstadoIntent."""
    consulta = select(Cobro).where(Cobro.estado != "creando", Cobro.folio.like(f"{PREFIJO_CAJA}%"))
    if cliente:
        consulta = consulta.where(func.lower(Cobro.cliente) == cliente.strip().lower())
    with ctx.sesiones() as s:
        return s.scalar(consulta.order_by(Cobro.id.desc()).limit(1))


# ---------- crear cobro ----------


async def crear_cobro(ctx: Contexto, entrada: CobroEntrada, prefijo: str = PREFIJO_CAJA) -> Cobro:
    ahora = tiempo.ahora()
    expiracion = ctx.settings.cobro_expiracion_segundos

    # 1) Se guarda ANTES de llamar a Pey: si Pey falla, queda rastro del intento.
    with ctx.sesiones() as s:
        folio = _nuevo_folio(s, prefijo)
        cobro = Cobro(
            folio=folio,
            monto_centavos=a_centavos(entrada.monto),
            cliente=entrada.cliente,
            concepto=(entrada.concepto or f"Caja de voz {folio}")[:40],
            canal=entrada.canal,
            telefono=entrada.telefono,
            estado="creando",
            creado_en=ahora,
            expira_en=ahora + expiracion,
        )
        s.add(cobro)
        s.flush()
        cobro.num_ref = str(cobro.id % 10_000_000)  # Pey: numRef de 1 a 7 dígitos
        s.commit()

    metadata = {"folio": cobro.folio, "origen": "caja-de-voz"}
    monto = a_pesos(cobro.monto_centavos)

    # 2) Se pide a Pey (simulado o real).
    try:
        if cobro.canal == "qr":
            qr = await ctx.pey.crear_qr(
                monto=monto, concepto=cobro.concepto, num_ref=cobro.num_ref, expiracion_s=expiracion, metadata=metadata
            )
            cambios = {"pey_id": qr.id, "qr_string": qr.qr_string}
        else:
            push = await ctx.pey.crear_push(
                monto=monto,
                telefono=cobro.telefono,
                concepto=cobro.concepto,
                num_ref=cobro.num_ref,
                expiracion_s=expiracion,
                metadata=metadata,
            )
            cambios = {"pey_id": push.transaction_id, "pey_codi_id": push.codi_id}
        cambios["estado"] = "pendiente"
    except MontoExcedeTope as exc:
        _actualizar(ctx, cobro.id, estado="rechazado", error=str(exc)[:200])
        raise ErrorCobro(422, str(exc)) from exc
    except PeyError as exc:
        log.error("Pey rechazó el cobro %s: tipo=%s requestId=%s status=%s", cobro.folio, exc.tipo, exc.request_id, exc.status)
        _actualizar(ctx, cobro.id, estado="error", error=f"{exc.tipo or 'ERROR'} requestId={exc.request_id}"[:200])
        raise ErrorCobro(502, f"Pey no pudo crear el cobro ({exc.tipo or 'error'}).") from exc

    cobro = _actualizar(ctx, cobro.id, **cambios)
    log.info("Cobro %s creado: $%s por %s a %s", cobro.folio, monto, cobro.canal, cobro.cliente)

    # 3) Se avisa a las pantallas del negocio.
    if prefijo == PREFIJO_CAJA:
        await ctx.hub.difundir(mensaje_pantalla(ctx, "cobro_creado", cobro))
    return cobro


def _actualizar(ctx: Contexto, cobro_id: int, **cambios) -> Cobro:
    with ctx.sesiones() as s:
        cobro = s.get(Cobro, cobro_id)
        for campo, valor in cambios.items():
            setattr(cobro, campo, valor)
        s.commit()
        return cobro


# ---------- webhooks ----------


@dataclass
class RespuestaWebhook:
    status: int
    cuerpo: dict[str, Any]


class ErrorTransitorio(Exception):
    """Algo que puede arreglarse solo; respondemos 503 para que Pey reintente."""


def _sin_datos_bancarios(evento: dict[str, Any]) -> dict[str, Any]:
    """Solo lo necesario para rastrear un problema. Pey manda CLABE y otros datos del pago en
    metadata: no se guardan, ni los que conocemos ni los que agregue después."""
    return {k: evento[k] for k in DATOS_UTILES_EVENTO if isinstance(evento.get(k), (str, int, float))}


async def recibir_webhook(ctx: Contexto, cuerpo: bytes, headers: Mapping[str, str]) -> RespuestaWebhook:
    # 1) Firma (sobre el cuerpo crudo). Sin firma válida no se toca nada.
    try:
        evento = ctx.pey.verificar_webhook(cuerpo, headers)
    except FirmaInvalida as exc:
        log.warning("Webhook rechazado por firma inválida: %s", exc)
        return RespuestaWebhook(401, {"detail": "Firma inválida"})

    webhook_id = {k.lower(): v for k, v in headers.items()}["webhook-id"]
    tipo = str(evento.get("type", ""))[:60]

    # 2) Idempotencia por webhook-id: si ya se procesó, no se repite.
    with ctx.sesiones() as s:
        existente = s.scalar(select(EventoWebhook).where(EventoWebhook.webhook_id == webhook_id))
        if existente and existente.procesado_en:
            return RespuestaWebhook(200, {"resultado": "duplicado"})
        if not existente:
            s.add(
                EventoWebhook(
                    webhook_id=webhook_id,
                    tipo=tipo,
                    recibido_en=tiempo.ahora(),
                    payload=json.dumps(_sin_datos_bancarios(evento)),
                )
            )
            try:
                s.commit()
            except IntegrityError:
                return RespuestaWebhook(200, {"resultado": "duplicado"})

    # 3) Aplicar. Si algo transitorio falla, 503 y el evento queda sin procesar para el reintento.
    try:
        resultado, cobro = await _aplicar_pago(ctx, evento)
    except (ErrorTransitorio, PeyError) as exc:
        log.error("No se pudo aplicar el webhook %s: %s", webhook_id, exc)
        return RespuestaWebhook(503, {"detail": "Reintentar más tarde"})

    with ctx.sesiones() as s:
        registro = s.scalar(select(EventoWebhook).where(EventoWebhook.webhook_id == webhook_id))
        registro.procesado_en = tiempo.ahora()
        registro.resultado = resultado
        s.commit()

    if resultado in ESTADOS_PAGADOS and cobro is not None and cobro.folio.startswith(PREFIJO_CAJA):
        await ctx.hub.difundir(mensaje_pantalla(ctx, "cobro_pagado", cobro))
    return RespuestaWebhook(200, {"resultado": resultado, "folio": cobro.folio if cobro else None})


async def _aplicar_pago(ctx: Contexto, evento: dict[str, Any]) -> tuple[str, Cobro | None]:
    canal = TIPOS_PAGO.get(evento.get("type"))
    if canal is None:
        return "ignorado", None

    transaction_id = evento.get("transactionId")
    if not isinstance(transaction_id, str) or not transaction_id:
        return "invalido", None
    pey_id = evento.get("codiQrId") if canal == "qr" else transaction_id
    externo = (evento.get("metadata") or {}).get("externalMetadata") or {}
    folio = externo.get("folio") if isinstance(externo, dict) else None

    with ctx.sesiones() as s:
        cobro = s.scalar(select(Cobro).where(Cobro.folio == str(folio))) if folio else None
        if cobro is None and pey_id:
            cobro = s.scalar(select(Cobro).where(Cobro.pey_id == str(pey_id)))
    if cobro is None:
        log.warning("Pago %s sin cobro conocido (tipo=%s)", transaction_id, evento.get("type"))
        return "sin_cobro", None
    if pey_id and cobro.pey_id and str(pey_id) != cobro.pey_id:
        log.warning("Pago %s dice ser del folio %s pero el id de Pey no coincide", transaction_id, cobro.folio)
        return "no_coincide", cobro
    if cobro.pey_transaction_id == transaction_id:
        return "ya_aplicado", cobro
    if cobro.estado in ESTADOS_PAGADOS:
        log.warning("Pago extra %s sobre el folio %s ya pagado: revisar devolución", transaction_id, cobro.folio)
        return "pago_extra", cobro

    # El webhook es la señal; la API de Pey es la fuente de verdad.
    if not await ctx.pey.transaccion_pagada(transaction_id):
        raise ErrorTransitorio(f"Pey aún no reporta PAID la transacción {transaction_id}")

    try:
        pagado_centavos = a_centavos(Decimal(str(evento.get("amount"))))
    except (InvalidOperation, ValueError):
        return "invalido", cobro
    fecha = evento.get("datePaid")
    clave = (evento.get("metadata") or {}).get("trackingKey")

    with ctx.sesiones() as s:
        cobro = s.get(Cobro, cobro.id)
        cobro.estado = "pagado" if pagado_centavos >= cobro.monto_centavos else "pago_incompleto"
        cobro.monto_pagado_centavos = pagado_centavos
        cobro.pagado_en = int(fecha) if isinstance(fecha, (int, float)) else tiempo.ahora()
        cobro.pey_transaction_id = transaction_id
        cobro.clave_rastreo = str(clave)[:40] if clave else None
        try:
            s.commit()
        except IntegrityError:  # otro proceso aplicó la misma transacción al mismo tiempo
            return "ya_aplicado", cobro
    log.info("Folio %s %s: $%s", cobro.folio, cobro.estado, a_pesos(pagado_centavos))
    return cobro.estado, cobro
