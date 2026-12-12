"""Pruebas de la skill. Las peticiones imitan las que manda Alexa (mismo formato JSON).
La firma de Amazon no se puede falsificar en pruebas, así que aquí se valida solo el
timestamp; aparte se prueba que, en la configuración normal, una petición sin firma se rechaza."""

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from ask_sdk_webservice_support.verifier import TimestampVerifier
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from app.alexa.codigo import generar_hash, hash_valido, verificar_codigo
from app.db import Cobro
from app.alexa.skill import decir_monto, leer_monto
from app.main import create_app
from tests.conftest import AUTH, hacer_settings

SKILL = "amzn1.ask.skill.prueba-0000"
YO = "amzn1.ask.account.TAVO"
CODIGO = "4821"
MODELO = Path(__file__).parent.parent / "alexa" / "modelo-interaccion-es-MX.json"


def _settings(tmp_path, **extra):
    valores = dict(
        alexa_skill_id=SKILL,
        alexa_user_id=YO,
        alexa_codigo_hash=generar_hash(CODIGO, iteraciones=1000),  # pocas iteraciones: pruebas rápidas
        monto_maximo_voz_pesos="500",
    )
    valores.update(extra)
    return hacer_settings(tmp_path, **valores)


@pytest.fixture
def cliente(tmp_path):
    app = create_app(_settings(tmp_path), verificadores_alexa=[TimestampVerifier()])
    with TestClient(app) as c:
        yield c


def peticion(tipo="IntentRequest", intent=None, slots=None, sesion=None, usuario=YO, skill=SKILL, hace_s=0):
    momento = datetime.now(timezone.utc) - timedelta(seconds=hace_s)
    request = {
        "type": tipo,
        "requestId": "amzn1.echo-api.request.1",
        "timestamp": momento.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "locale": "es-MX",
    }
    if intent:
        request["intent"] = {
            "name": intent,
            "confirmationStatus": "NONE",
            "slots": {k: {"name": k, "value": v, "confirmationStatus": "NONE"} for k, v in (slots or {}).items()},
        }
    return {
        "version": "1.0",
        "session": {
            "new": sesion is None,
            "sessionId": "amzn1.echo-api.session.1",
            "application": {"applicationId": skill},
            "attributes": sesion or {},
            "user": {"userId": usuario},
        },
        "context": {
            "System": {
                "application": {"applicationId": skill},
                "user": {"userId": usuario},
                "device": {"deviceId": "dispositivo", "supportedInterfaces": {}},
                "apiEndpoint": "https://api.amazonalexa.com",
            }
        },
        "request": request,
    }


def decir(cliente, **kwargs):
    r = cliente.post("/alexa", json=peticion(**kwargs))
    assert r.status_code == 200, r.text
    datos = r.json()
    texto = re.sub(r"<[^>]+>", "", datos["response"]["outputSpeech"]["ssml"])
    return texto, datos.get("sessionAttributes") or {}, datos["response"].get("shouldEndSession")


def cuantos_cobros(cliente):
    with cliente.app.state.ctx.sesiones() as s:
        return s.scalar(select(func.count(Cobro.id)))


# ---------- flujo principal ----------


def test_cobrar_pide_codigo_y_no_cobra(cliente):
    texto, sesion, fin = decir(cliente, intent="CobrarIntent", slots={"pesos": "200", "cliente": "Juan"})
    assert "200 pesos a Juan" in texto and "código" in texto
    assert sesion["pendiente"] == {"monto": "200.00", "cliente": "Juan"}
    assert fin is False
    assert cuantos_cobros(cliente) == 0


