"""HU-REF-03 · tablas, triggers, RLS y funciones de referidos contra el stack real (ADR-0214 §1 y §2, migración 0164).

- aislamiento: bajo el `tenant_scope` de un negocio no se ve ni se escribe una fila de otro, en las tres tablas;
- invariantes: `UNIQUE (referido_tenant_id)`, autorreferido, un código activo por negocio, código único global,
  y cada CHECK de estado (congelados, motivo, otorgado, anulado);
- trigger `referrals_inmutable`: cada transición válida pasa y los congelados, los terminales y el regalo no cambian;
- sin DELETE ni TRUNCATE, con el rol de la app y con el dueño; `UPDATE` solo de las columnas concedidas;
- las cinco funciones `SECURITY DEFINER`: devuelven solo ids, funcionan sin `tenant_scope` y no las ejecuta PUBLIC;
- la migración 0164 sube y baja.

Sin LLM ni red. Las filas se insertan directo; los negocios de las tablas de referidos son uuids sin FK a propósito.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError, ProgrammingError

pytestmark = [
    pytest.mark.aislamiento,  # RLS de las tres tablas y funciones entre negocios (ADR-0012, ADR-0214)
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

RAIZ = Path(__file__).resolve().parents[2]
AHORA = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


@pytest.fixture(scope="module", autouse=True)
async def _sin_otorgados_al_terminar() -> AsyncIterator[None]:
    """Los referidos `otorgado` sembrados aquí no se pueden borrar con DELETE (`prevent_mutation`) y el `downgrade` de
    0164 se niega a bajar si queda alguno: con xdist romperían un test de migración de otro archivo del mismo worker."""
    yield
    async with _owner() as conn:
        await conn.execute(text("SET LOCAL session_replication_role = replica"))
        await conn.execute(text("DELETE FROM referrals WHERE estado = 'otorgado'"))


def _codigo() -> str:
    return "".join(ALFABETO[b % len(ALFABETO)] for b in uuid.uuid4().bytes[:8])


@asynccontextmanager
async def _scope(tid: uuid.UUID | None) -> AsyncIterator[Any]:
    """Sesión del rol de la app (`app_runtime`), con RLS, bajo el negocio `tid` (o sin negocio si es None)."""
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    if tid is None:
        async with get_session() as session:
            yield session
        return
    async with tenant_scope(tid):
        async with get_session() as session:
            yield session


@asynccontextmanager
async def _owner() -> AsyncIterator[Any]:
    """Conexión del rol dueño (migraciones, BYPASSRLS): sirve para sembrar y para probar CHECKs y triggers."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from core.config import get_settings

    settings = get_settings()
    engine = create_async_engine(settings.migrations_database_url or settings.database_url)
    try:
        async with engine.begin() as conn:
            yield conn
    finally:
        await engine.dispose()


async def _ejecutar_owner(sql: str, **params: Any) -> Any:
    async with _owner() as conn:
        return await conn.execute(text(sql), params)


_CONGELADOS = {
    "pago_id": uuid.uuid4,
    "plan_id": lambda: "premium",
    "recompensa_referidor": lambda: 7000,
    "recompensa_referido": lambda: 3000,
    "espera_dias": lambda: 15,
    "config_version": lambda: 1,
    "calificado_en": lambda: AHORA,
    "libera_en": lambda: AHORA + timedelta(days=15),
}


async def _referido(
    referidor: uuid.UUID, referido: uuid.UUID | None = None, *, estado: str = "atribuido", **extra: Any
) -> uuid.UUID:
    """Inserta un referido como dueño. Para `en_espera` y `otorgado` pone los congelados salvo que se pasen."""
    rid = uuid.uuid4()
    valores: dict[str, Any] = {
        "id": rid,
        "tenant_id": referidor,
        "referido_tenant_id": referido or uuid.uuid4(),
        "referido_nombre": "Negocio de prueba",
        "alta_referencia": f"alta-{rid}",
        "via": "asistente",
        "codigo": _codigo(),
        "estado": estado,
    }
    if estado in ("en_espera", "otorgado"):
        valores.update({k: f() for k, f in _CONGELADOS.items()})
    if estado == "otorgado":
        valores.update(otorgado_en=AHORA, regalo_referido_estado="pendiente")
    if estado == "anulado":
        valores.update(motivo_codigo="pago_revertido", anulado_en=AHORA)
    if estado == "rechazado":
        valores.update(motivo_codigo="mismo_dueno")
    valores.update(extra)
    columnas = ", ".join(valores)
    marcas = ", ".join(f":{k}" for k in valores)
    async with _owner() as conn:
        # Siembra de estados avanzados sin los triggers (réplica); `nace_atribuido` se prueba aparte con INSERT real.
        await conn.execute(text("SET LOCAL session_replication_role = replica"))
        await conn.execute(text(f"INSERT INTO referrals ({columnas}) VALUES ({marcas})"), valores)
    return rid


async def _fila(rid: uuid.UUID) -> Any:
    async with _owner() as conn:
        return (await conn.execute(text("SELECT * FROM referrals WHERE id = :i"), {"i": rid})).mappings().one()


async def _codigo_de(tid: uuid.UUID, codigo: str | None = None, estado: str = "activo") -> str:
    codigo = codigo or _codigo()
    await _ejecutar_owner(
        "INSERT INTO referral_codes (tenant_id, codigo, estado) VALUES (:t, :c, :e)", t=tid, c=codigo, e=estado
    )
    return codigo


