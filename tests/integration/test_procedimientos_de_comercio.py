"""HU-AOS-07 · procedimientos de comercio contra el loop real, sin LLM.

Modelo guionado (`resolve_provider`), loop real (`process_conversation`, por el runner de journeys:
guarda el mensaje del cliente y la respuesta como el consumidor y el envío), tools reales de
pack-commerce, pagos de pack-payments con la pasarela simulada de los journeys y la base de
prueba. Gherkin de la HU:

- **Pedido con entrega:** a domicilio, sin dirección la tarea no pasa a confirmar; la dirección se confirma en
  el resumen del pedido (`tomar_pedido` 1.5.0). Las pruebas de la confirmación aparte corren con el 1.4.0
  congelado (`_con_la_direccion_aparte`): lo llevan los agentes publicados antes.
Los recorridos de plan (elegir, cotizar, inscribir, Free sin link, datos del negocio
vendedor) salieron de commerce con SPEC-43/HU-COM-17: ahora viven en `pack_subscriptions.contratar_plan` y los
cubre `test_procedimiento_contratar_plan`.

Cierre por pago (decisión del dueño 2026-10-11): con pago en línea la tarea espera en
`esperar_pago` hasta `order.paid` (webhook simulado real de pack-payments → outbox → despachador →
commerce marca el pedido pagado → `order.paid` → cierre), con pago rechazado, link vencido,
"ya pagué", dato bloqueado, aislamiento entre negocios y vencimiento de la espera.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import types
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

RAIZ = Path(__file__).resolve().parents[2]
if "journeys" not in sys.modules:
    _SPEC = importlib.util.spec_from_file_location("journeys", RAIZ / "evals" / "journeys.py")
    assert _SPEC and _SPEC.loader
    _modulo = importlib.util.module_from_spec(_SPEC)
    sys.modules["journeys"] = _modulo
    _SPEC.loader.exec_module(_modulo)
journeys = sys.modules["journeys"]

PEDIDO = "pack_commerce.tomar_pedido"
CHECKOUT = {
    "domicilio": ["full_name", "id_document", "address", "city", "phone"],
    "recoger_en_tienda": ["full_name", "phone"],
}


CATALOGO = {
    "pack": "pack_commerce",
    "category_paths": [["Comida"]],
    "products": [
        {"name": "Hamburguesa", "description": "Doble carne.", "category_path": ["Comida"],
         "variants": [{"sku": "HAM-1", "price": 25000, "stock": 500, "attributes": {}}]},
    ],
}


# ---------------------------------------------------------------- negocio y entorno


@pytest.fixture(scope="module")
async def negocio() -> AsyncIterator[tuple[uuid.UUID, Any]]:
    import pack_payments.payments as capacidad

    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope
    from core.tenants import deactivate_tenant, purge_tenant

    original = capacidad.build_provider
    await journeys._preparar_proceso()
    pagos = journeys.PagoSimulado(monto_minimo=150000)
    slug = f"aos07-{uuid.uuid4().hex[:8]}"
    tid = await journeys.preparar_negocio(
        {
            "nombre": "Comercio AOS07",
            "packs": ["pack_commerce", "pack_payments"],
            "plan": "premium",
            "config": {
                "pack_payments": {"public_key": "pub_test_aos07", "private_key": "prv_test_aos07",
                                  "events_secret": "test_events_aos07", "sandbox": True},
            },
            "catalogo": CATALOGO,
        },
        pagos,
        slug=slug,
    )
    async with tenant_scope(tid):
        await plugin_manager.save_config("pack_commerce", {"checkout_fields": CHECKOUT})
        from core.payments import tipos_servicio

        # El dueño registra su cuenta (ADR-0220): sin un tipo de transferencia, el agente no la ofrece.
        await tipos_servicio.crear("transferencia", "Bancolombia", {"entity": "Bancolombia", "accountNumber": "123-456"})
    await journeys.encender_runtime_v3(tid)  # todo turno corre sobre la release de su conexión (ADR-0191)
    yield tid, pagos
    capacidad.build_provider = original
    await deactivate_tenant(str(tid))
    await purge_tenant(str(tid), f"ELIMINAR {slug}")


async def _cliente(tid: uuid.UUID, pagos: Any, *, con_datos: bool = True) -> Any:
    """`con_datos`: ya compró antes, así que su perfil tiene lo que exige el pedido y no se le pide otra vez."""
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    customer_id, conversation_id = await journeys.nuevo_cliente(tid, "Ana")
    if con_datos:
        async with tenant_scope(tid), get_session() as s:
            await s.execute(
                text("update customers set contact_phone = '3001234567', attributes = coalesce(attributes, '{}') || "
                     "cast(:a as jsonb) where tenant_id = :t and id = :c"),
                {"t": tid, "c": customer_id, "a": '{"full_name": "Ana", "id_document": "1", "municipio": "Bogotá"}'},
            )
    return journeys.Contexto(tid, customer_id, conversation_id, pagos)


class _Guion:
    """Modelo guionado: un paso por llamada, texto o `(tool, args)`. Guarda las tools que vio en
    cada llamada y el resultado de la tool anterior."""

    provider_name = "fake"
    model = "fake"
    pricing_per_mtok = (0.0, 0.0)

    def __init__(self, pasos: list[Any]) -> None:
        self.pasos = list(pasos)
        self.tools: list[list[str]] = []
        self.resultados: list[str] = []
        self.avisos: list[str] = []

    def estimate_cost_usd(self, input_tokens: int, output_tokens: int) -> float:
        return 0.0

    async def generate(self, **kwargs: Any) -> Any:
        from core.llm.types import LLMToolCall

        self.tools.append(sorted(t.name for t in kwargs.get("tools") or []))
        mensajes = kwargs.get("messages") or []
        if mensajes and mensajes[-1].role == "tool":
            self.resultados.append(str(mensajes[-1].content))
        elif mensajes and str(mensajes[-1].content).startswith("[SISTEMA]"):
            self.avisos.append(str(mensajes[-1].content))
        paso = self.pasos.pop(0) if self.pasos else "Listo."
        if isinstance(paso, Exception):
            raise paso
        uso = types.SimpleNamespace(input_tokens=5, output_tokens=5)
        if isinstance(paso, tuple):
            nombre, args = paso
            return types.SimpleNamespace(
                content="", stop_reason="tool_use", model="fake", latency_ms=1, usage=uso,
                tool_calls=[LLMToolCall(id=f"call-{uuid.uuid4().hex[:6]}", name=nombre, arguments=dict(args))],
            )
        return types.SimpleNamespace(content=paso, stop_reason="end_turn", model="fake", latency_ms=1, usage=uso,
                                     tool_calls=[])


async def _turno(ctx: Any, monkeypatch: Any, mensaje: str, pasos: list[Any]) -> tuple[Any, _Guion]:
    guion = _Guion(pasos)
    monkeypatch.setattr("core.orchestrator.loop.resolve_provider", lambda *a, **k: guion)
    resultado = await journeys._turno(ctx, mensaje)
    return resultado, guion


async def _tarea(ctx: Any) -> Any:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(ctx.tenant_id):
        async with get_session() as s:
            return (await s.execute(text(
                "select id, procedure_id, stage, status, slots, pending_confirmation from conversation_tasks "
                "where tenant_id = :t and conversation_id = :c order by created_at desc limit 1"
            ), {"t": ctx.tenant_id, "c": ctx.conversation_id})).first()


def _valor(tarea: Any, dato: str) -> Any:
    return (tarea.slots.get(dato) or {}).get("value")


async def _filas(ctx: Any, sql: str, **params: Any) -> list[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(ctx.tenant_id):
        async with get_session() as s:
            return list((await s.execute(text(sql), {"t": ctx.tenant_id, **params})).all())


async def _auditoria(ctx: Any, accion: str) -> list[Any]:
    return await _filas(
        ctx,
        "select action, output from audit_log where tenant_id = :t and conversation_id = :c and actor = :a "
        "order by created_at",
        c=ctx.conversation_id, a=f"tool:{accion}",
    )


def _con_la_direccion_aparte(monkeypatch: Any) -> None:
    """El agente se publicó con `tomar_pedido` 1.4.0, que pide confirmar la dirección antes del resumen."""
    from agentcore_contracts import Procedure

    from core.kernel.procedures import registro
    from core.shared import release_vigente

    crudo = json.loads((RAIZ / "tests/fixtures/procedures_congeladas/tomar_pedido_1_4_0.json").read_text(encoding="utf-8"))
    viejo = Procedure.model_validate(crudo)
    del_agente, definicion = release_vigente.procedimientos_del_agente, registro.definicion
    monkeypatch.setattr(release_vigente, "procedimientos_del_agente", lambda: {**(del_agente() or {}), PEDIDO: viejo})
    monkeypatch.setattr(
        registro, "definicion",
        lambda pid, version, *a: viejo if (pid, version) == (viejo.id, viejo.version) else definicion(pid, version, *a),
    )


# ---------------------------------------------------------------- Gherkin


async def test_pedido_a_domicilio_se_confirma_una_sola_vez_con_la_direccion_en_el_resumen(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    _, guion = await _turno(ctx, monkeypatch, "Quiero dos hamburguesas a domicilio, pago por transferencia", [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
        ("actualizar_tarea", {"slots": {"delivery_method": "domicilio", "payment_method": "transferencia"}}),
        ("confirmar_cotizacion", {}),
        "¿A qué dirección te lo envío?",
    ])
    assert "no corresponde a la etapa" in guion.resultados[-1]
    assert (await _tarea(ctx)).stage == "entrega"

    resultado, guion = await _turno(ctx, monkeypatch, "Calle 1 # 2-3, en Bogotá", [
        ("actualizar_tarea", {"slots": {"address": "Calle 1 # 2-3", "municipality": "Bogotá"}}),
        ("confirmar_cotizacion", {}),
        "Te muestro el total.",
    ])
    assert resultado.confirmacion is not None and "¿Está bien este dato?" not in resultado.text
    assert "• Dirección: Calle 1 # 2-3" in resultado.text
    assert "Hamburguesa: 2" in resultado.text and "Total: $50.000" in resultado.text
    assert (await _tarea(ctx)).stage == "confirmar" and await _peticiones_de_direccion(ctx) == 0

    await _turno(ctx, monkeypatch, "Sí, confirmo", [
        ("confirmar_tarea", {}),
        ("confirmar_cotizacion", {}),
        ("crear_pedido", {"payment_method": "transferencia", "delivery_method": "domicilio",
                          "customer_data": {"full_name": "Ana"}}),
        "Listo.",
    ])
    tarea = await _tarea(ctx)
    assert tarea.status == "completed"
    pedido = await _filas(ctx, "select delivery_address, total from pack_commerce_orders where tenant_id = :t "
                               "and customer_id = :c", c=ctx.customer_id)
    assert [(f.delivery_address, float(f.total)) for f in pedido] == [("Calle 1 # 2-3", 50000)]


def _pago_en_el_comando(tools: list[Any]) -> list[str] | None:
    comando = next((t for t in tools if t.name == "actualizar_tarea"), None)
    return None if comando is None else comando.parameters["properties"]["slots"]["properties"]["payment_method"]["enum"]


async def test_solo_se_ofrecen_las_formas_de_pago_activas_y_la_etapa_nueva_llega_con_la_cotizacion(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Prueba del chat web (2026-12-27): con todo dicho en el primer mensaje, volvía a preguntar entrega y pago, y ofrecía
    formas de pago apagadas. El negocio tiene transferencia y contra entrega, sin pago en línea; después, solo contra entrega."""
    from core.payments import tipos_servicio
    from core.shared.tenant import tenant_scope

    tid, pagos = negocio
    pasos = [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
        "¿Cómo lo recibes y cómo pagas?",
    ]

    async def _pedir() -> tuple[list[Any], str, Any]:
        ctx = await _cliente(tid, pagos)
        vistas: list[Any] = []
        original = _Guion.generate

        async def _generar(self: Any, **kwargs: Any) -> Any:
            vistas.append(list(kwargs.get("tools") or []))
            return await original(self, **kwargs)

        with monkeypatch.context() as m:
            m.setattr(_Guion, "generate", _generar)
            _, guion = await _turno(ctx, m, "Dos hamburguesas para recoger, pago en efectivo", pasos)
        # Lo que se audita (y lo que ve el verificador) es el resultado de la acción, sin la tarjeta.
        assert all("state_card" not in (f.output or {}) for f in await _auditoria(ctx, "generar_cotizacion"))
        return vistas[-1], guion.resultados[-1], ctx

    async with tenant_scope(tid):
        transferencias = [t for t in await tipos_servicio.listar() if t.kind == "transferencia"]
        en_linea = [t for t in await tipos_servicio.listar() if t.kind == "pago_en_linea" and t.enabled]
    todas = ["pago_en_linea", "transferencia", "efectivo_contraentrega"]
    activas = [m for m in todas if m != "pago_en_linea" or en_linea]

    tools, cotizacion, _ = await _pedir()
    assert _pago_en_el_comando(tools) == activas
    assert '"state_card"' in cotizacion and "etapa 2/5 entrega" in cotizacion and "guárdalo primero" in cotizacion

    async with tenant_scope(tid):
        for t in [*transferencias, *en_linea]:
            await tipos_servicio.actualizar(t.id, enabled=False)
    try:
        tools, cotizacion, ctx = await _pedir()
        assert _pago_en_el_comando(tools) == ["efectivo_contraentrega"]
        assert "solo se puede" in cotizacion and "Efectivo contra entrega" in cotizacion
        assert "ransferencia" not in cotizacion and "en línea" not in cotizacion
        # El servidor valida igual que antes: un valor fuera de lo ofrecido no se guarda.
        _, guion = await _turno(ctx, monkeypatch, "Mejor por transferencia", [
            ("actualizar_tarea", {"slots": {"payment_method": "transferencia"}}), "Solo contra entrega.",
        ])
        assert "contra entrega" in guion.resultados[-1] and _valor(await _tarea(ctx), "payment_method") is None
    finally:
        async with tenant_scope(tid):
            for t in [*transferencias, *en_linea]:
                await tipos_servicio.actualizar(t.id, enabled=True)


