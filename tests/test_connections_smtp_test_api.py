"""`POST /admin/connections/email_smtp/test` y la validación de correo al guardar (HU-CONN-30), sin base."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from core.api import deps
from core.api.errors import ApiError, api_error_handler, validation_error_handler
from core.api.routers import connections as router_mod
from core.db.models import Admin
from core.gateway import email_smtp_test as prueba

RUTA = "/api/v1/admin/connections/email_smtp/test"
TENANT = uuid.uuid4()
CUERPO = {
    "host": "smtp.ejemplo.com",
    "port": 587,
    "security": "starttls",
    "username": "ventas@ejemplo.com",
    "password": "s3cr3t-Clave!",
    "from_address": "ventas@ejemplo.com",
}


class _Sesion:
    def __init__(self) -> None:
        self.filas: list = []

    def add(self, fila) -> None:
        self.filas.append(fila)


@pytest.fixture
def auditoria(monkeypatch: pytest.MonkeyPatch) -> list:
    sesion = _Sesion()

    @asynccontextmanager
    async def fake():
        yield sesion

    monkeypatch.setattr(router_mod, "get_session", fake)
    return sesion.filas


def _cliente(monkeypatch: pytest.MonkeyPatch, *, rol: str = "colaborador", acceso: str | None = "write") -> TestClient:
    async def principal():
        admin = Admin(username="x", email="quien.prueba@negocio.co", password_hash="x", role=rol, active=True)
        admin.id = uuid.uuid4()
        yield deps.Principal(admin=admin, tenant_id=TENANT, tenants=[], permissions={})

    async def acceso_falso(_admin, _seccion, _tenant):
        return acceso

    monkeypatch.setattr(deps, "effective_access", acceso_falso)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_error_handler)  # type: ignore[arg-type]
    app.include_router(router_mod.router, prefix="/api/v1")
    app.dependency_overrides[deps.get_principal] = principal
    return TestClient(app)


def _simula(monkeypatch: pytest.MonkeyPatch, codigo: str = "ok", espera: int | None = None) -> list:
    llamadas: list = []

    async def falso(datos, *, tenant_id, admin_id, destinatario):
        llamadas.append((datos, tenant_id, destinatario))
        return prueba._resultado(codigo, espera_s=espera)

    monkeypatch.setattr(prueba, "probar_conexion", falso)
    return llamadas


def test_el_correo_va_al_de_quien_prueba_y_se_audita_sin_secretos(monkeypatch, auditoria) -> None:
    llamadas = _simula(monkeypatch)
    r = _cliente(monkeypatch).post(RUTA, json=CUERPO)

    assert r.status_code == 200
    assert r.json()["ok"] is True and r.json()["codigo"] == "ok"
    (datos, tenant, destinatario), = llamadas
    assert destinatario == "quien.prueba@negocio.co" and tenant == TENANT
    assert datos.password == "s3cr3t-Clave!"
    assert "s3cr3t" not in r.text
    (fila,) = auditoria
    assert fila.tenant_id == TENANT and fila.action == "connection.smtp_tested"
    assert fila.input == {"host": "smtp.ejemplo.com", "port": 587, "codigo": "ok"}
    assert "s3cr3t" not in repr(fila.input) and "ventas@" not in repr(fila.input)


@pytest.mark.parametrize("extra", [{"destinatario": "otro@x.com"}, {"to": "otro@x.com"}, {"connection_id": str(uuid.uuid4())}])
def test_no_hay_destinatario_libre_ni_connection_id(monkeypatch, auditoria, extra) -> None:
    llamadas = _simula(monkeypatch)
    r = _cliente(monkeypatch).post(RUTA, json={**CUERPO, **extra})
    assert r.status_code == 422 and llamadas == []
    assert "s3cr3t" not in r.text


def test_sin_escritura_en_conexiones_es_403(monkeypatch, auditoria) -> None:
    llamadas = _simula(monkeypatch)
    assert _cliente(monkeypatch, acceso="read").post(RUTA, json=CUERPO).status_code == 403
    assert _cliente(monkeypatch, acceso=None).post(RUTA, json=CUERPO).status_code == 403
    assert llamadas == []


def test_demasiadas_pruebas_es_429_con_retry_after(monkeypatch, auditoria) -> None:
    _simula(monkeypatch, "demasiadas_pruebas", espera=3600)
    r = _cliente(monkeypatch).post(RUTA, json=CUERPO)
    assert r.status_code == 429 and r.headers["Retry-After"] == "3600"
    assert r.json()["codigo"] == "demasiadas_pruebas" and r.json()["espera_s"] == 3600


def test_error_de_validacion_no_devuelve_la_contrasena(monkeypatch, auditoria) -> None:
    r = _cliente(monkeypatch).post(RUTA, json={**CUERPO, "port": "no-es-numero"})
    assert r.status_code == 422 and "s3cr3t" not in r.text


# --- guardado ----------------------------------------------------------------------------------


async def test_guardar_rechaza_host_interno_y_puerto(monkeypatch) -> None:
    valores = {"host": "10.0.0.5", "port": 587}
    with pytest.raises(ApiError) as exc:
        await router_mod._validar_correo_al_guardar(valores, valores, {})
    assert exc.value.code == "host_no_permitido"
    valores = {"host": "smtp.ejemplo.com", "port": 6379}
    with pytest.raises(ApiError) as exc:
        await router_mod._validar_correo_al_guardar(valores, valores, {})
    assert exc.value.code == "puerto_no_permitido"


async def test_guardar_rechaza_nombre_que_resuelve_a_ip_privada(monkeypatch) -> None:
    import socket

    monkeypatch.setattr(
        socket, "getaddrinfo", lambda h, p, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.0.4", p))]
    )
    valores = {"host": "interno.ejemplo.com", "port": 587}
    with pytest.raises(ApiError) as exc:
        await router_mod._validar_correo_al_guardar(valores, valores, {})
    assert exc.value.code == "host_no_permitido"


async def test_cambiar_host_puerto_o_usuario_exige_reescribir_la_contrasena(monkeypatch) -> None:
    import socket

    monkeypatch.setattr(
        socket, "getaddrinfo", lambda h, p, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", p))]
    )
    previo = {"host": "smtp.ejemplo.com", "port": 587, "username": "u@x.com", "password": "vieja"}
    # lo guardado conserva la contraseña vacía cuando no cambia a dónde se envía
    nuevo = {**previo}
    await router_mod._validar_correo_al_guardar({"host": "smtp.ejemplo.com", "password": ""}, nuevo, previo)
    for cambio in ({"host": "smtp.otro.com"}, {"port": 465}, {"username": "otro@x.com"}):
        valores = {**previo, **cambio}
        with pytest.raises(ApiError) as exc:
            await router_mod._validar_correo_al_guardar({**cambio, "password": ""}, valores, previo)
        assert exc.value.code == "password_required"
        # con la contraseña nueva sí
        await router_mod._validar_correo_al_guardar({**cambio, "password": "nueva"}, valores, previo)


def test_openapi_documenta_la_ruta() -> None:
    app = FastAPI()
    app.include_router(router_mod.router, prefix="/api/v1")
    ruta = app.openapi()["paths"][RUTA]["post"]
    assert "429" in ruta["responses"]


async def test_guardar_rechaza_apagar_el_cifrado(monkeypatch) -> None:
    import socket

    monkeypatch.setattr(
        socket, "getaddrinfo", lambda h, p, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", p))]
    )
    valores = {"host": "smtp.ejemplo.com", "port": 587, "use_tls": False}
    with pytest.raises(ApiError) as exc:
        await router_mod._validar_correo_al_guardar(valores, valores, {})
    assert exc.value.code == "tls_required"