async def _atribucion(vendedor: uuid.UUID, referidor: uuid.UUID, customer: uuid.UUID | None = None) -> uuid.UUID:
    aid = uuid.uuid4()
    await _ejecutar_owner(
        "INSERT INTO referral_attributions (id, tenant_id, customer_id, conversation_id, codigo, referidor_tenant_id, "
        "vence_en) VALUES (:i, :t, :cu, :co, :c, :r, :v)",
        i=aid, t=vendedor, cu=customer or uuid.uuid4(), co=uuid.uuid4(), c=_codigo(), r=referidor,
        v=AHORA + timedelta(days=90),
    )
    return aid


# ------------------------------------------------------------------ aislamiento entre negocios (RLS)
async def test_un_owner_solo_ve_los_referidos_de_su_negocio() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    ra = await _referido(a)
    rb = await _referido(b)
    async with _scope(a) as s:
        ids = {r[0] for r in (await s.execute(text("SELECT id FROM referrals WHERE id IN (:x, :y)"), {"x": ra, "y": rb}))}
    assert ids == {ra}
    async with _scope(b) as s:
        ids = {r[0] for r in (await s.execute(text("SELECT id FROM referrals WHERE id IN (:x, :y)"), {"x": ra, "y": rb}))}
    assert ids == {rb}


async def test_sin_negocio_en_contexto_no_se_ve_nada_en_las_tres_tablas() -> None:
    a = uuid.uuid4()
    await _referido(a)
    await _codigo_de(a)
    await _atribucion(a, uuid.uuid4())
    async with _scope(None) as s:
        for tabla in ("referrals", "referral_codes", "referral_attributions"):
            cuenta = (await s.execute(text(f"SELECT count(*) FROM {tabla}"))).scalar_one()
            assert cuenta == 0, tabla


async def test_un_negocio_no_puede_escribir_filas_de_otro() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    with pytest.raises(DBAPIError, match="row-level security"):
        async with _scope(a) as s:
            await s.execute(
                text("INSERT INTO referral_codes (tenant_id, codigo) VALUES (:t, :c)"), {"t": b, "c": _codigo()}
            )
    with pytest.raises(DBAPIError, match="row-level security"):
        async with _scope(a) as s:
            await s.execute(
                text(
                    "INSERT INTO referrals (tenant_id, referido_tenant_id, referido_nombre, alta_referencia, via, "
                    "codigo) VALUES (:t, :r, 'x', 'ref', 'asistente', :c)"
                ),
                {"t": b, "r": uuid.uuid4(), "c": _codigo()},
            )
    with pytest.raises(DBAPIError, match="row-level security"):
        async with _scope(a) as s:
            await s.execute(
                text(
                    "INSERT INTO referral_attributions (tenant_id, customer_id, conversation_id, codigo, "
                    "referidor_tenant_id, vence_en) VALUES (:t, :cu, :co, :c, :r, now())"
                ),
                {"t": b, "cu": uuid.uuid4(), "co": uuid.uuid4(), "c": _codigo(), "r": uuid.uuid4()},
            )


async def test_un_negocio_no_modifica_el_referido_de_otro() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    rb = await _referido(b)
    async with _scope(a) as s:
        r = await s.execute(text("UPDATE referrals SET intentos_liberacion = 9 WHERE id = :i"), {"i": rb})
        assert r.rowcount == 0  # type: ignore[attr-defined]
    assert (await _fila(rb))["intentos_liberacion"] == 0


async def test_las_tres_tablas_tienen_rls_forzada_y_policy() -> None:
    async with _owner() as conn:
        filas = (
            await conn.execute(
                text(
                    "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, "
                    "(SELECT count(*) FROM pg_policy p WHERE p.polrelid = c.oid) "
                    "FROM pg_class c WHERE c.relname IN ('referrals', 'referral_codes', 'referral_attributions')"
                )
            )
        ).all()
    assert {f[0] for f in filas} == {"referrals", "referral_codes", "referral_attributions"}
    assert all(f[1] and f[2] and f[3] == 1 for f in filas), filas


# ------------------------------------------------------------------ invariantes del esquema
async def test_un_negocio_se_refiere_una_sola_vez_aunque_cambie_el_referidor() -> None:
    a, b, referido = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _referido(a, referido)
    with pytest.raises(IntegrityError, match="uq_referrals_referido_tenant"):
        await _referido(b, referido)
    with pytest.raises(IntegrityError, match="uq_referrals_referido_tenant"):
        await _referido(a, referido)


async def test_un_negocio_no_se_puede_referir_a_si_mismo() -> None:
    a = uuid.uuid4()
    with pytest.raises(IntegrityError, match="ck_referrals_autorreferido"):
        await _referido(a, a)


@pytest.mark.parametrize(
    ("estado", "extra", "restriccion"),
    [
        ("en_espera", {"pago_id": None}, "ck_referrals_congelados"),
        ("en_espera", {"plan_id": None}, "ck_referrals_congelados"),
        ("en_espera", {"libera_en": None}, "ck_referrals_congelados"),
        ("en_espera", {"recompensa_referidor": None}, "ck_referrals_congelados"),
        ("en_espera", {"config_version": None}, "ck_referrals_congelados"),
        ("otorgado", {"calificado_en": None}, "ck_referrals_congelados"),
        ("otorgado", {"otorgado_en": None}, "ck_referrals_otorgado"),
        ("otorgado", {"regalo_referido_estado": None}, "ck_referrals_otorgado"),
        ("en_espera", {"otorgado_en": AHORA}, "ck_referrals_otorgado"),
        ("en_espera", {"recompensa_referidor": 0}, "ck_referrals_recompensas"),
        ("en_espera", {"recompensa_referido": -5}, "ck_referrals_recompensas"),
        ("anulado", {"motivo_codigo": None}, "ck_referrals_anulado"),
        ("anulado", {"anulado_en": None}, "ck_referrals_anulado"),
        ("atribuido", {"anulado_en": AHORA}, "ck_referrals_anulado"),
        ("rechazado", {"motivo_codigo": None}, "ck_referrals_rechazado"),
        ("otorgado", {"regalo_referido_estado": "enviado"}, "ck_referrals_regalo_estado"),
        ("calificado", {}, "ck_referrals_estado"),
        ("atribuido", {"via": "sms"}, "ck_referrals_via"),
        ("atribuido", {"codigo": "K7M3PQ20"}, "ck_referrals_codigo"),  # el 0 no está en el alfabeto
        ("atribuido", {"codigo": "K7M3PQ2"}, "ck_referrals_codigo"),  # 7 caracteres
        ("atribuido", {"codigo": "k7m3pq2x"}, "ck_referrals_codigo"),  # minúsculas: la app las normaliza
        ("atribuido", {"intentos_liberacion": -1}, "ck_referrals_recompensas"),
    ],
)
async def test_cada_check_de_referrals_rechaza_su_caso(estado: str, extra: dict[str, Any], restriccion: str) -> None:
    with pytest.raises(IntegrityError, match=restriccion):
        await _referido(uuid.uuid4(), estado=estado, **extra)


