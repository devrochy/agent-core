"""Programa de referidos (HU-REF-04, ADR-0214 §7), sin base: validación, autorización y mapeo de errores.

El flujo real contra Postgres (versión, auditoría, `pg_get_constraintdef`) está en
`tests/integration/test_referidos_programa_db.py`.
"""

from __future__ import annotations

import copy
import uuid

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from core.admin.permissions import CORE_SECTIONS, OWNER_ONLY_SECTIONS, resolver_seccion
from core.api import deps
from core.api.errors import ApiError, api_error_handler, validation_error_handler
from core.api.routers import platform_referidos as router_mod
from core.db.models import Admin
from core.referrals import programa

BASE = "/api/v1/admin/platform/referidos/programa"
VENDEDOR = uuid.uuid4()


def _completa() -> dict:
    return copy.deepcopy(programa.DEFECTOS)


def _cliente(monkeypatch, rol: str) -> TestClient:
    monkeypatch.setenv("PROVISIONING_SELLER_TENANTS", str(VENDEDOR))
    from core.config import get_settings

    get_settings.cache_clear()

    async def principal():
        admin = Admin(username="x", email="x@x.test", password_hash="x", role=rol, active=True)
        admin.id = uuid.uuid4()
        yield deps.Principal(admin=admin, tenant_id=None, tenants=[], permissions={})

    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_error_handler)  # type: ignore[arg-type]
    app.include_router(router_mod.router, prefix="/api/v1")
    app.dependency_overrides[deps.get_principal] = principal
    return TestClient(app)


@pytest.fixture(autouse=True)
def _limpiar_settings():
    from core.config import get_settings

    yield
    get_settings.cache_clear()


# ------------------------------------------------------------------ validación
def test_los_defectos_de_d83_son_validos_y_el_programa_nace_apagado():
    assert programa.DEFECTOS["activo"] is False
    limpia = programa.validar(_completa())
    assert limpia["espera_dias"] == 15
    assert limpia["vigencia_atribucion_dias"] == 90
    assert limpia["vigencia_pago_dias"] == 180
    assert limpia["espera_sin_ciclo_max_dias"] == 90
    assert limpia["proveedores_que_califican"] == ["wompi", "asistente"]
    assert limpia["referidor_plan_minimo"] == "free"
    assert (limpia["tope_otorgados_mes_referidor"], limpia["tope_creditos_mes_referidor"]) == (5, 30_000)
    assert limpia["tope_creditos_mes_programa"] == 300_000
    assert limpia["recompensas"] == {
        "basic": {"referidor": 3_000, "referido": 1_500},
        "premium": {"referidor": 7_000, "referido": 3_000},
        "empresarial": {"referidor": 18_000, "referido": 6_000},
    }
    assert "free" not in limpia["recompensas"]


def test_techo_duro_de_entorno_por_defecto_50000():
    assert programa.techo_recompensa() == 50_000


def test_un_abono_sobre_el_techo_falla_con_el_codigo_del_techo():
    config = _completa()
    config["recompensas"]["empresarial"]["referidor"] = 60_000
    with pytest.raises(programa.ProgramaInvalido) as exc:
        programa.validar(config)
    assert exc.value.codigo == "recompensa_sobre_techo"
    assert "recompensas.empresarial.referidor" in exc.value.campos


def test_el_techo_sale_de_la_variable_de_entorno(monkeypatch):
    monkeypatch.setenv("REFERIDOS_MAX_RECOMPENSA", "10000")
    from core.config import get_settings

    get_settings.cache_clear()
    config = _completa()  # empresarial referidor = 18.000
    with pytest.raises(programa.ProgramaInvalido) as exc:
        programa.validar(config)
    assert exc.value.codigo == "recompensa_sobre_techo"


@pytest.mark.parametrize(
    "mutar",
    [
        lambda c: c.__setitem__("espera_dias", 0),
        lambda c: c.__setitem__("espera_dias", True),
        lambda c: c.__setitem__("espera_dias", "15"),
        lambda c: c.__setitem__("proveedores_que_califican", []),
        lambda c: c.__setitem__("proveedores_que_califican", ["paypal"]),
        lambda c: c.__setitem__("referidor_plan_minimo", "oro"),
        lambda c: c["recompensas"].__setitem__("free", {"referidor": 1, "referido": 1}),
        lambda c: c["recompensas"].pop("basic"),
        lambda c: c["recompensas"]["basic"].__setitem__("referido", 0),
        lambda c: c.__setitem__("tope_creditos_mes_programa", 18_000),  # empresarial: 18.000 + 6.000 = 24.000
        lambda c: c.__setitem__("tope_creditos_mes_referidor", 10_000),
    ],
)
def test_configuraciones_invalidas(mutar):
    config = _completa()
    mutar(config)
    with pytest.raises(programa.ProgramaInvalido) as exc:
        programa.validar(config)
    assert exc.value.codigo == "programa_invalido"
    assert exc.value.campos


