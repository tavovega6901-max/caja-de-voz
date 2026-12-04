"""Código de confirmación por voz: se guarda solo su hash, nunca el número.

Generar el hash para ALEXA_CODIGO_HASH (te pide el código sin mostrarlo en pantalla):

    python -m app.alexa.codigo

Formato:  pbkdf2_sha256:<iteraciones>:<sal en hex>:<hash en hex>
Se usa ':' y hex para que el valor no tenga caracteres raros en .env ni en Render.
"""

import getpass
import hashlib
import hmac
import os
import re

ITERACIONES = 600_000
PATRON_CODIGO = re.compile(r"^[0-9]{4}$")  # AMAZON.FOUR_DIGIT_NUMBER
_PATRON_HASH = re.compile(r"^pbkdf2_sha256:([0-9]{4,7}):([0-9a-f]{32}):([0-9a-f]{64})$")


def generar_hash(codigo: str, iteraciones: int = ITERACIONES) -> str:
    if not PATRON_CODIGO.match(codigo):
        raise ValueError("El código debe ser de exactamente 4 dígitos.")
    sal = os.urandom(16)
    derivado = hashlib.pbkdf2_hmac("sha256", codigo.encode(), sal, iteraciones)
    return f"pbkdf2_sha256:{iteraciones}:{sal.hex()}:{derivado.hex()}"


def hash_valido(valor: str) -> bool:
    return bool(_PATRON_HASH.match(valor))


def verificar_codigo(codigo: str, hash_guardado: str) -> bool:
    partes = _PATRON_HASH.match(hash_guardado)
    if not partes or not PATRON_CODIGO.match(codigo or ""):
        return False
    iteraciones, sal, esperado = int(partes[1]), bytes.fromhex(partes[2]), bytes.fromhex(partes[3])
    derivado = hashlib.pbkdf2_hmac("sha256", codigo.encode(), sal, iteraciones)
    return hmac.compare_digest(derivado, esperado)


if __name__ == "__main__":
    primero = getpass.getpass("Código de 4 dígitos (no se ve al escribir): ").strip()
    segundo = getpass.getpass("Repítelo: ").strip()
    if primero != segundo:
        raise SystemExit("No coinciden. Intenta de nuevo.")
    try:
        print("\nPega esta línea en tu .env:\n")
        print(f"ALEXA_CODIGO_HASH={generar_hash(primero)}")
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