async def test_un_negocio_tiene_un_solo_codigo_activo_y_el_codigo_es_unico_global() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    codigo = await _codigo_de(a)
    with pytest.raises(IntegrityError, match="uq_referral_codes_activo"):
        await _codigo_de(a)
    await _codigo_de(a, estado="retirado")  # los retirados no cuentan
    with pytest.raises(IntegrityError, match="uq_referral_codes_codigo"):
        await _codigo_de(b, codigo)
    with pytest.raises(IntegrityError, match="uq_referral_codes_codigo"):
        await _codigo_de(b, codigo, estado="retirado")  # único global, también entre retirados
    with pytest.raises(IntegrityError, match="ck_referral_codes_codigo"):
        await _codigo_de(b, "O1ILO1IL")


async def test_un_cliente_tiene_una_sola_atribucion_vigente() -> None:
    vendedor, cliente = uuid.uuid4(), uuid.uuid4()
    primera = await _atribucion(vendedor, uuid.uuid4(), cliente)
    with pytest.raises(IntegrityError, match="uq_referral_attributions_vigente"):
        await _atribucion(vendedor, uuid.uuid4(), cliente)
    await _ejecutar_owner("UPDATE referral_attributions SET estado = 'descartada' WHERE id = :i", i=primera)
    await _atribucion(vendedor, uuid.uuid4(), cliente)  # la descartada ya no cuenta
    await _atribucion(uuid.uuid4(), uuid.uuid4(), cliente)  # otro vendedor: otro cliente a efectos del único


# ------------------------------------------------------------------ trigger de inmutabilidad
async def _actualizar(rid: uuid.UUID, sets: str, **params: Any) -> None:
    await _ejecutar_owner(f"UPDATE referrals SET {sets} WHERE id = :i", i=rid, **params)


@pytest.mark.parametrize("estado", ["en_espera", "otorgado", "anulado", "rechazado"])
async def test_un_referido_solo_puede_nacer_atribuido(estado: str) -> None:
    a = uuid.uuid4()
    sql = (
        "INSERT INTO referrals (tenant_id, referido_tenant_id, referido_nombre, alta_referencia, via, codigo, estado, "
        "motivo_codigo, anulado_en, pago_id, plan_id, recompensa_referidor, recompensa_referido, espera_dias, "
        "config_version, calificado_en, libera_en, otorgado_en, regalo_referido_estado) VALUES "
        "(:t, :r, 'x', 'ref', 'asistente', :c, :e, "
        "CASE WHEN :e IN ('anulado','rechazado') THEN 'm' END, CASE WHEN :e = 'anulado' THEN now() END, "
        "CASE WHEN :cg THEN gen_random_uuid() END, CASE WHEN :cg THEN 'premium' END, "
        "CASE WHEN :cg THEN 7000 END, CASE WHEN :cg THEN 3000 END, CASE WHEN :cg THEN 15 END, "
        "CASE WHEN :cg THEN 1 END, CASE WHEN :cg THEN now() END, CASE WHEN :cg THEN now() END, "
        "CASE WHEN :e = 'otorgado' THEN now() END, CASE WHEN :e = 'otorgado' THEN 'pendiente' END)"
    )
    params = {"t": a, "r": uuid.uuid4(), "c": _codigo(), "e": estado, "cg": estado in ("en_espera", "otorgado")}
    with pytest.raises((IntegrityError, DBAPIError), match="nace atribuido"):
        await _ejecutar_owner(sql, **params)
    with pytest.raises((IntegrityError, DBAPIError), match="nace atribuido"):
        async with _scope(a) as s:
            await s.execute(text(sql), params)


async def test_un_codigo_retirado_y_una_atribucion_consumida_no_vuelven_atras() -> None:
    a = uuid.uuid4()
    await _codigo_de(a, estado="retirado")
    aid = await _atribucion(a, uuid.uuid4())
    await _ejecutar_owner("UPDATE referral_attributions SET estado = 'consumida' WHERE id = :i", i=aid)
    with pytest.raises((IntegrityError, DBAPIError), match="no existe"):
        await _ejecutar_owner("UPDATE referral_codes SET estado = 'activo' WHERE tenant_id = :t", t=a)
    for destino in ("vigente", "descartada"):
        with pytest.raises((IntegrityError, DBAPIError), match="no existe"):
            await _ejecutar_owner(f"UPDATE referral_attributions SET estado = '{destino}' WHERE id = :i", i=aid)
    codigo = await _codigo_de(uuid.uuid4())
    await _ejecutar_owner("UPDATE referral_codes SET estado = 'retirado' WHERE codigo = :c", c=codigo)  # activo → retirado


