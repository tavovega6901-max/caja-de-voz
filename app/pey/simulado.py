"""Cliente SIMULADO de Pey: no toca internet ni dinero.

- Devuelve un QR de prueba (texto plano; ninguna app bancaria lo puede pagar).
- Firma sus propios webhooks con Standard Webhooks, igual que Pey, para que
  /webhooks/pey use exactamente el mismo código de verificación en ambos modos.
- `armar_webhook_de_pago` construye el payload con la forma documentada en
  https://docs.pey.mx/docs/webhooks/codi/qr y .../codi/pn
"""

import base64
import json
import secrets
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from standardwebhooks.webhooks import Webhook

from .. import tiempo
from .base import LARGO_MAXIMO_CONCEPTO, PeyClient, PushCreado, QrCreado, pesos_a_pey, verificar_firma

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _ulid_falso() -> str:
    return "".join(secrets.choice(_CROCKFORD) for _ in range(26))


class PeyClientSimulado(PeyClient):
    modo = "simulado"

    def __init__(self, webhook_secret: str | None = None):
        secreto = webhook_secret or "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()
        self._webhook = Webhook(secreto)

    async def crear_qr(self, *, monto, concepto, num_ref, expiracion_s, metadata) -> QrCreado:
        idc = secrets.token_hex(5)
        qr_string = f"CAJA-DE-VOZ|SIMULADO|NO-PAGAR|{idc}|{pesos_a_pey(monto):.2f}"
        return QrCreado(id=idc, qr_string=qr_string)

    async def crear_push(self, *, monto, telefono, concepto, num_ref, expiracion_s, metadata) -> PushCreado:
        return PushCreado(transaction_id=_ulid_falso(), codi_id="".join(secrets.choice("0123456789") for _ in range(20)))

    def verificar_webhook(self, cuerpo: bytes, headers: Mapping[str, str]) -> dict[str, Any]:
        return verificar_firma(self._webhook, cuerpo, headers)

    async def transaccion_pagada(self, transaction_id: str) -> bool:
        return True

    # ---------- solo del simulador ----------

    def armar_webhook_de_pago(
        self,
        *,
        canal: str,
        pey_id: str,
        monto: Decimal,
        concepto: str,
        num_ref: str,
        folio: str,
    ) -> tuple[bytes, dict[str, str]]:
        """Regresa (cuerpo, headers) de un webhook de pago firmado, como lo mandaría Pey."""
        evento: dict[str, Any] = {
            "amount": pesos_a_pey(monto),
            "apiKeyId": "SIMULADO",
            "concept": concepto[:LARGO_MAXIMO_CONCEPTO],
            "datePaid": tiempo.ahora(),
            "metadata": {
                "description": concepto,
                "trackingKey": "SIM" + "".join(secrets.choice("0123456789") for _ in range(10)),
                "externalMetadata": {"folio": folio, "origen": "caja-de-voz"},
            },
            "numRef": num_ref,
        }
        if canal == "qr":
            evento.update(codiQrId=pey_id, transactionId=_ulid_falso(), type="codi.qr.payment_received")
        else:
            evento.update(transactionId=pey_id, type="codi.pn.payment_received")

        cuerpo = json.dumps(evento).encode()
        msg_id = "msg_sim_" + secrets.token_hex(12)
        momento = datetime.now(tz=timezone.utc)
        headers = {
            "webhook-id": msg_id,
            "webhook-timestamp": str(int(momento.timestamp())),
            "webhook-signature": self._webhook.sign(msg_id, momento, cuerpo),
            "content-type": "application/json",
        }
        return cuerpo, headers