def test_codigo_correcto_crea_el_cobro_y_avisa_a_la_pantalla(cliente):
    _, sesion, _ = decir(cliente, intent="CobrarIntent", slots={"pesos": "200", "centavos": "50", "cliente": "Juan"})
    with cliente.websocket_connect("/ws/pantalla") as ws:
        ws.receive_json()
        texto, _, fin = decir(cliente, intent="CodigoIntent", slots={"codigo": CODIGO}, sesion=sesion)
        mensaje = ws.receive_json()
    assert "Listo" in texto and "200 pesos con 50 centavos a Juan" in texto and fin is True
    assert mensaje["evento"] == "cobro_creado"
    assert mensaje["cobro"]["monto"] == "200.50" and mensaje["cobro"]["canal"] == "qr"
    assert mensaje["cobro"]["folio"].removeprefix("CV-") in texto


def test_un_peso(cliente):
    """"Que le cobre un peso al cliente": por su intent propio o con "un" en el hueco del monto."""
    for datos in (dict(intent="CobrarUnPesoIntent"), dict(intent="CobrarIntent", slots={"pesos": "un"})):
        texto, sesion, _ = decir(cliente, **datos)
        assert "Para cobrar 1 peso, dime tu código" in texto
        assert sesion["pendiente"] == {"monto": "1.00", "cliente": "Cliente"}


def test_dos_codigos_incorrectos_cancelan(cliente):
    _, sesion, _ = decir(cliente, intent="CobrarIntent", slots={"pesos": "200", "cliente": "Juan"})
    texto, sesion, fin = decir(cliente, intent="CodigoIntent", slots={"codigo": "0000"}, sesion=sesion)
    assert "incorrecto" in texto and "un intento" in texto and fin is False
    texto, sesion, fin = decir(cliente, intent="CodigoIntent", slots={"codigo": "1111"}, sesion=sesion)
    assert "Cancelé" in texto and fin is True and "pendiente" not in sesion
    assert cuantos_cobros(cliente) == 0


def test_pedir_otro_cobro_no_reinicia_los_intentos(cliente):
    _, sesion, _ = decir(cliente, intent="CobrarIntent", slots={"pesos": "200"})
    _, sesion, _ = decir(cliente, intent="CodigoIntent", slots={"codigo": "0000"}, sesion=sesion)
    _, sesion, _ = decir(cliente, intent="CobrarIntent", slots={"pesos": "100"}, sesion=sesion)
    texto, _, fin = decir(cliente, intent="CodigoIntent", slots={"codigo": "1111"}, sesion=sesion)
    assert "Cancelé" in texto and fin is True


def test_codigo_no_entendido_no_cuenta_como_fallo(cliente):
    _, sesion, _ = decir(cliente, intent="CobrarIntent", slots={"pesos": "200"})
    texto, sesion, _ = decir(cliente, intent="CodigoIntent", slots={"codigo": "?"}, sesion=sesion)
    assert "No escuché" in texto and sesion["fallos"] == 0


def test_codigo_sin_cobro_pendiente(cliente):
    texto, _, _ = decir(cliente, intent="CodigoIntent", slots={"codigo": CODIGO})
    assert "No hay ningún cobro" in texto
    assert cuantos_cobros(cliente) == 0


def test_bloqueo_tras_muchos_fallos(cliente):
    for _ in range(3):  # 3 sesiones x 2 fallos = 6 >= 5
        _, sesion, _ = decir(cliente, intent="CobrarIntent", slots={"pesos": "10"})
        _, sesion, _ = decir(cliente, intent="CodigoIntent", slots={"codigo": "0000"}, sesion=sesion)
        if sesion.get("pendiente"):  # en la última vuelta ya puede estar bloqueada
            decir(cliente, intent="CodigoIntent", slots={"codigo": "0001"}, sesion=sesion)
    texto, _, fin = decir(cliente, intent="CobrarIntent", slots={"pesos": "10"})
    assert "bloqueada" in texto and fin is True


