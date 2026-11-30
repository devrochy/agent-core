"""Catálogo de proveedores SMTP y seguridad explícita (HU-CONN-29), sin base ni SMTP real."""

from __future__ import annotations

import re
import uuid
from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from core.api import deps
from core.api.errors import ApiError, api_error_handler, validation_error_handler
from core.api.routers import connections as router_mod
from core.db.models import Admin
from core.gateway.channels import email as mod
from core.gateway.connection_types import get_connection_type, normalize_credentials
from core.gateway.email_providers import (
    PROVEEDORES_SMTP,
    aviso_de_conexion,
    get_proveedor,
    resolver_seguridad_al_guardar,
    seguridad_efectiva,
)

IDS = [
    "gmail", "outlook_m365", "zoho", "yahoo", "hostinger_cpanel", "brevo",
    "sendgrid", "mailgun", "amazon_ses", "resend", "otro",
]  # fmt: skip


def test_catalogo_trae_los_once_proveedores_pedidos():
    assert [p.id for p in PROVEEDORES_SMTP] == IDS
    assert len({p.id for p in PROVEEDORES_SMTP}) == len(PROVEEDORES_SMTP)


@pytest.mark.parametrize("pid", [i for i in IDS if i != "otro"])
def test_proveedor_con_campos_completos_y_puerto_valido(pid):
    p = get_proveedor(pid)
    assert p is not None
    assert p.nombre and p.usuario and p.contrasena and p.pasos
    assert p.host and "." in p.host and " " not in p.host
    assert p.port in (25, 465, 587, 2525)
    assert p.security in ("ssl", "starttls")
    # El 465 es SSL implícito; los demás puertos usan STARTTLS.
    assert (p.port == 465) == (p.security == "ssl")
    assert p.docs_url.startswith("https://")
    assert all(not paso.enlace or paso.enlace.startswith("https://") for paso in p.pasos)
    assert all(paso.texto for paso in p.pasos)
    date.fromisoformat(p.revisado_el)


def test_proveedor_otro_deja_servidor_puerto_y_seguridad_vacios():
    p = get_proveedor("otro")
    assert p is not None
    assert (p.host, p.port, p.security) == ("", None, None)
    assert p.host_editable and p.pasos and p.aviso


def test_apikey_y_resend_llevan_el_usuario_literal():
    assert get_proveedor("sendgrid").usuario_literal == "apikey"
    assert get_proveedor("resend").usuario_literal == "resend"


def test_el_catalogo_no_lleva_secretos_ni_datos_de_negocio():
    texto = repr(PROVEEDORES_SMTP)
    assert not re.search(r"re_[A-Za-z0-9]{8,}|SG\.[A-Za-z0-9_-]{10,}|AKIA[0-9A-Z]{12,}", texto)
    assert "@gmail.com" not in texto.replace("tunombre@gmail.com", "")


# ------------------------------------------------------------------ seguridad
def test_security_explicita_manda_sobre_use_tls_y_puerto():
    assert seguridad_efectiva({"security": "ssl", "port": 2465, "use_tls": False}) == "ssl"
    assert seguridad_efectiva({"security": "starttls", "port": 465}) == "starttls"


@pytest.mark.parametrize(
    ("creds", "esperada"),
    [
        ({"port": 465, "use_tls": "false"}, "ssl"),
        ({"port": "465"}, "ssl"),
        ({"port": 587, "use_tls": True}, "starttls"),
        ({"port": 587, "use_tls": "true"}, "starttls"),
        ({"port": 25}, "starttls"),
        ({"port": 587, "use_tls": False}, "none"),
        ({"port": 2525, "use_tls": "false"}, "none"),
    ],
)
def test_conexion_vieja_deriva_la_seguridad_de_use_tls_y_puerto(creds, esperada):
    assert seguridad_efectiva(creds) == esperada


def test_aviso_solo_para_la_conexion_vieja_sin_cifrado():
    assert aviso_de_conexion({"port": 587, "use_tls": False})
    assert aviso_de_conexion({"port": 587, "use_tls": True}) is None
    assert aviso_de_conexion({"port": 587, "security": "starttls"}) is None


