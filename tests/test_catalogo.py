"""Lista de productos: leer el archivo, subirlo, y cobrarla por voz."""

import io
from decimal import Decimal

import pytest
from ask_sdk_webservice_support.verifier import TimestampVerifier
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from app import catalogo
from app.catalogo import ErrorLista, Renglon, buscar, leer_lista, leer_precio
from app.main import create_app
from app.pey.real import _concepto_bancario
from tests.conftest import AUTH, hacer_settings
from tests.test_alexa import CODIGO, _settings, cuantos_cobros, decir, peticion
from tests.test_alexa import cliente as alexa  # noqa: F401  (fixture con la skill configurada)

CSV = "Producto,Precio\nTaco al pastor,18\nAgua de jamaica,25.50\n".encode()


def excel(*filas) -> bytes:
    libro = Workbook()
    for fila in filas:
        libro.active.append(fila)
    salida = io.BytesIO()
    libro.save(salida)
    return salida.getvalue()


# ---------- leer archivos ----------


def test_lee_excel_y_csv():
    esperado = [Renglon("Taco al pastor", Decimal("18.00")), Renglon("Agua de jamaica", Decimal("25.50"))]
    assert leer_lista(CSV) == esperado
    assert leer_lista(excel(["Producto", "Precio"], ["Taco al pastor", 18], ["Agua de jamaica", 25.5])) == esperado
    # Sin encabezados, con punto y coma, con título arriba y con las columnas al revés.
    assert leer_lista(b"Taco al pastor;18\nAgua de jamaica;25,50") == esperado
    assert leer_lista(excel(["Mi negocio"], [], ["PRECIO", "Artículo"], ["$18.00", "Taco al pastor"], [None, None], [25.5, "Agua de jamaica"])) == esperado
    # CSV guardado por Excel en Windows (cp1252).
    assert leer_lista("Producto,Precio\nCafé,30".encode("cp1252"))[0].nombre == "Café"


@pytest.mark.parametrize(
    "valor, precio",
    [(65, "65.00"), (65.5, "65.50"), ("$1,250.50", "1250.50"), ("65,50", "65.50"), ("1,250", "1250.00"), (45.099999999999994, "45.10"),
     ("gratis", None), (0, None), (-5, None), ("", None), (None, None), (45.123, None), (True, None), ("1e5", None), (10**9, None)],
)
def test_leer_precio(valor, precio):
    assert leer_precio(valor) == (Decimal(precio) if precio else None)


@pytest.mark.parametrize(
    "contenido, frase",
    [
        (b"", "vacío"),
        (b"Producto,Precio\n", "No encontré productos"),
        (b"Producto,Precio\nTaco,gratis", "Fila 2: el precio de «Taco»"),
        (b"Producto,Precio\n,20", "Fila 2: falta el nombre"),
        (b"Producto,Precio\n=1+1,20", "Fila 2"),
        ("Producto,Precio\nCafé,20\ncafes,30".encode(), "se repite"),
        (b"PK\x03\x04basura", "No pude abrir el Excel"),
        (b"\xd0\xcf\x11\xe0viejo", ".xls"),
        (b"\x89PNG\x00\x00", "no es una lista"),
    ],
)
def test_archivos_malos_se_explican(contenido, frase):
    with pytest.raises(ErrorLista, match=frase.replace(".", r"\.")):
        leer_lista(contenido)


# ---------- página y API ----------


def test_trae_lista_de_ejemplo_y_se_puede_reemplazar(cliente):
    assert {"nombre": "Café latte", "precio": "20.00"} in cliente.get("/productos").json()
    assert "Productos y precios" in cliente.get("/catalogo").text

    assert cliente.put("/productos", content=CSV).status_code == 401
    r = cliente.put("/productos", content=CSV, headers=AUTH)
    assert r.status_code == 200, r.text
    nueva = [{"nombre": "Taco al pastor", "precio": "18.00"}, {"nombre": "Agua de jamaica", "precio": "25.50"}]
    assert r.json() == nueva

    # Un archivo malo o muy grande no borra la lista que ya estaba.
    assert cliente.put("/productos", content=b"Producto,Precio\nTaco,x", headers=AUTH).status_code == 422
    assert cliente.put("/productos", content=b"x" * 1_000_001, headers=AUTH).status_code == 413
    assert cliente.get("/productos").json() == nueva


def test_el_excel_descargado_se_puede_volver_a_subir(cliente):
    original = cliente.get("/productos").json()
    descargado = cliente.get("/productos.xlsx").content
    assert load_workbook(io.BytesIO(descargado)).active["A1"].value == "Producto"
    assert cliente.put("/productos", content=descargado, headers=AUTH).json() == original


