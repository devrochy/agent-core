"""Transiciones de una factura que decide una persona (ADR-0221 §12, HU-FAC-03).

Toda transición es un `UPDATE … WHERE status = <desde> [AND …]` con `rowcount == 1`: dos aprobaciones simultáneas de la
misma factura dejan una sola ganadora y la otra no hace nada. Antes de escribir se comprueba en `estados.puede_pasar`
que la transición exista; cualquier otra se rechaza con un código estable. Encender la facturación no es necesario para
descartar o completar datos, pero sí para **entrar a `emitiendo`** (aprobar, completar con modo automático, reintentar):
apagarla solo impide emisiones nuevas (ADR-0221 §13 y §20).

Todo dentro de `tenant_scope`. Ningún dato del cliente ni credencial sale en un error o en la auditoría.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select, update

from core.db.session import get_session
from core.shared.audit import record_audit
from core.shared.tenant import get_current_tenant_id
from pack_invoicing import datos_cliente, destino
from pack_invoicing import emisor as emisor_
from pack_invoicing.documento import limpio
from pack_invoicing.estados import (
    CONSULTA_NO_ENCONTRADA,
    DESCARTADA,
    EMITIDA,
    EMITIENDO,
    ESPERANDO_DATOS,
    MOTIVOS_CON_CONSULTA,
    PENDIENTE_APROBACION,
    RECHAZADA,
    REQUIERE_REVISION,
    puede_pasar,
)
from pack_invoicing.models import Factura, utcnow

ACTOR_SISTEMA = "system:invoicing"


class TransicionInvalida(Exception):
    """La acción no se puede hacer. `codigo`: `no_existe`, `estado`, `apagada`, `sin_consulta`, `datos_invalidos`,
    `consumidor_final_no_permitido`. `campos` solo en `datos_invalidos` (`{campo: motivo}`)."""

    def __init__(self, codigo: str, campos: dict[str, str] | None = None) -> None:
        super().__init__(codigo)
        self.codigo = codigo
        self.campos = campos or {}


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("facturación: usar dentro de tenant_scope()")
    return tenant_id


async def _fila(session, invoice_id: uuid.UUID) -> Factura:  # type: ignore[no-untyped-def]
    fila = (
        await session.execute(select(Factura).where(Factura.id == invoice_id, Factura.tenant_id == _tenant()))
    ).scalar_one_or_none()
    if fila is None:
        raise TransicionInvalida("no_existe")  # una factura de otro negocio no existe para este
    return fila


async def _aplicar(session, fila: Factura, hacia: str, valores: dict[str, Any]) -> None:  # type: ignore[no-untyped-def]
    """`UPDATE … WHERE status = <el que leí> AND pending_reason IS NOT DISTINCT FROM <el que leí>`: si otro cambió la fila
    entre la lectura y la escritura, no pasa nada y se informa (`estado`)."""
    resultado = await session.execute(
        update(Factura)
        .where(
            Factura.id == fila.id,
            Factura.tenant_id == _tenant(),
            Factura.status == fila.status,
            Factura.pending_reason.is_not_distinct_from(fila.pending_reason),
        )
        .values(status=hacia, updated_at=utcnow(), **valores)
    )
    if resultado.rowcount != 1:
        raise TransicionInvalida("estado")


async def _exigir_encendida() -> emisor_.AjustesVista:
    vista = await emisor_.obtener()
    if not vista.enabled:
        raise TransicionInvalida("apagada")  # apagar la facturación impide entrar a `emitiendo`
    from core.plugin_manager import plugin_manager

    if await plugin_manager.is_disabled_for_tenant(_tenant(), "pack_invoicing"):
        raise TransicionInvalida("apagada")  # el pack falló en una tool y está marcado para este negocio
    return vista


def _encolar(invoice_id: uuid.UUID) -> None:
    from pack_invoicing.jobs import encolar_emision

    encolar_emision(_tenant(), invoice_id)


async def aprobar(invoice_id: uuid.UUID, admin_id: uuid.UUID) -> None:
    """`pendiente_aprobacion → emitiendo`. Solo una de dos aprobaciones simultáneas pasa."""
    await _exigir_encendida()
    async with get_session() as session:
        fila = await _fila(session, invoice_id)
        if fila.status != PENDIENTE_APROBACION or fila.pending_reason is not None:
            raise TransicionInvalida("estado")
        await _aplicar(
            session,
            fila,
            EMITIENDO,
            {"approved_by": admin_id, "next_attempt_at": utcnow(), "locked_until": None, "last_error": None},
        )
    await record_audit(actor=f"admin:{admin_id}", action="invoicing_invoice_approved", input_data={"invoice_id": str(invoice_id)})
    _encolar(invoice_id)


async def descartar(invoice_id: uuid.UUID, admin_id: uuid.UUID, motivo: str) -> None:
    """El dueño decide no facturar. Con `reintentos_agotados` o `sin_consulta_por_llave` solo si hay una consulta
    registrada que confirme que el proveedor no tiene el documento: descartar una emitida dejaría un documento vivo ante
    la DIAN marcado `descartada` aquí."""
    motivo = limpio(motivo)[:200]
    if not motivo:
        raise TransicionInvalida("datos_invalidos", {"reason": "requerido"})
    async with get_session() as session:
        fila = await _fila(session, invoice_id)
        if not puede_pasar(
            fila.status, DESCARTADA, pending_reason=fila.pending_reason, consulta_resultado=fila.consulta_resultado
        ):
            codigo = "sin_consulta" if fila.status == REQUIERE_REVISION and fila.pending_reason in MOTIVOS_CON_CONSULTA else "estado"
            raise TransicionInvalida(codigo)
        await _aplicar(session, fila, DESCARTADA, {"discarded_reason": motivo, "discarded_by": admin_id, "locked_until": None})
    await record_audit(actor=f"admin:{admin_id}", action="invoicing_invoice_discarded", input_data={"invoice_id": str(invoice_id)})


async def _salir_de_esperando(
    session, fila: Factura, datos: dict[str, Any], *, vista: emisor_.AjustesVista  # type: ignore[no-untyped-def]
) -> str:
    """Reevalúa una factura `esperando_datos` con `datos` ya completos. El modo que rige es el vigente HOY."""
    hacia = destino.estado_al_completar(vista.mode, fila.payment_method)
    valores: dict[str, Any] = {"customer_data": datos, "pending_reason": None, "datos_hasta": None}
    if hacia == EMITIENDO:
        valores["next_attempt_at"] = utcnow()
    await _aplicar(session, fila, hacia, valores)
    return hacia


async def completar_datos(invoice_id: uuid.UUID, cambios: dict[str, Any], *, actor: str = ACTOR_SISTEMA) -> str:
    """Suma `cambios` a los datos del cliente de una factura `esperando_datos` y la reevalúa. Devuelve el estado nuevo
    (`pendiente_aprobacion` o `emitiendo`); si siguen faltando datos lo informa y no cambia nada."""
    nuevos = datos_cliente.limpiar(cambios)
    errores = datos_cliente.invalidos(nuevos)
    if errores:
        raise TransicionInvalida("datos_invalidos", errores)
    vista = await emisor_.obtener()
    async with get_session() as session:
        fila = await _fila(session, invoice_id)
        if fila.status != ESPERANDO_DATOS:
            raise TransicionInvalida("estado")
        datos = {**(fila.customer_data or {}), **nuevos}
        if faltan := datos_cliente.faltantes(datos, fila.document_type):
            raise TransicionInvalida("datos_invalidos", {c: "requerido" for c in faltan})
        if destino.estado_al_completar(vista.mode, fila.payment_method) == EMITIENDO and not vista.enabled:
            raise TransicionInvalida("apagada")
        hacia = await _salir_de_esperando(session, fila, datos, vista=vista)
    await record_audit(actor=actor, action="invoicing_invoice_data_completed", input_data={"invoice_id": str(invoice_id), "fields": sorted(nuevos)})
    if hacia == EMITIENDO:
        _encolar(invoice_id)
    return hacia


async def registrar_datos(invoice_id: uuid.UUID, cambios: dict[str, Any], *, actor: str = ACTOR_SISTEMA) -> tuple[str, list[str]]:
    """El cliente da sus datos de a poco (HU-FAC-04): suma `cambios` a los de una factura `esperando_datos` y los GUARDA
    aunque aún falten otros. Si ya están completos, reevalúa como `completar_datos` y devuelve el estado nuevo con la lista
    vacía; si no, devuelve `esperando_datos` y los campos que faltan. Un formato inválido no guarda nada."""
    nuevos = datos_cliente.limpiar(cambios)
    errores = datos_cliente.invalidos(nuevos)
    if errores:
        raise TransicionInvalida("datos_invalidos", errores)
    vista = await emisor_.obtener()
    async with get_session() as session:
        # `FOR UPDATE`: dos mensajes seguidos del cliente se atienden uno tras otro y ninguno pisa lo que dio el otro.
        fila = (
            await session.execute(select(Factura).where(Factura.id == invoice_id, Factura.tenant_id == _tenant()).with_for_update())
        ).scalar_one_or_none()
        if fila is None:
            raise TransicionInvalida("no_existe")
        if fila.status != ESPERANDO_DATOS:
            raise TransicionInvalida("estado")
        datos = {**(fila.customer_data or {}), **nuevos}
        if faltan := datos_cliente.faltantes(datos, fila.document_type):
            resultado = await session.execute(
                update(Factura)
                .where(Factura.id == fila.id, Factura.tenant_id == _tenant(), Factura.status == ESPERANDO_DATOS)
                .values(customer_data=datos, updated_at=utcnow())
            )
            if getattr(resultado, "rowcount", 0) != 1:
                raise TransicionInvalida("estado")
            hacia = ESPERANDO_DATOS
        else:
            if destino.estado_al_completar(vista.mode, fila.payment_method) == EMITIENDO and not vista.enabled:
                raise TransicionInvalida("apagada")
            hacia = await _salir_de_esperando(session, fila, datos, vista=vista)
            faltan = []
    await record_audit(actor=actor, action="invoicing_invoice_data_registered", input_data={"invoice_id": str(invoice_id), "fields": sorted(nuevos)})
    if hacia == EMITIENDO:
        _encolar(invoice_id)
    return hacia, faltan


async def consumidor_final(invoice_id: uuid.UUID, *, actor: str = ACTOR_SISTEMA) -> str:
    """El cliente se negó a dar sus datos o venció `datos_hasta`: sale a «consumidor final», solo si el negocio lo permite.
    (El tope de monto del consumidor final depende de la decisión legal de F0: aún no hay tope.)"""
    vista = await emisor_.obtener()
    async with get_session() as session:
        fila = await _fila(session, invoice_id)  # primero existe (404), luego se evalúa el permiso
        if not vista.allow_final_consumer:
            raise TransicionInvalida("consumidor_final_no_permitido")
        if fila.status != ESPERANDO_DATOS:
            raise TransicionInvalida("estado")
        previos = fila.customer_data or {}
        datos = {**datos_cliente.CONSUMIDOR_FINAL, **{k: v for k, v in previos.items() if k in ("email", "phone", "address")}}
        if destino.estado_al_completar(vista.mode, fila.payment_method) == EMITIENDO and not vista.enabled:
            raise TransicionInvalida("apagada")
        hacia = await _salir_de_esperando(session, fila, datos, vista=vista)
    await record_audit(actor=actor, action="invoicing_invoice_final_consumer", input_data={"invoice_id": str(invoice_id)})
    if hacia == EMITIENDO:
        _encolar(invoice_id)
    return hacia


async def reintentar(invoice_id: uuid.UUID, admin_id: uuid.UUID) -> None:
    """`rechazada → emitiendo` con una llave de proveedor NUEVA (`<id>:<intento+1>`), o `requiere_revision → emitiendo`
    (`reintentos_agotados`/`sin_consulta_por_llave`, misma llave: el proveedor pudo recibirla). Nunca con
    `monto_no_cuadra` ni `snapshot_desconocido`."""
    await _exigir_encendida()
    async with get_session() as session:
        fila = await _fila(session, invoice_id)
        if not puede_pasar(fila.status, EMITIENDO, pending_reason=fila.pending_reason, consulta_resultado=fila.consulta_resultado):
            raise TransicionInvalida("estado")
        valores: dict[str, Any] = {
            # Tras una revisión el documento pudo llegar al proveedor con la MISMA llave: con `attempts = 1` el próximo
            # intento (el 2.º) consulta antes de reenviar. Tras un rechazo la llave es nueva y se empieza de cero.
            "attempts": 0 if fila.status == RECHAZADA else 1,
            "next_attempt_at": utcnow(),
            "locked_until": None,
            "last_error": None,
            "pending_reason": None,
            # Reintentar es una decisión humana: una transferencia que nunca se aprobó queda aprobada por quien reintenta.
            "approved_by": fila.approved_by or admin_id,
        }
        if fila.status == RECHAZADA:
            valores.update(intento=fila.intento + 1, rejection_code=None, consulta_resultado=None, consultado_at=None)
        await _aplicar(session, fila, EMITIENDO, valores)
    await record_audit(actor=f"admin:{admin_id}", action="invoicing_invoice_retried", input_data={"invoice_id": str(invoice_id)})
    _encolar(invoice_id)


async def declarar_verificado(invoice_id: uuid.UUID, admin_id: uuid.UUID) -> None:
    """El proveedor no permite consultar por llave: el dueño declara que verificó en su portal que NO tiene el documento.
    Queda auditado; habilita descartar o reintentar. Solo con `reintentos_agotados` o `sin_consulta_por_llave`."""
    async with get_session() as session:
        fila = await _fila(session, invoice_id)
        if fila.status != REQUIERE_REVISION or fila.pending_reason not in MOTIVOS_CON_CONSULTA:
            raise TransicionInvalida("estado")
        resultado = await session.execute(
            update(Factura)
            .where(
                Factura.id == fila.id,
                Factura.tenant_id == _tenant(),
                Factura.status == REQUIERE_REVISION,
                Factura.pending_reason == fila.pending_reason,
            )
            .values(consultado_at=utcnow(), consulta_resultado=CONSULTA_NO_ENCONTRADA, updated_at=utcnow())
        )
        if int(getattr(resultado, "rowcount", 0) or 0) != 1:
            raise TransicionInvalida("estado")
    await record_audit(actor=f"admin:{admin_id}", action="invoicing_invoice_provider_verified", input_data={"invoice_id": str(invoice_id)})


async def reenviar_entrega(invoice_id: uuid.UUID, admin_id: uuid.UUID) -> None:
    """El dueño pide enviar de nuevo al cliente una factura cuya entrega `fallida` (HU-FAC-05): vuelve a la cola del cron
    `entregar` con UN intento más. No reinicia el contador: un reinicio repetiría el prefijo de un mensaje fallido y chocaría
    con el índice único del canal."""
    async with get_session() as session:
        fila = await _fila(session, invoice_id)
        if fila.status != EMITIDA or fila.delivery_state != "fallida":
            raise TransicionInvalida("estado")
        resultado = await session.execute(
            update(Factura)
            .where(
                Factura.id == fila.id,
                Factura.tenant_id == _tenant(),
                Factura.status == EMITIDA,
                Factura.delivery_state == "fallida",
            )
            .values(
                delivery_state="reintentar",
                delivery_error=None,
                delivery_next_at=utcnow(),
                delivery_locked_until=None,
                updated_at=utcnow(),
            )
        )
        if int(getattr(resultado, "rowcount", 0) or 0) != 1:
            raise TransicionInvalida("estado")
    await record_audit(actor=f"admin:{admin_id}", action="invoicing_invoice_delivery_retried", input_data={"invoice_id": str(invoice_id)})