async def test_los_datos_del_pedido_se_piden_antes_del_resumen(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Prueba del chat web (2026-12-22): el documento se pedía después del «sí». Ahora el resumen espera, sale con el
    documento y un solo «sí» cierra el pedido."""
    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    tid, pagos = negocio
    ctx = await _cliente(tid, pagos, con_datos=False)
    con_documento = {**CHECKOUT, "recoger_en_tienda": ["full_name", "id_document", "phone"]}
    async with tenant_scope(tid):
        await plugin_manager.save_config("pack_commerce", {"checkout_fields": con_documento})
    try:
        # El modelo no llama `confirmar_cotizacion`: el kernel tampoco saca el resumen por su cuenta.
        resultado, _ = await _turno(ctx, monkeypatch, "Dos hamburguesas para recoger, transferencia. Mi cel es 3001234567", [
            ("iniciar_procedimiento", {"procedure_id": PEDIDO}),
            ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
            ("actualizar_tarea", {"slots": {"delivery_method": "recoger_en_tienda", "payment_method": "transferencia",
                                            "phone": "3001234567"}}),
            "Te muestro el total.",
        ])
        assert resultado.confirmacion is None and (await _tarea(ctx)).stage == "confirmar"

        resultado, guion = await _turno(ctx, monkeypatch, "Dale", [("confirmar_cotizacion", {}), "¿Me das tu nombre y tu documento?"])
        assert '"missing_fields": ["full_name", "id_document"]' in guion.resultados[-1] and "documento" in guion.resultados[-1]
        assert resultado.confirmacion is None and (await _tarea(ctx)).pending_confirmation is None

        # Al dar el dato, el resumen sale aunque el modelo olvide llamar la acción.
        resultado, _ = await _turno(ctx, monkeypatch, "Ana Ruiz, 1000000002", [
            ("actualizar_tarea", {"slots": {"full_name": "Ana Ruiz", "id_document": "1000000002"}}), "Gracias.",
        ])
        assert resultado.confirmacion is not None
        assert "Documento: 1000000002" in resultado.text and "Total: $50.000" in resultado.text

        await _turno(ctx, monkeypatch, "Sí", [
            ("confirmar_cotizacion", {}),
            ("crear_pedido", {"payment_method": "transferencia", "delivery_method": "recoger_en_tienda",
                              "customer_data": {}}),
            "Listo.",
        ])
        assert (await _tarea(ctx)).status == "completed"
        pedido = await _filas(ctx, "select delivery_id_document from pack_commerce_orders where tenant_id = :t "
                                   "and customer_id = :c", c=ctx.customer_id)
        assert [f.delivery_id_document for f in pedido] == ["1000000002"]
    finally:
        async with tenant_scope(tid):
            await plugin_manager.save_config("pack_commerce", {"checkout_fields": CHECKOUT})


async def test_la_ciudad_dicha_con_la_direccion_se_guarda_sin_volver_a_preguntarla(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Regrabación del 2026-12-27: con «Calle 1 # 2-3, en Bogotá» todo quedaba como dirección y al cerrar se pedía la
    ciudad. El aviso de lo que falta pide guardar lo ya dicho; con eso el resumen sale en el mismo turno y la muestra."""
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos, con_datos=False)
    resultado, guion = await _turno(ctx, monkeypatch, "Dos hamburguesas a la Calle 1 # 2-3, en Bogotá. Transferencia. Ana Ruiz, "
                                "documento 1000000002, cel 3001234567", [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
        ("actualizar_tarea", {"slots": {"delivery_method": "domicilio", "payment_method": "transferencia",
                                        "address": "Calle 1 # 2-3, Bogotá", "full_name": "Ana Ruiz",
                                        "id_document": "1000000002", "phone": "3001234567"}}),
        ("confirmar_cotizacion", {}),
        ("actualizar_tarea", {"slots": {"municipality": "Bogotá"}}),
        ("confirmar_cotizacion", {}),
        "Te muestro el total.",
    ])
    aviso = next(r for r in guion.resultados if "missing_fields" in r)
    assert '"missing_fields": ["municipality"]' in aviso and "ya dijo alguno" in aviso
    assert "state_card" not in aviso  # la tarjeta diría «no le pidas datos»
    assert resultado.confirmacion is not None
    assert "Ciudad: Bogotá" in resultado.text and "Total: $50.000" in resultado.text


