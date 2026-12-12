"""Lista de productos y precios del negocio.

Se sube como Excel (.xlsx) o CSV con dos columnas, Producto y Precio, y queda en la base de
datos. La skill busca aquí el precio de lo que se pide por voz.
"""

import csv
import io
import re
import unicodedata
import zipfile
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from itertools import islice
from pathlib import Path

from openpyxl import Workbook, load_workbook
from sqlalchemy import delete, select
from sqlalchemy.orm import sessionmaker

from .db import Producto

LISTA_EJEMPLO = Path(__file__).parent.parent / "datos" / "productos.csv"
MAX_BYTES = 1_000_000
MAX_BYTES_DESCOMPRIMIDO = 20_000_000  # un .xlsx es un zip: evita archivos que se inflan al abrirlos
MAX_PRODUCTOS = 500
MAX_NOMBRE = 60
PRECIO_MAXIMO = Decimal("1000000")
PARECIDO_MINIMO = 0.8

ENCABEZADOS_NOMBRE = {"producto", "productos", "nombre", "articulo", "descripcion"}
ENCABEZADOS_PRECIO = {"precio", "precios", "costo", "importe", "precio mxn"}
PALABRAS_SIN_PESO = {"un", "una", "uno", "el", "la", "los", "las", "de", "del", "con"}


class ErrorLista(ValueError):
    """Problema en el archivo, explicado para quien lo subió."""


@dataclass(frozen=True)
class Renglon:
    nombre: str
    precio: Decimal


# ---------- leer el archivo ----------