async def test_el_ciclo_de_vida_completo_pasa_por_el_trigger() -> None:
    rid = await _referido(uuid.uuid4())
    await _actualizar(
        rid,
        "estado = 'en_espera', pago_id = :p, plan_id = 'premium', recompensa_referidor = 7000, "
        "recompensa_referido = 3000, espera_dias = 15, config_version = 1, calificado_en = :c, libera_en = :l",
        p=uuid.uuid4(), c=AHORA, l=AHORA + timedelta(days=15),
    )
    await _actualizar(rid, "intentos_liberacion = 3, ultimo_motivo_espera = 'tope', updated_at = now()")
    await _actualizar(rid, "estado = 'otorgado', otorgado_en = :o, regalo_referido_estado = 'pendiente'", o=AHORA)
    await _actualizar(rid, "regalo_referido_estado = 'entregado'")
    fila = await _fila(rid)
    assert (fila["estado"], fila["regalo_referido_estado"], fila["intentos_liberacion"]) == ("otorgado", "entregado", 3)


@pytest.mark.parametrize("regalo", ["entregado", "omitido"])
async def test_se_entra_a_otorgado_con_el_regalo_pendiente(regalo: str) -> None:
    rid = await _referido(uuid.uuid4(), estado="en_espera")
    with pytest.raises((IntegrityError, DBAPIError), match="regalo pendiente"):
        await _actualizar(rid, "estado = 'otorgado', otorgado_en = now(), regalo_referido_estado = :r", r=regalo)
    assert (await _fila(rid))["estado"] == "en_espera"


async def test_la_app_recorre_el_ciclo_con_sus_grants_por_columna_y_bajo_rls() -> None:
    """El camino que ejecutarán HU-REF-07/08 con `app_runtime`: califica con los ocho congelados a la vez."""
    a = uuid.uuid4()
    rid = await _referido(a)
    async with _scope(a) as s:
        await s.execute(
            text(
                "UPDATE referrals SET estado = 'en_espera', pago_id = :p, plan_id = 'premium', recompensa_referidor = 7000, "
                "recompensa_referido = 3000, espera_dias = 15, config_version = 1, calificado_en = :c, libera_en = :l, "
                "updated_at = now() WHERE id = :i AND estado = 'atribuido'"
            ),
            {"i": rid, "p": uuid.uuid4(), "c": AHORA, "l": AHORA + timedelta(days=15)},
        )
    async with _scope(a) as s:
        await s.execute(
            text(
                "UPDATE referrals SET estado = 'otorgado', otorgado_en = now(), regalo_referido_estado = 'pendiente' "
                "WHERE id = :i AND estado = 'en_espera'"
            ),
            {"i": rid},
        )
    async with _scope(a) as s:
        await s.execute(text("UPDATE referrals SET regalo_referido_estado = 'entregado' WHERE id = :i"), {"i": rid})
    assert (await _fila(rid))["regalo_referido_estado"] == "entregado"


@pytest.mark.parametrize("destino", ["rechazado", "anulado"])
async def test_un_atribuido_puede_cerrarse_sin_congelados(destino: str) -> None:
    rid = await _referido(uuid.uuid4())
    extra = ", anulado_en = now()" if destino == "anulado" else ""
    await _actualizar(rid, f"estado = '{destino}', motivo_codigo = 'sin_pago', motivo_publico = 'No aplica'{extra}")
    assert (await _fila(rid))["estado"] == destino


async def test_en_espera_puede_anularse_y_conserva_los_congelados() -> None:
    rid = await _referido(uuid.uuid4(), estado="en_espera")
    await _actualizar(rid, "estado = 'anulado', motivo_codigo = 'pago_revertido', anulado_en = now()")
    fila = await _fila(rid)
    assert fila["estado"] == "anulado"
    assert fila["recompensa_referidor"] == 7000


@pytest.mark.parametrize(
    "sets",
    [
        "recompensa_referidor = 99999",
        "recompensa_referido = 1",
        "libera_en = libera_en + interval '1 day'",
        "plan_id = 'basic'",
        "pago_id = gen_random_uuid()",
        "espera_dias = 1",
        "config_version = 2",
        "calificado_en = now()",
    ],
)
async def test_los_congelados_no_cambian_en_espera(sets: str) -> None:
    rid = await _referido(uuid.uuid4(), estado="en_espera")
    before = await _fila(rid)
    with pytest.raises((IntegrityError, DBAPIError), match="no admite cambiar"):
        await _actualizar(rid, sets)
    assert await _fila(rid) == before


@pytest.mark.parametrize(
    "sets",
    [
        "tenant_id = gen_random_uuid()",
        "referido_tenant_id = gen_random_uuid()",
        "codigo = 'AAAAAAAA'",
        "via = 'manual'",
        "alta_referencia = 'otra'",
        "created_at = now() - interval '1 year'",
        "id = gen_random_uuid()",
    ],
)
async def test_la_identidad_del_referido_no_cambia_nunca(sets: str) -> None:
    rid = await _referido(uuid.uuid4())
    with pytest.raises((IntegrityError, DBAPIError), match="no admite cambiar"):
        await _actualizar(rid, sets)


async def test_el_congelado_no_se_puede_fijar_fuera_de_la_calificacion() -> None:
    rid = await _referido(uuid.uuid4())  # atribuido
    with pytest.raises((IntegrityError, DBAPIError), match="no admite cambiar"):
        await _actualizar(rid, "recompensa_referidor = 7000")
    with pytest.raises((IntegrityError, DBAPIError), match="no admite cambiar"):
        await _actualizar(rid, "estado = 'rechazado', motivo_codigo = 'x', recompensa_referidor = 7000")