def test_los_planes_con_recompensa_son_todos_menos_free():
    from core.billing.plans import FREE_PLAN_ID, PLANS_BY_ID

    assert set(programa.PLANES_CON_RECOMPENSA) == set(PLANS_BY_ID) - {FREE_PLAN_ID}


def test_fusionar_cambia_un_monto_sin_perder_el_resto():
    fusion = programa._fusionar(_completa(), {"recompensas": {"basic": {"referido": 2_000}}, "espera_dias": 20})
    assert fusion["recompensas"]["basic"] == {"referidor": 3_000, "referido": 2_000}
    assert fusion["recompensas"]["premium"]["referidor"] == 7_000
    assert fusion["espera_dias"] == 20


@pytest.mark.asyncio
async def test_actualizar_no_acepta_el_interruptor():
    with pytest.raises(programa.ProgramaInvalido):
        await programa.actualizar(VENDEDOR, {"activo": True}, por="admin:x")


# ------------------------------------------------------------------ RBAC
def test_referidos_es_seccion_solo_del_owner():
    assert "referidos" in CORE_SECTIONS
    assert "referidos" in OWNER_ONLY_SECTIONS
    assert resolver_seccion("referidos", "owner", uuid.uuid4(), {}) == "write"
    assert resolver_seccion("referidos", "colaborador", uuid.uuid4(), {}) is None
    # Ni un permiso explícito se lo da a un colaborador.
    assert resolver_seccion("referidos", "colaborador", uuid.uuid4(), {"referidos": ["write"]}) is None


# ------------------------------------------------------------------ autorización
CUERPOS = {
    "get": None,
    "put": {"espera_dias": 20},
    "post": {"motivo": "prueba"},
}


@pytest.mark.parametrize("rol", ["owner", "colaborador", "tester"])
@pytest.mark.parametrize(
    ("metodo", "ruta"),
    [("get", ""), ("put", ""), ("post", "/encender"), ("post", "/apagar")],
)
def test_un_no_master_recibe_403(monkeypatch, rol, metodo, ruta):
    monkeypatch.setenv("QA_TESTERS_ENABLED", "true")
    from core.config import get_settings

    get_settings.cache_clear()
    r = _cliente(monkeypatch, rol).request(metodo, BASE + ruta, json=CUERPOS[metodo])
    assert r.status_code == 403, f"{rol} {metodo} {ruta}: {r.text}"
    assert r.json()["error"]["code"] == "forbidden"


# ------------------------------------------------------------------ rutas del master
def _vigente(**cambios) -> dict:
    config = _completa()
    config.update(version=1, actualizado_por="admin:x@x.test", actualizado_en="2026-11-28T00:00:00+00:00", motivo=None)
    config.update(cambios)
    return config


def test_get_devuelve_el_programa_apagado_con_el_techo(monkeypatch):
    async def leer(vendedor):
        assert vendedor == VENDEDOR
        return _vigente(version=0, actualizado_por=None, actualizado_en=None)

    monkeypatch.setattr(programa, "leer", leer)
    r = _cliente(monkeypatch, "master").get(BASE)
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert cuerpo["activo"] is False
    assert cuerpo["version"] == 0
    assert cuerpo["espera_dias"] == 15
    assert cuerpo["techo_recompensa"] == 50_000
    assert cuerpo["vendedor_id"] == str(VENDEDOR)
    assert cuerpo["recompensas"]["empresarial"] == {"referidor": 18_000, "referido": 6_000}


def test_sin_vendedores_configurados_es_404(monkeypatch):
    cliente = _cliente(monkeypatch, "master")
    monkeypatch.setenv("PROVISIONING_SELLER_TENANTS", "")
    from core.config import get_settings

    get_settings.cache_clear()
    assert cliente.get(BASE).status_code == 404


