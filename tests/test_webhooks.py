import json
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select

from app.db import EventoWebhook
from tests.conftest import AUTH


def _simulador(cliente):
    return cliente.app.state.ctx.pey


def _webhook_de(cliente, cobro):
    return _simulador(cliente).armar_webhook_de_pago(
        canal=cobro["canal"],
        pey_id=_pey_id(cliente, cobro["folio"]),
        monto=Decimal(cobro["monto"]),
        concepto=cobro["concepto"],
        num_ref="1",
        folio=cobro["folio"],
    )


def _pey_id(cliente, folio):
    from app.servicio import buscar_por_folio

    return buscar_por_folio(cliente.app.state.ctx, folio).pey_id


def test_simulador_paga_y_pantalla_recibe_comprobante(cliente, crear):
    with cliente.websocket_connect("/ws/pantalla") as ws:
        assert ws.receive_json()["cobro"] is None  # estado inicial: caja vacía

        cobro = crear(monto=200)
        creado = ws.receive_json()
        assert creado["evento"] == "cobro_creado" and creado["cobro"]["folio"] == cobro["folio"]

        r = cliente.post(f"/simulador/pagar/{cobro['folio']}", headers=AUTH)
        assert r.status_code == 200, r.text
        assert r.json()["webhook"]["resultado"] == "pagado"

        pagado = ws.receive_json()
        assert pagado["evento"] == "cobro_pagado"
        assert pagado["cobro"]["estado"] == "pagado"
        assert pagado["cobro"]["monto_pagado"] == "200.00"
        assert pagado["cobro"]["clave_rastreo"]
        assert pagado["cobro"]["transaccion"]

    assert cliente.get(f"/cobros/{cobro['folio']}").json()["estado"] == "pagado"


def test_webhook_push(cliente, crear):
    cobro = crear(canal="push", telefono="5512345678", monto=50)
    cuerpo, headers = _webhook_de(cliente, cobro)
    r = cliente.post("/webhooks/pey", content=cuerpo, headers=headers)
    assert r.json()["resultado"] == "pagado"


def test_webhook_idempotente(cliente, crear):
    cobro = crear()
    cuerpo, headers = _webhook_de(cliente, cobro)

    primero = cliente.post("/webhooks/pey", content=cuerpo, headers=headers)
    segundo = cliente.post("/webhooks/pey", content=cuerpo, headers=headers)
    assert primero.status_code == 200 and primero.json()["resultado"] == "pagado"
    assert segundo.status_code == 200 and segundo.json()["resultado"] == "duplicado"

    with cliente.app.state.ctx.sesiones() as s:
        assert len(s.scalars(select(EventoWebhook)).all()) == 1


def test_segundo_pago_del_mismo_qr_no_cambia_el_cobro(cliente, crear):
    cobro = crear()
    for _ in range(2):  # dos webhooks distintos (otro webhook-id y otra transacción)
        cuerpo, headers = _webhook_de(cliente, cobro)
        ultimo = cliente.post("/webhooks/pey", content=cuerpo, headers=headers)
    assert ultimo.json()["resultado"] == "pago_extra"
    assert cliente.get(f"/cobros/{cobro['folio']}").json()["estado"] == "pagado"


def test_webhook_sin_firma_o_alterado_se_rechaza(cliente, crear):
    cobro = crear()
    cuerpo, headers = _webhook_de(cliente, cobro)

    assert cliente.post("/webhooks/pey", content=cuerpo).status_code == 401

    alterado = json.loads(cuerpo)
    alterado["amount"] = 999999
    r = cliente.post("/webhooks/pey", content=json.dumps(alterado).encode(), headers=headers)
    assert r.status_code == 401

    viejo = dict(headers, **{"webhook-timestamp": str(int(headers["webhook-timestamp"]) - 3600)})
    assert cliente.post("/webhooks/pey", content=cuerpo, headers=viejo).status_code == 401

    assert cliente.get(f"/cobros/{cobro['folio']}").json()["estado"] == "pendiente"


def test_no_se_guarda_la_clabe(cliente, crear):
    cobro = crear()
    simulador = _simulador(cliente)
    cuerpo, _ = _webhook_de(cliente, cobro)
    evento = json.loads(cuerpo)
    evento["metadata"]["clabe"] = "000000000000000000"  # Pey la manda; nosotros no la guardamos
    evento["metadata"]["payerName"] = evento["payer"] = "PERSONA INVENTADA"  # ni nada que no conozcamos
    cuerpo = json.dumps(evento).encode()
    momento = datetime.now(tz=timezone.utc)
    headers = {
        "webhook-id": "msg_clabe",
        "webhook-timestamp": str(int(momento.timestamp())),
        "webhook-signature": simulador._webhook.sign("msg_clabe", momento, cuerpo),
    }
    assert cliente.post("/webhooks/pey", content=cuerpo, headers=headers).json()["resultado"] == "pagado"
    with cliente.app.state.ctx.sesiones() as s:
        guardado = s.scalars(select(EventoWebhook)).one().payload
    assert "clabe" not in guardado and "INVENTADA" not in guardado and "trackingKey" not in guardado


def test_simulador_requiere_token(cliente, crear):
    cobro = crear()
    assert cliente.post(f"/simulador/pagar/{cobro['folio']}").status_code == 401


def test_webhook_como_el_ejemplo_de_pey_sin_metadata(cliente, crear):
    """Payload con la forma exacta del ejemplo de docs.pey.mx: sin metadata.
    El cobro se debe encontrar por codiQrId (el id que Pey dio al crear el QR)."""
    cobro = crear(monto=150)
    evento = {
        "amount": 150,
        "apiKeyId": "01M3QMMR6X9CBVDY1SF3G8QBJW",
        "codiQrId": _pey_id(cliente, cobro["folio"]),
        "concept": "Pedido #12345",
        "datePaid": 1790724818,
        "numRef": "12345",
        "transactionId": "01HXYZTXN1234567890RSTUVWX",
        "type": "codi.qr.payment_received",
    }
    cuerpo = json.dumps(evento).encode()
    momento = datetime.now(tz=timezone.utc)
    headers = {
        "webhook-id": "msg_ejemplo_pey",
        "webhook-timestamp": str(int(momento.timestamp())),
        "webhook-signature": _simulador(cliente)._webhook.sign("msg_ejemplo_pey", momento, cuerpo),
    }
    r = cliente.post("/webhooks/pey", content=cuerpo, headers=headers)
    assert r.json() == {"resultado": "pagado", "folio": cobro["folio"]}
    pagado = cliente.get(f"/cobros/{cobro['folio']}").json()
    assert pagado["monto_pagado"] == "150.00" and pagado["transaccion"] == "••••UVWX"
