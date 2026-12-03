"""HU-REF-10 · endpoints del owner de referidos contra el stack real (SPEC-55, ADR-0214 §4, §5 y §9).

- autorización: solo el owner del negocio activo; el colaborador y quien no es del negocio reciben 403;
- aislamiento: cada owner ve solo su código y sus referidos, aunque pida el negocio de otro;
- `mi-codigo`: crea el código (8 caracteres sin `0 O 1 I L`), es estable y no depende del slug;
- `regenerar`: exige `Idempotency-Key`, rota una vez por clave, retira el anterior y deja vigentes las atribuciones;
- `mis-referidos`: paginación por `(created_at, id)`, filtro por estado, resumen y NINGÚN campo interno.

Sin LLM ni red; Redis real (la idempotencia de regenerar vive ahí).
"""

from __future__ import annotations

import os
import re
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from _api_helpers import api_headers
from sqlalchemy import text

pytestmark = [
    pytest.mark.aislamiento,  # subconjunto de las PRs a develop (ADR-0120)
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

PASSWORD = "clave-segura-123"
BASE = "/api/v1/referidos"
CODIGO = re.compile(r"^[ABCDEFGHJKMNPQRSTUVWXYZ2-9]{8}$")
AHORA = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
PROHIBIDOS = {
    "referido_tenant_id", "motivo_codigo", "motivo", "alta_referencia", "pago_id", "via", "codigo", "tenant_id",
    "config_version", "intentos_liberacion", "ultimo_motivo_espera", "regalo_referido_estado", "recompensa_referido",
    "email", "telefono", "phone",
}


def _email(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}@example.test"


async def _crear_admin(email: str, tenant_id: uuid.UUID | None, rol: str | None) -> uuid.UUID:
    from core.admin.auth import hash_password
    from core.db.models import Admin, TenantUser
    from core.db.session import get_session

    async with get_session() as session:
        admin = Admin(email=email, password_hash=hash_password(PASSWORD), role="colaborador")
        session.add(admin)
        await session.flush()
        if tenant_id is not None and rol is not None:
            session.add(TenantUser(tenant_id=tenant_id, admin_id=admin.id, role=rol))
        return admin.id


async def _negocio_nuevo() -> uuid.UUID:
    from core.db.models import Tenant
    from core.db.session import get_session

    tid = uuid.uuid4()
    async with get_session() as session:
        session.add(Tenant(id=tid, name=f"Ref {tid.hex[:6]}", slug=f"ref-{tid.hex[:10]}", status="active"))
    return tid


async def _owner(tenant_id: uuid.UUID, app_client) -> dict[str, str]:
    email = _email("owner")
    await _crear_admin(email, tenant_id, "owner")
    return await api_headers(app_client, tenant_id, email=email, password=PASSWORD)


async def _sql(sql: str, **params):
    from sqlalchemy.ext.asyncio import create_async_engine

    from core.config import get_settings

    settings = get_settings()
    engine = create_async_engine(settings.migrations_database_url or settings.database_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("SET LOCAL session_replication_role = replica"))
            res = await conn.execute(text(sql), params)
            return res.mappings().all() if res.returns_rows else []
    finally:
        await engine.dispose()


async def _referido(referidor: uuid.UUID, estado: str = "atribuido", *, creado: datetime = AHORA, **extra) -> uuid.UUID:
    rid = uuid.uuid4()
    v = {
        "id": rid, "tenant_id": referidor, "referido_tenant_id": uuid.uuid4(), "referido_nombre": f"Negocio {rid.hex[:4]}",
        "alta_referencia": f"alta-{rid}", "via": "asistente", "codigo": "ABCDEFGH", "estado": estado,
        "created_at": creado, "updated_at": creado,
    }
    if estado in ("en_espera", "otorgado"):
        v.update(
            pago_id=uuid.uuid4(), plan_id="premium", recompensa_referidor=7000, recompensa_referido=3000,
            espera_dias=15, config_version=1, calificado_en=creado, libera_en=creado + timedelta(days=15),
        )
    if estado == "otorgado":
        v.update(otorgado_en=creado + timedelta(days=15), regalo_referido_estado="pendiente")
    if estado == "anulado":
        v.update(motivo_codigo="pago_revertido_interno", motivo_publico="No cumplió las condiciones.", anulado_en=creado)
    if estado == "rechazado":
        v.update(motivo_codigo="mismo_dueno_interno", motivo_publico="No cumplió las condiciones.")
    v.update(extra)
    await _sql(f"INSERT INTO referrals ({', '.join(v)}) VALUES ({', '.join(':' + k for k in v)})", **v)
    return rid


def _idem() -> dict[str, str]:
    return {"Idempotency-Key": f"test-{uuid.uuid4().hex}"}


# ------------------------------------------------------------------ autorización
async def test_colaborador_y_ajeno_reciben_403(app_client) -> None:
    t = await _negocio_nuevo()
    colab = _email("colab")
    await _crear_admin(colab, t, "colaborador")
    ajeno = _email("ajeno")
    await _crear_admin(ajeno, None, None)
    h_colab = await api_headers(app_client, t, email=colab, password=PASSWORD)
    h_ajeno = await api_headers(app_client, t, email=ajeno, password=PASSWORD)
    assert (await app_client.get(f"{BASE}/mi-codigo", headers=h_ajeno)).status_code == 403
    for h in (h_colab,):
        assert (await app_client.get(f"{BASE}/mi-codigo", headers=h)).status_code == 403
        assert (await app_client.get(f"{BASE}/mis-referidos", headers=h)).status_code == 403
        assert (await app_client.post(f"{BASE}/mi-codigo/regenerar", headers={**h, **_idem()})).status_code == 403
    # Un owner de OTRO negocio que pide el negocio `t` por cabecera: no pertenece, 403 (no se filtra nada).
    otro = await _negocio_nuevo()
    h_otro = await _owner(otro, app_client)
    r = await app_client.get(f"{BASE}/mi-codigo", headers={**h_otro, "X-Tenant-Id": str(t)})
    assert r.status_code == 403
    # Sin sesión.
    assert (await app_client.get(f"{BASE}/mi-codigo")).status_code == 401
    # Nada se creó para el negocio del colaborador.
    assert await _sql("SELECT 1 FROM referral_codes WHERE tenant_id = :t", t=t) == []


# ------------------------------------------------------------------ mi código
async def test_mi_codigo_lo_crea_y_es_estable(app_client) -> None:
    t = await _negocio_nuevo()
    h = await _owner(t, app_client)
    r1 = await app_client.get(f"{BASE}/mi-codigo", headers=h)
    assert r1.status_code == 200, r1.text
    cuerpo = r1.json()
    assert CODIGO.match(cuerpo["codigo"])
    assert cuerpo["enlace"].endswith(f"/?ref={cuerpo['codigo']}")
    assert cuerpo["programa"]["activo"] is False  # el programa se despliega apagado y el código existe igual
    slug = (await _sql("SELECT slug FROM tenants WHERE id = :t", t=t))[0]["slug"]
    assert cuerpo["codigo"].lower() not in slug
    r2 = await app_client.get(f"{BASE}/mi-codigo", headers=h)
    assert r2.json()["codigo"] == cuerpo["codigo"]
    assert len(await _sql("SELECT 1 FROM referral_codes WHERE tenant_id = :t", t=t)) == 1


async def test_peticiones_simultaneas_terminan_con_un_solo_codigo(app_client) -> None:
    import asyncio

    t = await _negocio_nuevo()
    h = await _owner(t, app_client)
    rs = await asyncio.gather(*[app_client.get(f"{BASE}/mi-codigo", headers=h) for _ in range(6)])
    assert {r.status_code for r in rs} == {200}
    assert len({r.json()["codigo"] for r in rs}) == 1
    assert len(await _sql("SELECT 1 FROM referral_codes WHERE tenant_id = :t AND estado = 'activo'", t=t)) == 1


async def test_cada_owner_tiene_su_codigo(app_client) -> None:
    a, b = await _negocio_nuevo(), await _negocio_nuevo()
    ha, hb = await _owner(a, app_client), await _owner(b, app_client)
    ca = (await app_client.get(f"{BASE}/mi-codigo", headers=ha)).json()["codigo"]
    cb = (await app_client.get(f"{BASE}/mi-codigo", headers=hb)).json()["codigo"]
    assert ca != cb
    codigos = {r["tenant_id"]: r["codigo"] for r in await _sql(
        "SELECT tenant_id, codigo FROM referral_codes WHERE tenant_id IN (:a, :b)", a=a, b=b)}
    assert codigos == {a: ca, b: cb}


# ------------------------------------------------------------------ regenerar
async def test_regenerar_exige_la_clave(app_client) -> None:
    t = await _negocio_nuevo()
    h = await _owner(t, app_client)
    r = await app_client.post(f"{BASE}/mi-codigo/regenerar", headers=h)
    assert r.status_code == 400 and r.json()["error"]["code"] == "idempotency_key_requerida"
    r = await app_client.post(f"{BASE}/mi-codigo/regenerar", headers={**h, "Idempotency-Key": "corta"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "idempotency_key_invalida"
    assert await _sql("SELECT 1 FROM referral_codes WHERE tenant_id = :t", t=t) == []


async def test_regenerar_es_idempotente_por_clave(app_client) -> None:
    t = await _negocio_nuevo()
    h = await _owner(t, app_client)
    original = (await app_client.get(f"{BASE}/mi-codigo", headers=h)).json()["codigo"]
    clave = _idem()
    r1 = await app_client.post(f"{BASE}/mi-codigo/regenerar", headers={**h, **clave})
    r2 = await app_client.post(f"{BASE}/mi-codigo/regenerar", headers={**h, **clave})
    assert r1.status_code == r2.status_code == 200, (r1.text, r2.text)
    nuevo = r1.json()["codigo"]
    assert r2.json()["codigo"] == nuevo != original
    assert (await app_client.get(f"{BASE}/mi-codigo", headers=h)).json()["codigo"] == nuevo
    filas = await _sql("SELECT codigo, estado FROM referral_codes WHERE tenant_id = :t", t=t)
    assert {(f["codigo"], f["estado"]) for f in filas} == {(original, "retirado"), (nuevo, "activo")}
    # Otra clave rota otra vez.
    r3 = await app_client.post(f"{BASE}/mi-codigo/regenerar", headers={**h, **_idem()})
    assert r3.json()["codigo"] not in {original, nuevo}
    assert len(await _sql("SELECT 1 FROM referral_codes WHERE tenant_id = :t AND estado = 'activo'", t=t)) == 1


async def test_una_clave_vieja_reintentada_devuelve_el_codigo_vigente_sin_rotar(app_client) -> None:
    t = await _negocio_nuevo()
    h = await _owner(t, app_client)
    k1, k2 = _idem(), _idem()
    c1 = (await app_client.post(f"{BASE}/mi-codigo/regenerar", headers={**h, **k1})).json()["codigo"]
    c2 = (await app_client.post(f"{BASE}/mi-codigo/regenerar", headers={**h, **k2})).json()["codigo"]
    assert c1 != c2
    r = await app_client.post(f"{BASE}/mi-codigo/regenerar", headers={**h, **k1})
    assert r.status_code == 200 and r.json()["codigo"] == c2  # el vigente, no el retirado
    assert len(await _sql("SELECT 1 FROM referral_codes WHERE tenant_id = :t", t=t)) == 2


async def test_regenerar_simultaneo_con_la_misma_clave_rota_una_sola_vez(app_client) -> None:
    import asyncio

    t = await _negocio_nuevo()
    h = await _owner(t, app_client)
    clave = _idem()
    rs = await asyncio.gather(*[app_client.post(f"{BASE}/mi-codigo/regenerar", headers={**h, **clave}) for _ in range(5)])
    assert {r.status_code for r in rs} == {200}
    assert len({r.json()["codigo"] for r in rs}) == 1
    assert len(await _sql("SELECT 1 FROM referral_codes WHERE tenant_id = :t", t=t)) == 1  # sin código previo: solo el nuevo


async def test_regenerar_no_toca_las_atribuciones_vigentes(app_client) -> None:
    t = await _negocio_nuevo()
    vendedor = await _negocio_nuevo()
    h = await _owner(t, app_client)
    viejo = (await app_client.get(f"{BASE}/mi-codigo", headers=h)).json()["codigo"]
    await _sql(
        "INSERT INTO referral_attributions (tenant_id, customer_id, conversation_id, codigo, referidor_tenant_id, vence_en) "
        "VALUES (:v, :cu, :co, :c, :r, :ve)",
        v=vendedor, cu=uuid.uuid4(), co=uuid.uuid4(), c=viejo, r=t, ve=AHORA + timedelta(days=90),
    )
    await app_client.post(f"{BASE}/mi-codigo/regenerar", headers={**h, **_idem()})
    fila = (await _sql("SELECT estado, referidor_tenant_id FROM referral_attributions WHERE tenant_id = :v", v=vendedor))[0]
    assert fila["estado"] == "vigente" and fila["referidor_tenant_id"] == t


async def test_la_misma_clave_en_dos_negocios_rota_cada_uno(app_client) -> None:
    a, b = await _negocio_nuevo(), await _negocio_nuevo()
    ha, hb = await _owner(a, app_client), await _owner(b, app_client)
    clave = _idem()
    ca = (await app_client.post(f"{BASE}/mi-codigo/regenerar", headers={**ha, **clave})).json()["codigo"]
    cb = (await app_client.post(f"{BASE}/mi-codigo/regenerar", headers={**hb, **clave})).json()["codigo"]
    assert ca != cb
    assert (await app_client.post(f"{BASE}/mi-codigo/regenerar", headers={**hb, **clave})).json()["codigo"] == cb


async def test_regenerar_audita_solo_la_primera_vez(app_client) -> None:
    t = await _negocio_nuevo()
    h = await _owner(t, app_client)
    clave = _idem()
    await app_client.post(f"{BASE}/mi-codigo/regenerar", headers={**h, **clave})
    await app_client.post(f"{BASE}/mi-codigo/regenerar", headers={**h, **clave})
    filas = await _sql("SELECT 1 FROM audit_log WHERE tenant_id = :t AND action = 'referidos.codigo_regenerado'", t=t)
    assert len(filas) == 1


# ------------------------------------------------------------------ mis referidos
async def test_mis_referidos_sin_filas_devuelve_resumen_en_cero(app_client) -> None:
    t = await _negocio_nuevo()
    h = await _owner(t, app_client)
    r = await app_client.get(f"{BASE}/mis-referidos", headers=h)
    assert r.status_code == 200
    assert r.json() == {
        "items": [], "next_cursor": None,
        "resumen": {
            "creditos_ganados": 0, "creditos_en_espera": 0, "referidos_activos": 0, "referidos_total": 0,
            "por_estado": {"atribuido": 0, "en_espera": 0, "otorgado": 0, "anulado": 0, "rechazado": 0},
        },
    }


async def test_mis_referidos_no_filtra_campos_internos_ni_otros_negocios(app_client) -> None:
    t, otro = await _negocio_nuevo(), await _negocio_nuevo()
    h = await _owner(t, app_client)
    espera = await _referido(t, "en_espera")
    rechazado = await _referido(t, "rechazado", creado=AHORA - timedelta(days=1))
    await _referido(otro, "otorgado")  # de otro negocio: nunca aparece
    cuerpo = (await app_client.get(f"{BASE}/mis-referidos", headers=h)).json()
    ids = {i["id"] for i in cuerpo["items"]}
    assert ids == {str(espera), str(rechazado)}
    for item in cuerpo["items"]:
        assert not (set(item) & PROHIBIDOS), set(item) & PROHIBIDOS
    texto = str(cuerpo)
    assert "mismo_dueno_interno" not in texto and "pago_revertido_interno" not in texto
    en_espera = next(i for i in cuerpo["items"] if i["id"] == str(espera))
    assert en_espera["estado"] == "en_espera" and en_espera["plan"] == "premium" and en_espera["plan_nombre"]
    assert en_espera["recompensa"] == 7000 and en_espera["libera_en"] is not None
    rech = next(i for i in cuerpo["items"] if i["id"] == str(rechazado))
    assert rech["motivo_publico"] == "No cumplió las condiciones." and rech["libera_en"] is None and rech["recompensa"] is None
    assert cuerpo["resumen"] == {
        "creditos_ganados": 0, "creditos_en_espera": 7000, "referidos_activos": 1, "referidos_total": 2,
        "por_estado": {"atribuido": 0, "en_espera": 1, "otorgado": 0, "anulado": 0, "rechazado": 1},
    }


async def test_resumen_suma_otorgados_y_en_espera(app_client) -> None:
    t = await _negocio_nuevo()
    h = await _owner(t, app_client)
    await _referido(t, "otorgado")
    await _referido(t, "otorgado", creado=AHORA - timedelta(days=2))
    await _referido(t, "en_espera", creado=AHORA - timedelta(days=3))
    await _referido(t, "atribuido", creado=AHORA - timedelta(days=4))
    await _referido(t, "anulado", creado=AHORA - timedelta(days=5))
    r = (await app_client.get(f"{BASE}/mis-referidos", params={"estado": "anulado"}, headers=h)).json()
    assert len(r["items"]) == 1 and r["items"][0]["estado"] == "anulado"
    # El resumen es del negocio completo: no cambia con el filtro.
    assert r["resumen"] == {
        "creditos_ganados": 14000, "creditos_en_espera": 7000, "referidos_activos": 4, "referidos_total": 5,
        "por_estado": {"atribuido": 1, "en_espera": 1, "otorgado": 2, "anulado": 1, "rechazado": 0},
    }


async def test_paginacion_por_fecha_e_id_sin_repetir_ni_perder(app_client) -> None:
    t = await _negocio_nuevo()
    h = await _owner(t, app_client)
    # Seis con la misma fecha (desempata el id) y cuatro más viejos.
    esperados = [await _referido(t, "atribuido", creado=AHORA) for _ in range(6)]
    esperados += [await _referido(t, "atribuido", creado=AHORA - timedelta(hours=i)) for i in range(1, 5)]
    vistos: list[str] = []
    cursor = None
    for _ in range(10):
        params = {"limit": 3, **({"cursor": cursor} if cursor else {})}
        pagina = (await app_client.get(f"{BASE}/mis-referidos", params=params, headers=h)).json()
        vistos += [i["id"] for i in pagina["items"]]
        cursor = pagina["next_cursor"]
        if not cursor:
            break
    assert len(vistos) == len(set(vistos)) == 10
    assert set(vistos) == {str(e) for e in esperados}
    ordenados = await _sql("SELECT id::text AS id FROM referrals WHERE tenant_id = :t ORDER BY created_at DESC, id DESC", t=t)
    assert vistos == [o["id"] for o in ordenados]


async def test_parametros_invalidos(app_client) -> None:
    t = await _negocio_nuevo()
    h = await _owner(t, app_client)
    assert (await app_client.get(f"{BASE}/mis-referidos", params={"cursor": "no-es-un-cursor"}, headers=h)).status_code == 400
    assert (await app_client.get(f"{BASE}/mis-referidos", params={"estado": "inventado"}, headers=h)).status_code == 422
    assert (await app_client.get(f"{BASE}/mis-referidos", params={"limit": 0}, headers=h)).status_code == 422
    assert (await app_client.get(f"{BASE}/mis-referidos", params={"limit": 101}, headers=h)).status_code == 422
