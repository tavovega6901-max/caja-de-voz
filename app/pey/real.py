"""Cliente REAL de Pey. Todo lo que hace es en PRODUCCIÓN (dinero real).

Defensas:
- Tope PEY_MAX_PESOS: un cobro mayor se rechaza antes de llamar a Pey.
- Nunca reintenta un POST (Pey no tiene idempotency key: un reintento podría
  mandar dos cobros al celular del cliente). Solo reintenta GET ante 5xx.
- La API key solo vive en el header Authorization; nunca se loguea.
"""

import asyncio
import logging
import re
import unicodedata
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

import httpx
from standardwebhooks.webhooks import Webhook

from .base import (
    LARGO_MAXIMO_CONCEPTO,
    MontoExcedeTope,
    PeyClient,
    PeyError,
    PushCreado,
    QrCreado,
    pesos_a_pey,
    verificar_firma,
)

log = logging.getLogger(__name__)

_PATRON_ID = re.compile(r"^[0-9A-Za-z]{1,64}$")


def _concepto_bancario(concepto: str) -> str:
    """Sin acentos ni símbolos raros ("1 x Café latte" -> "1 x Cafe latte"): no todas las apps
    de banco muestran bien esos caracteres. La pantalla sí conserva el nombre original."""
    ascii_ = unicodedata.normalize("NFKD", concepto).encode("ascii", "ignore").decode()
    return ascii_[:LARGO_MAXIMO_CONCEPTO].strip() or "Cobro"


class PeyClientReal(PeyClient):
    modo = "real"

    def __init__(
        self,
        *,
        api_key: str,
        webhook_secret: str,
        base_url: str,
        max_pesos: Decimal,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._max_pesos = max_pesos
        self._webhook = Webhook(webhook_secret)
        self._http = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            timeout=httpx.Timeout(20.0, connect=5.0),
            transport=transport,
        )

    # ---------- utilidades ----------

    def _validar_tope(self, monto: Decimal) -> None:
        if monto > self._max_pesos:
            raise MontoExcedeTope(
                f"El monto ${monto} excede el tope PEY_MAX_PESOS=${self._max_pesos}. "
                "Pey no tiene sandbox: todo cobro es real.",
                tipo="TOPE_LOCAL",
            )

    @staticmethod
    def _error_de(respuesta: httpx.Response) -> PeyError:
        try:
            error = (respuesta.json() or {}).get("error") or {}
        except ValueError:
            error = {}
        return PeyError(
            error.get("message") or f"Pey respondió HTTP {respuesta.status_code}",
            tipo=error.get("type"),
            request_id=error.get("requestId"),
            status=respuesta.status_code,
        )

    async def _post(self, ruta: str, cuerpo: dict[str, Any]) -> dict[str, Any]:
        try:
            respuesta = await self._http.post(ruta, json=cuerpo)
        except httpx.HTTPError as exc:
            # Sin reintento: no sabemos si Pey alcanzó a crear el cobro.
            raise PeyError(f"No se pudo completar la llamada a Pey ({type(exc).__name__})", tipo="RED") from exc
        if not respuesta.is_success:
            raise self._error_de(respuesta)
        return respuesta.json()

    async def _get(self, ruta: str, intentos: int = 3) -> dict[str, Any]:
        ultimo: PeyError | None = None
        for intento in range(intentos):
            try:
                respuesta = await self._http.get(ruta)
            except httpx.HTTPError as exc:
                ultimo = PeyError(f"Error de red con Pey ({type(exc).__name__})", tipo="RED")
            else:
                if respuesta.is_success:
                    return respuesta.json()
                ultimo = self._error_de(respuesta)
                if respuesta.status_code < 500:
                    raise ultimo
            await asyncio.sleep(0.5 * 2**intento)
        assert ultimo is not None
        raise ultimo

    # ---------- API ----------

    async def crear_qr(self, *, monto, concepto, num_ref, expiracion_s, metadata) -> QrCreado:
        self._validar_tope(monto)
        datos = await self._post(
            "/codi/qr",
            {
                "amount": pesos_a_pey(monto),
                "concept": _concepto_bancario(concepto),
                "expiration": expiracion_s,
                "numRef": num_ref,
                "generateImage": False,  # el QR lo dibujamos nosotros desde qrString
                "metadata": metadata,
            },
        )
        return QrCreado(id=datos["id"], qr_string=datos["qrString"])

    async def crear_push(self, *, monto, telefono, concepto, num_ref, expiracion_s, metadata) -> PushCreado:
        self._validar_tope(monto)
        datos = await self._post(
            "/codi/pn",
            {
                "amount": pesos_a_pey(monto),
                "phoneNumber": telefono,
                "concept": _concepto_bancario(concepto),
                "expiration": expiracion_s,
                "numRef": num_ref,
                "metadata": metadata,
            },
        )
        return PushCreado(transaction_id=datos["transactionId"], codi_id=datos["codiId"])

    def verificar_webhook(self, cuerpo: bytes, headers: Mapping[str, str]) -> dict[str, Any]:
        return verificar_firma(self._webhook, cuerpo, headers)

    async def transaccion_pagada(self, transaction_id: str) -> bool:
        if not _PATRON_ID.match(transaction_id):
            return False
        datos = await self._get(f"/transaction/{transaction_id}")
        return datos.get("status") == "PAID"

    async def cerrar(self) -> None:
        await self._http.aclose()
