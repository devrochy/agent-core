"""Tools del agente de facturación (ADR-0221 §16, HU-FAC-04 parte 2).

Tres tools, todas acotadas al `customer_id` del `ToolContext` (lo fija el core; el modelo no lo elige) y nunca a un
documento, correo o teléfono que escriba el cliente:

- `registrar_datos_fiscales_cliente`: guarda los datos que da el cliente en SUS facturas `esperando_datos` y en su perfil.
- `consultar_factura`: estado, número y, solo en la conversación de la compra o con identidad verificada, el detalle.
- `reenviar_factura`: un enlace de descarga nuevo, en el mismo turno (`_safe_append`); la tool no envía por su cuenta.

Ninguna emite, anula, aprueba ni recibe montos, `invoice_id` o destino. Como la validación de argumentos de los packs es
un paso aparte (ADR-0218), cada handler IGNORA los campos de más y registra solo sus nombres. Un error de negocio se
devuelve como resultado: una excepción apagaría el pack para el negocio.
"""

from __future__ import annotations

import functools
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any, ClassVar

from sqlalchemy import select, update

from core.db.session import get_session
from core.mcp.types import BaseSkill, MCPTool, ToolContext
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from pack_invoicing import archivos, datos_cliente, facturas
from pack_invoicing.datos import ACCION_EMPRESA, ACCION_PERSONA
from pack_invoicing.documento import COMPROBANTE_INTERNO, SIMULADO, limpio
from pack_invoicing.estados import (
    DESCARTADA,
    EMITIDA,
    EMITIENDO,
    ESPERANDO_DATOS,
    PENDIENTE_APROBACION,
)
from pack_invoicing.models import Factura, utcnow

log = get_logger(__name__)

TOOL_REGISTRAR = "registrar_datos_fiscales_cliente"
TOOL_CONSULTAR = "consultar_factura"
TOOL_REENVIAR = "reenviar_factura"
ACTOR_AGENTE = "agent:invoicing"

MAX_REENVIOS = 3
ESPERA_REENVIO = timedelta(minutes=5)
MAX_FACTURAS = 5  # las que se listan de una vez
_TOPE_CAMPO = {"tipo_documento": 10, "documento": 40, "nombre": 160, "correo": 254, "direccion": 300, "telefono": 40}
# De la clave que ve el modelo a la de la factura (`customer_data`) y de la factura a la del modelo.
_A_FACTURA = {"tipo_documento": "tax_id_type", "documento": "tax_id", "nombre": "name", "correo": "email", "direccion": "address", "telefono": "phone"}
_AL_MODELO = {v: k for k, v in _A_FACTURA.items()} | {"contact": "contacto"}
_ESTADO_VISIBLE = {
    ESPERANDO_DATOS: "esperando los datos del cliente",
    PENDIENTE_APROBACION: "en revisión del negocio",
    EMITIENDO: "emitiéndose",
    EMITIDA: "emitida",
    DESCARTADA: "no se va a emitir",
}
_RE_NO_ALFANUMERICO = re.compile(r"[^A-Z0-9]")


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("facturación: usar dentro de tenant_scope()")
    return tenant_id


def _palabra(document_type: str | None) -> str:
    """«Comprobante» nunca se llama «factura electrónica» (un comprobante interno no lo es)."""
    if document_type == COMPROBANTE_INTERNO:
        return "comprobante"
    return "documento de prueba" if document_type == SIMULADO else "factura"


def _verificada(context: ToolContext) -> bool:
    """La identidad del cliente la verifica el proveedor del canal (WhatsApp, Telegram): el core solo emite
    `customer_external_id` en esos canales. En chat web o correo la declara el visitante y no prueba nada."""
    return bool((context.identidad_cliente or {}).get("customer_external_id"))


def _detalle_permitido(fila: Factura, context: ToolContext) -> bool:
    """El enlace y los datos personales solo van a la conversación de la compra o con identidad verificada."""
    return (fila.conversation_id is not None and fila.conversation_id == context.conversation_id) or _verificada(context)


def _ignorados(tool: str, args: dict[str, Any], permitidos: frozenset[str]) -> None:
    """Un modelo que pasa `invoice_id`, un destino, un monto o un número no cambia nada: se ignora y se anota el nombre."""
    extra = [k for k in args if k not in permitidos]
    if extra:
        # Los nombres los inventa el modelo y el core los trata como posible dato del cliente: solo se cuenta.
        log.info("invoicing_tool_campos_ignorados", tool=tool, cantidad=len(extra))


