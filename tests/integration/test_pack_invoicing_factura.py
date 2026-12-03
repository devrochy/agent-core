"""ADR-0221 · HU-FAC-03 (parte 1) · emisión desde los eventos del pedido, contra la BD real (rol `app_runtime`, RLS).

- El handler crea UNA factura por pedido aunque el evento llegue dos veces o por los dos disparadores.
- Cada modo y cada método llevan al estado correcto; una transferencia nunca llega a `emitiendo` sin aprobación.
- Datos faltantes, plazo vencido, montos que no cuadran y snapshots desconocidos tienen su salida y solo esa.
- Dos aprobaciones simultáneas: gana una. El mismo pedido en dos negocios son dos facturas, cada una de su dueño.
- La emisión (interno, simulado y proveedor con reintentos) numera, reintenta, rechaza y se detiene donde debe.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any, ClassVar

import pytest
from _api_helpers import capturar_avisos, uniq
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

FISCALES: dict[str, Any] = {
    "tax_id_type": "nit",
    "tax_id": "900123456-7",
    "legal_name": "Tienda Aurora SAS",
    "tax_regime": "responsable_de_iva",
    "address": "Calle 10 # 5-20, Bogotá",
    "billing_email": "facturas@aurora.example.test",
}
ADMIN = uuid.uuid4()


@pytest.fixture(scope="module", autouse=True)
async def _packs_registrados() -> None:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()


async def _negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("fac03")
    tid, _ = await onboard_tenant(name=f"F {slug}", slug=slug, packs=[], sembrar_ejemplos=False, plan="premium")
    return tid


async def _config(tid: uuid.UUID, **cambios: Any) -> None:
    from pack_invoicing import emisor

    from core.shared.tenant import tenant_scope

    kw: dict[str, Any] = {}
    if "credenciales" in cambios:
        kw["credenciales"] = cambios.pop("credenciales")
    async with tenant_scope(tid):
        await emisor.guardar({**FISCALES, "enabled": True, **cambios}, **kw)


async def _cliente(tid: uuid.UUID, *, completo: bool = True) -> uuid.UUID:
    from core.db.models import Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    attrs: dict[str, Any] = {}
    if completo:
        attrs = {
            "name": "Ana",
            "apellido": "Pérez",
            "email": "ana@correo.example.test",
            "tipo_documento": "cc",
            "id_document": "1020304050",
        }
    async with tenant_scope(tid), get_session() as session:
        cliente = Customer(tenant_id=tid, channel="whatsapp", external_id=f"wa:{uuid.uuid4().hex[:10]}", attributes=attrs)
        session.add(cliente)
        await session.flush()
        return cliente.id


def _payload(customer_id: uuid.UUID, *, order_id: uuid.UUID | None = None, metodo: str = "pago_en_linea", **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "snapshot": "order/1",
        "order_id": str(order_id or uuid.uuid4()),
        "public_order_number": "P-1",
        "customer_id": str(customer_id),
        "conversation_id": None,
        "channel": "whatsapp",
        "payment_method": metodo,
        "currency": "COP",
        "subtotal": "119000.00",
        "discount": "0.00",
        "total": "119000.00",
        "lines": [
            {"variant_id": str(uuid.uuid4()), "description": "Camiseta", "quantity": 2, "unit_price": "59500.00", "line_total": "119000.00"}
        ],
    }
    base.update(extra)
    return base


async def _evento(tid: uuid.UUID, evento: str, payload: dict[str, Any]) -> None:
    from pack_invoicing.handler import al_pedido_entregado, al_pedido_pagado

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await (al_pedido_pagado if evento == "order.paid" else al_pedido_entregado)(**payload)


async def _facturas(tid: uuid.UUID) -> list[Any]:
    from pack_invoicing.models import Factura

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        return list((await session.execute(select(Factura).order_by(Factura.created_at))).scalars().all())


async def _una(tid: uuid.UUID) -> Any:
    filas = await _facturas(tid)
    assert len(filas) == 1, f"se esperaba 1 factura y hay {len(filas)}"
    return filas[0]


async def _sql(tid: uuid.UUID, sentencia: str, **params: Any) -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        await session.execute(text(sentencia), params)


async def _emitir_todo(tid: uuid.UUID) -> int:
    from pack_invoicing import emision

    return await emision.procesar_negocio(tid)


# ───────────────────────────── handler ─────────────────────────────


async def test_el_evento_dos_veces_y_los_dos_disparadores_dejan_una_sola_factura() -> None:
    tid = await _negocio()
    await _config(tid)
    cliente = await _cliente(tid)
    pedido = uuid.uuid4()
    p = _payload(cliente, order_id=pedido)
    await _evento(tid, "order.paid", p)
    await _evento(tid, "order.paid", p)
    await _evento(tid, "order.delivered", p)  # un pedido pagado en línea no se factura otra vez al entregarse
    fila = await _una(tid)
    assert fila.order_id == pedido
    assert fila.status == "pendiente_aprobacion" and fila.document_type == "comprobante_interno"
    assert fila.total == Decimal("119000.00") and fila.tenant_id == tid


async def test_contra_entrega_factura_al_entregar_y_no_al_pagar() -> None:
    tid = await _negocio()
    await _config(tid)
    cliente = await _cliente(tid)
    p = _payload(cliente, metodo="efectivo_contraentrega")
    await _evento(tid, "order.paid", p)
    assert await _facturas(tid) == []
    await _evento(tid, "order.delivered", p)
    await _evento(tid, "order.delivered", p)
    assert len(await _facturas(tid)) == 1


async def test_los_modos_y_la_transferencia_llevan_al_estado_correcto() -> None:
    tid = await _negocio()
    await _config(tid, mode="automatico")
    cliente = await _cliente(tid)
    await _evento(tid, "order.paid", _payload(cliente, metodo="pago_en_linea"))
    await _evento(tid, "order.paid", _payload(cliente, metodo="transferencia"))
    por_metodo = {f.payment_method: f for f in await _facturas(tid)}
    assert por_metodo["pago_en_linea"].status == "emitiendo" and por_metodo["pago_en_linea"].next_attempt_at is not None
    # La transferencia SIEMPRE se aprueba, aunque el modo sea automático.
    assert por_metodo["transferencia"].status == "pendiente_aprobacion"
    assert por_metodo["transferencia"].approved_by is None
    with pytest.raises((IntegrityError, DBAPIError)):
        await _sql(tid, "update pack_invoicing_invoices set status = 'emitiendo' where payment_method = 'transferencia'")


async def test_el_impuesto_sale_del_total_y_del_regimen_del_negocio() -> None:
    tid = await _negocio()
    await _config(tid, vat_responsible=True, vat_rate=Decimal("19"))
    await _evento(tid, "order.paid", _payload(await _cliente(tid)))
    fila = await _una(tid)
    assert fila.tax == Decimal("19000.00") and fila.vat_rate == Decimal("19.00")
    otro = await _negocio()
    await _config(otro)  # no responsable de IVA
    await _evento(otro, "order.paid", _payload(await _cliente(otro)))
    assert (await _una(otro)).tax == Decimal("0.00")


async def test_sin_datos_del_cliente_espera_y_con_ellos_sigue_el_modo() -> None:
    from pack_invoicing import facturas

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _config(tid, mode="automatico")
    cliente = await _cliente(tid, completo=False)
    await _evento(tid, "order.paid", _payload(cliente))
    fila = await _una(tid)
    assert fila.status == "esperando_datos" and fila.datos_hasta is not None
    horas = (fila.datos_hasta - fila.created_at).total_seconds() / 3600
    assert 71.9 < horas < 72.1
    async with tenant_scope(tid):
        with pytest.raises(facturas.TransicionInvalida) as faltan:
            await facturas.completar_datos(fila.id, {"name": "Ana Pérez"})
        assert faltan.value.codigo == "datos_invalidos"
        with pytest.raises(facturas.TransicionInvalida) as malo:
            await facturas.completar_datos(fila.id, {"name": "Ana", "email": "no-es-correo", "phone": "3001234567"})
        assert malo.value.campos == {"email": "formato"}
        hacia = await facturas.completar_datos(fila.id, {"name": "Ana Pérez", "email": "ana@correo.example.test"})
    assert hacia == "emitiendo"
    despues = await _una(tid)
    assert despues.customer_data["name"] == "Ana Pérez" and despues.datos_hasta is None


async def test_monto_que_no_cuadra_y_snapshot_desconocido_solo_se_descartan() -> None:
    from pack_invoicing import facturas

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _config(tid, mode="automatico")
    cliente = await _cliente(tid)
    await _evento(tid, "order.paid", _payload(cliente, total="1.00"))
    await _evento(tid, "order.paid", _payload(cliente, snapshot="order/9"))
    filas = await _facturas(tid)
    assert {f.pending_reason for f in filas} == {"monto_no_cuadra", "snapshot_desconocido"}
    assert all(f.status == "requiere_revision" for f in filas)
    async with tenant_scope(tid):
        for f in filas:
            for accion in (facturas.aprobar(f.id, ADMIN), facturas.reintentar(f.id, ADMIN)):
                with pytest.raises(facturas.TransicionInvalida):
                    await accion
        await facturas.descartar(filas[0].id, ADMIN, "pedido mal armado")
    assert {f.status for f in await _facturas(tid)} == {"descartada", "requiere_revision"}


async def test_dos_aprobaciones_simultaneas_gana_una() -> None:
    from pack_invoicing import facturas

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _config(tid)
    await _evento(tid, "order.paid", _payload(await _cliente(tid)))
    fila = await _una(tid)

    async def _aprobar() -> str:
        async with tenant_scope(tid):
            try:
                await facturas.aprobar(fila.id, uuid.uuid4())
                return "ok"
            except facturas.TransicionInvalida as exc:
                return exc.codigo

    resultados = await asyncio.gather(*[_aprobar() for _ in range(4)])
    assert resultados.count("ok") == 1 and set(resultados) <= {"ok", "estado"}
    despues = await _una(tid)
    assert despues.status == "emitiendo" and despues.approved_by is not None


async def test_el_mismo_pedido_en_dos_negocios_son_dos_facturas_cada_una_de_su_dueno() -> None:
    a, b = await _negocio(), await _negocio()
    await _config(a)
    await _config(b)
    pedido = uuid.uuid4()
    ca, cb = await _cliente(a), await _cliente(b)
    await _evento(a, "order.paid", _payload(ca, order_id=pedido))
    await _evento(b, "order.paid", _payload(cb, order_id=pedido))
    fa, fb = await _una(a), await _una(b)
    assert fa.id != fb.id and fa.tenant_id == a and fb.tenant_id == b and fa.order_id == fb.order_id == pedido


async def test_la_tarea_con_el_negocio_a_y_la_factura_de_b_no_hace_nada() -> None:
    from pack_invoicing import emision

    a, b = await _negocio(), await _negocio()
    await _config(a, mode="automatico")
    await _config(b, mode="automatico")
    await _evento(b, "order.paid", _payload(await _cliente(b)))
    ajena = await _una(b)
    await emision.procesar_factura(a, ajena.id)
    despues = await _una(b)
    assert despues.status == "emitiendo" and despues.attempts == 0 and despues.locked_until is None


async def test_el_pack_marcado_como_caido_en_el_negocio_no_pierde_facturas_pero_no_deja_aprobar(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_invoicing import facturas

    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _config(tid)

    async def _caido(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(plugin_manager, "is_disabled_for_tenant", _caido)
    await _evento(tid, "order.paid", _payload(await _cliente(tid)))
    fila = await _una(tid)  # el evento SÍ dejó la factura: facturar es una obligación legal
    async with tenant_scope(tid):
        with pytest.raises(facturas.TransicionInvalida) as exc:
            await facturas.aprobar(fila.id, ADMIN)
    assert exc.value.codigo == "apagada"


async def test_el_modulo_se_suscribe_solo_a_los_dos_eventos_de_pedido() -> None:
    from pack_invoicing.module import InvoicingModule

    class _Host:
        def __init__(self) -> None:
            self.temas: list[str] = []

        def subscribe(self, tema: str, _handler: Any) -> None:
            self.temas.append(tema)

        def register_skill(self, _skill: Any) -> None: ...

        def register_procedures(self, _procedimientos: Any) -> None: ...

        def register_afirmaciones(self, _fuente: Any) -> None: ...

    host = _Host()
    modulo = InvoicingModule()
    assert modulo.requires_config is False  # sin eso el worker no registra el handler (queda `detected`)
    modulo.on_activate(host)  # type: ignore[arg-type]
    assert sorted(host.temas) == ["order.delivered", "order.paid"]  # nunca `payment.confirmed`: facturaría dos veces


async def test_canal_de_prueba_solo_genera_simulado_y_solo_donde_esta_permitido(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    await _config(tid)
    cliente = await _cliente(tid)
    monkeypatch.setattr("pack_invoicing.handler.simulado_permitido", lambda: False)
    await _evento(tid, "order.paid", _payload(cliente, channel="test"))
    assert await _facturas(tid) == []  # en producción un pedido de prueba no factura
    monkeypatch.setattr("pack_invoicing.handler.simulado_permitido", lambda: True)
    await _evento(tid, "order.paid", _payload(cliente, channel="test"))
    assert (await _una(tid)).document_type == "simulado"


async def test_un_fallo_del_handler_no_rompe_el_evento(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_invoicing import emisor

    tid = await _negocio()
    await _config(tid)

    async def _roto() -> Any:
        raise RuntimeError("base caída con datos del cliente")

    monkeypatch.setattr(emisor, "obtener", _roto)
    await _evento(tid, "order.paid", _payload(await _cliente(tid)))  # no lanza
    assert await _facturas(tid) == []


async def test_negocio_apagado_no_crea_facturas() -> None:
    tid = await _negocio()
    await _config(tid, enabled=False)
    await _evento(tid, "order.paid", _payload(await _cliente(tid)))
    assert await _facturas(tid) == []


# ───────────────────────────── plazo de datos ─────────────────────────────


async def test_plazo_de_datos_vencido_avisa_o_pasa_a_consumidor_final(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_invoicing import emision

    from core.shared.tenant import tenant_scope

    avisos = capturar_avisos(monkeypatch, lambda _t, spec: spec.event_key)
    tid = await _negocio()
    await _config(tid)
    await _evento(tid, "order.paid", _payload(await _cliente(tid, completo=False)))
    await _sql(tid, "update pack_invoicing_invoices set datos_hasta = now() - interval '1 hour'")
    async with tenant_scope(tid):
        assert await emision.vencer_datos() == 1
        assert await emision.vencer_datos() == 0  # ya marcada: no se avisa dos veces
    fila = await _una(tid)
    assert fila.status == "esperando_datos" and fila.pending_reason == "datos_vencidos"
    assert avisos == ["invoicing.esperando_datos_vencidos"]

    otro = await _negocio()
    await _config(otro, allow_final_consumer=True)
    await _evento(otro, "order.paid", _payload(await _cliente(otro, completo=False)))
    await _sql(otro, "update pack_invoicing_invoices set datos_hasta = now() - interval '1 hour'")
    async with tenant_scope(otro):
        await emision.vencer_datos()
    fa = await _una(otro)
    assert fa.status == "pendiente_aprobacion" and fa.customer_data["name"] == "Consumidor final"


async def test_consumidor_final_exige_que_el_negocio_lo_permita() -> None:
    from pack_invoicing import facturas

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _config(tid)
    await _evento(tid, "order.paid", _payload(await _cliente(tid, completo=False)))
    fila = await _una(tid)
    async with tenant_scope(tid):
        with pytest.raises(facturas.TransicionInvalida) as exc:
            await facturas.consumidor_final(fila.id)
    assert exc.value.codigo == "consumidor_final_no_permitido"


# ───────────────────────────── emisión ─────────────────────────────


async def test_el_comprobante_interno_se_emite_numerado_y_con_archivo() -> None:
    tid = await _negocio()
    await _config(tid, mode="automatico", prefix="CI")
    cliente = await _cliente(tid)
    for _ in range(3):
        await _evento(tid, "order.paid", _payload(cliente))
    assert await _emitir_todo(tid) == 3
    filas = await _facturas(tid)
    assert sorted(f.number for f in filas) == [1, 2, 3]
    assert all(f.status == "emitida" and f.prefix == "CI" and f.pdf_key and f.locked_until is None for f in filas)
    assert all(f.issuer["tax_id"] == "900123456-7" for f in filas)  # el emisor queda congelado en el documento
    assert await _emitir_todo(tid) == 0  # nada más por hacer


async def test_apagar_la_facturacion_no_frena_lo_que_ya_esta_emitiendo() -> None:
    tid = await _negocio()
    await _config(tid, mode="automatico")
    await _evento(tid, "order.paid", _payload(await _cliente(tid)))
    await _config(tid, enabled=False)
    await _emitir_todo(tid)
    assert (await _una(tid)).status == "emitida"


async def test_el_simulado_numera_con_su_prefijo(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr("pack_invoicing.handler.simulado_permitido", lambda: True)
    monkeypatch.setattr("pack_invoicing.emision.simulado_permitido", lambda: True)
    monkeypatch.setattr("core.shared.facturacion_simulada.simulado_permitido", lambda: True)
    monkeypatch.setattr("pack_invoicing.interno.simulado_permitido", lambda: True)
    tid = await _negocio()
    await _config(tid, mode="automatico")
    await _evento(tid, "order.paid", _payload(await _cliente(tid), channel="test"))
    await _emitir_todo(tid)
    fila = await _una(tid)
    assert fila.status == "emitida" and fila.prefix == "SIM" and fila.number == 1
    assert fila.pdf_key and fila.xml_key


def _simulado_permitido(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr("pack_invoicing.handler.simulado_permitido", lambda: True)
    monkeypatch.setattr("pack_invoicing.emision.simulado_permitido", lambda: True)
    monkeypatch.setattr("core.shared.facturacion_simulada.simulado_permitido", lambda: True)
    monkeypatch.setattr("pack_invoicing.interno.simulado_permitido", lambda: True)
    monkeypatch.setattr("pack_invoicing.providers.simulado_permitido", lambda: True)


async def test_la_clave_guardada_del_simulado_fuerza_el_rechazo(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """HU-QA-23: la clave `rechazo` que guarda el negocio llega al emisor (no solo a «Probar conexión»)."""
    _simulado_permitido(monkeypatch)
    tid = await _negocio()
    await _config(tid, mode="automatico", provider="simulado", credenciales={"api_key": "rechazo"})
    await _evento(tid, "order.paid", _payload(await _cliente(tid), channel="test"))
    await _emitir_todo(tid)
    fila = await _una(tid)
    assert fila.status == "rechazada" and fila.rejection_code and fila.number is None
    await _config(tid, credenciales={"api_key": "ok-123"})
    await _evento(tid, "order.paid", _payload(await _cliente(tid), channel="test"))
    await _emitir_todo(tid)
    assert sorted(f.status for f in await _facturas(tid)) == ["emitida", "rechazada"]


async def test_la_clave_guardada_del_simulado_fuerza_la_caida_y_no_gasta_numero(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _simulado_permitido(monkeypatch)
    tid = await _negocio()
    await _config(tid, mode="automatico", provider="simulado", credenciales={"api_key": "caido"})
    await _evento(tid, "order.paid", _payload(await _cliente(tid), channel="test"))
    await _emitir_todo(tid)
    fila = await _una(tid)
    assert fila.status == "emitiendo" and fila.attempts == 1 and fila.last_error and fila.number is None
    assert fila.next_attempt_at is not None  # reintenta con espera creciente; nunca sale sola


class _Proveedor:
    """Un proveedor falso: cada llamada a `emitir` consume un guion; guarda las llaves que recibió."""

    guion: ClassVar[list[Any]] = []
    consultas: ClassVar[list[str]] = []
    llaves: ClassVar[list[str]] = []
    soporta_consulta_por_llave = True
    encontrado: Any = None

    def __init__(self, _credenciales: dict[str, str], **_extra: Any) -> None:
        pass

    async def emitir(self, doc: Any) -> Any:
        from pack_invoicing.providers.base import ErrorProveedor, ResultadoEmision

        type(self).llaves.append(doc.llave)
        paso = type(self).guion.pop(0)
        if isinstance(paso, str):
            raise ErrorProveedor(paso)
        return ResultadoEmision(provider_document_id="doc-1", number="990001", prefix="SETP", emisor_tax_id=doc.emisor.tax_id)

    async def consultar(self, doc: Any) -> Any:
        from pack_invoicing.providers.base import ResultadoConsulta

        type(self).consultas.append(doc.llave)
        return ResultadoConsulta(encontrado=False) if type(self).encontrado is None else type(self).encontrado

    async def descargar_pdf(self, _id: str) -> bytes:
        return b"%PDF-1.4 proveedor"

    async def descargar_xml(self, _id: str) -> bytes:
        return b"<xml/>"


async def _con_proveedor(monkeypatch, guion: list[Any], **atributos: Any) -> uuid.UUID:  # type: ignore[no-untyped-def]
    class Falso(_Proveedor):
        pass

    Falso.guion, Falso.consultas, Falso.llaves = list(guion), [], []
    for k, v in atributos.items():
        setattr(Falso, k, v)
    monkeypatch.setattr("pack_invoicing.emision.construir", lambda *_a, **_k: Falso("x"))
    tid = await _negocio()
    await _config(tid, mode="automatico", provider="proveedor_x", credenciales={"api_key": "clave-secreta-9876"})
    await _evento(tid, "order.paid", _payload(await _cliente(tid)))
    return tid


async def _adelantar(tid: uuid.UUID) -> None:
    """Vence la espera del reintento para no esperar minutos reales."""
    await _sql(tid, "update pack_invoicing_invoices set next_attempt_at = now() - interval '1 second', locked_until = null where status = 'emitiendo'")


async def test_factura_electronica_reintenta_consulta_antes_de_reenviar_y_emite(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    tid = await _con_proveedor(monkeypatch, ["tiempo_agotado", "proveedor_no_disponible"])
    await _emitir_todo(tid)
    fila = await _una(tid)
    assert fila.status == "emitiendo" and fila.last_error == "tiempo_agotado" and fila.attempts == 1
    assert fila.next_attempt_at > fila.updated_at - timedelta(seconds=1)
    await _emitir_todo(tid)  # sigue en espera: no se vuelve a intentar antes de tiempo
    assert (await _una(tid)).attempts == 1
    await _adelantar(tid)
    await _emitir_todo(tid)  # 2.º intento: consulta primero, luego emite (y vuelve a fallar)
    assert (await _una(tid)).attempts == 2
    proveedor = type(await _construir_falso(monkeypatch))
    assert proveedor.consultas and set(proveedor.llaves) == {f"{fila.id}:1"}  # la MISMA llave en cada reintento


async def _construir_falso(monkeypatch) -> Any:  # type: ignore[no-untyped-def]
    from pack_invoicing import emision

    return emision.construir("x", {})


async def test_un_proveedor_que_responde_emite_y_guarda_el_numero_completo(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    tid = await _con_proveedor(monkeypatch, [object()])
    await _emitir_todo(tid)
    fila = await _una(tid)
    assert fila.status == "emitida" and fila.provider_number == "SETP990001" and fila.number == 990001
    assert fila.provider_document_id == "doc-1" and fila.pdf_key and fila.xml_key


async def test_el_rechazo_definitivo_pasa_a_rechazada_avisa_y_reintentar_sube_la_llave(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_invoicing import facturas

    from core.shared.tenant import tenant_scope

    avisos = capturar_avisos(monkeypatch, lambda _t, spec: spec.event_key)
    tid = await _con_proveedor(monkeypatch, ["rechazo_dian", object()])
    await _emitir_todo(tid)
    fila = await _una(tid)
    assert fila.status == "rechazada" and fila.rejection_code == "rechazo_dian" and avisos == ["invoicing.rechazada"]
    async with tenant_scope(tid):
        await facturas.reintentar(fila.id, ADMIN)
    reintentada = await _una(tid)
    assert reintentada.status == "emitiendo" and reintentada.intento == 2 and reintentada.attempts == 0
    await _emitir_todo(tid)
    assert (await _una(tid)).status == "emitida"
    proveedor = type(await _construir_falso(monkeypatch))
    assert proveedor.llaves == [f"{fila.id}:1", f"{fila.id}:2"] and not proveedor.consultas  # llave nueva: no hay qué consultar


async def test_agotar_reintentos_pide_revision_y_solo_se_descarta_tras_consultar(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_invoicing import emision, facturas

    from core.shared.tenant import tenant_scope

    avisos = capturar_avisos(monkeypatch, lambda _t, spec: spec.event_key)
    tid = await _con_proveedor(monkeypatch, ["tiempo_agotado"])
    await _sql(tid, "update pack_invoicing_invoices set attempts = :n", n=emision.MAX_INTENTOS - 1)
    await _emitir_todo(tid)
    fila = await _una(tid)
    assert fila.status == "requiere_revision" and fila.pending_reason == "reintentos_agotados"
    assert avisos == ["invoicing.reintentos_agotados"]
    async with tenant_scope(tid):
        with pytest.raises(facturas.TransicionInvalida) as exc:
            await facturas.descartar(fila.id, ADMIN, "no lo necesito")
        assert exc.value.codigo == "sin_consulta"  # el proveedor pudo haberla emitido
        await facturas.declarar_verificado(fila.id, ADMIN)
        await facturas.descartar(fila.id, ADMIN, "verifiqué en el portal que no existe")
    assert (await _una(tid)).status == "descartada"


async def test_un_proveedor_sin_consulta_por_llave_no_recibe_un_reenvio(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    tid = await _con_proveedor(monkeypatch, ["tiempo_agotado", object()], soporta_consulta_por_llave=False)
    await _emitir_todo(tid)
    await _adelantar(tid)
    await _emitir_todo(tid)
    fila = await _una(tid)
    assert fila.status == "requiere_revision" and fila.pending_reason == "sin_consulta_por_llave"
    assert len(type(await _construir_falso(monkeypatch)).llaves) == 1  # nunca se reenvió


async def test_un_documento_de_otro_emisor_va_a_revision_sin_adoptarse(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    tid = await _con_proveedor(monkeypatch, ["proveedor_inconsistente"])
    await _emitir_todo(tid)
    fila = await _una(tid)
    assert fila.status == "requiere_revision" and fila.pending_reason == "reintentos_agotados"
    assert fila.number is None and fila.provider_number is None


async def test_una_excepcion_inesperada_no_filtra_datos_ni_deja_la_fila_colgada(monkeypatch, caplog) -> None:  # type: ignore[no-untyped-def]
    tid = await _con_proveedor(monkeypatch, [])

    async def _explota(self: Any, doc: Any) -> Any:
        raise ValueError("cliente Ana Pérez 1020304050 ana@correo.example.test")

    monkeypatch.setattr(_Proveedor, "emitir", _explota)
    await _emitir_todo(tid)
    fila = await _una(tid)
    assert fila.status == "emitiendo" and fila.last_error == "proveedor_no_disponible" and fila.locked_until is None
    assert "1020304050" not in caplog.text and "ana@correo" not in caplog.text


async def test_la_migracion_rechaza_motivos_desconocidos() -> None:
    tid = await _negocio()
    await _config(tid)
    await _evento(tid, "order.paid", _payload(await _cliente(tid)))
    with pytest.raises((IntegrityError, DBAPIError)):
        await _sql(tid, "update pack_invoicing_invoices set pending_reason = 'inventado'")


async def test_ruta_de_barrido_regenera_el_pdf_perdido_de_un_comprobante() -> None:
    from pack_invoicing import emision

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _config(tid, mode="automatico")
    await _evento(tid, "order.paid", _payload(await _cliente(tid)))
    await _emitir_todo(tid)
    await _sql(tid, "update pack_invoicing_invoices set pdf_key = null, updated_at = now() - interval '10 minutes'")
    async with tenant_scope(tid):
        assert await emision.barrer_archivos() == 1
    assert (await _una(tid)).pdf_key


async def test_un_worker_con_el_candado_vencido_no_marca_emitida_la_fila_de_otro(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Fencing: si otro worker reclama la fila mientras este emite (cambia `attempts`), este pierde y no deja número."""
    from pack_invoicing import emision

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _config(tid, mode="automatico")
    await _evento(tid, "order.paid", _payload(await _cliente(tid)))
    original = emision.emitir_interno

    async def _con_otro_worker(doc, *, session=None):  # type: ignore[no-untyped-def]
        await _sql(tid, "update pack_invoicing_invoices set attempts = attempts + 1")  # el otro worker la reclamó
        return await original(doc, session=session)

    monkeypatch.setattr(emision, "emitir_interno", _con_otro_worker)
    async with tenant_scope(tid):
        (invoice_id,) = await emision.reclamar()
        await emision.emitir_una(invoice_id)
    despues = await _una(tid)
    assert despues.status == "emitiendo" and despues.number is None and despues.pdf_key is None


