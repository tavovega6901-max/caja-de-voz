"""Base de datos: SQLite en local, Postgres al desplegar (misma URL, distinto valor).

Los montos se guardan en CENTAVOS enteros para no tener errores de redondeo;
solo se convierten a pesos decimales al hablar con Pey o al responder JSON.
"""

from sqlalchemy import Integer, String, Text, create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


class Base(DeclarativeBase):
    pass


class Cobro(Base):
    __tablename__ = "cobros"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    folio: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    monto_centavos: Mapped[int] = mapped_column(Integer)
    cliente: Mapped[str] = mapped_column(String(60))
    concepto: Mapped[str] = mapped_column(String(40))
    canal: Mapped[str] = mapped_column(String(8))  # "qr" | "push"
    telefono: Mapped[str | None] = mapped_column(String(10))
    # creando -> pendiente -> pagado | pago_incompleto ; o error | rechazado
    # ("expirado" no se guarda: se calcula al leer con expira_en)
    estado: Mapped[str] = mapped_column(String(16), default="creando")
    num_ref: Mapped[str] = mapped_column(String(7), default="0")
    pey_id: Mapped[str | None] = mapped_column(String(64), index=True)  # IDC del QR o transactionId del push
    pey_codi_id: Mapped[str | None] = mapped_column(String(32))  # folio Banxico del push
    qr_string: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(String(200))
    creado_en: Mapped[int] = mapped_column(Integer)
    expira_en: Mapped[int] = mapped_column(Integer)
    pagado_en: Mapped[int | None] = mapped_column(Integer)
    monto_pagado_centavos: Mapped[int | None] = mapped_column(Integer)
    pey_transaction_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    clave_rastreo: Mapped[str | None] = mapped_column(String(40))


class EventoWebhook(Base):
    """Un renglón por webhook-id recibido: así un webhook repetido no se aplica dos veces."""

    __tablename__ = "eventos_webhook"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    webhook_id: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    tipo: Mapped[str] = mapped_column(String(60))
    recibido_en: Mapped[int] = mapped_column(Integer)
    procesado_en: Mapped[int | None] = mapped_column(Integer)
    resultado: Mapped[str | None] = mapped_column(String(40))
    payload: Mapped[str] = mapped_column(Text)  # solo tipo, ids, monto y fecha; nada de la persona


class Producto(Base):
    """Lista de precios que subió el negocio. Vacía = se usa la de ejemplo (datos/productos.csv)."""

    __tablename__ = "lista_productos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    nombre: Mapped[str] = mapped_column(String(60))
    precio_centavos: Mapped[int] = mapped_column(Integer)


def normalizar_url(database_url: str) -> str:
    """Render entrega 'postgresql://...'; SQLAlchemy necesita saber que usamos psycopg 3."""
    for prefijo in ("postgres://", "postgresql://"):
        if database_url.startswith(prefijo):
            return "postgresql+psycopg://" + database_url[len(prefijo) :]
    return database_url


def crear_motor(database_url: str) -> Engine:
    url = normalizar_url(database_url)
    if url.startswith("sqlite"):
        return create_engine(url, connect_args={"check_same_thread": False})
    # pool_pre_ping: revisa la conexión antes de usarla (Render cierra las inactivas).
    return create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5)


def crear_fabrica_sesiones(motor: Engine) -> sessionmaker:
    return sessionmaker(motor, expire_on_commit=False)