def test_la_lista_sobrevive_un_reinicio(tmp_path):
    for vuelta in range(2):
        with TestClient(create_app(hacer_settings(tmp_path))) as c:
            if vuelta == 0:
                c.put("/productos", content=CSV, headers=AUTH)
            assert len(c.get("/productos").json()) == 2  # no regresa la lista de ejemplo


# ---------- encontrar el producto ----------


def test_buscar():
    lista = leer_lista(catalogo.LISTA_EJEMPLO.read_bytes())
    nombres = lambda dicho: [r.nombre for r in buscar(lista, dicho)]  # noqa: E731
    assert nombres("café latte") == nombres("cafés lattes") == nombres("latte") == nombres("cafe late") == ["Café latte"]
    assert nombres("conchas") == ["Concha"]
    assert nombres("panqué de platano") == ["Panqué de plátano"]
    assert nombres("café") == ["Café americano", "Café latte"]  # ambiguo: hay que preguntar
    assert nombres("pizza") == nombres("") == nombres("un") == []


# ---------- por voz ----------


def producto(c, sesion=None, **slots):
    return decir(c, intent="CobrarProductoIntent", slots=slots, sesion=sesion)


def test_un_cafe_latte_al_cliente(alexa):  # noqa: F811
    texto, sesion, fin = producto(alexa, cantidad="1", producto="café latte")
    assert "Café latte, 20 pesos" in texto and "código" in texto and fin is False
    assert sesion["pendiente"] == {"monto": "20.00", "cliente": "Cliente", "concepto": "1 x Café latte", "productos": [["Café latte", 1]]}
    assert cuantos_cobros(alexa) == 0  # sin código no se cobra

    with alexa.websocket_connect("/ws/pantalla") as ws:
        ws.receive_json()
        texto, _, _ = decir(alexa, intent="CodigoIntent", slots={"codigo": CODIGO}, sesion=sesion)
        cobro = ws.receive_json()["cobro"]
    assert "Listo" in texto
    assert (cobro["monto"], cobro["concepto"], cobro["cliente"]) == ("20.00", "1 x Café latte", "Cliente")


@pytest.mark.parametrize(
    "slots, monto, concepto",
    [
        ({"cantidad": "3", "producto": "conchas", "cliente": "Juan"}, "66.00", "3 x Concha"),
        ({"producto": "dos conchas al cliente"}, "44.00", "2 x Concha"),
        ({"producto": "un capuchino"}, "20.00", "1 x Capuchino"),
        ({"producto": "latte"}, "20.00", "1 x Café latte"),
    ],
)
def test_cantidades(alexa, slots, monto, concepto):  # noqa: F811
    _, sesion, _ = producto(alexa, **slots)
    assert (sesion["pendiente"]["monto"], sesion["pendiente"]["concepto"]) == (monto, concepto)


@pytest.mark.parametrize(
    "slots, frase",
    [
        ({"producto": "pizza"}, "No tengo pizza"),
        ({"producto": "café"}, "Café americano y Café latte"),
        ({"producto": "?"}, "No escuché el producto"),
        ({"cantidad": "0", "producto": "concha"}, "de 1 a 50"),
        ({"cantidad": "99", "producto": "concha"}, "de 1 a 50"),
        ({"cantidad": "?", "producto": "pizza <b>"}, "No tengo"),
        ({"cantidad": "10", "producto": "sándwich de pavo"}, "hasta 500 pesos"),  # 850 pasa el máximo por voz
    ],
)
def test_lo_que_no_se_puede_cobrar_borra_el_pendiente(alexa, slots, frase):  # noqa: F811
    """Si el segundo pedido no se entiende, el código no debe cobrar el primero."""
    _, sesion, _ = producto(alexa, producto="latte")
    texto, sesion, _ = producto(alexa, sesion=sesion, **slots)
    assert frase in texto and "pendiente" not in sesion


LATTE_Y_PAVO = ("105.00", "1 x Café latte, 1 x Sándwich de pavo")


@pytest.mark.parametrize(
    "slots, esperado",
    [
        ({"producto": "café latte", "productoDos": "sándwich de pavo"}, LATTE_Y_PAVO),
        ({"producto": "café latte y un sándwich de pavo"}, LATTE_Y_PAVO),  # todo en un hueco
        ({"cantidad": "1", "producto": "café latte un sandwich de pavo al cliente"}, LATTE_Y_PAVO),
        ({"cantidad": "2", "producto": "latte", "cantidadDos": "3", "productoDos": "conchas"}, ("106.00", "2 x Café latte, 3 x Concha")),
        ({"producto": "sándwich de pavo y té chai"}, ("143.00", "1 x Sándwich de pavo, 1 x Té chai")),
        ({"producto": "una concha", "productoDos": "una concha"}, ("44.00", "2 x Concha")),
        ({"producto": "latte", "productoDos": "concha", "productoTres": "agua mineral"}, ("72.00", "1 x Café latte y 2 más")),
    ],
)
def test_varios_productos_en_un_pedido(alexa, slots, esperado):  # noqa: F811
    texto, sesion, _ = producto(alexa, **slots)
    assert (sesion["pendiente"]["monto"], sesion["pendiente"]["concepto"]) == esperado, texto
    decir(alexa, intent="CodigoIntent", slots={"codigo": CODIGO}, sesion=sesion)
    assert cuantos_cobros(alexa) == 1