async def test_un_proceso_que_muere_en_cada_intento_termina_en_revision_con_aviso(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_invoicing import emision

    from core.shared.tenant import tenant_scope

    avisos = capturar_avisos(monkeypatch, lambda _t, spec: spec.event_key)
    tid = await _negocio()
    await _config(tid, mode="automatico")
    await _evento(tid, "order.paid", _payload(await _cliente(tid)))
    await _sql(tid, "update pack_invoicing_invoices set attempts = :n, locked_until = now() - interval '1 minute'", n=emision.MAX_INTENTOS)
    async with tenant_scope(tid):
        assert await emision.agotar_colgadas() == 1
    fila = await _una(tid)
    assert fila.status == "requiere_revision" and fila.pending_reason == "reintentos_agotados"
    assert avisos == ["invoicing.reintentos_agotados"]


async def test_el_pdf_regenerado_conserva_la_fecha_de_emision() -> None:
    from pack_invoicing import emision


    tid = await _negocio()
    await _config(tid, mode="automatico")
    await _evento(tid, "order.paid", _payload(await _cliente(tid)))
    await _emitir_todo(tid)
    fila = await _una(tid)
    assert fila.issued_at is not None
    doc = emision.documento_de(fila, emisor=fila.issuer, prefijo=fila.prefix, numero=str(fila.number))
    assert doc.issued_at == fila.issued_at.isoformat()