def test_alta_nueva_con_security_se_respeta_y_apaga_use_tls_ambiguo():
    out = resolver_seguridad_al_guardar({"port": 2465, "security": "ssl", "use_tls": False})
    assert out["security"] == "ssl"
    assert out["use_tls"] is True


def test_alta_nueva_sin_security_la_deriva_del_puerto():
    assert resolver_seguridad_al_guardar({"port": 465})["security"] == "ssl"
    assert resolver_seguridad_al_guardar({"port": 587, "use_tls": True})["security"] == "starttls"


def test_alta_nueva_sin_cifrado_se_rechaza_con_mensaje_claro():
    with pytest.raises(ValueError, match="cifrada"):
        resolver_seguridad_al_guardar({"port": 587, "use_tls": False})
    with pytest.raises(ValueError, match="SSL o STARTTLS"):
        resolver_seguridad_al_guardar({"port": 587, "security": "none"})


def test_editar_una_conexion_vieja_sin_cifrado_exige_elegir_la_seguridad():
    vieja = {"host": "h", "port": 587, "use_tls": False}
    with pytest.raises(ValueError):
        resolver_seguridad_al_guardar({"host": "h2"}, vieja)
    assert resolver_seguridad_al_guardar({"security": "starttls"}, vieja)["security"] == "starttls"


def test_editar_sin_enviar_security_conserva_la_guardada():
    previa = {"port": 587, "security": "ssl"}
    assert resolver_seguridad_al_guardar({"host": "nuevo.ejemplo.com"}, previa)["security"] == "ssl"


def test_esquema_de_email_smtp_pide_security_y_oculta_use_tls():
    schema = get_connection_type("email_smtp").credentials_schema
    assert schema["properties"]["security"]["enum"] == ["ssl", "starttls"]
    assert "security" in schema["required"]
    assert schema["properties"]["use_tls"]["oculto"] is True


def test_normalize_credentials_conserva_security_y_descarta_invalidas_extra():
    email = get_connection_type("email_smtp")
    out = normalize_credentials(
        email, {"host": "h.ejemplo.com", "port": "465", "security": "ssl", "x": "y"}
    )
    assert out["security"] == "ssl"
    assert "x" not in out


# ------------------------------------------------------------------ adaptador
class _Fake:
    llamadas: list[str]

    def __init__(self, *a, **k):
        self.llamadas = [type(self).__name__]
        type(self).ultimo = self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, context=None):
        self.llamadas.append("starttls")

    def login(self, u, p):
        self.llamadas.append("login")

    def send_message(self, msg):
        self.llamadas.append("send")

    def quit(self):
        return None


class _FakeSMTP(_Fake):
    pass


class _FakeSSL(_Fake):
    pass


def _enviar(monkeypatch, creds) -> list[str]:
    """Envía con `_send_sync` y devuelve las llamadas del cliente SMTP (el destino se da por validado)."""
    from core.gateway.smtp_seguro import DestinoValidado

    def abrir(destino, security, *, timeout):
        cliente = (_FakeSSL if security == "ssl" else _FakeSMTP)()
        if security == "starttls":
            cliente.starttls()
        return cliente

    monkeypatch.setattr(mod, "validar_destino", lambda h, p: DestinoValidado(host=h, ip="93.184.216.34", port=p))
    monkeypatch.setattr(mod, "abrir_cliente", abrir)
    base = {"host": "smtp.ejemplo.com", "username": "u", "password": "p", "from_address": "a@b.com"}
    mod._send_sync({**base, **creds}, "c@d.com", "Asunto", "Cuerpo")
    return (_FakeSSL if seguridad_efectiva(creds) == "ssl" else _FakeSMTP).ultimo.llamadas


def test_envio_ssl_explicito_fuera_del_465(monkeypatch):
    assert _enviar(monkeypatch, {"port": 587, "security": "ssl"}) == ["_FakeSSL", "login", "send"]


def test_envio_starttls_explicito_en_el_465_no_usa_ssl_implicito(monkeypatch):
    assert _enviar(monkeypatch, {"port": 465, "security": "starttls"}) == [
        "_FakeSMTP", "starttls", "login", "send",
    ]  # fmt: skip


def test_envio_conexion_vieja_465_usa_ssl(monkeypatch):
    assert _enviar(monkeypatch, {"port": 465, "use_tls": "false"})[0] == "_FakeSSL"