@pytest.mark.parametrize(
    ("slots", "frase"),
    [
        ({"pesos": "0"}, "No entendí el monto"),
        ({"pesos": "-5"}, "No entendí el monto"),
        ({"pesos": "?"}, "No entendí el monto"),
        ({}, "No entendí el monto"),
        ({"pesos": "501"}, "solo puedo cobrar hasta 500 pesos"),
        ({"pesos": "500", "centavos": "1"}, "solo puedo cobrar hasta 500 pesos"),
    ],
)
def test_validacion_de_monto(cliente, slots, frase):
    texto, sesion, _ = decir(cliente, intent="CobrarIntent", slots=slots)
    assert frase in texto and "pendiente" not in sesion


def test_monto_maximo_exacto_se_permite(cliente):
    _, sesion, _ = decir(cliente, intent="CobrarIntent", slots={"pesos": "500"})
    assert sesion["pendiente"]["monto"] == "500.00"


def test_sesion_alterada_con_monto_alto_no_cobra(cliente):
    sesion = {"pendiente": {"monto": "9999.00", "cliente": "Juan"}, "fallos": 0}
    texto, _, _ = decir(cliente, intent="CodigoIntent", slots={"codigo": CODIGO}, sesion=sesion)
    assert "ya no es válido" in texto and cuantos_cobros(cliente) == 0


def test_cancelar_descarta_el_pendiente(cliente):
    _, sesion, _ = decir(cliente, intent="CobrarIntent", slots={"pesos": "200"})
    texto, sesion, fin = decir(cliente, intent="AMAZON.CancelIntent", sesion=sesion)
    assert "no cobré nada" in texto and fin is True and not sesion


def test_estado(cliente):
    texto, _, _ = decir(cliente, intent="EstadoIntent")
    assert "Todavía no hay cobros" in texto

    _, sesion, _ = decir(cliente, intent="CobrarIntent", slots={"pesos": "200", "cliente": "Juan"})
    decir(cliente, intent="CodigoIntent", slots={"codigo": CODIGO}, sesion=sesion)
    texto, _, _ = decir(cliente, intent="EstadoIntent", slots={"cliente": "juan"})
    assert "200 pesos a Juan está pendiente de pago" in texto

    with cliente.app.state.ctx.sesiones() as s:
        folio = s.execute(text("select folio from cobros")).scalar()
    cliente.post(f"/simulador/pagar/{folio}", headers=AUTH)
    texto, _, _ = decir(cliente, intent="EstadoIntent", slots={"cliente": "Juan"})
    assert "ya está pagado" in texto

    texto, _, _ = decir(cliente, intent="EstadoIntent", slots={"cliente": "Pedro"})
    assert "No encontré cobros a Pedro" in texto


def test_bienvenida_y_ayuda(cliente):
    assert "Caja lista" in decir(cliente, tipo="LaunchRequest")[0]
    assert "código" in decir(cliente, intent="AMAZON.HelpIntent")[0]


# ---------- quién puede hablar con la caja ----------


def test_otro_usuario_no_puede_cobrar(cliente):
    texto, _, fin = decir(cliente, intent="CobrarIntent", slots={"pesos": "200"}, usuario="amzn1.ask.account.OTRO")
    assert "no reconoce tu cuenta" in texto and fin is True
    sesion = {"pendiente": {"monto": "200.00", "cliente": "Juan"}, "fallos": 0}
    decir(cliente, intent="CodigoIntent", slots={"codigo": CODIGO}, sesion=sesion, usuario="amzn1.ask.account.OTRO")
    assert cuantos_cobros(cliente) == 0


def test_otra_skill_se_rechaza(cliente):
    r = cliente.post("/alexa", json=peticion(intent="EstadoIntent", skill="amzn1.ask.skill.ajena"))
    assert r.status_code == 400


def test_timestamp_viejo_se_rechaza(cliente):
    r = cliente.post("/alexa", json=peticion(intent="EstadoIntent", hace_s=600))
    assert r.status_code == 400


def test_cuerpo_basura_se_rechaza(cliente):
    assert cliente.post("/alexa", content=b"no es json").status_code == 400


