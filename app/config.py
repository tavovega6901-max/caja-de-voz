"""Configuración leída de variables de entorno (o de .env en local).

Los secretos se guardan como SecretStr: si alguien imprime la configuración
por error, salen como '**********' y no en texto plano.
"""

from decimal import Decimal
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Pey
    pey_modo: Literal["simulado", "real"] = "simulado"
    pey_api_key: SecretStr | None = None
    pey_webhook_secret: SecretStr | None = None
    pey_base_url: str = "https://api.pey.mx"
    pey_max_pesos: Decimal = Field(Decimal("0.01"), gt=0)

    # Caja
    caja_api_token: SecretStr
    cobro_expiracion_segundos: int = Field(900, ge=360)
    database_url: str = "sqlite:///./caja.db"
    simulador_webhook_secret: SecretStr | None = None

    # Demo pública en /demo (cobros fijos de 1 peso, sin claves). "false" la apaga.
    demo_publica: bool = True

    # Alexa (Etapa 2). Si falta alguna de las tres primeras, POST /alexa responde 503.
    alexa_skill_id: str | None = None
    alexa_user_id: SecretStr | None = None
    alexa_codigo_hash: SecretStr | None = None
    monto_maximo_voz_pesos: Decimal = Field(Decimal("500"), gt=0)

    @property
    def alexa_configurada(self) -> bool:
        return bool(
            self.alexa_skill_id
            and self.alexa_user_id
            and self.alexa_user_id.get_secret_value()
            and self.alexa_codigo_hash
            and self.alexa_codigo_hash.get_secret_value()
        )

    @model_validator(mode="after")
    def _validar(self) -> "Settings":
        if len(self.caja_api_token.get_secret_value()) < 16:
            raise ValueError("CAJA_API_TOKEN debe tener al menos 16 caracteres.")
        if self.alexa_codigo_hash and self.alexa_codigo_hash.get_secret_value():
            from .alexa.codigo import hash_valido  # import local: evita ciclo

            if not hash_valido(self.alexa_codigo_hash.get_secret_value()):
                raise ValueError("ALEXA_CODIGO_HASH no tiene el formato correcto. Genéralo con: python -m app.alexa.codigo")
        if self.pey_modo == "real":
            faltan = [
                nombre.upper()
                for nombre in ("pey_api_key", "pey_webhook_secret")
                if not getattr(self, nombre) or not getattr(self, nombre).get_secret_value()
            ]
            if faltan:
                raise ValueError(f"PEY_MODO=real requiere: {', '.join(faltan)}")
        return self