async def test_un_otorgado_solo_mueve_el_regalo_de_pendiente_a_entregado_u_omitido() -> None:
    rid = await _referido(uuid.uuid4(), estado="otorgado")
    for sets in (
        "estado = 'anulado', motivo_codigo = 'x', anulado_en = now()",
        "otorgado_en = now()",
        "motivo_codigo = 'x'",
        "recompensa_referidor = 1",
    ):
        with pytest.raises((IntegrityError, DBAPIError)):
            await _actualizar(rid, sets)
    await _actualizar(rid, "regalo_referido_estado = 'pendiente'")  # no-op: pasa
    await _actualizar(rid, "regalo_referido_estado = 'omitido'")
    for destino in ("pendiente", "entregado"):
        with pytest.raises((IntegrityError, DBAPIError), match=r"no puede pasar|no admite cambiar|ck_referrals"):
            await _actualizar(rid, f"regalo_referido_estado = '{destino}'")


@pytest.mark.parametrize("estado", ["anulado", "rechazado"])
async def test_los_terminales_solo_aceptan_columnas_de_operacion(estado: str) -> None:
    rid = await _referido(uuid.uuid4(), estado=estado)
    await _actualizar(rid, "intentos_liberacion = 4, ultimo_motivo_espera = 'x', updated_at = now()")
    await _actualizar(rid, "referido_nombre = 'Anonimizado'")  # la purga lo anonimiza en cualquier estado
    for sets in ("motivo_codigo = 'otro'", "motivo_publico = 'otro'", "estado = 'atribuido'", "estado = 'otorgado'"):
        with pytest.raises((IntegrityError, DBAPIError)):
            await _actualizar(rid, sets)


@pytest.mark.parametrize(
    ("origen", "destino"),
    [
        ("atribuido", "otorgado"),
        ("en_espera", "atribuido"),
        ("en_espera", "rechazado"),
        ("otorgado", "en_espera"),
        ("otorgado", "anulado"),
        ("anulado", "otorgado"),
        ("rechazado", "en_espera"),
    ],
)
async def test_las_transiciones_que_no_existen_se_rechazan(origen: str, destino: str) -> None:
    rid = await _referido(uuid.uuid4(), estado=origen)
    with pytest.raises((IntegrityError, DBAPIError)):
        await _actualizar(rid, f"estado = '{destino}'")
    assert (await _fila(rid))["estado"] == origen


async def test_el_trigger_no_es_always_para_que_la_purga_pueda_borrar() -> None:
    """`purge_tenant` (0072) apaga los triggers con `session_replication_role = replica`: no pueden ser ALWAYS."""
    async with _owner() as conn:
        filas = (
            await conn.execute(
                text(
                    "SELECT tgname, tgenabled FROM pg_trigger WHERE tgrelid IN "
                    "('referrals'::regclass, 'referral_codes'::regclass, 'referral_attributions'::regclass) "
                    "AND NOT tgisinternal"
                )
            )
        ).all()
    nombres = {f[0] for f in filas}
    assert {"referrals_inmutable", "referrals_sin_borrar", "referrals_sin_vaciar", "referral_codes_sin_borrar",
            "referral_attributions_sin_borrar"} <= nombres
    assert {bytes(f[1]).decode() if isinstance(f[1], bytes) else f[1] for f in filas} == {"O"}, filas  # 'O' = habilitado de origen (no 'A' = ALWAYS)


# ------------------------------------------------------------------ sin borrado y permisos de app_runtime
@pytest.mark.parametrize("tabla", ["referrals", "referral_codes", "referral_attributions"])
async def test_nadie_borra_ni_vacia_las_tablas_ni_siquiera_el_dueno(tabla: str) -> None:
    a = uuid.uuid4()
    await _referido(a)
    await _codigo_de(a)
    await _atribucion(a, uuid.uuid4())
    for sentencia in (f"DELETE FROM {tabla}", f"TRUNCATE {tabla}"):
        with pytest.raises((DBAPIError, IntegrityError), match="append-only"):
            await _ejecutar_owner(sentencia)


@pytest.mark.parametrize("tabla", ["referrals", "referral_codes", "referral_attributions"])
async def test_app_runtime_no_tiene_delete_ni_truncate(tabla: str) -> None:
    a = uuid.uuid4()
    await _referido(a)
    await _codigo_de(a)
    await _atribucion(a, uuid.uuid4())
    for sentencia in (f"DELETE FROM {tabla}", f"TRUNCATE {tabla}"):
        with pytest.raises(ProgrammingError, match="permission denied"):
            async with _scope(a) as s:
                await s.execute(text(sentencia))


async def test_app_runtime_solo_actualiza_las_columnas_concedidas() -> None:
    a = uuid.uuid4()
    rid = await _referido(a)
    await _codigo_de(a)
    async with _scope(a) as s:
        await s.execute(text("UPDATE referrals SET intentos_liberacion = 2 WHERE id = :i"), {"i": rid})
    for sets in ("codigo = 'AAAAAAAA'", "tenant_id = gen_random_uuid()", "referido_tenant_id = gen_random_uuid()",
                 "created_at = now()", "id = gen_random_uuid()", "via = 'manual'"):
        with pytest.raises(ProgrammingError, match="permission denied"):
            async with _scope(a) as s:
                await s.execute(text(f"UPDATE referrals SET {sets} WHERE id = :i"), {"i": rid})
    for sets in ("codigo = 'AAAAAAAA'", "tenant_id = gen_random_uuid()"):
        with pytest.raises(ProgrammingError, match="permission denied"):
            async with _scope(a) as s:
                await s.execute(text(f"UPDATE referral_codes SET {sets}"))
        with pytest.raises(ProgrammingError, match="permission denied"):
            async with _scope(a) as s:
                await s.execute(text(f"UPDATE referral_attributions SET {sets}"))


