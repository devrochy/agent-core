"""Servicio de tipos de pago del negocio contra Postgres real (ADR-0220, HU-PAG-01).

- El alta de un negocio crea contra entrega; asegurarla es idempotente y nunca escribe al leer.
- Crear valida la config por tipo; un pago en línea exige una cuenta viva y la primera queda predeterminada.
- Tope por plan: contra entrega no cuenta, un tipo apagado sí, borrar libera cupo; dos altas con un cupo, entra una.
- Invariantes: el negocio nunca queda sin un tipo activo; contra entrega no se borra; no se pierde el predeterminado.
- Selección del agente: a lo sumo un pago en línea, una sola fila por agente, volver al valor por defecto.
- Aislamiento: un negocio no ve ni toca los tipos de otro.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

pytestmark = [
    pytest.mark.aislamiento,  # topes e invariantes por negocio (ADR-0220)
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

CUENTA_A = uuid.uuid4()
CUENTA_B = uuid.uuid4()
BANCO = {"entity": "Bancolombia", "accountNumber": "123-456-78"}


class _PasarelaDePrueba:
    """Capacidad mínima del registro: solo sabe qué cuentas están vivas (`cuenta_existe`, ADR-0190 §6)."""

    plugin_id = "pasarela_de_prueba"

    def methods(self) -> list[Any]:
        return []

    async def create_link(self, **_: Any) -> Any:  # pragma: no cover - no se usa aquí
        raise NotImplementedError

    async def cuenta_existe(self, cuenta_id: uuid.UUID) -> bool:
        return cuenta_id in (CUENTA_A, CUENTA_B)


@pytest.fixture(autouse=True)
def _pasarela() -> AsyncIterator[None]:
    from core.payments import payment_registry

    payment_registry.register(_PasarelaDePrueba.plugin_id, _PasarelaDePrueba())
    yield
    payment_registry.unregister(_PasarelaDePrueba.plugin_id)


async def _negocio(plan: str = "empresarial") -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = f"tp-{uuid.uuid4().hex[:8]}"
    tid, _ = await onboard_tenant(name=f"Tipos {slug}", slug=slug, sembrar_ejemplos=False, plan=plan, agentes_base=False)
    return tid


async def _sql(tid: uuid.UUID, sql: str, **params: Any) -> list[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            r = await session.execute(text(sql), params)
            return list(r.all()) if getattr(r, "returns_rows", False) else []


def _scope(tid: uuid.UUID):
    from core.shared.tenant import tenant_scope

    return tenant_scope(tid)


def _servicio():
    from core.payments import tipos_servicio

    return tipos_servicio


async def test_el_alta_crea_contra_entrega_y_asegurarla_es_idempotente() -> None:
    tid = await _negocio()
    async with _scope(tid):
        tipos = await _servicio().listar()
        assert [(t.kind, t.enabled, t.is_default) for t in tipos] == [("contra_entrega", True, False)]
        await _servicio().asegurar_contra_entrega()
        await _servicio().asegurar_contra_entrega()
        assert len(await _servicio().listar()) == 1


async def test_listar_no_escribe() -> None:
    """Un negocio sin la fila (anterior al backfill) la ve ausente: crear al leer es lo que ADR-0206 criticó."""
    tid = await _negocio()
    await _sql(tid, "update payment_types set deleted_at = now() where tenant_id = :t", t=tid)
    async with _scope(tid):
        assert await _servicio().listar() == []
        assert await _servicio().listar() == []
    assert (await _sql(tid, "select count(*) from payment_types where deleted_at is null"))[0][0] == 0


async def test_crear_transferencia_valida_su_config_y_cuenta_para_el_tope() -> None:
    from core.billing.metrics import count_metric

    tid = await _negocio()
    async with _scope(tid):
        creado = await _servicio().crear("transferencia", "Bancolombia", BANCO, instructions="  Envía el comprobante ")
        assert (creado.kind, creado.nombre, creado.instructions, creado.enabled) == (
            "transferencia", "Bancolombia", "Envía el comprobante", True,
        )
        assert creado.config["proof_required"] is True
        with pytest.raises(ValueError, match="entidad y el número"):
            await _servicio().crear("transferencia", "Sin número", {"entity": "Nequi"})
    assert int(await count_metric(tid, "tipos_de_pago")) == 1  # contra entrega no cuenta


async def test_pago_en_linea_exige_cuenta_viva_y_la_primera_es_la_predeterminada() -> None:
    tid = await _negocio()
    async with _scope(tid):
        with pytest.raises(ValueError, match="cuenta"):
            await _servicio().crear("pago_en_linea", "Wompi", {"cuenta_id": str(uuid.uuid4())})
        primera = await _servicio().crear("pago_en_linea", "Wompi principal", {"cuenta_id": str(CUENTA_A)})
        segunda = await _servicio().crear("pago_en_linea", "Wompi sucursal", {"cuenta_id": str(CUENTA_B)})
        assert (primera.is_default, segunda.is_default) == (True, False)
        with pytest.raises(ValueError, match="ya está registrada"):
            await _servicio().crear("pago_en_linea", "Repetida", {"cuenta_id": str(CUENTA_A)})


async def test_contra_entrega_no_se_crea_a_mano_ni_se_borra() -> None:
    tid = await _negocio()
    async with _scope(tid):
        with pytest.raises(ValueError, match="ya existe"):
            await _servicio().crear("contra_entrega", "Otra", {})
        (contra,) = await _servicio().listar()
        with pytest.raises(ValueError, match="no se borra"):
            await _servicio().borrar(contra.id)


async def test_tope_free_dos_tipos_apagados_cuentan_y_borrar_libera() -> None:
    from core.billing.enforcement import QuotaExceeded

    tid = await _negocio("free")
    async with _scope(tid):
        a = await _servicio().crear("transferencia", "A", BANCO)
        b = await _servicio().crear("transferencia", "B", {**BANCO, "accountNumber": "999"})
        with pytest.raises(QuotaExceeded) as e:
            await _servicio().crear("transferencia", "C", {**BANCO, "accountNumber": "000"})
        assert (e.value.metric, e.value.used, e.value.limit) == ("tipos_de_pago", 2, 2)
        await _servicio().actualizar(b.id, enabled=False)  # apagado sigue contando
        with pytest.raises(QuotaExceeded):
            await _servicio().crear("transferencia", "C", {**BANCO, "accountNumber": "000"})
        await _servicio().borrar(a.id)  # solo borrar libera el cupo
        await _servicio().crear("transferencia", "C", {**BANCO, "accountNumber": "000"})


async def test_dos_altas_con_un_solo_cupo_entra_una() -> None:
    from core.billing.enforcement import QuotaExceeded

    tid = await _negocio("free")

    async def alta(n: int) -> str:
        async with _scope(tid):
            try:
                await _servicio().crear("transferencia", f"T{n}", {**BANCO, "accountNumber": str(n)})
                return "ok"
            except QuotaExceeded:
                return "tope"

    async with _scope(tid):
        await _servicio().crear("transferencia", "Previa", BANCO)  # queda un cupo (free = 2)
    resultados = await asyncio.gather(alta(1), alta(2))
    assert sorted(resultados) == ["ok", "tope"]


async def test_el_negocio_no_queda_sin_un_tipo_activo() -> None:
    tid = await _negocio()
    async with _scope(tid):
        (contra,) = await _servicio().listar()
        with pytest.raises(ValueError, match="al menos un tipo de pago activo"):
            await _servicio().actualizar(contra.id, enabled=False)
        banco = await _servicio().crear("transferencia", "Banco", BANCO)
        await _servicio().actualizar(contra.id, enabled=False)  # ahora hay otro activo
        with pytest.raises(ValueError, match="al menos un tipo de pago activo"):
            await _servicio().actualizar(banco.id, enabled=False)
        with pytest.raises(ValueError, match="al menos un tipo de pago activo"):
            await _servicio().borrar(banco.id)


async def test_el_predeterminado_no_se_pierde_en_silencio() -> None:
    tid = await _negocio()
    async with _scope(tid):
        a = await _servicio().crear("pago_en_linea", "A", {"cuenta_id": str(CUENTA_A)})
        b = await _servicio().crear("pago_en_linea", "B", {"cuenta_id": str(CUENTA_B)})
        with pytest.raises(ValueError, match="predeterminada"):
            await _servicio().borrar(a.id)
        with pytest.raises(ValueError, match="predeterminada"):
            await _servicio().actualizar(a.id, enabled=False)
        await _servicio().predeterminar(b.id)
        por_id = {t.id: t for t in await _servicio().listar()}
        assert (por_id[a.id].is_default, por_id[b.id].is_default) == (False, True)
        await _servicio().borrar(a.id)  # ya no es el predeterminado: se puede
        with pytest.raises(ValueError, match="en línea"):
            await _servicio().predeterminar((await _servicio().listar())[0].id)  # contra entrega no puede serlo


async def test_seleccion_del_agente() -> None:
    from _tipos_de_pago import crear_agente

    tid = await _negocio()
    agente = await crear_agente(tid)
    async with _scope(tid):
        assert await _servicio().seleccion_de(agente) is None
        a = await _servicio().crear("pago_en_linea", "A", {"cuenta_id": str(CUENTA_A)})
        b = await _servicio().crear("pago_en_linea", "B", {"cuenta_id": str(CUENTA_B)})
        with pytest.raises(ValueError, match="un solo pago en línea"):
            await _servicio().guardar_seleccion(agente, [a.id, b.id])
        await _servicio().guardar_seleccion(agente, [b.id])
        await _servicio().guardar_seleccion(agente, [a.id])  # sigue siendo UNA fila por agente
        assert await _servicio().seleccion_de(agente) == [a.id]
        await _servicio().quitar_seleccion(agente)
        assert await _servicio().seleccion_de(agente) is None
    assert (await _sql(tid, "select count(*) from agent_payment_selection"))[0][0] == 1  # baja lógica, no borrado


async def test_un_negocio_no_ve_ni_toca_los_tipos_de_otro() -> None:
    a, b = await _negocio(), await _negocio()
    async with _scope(a):
        creado = await _servicio().crear("transferencia", "Solo de A", BANCO)
    async with _scope(b):
        assert [t.nombre for t in await _servicio().listar()] == ["Contra entrega"]
        with pytest.raises(LookupError):
            await _servicio().actualizar(creado.id, nombre="Ajeno")
        with pytest.raises(LookupError):
            await _servicio().borrar(creado.id)


async def test_la_migracion_puede_pasarse_del_tope_pero_un_alta_normal_no() -> None:
    from core.billing.enforcement import QuotaExceeded

    tid = await _negocio("free")
    async with _scope(tid):
        for n in range(3):  # free permite 2: la migración conserva lo que el negocio ya cobraba
            await _servicio().crear("transferencia", f"T{n}", {**BANCO, "accountNumber": str(n)}, respetar_tope=False)
        with pytest.raises(QuotaExceeded):
            await _servicio().crear("transferencia", "Nueva", {**BANCO, "accountNumber": "99"})


async def test_las_opciones_del_pedido_son_las_del_agente_y_las_del_negocio() -> None:
    """Adenda 2026-12-27 de ADR-0113: lo que el modelo ve como formas de pago sale de la elección del agente del turno. Dos
    agentes del mismo negocio y otro negocio, en simultáneo y con los mismos datos en la tarea, no se mezclan."""
    from types import SimpleNamespace

    from _tipos_de_pago import crear_agente
    from agentcore_contracts import Procedure

    from core.kernel.procedures import ejecucion, registro
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()
    await plugin_manager.ensure_process_activation()
    pedido = Procedure.model_validate_json(
        (Path(__file__).resolve().parents[2] / "packages/pack-commerce/procedures/tomar_pedido.json").read_text()
    )
    assert (r := registro.resolver("pack_commerce.metodo_de_pago", frozenset({"pack_commerce"}))) and r.candidatos
    tid, otro = await _negocio(), await _negocio()
    ana, beto, ajeno = await crear_agente(tid), await crear_agente(tid, "ventas_2"), await crear_agente(otro)
    async with _scope(tid):
        cuenta = await _servicio().crear("transferencia", "Banco", BANCO)
        efectivo = next(t for t in await _servicio().listar() if t.kind == "contra_entrega")
        await _servicio().guardar_seleccion(ana, [cuenta.id])
        await _servicio().guardar_seleccion(beto, [efectivo.id])

    async def _ve(negocio: uuid.UUID, agente: uuid.UUID) -> Any:
        foco = ejecucion._Foco(  # type: ignore[arg-type]
            fila=SimpleNamespace(owner_instance_id=None), tarea=SimpleNamespace(slots={}), proc=pedido, stage=pedido.stages[0]
        )
        async with _scope(negocio):
            opciones = await ejecucion.opciones_vigentes(
                foco, lambda: SimpleNamespace(agent_id=agente), frozenset({"pack_commerce"}), {}
            )
        return opciones.get("payment_method")

    for _ in range(2):
        assert await asyncio.gather(_ve(tid, ana), _ve(tid, beto), _ve(otro, ajeno)) == [
            ("transferencia",), ("efectivo_contraentrega",), ("efectivo_contraentrega",),
        ]
    # El turno siguiente, con los mismos datos en la tarea, ya ve el cambio del dueño.
    async with _scope(tid):
        await _servicio().guardar_seleccion(beto, [cuenta.id])
    assert await _ve(tid, beto) == ("transferencia",)
