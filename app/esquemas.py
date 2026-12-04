"""Formas de entrada y salida de la API (validación con Pydantic)."""

import re
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _limpiar_texto(valor: str | None) -> str | None:
    if valor is None:
        return None
    valor = _CONTROL.sub("", valor).strip()
    return valor or None


class CobroEntrada(BaseModel):
    model_config = ConfigDict(extra="forbid")

    monto: Decimal = Field(gt=0, le=Decimal("1000000"), decimal_places=2, description="Pesos MXN, máximo 2 decimales")
    cliente: str = Field("Cliente", max_length=60, description="A quién se le cobra, p. ej. 'Juan'")
    concepto: str | None = Field(None, max_length=40, description="Lo que ve el pagador (máx. 40 caracteres)")
    canal: Literal["qr", "push"] = Field("qr", description="qr = pantalla; push = notificación CoDi al celular")
    telefono: str | None = Field(None, pattern=r"^[0-9]{10}$", description="10 dígitos, obligatorio si canal=push")

    @field_validator("cliente", "concepto", mode="before")
    @classmethod
    def _limpiar(cls, valor):
        return _limpiar_texto(valor) if isinstance(valor, str) else valor

    @model_validator(mode="after")
    def _validar_canal(self) -> "CobroEntrada":
        if not self.cliente:
            self.cliente = "Cliente"
        if self.canal == "push" and not self.telefono:
            raise ValueError("Para canal 'push' se necesita 'telefono' (10 dígitos).")
        if self.canal == "qr":
            self.telefono = None
        return self


class CobroSalida(BaseModel):
    folio: str
    monto: str = Field(description="Pesos con 2 decimales, como texto para no perder precisión")
    cliente: str
    concepto: str
    canal: str
    telefono: str | None = Field(None, description="Enmascarado: ******1234")
    estado: str
    creado_en: int
    expira_en: int
    pagado_en: int | None = None
    monto_pagado: str | None = None
    clave_rastreo: str | None = None
    transaccion: str | None = None
    qr_url: str | None = None
    error: str | None = None