async def test_el_cierre_en_efectivo_dice_el_total_una_sola_vez(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Pedidos OC-0012 y OC-0013 del chat web (2026-12-30): debajo de la confirmación el modelo repetía número y total."""
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    await _turno(ctx, monkeypatch, "Dos hamburguesas para recoger, pago en efectivo", [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
        ("actualizar_tarea", {"slots": {"delivery_method": "recoger_en_tienda", "payment_method": "efectivo_contraentrega"}}),
        ("confirmar_cotizacion", {}),
        "Te muestro el total.",
    ])
    resultado, _ = await _turno(ctx, monkeypatch, "Sí, confirmo", [
        ("confirmar_tarea", {}),
        ("confirmar_cotizacion", {}),
        ("crear_pedido", {"payment_method": "efectivo_contraentrega", "delivery_method": "recoger_en_tienda",
                          "customer_data": {"full_name": "Ana"}}),
        "¡Listo! Tu pedido quedó confirmado.\n\nHamburguesa — 2 unidades\nTotal: $50.000\nPago: efectivo al recoger\n\nGracias.",
    ])
    assert (await _tarea(ctx)).status == "completed"
    confirmacion, resto = resultado.text.split("\n\n", 1)
    assert confirmacion.startswith("✅ Tu pedido ") and confirmacion.endswith("quedó confirmado. Total a pagar: $50.000.")
    assert resto == "Hamburguesa — 2 unidades\nPago: efectivo al recoger\n\nGracias."


def _datos_de_inicio(tools: list[Any]) -> Any:
    [iniciar] = [t for t in tools if t.name == "iniciar_procedimiento"]
    datos = iniciar.parameters["properties"].get("datos")
    return None if datos is None else {n: d["enum"] for n, d in datos["properties"].items()}


async def test_lo_dicho_antes_de_abrir_el_pedido_se_guarda_y_lo_demas_se_pide_de_una_vez(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Regrabación del 2026-12-28: con «a domicilio» en el primer mensaje la volvía a preguntar (4 de 4), y la ciudad se
    pedía después de confirmar la dirección (2 de 3)."""
    from core.payments import tipos_servicio
    from core.shared.tenant import tenant_scope

    tid, pagos = negocio
    ctx = await _cliente(tid, pagos, con_datos=False)
    vistas: list[Any] = []
    original = _Guion.generate

    async def _generar(self: Any, **kwargs: Any) -> Any:
        vistas.append(list(kwargs.get("tools") or []))
        return await original(self, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(_Guion, "generate", _generar)
        _, guion = await _turno(ctx, m, "Dos hamburguesas a domicilio, por favor", [
            ("iniciar_procedimiento", {"procedure_id": PEDIDO, "datos": {
                "delivery_method": "domicilio", "address": "inventada", "payment_method": "bitcoin"}}),
            ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
            "¿Me das los datos?",
        ])
    async with tenant_scope(tid):
        en_linea = any(t.kind == "pago_en_linea" and t.enabled for t in await tipos_servicio.listar())
    pagos_activos = [*(["pago_en_linea"] if en_linea else []), "transferencia", "efectivo_contraentrega"]
    ofrecidos = _datos_de_inicio(vistas[0])
    assert ofrecidos["payment_method"] == pagos_activos and set(ofrecidos) == {"delivery_method", "payment_method"}
    # Uno inválido no impide abrir el pedido ni pierde el bueno; lo que no se ofrece no se escribe.
    inicio, cotizacion = guion.resultados[0], guion.resultados[-1]
    assert '"ok": true' in inicio and "payment_method" in inicio and "El dato address no se guardó" in inicio
    tarea = await _tarea(ctx)
    assert tarea.stage == "entrega" and _valor(tarea, "delivery_method") == "domicilio"
    assert _valor(tarea, "address") is None and _valor(tarea, "payment_method") is None
    pide = cotizacion[cotizacion.index("Faltan estos datos") :]
    for dato in ("address", "payment_method", "full_name", "municipality"):
        assert f"se guarda como {dato}" in pide
    assert "se guarda como delivery_method" not in pide

    resultado, _ = await _turno(ctx, monkeypatch, "Calle 1 # 2-3, Bogotá. Transferencia. Ana Ruiz, 1000000002, 3001234567", [
        ("actualizar_tarea", {"slots": {
            "address": "Calle 1 # 2-3", "municipality": "Bogotá", "payment_method": "transferencia",
            "full_name": "Ana Ruiz", "id_document": "1000000002", "phone": "3001234567"}}),
        "Anotado.",
    ])
    # Nada quedó por preguntar: el resumen sale enseguida.
    assert resultado.confirmacion is not None and "Ciudad: Bogotá" in resultado.text


async def test_la_ciudad_dentro_de_la_direccion_se_avisa_al_guardar(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Adenda 2026-12-28 (c): el aviso sale en el resultado que guardó la dirección, también antes de cotizar."""
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos, con_datos=False)
    _, guion = await _turno(ctx, monkeypatch, "Dos hamburguesas a domicilio a la Calle 1 # 2-3, en Bogotá", [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO, "datos": {"delivery_method": "domicilio"}}),
        ("actualizar_tarea", {"slots": {"address": "Calle 1 # 2-3, Bogotá"}}),
        ("actualizar_tarea", {"slots": {"municipality": "Bogotá"}}),
        "¿Cómo vas a pagar?",
    ])
    inicio, direccion, ciudad = guion.resultados[-3:]
    assert "next_step" not in inicio and "next_step" not in ciudad
    aviso = json.loads(direccion)["next_step"]
    assert "Calle 1 # 2-3, Bogotá" in aviso and "municipality" in aviso
    assert _valor(await _tarea(ctx), "municipality") == "Bogotá"


async def test_si_da_solo_la_direccion_se_pide_el_resto_sin_confirmarla(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos, con_datos=False)
    resultado, guion = await _turno(ctx, monkeypatch, "Dos hamburguesas a domicilio, transferencia, Calle 1 # 2-3", [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO, "datos": {
            "delivery_method": "domicilio", "payment_method": "transferencia"}}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
        ("actualizar_tarea", {"slots": {"address": "Calle 1 # 2-3"}}),
        ("confirmar_cotizacion", {}),
        "¿Me das el resto?",
    ])
    assert "municipality" in guion.resultados[-1]
    assert resultado.confirmacion is None and resultado.text == "¿Me das el resto?"


async def _con_un_pedido_hecho(negocio, monkeypatch) -> Any:  # type: ignore[no-untyped-def]
    """Un pedido a domicilio terminado, de alguien que no aceptó guardar sus datos: su perfil sigue vacío."""
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos, con_datos=False)
    resultado, _ = await _turno(ctx, monkeypatch, "Una hamburguesa a domicilio, transferencia. Calle 1 # 2-3, Bogotá. Ana Ruiz, 1000000002, 3001234567", [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO, "datos": {
            "delivery_method": "domicilio", "payment_method": "transferencia"}}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 1}]}),
        ("actualizar_tarea", {"slots": {"address": "Calle 1 # 2-3", "municipality": "Bogotá", "full_name": "Ana Ruiz",
                                        "id_document": "1000000002", "phone": "3001234567"}}),
        "Anotado.",
    ])
    assert resultado.confirmacion is not None and "Ana Ruiz" in resultado.text
    _, guion = await _turno(ctx, monkeypatch, "Sí, confirmo", [
        ("confirmar_tarea", {}),
        ("confirmar_cotizacion", {}),
        ("crear_pedido", {"payment_method": "transferencia", "delivery_method": "domicilio", "customer_data": {}}),
        "Listo.",
    ])
    assert (await _tarea(ctx)).status == "completed", guion.resultados
    [perfil] = await _filas(ctx, "select attributes from customers where tenant_id = :t and id = :c", c=ctx.customer_id)
    assert not {"name", "full_name", "id_document"} & set(perfil.attributes or {})
    return ctx


def _siguiente(resultado: str) -> str:
    return str(json.loads(resultado).get("next_step") or "")


_OTRA = [
    ("iniciar_procedimiento", {"procedure_id": PEDIDO, "datos": {"delivery_method": "domicilio"}}),
    ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
]


async def test_el_segundo_pedido_no_vuelve_a_pedir_los_datos_del_primero(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Visto en test (2027-01-01): tras OC-0019 pidió otra vez los seis datos dados minutos antes."""
    ctx = await _con_un_pedido_hecho(negocio, monkeypatch)
    datos = {"address": "Calle 1 # 2-3", "municipality": "Bogotá", "full_name": "Ana Ruiz", "id_document": "1000000002",
             "phone": "3001234567"}
    _, guion = await _turno(ctx, monkeypatch, "Quiero otras dos hamburguesas a domicilio", [
        *_OTRA, ("actualizar_tarea", {"slots": datos}), "¿Cómo vas a pagar?",
    ])
    inicio, cotizacion, guardado = guion.resultados[-3:]
    assert not _siguiente(inicio) and not _siguiente(guardado)
    aviso = _siguiente(cotizacion)
    for nombre, valor in datos.items():
        assert f'({nombre}): "{valor}"' in aviso
    assert "payment_method" not in aviso  # la forma de pago se elige en cada pedido
    assert "anterior" not in json.dumps([f.output for f in await _auditoria(ctx, "generar_cotizacion")])

    # El resumen muestra todo, también la dirección, antes de cerrar.
    resultado, _ = await _turno(ctx, monkeypatch, "Transferencia", [
        ("actualizar_tarea", {"slots": {"payment_method": "transferencia"}}), "Anotado.",
    ])
    assert resultado.confirmacion is not None and "• Dirección: Calle 1 # 2-3" in resultado.text
    assert "Ana Ruiz" in resultado.text and "1000000002" in resultado.text and "Hamburguesa: 2" in resultado.text


async def test_lo_que_ya_guardo_no_se_repite_y_para_recoger_no_va_la_direccion(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    ctx = await _con_un_pedido_hecho(negocio, monkeypatch)
    _, guion = await _turno(ctx, monkeypatch, "Otra hamburguesa, la recojo y pago por transferencia", [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO, "datos": {
            "delivery_method": "recoger_en_tienda", "payment_method": "transferencia"}}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 1}]}),
        ("actualizar_tarea", {"slots": {"full_name": "Ana Ruiz"}}),
        ("consultar_inventario", {"query": "hamburguesa"}),
        "¿Algo más?",
    ])
    _, cotizacion, guardado, consulta = guion.resultados[-4:]
    aviso = _siguiente(cotizacion)
    assert "(full_name)" in aviso and "(phone)" in aviso and "(address)" not in aviso and "(municipality)" not in aviso
    assert not _siguiente(guardado) and not _siguiente(consulta)  # ya intentó guardar: no se insiste


async def test_si_elige_el_domicilio_despues_tambien_recibe_los_datos(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    ctx = await _con_un_pedido_hecho(negocio, monkeypatch)
    await _turno(ctx, monkeypatch, "Quiero otra hamburguesa", [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 1}]}), "¿Cómo la recibes y cómo pagas?",
    ])
    _, guion = await _turno(ctx, monkeypatch, "A domicilio, por transferencia", [
        ("actualizar_tarea", {"slots": {"delivery_method": "domicilio", "payment_method": "transferencia"}}), "Anotado.",
    ])
    aviso = _siguiente(guion.resultados[-1])
    assert "(address)" in aviso and "(full_name)" in aviso


@pytest.mark.parametrize("caso", [
    "primer_pedido", "otro_tramo", "pagado_en_este_tramo", "otra_conversacion", "otro_agente", "permiso_retirado", "memoria_borrada",
])
async def test_sin_un_pedido_en_este_tramo_se_piden_como_siempre(negocio, monkeypatch, caso) -> None:  # type: ignore[no-untyped-def]
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, pagos = negocio
    if caso == "primer_pedido":
        ctx = await _cliente(tid, pagos, con_datos=False)
    else:
        ctx = await _con_un_pedido_hecho(negocio, monkeypatch)
    if caso == "otro_tramo":
        async with tenant_scope(tid), get_session() as s:
            await s.execute(text("update messages set created_at = created_at - interval '2 days' where tenant_id = :t "
                                 "and conversation_id = :c"), {"t": tid, "c": ctx.conversation_id})
            await s.execute(text("update conversations set episode_started_at = episode_started_at - interval '2 days' "
                                 "where tenant_id = :t and id = :c"), {"t": tid, "c": ctx.conversation_id})
    if caso == "pagado_en_este_tramo":  # los datos son del tramo anterior; el pedido se cerró en este
        async with tenant_scope(tid), get_session() as s:
            await s.execute(text("update conversation_tasks set created_at = created_at - interval '2 days' where tenant_id = :t "
                                 "and conversation_id = :c"), {"t": tid, "c": ctx.conversation_id})
    if caso == "otra_conversacion":
        ctx = await _cliente(tid, pagos, con_datos=False)
    if caso == "otro_agente":
        async with tenant_scope(tid), get_session() as s:
            await s.execute(text("update conversation_tasks set owner_instance_id = null where tenant_id = :t "
                                 "and conversation_id = :c"), {"t": tid, "c": ctx.conversation_id})
    if caso == "permiso_retirado":
        from core import consentimiento

        async with tenant_scope(tid), get_session() as s:
            await consentimiento.registrar(s, tenant_id=tid, customer_id=ctx.customer_id, estado="revocado", version="v1",
                                           origen=consentimiento.ORIGEN_FICHA)
    if caso == "memoria_borrada":
        async with tenant_scope(tid), get_session() as s:
            await s.execute(text("update customers set memory_purged_at = now() where tenant_id = :t and id = :c"),
                            {"t": tid, "c": ctx.customer_id})
    _, guion = await _turno(ctx, monkeypatch, "Quiero dos hamburguesas a domicilio", [*_OTRA, "¿Me das los datos?"])
    assert not _siguiente(guion.resultados[-1]) and "se guarda como full_name" in guion.resultados[-1]


async def _esperando_la_direccion(negocio, monkeypatch) -> Any:  # type: ignore[no-untyped-def]
    _con_la_direccion_aparte(monkeypatch)
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos, con_datos=False)
    resultado, _ = await _turno(ctx, monkeypatch, "Dos hamburguesas a domicilio, transferencia, Calle 1 # 2-3 en Bogotá", [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO, "datos": {
            "delivery_method": "domicilio", "payment_method": "transferencia"}}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
        ("actualizar_tarea", {"slots": {"address": "Calle 1 # 2-3", "municipality": "Bogotá"}}),
        "Anotado.",
    ])
    assert resultado.confirmacion is not None and "Calle 1 # 2-3" in resultado.text
    return ctx


async def _peticiones_de_direccion(ctx: Any) -> int:
    filas = await _filas(
        ctx,
        "select e.data from task_events e join conversation_tasks t on t.id = e.task_id where t.tenant_id = :t "
        "and t.conversation_id = :c and e.type = 'confirmation_requested'",
        c=ctx.conversation_id,
    )
    return sum((f.data.get("target") or {}).get("name") == "address" for f in filas)


