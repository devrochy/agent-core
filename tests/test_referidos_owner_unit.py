"""Referidos del owner (HU-REF-10), sin base: el código, el enlace, la clave, el cursor y la forma pública.

El flujo real (RLS, idempotencia en Redis, paginación, autorización por rol) está en
`tests/integration/test_referidos_owner_api.py`.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from core.admin.permissions import OWNER_ONLY_SECTIONS
from core.api import deps
from core.api.errors import ApiError, api_error_handler, validation_error_handler
from core.api.routers import referidos as router_mod
from core.db.models import Admin, Referral
from core.referrals import mi_programa as svc

PROHIBIDOS = {
    "referido_tenant_id", "motivo_codigo", "motivo", "alta_referencia", "pago_id", "via", "codigo", "tenant_id",
    "config_version", "intentos_liberacion", "ultimo_motivo_espera", "regalo_referido_estado", "recompensa_referido",
}


def test_el_codigo_es_de_8_caracteres_sin_ambiguos_y_aleatorio():
    codigos = {svc.generar_codigo() for _ in range(500)}
    assert len(codigos) == 500
    for c in codigos:
        assert re.fullmatch(r"[ABCDEFGHJKMNPQRSTUVWXYZ2-9]{8}", c)
    assert not set("0O1IL") & set(svc.ALFABETO) and len(svc.ALFABETO) == 31


def test_el_alfabeto_es_el_del_check_de_la_migracion():
    from pathlib import Path

    migracion = (Path(__file__).resolve().parents[1] / "alembic/versions/0164_referrals.py").read_text()
    assert "[ABCDEFGHJKMNPQRSTUVWXYZ2-9]{8}" in migracion


def test_el_enlace_usa_la_landing_configurada(monkeypatch):
    from core.config import get_settings

    monkeypatch.setenv("LANDING_BASE_URL", "https://solvershub.site/")
    get_settings.cache_clear()
    try:
        assert svc.enlace("ABCD2345") == "https://solvershub.site/?ref=ABCD2345"
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("clave", [None, "", "   "])
def test_la_clave_es_obligatoria(clave):
    with pytest.raises(svc.ErrorReferidos) as e:
        svc.validar_clave(clave)
    assert (e.value.status, e.value.code) == (400, "idempotency_key_requerida")


@pytest.mark.parametrize("clave", ["corta", "con espacios aqui", "x" * 129, "ñandú-ñandú"])
def test_la_clave_invalida(clave):
    with pytest.raises(svc.ErrorReferidos) as e:
        svc.validar_clave(clave)
    assert e.value.code == "idempotency_key_invalida"


def test_la_clave_valida_se_devuelve_limpia():
    assert svc.validar_clave("  abc-12345:xyz  ") == "abc-12345:xyz"


def test_cursor_ida_y_vuelta_y_rechazo():
    fila = Referral(id=uuid.uuid4(), created_at=datetime(2026, 12, 1, 12, tzinfo=UTC))
    c = svc._parse_cursor(svc._cursor(fila))
    assert (c.ts, c.id) == (fila.created_at, fila.id)
    for malo in ("no-base64!", "YWJj", ""):
        with pytest.raises(svc.ErrorReferidos) as e:
            svc._parse_cursor(malo)
        assert e.value.code == "cursor_invalido"


def test_la_vista_publica_de_un_referido_no_lleva_campos_internos():
    ahora = datetime(2026, 12, 1, tzinfo=UTC)
    fila = Referral(
        id=uuid.uuid4(), tenant_id=uuid.uuid4(), referido_tenant_id=uuid.uuid4(), referido_nombre="Panadería Sol",
        alta_referencia="alta-secreta", via="asistente", codigo="ABCD2345", estado="en_espera",
        motivo_codigo="mismo_dueno", motivo_publico=None, pago_id=uuid.uuid4(), plan_id="premium",
        recompensa_referidor=7000, recompensa_referido=3000, espera_dias=15, config_version=3, calificado_en=ahora,
        libera_en=ahora, intentos_liberacion=2, ultimo_motivo_espera="tope", created_at=ahora,
    )
    item = svc._item(fila)
    assert not set(item) & PROHIBIDOS
    assert item["recompensa"] == 7000 and item["plan"] == "premium" and item["libera_en"] == ahora
    for valor in item.values():
        assert valor not in ("mismo_dueno", "alta-secreta", "ABCD2345")


def test_libera_en_solo_se_muestra_mientras_esta_en_espera():
    ahora = datetime(2026, 12, 1, tzinfo=UTC)
    fila = Referral(
        id=uuid.uuid4(), referido_nombre="x", estado="otorgado", plan_id="basic", libera_en=ahora, otorgado_en=ahora,
        created_at=ahora,
    )
    assert svc._item(fila)["libera_en"] is None


def test_los_modelos_de_respuesta_no_declaran_campos_internos():
    for modelo in (router_mod.ReferidosReferido, router_mod.ReferidosMiCodigo, router_mod.ReferidosPagina,
                   router_mod.ReferidosResumen, router_mod.ReferidosPrograma, router_mod.ReferidosRecompensa):
        assert not set(modelo.model_fields) & (PROHIBIDOS - {"codigo"}), modelo
    assert "codigo" in router_mod.ReferidosMiCodigo.model_fields  # el propio código del owner sí


def test_la_seccion_referidos_es_solo_del_owner():
    assert "referidos" in OWNER_ONLY_SECTIONS


# ------------------------------------------------------------------ router sin base
def _cliente(monkeypatch, *, acceso: str | None, tenant: bool = True, rol: str = "owner") -> tuple[TestClient, SimpleNamespace]:
    llamadas = SimpleNamespace(regenerar=[], codigo=0)

    async def principal():
        admin = Admin(username="x", email="o@x.test", password_hash="x", role="colaborador", active=True)
        admin.id = uuid.uuid4()
        tid = uuid.uuid4() if tenant else None
        yield deps.Principal(
            admin=admin, tenant_id=tid, tenants=[(tid, "n", rol)] if tid else [], permissions={}
        )

    async def efectivo(_admin, _section, _tenant):
        return acceso

    async def obtener(_tenant):
        llamadas.codigo += 1
        return "ABCD2345"

    async def regenerar(_tenant, clave):
        svc.validar_clave(clave)
        llamadas.regenerar.append(clave)
        return "WXYZ6789", False

    async def vigentes():
        return {"activo": False, "espera_dias": 15, "recompensas": []}

    async def auditar(*_a, **_k):
        return None

    monkeypatch.setattr(deps, "effective_access", efectivo)
    monkeypatch.setattr(svc, "obtener_o_crear_codigo", obtener)
    monkeypatch.setattr(svc, "regenerar_codigo", regenerar)
    monkeypatch.setattr(svc, "recompensas_vigentes", vigentes)
    monkeypatch.setattr(router_mod, "record_audit", auditar)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_error_handler)  # type: ignore[arg-type]
    app.include_router(router_mod.router, prefix="/api/v1")
    app.dependency_overrides[deps.get_principal] = principal
    return TestClient(app), llamadas


def test_sin_acceso_a_la_seccion_es_403_y_no_toca_nada(monkeypatch):
    c, llamadas = _cliente(monkeypatch, acceso=None)
    assert c.get("/api/v1/referidos/mi-codigo").status_code == 403
    assert c.get("/api/v1/referidos/mis-referidos").status_code == 403
    assert c.post("/api/v1/referidos/mi-codigo/regenerar", headers={"Idempotency-Key": "k" * 10}).status_code == 403
    assert llamadas.codigo == 0 and llamadas.regenerar == []


def test_regenerar_con_solo_lectura_es_403(monkeypatch):
    c, llamadas = _cliente(monkeypatch, acceso="read")
    assert c.get("/api/v1/referidos/mi-codigo").status_code == 200
    assert c.post("/api/v1/referidos/mi-codigo/regenerar", headers={"Idempotency-Key": "k" * 10}).status_code == 403
    assert llamadas.regenerar == []


def test_regenerar_sin_clave_es_400_con_codigo_propio(monkeypatch):
    c, _ = _cliente(monkeypatch, acceso="write")
    r = c.post("/api/v1/referidos/mi-codigo/regenerar")
    assert r.status_code == 400 and r.json()["error"]["code"] == "idempotency_key_requerida"
    ok = c.post("/api/v1/referidos/mi-codigo/regenerar", headers={"Idempotency-Key": "clave-12345"})
    assert ok.status_code == 200 and ok.json()["codigo"] == "WXYZ6789"


def test_sin_negocio_activo_es_404(monkeypatch):
    c, _ = _cliente(monkeypatch, acceso="write", tenant=False)
    assert c.get("/api/v1/referidos/mi-codigo").status_code == 404


def test_el_openapi_declara_la_cabecera_obligatoria(monkeypatch):
    c, _ = _cliente(monkeypatch, acceso="write")
    op = c.get("/openapi.json").json()["paths"]["/api/v1/referidos/mi-codigo/regenerar"]["post"]
    cab = [p for p in op["parameters"] if p["name"] == "Idempotency-Key"]
    assert len(cab) == 1 and cab[0]["required"] is True


def test_regenerar_es_solo_del_propietario_aunque_pase_la_seccion(monkeypatch):
    # El master (o el tester) pasa `require("referidos")`, pero no es propietario del negocio: 403 y no rota nada.
    c, llamadas = _cliente(monkeypatch, acceso="write", rol="colaborador")
    r = c.post("/api/v1/referidos/mi-codigo/regenerar", headers={"Idempotency-Key": "clave-12345"})
    assert r.status_code == 403 and llamadas.regenerar == []


@pytest.mark.asyncio
async def test_redis_caido_es_503_y_no_se_toca_la_base(monkeypatch):
    class Caido:
        async def get(self, *_a, **_k):
            raise ConnectionError("redis")

    sesiones = []

    class Sesion:
        async def __aenter__(self):
            sesiones.append(1)
            return self

        async def __aexit__(self, *_a):
            return False

        async def execute(self, *_a, **_k):
            return None

    monkeypatch.setattr(svc, "get_redis", lambda: Caido())
    monkeypatch.setattr(svc, "get_session", lambda: Sesion())
    with pytest.raises(svc.ErrorReferidos) as e:
        await svc.regenerar_codigo(uuid.uuid4(), "clave-12345")
    assert (e.value.status, e.value.code) == (503, "idempotencia_no_disponible")