def sin_acentos(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", texto) if not unicodedata.combining(c))


def _titulo(valor) -> str:
    return " ".join(sin_acentos(str(valor or "")).lower().split())


def leer_precio(valor) -> Decimal | None:
    """Acepta 65, 65.5, "$65.00", "1,250.50" y "65,50"."""
    if valor is None or isinstance(valor, bool):
        return None
    texto = re.sub(r"(?i)mxn|pesos|\$|\s", "", str(valor))
    if re.fullmatch(r"\d+,\d{1,2}", texto):
        texto = texto.replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", texto):
        texto = texto.replace(",", "")
    if not re.fullmatch(r"\d+(\.\d+)?", texto):
        return None
    try:
        precio = Decimal(texto)
        if not 0 < precio <= PRECIO_MAXIMO:
            return None
        # Excel a veces guarda 45.1 como 45.099999999999994: eso sí se redondea; 45.123 no se acepta.
        redondeado = precio.quantize(Decimal("0.01"))
    except InvalidOperation:
        return None
    return redondeado if redondeado > 0 and abs(precio - redondeado) < Decimal("0.000001") else None


def _filas_excel(contenido: bytes) -> list[list]:
    try:
        with zipfile.ZipFile(io.BytesIO(contenido)) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_BYTES_DESCOMPRIMIDO:
                raise ErrorLista("El Excel es demasiado grande.")
        libro = load_workbook(io.BytesIO(contenido), read_only=True, data_only=True)
        try:
            hoja = libro.worksheets[0]
            return [list(f) for f in islice(hoja.iter_rows(values_only=True), MAX_PRODUCTOS * 2)]
        finally:
            libro.close()
    except ErrorLista:
        raise
    except Exception as exc:  # openpyxl lanza muchos tipos distintos con archivos dañados
        raise ErrorLista("No pude abrir el Excel. Guárdalo como .xlsx e intenta otra vez.") from exc


def _filas_csv(contenido: bytes) -> list[list]:
    try:
        texto = contenido.decode("utf-8-sig")
    except UnicodeDecodeError:
        texto = contenido.decode("cp1252", errors="replace")  # CSV guardado por Excel en Windows
    if "\x00" in texto:
        raise ErrorLista("Ese archivo no es una lista. Sube un Excel (.xlsx) o un CSV.")
    primera = texto.lstrip().split("\n", 1)[0]
    separador = max(",;\t", key=primera.count)
    try:
        return [list(f) for f in islice(csv.reader(io.StringIO(texto), delimiter=separador), MAX_PRODUCTOS * 2)]
    except csv.Error as exc:
        raise ErrorLista("No pude leer el CSV.") from exc


def leer_lista(contenido: bytes) -> list[Renglon]:
    if not contenido:
        raise ErrorLista("El archivo está vacío.")
    if len(contenido) > MAX_BYTES:
        raise ErrorLista("El archivo pesa más de 1 MB.")
    if contenido.startswith(b"\xd0\xcf\x11\xe0"):
        raise ErrorLista("Es un Excel antiguo (.xls). Guárdalo como .xlsx e intenta otra vez.")
    filas = _filas_excel(contenido) if contenido.startswith(b"PK") else _filas_csv(contenido)

    col_nombre, col_precio, inicio = 0, 1, 0
    for i, fila in enumerate(filas[:10]):  # puede haber un título arriba de los encabezados
        titulos = [_titulo(c) for c in fila]
        nombre = next((n for n, t in enumerate(titulos) if t in ENCABEZADOS_NOMBRE), None)
        precio = next((n for n, t in enumerate(titulos) if t in ENCABEZADOS_PRECIO), None)
        if nombre is not None and precio is not None:
            col_nombre, col_precio, inicio = nombre, precio, i + 1
            break

    renglones: list[Renglon] = []
    vistos: dict[tuple[str, ...], str] = {}
    for numero, fila in enumerate(filas[inicio:], start=inicio + 1):
        celda = lambda n: fila[n] if n < len(fila) else None  # noqa: E731
        nombre = " ".join(str(celda(col_nombre) if celda(col_nombre) is not None else "").split())
        crudo = celda(col_precio)
        if not nombre and crudo in (None, ""):
            continue
        if not nombre:
            raise ErrorLista(f"Fila {numero}: falta el nombre del producto.")
        if len(nombre) > MAX_NOMBRE or not nombre.isprintable() or not nombre[0].isalnum():
            raise ErrorLista(f"Fila {numero}: el nombre debe empezar con letra o número y medir hasta {MAX_NOMBRE} caracteres.")
        precio = leer_precio(crudo)
        if precio is None:
            raise ErrorLista(f"Fila {numero}: el precio de «{nombre}» no es válido.")
        clave = _raices(nombre)
        if not clave:
            raise ErrorLista(f"Fila {numero}: «{nombre}» no se puede reconocer por voz. Usa un nombre con palabras.")
        if clave in vistos:
            raise ErrorLista(f"Fila {numero}: «{nombre}» se repite con «{vistos[clave]}».")
        vistos[clave] = nombre
        renglones.append(Renglon(nombre, precio))
        if len(renglones) > MAX_PRODUCTOS:
            raise ErrorLista(f"La lista puede tener hasta {MAX_PRODUCTOS} productos.")
    if not renglones:
        raise ErrorLista("No encontré productos. Usa dos columnas: Producto y Precio.")
    return renglones


# ---------- guardar y consultar ----------


def guardar_lista(sesiones: sessionmaker, renglones: list[Renglon]) -> None:
    """Reemplaza la lista completa en una sola transacción: o queda la nueva o se conserva la anterior."""
    with sesiones.begin() as s:
        s.execute(delete(Producto))
        s.add_all(Producto(nombre=r.nombre, precio_centavos=int(r.precio * 100)) for r in renglones)


def listar(sesiones: sessionmaker) -> list[Renglon]:
    """La lista que subió el negocio o, si todavía no sube ninguna, la de ejemplo."""
    with sesiones() as s:
        filas = s.scalars(select(Producto).order_by(Producto.id)).all()
    if not filas:
        return leer_lista(LISTA_EJEMPLO.read_bytes())
    return [Renglon(f.nombre, (Decimal(f.precio_centavos) / 100).quantize(Decimal("0.01"))) for f in filas]


def a_excel(renglones: list[Renglon]) -> bytes:
    libro = Workbook()
    hoja = libro.active
    hoja.title = "Productos"
    hoja.append(["Producto", "Precio"])
    for r in renglones:
        hoja.append([r.nombre, r.precio])
        hoja.cell(row=hoja.max_row, column=2).number_format = '"$"#,##0.00'
    hoja.column_dimensions["A"].width = 34
    hoja.column_dimensions["B"].width = 14
    salida = io.BytesIO()
    libro.save(salida)
    return salida.getvalue()


# ---------- encontrar lo que se dijo por voz ----------


def _raices(texto: str) -> tuple[str, ...]:
    """«Cafés lattes» y «café latte» dan lo mismo: sin acentos, sin plural y sin artículos."""
    raices = []
    for palabra in re.findall(r"[a-z0-9]+", sin_acentos(texto).lower()):
        if palabra in PALABRAS_SIN_PESO:
            continue
        if len(palabra) > 3 and palabra.endswith("s"):
            palabra = palabra[:-1]
        if len(palabra) > 3 and palabra.endswith("e"):
            palabra = palabra[:-1]
        raices.append(palabra)
    return tuple(raices)


def contiene(renglones: list[Renglon], dicho: str) -> bool:
    """¿Todas las palabras dichas caben en el nombre de un mismo producto?"""
    buscado = set(_raices(dicho))
    return bool(buscado) and any(buscado <= set(_raices(r.nombre)) for r in renglones)


def buscar(renglones: list[Renglon], dicho: str) -> list[Renglon]:
    """Uno = encontrado; varios = hay que preguntar cuál; ninguno = no está en la lista."""
    buscado = _raices(dicho)
    if not buscado:
        return []
    claves = [(r, _raices(r.nombre)) for r in renglones]
    exactos = [r for r, clave in claves if sorted(clave) == sorted(buscado)]
    if exactos:
        return exactos
    contienen = [r for r, clave in claves if set(buscado) <= set(clave)]
    if contienen:
        return contienen
    # Alexa a veces escribe distinto lo que oye ("late", "cruasán"): se busca el más parecido.
    parecidos = [(SequenceMatcher(None, " ".join(buscado), " ".join(clave)).ratio(), r) for r, clave in claves]
    mejor = max((p for p, _ in parecidos), default=0)
    return [r for p, r in parecidos if p >= PARECIDO_MINIMO and p >= mejor - 0.03]
