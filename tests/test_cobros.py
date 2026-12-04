import pytest

from app import tiempo
from tests.conftest import AUTH


def test_salud(cliente):
    r = cliente.get("/salud")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "modo_pey": "simulado", "base_de_datos": "ok"}


def test_crear_cobro_requiere_token(cliente):
    assert cliente.post("/cobros", json={"monto": 10}).status_code == 401
    assert cliente.post("/cobros", json={"monto": 10}, headers={"Authorization": "Bearer otro"}).status_code == 401


def test_crear_y_consultar_cobro_qr(cliente, crear):
    cobro = crear(monto=200)
    assert cobro["folio"].startswith("CV-")
    assert cobro["monto"] == "200.00"
    assert cobro["estado"] == "pendiente"
    assert cobro["canal"] == "qr"
    assert cobro["qr_url"] == f"/cobros/{cobro['folio']}/qr.svg"
    assert cobro["expira_en"] - cobro["creado_en"] == 900

    r = cliente.get(f"/cobros/{cobro['folio']}")
    assert r.status_code == 200 and r.json()["folio"] == cobro["folio"]

    svg = cliente.get(cobro["qr_url"])
    assert svg.status_code == 200
    assert svg.headers["content-type"].startswith("image/svg+xml")


def test_folios_unicos(crear):
    assert len({crear()["folio"] for _ in range(10)}) == 10


def test_cobro_push_enmascara_telefono(crear):
    cobro = crear(canal="push", telefono="5512345678")
    assert cobro["telefono"] == "******5678"
    assert cobro["qr_url"] is None


@pytest.mark.parametrize(
    "cuerpo",
    [
        {"monto": 0},
        {"monto": -5},
        {"monto": "10.001"},
        {"monto": 1_000_001},
        {"monto": 10, "canal": "push"},  # push sin teléfono
        {"monto": 10, "canal": "push", "telefono": "55123"},
        {"monto": 10, "concepto": "x" * 41},
        {"monto": 10, "extra": "no permitido"},
    ],
)
def test_validaciones(cliente, cuerpo):
    assert cliente.post("/cobros", json=cuerpo, headers=AUTH).status_code == 422


def test_monto_con_centavos(crear):
    assert crear(monto=0.1)["monto"] == "0.10"
    assert crear(monto="199.99")["monto"] == "199.99"


def test_folio_inexistente(cliente):
    assert cliente.get("/cobros/CV-ZZZZZZ").status_code == 404
    assert cliente.get("/cobros/no-es-folio").status_code == 422


def test_cobro_expira(cliente, crear, monkeypatch):
    cobro = crear()
    monkeypatch.setattr(tiempo, "ahora", lambda: cobro["expira_en"] + 1)
    assert cliente.get(f"/cobros/{cobro['folio']}").json()["estado"] == "expirado"
    # Un cobro expirado ya no se puede "pagar" con el simulador.
    assert cliente.post(f"/simulador/pagar/{cobro['folio']}", headers=AUTH).status_code == 409


def test_pantalla_se_sirve(cliente):
    r = cliente.get("/pantalla")
    assert r.status_code == 200 and "Caja de voz" in r.text