async def test_la_purga_de_un_negocio_borra_sus_filas_de_referidos_pese_a_los_triggers() -> None:
    """`purge_tenant` descubre las tablas por `tenant_id` y apaga los triggers con `session_replication_role`."""
    from _habilidades import onboard_tenant

    slug = f"rp-{uuid.uuid4().hex[:8]}"
    tid, _ = await onboard_tenant(name=f"Purga {slug}", slug=slug, sembrar_ejemplos=False, plan="free")
    otro = uuid.uuid4()
    mio, ajeno = await _referido(tid), await _referido(otro)
    await _codigo_de(tid)
    await _atribucion(tid, otro)
    await _ejecutar_owner("UPDATE tenants SET status = 'suspended' WHERE id = :t", t=tid)
    await _ejecutar_owner("SELECT purge_tenant(:t)", t=tid)
    async with _owner() as conn:
        for tabla in ("referrals", "referral_codes", "referral_attributions"):
            cuenta = (await conn.execute(text(f"SELECT count(*) FROM {tabla} WHERE tenant_id = :t"), {"t": tid})).scalar_one()
            assert cuenta == 0, tabla
        assert (await conn.execute(text("SELECT count(*) FROM referrals WHERE id = :i"), {"i": ajeno})).scalar_one() == 1
    assert mio != ajeno


# ------------------------------------------------------------------ funciones SECURITY DEFINER
async def test_resolve_code_devuelve_solo_el_id_del_referidor_y_solo_si_esta_activo() -> None:
    a = uuid.uuid4()
    activo = await _codigo_de(a)
    retirado = await _codigo_de(a, estado="retirado")
    async with _scope(None) as s:  # sin negocio en contexto: la función definer salta la RLS
        r = await s.execute(text("SELECT * FROM referral_resolve_code(:c)"), {"c": activo})
        assert list(r.keys()) == ["referral_resolve_code"]
        assert r.scalar_one() == a
        assert (await s.execute(text("SELECT referral_resolve_code(:c)"), {"c": retirado})).scalar_one() is None
        assert (await s.execute(text("SELECT referral_resolve_code('AAAAAAAA')"))).scalar_one() is None
        assert (await s.execute(text("SELECT referral_resolve_code(NULL)"))).scalar_one() is None


async def test_del_negocio_devuelve_solo_id_y_tenant_del_referidor() -> None:
    a, referido = uuid.uuid4(), uuid.uuid4()
    rid = await _referido(a, referido)
    async with _scope(referido) as s:  # el referido no ve la fila por RLS, la función sí la resuelve
        assert (await s.execute(text("SELECT count(*) FROM referrals"))).scalar_one() == 0
        r = await s.execute(text("SELECT * FROM referral_del_negocio(:t)"), {"t": referido})
        assert list(r.keys()) == ["id", "tenant_id"]
        assert [tuple(f) for f in r.all()] == [(rid, a)]
        assert (await s.execute(text("SELECT * FROM referral_del_negocio(:t)"), {"t": uuid.uuid4()})).all() == []


async def test_bandeja_pagina_entre_negocios_con_solo_ids_y_filtra() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    # Fechas lejanas y distintas en cada corrida: la base acumula filas y la bandeja corta en `limit`.
    tope = datetime(2999, 1, 1, tzinfo=UTC) + timedelta(minutes=uuid.uuid4().int % 500_000)
    r1 = await _referido(a, created_at=tope - timedelta(days=3))
    r2 = await _referido(b, created_at=tope - timedelta(days=2), estado="rechazado")
    r3 = await _referido(a, created_at=tope - timedelta(days=1))
    async with _scope(None) as s:
        r = await s.execute(
            text("SELECT * FROM referral_bandeja(NULL, NULL, NULL, NULL, 100) WHERE id IN (:x, :y, :z)"),
            {"x": r1, "y": r2, "z": r3},
        )
        assert list(r.keys()) == ["id", "tenant_id", "created_at", "estado"]
        assert [f[0] for f in r.all()] == [r3, r2, r1]  # (created_at, id) descendente
        pagina = (
            await s.execute(
                text("SELECT id FROM referral_bandeja(NULL, :t, :ts, :i, 100)"),
                {"t": a, "ts": tope - timedelta(days=1), "i": r3},
            )
        ).all()
        assert r1 in {f[0] for f in pagina} and r3 not in {f[0] for f in pagina}
        solo_b = (await s.execute(text("SELECT id FROM referral_bandeja('rechazado', :t, NULL, NULL, 100)"), {"t": b})).all()
        assert [f[0] for f in solo_b] == [r2]
        assert len((await s.execute(text("SELECT id FROM referral_bandeja(NULL, NULL, NULL, NULL, 0)"))).all()) == 1  # piso


async def test_creditos_otorgados_mes_suma_solo_otorgados_desde_la_fecha() -> None:
    desde = datetime(2030, 1, 1, tzinfo=UTC)  # la base acumula filas de corridas anteriores: se compara contra el antes
    a = uuid.uuid4()
    async with _scope(None) as s:
        antes = (await s.execute(text("SELECT referral_creditos_otorgados_mes(:d)"), {"d": desde})).scalar_one()
    await _referido(a, estado="otorgado", otorgado_en=desde + timedelta(days=1))  # 7000 + 3000
    await _referido(a, estado="otorgado", otorgado_en=desde + timedelta(days=2), recompensa_referidor=18000,
                    recompensa_referido=6000)
    await _referido(a, estado="otorgado", otorgado_en=desde - timedelta(days=1))  # antes de la fecha
    await _referido(a, estado="en_espera")  # no otorgado
    async with _scope(None) as s:
        r = await s.execute(text("SELECT * FROM referral_creditos_otorgados_mes(:d)"), {"d": desde})
        assert list(r.keys()) == ["referral_creditos_otorgados_mes"]
        assert r.scalar_one() - antes == 34000
        vacio = (await s.execute(text("SELECT referral_creditos_otorgados_mes(:d)"), {"d": datetime(2090, 1, 1, tzinfo=UTC)}))
        assert vacio.scalar_one() == 0  # nadie otorga en 2031


