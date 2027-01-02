"""HU-AYU-03 · contenido de la ayuda y aislamiento de las preguntas contra el stack real (ADR-0240 §2 y §10)."""

from __future__ import annotations

import os
import uuid

import pytest
from _api_helpers import api_headers
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

BASE = "/api/v1/platform/ayuda/contenido"


@pytest.fixture(autouse=True)
def _sin_memoria(monkeypatch):
    from core.ayuda import contenido

    monkeypatch.setattr(contenido, "_vigente", None)
    monkeypatch.setattr(contenido, "_comprobar_en", 0.0)


@pytest.fixture
async def negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = f"ay-{uuid.uuid4().hex[:8]}"
    return (await onboard_tenant(name=f"Ayuda {slug}", slug=slug, sembrar_ejemplos=False, plan="free"))[0]


def _paquete(palabra: str, acceso: str = "usuario") -> dict:
    return {
        "formato": 1,
        "sinonimos": [],
        "secciones": [
            {"id": "guia/uno#paso", "slug": "guia/uno", "ancla": "paso", "pagina": "Guía", "titulo": "Paso",
             "acceso": acceso, "texto": f"Pulsa {palabra} para seguir."}
        ],
    }


async def _encuentra(palabra: str) -> bool:
    from core.ayuda import contenido

    actual = await contenido.vigente()
    return actual is not None and bool(actual.indice.buscar(palabra, "usuario"))


async def test_publicar_volver_atras_y_repetir(app_client, negocio):
    h = await api_headers(app_client, negocio)
    una, otra = (f"zq{uuid.uuid4().hex[:8]}" for _ in range(2))

    r1 = await app_client.post(BASE, json=_paquete(una), headers=h)
    assert r1.status_code == 201, r1.text
    assert r1.json()["vigente"] is True
    assert await _encuentra(una)

    r2 = await app_client.post(BASE, json=_paquete(otra), headers=h)
    assert r2.status_code == 201
    assert await _encuentra(otra) and not await _encuentra(una)

    vuelta = await app_client.post(f"{BASE}/{r1.json()['version']}/activar", headers=h)
    assert vuelta.status_code == 200
    assert await _encuentra(una) and not await _encuentra(otra)

    repetida = await app_client.post(BASE, json=_paquete(otra), headers=h)
    assert (repetida.status_code, repetida.json()["version"]) == (200, r2.json()["version"])
    assert await _encuentra(otra)

    lista = (await app_client.get(BASE, headers=h)).json()
    assert [v["version"] for v in lista if v["vigente"]] == [r2.json()["version"]]
    assert (await app_client.post(f"{BASE}/2000000000/activar", headers=h)).status_code == 404


async def test_paquete_tecnico_se_rechaza_y_sigue_el_anterior(app_client, negocio):
    h = await api_headers(app_client, negocio)
    palabra = f"zq{uuid.uuid4().hex[:8]}"
    await app_client.post(BASE, json=_paquete(palabra), headers=h)
    r = await app_client.post(BASE, json=_paquete("secreto", acceso="tecnico"), headers=h)
    assert r.status_code == 422
    assert await _encuentra(palabra)


@pytest.mark.parametrize("rol", ["agent", "tester"])
async def test_solo_el_master_publica(app_client, negocio, monkeypatch, rol):
    from core.api.deps import get_principal
    from core.main import app

    class _Admin:
        id = uuid.uuid4()
        role = rol

    class _Principal:
        admin = _Admin()

    monkeypatch.setitem(app.dependency_overrides, get_principal, lambda: _Principal())
    respuestas = [
        await app_client.post(BASE, json=_paquete("x")),
        await app_client.get(BASE),
        await app_client.post(f"{BASE}/1/activar"),
        await app_client.get("/api/v1/platform/ayuda/consultas"),
        await app_client.get("/api/v1/platform/ayuda/resumen"),
    ]
    assert [r.status_code for r in respuestas] == [403] * 5


async def test_con_la_base_caida_sigue_el_contenido_cargado(app_client, negocio, monkeypatch):
    from core.ayuda import contenido

    h = await api_headers(app_client, negocio)
    palabra = f"zq{uuid.uuid4().hex[:8]}"
    await app_client.post(BASE, json=_paquete(palabra), headers=h)
    assert await _encuentra(palabra)

    async def _falla(_actual):
        raise OSError("base caída")

    monkeypatch.setattr(contenido, "_cargar", _falla)
    contenido.olvidar()
    assert await _encuentra(palabra)
    monkeypatch.setattr(contenido, "_vigente", None)
    contenido.olvidar()
    with pytest.raises(OSError):
        await contenido.vigente()