async def _fila_actual(invoice_id: uuid.UUID) -> Factura:
    async with get_session() as session:
        return (
            await session.execute(select(Factura).where(Factura.id == invoice_id, Factura.tenant_id == _tenant()))
        ).scalar_one()


def _clave(texto: str) -> str:
    return _RE_NO_ALFANUMERICO.sub("", limpio(texto).upper())


def _enmascarar(valor: str) -> str:
    """Deja a la vista como mucho un tercio del final (3 como máximo): un documento corto no sale casi entero."""
    visibles = min(3, len(valor) // 3)
    return "*" * min(len(valor) - visibles, 6) + (valor[-visibles:] if visibles else "")


def _correo_enmascarado(correo: str) -> str:
    usuario, _, dominio = correo.partition("@")
    return f"{usuario[:1]}***@{dominio}" if dominio else _enmascarar(correo)


async def _del_cliente(customer_id: uuid.UUID) -> list[Factura]:
    """Las facturas del cliente del contexto, de la más nueva a la más vieja. El filtro es por `customer_id` y negocio."""
    async with get_session() as session:
        return list(
            (
                await session.execute(
                    select(Factura)
                    .where(Factura.tenant_id == _tenant(), Factura.customer_id == customer_id)
                    .order_by(Factura.created_at.desc())
                    .limit(20)
                )
            ).scalars()
        )


def _elegir(filas: list[Factura], referencia: str) -> list[Factura]:
    """La referencia es el número público de la factura o del pedido. No identifica a nadie: lo que acota es el cliente."""
    if not referencia.strip():
        return filas
    buscada = _clave(referencia)
    if not buscada:
        return []  # una referencia sin letras ni números no identifica nada: nunca equivale a «todas»
    return [f for f in filas if buscada in {_clave(f.provider_number or ""), _clave(f.order_number or "")} - {""}]


def _faltan(fila: Factura) -> list[str]:
    return [_AL_MODELO.get(c, c) for c in datos_cliente.faltantes(fila.customer_data or {}, fila.document_type)]


def _entrega(fila: Factura) -> dict[str, Any]:
    """Lo que el servidor sabe de la entrega: «enviada» solo si ya se encoló al canal. Nunca se afirma más."""
    estado = {"entregada": "enviada", "fallida": "no_enviada", "reintentar": "reintentando", "en_pagina": "en_la_pagina_del_pedido"}.get(fila.delivery_state, "pendiente")
    salida: dict[str, Any] = {"estado": estado}
    if fila.delivery_state == "fallida" and fila.delivery_error:
        salida["motivo"] = fila.delivery_error
    return salida


def _resumen(fila: Factura, *, detalle: bool) -> dict[str, Any]:
    salida: dict[str, Any] = {
        "documento": _palabra(fila.document_type),
        "estado": _ESTADO_VISIBLE.get(fila.status, "en revisión del negocio"),
    }
    if fila.provider_number:
        salida["numero"] = fila.provider_number
    if fila.order_number:
        salida["pedido"] = fila.order_number
    if not detalle:
        return salida
    salida["total"] = float(fila.total)
    if fila.status == ESPERANDO_DATOS:
        salida["faltan"] = _faltan(fila)
        datos = fila.customer_data or {}
        guardados = {
            k: v
            for k, v in {
                "tipo_documento": datos.get("tax_id_type"),
                "documento": _enmascarar(datos["tax_id"]) if datos.get("tax_id") else None,
                "nombre": (datos.get("name") or "")[:40],
                "correo": _correo_enmascarado(datos["email"]) if datos.get("email") else None,
            }.items()
            if v
        }
        if guardados:
            salida["datos_guardados"] = guardados  # enmascarados: se confirman, no se repiten completos
    if fila.status == EMITIDA:
        salida["entrega"] = _entrega(fila)
    return salida


def _seguro(tool: str) -> Callable[[Callable[..., Awaitable[dict[str, Any]]]], Callable[..., Awaitable[dict[str, Any]]]]:
    """Una excepción de una tool apaga el pack para el negocio: lo inesperado vuelve como error de negocio, sin datos."""

    def decorador(funcion: Callable[..., Awaitable[dict[str, Any]]]) -> Callable[..., Awaitable[dict[str, Any]]]:
        @functools.wraps(funcion)
        async def envuelta(self: Any, args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
            try:
                return await funcion(self, args if isinstance(args, dict) else {}, context)
            except Exception as exc:
                log.error("invoicing_tool_fallo", tool=tool, error=type(exc).__name__)
                return {"error": "no_disponible", "hint": "No pude consultarlo ahora. Dile al cliente que lo intente en un momento."}

        return envuelta

    return decorador


class FacturacionSkill(BaseSkill):
    name = "facturacion"
    description = "Datos de facturación del cliente, estado de su factura y reenvío del documento"
    keywords: ClassVar[list[str]] = ["factura", "facturación", "comprobante", "nit"]

    # ───────────────────────── registrar_datos_fiscales_cliente ─────────────────────────

    @_seguro(TOOL_REGISTRAR)
    async def registrar(self, args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        _ignorados(TOOL_REGISTRAR, args, frozenset({*_TOPE_CAMPO, "consumidor_final"}))
        # Solo las de ESTA conversación (o con identidad verificada): quien escribe en un chat anónimo no cambia el NIT, el
        # correo ni la razón social de una factura que nació en otra conversación.
        esperando = [
            f for f in await _del_cliente(context.customer_id) if f.status == ESPERANDO_DATOS and _detalle_permitido(f, context)
        ]
        if not esperando:
            return {"registrado": False, "error": "sin_factura_esperando_datos", "hint": "No hay una factura esperando datos de este cliente."}
        if args.get("consumidor_final") is True:
            return await self._consumidor_final(esperando)
        crudos = {k: args.get(k) for k in _TOPE_CAMPO if args.get(k) not in (None, "")}
        largos = sorted(k for k, v in crudos.items() if len(str(v)) > _TOPE_CAMPO[k])
        if largos:
            return {"registrado": False, "error": "datos_invalidos", "campos": largos}
        cambios = datos_cliente.limpiar({_A_FACTURA[k]: v for k, v in crudos.items()})
        if not cambios:
            return {"registrado": False, "error": "sin_datos", "faltan": _faltan(esperando[0])}
        if errores := datos_cliente.invalidos(cambios):
            return {"registrado": False, "error": "datos_invalidos", "campos": sorted(_AL_MODELO[k] for k in errores)}
        estados: list[str] = []
        faltan: list[str] = []
        for fila in esperando:
            try:
                hacia, pendientes = await facturas.registrar_datos(fila.id, cambios, actor=ACTOR_AGENTE)
            except facturas.TransicionInvalida as exc:
                if exc.codigo == "datos_invalidos":
                    return {"registrado": False, "error": "datos_invalidos", "campos": sorted(_AL_MODELO.get(c, c) for c in exc.campos)}
                if exc.codigo == "apagada":
                    return {"registrado": False, "error": "facturacion_apagada", "hint": "El negocio no está facturando ahora; no prometas el documento."}
                continue  # otro proceso la movió: no es un error del cliente
            estados.append(hacia)
            faltan = faltan or [_AL_MODELO.get(c, c) for c in pendientes]
        if not estados:
            return {"registrado": False, "error": "estado", "hint": "La factura ya no espera datos."}
        await self._copiar_al_perfil(context, cambios, (await _fila_actual(esperando[0].id)).customer_data.get("tax_id_type"))
        if faltan:
            return {"registrado": True, "completos": False, "faltan": faltan}
        return {
            "registrado": True,
            "completos": True,
            "emision": "en_proceso" if EMITIENDO in estados else "en_revision_del_negocio",
        }

    async def _consumidor_final(self, esperando: list[Factura]) -> dict[str, Any]:
        hechas = 0
        for fila in esperando:
            try:
                await facturas.consumidor_final(fila.id, actor=ACTOR_AGENTE)
                hechas += 1
            except facturas.TransicionInvalida as exc:
                if exc.codigo == "consumidor_final_no_permitido":
                    return {
                        "registrado": False,
                        "error": "consumidor_final_no_permitido",
                        "hint": "El negocio no emite a consumidor final: explícale que necesita sus datos para facturar.",
                    }
                if exc.codigo == "apagada":
                    return {"registrado": False, "error": "facturacion_apagada"}
        if not hechas:
            return {"registrado": False, "error": "estado", "hint": "La factura ya no espera datos."}
        return {"registrado": True, "consumidor_final": True, "completos": True}

    async def _copiar_al_perfil(self, context: ToolContext, cambios: dict[str, str], tipo_documento: str | None = None) -> None:
        """Copia al perfil del core, por la puerta única `guardar()`, solo para reutilizarlos en otra compra. La factura ya
        tiene su copia (base legal: la obligación de facturar); esto queda sujeto al aviso de tratamiento de datos."""
        perfil = {
            clave: cambios[de]
            for de, clave in (("tax_id_type", "tipo_documento"), ("tax_id", "id_document"), ("name", "name"), ("email", "email"))
            if cambios.get(de)
        }
        if not perfil:
            return
        from core.datos_cliente.guardar import guardar as guardar_datos
        from core.memory.facts import HechoInvalido, NamespaceNoConcedido

        accion = ACCION_EMPRESA if (tipo_documento or perfil.get("tipo_documento")) == "nit" else ACCION_PERSONA
        try:
            await guardar_datos(
                context.customer_id, perfil, accion=accion, source="tool", concedidos=context.write_namespaces, agent_id=context.agent_id
            )
        except NamespaceNoConcedido:
            log.info("invoicing_perfil_no_concedido", n=len(perfil))
        except HechoInvalido:
            log.warning("invoicing_perfil_dato_no_admitido", claves=sorted(perfil))
        except Exception as exc:  # la factura ya quedó guardada y es la fuente: la copia es un extra
            log.warning("invoicing_perfil_fallo", error=type(exc).__name__)

    # ───────────────────────── consultar_factura ─────────────────────────

    @_seguro(TOOL_CONSULTAR)
    async def consultar(self, args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        _ignorados(TOOL_CONSULTAR, args, frozenset({"referencia"}))
        todas = await _del_cliente(context.customer_id)
        if not todas:
            return {"found": False, "hint": "Este cliente no tiene facturas ni comprobantes."}
        referencia = str(args.get("referencia") or "")[:40]
        elegidas = _elegir(todas, referencia)
        if not elegidas:
            return {"found": False, "hint": "No encontré un documento con ese número para este cliente."}
        elegidas = elegidas[:MAX_FACTURAS]
        return {
            "found": True,
            "facturas": [_resumen(f, detalle=_detalle_permitido(f, context)) for f in elegidas],
            "hay_mas_de_una": len(elegidas) > 1,
        }

    # ───────────────────────── reenviar_factura ─────────────────────────

    @_seguro(TOOL_REENVIAR)
    async def reenviar(self, args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        _ignorados(TOOL_REENVIAR, args, frozenset({"referencia"}))
        emitidas = [f for f in await _del_cliente(context.customer_id) if f.status == EMITIDA and f.pdf_key]
        elegidas = _elegir(emitidas, str(args.get("referencia") or "")[:40])
        if not elegidas:
            return {"enlace_nuevo": False, "error": "sin_documento_emitido", "hint": "Todavía no hay un documento emitido para reenviar."}
        if len(elegidas) > 1 and not str(args.get("referencia") or "")[:40].strip():
            return {
                "enlace_nuevo": False,
                "error": "elegir_documento",
                "opciones": [_resumen(f, detalle=False) for f in elegidas[:MAX_FACTURAS]],
                "hint": "Pregúntale cuál: por el número del documento o del pedido.",
            }
        fila = elegidas[0]
        if not _detalle_permitido(fila, context):
            return {
                "enlace_nuevo": False,
                "error": "no_disponible_en_este_chat",
                "hint": "Por seguridad solo se entrega desde la conversación de la compra o con el número verificado.",
            }
        enlace = archivos.enlace(await archivos.slug_del_negocio(), str(fila.pdf_key))
        ahora = utcnow()
        async with get_session() as session:
            tomado = (
                await session.execute(
                    update(Factura)
                    .where(
                        Factura.id == fila.id,
                        Factura.tenant_id == _tenant(),
                        Factura.customer_id == context.customer_id,
                        Factura.status == EMITIDA,
                        Factura.resends < MAX_REENVIOS,
                        (Factura.last_resend_at.is_(None)) | (Factura.last_resend_at < ahora - ESPERA_REENVIO),
                    )
                    .values(resends=Factura.resends + 1, last_resend_at=ahora)
                    .returning(Factura.id)
                )
            ).first()
        if tomado is None:
            # Una sola fila gana: dos peticiones en paralelo no pasan el tope. Se distingue por qué no.
            tope = fila.resends >= MAX_REENVIOS
            return {
                "enlace_nuevo": False,
                "error": "tope_de_reenvios" if tope else "reenvio_reciente",
                "hint": (
                    "Ya se reenvió varias veces: dile que el negocio se lo puede hacer llegar por otro medio."
                    if tope
                    else "Se reenvió hace muy poco: pídele que revise el chat o que espere unos minutos."
                ),
            }
        log.info("invoicing_reenvio", invoice_id=str(fila.id), reenvios=fila.resends + 1)
        palabra = _palabra(fila.document_type)
        numero = f" {fila.provider_number}" if fila.provider_number else ""
        return {
            "enlace_nuevo": True,
            "documento": palabra,
            "vence_en_horas": 24,
            "_safe_append": f"📄 Aquí está tu {palabra}{numero}: {enlace}\nEl enlace vence en 24 horas.",
        }

    # ───────────────────────── herramientas ─────────────────────────

    def get_tools(self) -> list[MCPTool]:
        from pack_invoicing import sandbox

        return [
            MCPTool(
                name=TOOL_REGISTRAR,
                description=(
                    "Guarda los datos de facturación que el cliente te dio (documento, nombre o razón social, correo) en sus "
                    "facturas que esperan datos. Pídelos de a uno y guarda lo que te dé; nunca inventes ni completes un dato. "
                    "Si el cliente no quiere darlos, usa consumidor_final=true. No emite ni recibe montos ni números de factura."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "tipo_documento": {"type": "string", "enum": sorted(datos_cliente.TIPOS_DOCUMENTO), "description": "nit, cc, ce, pasaporte u otro"},
                        "documento": {"type": "string", "maxLength": _TOPE_CAMPO["documento"], "description": "Número de documento, tal como lo escribió el cliente"},
                        "nombre": {"type": "string", "maxLength": _TOPE_CAMPO["nombre"], "description": "Nombre completo o razón social"},
                        "correo": {"type": "string", "maxLength": _TOPE_CAMPO["correo"], "description": "Correo donde recibe la factura"},
                        "direccion": {"type": "string", "maxLength": _TOPE_CAMPO["direccion"], "description": "Dirección, solo si el cliente la da"},
                        "telefono": {"type": "string", "maxLength": _TOPE_CAMPO["telefono"], "description": "Teléfono de contacto, solo si el cliente lo da"},
                        "consumidor_final": {"type": "boolean", "description": "true solo si el cliente dice que no quiere dar sus datos"},
                    },
                    "additionalProperties": False,
                },
                handler=self.registrar,
                side_effects=True,
                simular=sandbox.simular_registrar,
                side_effect="write",
            ),
            MCPTool(
                name=TOOL_CONSULTAR,
                description=(
                    "Responde el estado real de la factura o comprobante del cliente (y qué datos faltan). Úsala cuando pregunte "
                    "por su factura. Nunca inventes el estado ni el número."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "referencia": {"type": "string", "maxLength": 40, "description": "Número de la factura o del pedido (ej. OC-0001), si el cliente tiene varias"},
                    },
                    "additionalProperties": False,
                },
                handler=self.consultar,
                solo_lectura=True,
                side_effect="read",
            ),
            MCPTool(
                name=TOOL_REENVIAR,
                description=(
                    "Genera un enlace nuevo de descarga (vence en 24 horas) del documento ya emitido del cliente y se lo muestra en "
                    "este mismo turno. No tiene destino: va a esta conversación. Hay un tope de reenvíos."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "referencia": {"type": "string", "maxLength": 40, "description": "Número de la factura o del pedido, si el cliente tiene varias"},
                    },
                    "additionalProperties": False,
                },
                handler=self.reenviar,
                # El enlace firmado no se guarda en `audit_log`: quedaría legible para el personal mucho después de vencer.
                resumen_de_auditoria=lambda r: {k: v for k, v in r.items() if k != "_safe_append"},
                side_effects=True,
                simular=sandbox.simular_reenviar,
                side_effect="write",
            ),
        ]

