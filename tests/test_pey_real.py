"""Pruebas del cliente REAL sin tocar internet: httpx.MockTransport hace de Pey."""

import asyncio
import base64
import json
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from standardwebhooks.webhooks import Webhook

from app.main import create_app
from app.pey import FirmaInvalida, MontoExcedeTope, PeyClientReal, PeyClientSimulado, PeyError, crear_cliente_pey
from tests.conftest import AUTH, hacer_settings

SECRETO = "whsec_" + base64.b64encode(b"secreto-de-pruebas-no-es-real").decode()


def _cliente(manejador, max_pesos="0.01"):
    return PeyClientReal(
        api_key="clave-falsa",
        webhook_secret=SECRETO,
        base_url="https://api.pey.mx",
        max_pesos=Decimal(max_pesos),
        transport=httpx.MockTransport(manejador),
    )


def test_cambio_de_modo_por_variable_de_entorno(tmp_path):
    assert isinstance(crear_cliente_pey(hacer_settings(tmp_path)), PeyClientSimulado)
    real = hacer_settings(tmp_path, pey_modo="real", pey_api_key="k", pey_webhook_secret=SECRETO)
    assert isinstance(crear_cliente_pey(real), PeyClientReal)
    with pytest.raises(ValidationError):
        hacer_settings(tmp_path, pey_modo="real")  # sin API key no arranca


def test_crear_qr_manda_lo_que_pide_la_spec():
    vistos = []

    def pey(request: httpx.Request):
        vistos.append(request)
        return httpx.Response(201, json={"id": "AB12CD34EF", "qrString": '{"TYP":1}', "qrImage": None})

    qr = asyncio.run(
        _cliente(pey).crear_qr(
            monto=Decimal("0.01"), concepto="C" * 60, num_ref="42", expiracion_s=900, metadata={"folio": "CV-ABCDEF"}
        )
    )
    assert qr.id == "AB12CD34EF" and qr.qr_string == '{"TYP":1}'
    req = vistos[0]
    assert req.method == "POST" and req.url.path == "/codi/qr"
    assert req.headers["authorization"] == "Bearer clave-falsa"
    cuerpo = json.loads(req.content)
    assert cuerpo == {
        "amount": 0.01,  # pesos decimales, no centavos
        "concept": "C" * 40,
        "expiration": 900,
        "numRef": "42",
        "generateImage": False,
        "metadata": {"folio": "CV-ABCDEF"},
    }


def test_crear_push_manda_lo_que_pide_la_spec():
    vistos = []

    def pey(request):
        vistos.append(json.loads(request.content))
        assert request.url.path == "/codi/pn"
        return httpx.Response(200, json={"transactionId": "01J5KXYZ", "codiId": "12345678901234567890"})

    push = asyncio.run(
        _cliente(pey).crear_push(
            monto=Decimal("0.01"), telefono="5512345678", concepto="x", num_ref="1", expiracion_s=360, metadata={}
        )
    )
    assert push.transaction_id == "01J5KXYZ" and push.codi_id == "12345678901234567890"
    assert vistos[0]["phoneNumber"] == "5512345678" and vistos[0]["amount"] == 0.01


def test_tope_de_monto_no_llama_a_pey():
    def pey(request):
        raise AssertionError("No debió llamar a Pey")

    with pytest.raises(MontoExcedeTope):
        asyncio.run(
            _cliente(pey).crear_qr(monto=Decimal("0.02"), concepto="x", num_ref="1", expiracion_s=900, metadata={})
        )


def test_error_de_pey_trae_tipo_y_request_id():
    def pey(request):
        return httpx.Response(400, json={"error": {"message": "API key does not have CoDi enabled", "type": "INVALID_STATE", "requestId": "req-1"}})

    with pytest.raises(PeyError) as info:
        asyncio.run(_cliente(pey).crear_qr(monto=Decimal("0.01"), concepto="x", num_ref="1", expiracion_s=900, metadata={}))
    assert info.value.tipo == "INVALID_STATE" and info.value.request_id == "req-1" and info.value.status == 400


def test_post_no_se_reintenta():
    llamadas = []

    def pey(request):
        llamadas.append(1)
        return httpx.Response(503, json={"error": {"type": "SERVICE_UNAVAILABLE"}})

    with pytest.raises(PeyError):
        asyncio.run(_cliente(pey).crear_qr(monto=Decimal("0.01"), concepto="x", num_ref="1", expiracion_s=900, metadata={}))
    assert len(llamadas) == 1


def test_transaccion_pagada():
    def pey(request):
        assert request.url.path == "/transaction/01HXYZ"
        return httpx.Response(200, json={"id": "01HXYZ", "status": "PAID"})

    assert asyncio.run(_cliente(pey).transaccion_pagada("01HXYZ")) is True
    assert asyncio.run(_cliente(pey).transaccion_pagada("../otra/ruta")) is False


def test_verificacion_de_firma_real():
    cliente = _cliente(lambda r: httpx.Response(500))
    cuerpo = b'{"type":"codi.qr.payment_received"}'
    momento = datetime.now(tz=timezone.utc)
    headers = {
        "webhook-id": "msg_1",
        "webhook-timestamp": str(int(momento.timestamp())),
        "webhook-signature": Webhook(SECRETO).sign("msg_1", momento, cuerpo),
    }
    assert cliente.verificar_webhook(cuerpo, headers)["type"] == "codi.qr.payment_received"

    otro_secreto = Webhook("whsec_" + base64.b64encode(b"otro-secreto").decode()).sign("msg_1", momento, cuerpo)
    with pytest.raises(FirmaInvalida):
        cliente.verificar_webhook(cuerpo, dict(headers, **{"webhook-signature": otro_secreto}))


def test_api_en_modo_real_rechaza_monto_sobre_el_tope(tmp_path):
    def pey(request):
        raise AssertionError("No debió llamar a Pey")

    settings = hacer_settings(tmp_path, pey_modo="real", pey_api_key="k", pey_webhook_secret=SECRETO)
    app = create_app(settings, pey=_cliente(pey))
    with TestClient(app) as c:
        r = c.post("/cobros", json={"monto": 200, "cliente": "Juan"}, headers=AUTH)
        assert r.status_code == 422 and "PEY_MAX_PESOS" in r.json()["detail"]
        assert c.post("/simulador/pagar/CV-ABCDEF", headers=AUTH).status_code == 404  # sin simulador en modo real
