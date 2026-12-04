from ..config import Settings
from .base import FirmaInvalida, MontoExcedeTope, PeyClient, PeyError, PushCreado, QrCreado
from .real import PeyClientReal
from .simulado import PeyClientSimulado

__all__ = [
    "FirmaInvalida",
    "MontoExcedeTope",
    "PeyClient",
    "PeyClientReal",
    "PeyClientSimulado",
    "PeyError",
    "PushCreado",
    "QrCreado",
    "crear_cliente_pey",
]


def crear_cliente_pey(settings: Settings) -> PeyClient:
    """PEY_MODO decide cuál implementación se usa. Es el único lugar donde se elige."""
    if settings.pey_modo == "real":
        return PeyClientReal(
            api_key=settings.pey_api_key.get_secret_value(),
            webhook_secret=settings.pey_webhook_secret.get_secret_value(),
            base_url=settings.pey_base_url,
            max_pesos=settings.pey_max_pesos,
        )
    secreto = settings.simulador_webhook_secret.get_secret_value() if settings.simulador_webhook_secret else None
    return PeyClientSimulado(webhook_secret=secreto or None)