async def _negocio_con_pago(*, concepto: str = "plan", status: str = "aprobado", monto: int = 100_000) -> uuid.UUID:
    from _habilidades import onboard_tenant

    from core.db.models import SubscriptionPayment, TenantSubscription

    slug = f"rf-{uuid.uuid4().hex[:8]}"
    tid, _ = await onboard_tenant(name=f"Referido {slug}", slug=slug, sembrar_ejemplos=False, plan="free")
    async with _scope(tid) as s:
        sub = (await s.execute(TenantSubscription.__table__.select().where(TenantSubscription.tenant_id == tid))).one()
        s.add(
            SubscriptionPayment(
                tenant_id=tid, subscription_id=sub.id, plan_id="premium", amount_cop=monto, provider="wompi",
                provider_reference=f"ck-{uuid.uuid4().hex}", status=status, concepto=concepto,
                creditos=5000 if concepto == "recarga" else None, periodo=None,
            )
        )
    return tid


async def test_trabajo_pendiente_reune_los_tres_motivos_y_devuelve_solo_ids() -> None:
    a = uuid.uuid4()
    vencida = await _referido(a, estado="en_espera", libera_en=AHORA - timedelta(hours=1))
    futura = await _referido(a, estado="en_espera", libera_en=AHORA + timedelta(days=2))
    regalo = await _referido(a, estado="otorgado")
    entregado = await _referido(a, estado="otorgado", regalo_referido_estado="entregado")
    con_pago = await _negocio_con_pago()
    sin_calificar = await _negocio_con_pago(status="pendiente")
    recarga = await _negocio_con_pago(concepto="recarga")
    r_pago = await _referido(a, con_pago)
    r_pendiente = await _referido(a, sin_calificar)
    r_recarga = await _referido(a, recarga)
    r_sin_pago = await _referido(a, created_at=AHORA - timedelta(days=200))  # fuera de vigencia
    r_reciente = await _referido(a)  # sin pago pero dentro de vigencia
    async with _scope(None) as s:
        r = await s.execute(text("SELECT * FROM referral_trabajo_pendiente(:ahora, :corte, 500)"), {"ahora": AHORA, "corte": AHORA - timedelta(days=180)})
        assert list(r.keys()) == ["id", "tenant_id", "motivo"]
        filas = {f[0]: f[2] for f in r.all()}
        assert {k: filas.get(k) for k in (vencida, regalo, r_pago, r_sin_pago)} == {
            vencida: "espera_vencida", regalo: "regalo_pendiente", r_pago: "atribuido_con_pago",
            r_sin_pago: "atribuido_sin_pago",
        }
        # Un pago de plan no aprobado o una recarga no cuentan como pago: el viejo sale por vigencia, el reciente no.
        for fuera in (futura, entregado, r_reciente):
            assert fuera not in filas
        assert r_pendiente not in filas and r_recarga not in filas  # recientes y sin pago que califique
        orden = [f[0] for f in (await s.execute(text("SELECT * FROM referral_trabajo_pendiente(:a, :c, 500)"),
                                                {"a": AHORA, "c": AHORA - timedelta(days=180)})).all()]
        assert orden.index(vencida) < orden.index(regalo) < orden.index(r_pago) < orden.index(r_sin_pago)
        assert len((await s.execute(text("SELECT * FROM referral_trabajo_pendiente(:a, :c, 1)"), {"a": AHORA, "c": AHORA})).all()) == 1


@pytest.mark.parametrize(
    "firma",
    [
        "referral_resolve_code(text)",
        "referral_del_negocio(uuid)",
        "referral_trabajo_pendiente(timestamptz, timestamptz, integer)",
        "referral_bandeja(text, uuid, timestamptz, uuid, integer)",
        "referral_creditos_otorgados_mes(timestamptz)",
        "referral_tenant_de(uuid)",  # 0165 (HU-REF-09): el master anula por id
        "referral_salud()",  # 0166 (HU-REF-16): edad de lo atascado e inconsistencias, solo números
    ],
)
async def test_las_funciones_son_definer_de_solo_lectura_y_no_las_ejecuta_public(firma: str) -> None:
    async with _owner() as conn:
        definer, volatilidad, public, runtime, config = (
            await conn.execute(
                text(
                    "SELECT p.prosecdef, p.provolatile, has_function_privilege('public', p.oid, 'EXECUTE'), "
                    "has_function_privilege('app_runtime', p.oid, 'EXECUTE'), p.proconfig "
                    "FROM pg_proc p WHERE p.oid = to_regprocedure(:f)"
                ),
                {"f": firma},
            )
        ).one()
    assert definer is True
    assert (volatilidad.decode() if isinstance(volatilidad, bytes) else volatilidad) == "s"  # STABLE: no escribe
    assert public is False
    assert runtime is True
    assert any("search_path" in c for c in config)


# ------------------------------------------------------------------ migración 0164 arriba y abajo
def _alembic(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=RAIZ, capture_output=True, text=True, timeout=300, check=False
    )


async def _existe_todo() -> tuple[int, int]:
    async with _owner() as conn:
        tablas = (
            await conn.execute(
                text("SELECT count(*) FROM pg_class WHERE relname IN ('referrals','referral_codes','referral_attributions')")
            )
        ).scalar_one()
        funciones = (
            await conn.execute(text("SELECT count(*) FROM pg_proc WHERE proname LIKE 'referral\\_%' OR proname IN ('referrals_inmutable', 'referrals_nace_atribuido')"))
        ).scalar_one()
    return tablas, funciones


