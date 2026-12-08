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


def test_sin_alexa_no_se_carga_oscrypto(tmp_path):
    """En Render, oscrypto 1.3.0 truena al detectar OpenSSL 3. Sin Alexa configurada,
    la app no debe ni importarlo (así la pantalla y los cobros funcionan igual)."""
    import subprocess
    import sys

    codigo = (
        "import sys\n"
        "from app.main import create_app\n"
        "from app.config import Settings\n"
        f"create_app(Settings(_env_file=None, caja_api_token='x'*20, database_url='sqlite:///{(tmp_path / 'a.db').as_posix()}'))\n"
        "cargados = [m for m in ('certvalidator', 'oscrypto', 'ask_sdk_webservice_support.verifier') if m in sys.modules]\n"
        "print(cargados)\n"
        "sys.exit(1 if cargados else 0)\n"
    )
    r = subprocess.run([sys.executable, "-c", codigo], cwd=RAIZ, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_si_la_skill_no_carga_la_app_sigue_viva(tmp_path, monkeypatch):
    import builtins

    from fastapi.testclient import TestClient

    from app.main import create_app
    from tests.test_alexa import _settings, peticion

    importar = builtins.__import__

    def import_que_falla(nombre, *args, **kwargs):
        if nombre.endswith("alexa.skill") or (args and args[2] and "skill" in (args[2] or ()) and nombre == "alexa"):
            raise ImportError("simula oscrypto: Error detecting the version of libcrypto")
        return importar(nombre, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_que_falla)
    app = create_app(_settings(tmp_path))
    monkeypatch.setattr(builtins, "__import__", importar)
    with TestClient(app) as c:
        assert c.get("/salud").json()["ok"] is True
        assert c.post("/alexa", json=peticion(intent="EstadoIntent")).status_code == 503


def test_oscrypto_fijado_al_commit_oficial():
    """Sin este pin, Render instala oscrypto 1.3.0 de PyPI y /alexa no arranca (OpenSSL 3)."""
    lineas = (RAIZ / "requirements.txt").read_text(encoding="utf-8").splitlines()
    pin = [l for l in lineas if l.startswith("oscrypto")]
    assert pin == ["oscrypto @ git+https://github.com/wbond/oscrypto.git@76bfdcb7285d856c44f8d0fbafe0ecca1c6d2f8b"]
