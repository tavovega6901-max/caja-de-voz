import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

TOKEN = "token-de-pruebas-1234567890"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def hacer_settings(tmp_path, **extra) -> Settings:
    valores = dict(
        caja_api_token=TOKEN,
        database_url=f"sqlite:///{(tmp_path / 'pruebas.db').as_posix()}",
        pey_modo="simulado",
    )
    valores.update(extra)
    return Settings(_env_file=None, **valores)  # nunca leer el .env real en pruebas


@pytest.fixture
def cliente(tmp_path):
    app = create_app(hacer_settings(tmp_path))
    with TestClient(app) as c:
        yield c


@pytest.fixture
def crear(cliente):
    def _crear(**datos):
        cuerpo = {"monto": 200, "cliente": "Juan", **datos}
        r = cliente.post("/cobros", json=cuerpo, headers=AUTH)
        assert r.status_code == 201, r.text
        return r.json()

    return _crear
