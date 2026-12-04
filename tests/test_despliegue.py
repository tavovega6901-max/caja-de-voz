"""Revisiones del despliegue en Render, sin necesitar Render ni Postgres."""

from pathlib import Path

import yaml
from sqlalchemy import create_mock_engine

from app.config import Settings
from app.db import Base, crear_motor, normalizar_url

RAIZ = Path(__file__).parent.parent


def test_url_de_render_usa_psycopg():
    assert normalizar_url("postgresql://u:p@host:5432/caja") == "postgresql+psycopg://u:p@host:5432/caja"
    assert normalizar_url("postgres://u:p@host/caja") == "postgresql+psycopg://u:p@host/caja"
    assert normalizar_url("sqlite:///./caja.db") == "sqlite:///./caja.db"
    motor = crear_motor("postgresql://u:p@host:5432/caja")  # no conecta: solo arma el motor
    assert motor.dialect.name == "postgresql" and motor.dialect.driver == "psycopg"


def test_las_tablas_compilan_para_postgres():
    sentencias = []
    motor = create_mock_engine("postgresql+psycopg://", lambda sql, *a, **k: sentencias.append(str(sql.compile(dialect=motor.dialect))))
    Base.metadata.create_all(motor, checkfirst=False)
    ddl = "\n".join(sentencias)
    assert "CREATE TABLE cobros" in ddl and "CREATE TABLE eventos_webhook" in ddl


def test_render_yaml_coincide_con_la_configuracion():
    blueprint = yaml.safe_load((RAIZ / "render.yaml").read_text(encoding="utf-8"))
    web = blueprint["services"][0]
    assert web["plan"] == "free" and web["healthCheckPath"] == "/salud"
    assert "app.main:create_app --factory" in web["startCommand"] and "$PORT" in web["startCommand"]

    campos = {nombre.upper() for nombre in Settings.model_fields}
    secretos = {"PEY_API_KEY", "PEY_WEBHOOK_SECRET", "CAJA_API_TOKEN", "ALEXA_USER_ID", "ALEXA_CODIGO_HASH", "ALEXA_SKILL_ID"}
    for var in web["envVars"]:
        assert var["key"] in campos, f"{var['key']} no existe en Settings"
        if var["key"] in secretos:
            assert "value" not in var, f"{var['key']} no debe ir escrito en render.yaml"

    base = blueprint["databases"][0]
    assert base["ipAllowList"] == [] and base["region"] == web["region"]
    assert web["envVars"][0]["fromDatabase"]["name"] == base["name"]


def test_version_de_python_fijada():
    assert (RAIZ / ".python-version").read_text().strip() == "3.13"