async def test_dar_otros_datos_en_vez_del_si_no_obliga_a_confirmar_dos_veces(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Visto en test (2026-12-28): el modelo repreguntaba la dirección con sus palabras y el «sí» no valía."""
    ctx = await _esperando_la_direccion(negocio, monkeypatch)
    resultado, _ = await _turno(ctx, monkeypatch, "Ana Gómez, documento 1020304050, celular 3001234567", [
        ("actualizar_tarea", {"slots": {"full_name": "Ana Gómez"}}),
        ("actualizar_tarea", {"slots": {"id_document": "1020304050", "phone": "3001234567"}}),
        "Solo falta que me confirmes la dirección. ¿Está correcta?",
    ])
    assert resultado.confirmacion is not None and "• Dirección: Calle 1 # 2-3" in resultado.text
    assert await _peticiones_de_direccion(ctx) == 2  # una por turno, no una por dato
    tarea = await _tarea(ctx)
    assert _valor(tarea, "full_name") == "Ana Gómez" and _valor(tarea, "phone") == "3001234567"

    resultado, _ = await _turno(ctx, monkeypatch, "si", [("confirmar_cotizacion", {}), "Te muestro el total."])
    assert (await _tarea(ctx)).stage == "confirmar"  # un solo «sí»
    assert "Total: $50.000" in resultado.text and await _peticiones_de_direccion(ctx) == 2


@pytest.mark.parametrize(("mensaje", "pasos"), [
    ("Gracias, ya te digo", []),
    ("No, está mal. Soy Ana Gómez", [("actualizar_tarea", {"slots": {"full_name": "Ana Gómez"}})]),
    ("Soy Ana Gómez, dime qué más tienen", [
        ("actualizar_tarea", {"slots": {"full_name": "Ana Gómez"}}), ("consultar_inventario", {"query": "hamburguesa"}),
    ]),
    ("Ya te había dicho que en Bogotá", [("actualizar_tarea", {"slots": {"municipality": "Bogotá"}})]),
])
async def test_la_respuesta_del_modelo_no_se_tapa_con_la_direccion(negocio, monkeypatch, mensaje, pasos) -> None:  # type: ignore[no-untyped-def]
    ctx = await _esperando_la_direccion(negocio, monkeypatch)
    resultado, _ = await _turno(ctx, monkeypatch, mensaje, [*pasos, "Con gusto te cuento."])
    assert resultado.confirmacion is None and "Con gusto te cuento" in resultado.text
    assert await _peticiones_de_direccion(ctx) == 1


_REPREGUNTA = "Se demora dos días.\n\nPara seguir falta la dirección: Calle 1 # 2-3. ¿Está correcta?"


@pytest.mark.parametrize(("mensaje", "pasos"), [
    ("¿Cuánto se demora?", [_REPREGUNTA, _REPREGUNTA]),
    ("Soy Ana Gómez. ¿Cuánto se demora?", [("actualizar_tarea", {"slots": {"full_name": "Ana Gómez"}}), _REPREGUNTA]),
    ("¿Cuánto se demora?", ["Se demora dos días.\n\n¿Confirmas el pedido con estos datos?"] * 2),
    ("Soy Ana Gómez. ¿Qué más tienen?", [
        ("actualizar_tarea", {"slots": {"full_name": "Ana Gómez"}}), ("consultar_inventario", {"query": "hamburguesa"}), _REPREGUNTA,
    ]),
])
async def test_si_ademas_pregunta_sale_la_respuesta_y_basta_un_si(negocio, monkeypatch, mensaje, pasos) -> None:  # type: ignore[no-untyped-def]
    """Visto en test (2026-12-29): Laura respondía y repreguntaba la dirección; el «sí» siguiente no valía."""
    ctx = await _esperando_la_direccion(negocio, monkeypatch)
    resultado, _ = await _turno(ctx, monkeypatch, mensaje, pasos)
    assert resultado.text.startswith("Se demora dos días.") and "¿Está correcta?" not in resultado.text
    assert "¿Confirmas" not in resultado.text and resultado.text.count("¿Está bien este dato?") == 1 and "• Dirección: Calle 1 # 2-3" in resultado.text
    assert await _peticiones_de_direccion(ctx) == 2

    await _turno(ctx, monkeypatch, "si", [("confirmar_cotizacion", {}), "Listo."])
    assert (await _tarea(ctx)).slots["address"]["confirmed"] and await _peticiones_de_direccion(ctx) == 2


async def test_dar_la_direccion_y_preguntar_no_pierde_la_respuesta(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    ctx = await _esperando_la_direccion(negocio, monkeypatch)
    resultado, _ = await _turno(ctx, monkeypatch, "Es la Calle 9 # 8-7. ¿Cuánto se demora?", [
        ("actualizar_tarea", {"slots": {"address": "Calle 9 # 8-7"}}), "Dos días. ¿Confirmas la dirección Calle 9 # 8-7?",
    ])
    assert resultado.text.startswith("Dos días.\n\n¿Está bien este dato?") and "• Dirección: Calle 9 # 8-7" in resultado.text


@pytest.mark.parametrize(("mensaje", "respuesta"), [
    ("Es la Calle 50. ¿Cuánto se demora?", "Dos días. ¿Confirmas la dirección Calle 50?"),
    ("¿Puede quedar en la calle 50 # 10-20?", "Claro, la enviamos a la calle 50 # 10-20."),
    ("¿Tienen más?", "Sí hay. ¿Quieres otra?"),
    ("No, está mal. ¿Cuál tienen?", "Tengo la Calle 1 # 2-3."),
    ("¿Puedo cambiarla?", "Claro. ¿Cuál es la nueva dirección?"),
])
async def test_con_otra_pregunta_o_una_negacion_sale_solo_la_respuesta(negocio, monkeypatch, mensaje, respuesta) -> None:  # type: ignore[no-untyped-def]
    ctx = await _esperando_la_direccion(negocio, monkeypatch)
    resultado, _ = await _turno(ctx, monkeypatch, mensaje, [respuesta, respuesta])
    assert resultado.text == respuesta and resultado.confirmacion is None and await _peticiones_de_direccion(ctx) == 1


_CORRECTOS = "Te anoto estos datos: Ana Gómez, 1020304050, 3001234567. ¿Me confirmas que están correctos?"


async def test_si_el_modelo_no_guarda_los_datos_se_le_avisa_y_basta_un_si(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Visto en test (2026-12-29, dos de dos): «Te anoto estos datos… ¿están correctos?» sin guardar nada."""
    ctx = await _esperando_la_direccion(negocio, monkeypatch)
    resultado, guion = await _turno(ctx, monkeypatch, "Ana Gómez, documento 1020304050, celular 3001234567", [
        _CORRECTOS,
        ("actualizar_tarea", {"slots": {"full_name": "Ana Gómez", "id_document": "1020304050", "phone": "3001234567"}}),
        "Guardados.",
    ])
    assert len(guion.avisos) == 1 and "(full_name)" in guion.avisos[0] and "(phone)" in guion.avisos[0]
    assert resultado.confirmacion is not None and "• Dirección: Calle 1 # 2-3" in resultado.text
    assert "correctos" not in resultado.text and _valor(await _tarea(ctx), "phone") == "3001234567"

    await _turno(ctx, monkeypatch, "si", [("confirmar_cotizacion", {}), "Te muestro el total."])
    assert (await _tarea(ctx)).stage == "confirmar" and await _peticiones_de_direccion(ctx) == 2


async def test_si_tras_el_aviso_no_guarda_sale_su_primera_respuesta(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    ctx = await _esperando_la_direccion(negocio, monkeypatch)
    resultado, guion = await _turno(ctx, monkeypatch, "Espera un momento", ["Claro, aquí te espero.", "No hay datos nuevos."])
    assert resultado.text == "Claro, aquí te espero." and len(guion.avisos) == 1 and not guion.pasos


async def test_si_falla_la_vuelta_del_aviso_sale_la_respuesta_que_ya_habia(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.shared.exceptions import LLMProviderError

    ctx = await _esperando_la_direccion(negocio, monkeypatch)
    for error in (LLMProviderError("caído"), TimeoutError(), ValueError("no es JSON")):
        resultado, _ = await _turno(ctx, monkeypatch, "Espera un momento", ["Claro, aquí te espero.", error])
        assert resultado.text == "Claro, aquí te espero." and not resultado.escalated


async def test_si_el_proveedor_falla_despues_de_guardar_no_se_pierde_el_turno(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.shared.exceptions import LLMProviderError

    ctx = await _esperando_la_direccion(negocio, monkeypatch)
    resultado, _ = await _turno(ctx, monkeypatch, "Ana Gómez", [
        _CORRECTOS, ("actualizar_tarea", {"slots": {"full_name": "Ana Gómez"}}), LLMProviderError("caído"),
    ])
    assert not resultado.escalated and "• Dirección: Calle 1 # 2-3" in resultado.text
    assert _valor(await _tarea(ctx), "full_name") == "Ana Gómez"


async def test_la_respuesta_recuperada_pasa_por_el_verificador_y_se_cobra_una_vez(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(_Guion, "estimate_cost_usd", lambda self, i, o: 0.001)
    cobrado: list[int] = []
    from core.orchestrator import loop

    original = loop._write_usage_ledger

    async def _ledger(conv: Any, spec: Any, usage: Any, span: Any) -> None:
        cobrado.append(usage.input_tokens)
        await original(conv, spec, usage, span)

    monkeypatch.setattr(loop, "_write_usage_ledger", _ledger)
    ctx = await _esperando_la_direccion(negocio, monkeypatch)
    cobrado.clear()
    resultado, _ = await _turno(ctx, monkeypatch, "Espera un momento", ["Claro, aquí te espero.", "Nada nuevo."])
    assert resultado.text == "Claro, aquí te espero." and cobrado == [10]  # dos llamadas de 5
    resultado, guion = await _turno(ctx, monkeypatch, "Espera un momento", [
        "Te queda en $999.999.", "Nada nuevo.", "Claro, te espero.",
    ])
    assert "999" not in resultado.text and not guion.pasos


async def test_dato_con_pregunta_se_guarda_y_se_responde(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    ctx = await _esperando_la_direccion(negocio, monkeypatch)
    resultado, guion = await _turno(ctx, monkeypatch, "Soy Ana Gómez. ¿Cuánto se demora?", [
        "Gracias por el dato.", ("actualizar_tarea", {"slots": {"full_name": "Ana Gómez"}}), "No tengo el tiempo exacto.",
    ])
    assert len(guion.avisos) == 1 and resultado.text.startswith("No tengo el tiempo exacto.\n\n¿Está bien este dato?")
    assert _valor(await _tarea(ctx), "full_name") == "Ana Gómez"


async def test_con_los_datos_completos_o_un_si_no_hay_vuelta_de_mas(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    ctx = await _esperando_la_direccion(negocio, monkeypatch)
    _, guion = await _turno(ctx, monkeypatch, "Ana Gómez, documento 1020304050, celular 3001234567", [
        ("actualizar_tarea", {"slots": {"full_name": "Ana Gómez", "id_document": "1020304050", "phone": "3001234567"}}),
        "Guardados.",
    ])
    assert guion.avisos == []
    _, guion = await _turno(ctx, monkeypatch, "Espera un momento", ["Claro."])
    assert guion.avisos == []
    _, guion = await _turno(ctx, monkeypatch, "sí", ["Listo."])
    assert guion.avisos == []


_RESUMEN_COPIADO = (
    "Vamos con ese pedido.\n\nAntes de seguir, revisa que todo esté bien:\n\n• Hamburguesa: 2\n• Entrega: A domicilio\n\n"
    "Si todo está bien, responde «Sí, confirmo»; si algo no, escríbeme qué cambiar."
)


async def test_si_copia_el_resumen_sin_abrir_el_pedido_lo_abre_en_el_mismo_turno(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Visto en test (2027-01-01, OC-0018): el resumen lo escribió el modelo y el primer «Sí, confirmo» no confirmaba nada."""
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    resultado, guion = await _turno(ctx, monkeypatch, "Otras dos hamburguesas a domicilio, a la Calle 1 # 2-3 en Bogotá, por transferencia", [
        _RESUMEN_COPIADO,
        ("iniciar_procedimiento", {"procedure_id": PEDIDO}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
        ("actualizar_tarea", {"slots": {"delivery_method": "domicilio", "payment_method": "transferencia",
                                        "address": "Calle 1 # 2-3", "municipality": "Bogotá"}}),
        "Listo.",
    ])
    assert len(guion.avisos) == 1 and PEDIDO in guion.avisos[0] and not guion.pasos
    assert resultado.confirmacion is not None and "• Dirección: Calle 1 # 2-3" in resultado.text
    assert "Vamos con ese pedido" not in resultado.text and (await _tarea(ctx)).stage == "confirmar"


async def test_si_copia_el_resumen_despues_de_consultar_tambien_se_le_avisa(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    resultado, guion = await _turno(ctx, monkeypatch, "¿Qué hamburguesas tienen?", [
        ("consultar_inventario", {"query": "hamburguesa"}), _RESUMEN_COPIADO, "Tenemos la hamburguesa de doble carne.",
    ])
    assert len(guion.avisos) == 1 and resultado.text == "Tenemos la hamburguesa de doble carne."
    assert await _tarea(ctx) is None


async def test_si_insiste_con_la_copia_o_falla_el_aviso_el_turno_no_se_pierde(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.shared.exceptions import LLMProviderError

    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    for segunda in (_RESUMEN_COPIADO, "", LLMProviderError("caído"), TimeoutError()):
        resultado, guion = await _turno(ctx, monkeypatch, "Otras dos hamburguesas", [_RESUMEN_COPIADO, segunda])
        assert len(guion.avisos) == 1 and not guion.pasos and not resultado.escalated
        assert resultado.text.startswith("Vamos con ese pedido.")


async def test_el_aviso_por_la_copia_no_termina_en_una_persona(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """En la última vuelta no se avisa: si el modelo volviera a consultar, se agotaría el tope y escalaría."""
    import dataclasses

    from core.agents.turno import AgenteDelTurno

    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    original = AgenteDelTurno.policies.fget
    monkeypatch.setattr(
        AgenteDelTurno, "policies", property(lambda self: dataclasses.replace(original(self), maxToolCallsPerTurn=2))
    )
    consulta = ("consultar_inventario", {"query": "hamburguesa"})
    resultado, guion = await _turno(ctx, monkeypatch, "¿Qué tienen?", [consulta, _RESUMEN_COPIADO, consulta, "Hay."])
    assert guion.avisos == [] and not resultado.escalated and resultado.text.startswith("Vamos con ese pedido.")


async def test_si_el_mensaje_del_kernel_no_sale_el_si_no_confirma(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.kernel.procedures.ejecucion import ContextoMotor

    ctx = await _esperando_la_direccion(negocio, monkeypatch)

    def _falla(*_: Any, **__: Any) -> None:
        raise RuntimeError("sin resumen")

    with monkeypatch.context() as fallo:
        fallo.setattr(ContextoMotor, "_datos_a_confirmar", _falla)
        resultado, _ = await _turno(ctx, monkeypatch, "Ana Gómez", [
            ("actualizar_tarea", {"slots": {"full_name": "Ana Gómez"}}), "¿Está correcta?",
        ])
        assert "Calle 1 # 2-3" not in resultado.text
        resultado, _ = await _turno(ctx, monkeypatch, "¿Cuánto se demora?", ["Dos días.", "Dos días."])
        assert resultado.text == "Dos días."  # la respuesta no se pierde
    resultado, _ = await _turno(ctx, monkeypatch, "sí", ["Listo."])
    assert (await _tarea(ctx)).stage == "entrega" and "• Dirección: Calle 1 # 2-3" in resultado.text
    await _turno(ctx, monkeypatch, "sí", ["Listo."])
    assert (await _tarea(ctx)).stage == "confirmar"


async def test_corregir_la_direccion_pide_confirmar_la_nueva_una_vez(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    ctx = await _esperando_la_direccion(negocio, monkeypatch)
    resultado, _ = await _turno(ctx, monkeypatch, "Mejor a la Calle 9 # 8-7", [
        ("actualizar_tarea", {"slots": {"address": "Calle 9 # 8-7"}}), "Cambiada.",
    ])
    assert resultado.confirmacion is not None and "Calle 9 # 8-7" in resultado.text
    assert "Calle 1 # 2-3" not in resultado.text and await _peticiones_de_direccion(ctx) == 2


async def test_si_pasa_a_recoger_no_se_vuelve_a_pedir_la_direccion(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    ctx = await _esperando_la_direccion(negocio, monkeypatch)
    resultado, _ = await _turno(ctx, monkeypatch, "Mejor lo recojo yo, soy Ana Gómez", [
        ("actualizar_tarea", {"slots": {"delivery_method": "recoger", "full_name": "Ana Gómez"}}), "Listo, para recoger.",
    ])
    assert "¿Está bien este dato?" not in resultado.text and await _peticiones_de_direccion(ctx) == 1


async def _domicilio_hasta_el_resumen(negocio, monkeypatch) -> Any:  # type: ignore[no-untyped-def]
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    resultado, _ = await _turno(ctx, monkeypatch, "Dos hamburguesas a domicilio, transferencia, Calle 1 # 2-3 en Bogotá", [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO, "datos": {
            "delivery_method": "domicilio", "payment_method": "transferencia"}}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
        ("actualizar_tarea", {"slots": {"address": "Calle 1 # 2-3", "municipality": "Bogotá"}}),
        "Anotado.",
    ])
    assert resultado.confirmacion is not None and "• Dirección: Calle 1 # 2-3" in resultado.text
    return ctx


_CREAR = ("crear_pedido", {"payment_method": "transferencia", "delivery_method": "domicilio", "customer_data": {"full_name": "Ana"}})


async def test_corregir_la_direccion_del_resumen_saca_otro_resumen(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """El cliente confirma siempre la dirección que vio: la corrección no cierra el pedido, aunque diga «sí» en el mismo mensaje."""
    ctx = await _domicilio_hasta_el_resumen(negocio, monkeypatch)
    resultado, _ = await _turno(ctx, monkeypatch, "Sí, pero mándalo a la Calle 9 # 8-7", [
        ("actualizar_tarea", {"slots": {"address": "Calle 9 # 8-7"}}), ("confirmar_cotizacion", {}), _CREAR, "Cambiada.",
    ])
    assert resultado.confirmacion is not None and "• Dirección: Calle 9 # 8-7" in resultado.text
    assert "Calle 1 # 2-3" not in resultado.text and "Total: $50.000" in resultado.text
    assert (await _tarea(ctx)).stage == "confirmar"
    await _turno(ctx, monkeypatch, "Sí", [("confirmar_cotizacion", {}), _CREAR, "Listo."])
    assert [f.delivery_address for f in await _pedidos(ctx)] == ["Calle 9 # 8-7"]


async def _pedidos(ctx: Any) -> list[Any]:
    return list(await _filas(ctx, "select delivery_address from pack_commerce_orders where tenant_id = :t and customer_id = :c",
                             c=ctx.customer_id))


@pytest.mark.parametrize(("mensaje", "cambio", "linea", "direccion"), [
    ("Mejor mándalo a la Calle 9 # 8-7", {"address": "Calle 9 # 8-7"}, "• Dirección: Calle 9 # 8-7", "Calle 9 # 8-7"),
    ("Perdón, la ciudad es Medellín", {"municipality": "Medellín"}, "• Ciudad: Medellín", "Calle 1 # 2-3"),
])
async def test_cambiar_un_dato_ya_confirmado_el_resumen_saca_otro_resumen(  # type: ignore[no-untyped-def]
    negocio, monkeypatch, mensaje, cambio, linea, direccion
) -> None:
    """Entre el «sí» y crear el pedido: nada sale a una dirección que el cliente no vio en el resumen."""
    ctx = await _domicilio_hasta_el_resumen(negocio, monkeypatch)
    await _turno(ctx, monkeypatch, "Sí", [("confirmar_cotizacion", {}), "Un momento."])
    assert (await _tarea(ctx)).stage == "pagar"
    resultado, _ = await _turno(ctx, monkeypatch, mensaje, [("actualizar_tarea", {"slots": cambio}), _CREAR, "Cambiado."])
    assert await _pedidos(ctx) == [] and (await _tarea(ctx)).stage == "confirmar"
    assert resultado.confirmacion is not None and linea in resultado.text
    await _turno(ctx, monkeypatch, "Sí", [("confirmar_cotizacion", {}), _CREAR, "Listo."])
    assert [f.delivery_address for f in await _pedidos(ctx)] == [direccion]


async def test_cambiar_el_pago_ya_confirmado_el_resumen_no_crea_el_pedido(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Dado antes de cotizar, cambiarlo también invalida la cotización: se vuelve a `armar`, como siempre."""
    ctx = await _domicilio_hasta_el_resumen(negocio, monkeypatch)
    await _turno(ctx, monkeypatch, "Sí", [("confirmar_cotizacion", {}), "Un momento."])
    crear = (_CREAR[0], {**_CREAR[1], "payment_method": "efectivo_contraentrega"})
    await _turno(ctx, monkeypatch, "Mejor pago en efectivo", [
        ("actualizar_tarea", {"slots": {"payment_method": "efectivo_contraentrega"}}), crear, "Cambiado.",
    ])
    assert await _pedidos(ctx) == [] and (await _tarea(ctx)).stage == "armar"


async def test_repetir_la_direccion_y_luego_cambiarla_tambien_saca_otro_resumen(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    ctx = await _domicilio_hasta_el_resumen(negocio, monkeypatch)
    await _turno(ctx, monkeypatch, "Sí", [
        ("confirmar_cotizacion", {}), ("actualizar_tarea", {"slots": {"address": "Calle 1 # 2-3"}}), "Un momento.",
    ])
    assert (await _tarea(ctx)).stage == "pagar"
    resultado, _ = await _turno(ctx, monkeypatch, "Mejor mándalo a la Calle 9 # 8-7", [
        ("actualizar_tarea", {"slots": {"address": "Calle 9 # 8-7"}}), _CREAR, "Cambiada.",
    ])
    assert await _pedidos(ctx) == [] and (await _tarea(ctx)).stage == "confirmar"
    assert resultado.confirmacion is not None and "• Dirección: Calle 9 # 8-7" in resultado.text


@pytest.mark.parametrize("datos", [
    {"address": "Calle 1 # 2-3", "municipality": "Bogotá"},  # lo mismo otra vez
    {"email": "ana@example.com"},  # un dato opcional que no estaba
])
async def test_repetir_o_agregar_un_dato_no_vuelve_a_pedir_el_si(negocio, monkeypatch, datos) -> None:  # type: ignore[no-untyped-def]
    ctx = await _domicilio_hasta_el_resumen(negocio, monkeypatch)
    await _turno(ctx, monkeypatch, "Sí", [("confirmar_cotizacion", {}), "Un momento."])
    await _turno(ctx, monkeypatch, "Calle 1 # 2-3, Bogotá. ana@example.com", [
        ("actualizar_tarea", {"slots": datos}), _CREAR, "Listo.",
    ])
    assert [f.delivery_address for f in await _pedidos(ctx)] == ["Calle 1 # 2-3"]


async def test_un_procedimiento_congelado_sin_esos_datos_sigue_como_antes() -> None:
    """Una release con `tomar_pedido` 1.2.0 no puede guardar el documento: pedirlo antes sería un bucle."""
    from pack_commerce.procedimientos import datos_que_faltan

    ctx = types.SimpleNamespace(agent_id=None, customer_id=uuid.uuid4(), conversation_id=uuid.uuid4())
    viejos = frozenset({"delivery_method", "payment_method"})
    from core.shared.tenant import tenant_scope

    async with tenant_scope(uuid.uuid4()):
        assert await datos_que_faltan({}, ctx, {"delivery_method": "recoger_en_tienda"}, viejos) is None  # type: ignore[arg-type]
        nuevos = viejos | {"id_document"}
        assert await datos_que_faltan({}, ctx, {"delivery_method": "recoger_en_tienda"}, nuevos) is not None  # type: ignore[arg-type]


async def _hasta_el_resumen(ctx: Any, monkeypatch: Any) -> Any:
    resultado, _ = await _turno(ctx, monkeypatch, "Dos hamburguesas para recoger, pago por transferencia", [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
        ("actualizar_tarea", {"slots": {"delivery_method": "recoger_en_tienda", "payment_method": "transferencia"}}),
        ("confirmar_cotizacion", {}),
        "Te muestro el total.",
    ])
    assert resultado.confirmacion is not None and "Total: $50.000" in resultado.text
    return resultado


async def test_un_si_a_secas_al_resumen_confirma_el_pedido(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Adenda 2026-12-22 de ADR-0113: el «sí» contesta el resumen; el modelo no tiene que llamar `confirmar_tarea`."""
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    await _hasta_el_resumen(ctx, monkeypatch)
    resultado, _ = await _turno(ctx, monkeypatch, "Sí", [("confirmar_cotizacion", {}), "Sigo con tu pedido."])
    assert (await _tarea(ctx)).stage == "pagar"
    assert "revisa que todo esté bien" not in resultado.text


async def test_un_si_que_no_contesta_el_resumen_no_confirma(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Con otro turno en el medio, el «sí» contesta otra cosa: se vuelve a pedir y nada se ejecuta."""
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    await _hasta_el_resumen(ctx, monkeypatch)
    await _turno(ctx, monkeypatch, "¿Abren los domingos?", ["Sí, abrimos. ¿Te sirve?"])
    resultado, _ = await _turno(ctx, monkeypatch, "Sí", [("confirmar_cotizacion", {}), "Listo."])
    assert (await _tarea(ctx)).stage == "confirmar"
    assert "revisa que todo esté bien" in resultado.text


@pytest.mark.parametrize("caso", ["escrito_antes", "en_cola", "otra_salida_fallida", "directo"])
async def test_el_si_tiene_que_ser_posterior_al_resumen_ya_enviado(negocio, caso) -> None:  # type: ignore[no-untyped-def]
    """Revisión de seguridad 2026-12-22: una ráfaga «sí» + «gracias» con el «sí» anterior al resumen, un resumen
    que sigue en cola o un pedazo que falló no cuentan como respuesta directa."""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from core.db.models import Message
    from core.db.session import get_session
    from core.kernel.procedures.ejecucion import _mensaje_contestado_por_el_turno
    from core.shared.tenant import tenant_scope

    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    t0 = datetime.now(UTC)
    filas = [("outbound", "queued" if caso == "en_cola" else "sent", "Resumen", 2)]
    if caso == "escrito_antes":
        filas = [("inbound", "delivered", "sí", 1), *filas, ("inbound", "delivered", "gracias", 3)]
    else:
        filas.append(("inbound", "delivered", "sí, gracias", 4))
    if caso == "otra_salida_fallida":
        filas.append(("outbound", "failed", "Documentos", 3))
    async with tenant_scope(tid), get_session() as s:
        for direccion, estado, contenido, segundos in filas:
            s.add(Message(tenant_id=tid, conversation_id=ctx.conversation_id, direction=direccion, status=estado,
                          sender_type="customer" if direccion == "inbound" else "agent",
                          content=contenido, created_at=t0 + timedelta(seconds=segundos)))
        await s.flush()
        eco = await _mensaje_contestado_por_el_turno(
            s, tid, ctx.conversation_id, SimpleNamespace(created_at=t0), "sí\ngracias"  # type: ignore[arg-type]
        )
    assert eco == ("Resumen" if caso == "directo" else "")


async def test_ok_a_secas_al_resumen_no_confirma(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    await _hasta_el_resumen(ctx, monkeypatch)
    await _turno(ctx, monkeypatch, "ok", [("confirmar_tarea", {}), "¿Me confirmas?"])
    assert (await _tarea(ctx)).stage == "confirmar"


async def test_una_direccion_sin_confirmar_atascada_se_desatasca(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """El caso de test del 2026-10-12 (adenda de ADR-0113), ahora con la dirección de `tomar_pedido`
    (desde `contratar_plan` 1.2.0 el correo se confirma en el resumen único): con el código de antes
    la etapa queda con todo, sin confirmar y sin nada pendiente; el turno siguiente lo pide con el
    mensaje del kernel y un "sí" a ese mensaje lo confirma."""
    from core.kernel.procedures.ejecucion import ContextoMotor

    _con_la_direccion_aparte(monkeypatch)
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)

    async def _nada(*_: Any, **__: Any) -> None:
        return None

    with monkeypatch.context() as antes:
        antes.setattr(ContextoMotor, "_pedir_dato_debido", _nada)
        antes.setattr(ContextoMotor, "al_empezar_turno", _nada)
        await _turno(ctx, monkeypatch, "Quiero dos hamburguesas a domicilio, pago por transferencia", [
            ("iniciar_procedimiento", {"procedure_id": PEDIDO}),
            ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
            ("actualizar_tarea", {"slots": {"delivery_method": "domicilio", "payment_method": "transferencia"}}),
            "¿A qué dirección te lo envío?",
        ])
        resultado, _ = await _turno(ctx, monkeypatch, "Calle 1 # 2-3", [
            ("actualizar_tarea", {"slots": {"address": "Calle 1 # 2-3"}}),
            "Anotado.",
        ])
        assert resultado.confirmacion is None
    tarea = await _tarea(ctx)
    assert tarea.stage == "entrega" and tarea.pending_confirmation is None

    resultado, _ = await _turno(ctx, monkeypatch, "¿y entonces?", ["Estoy revisando."])
    assert resultado.confirmacion is not None and "• Dirección: Calle 1 # 2-3" in resultado.text
    assert "responde «sí»" in resultado.text

    await _turno(ctx, monkeypatch, "sí", [("confirmar_cotizacion", {}), "Te muestro el total."])
    tarea = await _tarea(ctx)
    assert tarea.stage == "confirmar" and (tarea.slots.get("address") or {}).get("confirmed") is True


async def test_las_frases_de_los_procedimientos_se_verifican_con_el_motor(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """"Quedó registrado tu pedido" solo lo declara `tomar_pedido` (las `COMPLETION_CLAIMS` de
    commerce no lo atrapan): con el motor, sin `crear_pedido`, el verificador lo rechaza."""
    tid, pagos = negocio
    afirma, corrige = "Listo, quedó registrado tu pedido.", "Te ayudo a terminar tu compra."
    ctx = await _cliente(tid, pagos)
    resultado, _ = await _turno(ctx, monkeypatch, "¿Ya está?", [afirma, corrige])
    assert resultado.text == corrige


# ---------------------------------------------------------------- cierre por pago (dueño, 2026-10-11)


async def _hasta_el_link(ctx: Any, monkeypatch: Any) -> Any:
    """Seis hamburguesas para recoger con pago en línea hasta mandar el link: la tarea queda esperando el pago."""
    await _turno(ctx, monkeypatch, "Seis hamburguesas para recoger, pago en línea", [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 6}]}),
        ("actualizar_tarea", {"slots": {"delivery_method": "recoger_en_tienda", "payment_method": "pago_en_linea"}}),
        ("confirmar_cotizacion", {}),
        "Te muestro el total.",
    ])
    await _turno(ctx, monkeypatch, "Sí, confirmo", [
        ("confirmar_tarea", {}),
        ("confirmar_cotizacion", {}),
        ("crear_pedido", {"payment_method": "pago_en_linea", "delivery_method": "recoger_en_tienda",
                          "customer_data": {"full_name": "Ana", "phone": "3001"}}),
        ("confirmar_pago_pedido", {}),
        "Listo, ya puedes pagar.",
    ])
    tarea = await _tarea(ctx)
    assert (tarea.stage, tarea.status) == ("esperar_pago", "active")
    [pedido] = await _filas(ctx, "select id, public_order_number, payment_status, total from pack_commerce_orders "
                                 "where tenant_id = :t and customer_id = :c", c=ctx.customer_id)
    assert _valor(tarea, "order_id") == str(pedido.id)
    return pedido


async def _webhook(tid: uuid.UUID, reference: str, estado: str, monto: float, provider_reference: str | None = None) -> None:
    """El webhook verificado de la pasarela, por el camino real de pack-payments (transacción y outbox)."""
    from pack_payments.module import _apply_webhook_event
    from pack_payments.providers.base import WebhookEvent

    from core.shared.tenant import tenant_scope

    evento = WebhookEvent(reference=reference, provider_reference=provider_reference or f"sim-{reference}",
                          status=estado, raw={"simulado": True}, amount=monto)
    async with tenant_scope(tid):
        # El webhook llega por la URL de la cuenta con la que se creó el link (ADR-0190 §6): el evento lleva esa cuenta.
        from sqlalchemy import text as _t

        from core.db.session import get_session

        async with get_session() as s:
            fila = (await s.execute(_t("select cuenta_id from pack_payments_transactions where provider_reference = :p"),
                                    {"p": evento.provider_reference})).first()
        cuenta = fila.cuenta_id if fila is not None else None
        assert await _apply_webhook_event(evento, {"simulado": True}, "simulado", cuenta_id=cuenta) is not None


async def _despachar(tid: uuid.UUID) -> None:
    """Entrega el outbox del negocio como el worker (`entregar_evento`), en varias rondas."""
    ctx = journeys.Contexto(tid, uuid.uuid4(), uuid.uuid4(), None)
    await journeys.paso_outbox(ctx, {"outbox": True, "rondas": 5}, [])


async def _eventos(ctx: Any, topic: str) -> list[Any]:
    return await _filas(ctx, "select payload, status from domain_events where tenant_id = :t and topic = :p",
                        p=topic)


async def _mi_order_paid(ctx: Any, order_id: Any) -> list[Any]:
    return [e for e in await _eventos(ctx, "order.paid") if e.payload.get("order_id") == str(order_id)]


async def test_el_pago_confirmado_por_el_webhook_cierra_la_tarea(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    tid, pagos = negocio
    monkeypatch.setattr("core.provisioning.vendedores.vendedores_configurados", lambda: frozenset())
    ctx = await _cliente(tid, pagos)
    pedido = await _hasta_el_link(ctx, monkeypatch)

    # Mientras espera: solo las acciones de la espera (más las del core y los comandos); el pedido ya
    # existe, así que el método de pago no se puede cambiar (sería un segundo pedido).
    _, guion = await _turno(ctx, monkeypatch, "¿Ya quedó mi pago? Mejor lo pago por transferencia", [
        ("verificar_pago_pedido", {}),
        ("actualizar_tarea", {"slots": {"payment_method": "transferencia"}}),
        ("crear_pedido", {"payment_method": "transferencia", "customer_data": {}}),
        "Todavía no veo tu pago.",
    ])
    ofrecidas = set(guion.tools[0])
    assert {"verificar_pago_pedido", "confirmar_pago_pedido", "consultar_inventario"} <= ofrecidas
    assert not ofrecidas & {"crear_pedido", "confirmar_cotizacion", "generar_cotizacion"}
    assert "pago_pendiente" in guion.resultados[0]
    assert "ya no se puede cambiar" in guion.resultados[1]
    assert "no corresponde a la etapa" in guion.resultados[2]
    tarea = await _tarea(ctx)
    assert (tarea.stage, tarea.status, _valor(tarea, "payment_method")) == ("esperar_pago", "active", "pago_en_linea")

    await _webhook(tid, pedido.public_order_number, "aprobado", float(pedido.total))
    await _despachar(tid)
    tarea = await _tarea(ctx)
    assert (tarea.status, tarea.stage) == ("completed", "esperar_pago")
    cierre = await _filas(ctx, "select data from task_events where tenant_id = :t and task_id = :k and type = 'completed'",
                          k=tarea.id)
    assert [c.data.get("event") for c in cierre] == ["pack_commerce.order.paid"]
    [estado] = await _filas(ctx, "select payment_status from pack_commerce_orders where tenant_id = :t and id = :o",
                            o=pedido.id)
    assert estado.payment_status == "pagado"
    assert [e.status for e in await _mi_order_paid(ctx, pedido.id)] == ["entregado"]

    # Un webhook repetido no emite otro `order.paid` ni toca la tarea cerrada.
    await _webhook(tid, pedido.public_order_number, "aprobado", float(pedido.total))
    await _despachar(tid)
    assert len(await _mi_order_paid(ctx, pedido.id)) == 1


async def test_pago_rechazado_sigue_esperando_y_el_reintento_aprobado_cierra(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    tid, pagos = negocio
    monkeypatch.setattr("core.provisioning.vendedores.vendedores_configurados", lambda: frozenset())
    ctx = await _cliente(tid, pagos)
    pedido = await _hasta_el_link(ctx, monkeypatch)

    await _webhook(tid, pedido.public_order_number, "rechazado", float(pedido.total))
    await _despachar(tid)
    tarea = await _tarea(ctx)
    assert (tarea.stage, tarea.status) == ("esperar_pago", "active")  # el cliente puede reintentar
    assert await _mi_order_paid(ctx, pedido.id) == []  # un rechazo no emite nada
    _, guion = await _turno(ctx, monkeypatch, "Ya pagué", [("verificar_pago_pedido", {}), "Tu pago fue rechazado."])
    assert "pago_rechazado" in guion.resultados[0]
    assert (await _tarea(ctx)).status == "active"

    await _webhook(tid, pedido.public_order_number, "aprobado", float(pedido.total))  # reintento en el mismo link
    await _despachar(tid)
    tarea = await _tarea(ctx)
    assert tarea.status == "completed"


async def test_link_vencido_sale_uno_nuevo_y_el_pago_en_el_nuevo_cierra(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import pack_payments.payments as capacidad
    from pack_payments.providers.base import PaymentLinkResult

    tid, pagos = negocio
    monkeypatch.setattr("core.provisioning.vendedores.vendedores_configurados", lambda: frozenset())
    ctx = await _cliente(tid, pagos)
    pedido = await _hasta_el_link(ctx, monkeypatch)
    viejo = _valor(await _tarea(ctx), "link")
    await _filas(ctx, "update pack_payments_transactions set created_at = now() - interval '25 hours' "
                      "where tenant_id = :t and reference = :r returning id", r=pedido.public_order_number)

    original = capacidad.build_provider

    def segundo_link(config: Any) -> Any:  # la pasarela da otro link y otra referencia propia
        proveedor = original(config)
        crear = proveedor.create_payment_link

        async def create_payment_link(**kwargs: Any) -> Any:
            r = await crear(**kwargs)
            return PaymentLinkResult(provider_reference=f"{r.provider_reference}-2", payment_link_url=f"{r.payment_link_url}?n=2")

        proveedor.create_payment_link = create_payment_link
        return proveedor

    monkeypatch.setattr(capacidad, "build_provider", segundo_link)
    await _turno(ctx, monkeypatch, "El link ya no me abre", [("confirmar_pago_pedido", {}), "Te mando uno nuevo."])
    tarea = await _tarea(ctx)
    nuevo = _valor(tarea, "link")
    assert nuevo == f"{viejo}?n=2" and tarea.stage == "esperar_pago"  # el resultado de la acción sí se anota
    transacciones = await _filas(ctx, "select status, deleted_at from pack_payments_transactions where tenant_id = :t "
                                      "and reference = :r order by created_at", r=pedido.public_order_number)
    assert [(t.status, t.deleted_at is not None) for t in transacciones] == [("expirado", True), ("pendiente", False)]

    await _webhook(tid, pedido.public_order_number, "aprobado", float(pedido.total), provider_reference=f"sim-{pedido.public_order_number}-2")
    await _despachar(tid)
    assert (await _tarea(ctx)).status == "completed"


async def test_ya_pague_con_el_pedido_pagado_cierra_aunque_el_evento_no_haya_llegado(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    tid, pagos = negocio
    monkeypatch.setattr("core.provisioning.vendedores.vendedores_configurados", lambda: frozenset())
    ctx = await _cliente(tid, pagos)
    pedido = await _hasta_el_link(ctx, monkeypatch)
    await _filas(ctx, "update pack_commerce_orders set payment_status = 'pagado' where tenant_id = :t and id = :o "
                      "returning id", o=pedido.id)
    _, guion = await _turno(ctx, monkeypatch, "Ya pagué", [("verificar_pago_pedido", {}), "¡Recibimos tu pago!"])
    assert "pago_confirmado" in guion.resultados[0]
    tarea = await _tarea(ctx)
    assert tarea.status == "completed" and _valor(tarea, "pago_confirmado") == "confirmado"


async def test_un_pago_de_otro_negocio_o_de_otro_pedido_no_cierra_la_tarea(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.events.outbox import emit_domain
    from core.shared.tenant import tenant_scope
    from core.tenants import deactivate_tenant, purge_tenant

    tid, pagos = negocio
    monkeypatch.setattr("core.provisioning.vendedores.vendedores_configurados", lambda: frozenset())
    ctx = await _cliente(tid, pagos)
    pedido = await _hasta_el_link(ctx, monkeypatch)
    slug_b = f"aos07b-{uuid.uuid4().hex[:8]}"
    tid_b = await journeys.preparar_negocio(
        {"nombre": "Otro comercio", "packs": ["pack_commerce", "pack_payments"], "plan": "premium",
         "config": {"pack_payments": {"public_key": "pub_test_b", "private_key": "prv_test_b",
                                      "events_secret": "test_events_b", "sandbox": True}},
         "catalogo": CATALOGO},
        pagos, slug=slug_b,
    )
    try:
        # En el otro negocio: un pago con el MISMO número público y un `order.paid` con el id del
        # pedido de este negocio (lo que llegaría si alguien lo inyectara allá).
        async with tenant_scope(tid_b):
            from core.db.session import get_session

            async with get_session() as s:
                await emit_domain(s, tenant_id=tid_b, topic="payment.confirmed", dedupe_key=f"t:{uuid.uuid4()}",
                                  payload={"reference": pedido.public_order_number, "provider": "simulado",
                                           "provider_reference": "sim-x", "amount": float(pedido.total)})
                await emit_domain(s, tenant_id=tid_b, topic="order.paid", dedupe_key=f"t:{uuid.uuid4()}",
                                  payload={"order_id": str(pedido.id), "public_order_number": pedido.public_order_number})
        await _despachar(tid_b)
        # En este negocio: el `order.paid` de OTRO pedido.
        async with tenant_scope(tid):
            async with get_session() as s:
                await emit_domain(s, tenant_id=tid, topic="order.paid", dedupe_key=f"t:{uuid.uuid4()}",
                                  payload={"order_id": str(uuid.uuid4()), "public_order_number": "OC-9999"})
        await _despachar(tid)
        tarea = await _tarea(ctx)
        assert (tarea.stage, tarea.status) == ("esperar_pago", "active")
        [estado] = await _filas(ctx, "select payment_status from pack_commerce_orders where tenant_id = :t and id = :o",
                                o=pedido.id)
        assert estado.payment_status == "pendiente"
    finally:
        await deactivate_tenant(str(tid_b))
        await purge_tenant(str(tid_b), f"ELIMINAR {slug_b}")
    await _webhook(tid, pedido.public_order_number, "aprobado", float(pedido.total))
    await _despachar(tid)
    assert (await _tarea(ctx)).status == "completed"


async def test_una_espera_sin_pago_vence_y_no_toca_las_recientes(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.kernel.procedures.esperas import MOTIVO, vencer_esperas_del_negocio

    tid, pagos = negocio
    monkeypatch.setattr("core.provisioning.vendedores.vendedores_configurados", lambda: frozenset())
    vieja, reciente = await _cliente(tid, pagos), await _cliente(tid, pagos)
    await _hasta_el_link(vieja, monkeypatch)
    await _hasta_el_link(reciente, monkeypatch)
    tarea_vieja = await _tarea(vieja)
    from sqlalchemy.ext.asyncio import create_async_engine

    from core.config import get_settings

    settings = get_settings()
    engine = create_async_engine(settings.migrations_database_url or settings.database_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("update conversation_tasks set updated_at = now() - interval '73 hours' "
                                    "where tenant_id = :t and id = :k"), {"t": tid, "k": tarea_vieja.id})
    finally:
        await engine.dispose()
    assert await vencer_esperas_del_negocio(tid) == 1
    cerrada = await _filas(vieja, "select status, status_reason from conversation_tasks where tenant_id = :t and id = :k",
                           k=tarea_vieja.id)
    assert [(c.status, c.status_reason) for c in cerrada] == [("cancelled", MOTIVO)]
    assert (await _tarea(reciente)).status == "active"
    assert await vencer_esperas_del_negocio(tid) == 0  # idempotente


async def test_pedido_para_recoger_pagado_en_linea_tambien_espera_el_pago(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    await _turno(ctx, monkeypatch, "Seis hamburguesas para recoger, pago en línea", [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 6}]}),
        ("actualizar_tarea", {"slots": {"delivery_method": "recoger_en_tienda", "payment_method": "pago_en_linea"}}),
        ("confirmar_cotizacion", {}),
        "Te muestro el total.",
    ])
    assert (await _tarea(ctx)).stage == "confirmar"
    await _turno(ctx, monkeypatch, "Sí, confirmo", [
        ("confirmar_tarea", {}),
        ("confirmar_cotizacion", {}),
        ("crear_pedido", {"payment_method": "pago_en_linea", "delivery_method": "recoger_en_tienda",
                          "customer_data": {"full_name": "Ana", "phone": "3001"}}),
        ("confirmar_pago_pedido", {}),
        "Listo, ya puedes pagar.",
    ])
    tarea = await _tarea(ctx)
    assert (tarea.procedure_id, tarea.stage, tarea.status) == (PEDIDO, "esperar_pago", "active")
    [pedido] = await _filas(ctx, "select public_order_number, total from pack_commerce_orders where tenant_id = :t "
                                 "and customer_id = :c", c=ctx.customer_id)
    await _webhook(tid, pedido.public_order_number, "aprobado", float(pedido.total))
    await _despachar(tid)
    assert (await _tarea(ctx)).status == "completed"


# ---------------------------------------------------------------- «Anoté tu dirección» (pass^4, 2026-10-18)
ANOTE = "Anoté tu dirección: Calle 10 # 20-30, Bogotá. ¿Es correcta?"


async def _pedido_en_entrega(negocio: Any, monkeypatch: Any) -> Any:
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    await _turno(ctx, monkeypatch, "Quiero dos hamburguesas a domicilio, pago por transferencia", [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
        ("actualizar_tarea", {"slots": {"delivery_method": "domicilio", "payment_method": "transferencia"}}),
        "¿A qué dirección te lo envío?",
    ])
    assert (await _tarea(ctx)).stage == "entrega"
    return ctx


async def test_anote_tu_direccion_con_el_dato_fijado_por_el_motor_no_escala(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """v3: el modelo fija la dirección con `actualizar_tarea` y dice «Anoté tu dirección». El
    comando aceptado del turno respalda la afirmación (antes escalaba por `dato_de_contacto_guardado`)."""
    ctx = await _pedido_en_entrega(negocio, monkeypatch)
    resultado, _ = await _turno(ctx, monkeypatch, "Calle 10 # 20-30, Bogotá", [
        ("actualizar_tarea", {"slots": {"address": "Calle 10 # 20-30, Bogotá"}}),
        # El modelo insiste igual en el reintento: sin evidencia, el turno escalaría.
        ANOTE, ANOTE,
    ])
    assert resultado is not None and not resultado.escalated, resultado
    # El motor pide confirmar la dirección (dato `confirm`): el turno sigue, no hay relevo.
    assert "Calle 10 # 20-30, Bogotá" in resultado.text
    assert ((await _tarea(ctx)).slots.get("address") or {}).get("value") == "Calle 10 # 20-30, Bogotá"


async def test_anote_tu_direccion_sin_fijarla_sigue_escalando(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Sin el comando (o con uno rechazado) no hay evidencia: el verificador reintenta y escala."""
    ctx = await _pedido_en_entrega(negocio, monkeypatch)
    resultado, _ = await _turno(ctx, monkeypatch, "Calle 10 # 20-30, Bogotá", [ANOTE, ANOTE])
    assert resultado is not None and resultado.escalated
    motivo = await journeys.motivo_del_relevo(ctx, datetime.now(UTC) - timedelta(minutes=1))
    assert "dato_de_contacto_guardado" in motivo, motivo

    ctx = await _pedido_en_entrega(negocio, monkeypatch)
    resultado, _ = await _turno(ctx, monkeypatch, "Calle 10 # 20-30, Bogotá", [
        # Un dato que el procedimiento no tiene: el comando se rechaza entero (todo o nada).
        ("actualizar_tarea", {"slots": {"address": "Calle 10 # 20-30, Bogotá", "apodo": "Anita"}}),
        ANOTE, ANOTE,
    ])
    assert resultado is not None and resultado.escalated


# ---------------------------------------------------------------- la dirección alcanza para entregar

_A_UN_EDIFICIO = {"delivery_method": "domicilio", "payment_method": "transferencia", "municipality": "Bogotá"}
_SIN_APTO = "Carrera 10 # 20-30, edificio Mirador Real"


async def _pide_a_un_edificio(ctx: Any, monkeypatch: Any) -> tuple[Any, _Guion]:
    """Todo en un mensaje y el edificio sin apartamento: el modelo guarda lo demás y pregunta solo eso."""
    return await _turno(ctx, monkeypatch, f"Dos hamburguesas a domicilio en Bogotá, transferencia, {_SIN_APTO}", [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
        ("actualizar_tarea", {"slots": {**_A_UN_EDIFICIO, "address": _SIN_APTO}}),
        ("actualizar_tarea", {"slots": _A_UN_EDIFICIO}),
        "¿Cuál es el número de apartamento?",
    ])


@pytest.mark.parametrize(("respuesta", "completa"), [
    ("Apartamento 1201", f"{_SIN_APTO}, apartamento 1201"),
    ("1201", f"{_SIN_APTO}, 1201"),
    ("No tiene", f"{_SIN_APTO}, no tiene"),
    ("No tiene apartamento, es una casa", f"{_SIN_APTO}, no tiene apartamento, es una casa"),
])
async def test_un_edificio_sin_apartamento_se_pregunta_y_se_confirma_una_vez(negocio, monkeypatch, respuesta, completa) -> None:  # type: ignore[no-untyped-def]
    """Producción, 2026-12-31: el pedido se creó con el edificio y sin el apartamento."""
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    resultado, guion = await _pide_a_un_edificio(ctx, monkeypatch)
    rechazo = next(r for r in guion.resultados if "número de apartamento" in r)
    assert "Falta el número de apartamento" in rechazo and "agrégalo también." in rechazo  # entero, sin recortar
    tarea = await _tarea(ctx)
    assert _valor(tarea, "address") is None and _valor(tarea, "payment_method") == "transferencia"
    assert _valor(tarea, "delivery_method") == "domicilio" and tarea.stage == "entrega"
    assert resultado.confirmacion is None and "¿Cuál es el número de apartamento?" in resultado.text

    resultado, _ = await _turno(ctx, monkeypatch, respuesta, [
        ("actualizar_tarea", {"slots": {"address": completa}}), "Anotado.",
    ])
    assert resultado.confirmacion is not None and "Total: $50.000" in resultado.text
    assert f"• Dirección: {completa}" in resultado.text and await _peticiones_de_direccion(ctx) == 0
    await _turno(ctx, monkeypatch, "Sí", [("confirmar_cotizacion", {}), "Sigo con tu pedido."])
    assert (await _tarea(ctx)).stage == "pagar"  # un solo «sí»


async def test_el_modelo_no_puede_inventar_el_apartamento(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    await _pide_a_un_edificio(ctx, monkeypatch)
    _, guion = await _turno(ctx, monkeypatch, "¿Cuánto se demora?", [
        ("actualizar_tarea", {"slots": {"address": f"{_SIN_APTO}, apartamento 101"}}), "Media hora. ¿Qué apartamento es?",
    ])
    assert "no aparece en lo que escribió el cliente" in guion.resultados[-1]
    assert _valor(await _tarea(ctx), "address") is None


async def test_la_direccion_ya_guardada_sin_apartamento_se_completa_antes_del_resumen(negocio) -> None:  # type: ignore[no-untyped-def]
    """Releases congeladas con un `tomar_pedido` anterior: guardaron la dirección sin el resolver."""
    from pack_commerce.procedimientos import datos_que_faltan

    from core.shared.tenant import tenant_scope

    tid, pagos = negocio
    cliente = await _cliente(tid, pagos)
    ctx = types.SimpleNamespace(agent_id=None, customer_id=cliente.customer_id, conversation_id=cliente.conversation_id)
    guardables = frozenset({"delivery_method", "payment_method", "address", "municipality"})
    datos = {"delivery_method": "domicilio", "address": _SIN_APTO, "municipality": "Bogotá"}
    async with tenant_scope(tid):
        falta = await datos_que_faltan({}, ctx, datos, guardables)  # type: ignore[arg-type]
        assert falta is not None and falta["missing_fields"] == ["address"] and "apartamento" in falta["hint"]
        completa = {**datos, "address": f"{_SIN_APTO}, apto 1201"}
        assert await datos_que_faltan({}, ctx, completa, guardables) is None  # type: ignore[arg-type]
        recoger = {**datos, "delivery_method": "recoger_en_tienda"}
        assert await datos_que_faltan({}, ctx, recoger, guardables) is None  # type: ignore[arg-type]


async def test_si_el_cliente_no_da_el_apartamento_se_pregunta_dos_veces_y_el_pedido_sigue(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Un «no» o un «sí» a secas no dejan qué agregar a la dirección: sin salida, el cliente no podría pedir."""
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    await _pide_a_un_edificio(ctx, monkeypatch)
    guarda = ("actualizar_tarea", {"slots": {"address": _SIN_APTO}})
    _, guion = await _turno(ctx, monkeypatch, "No", [guarda, guarda, "¿Lo dejo en portería?"])
    assert all("Falta el número de apartamento" in r for r in guion.resultados)  # insistir en el turno no la pasa
    assert _valor(await _tarea(ctx), "address") is None
    resultado, _ = await _turno(ctx, monkeypatch, "Sí", [guarda, "Listo."])
    assert resultado.confirmacion is not None and f"• Dirección: {_SIN_APTO}" in resultado.text
    assert "Total: $50.000" in resultado.text  # el requisito de la confirmación no la vuelve a pedir


async def test_con_una_release_anterior_el_apartamento_se_pide_antes_del_resumen(negocio, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Los agentes ya publicados llevan congelado un `tomar_pedido` sin el resolver de la dirección."""
    from core.mcp.host import mcp_host
    from core.mcp.types import Resolver, ResolverResult

    async def la_acepta(valor: Any, ctx: Any, datos: dict[str, Any]) -> ResolverResult:
        return ResolverResult(ok=True)

    _con_la_direccion_aparte(monkeypatch)
    nombre = "pack_commerce.direccion_de_entrega"
    monkeypatch.setitem(mcp_host._resolvers, nombre, Resolver(name=nombre, validar=la_acepta, candidatos=None, plugin_id="pack_commerce"))
    tid, pagos = negocio
    ctx = await _cliente(tid, pagos)
    resultado, _ = await _turno(ctx, monkeypatch, f"Dos hamburguesas a domicilio en Bogotá, transferencia, {_SIN_APTO}", [
        ("iniciar_procedimiento", {"procedure_id": PEDIDO}),
        ("generar_cotizacion", {"items": [{"variant_id": "HAM-1", "quantity": 2}]}),
        ("actualizar_tarea", {"slots": {**_A_UN_EDIFICIO, "address": _SIN_APTO}}), "Listo.",
    ])
    assert resultado.confirmacion is not None
    resultado, guion = await _turno(ctx, monkeypatch, "Sí", [("confirmar_cotizacion", {}), "¿Qué apartamento es?"])
    assert "A la dirección le falta el número de apartamento" in guion.resultados[-1] and "Total:" not in resultado.text
    completa = f"{_SIN_APTO}, 1201"
    resultado, _ = await _turno(ctx, monkeypatch, "1201", [("actualizar_tarea", {"slots": {"address": completa}}), "Anotado."])
    assert resultado.confirmacion is not None and f"• Dirección: {completa}" in resultado.text
    resultado, _ = await _turno(ctx, monkeypatch, "Sí", [("confirmar_cotizacion", {}), "Te muestro el total."])
    assert f"Dirección: {completa}" in resultado.text and "Total: $50.000" in resultado.text
