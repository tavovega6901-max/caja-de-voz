"""Interfaz común de Pey. El resto de la app solo habla con PeyClient,
nunca sabe si por debajo está el simulado o el real.

Contrato tomado de https://docs.pey.mx/openapi.json (versión 2026-10-20):
- POST /codi/qr  -> {id (IDC), qrString, qrImage}
- POST /codi/pn  -> {transactionId, codiId}
- GET  /transaction/{id} -> {status: PENDING | PAID, ...}
- Webhooks firmados con Standard Webhooks: codi.qr.payment_received / codi.pn.payment_received
Montos: números decimales en pesos MXN (no centavos).
"""

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from standardwebhooks.webhooks import Webhook

LARGO_MAXIMO_CONCEPTO = 40  # la spec de /codi/qr dice "Maximum 40 characters"


@dataclass(frozen=True)
class QrCreado:
    id: str  # IDC asignado por Banxico
    qr_string: str  # se codifica tal cual en la imagen del QR


@dataclass(frozen=True)
class PushCreado:
    transaction_id: str  # ULID de Pey
    codi_id: str  # folio Banxico de 20 dígitos


class PeyError(Exception):
    """Error devuelto por Pey (sobre {"error": {message, type, requestId}}) o de red."""

    def __init__(self, mensaje: str, *, tipo: str | None = None, request_id: str | None = None, status: int | None = None):
        super().__init__(mensaje)
        self.tipo = tipo
        self.request_id = request_id
        self.status = status


class MontoExcedeTope(PeyError):
    """El cliente real se niega a cobrar más de PEY_MAX_PESOS (Pey no tiene sandbox)."""


class FirmaInvalida(Exception):
    """El webhook no viene firmado con nuestro secreto, o está alterado o es viejo."""


def pesos_a_pey(monto: Decimal) -> float:
    """Pey recibe pesos decimales con 2 decimales, p. ej. 200.5 -> 200.5, 0.01 -> 0.01."""
    return float(monto.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def verificar_firma(webhook: Webhook, cuerpo: bytes, headers: Mapping[str, str]) -> dict[str, Any]:
    """Verifica la firma Standard Webhooks sobre el cuerpo CRUDO y regresa el JSON."""
    try:
        evento = webhook.verify(cuerpo, dict(headers))
    except Exception as exc:  # la librería lanza varios tipos; todos significan "no confiable"
        raise FirmaInvalida(str(exc)) from exc
    if not isinstance(evento, dict):
        raise FirmaInvalida("El cuerpo del webhook no es un objeto JSON")
    return evento


class PeyClient(ABC):
    modo: str

    @abstractmethod
    async def crear_qr(
        self, *, monto: Decimal, concepto: str, num_ref: str, expiracion_s: int, metadata: dict[str, str]
    ) -> QrCreado: ...

    @abstractmethod
    async def crear_push(
        self,
        *,
        monto: Decimal,
        telefono: str,
        concepto: str,
        num_ref: str,
        expiracion_s: int,
        metadata: dict[str, str],
    ) -> PushCreado: ...

    @abstractmethod
    def verificar_webhook(self, cuerpo: bytes, headers: Mapping[str, str]) -> dict[str, Any]:
        """Regresa el evento si la firma es válida; si no, lanza FirmaInvalida."""

    @abstractmethod
    async def transaccion_pagada(self, transaction_id: str) -> bool:
        """Confirma con la API (fuente de verdad) que la transacción está PAID."""

    async def cerrar(self) -> None:
        return None