def test_put_pasa_solo_lo_que_viene_y_responde_la_version(monkeypatch):
    visto = {}

    async def actualizar(vendedor, cambios, *, por, motivo=None):
        visto.update(vendedor=vendedor, cambios=cambios, por=por, motivo=motivo)
        return _vigente(version=2, espera_dias=20)

    monkeypatch.setattr(programa, "actualizar", actualizar)
    r = _cliente(monkeypatch, "master").put(
        BASE, json={"espera_dias": 20, "recompensas": {"basic": {"referido": 2_000}}, "motivo": "ajuste"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 2
    assert visto["cambios"] == {"espera_dias": 20, "recompensas": {"basic": {"referido": 2_000}}}
    assert visto["motivo"] == "ajuste"
    assert visto["por"] == "admin:x@x.test"


def test_put_sobre_el_techo_es_400_con_el_codigo_del_techo(monkeypatch):
    async def actualizar(*_a, **_k):
        raise programa.ProgramaInvalido(
            "Un abono supera el techo", {"recompensas.empresarial.referidor": "x"}, "recompensa_sobre_techo"
        )

    monkeypatch.setattr(programa, "actualizar", actualizar)
    r = _cliente(monkeypatch, "master").put(BASE, json={"recompensas": {"empresarial": {"referidor": 60_000}}})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "recompensa_sobre_techo"
    assert "recompensas.empresarial.referidor" in r.json()["error"]["fields"]


def test_put_vacio_o_con_campo_desconocido_es_error(monkeypatch):
    cliente = _cliente(monkeypatch, "master")
    assert cliente.put(BASE, json={}).status_code == 400
    assert cliente.put(BASE, json={"activo": True}).status_code == 422
    assert cliente.put(BASE, json={"recompensas": {"free": {}}}).status_code == 400


def test_encender_exige_motivo(monkeypatch):
    cliente = _cliente(monkeypatch, "master")
    assert cliente.post(BASE + "/encender", json={}).status_code == 422
    assert cliente.post(BASE + "/encender", json={"motivo": "   "}).status_code == 400


def test_encender_y_apagar_pasan_el_motivo(monkeypatch):
    vistos = []

    async def fijar(vendedor, *, encender, motivo, por):
        vistos.append((encender, motivo, por))
        return _vigente(activo=encender, version=3)

    monkeypatch.setattr(programa, "fijar_activo", fijar)
    cliente = _cliente(monkeypatch, "master")
    on = cliente.post(BASE + "/encender", json={"motivo": "HU-REF-08 en test"})
    off = cliente.post(BASE + "/apagar", json={"motivo": "abuso detectado"})
    assert on.status_code == off.status_code == 200
    assert on.json()["activo"] is True
    assert off.json()["activo"] is False
    assert vistos == [(True, "HU-REF-08 en test", "admin:x@x.test"), (False, "abuso detectado", "admin:x@x.test")]


def test_encender_sin_bonificacion_en_credit_grants_es_409(monkeypatch):
    async def sin_bonificacion():
        return False

    async def guardar_no_debe_correr(*_a, **_k):
        raise AssertionError("no debe guardar")

    monkeypatch.setattr(programa, "admite_bonificacion", sin_bonificacion)
    monkeypatch.setattr(programa, "_guardar", guardar_no_debe_correr)
    r = _cliente(monkeypatch, "master").post(BASE + "/encender", json={"motivo": "x"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "no_se_puede_encender"


def test_apagar_no_consulta_el_constraint(monkeypatch):
    async def explota():
        raise AssertionError("apagar no necesita el constraint")

    async def guardar(vendedor, cambio, **_k):
        return _vigente(activo=cambio["activo"])

    monkeypatch.setattr(programa, "admite_bonificacion", explota)
    monkeypatch.setattr(programa, "_guardar", guardar)
    assert _cliente(monkeypatch, "master").post(BASE + "/apagar", json={"motivo": "x"}).status_code == 200


def test_encender_con_lo_guardado_invalido_es_400_no_500(monkeypatch):
    async def admite():
        return True

    async def guardar(*_a, **_k):
        raise programa.ProgramaInvalido("no válida", {"espera_dias": "x"})

    monkeypatch.setattr(programa, "admite_bonificacion", admite)
    monkeypatch.setattr(programa, "_guardar", guardar)
    r = _cliente(monkeypatch, "master").post(BASE + "/encender", json={"motivo": "x"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "programa_invalido"