async def _vaciar_otorgados() -> None:
    """Como dueño y con el trigger de borrado apagado un instante: deja la base sin referidos otorgados."""
    async with _owner() as conn:
        await conn.execute(text("ALTER TABLE referrals DISABLE TRIGGER referrals_sin_borrar"))
        await conn.execute(text("DELETE FROM referrals WHERE estado = 'otorgado'"))
        await conn.execute(text("ALTER TABLE referrals ENABLE TRIGGER referrals_sin_borrar"))


async def _vaciar_formulario() -> None:
    """Igual, para lo que la 0167 se niega a revertir: atribuciones del formulario y referidos `landing` de otros tests."""
    async with _owner() as conn:
        for tabla, trigger, donde in (
            ("referrals", "referrals_sin_borrar", "via = 'landing'"),
            ("referral_attributions", "referral_attributions_sin_borrar", "origen = 'formulario'"),
        ):
            await conn.execute(text(f"ALTER TABLE {tabla} DISABLE TRIGGER {trigger}"))
            await conn.execute(text(f"DELETE FROM {tabla} WHERE {donde}"))
            await conn.execute(text(f"ALTER TABLE {tabla} ENABLE TRIGGER {trigger}"))


async def test_la_migracion_0167_se_niega_a_bajar_con_datos_del_formulario_y_baja_sin_ellos() -> None:
    from _tipos_de_pago import vaciar_tipos_de_pago_como_dueno

    await vaciar_tipos_de_pago_como_dueno()  # 0168 no baja con tipos guardados
    await _vaciar_formulario()
    try:
        async with _owner() as conn:
            await conn.execute(
                text(
                    "INSERT INTO referral_attributions (tenant_id, customer_id, codigo, referidor_tenant_id, vence_en, "
                    "origen) VALUES (:t, :c, 'K7M3PQ2X', :r, now() + interval '1 day', 'formulario')"
                ),
                {"t": uuid.uuid4(), "c": uuid.uuid4(), "r": uuid.uuid4()},
            )
        bajada = _alembic("downgrade", "0166")
        assert bajada.returncode != 0 and "no se puede revertir" in bajada.stderr
        await _vaciar_formulario()
        bajada = _alembic("downgrade", "0166")
        assert bajada.returncode == 0, bajada.stderr[-2000:]
        async with _owner() as conn:
            columna = (
                await conn.execute(
                    text("SELECT count(*) FROM information_schema.columns WHERE table_name = 'referral_attributions' AND column_name = 'origen'")
                )
            ).scalar_one()
        assert columna == 0
    finally:
        subida = _alembic("upgrade", "head")
        assert subida.returncode == 0, subida.stderr[-2000:]


async def test_la_migracion_0164_sube_y_baja() -> None:
    from _tipos_de_pago import vaciar_tipos_de_pago_como_dueno

    await vaciar_tipos_de_pago_como_dueno()  # 0168 no baja con tipos guardados
    await _vaciar_formulario()
    assert await _existe_todo() == (3, 10)
    await _referido(uuid.uuid4(), estado="otorgado")
    try:
        # Con referidos otorgados la bajada se niega y no cambia nada (sus abonos quedarían sin dueño).
        bajada = _alembic("downgrade", "0163")
        assert bajada.returncode != 0
        assert "no se puede revertir" in bajada.stderr
        # La 0165 (cada migración en su transacción) sí bajó y soltó su función; la 0164 se negó y sigue entera.
        assert await _existe_todo() == (3, 8)  # la 0166 y la 0165 bajaron y soltaron su función
        await _vaciar_otorgados()
        bajada = _alembic("downgrade", "0163")
        assert bajada.returncode == 0, bajada.stderr[-2000:]
        assert await _existe_todo() == (0, 0)
    finally:
        subida = _alembic("upgrade", "head")
        assert subida.returncode == 0, subida.stderr[-2000:]
    assert await _existe_todo() == (3, 10)


async def _columna_y_funciones_0165() -> tuple[int, int]:
    async with _owner() as conn:
        columna = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_name = 'subscription_payments' AND column_name = 'revertido_en'"
                )
            )
        ).scalar_one()
        definer = (await conn.execute(text("SELECT count(*) FROM pg_proc WHERE proname = 'referral_tenant_de'"))).scalar_one()
    return columna, definer


async def test_la_migracion_0165_sube_y_baja_y_deja_la_funcion_del_cron_funcionando() -> None:
    """HU-REF-09: la columna `revertido_en` y `referral_tenant_de` suben y bajan, y `referral_trabajo_pendiente` sigue
    existiendo con la misma firma en los dos sentidos (antes de la columna, sin mirarla)."""
    from _tipos_de_pago import vaciar_tipos_de_pago_como_dueno

    await vaciar_tipos_de_pago_como_dueno()  # 0168 no baja con tipos guardados
    assert await _columna_y_funciones_0165() == (1, 1)
    try:
        bajada = _alembic("downgrade", "0164")
        assert bajada.returncode == 0, bajada.stderr[-2000:]
        assert await _columna_y_funciones_0165() == (0, 0)
        async with _scope(None) as s:  # la función de 0164 no usa la columna que ya no existe
            await s.execute(text("SELECT * FROM referral_trabajo_pendiente(now(), now(), 1)"))
    finally:
        subida = _alembic("upgrade", "head")
        assert subida.returncode == 0, subida.stderr[-2000:]
    assert await _columna_y_funciones_0165() == (1, 1)
    async with _scope(None) as s:
        await s.execute(text("SELECT * FROM referral_trabajo_pendiente(now(), now(), 1)"))
