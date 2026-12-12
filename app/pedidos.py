"""Entender un pedido dicho o escrito: "dos cafés latte y una concha".

Lo usan la skill de Alexa y la demo web, así las dos cobran exactamente igual.
"""

import re
from decimal import Decimal

from . import catalogo

MAX_CANTIDAD = 50
NUMEROS = {"un": 1, "una": 1, "uno": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10}

_NUMERO = r"(?:" + "|".join(NUMEROS) + r"|[0-9]{1,3})"
_ENTRE_PRODUCTOS = re.compile(rf"\s*,\s*(?:y\s+)?|\s+(?:y|más)\s+|\s+(?={_NUMERO}\s)", re.IGNORECASE)

Pedido = list[tuple[catalogo.Renglon, int]]


class ErrorPedido(Exception):
    """El pedido no se puede cobrar; el mensaje es lo que se le dice a la persona (texto plano)."""


def separar_cantidad(cantidad: str, producto: str) -> tuple[int | None, str]:
    """Junta el hueco {cantidad} con un posible número al inicio de {producto} ("dos conchas").
    Devuelve (None, producto) si la cantidad no se puede usar."""
    producto = re.sub(r"\s+(al|para el|a el) cliente$", "", producto.strip(), flags=re.IGNORECASE)
    primera, _, resto = producto.partition(" ")
    if not cantidad and resto and (primera.lower() in NUMEROS or re.fullmatch(r"[0-9]{1,3}", primera)):
        cantidad, producto = str(NUMEROS.get(primera.lower(), primera)), resto
    if not cantidad:
        return 1, producto
    if not re.fullmatch(r"[0-9]{1,3}", cantidad) or not 1 <= int(cantidad) <= MAX_CANTIDAD:
        return None, producto
    return int(cantidad), producto


def separar_productos(lista: list[catalogo.Renglon], dicho: str) -> list[str]:
    """«café latte y un sándwich de pavo» -> dos productos. Si un producto de la lista lleva
    "y" o un número en el nombre («sándwich de jamón y queso»), no se parte."""
    cortes = [(0, 0)] + [m.span() for m in _ENTRE_PRODUCTOS.finditer(dicho)] + [(len(dicho), len(dicho))]
    productos, i = [], 0
    while i < len(cortes) - 1:
        for j in range(len(cortes) - 1, i, -1):  # primero el trozo más largo que sea un solo producto
            trozo = dicho[cortes[i][1] : cortes[j][0]].strip()
            if j == i + 1 or catalogo.contiene(lista, separar_cantidad("", trozo)[1]):
                break
        if trozo:
            productos.append(trozo)
        i = j
    return productos


def entender(lista: list[catalogo.Renglon], dichos: list[tuple[str, str]]) -> Pedido:
    """(cantidad, producto) tal como se dijeron -> renglones de la lista. ErrorPedido si alguno
    no se entiende: nunca se cobra un pedido a medias."""
    pedido: dict[str, tuple[catalogo.Renglon, int]] = {}
    for cantidad, dicho in dichos:
        piezas, dicho = separar_cantidad(cantidad, dicho)
        if piezas is None:
            raise ErrorPedido(f"Puedo cobrar de 1 a {MAX_CANTIDAD} piezas de cada producto.")
        if not dicho:
            raise ErrorPedido("No escuché el producto.")
        encontrados = catalogo.buscar(lista, dicho)
        if not encontrados:
            raise ErrorPedido(f"No tengo {dicho} en la lista de productos.")
        if len(encontrados) > 1:
            opciones = [r.nombre for r in encontrados[:4]]
            raise ErrorPedido(f"Tengo {', '.join(opciones[:-1])} y {opciones[-1]}. Dime el nombre completo.")
        sumar(pedido, encontrados[0], piezas)
    return list(pedido.values())


def sumar(pedido: dict[str, tuple[catalogo.Renglon, int]], renglon: catalogo.Renglon, piezas: int) -> None:
    """"Una concha y una concha" son dos conchas."""
    pedido[renglon.nombre] = (renglon, piezas + pedido.get(renglon.nombre, (renglon, 0))[1])


def total(pedido: Pedido) -> Decimal:
    return sum((r.precio * piezas for r, piezas in pedido), Decimal(0))


def resumir(pedido: Pedido) -> str:
    """El concepto del cobro, en los 40 caracteres que permite Pey."""
    partes = [f"{piezas} x {r.nombre}" for r, piezas in pedido]
    completo = ", ".join(partes)
    if len(completo) <= 40 or len(partes) == 1:
        return completo[:40].strip()
    return f"{partes[0][:32].strip()} y {len(partes) - 1} más"