def test_envio_conexion_vieja_587_con_use_tls_usa_starttls(monkeypatch):
    assert "starttls" in _enviar(monkeypatch, {"port": 587, "use_tls": "true"})


def test_envio_conexion_vieja_sin_cifrado_sigue_enviando_sin_starttls(monkeypatch):
    llamadas = _enviar(monkeypatch, {"port": 587, "use_tls": "false"})
    assert "starttls" not in llamadas
    assert llamadas[-1] == "send"


# ------------------------------------------------------------------ API
BASE = "/api/v1/admin/connections/email-providers"


def _cliente(permisos: dict | None, rol: str = "owner") -> TestClient:
    async def principal():
        admin = Admin(username="x", email="x@x.test", password_hash="x", role=rol, active=True)
        admin.id = uuid.uuid4()
        yield deps.Principal(
            admin=admin, tenant_id=uuid.uuid4(), tenants=[], permissions=permisos or {}
        )

    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_error_handler)  # type: ignore[arg-type]
    app.include_router(router_mod.router, prefix="/api/v1")
    app.dependency_overrides[deps.get_principal] = principal
    return TestClient(app)


def test_endpoint_devuelve_el_catalogo_completo_sin_secretos():
    r = _cliente(None, rol="master").get(BASE)
    assert r.status_code == 200, r.text
    items = r.json()["providers"]
    assert [i["id"] for i in items] == IDS
    gmail = items[0]
    assert (gmail["host"], gmail["port"], gmail["security"]) == ("smtp.gmail.com", 465, "ssl")
    assert gmail["pasos"][0]["enlace"].startswith("https://")
    assert items[-1]["port"] is None
    assert not any(k in gmail for k in ("password", "credentials", "token"))


@pytest.mark.parametrize(("acceso", "esperado"), [("read", 200), ("write", 200), (None, 403)])
def test_endpoint_lo_lee_cualquier_gestor_con_permiso_de_conexiones(monkeypatch, acceso, esperado):
    async def _acceso(admin, section, tenant_id):
        assert section == "connections"
        return acceso

    monkeypatch.setattr(deps, "effective_access", _acceso)
    assert _cliente(None, rol="colaborador").get(BASE).status_code == esperado


def test_endpoint_exige_sesion():
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)  # type: ignore[arg-type]
    app.include_router(router_mod.router, prefix="/api/v1")
    assert TestClient(app).get(BASE).status_code in (401, 403)


# ------------------------------------------------------------------ POST /manual
MANUAL = "/api/v1/admin/connections/manual"
_VALORES = {
    "host": "smtp.ejemplo.com", "port": 587, "username": "u", "password": "p",
    "from_address": "negocio@ejemplo.com",
}  # fmt: skip


@pytest.fixture
def guardado(monkeypatch):
    capturado: dict = {}

    async def _save(label, values, connection_id=None, type_id=None):
        capturado.update(values)

    monkeypatch.setattr("core.gateway.connections.save_connection", _save)
    return capturado


def test_alta_nueva_sin_cifrado_se_rechaza(guardado):
    r = _cliente(None, rol="master").post(
        MANUAL, json={"type_id": "email_smtp", "values": {**_VALORES, "use_tls": False}}
    )
    assert r.status_code == 400
    assert "cifrada" in r.text
    assert guardado == {}


def test_alta_nueva_con_security_se_guarda_explicita(guardado):
    r = _cliente(None, rol="master").post(
        MANUAL, json={"type_id": "email_smtp", "values": {**_VALORES, "security": "starttls"}}
    )
    assert r.status_code == 204, r.text
    assert guardado["security"] == "starttls"
    assert guardado["use_tls"] is True


def test_alta_con_security_invalida_se_rechaza(guardado):
    r = _cliente(None, rol="master").post(
        MANUAL, json={"type_id": "email_smtp", "values": {**_VALORES, "security": "ninguna"}}
    )
    assert r.status_code == 400
    assert guardado == {}


def test_save_connection_in_aplica_la_misma_regla_que_la_api():
    # La regla vive en el guardado compartido: el panel SSR viejo no puede saltársela.
    import inspect

    from core.gateway import connections

    assert "resolver_seguridad_al_guardar" in inspect.getsource(connections.save_connection_in)