def test_configuracion_normal_exige_firma_de_amazon(tmp_path):
    app = create_app(_settings(tmp_path))  # sin verificadores de prueba: firma + timestamp
    with TestClient(app) as c:
        assert c.post("/alexa", json=peticion(intent="EstadoIntent")).status_code == 400  # sin firma
        falsa = {"SignatureCertChainUrl": "https://evil.example.com/echo.api/cert.pem", "Signature-256": "abc"}
        assert c.post("/alexa", json=peticion(intent="EstadoIntent"), headers=falsa).status_code == 400


def test_sin_configurar_responde_503(tmp_path):
    app = create_app(hacer_settings(tmp_path))
    with TestClient(app) as c:
        assert c.post("/alexa", json=peticion(intent="EstadoIntent")).status_code == 503


# ---------- piezas sueltas ----------


def test_hash_del_codigo():
    h = generar_hash("4821", iteraciones=1000)
    assert hash_valido(h) and "4821" not in h
    assert verificar_codigo("4821", h) and not verificar_codigo("4822", h)
    assert not verificar_codigo("", h) and not verificar_codigo("48211", h)
    assert generar_hash("4821", iteraciones=1000) != h  # sal distinta cada vez
    with pytest.raises(ValueError):
        generar_hash("12a4")


def test_hash_con_formato_malo_no_arranca(tmp_path):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        _settings(tmp_path, alexa_codigo_hash="4821")  # texto plano: rechazado


def test_leer_y_decir_monto():
    assert str(leer_monto("200", None)) == "200.00"
    assert str(leer_monto("200", "5")) == "200.05"
    assert str(leer_monto("2.5", None)) == "2.50"
    assert leer_monto("200", "150") is None
    assert leer_monto("1.234", None) is None
    assert leer_monto("NaN", None) is None
    assert decir_monto(leer_monto("1", None)) == "1 peso"
    assert decir_monto(leer_monto("0", "50")) == "50 centavos"


def test_modelo_de_interaccion_coincide_con_el_codigo():
    modelo = json.loads(MODELO.read_text(encoding="utf-8"))["interactionModel"]["languageModel"]
    intents = {i["name"]: i for i in modelo["intents"]}
    slots = {n: {s["name"]: s["type"] for s in i.get("slots", [])} for n, i in intents.items()}
    assert slots["CobrarIntent"] == {"pesos": "AMAZON.NUMBER", "centavos": "AMAZON.NUMBER", "cliente": "AMAZON.FirstName"}
    assert slots["CobrarProductoIntent"] == {"cliente": "AMAZON.FirstName"} | {
        f"{hueco}{n}": tipo for n in ("", "Dos", "Tres") for hueco, tipo in (("cantidad", "AMAZON.NUMBER"), ("producto", "PRODUCTO"))
    }
    assert "cobra un {producto} y un {productoDos} al cliente" in intents["CobrarProductoIntent"]["samples"]
    assert "agrega una {producto}" in intents["AgregarProductoIntent"]["samples"]
    assert [t["name"] for t in modelo["types"]] == ["PRODUCTO"] and modelo["types"][0]["values"]
    assert slots["CodigoIntent"] == {"codigo": "AMAZON.FOUR_DIGIT_NUMBER"}
    assert slots["EstadoIntent"] == {"cliente": "AMAZON.FirstName"}
    assert "que le cobre un peso al cliente" in intents["CobrarUnPesoIntent"]["samples"]
    for obligatorio in ("AMAZON.CancelIntent", "AMAZON.HelpIntent", "AMAZON.StopIntent", "AMAZON.NavigateHomeIntent"):
        assert obligatorio in intents
    for intent in intents.values():
        for frase in intent["samples"]:
            assert not re.search(r"[0-9]", re.sub(r"\{[^}]+\}", "", frase)), frase  # Alexa no acepta dígitos
            for slot in re.findall(r"\{([^}]+)\}", frase):
                assert slot in slots[intent["name"]], frase