def test_si_un_producto_no_esta_no_se_cobra_el_pedido_a_medias(alexa):  # noqa: F811
    texto, sesion, _ = producto(alexa, producto="latte", productoDos="pizza")
    assert "No tengo pizza" in texto and "pendiente" not in sesion


def test_un_producto_con_y_en_el_nombre_no_se_parte(alexa):  # noqa: F811
    alexa.put("/productos", content="Producto,Precio\nSándwich de jamón y queso,50\nPizza 4 quesos,90\nConcha,20".encode(), headers=AUTH)
    _, sesion, _ = producto(alexa, producto="un sándwich de jamón y queso y dos conchas")
    assert sesion["pendiente"]["productos"] == [["Sándwich de jamón y queso", 1], ["Concha", 2]]
    _, sesion, _ = producto(alexa, producto="pizza 4 quesos")
    assert sesion["pendiente"]["productos"] == [["Pizza 4 quesos", 1]]


def test_agregar_antes_del_codigo(alexa):  # noqa: F811
    agregar = lambda sesion, **slots: decir(alexa, intent="AgregarProductoIntent", slots=slots, sesion=sesion)  # noqa: E731
    _, sesion, _ = producto(alexa, producto="latte", cliente="Juan")
    texto, sesion, fin = agregar(sesion, producto="una concha")
    assert "Para cobrar 42 pesos a Juan" in texto and fin is False
    texto, sesion, _ = agregar(sesion, producto="pizza")  # no se entendió: el pedido queda igual y se dice
    assert "No tengo pizza" in texto and "sigue en 42 pesos" in texto and sesion["pendiente"]["monto"] == "42.00"
    _, sesion, _ = agregar({}, producto="latte")  # sin pedido previo, empieza uno
    assert sesion["pendiente"]["monto"] == "20.00"
    _, sesion, _ = decir(alexa, intent="CobrarIntent", slots={"pesos": "5"})
    texto, sesion, _ = agregar(sesion, producto="latte")
    assert "por monto" in texto and sesion["pendiente"]["monto"] == "5.00"


def test_pesos_tomado_como_producto(alexa):  # noqa: F811
    _, sesion, _ = producto(alexa, cantidad="5", producto="pesos", cliente="Juan")
    assert sesion["pendiente"] == {"monto": "5.00", "cliente": "Juan"}


def test_en_modo_real_el_tope_de_pey_se_avisa_antes_del_codigo(tmp_path):
    """PEY_MAX_PESOS=100: cinco cafés (100) pasan; seis (120) se rechazan sin pedir código ni tocar Pey."""
    ajustes = _settings(tmp_path, pey_modo="real", pey_api_key="k", pey_webhook_secret="whsec_" + "QUJD" * 8, pey_max_pesos="100")
    with TestClient(create_app(ajustes, verificadores_alexa=[TimestampVerifier()])) as c:
        _, sesion, _ = producto(c, cantidad="5", producto="latte")
        assert sesion["pendiente"]["monto"] == "100.00"
        texto, sesion, fin = producto(c, cantidad="6", producto="latte")
        assert "hasta 100 pesos" in texto and "pendiente" not in sesion and fin is True
        assert cuantos_cobros(c) == 0


def test_al_abrir_alexa_aprende_la_lista_actual(alexa):  # noqa: F811
    alexa.put("/productos", content=CSV, headers=AUTH)
    directiva = alexa.post("/alexa", json=peticion(tipo="LaunchRequest")).json()["response"]["directives"][0]
    assert directiva["type"] == "Dialog.UpdateDynamicEntities" and directiva["updateBehavior"] == "REPLACE"
    assert directiva["types"][0]["name"] == "PRODUCTO"
    assert [v["name"]["value"] for v in directiva["types"][0]["values"]] == ["Taco al pastor", "Agua de jamaica"]


def test_concepto_para_el_banco():
    assert _concepto_bancario("2 x Panqué de plátano") == "2 x Panque de platano"
    assert len(_concepto_bancario("ñ" * 60)) == 40