async def test_una_version_publicada_no_se_reescribe_ni_se_borra():
    from core.db.session import get_session

    for orden in ("UPDATE ayuda_contenido SET paquete = '{}'", "DELETE FROM ayuda_contenido"):
        with pytest.raises(DBAPIError, match="permission denied"):
            async with get_session() as s:
                await s.execute(text(orden))


# ------------------------------------------------------------------------------- ayuda_consultas
async def _preguntar(tid: uuid.UUID, **valores) -> uuid.UUID:
    from core.db.models import AyudaConsulta
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    datos = {"admin_id": uuid.uuid4(), "conversacion_id": uuid.uuid4(), "idempotency_key": uuid.uuid4().hex,
             "pregunta": "¿cómo creo una cita?", "nivel": "usuario", "superficie": "panel", **valores}
    async with tenant_scope(tid), get_session() as s:
        fila = AyudaConsulta(tenant_id=tid, **datos)
        s.add(fila)
        await s.flush()
        return fila.id


async def test_un_negocio_no_ve_ni_toca_las_preguntas_de_otro(negocio):
    from _habilidades import onboard_tenant

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    slug = f"ay-{uuid.uuid4().hex[:8]}"
    ajeno, _ = await onboard_tenant(name=f"Ayuda {slug}", slug=slug, sembrar_ejemplos=False, plan="free")
    mia = await _preguntar(negocio)
    async with tenant_scope(ajeno), get_session() as s:
        assert await s.scalar(text("SELECT count(*) FROM ayuda_consultas WHERE id = :i"), {"i": mia}) == 0
        cambio = await s.execute(text("UPDATE ayuda_consultas SET util = true WHERE id = :i"), {"i": mia})
        assert cambio.rowcount == 0
    async with tenant_scope(negocio), get_session() as s:
        assert await s.scalar(text("SELECT count(*) FROM ayuda_consultas WHERE id = :i"), {"i": mia}) == 1
    with pytest.raises(DBAPIError, match="row-level security"):
        async with tenant_scope(ajeno), get_session() as s:
            await s.execute(
                text(
                    "INSERT INTO ayuda_consultas (tenant_id, admin_id, conversacion_id, idempotency_key, nivel, superficie)"
                    " VALUES (:t, :a, :a, 'clave-ajena', 'usuario', 'panel')"
                ),
                {"t": negocio, "a": uuid.uuid4()},
            )


async def test_no_se_borra_ni_cambia_de_autor(negocio):
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    await _preguntar(negocio)
    for orden in ("DELETE FROM ayuda_consultas", "UPDATE ayuda_consultas SET admin_id = gen_random_uuid()"):
        with pytest.raises(DBAPIError, match="permission denied"):
            async with tenant_scope(negocio), get_session() as s:
                await s.execute(text(orden))


async def test_la_misma_clave_se_reserva_una_vez_por_persona(negocio):
    persona = uuid.uuid4()
    await _preguntar(negocio, admin_id=persona, idempotency_key="clave-repetida")
    await _preguntar(negocio, idempotency_key="clave-repetida")  # otra persona: no choca
    with pytest.raises(DBAPIError, match="uq_ayuda_consultas_idempotencia"):
        await _preguntar(negocio, admin_id=persona, idempotency_key="clave-repetida")


async def test_funciones_entre_negocios_no_devuelven_texto(negocio):
    from core.db.session import get_session

    async with get_session() as s:
        antes = (await s.execute(text("SELECT entrada, salida FROM ayuda_tokens_del_mes()"))).one()
    mia = await _preguntar(negocio, resultado="sin_respuesta", tokens_entrada=100, tokens_salida=7)
    async with get_session() as s:  # sin negocio en contexto, como el cron
        ahora = (await s.execute(text("SELECT entrada, salida FROM ayuda_tokens_del_mes()"))).one()
        bandeja = (await s.execute(text("SELECT * FROM ayuda_bandeja('sin_respuesta', NULL, NULL, NULL, 10)"))).mappings()
        filas = list(bandeja)
        resumen = (
            await s.execute(text("SELECT * FROM ayuda_resumen(now() - interval '1 hour', now() + interval '1 hour')"))
        ).mappings().all()
    assert (ahora.entrada - antes.entrada, ahora.salida - antes.salida) == (100, 7)
    assert mia in [f["id"] for f in filas]
    assert set(filas[0]) == {"id", "tenant_id", "created_at"}
    assert set(resumen[0]) == {"resultado", "util", "preguntas", "tokens_entrada", "tokens_cache", "tokens_salida"}


async def test_el_motivo_solo_acompana_a_una_respuesta_no_util(negocio):
    with pytest.raises(DBAPIError, match="ck_ayuda_consultas_motivo"):
        await _preguntar(negocio, util=True, motivo_no_util="incorrecta")
