"""Demo pública y defensas de la app: lo que puede ver y hacer un desconocido."""

import httpx
import pytest
from fastapi.testclient import TestClient

from app import demo
from app.main import create_app
from app.pey.real import PeyClientReal
from app.seguridad import MAX_CUERPO
from tests.conftest import AUTH, hacer_settings


def pedir(c, texto, **headers):
    return c.post("/demo/cobros", json={"texto": texto}, headers=headers)


@pytest.mark.parametrize(
    "texto, total, piezas",
    [
        ("Cobra un café latte y una concha", "42.00", [1, 1]),
        ("Alexa, dile a mi cajero que cobre dos conchas y un sandwich de pavo al cliente", "129.00", [2, 1]),
        ("cóbrale 3 capuchinos a Juan.", "60.00", [3]),
        ("quiero un té chai", "58.00", [1]),
        ("cobra 50 pesos a Juan", "50.00", [1]),
        ("que le cobre un peso al cliente", "1.00", [1]),
    ],
)
def test_entiende_el_pedido_pero_siempre_cobra_un_peso(cliente, texto, total, piezas):
    r = pedir(cliente, texto)
    assert r.status_code == 201, r.text
    d = r.json()
    assert (d["total"], [p["cantidad"] for p in d["pedido"]]) == (total, piezas)
    assert d["cobro"]["monto"] == "1.00" and d["cobro"]["folio"].startswith("DM-")
    assert cliente.get(d["cobro"]["qr_url"]).headers["content-type"] == "image/svg+xml"


@pytest.mark.parametrize("texto", ["pizza", "cobra", "café", "99 conchas", "0 pesos", "<script>alert(1)</script>", "¿?", "   "])
def test_lo_que_no_se_entiende_no_crea_cobros(cliente, texto):
    r = pedir(cliente, texto)
    assert r.status_code == 422 and isinstance(r.json()["detail"], str)


def test_el_visitante_no_puede_elegir_monto_ni_mandar_de_mas(cliente):
    assert cliente.post("/demo/cobros", json={"texto": "una concha", "monto": 500}).status_code == 422
    assert pedir(cliente, "x" * 121).status_code == 422


def test_la_demo_no_sale_en_la_pantalla_ni_al_pagarse(cliente, crear):
    del_negocio = crear(monto=20)
    with cliente.websocket_connect("/ws/pantalla") as ws:
        assert ws.receive_json()["cobro"]["folio"] == del_negocio["folio"]
        folio = pedir(cliente, "una concha").json()["cobro"]["folio"]
        cliente.post(f"/simulador/pagar/{folio}", headers=AUTH)
        assert cliente.get(f"/cobros/{folio}").json()["estado"] == "pagado"
        siguiente = crear(monto=30)
        assert ws.receive_json()["cobro"]["folio"] == siguiente["folio"]  # de la demo no llegó nada
    with cliente.websocket_connect("/ws/pantalla") as ws:
        assert ws.receive_json()["cobro"]["folio"] == siguiente["folio"]


def test_limites_por_visitante_y_por_dia(cliente, monkeypatch):
    ana, beto = {"cf-connecting-ip": "203.0.113.1"}, {"cf-connecting-ip": "203.0.113.2"}
    for _ in range(demo.POR_VISITANTE):
        assert pedir(cliente, "una concha", **ana).status_code == 201
    r = pedir(cliente, "una concha", **ana, **{"x-forwarded-for": "198.51.100.7"})  # inventar otra IP no sirve
    assert r.status_code == 429
    assert pedir(cliente, "una concha", **beto).status_code == 201
    monkeypatch.setattr(demo, "POR_DIA", demo.POR_VISITANTE + 1)
    assert "límite de hoy" in pedir(cliente, "una concha", **beto).json()["detail"]


def test_se_puede_apagar(tmp_path):
    with TestClient(create_app(hacer_settings(tmp_path, demo_publica=False))) as c:
        assert c.get("/demo").status_code == c.post("/demo/cobros", json={"texto": "una concha"}).status_code == 404
        assert c.get("/", follow_redirects=False).headers["location"] == "/pantalla"


def test_en_produccion_no_filtra_errores_de_pey_ni_la_documentacion(tmp_path):
    secreto = "whsec_" + "QUJD" * 8
    pey = PeyClientReal(
        api_key="clave-inventada", webhook_secret=secreto, base_url="https://pey.test", max_pesos=demo.DEMO_PESOS,
        transport=httpx.MockTransport(lambda r: httpx.Response(400, json={"error": {"type": "INTERNO", "message": "detalle", "requestId": "req_1"}})),
    )
    ajustes = hacer_settings(tmp_path, pey_modo="real", pey_api_key="clave-inventada", pey_webhook_secret=secreto)
    with TestClient(create_app(ajustes, pey=pey)) as c:
        r = pedir(c, "una concha")
        assert r.status_code == 502 and "INTERNO" not in r.text and "req_1" not in r.text
        for ruta in ("/docs", "/redoc", "/openapi.json", "/simulador/pagar/DM-AAAAAA"):
            assert c.get(ruta).status_code == 404


def test_cabeceras_y_limite_de_tamano(cliente):
    for ruta in ("/demo", "/pantalla", "/catalogo"):
        r = cliente.get(ruta)
        csp = r.headers["content-security-policy"]
        assert "script-src 'sha256-" in csp and "frame-ancestors 'none'" in csp and "unsafe-inline'; img" in csp
        assert r.headers["x-content-type-options"] == "nosniff" and r.headers["x-frame-options"] == "DENY"
    for ruta in ("/webhooks/pey", "/demo/cobros"):
        assert cliente.post(ruta, content=b"x" * (MAX_CUERPO + 1)).status_code == 413
    assert cliente.post("/cobros", content=b"x" * 2_000_000).status_code == 413
