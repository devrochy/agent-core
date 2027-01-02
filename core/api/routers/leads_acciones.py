"""Acciones sobre un segmento de Clientes y consentimiento (HU-CRM-06, ADR-0150).

- `GET  /admin/leads/acciones/plantilla/conexiones`: conexiones de WhatsApp Cloud con sus
  plantillas `MARKETING` aprobadas.
- `POST /admin/leads/acciones/plantilla/vista-previa`: con los mismos filtros de `GET /admin/leads`,
  cuenta destinatarios y excluidos por motivo y guarda el envío en `borrador`.
- `POST /admin/leads/acciones/plantilla/{envio_id}/confirmar` (`Idempotency-Key`): lo confirma.
- `GET  /admin/leads/acciones/plantilla/{envio_id}`: estado del envío.
- `GET/POST /admin/leads/{lead_id}/consentimiento`: consentimiento del cliente para promociones.
  Registrar que aceptó es solo del propietario o el master y no se puede sobre una baja del
  cliente (D-SPEC-33-9); registrar que ya no acepta es de quien tiene Clientes en escritura.
- `GET /admin/leads/{lead_id}/consentimiento-datos` y `POST …/revocar`: aviso de datos; retirar es solo del
  propietario o un admin de plataforma (agent-core#692).

El envío es solo del propietario del negocio o un admin de plataforma (D-SPEC-33-8), y solo con campañas
completas en el plan (Premium y Empresarial, HU-BILL-26): si no, la vista previa y la confirmación responden 409
`plan_feature_not_included` y no se guarda ni sale nada.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import or_, select

from core.admin import envios_segmento as envios
from core.api.deps import Principal, es_owner_o_master, require, require_owner_or_master
from core.api.errors import ApiError
from core.api.plan_limits import plan_limit_error, plan_limit_responses_de
from core.api.routers.leads import FiltroQuery, _consulta, _providers
from core.billing.enforcement import PlanNoIncluye
from core.db.models import ChannelConnection, CustomerConsent
from core.db.session import get_session
from core.security.roles import actua_como_master

router = APIRouter(prefix="/admin/leads", tags=["admin · leads"])


def _error(exc: envios.EnvioError) -> ApiError:
    return ApiError(exc.status, exc.code, exc.message)


def _quien(principal: Principal) -> str:
    # Un admin de plataforma no deja su correo personal a la vista del negocio (como las notas).
    return "Soporte de la plataforma" if actua_como_master(principal.admin) else (principal.admin.email or "")


# ------------------------------------------------------------------ modelos


class PlantillaDeEnvio(BaseModel):
    id: uuid.UUID
    name: str
    language: str
    body: str
    variables: list[str]


class ConexionDeEnvioOut(BaseModel):
    id: uuid.UUID
    label: str
    plantillas: list[PlantillaDeEnvio]
    motivo_pausa: str | None = None


class VariableIn(BaseModel):
    fuente: Literal["fijo", "cliente.nombre"] = "fijo"
    valor: Annotated[str, StringConstraints(max_length=1000)] = ""


class VistaPreviaIn(BaseModel):
    connection_id: uuid.UUID
    template_id: uuid.UUID
    variables: dict[str, VariableIn] = Field(default_factory=dict)


class ExcluidoOut(BaseModel):
    motivo: str
    label: str
    total: int


class VistaPreviaOut(BaseModel):
    envio_id: uuid.UUID | None
    candidatos: int
    elegibles: int
    excluidos: list[ExcluidoOut]
    muestra: list[str]
    texto: str
    costo_creditos: str
    tope: int
    limite_diario: int | None
    bloqueo: Literal["sin_destinatarios", "tope", "envio_en_curso"] | None
    expira: datetime | None


class FallaOut(BaseModel):
    cliente: str
    motivo: str


class EnvioOut(BaseModel):
    id: uuid.UUID
    estado: str
    plantilla: str
    total: int
    creado_por: str
    created_at: datetime
    confirmed_at: datetime | None
    finished_at: datetime | None
    conteo: dict[str, int]
    fallas: list[FallaOut]


class ConsentimientoItem(BaseModel):
    estado: str
    origen: str
    evidencia: str
    quien: str
    created_at: datetime


class ConsentimientoOut(BaseModel):
    estado: Literal["otorgado", "revocado", "sin_registro"]
    historial: list[ConsentimientoItem]


class ConsentimientoIn(BaseModel):
    estado: Literal["otorgado", "revocado"]
    como: Literal["en_el_local", "por_telefono", "por_escrito", "otro"]
    evidencia: Annotated[str, StringConstraints(strip_whitespace=True, max_length=400)] = ""


_COMO = {
    "en_el_local": "En el local",
    "por_telefono": "Por teléfono",
    "por_escrito": "Por escrito",
    "otro": "Otro",
}


# ------------------------------------------------------------------ plantilla a un segmento


@router.get("/acciones/plantilla/conexiones", response_model=list[ConexionDeEnvioOut])
async def conexiones_para_envio(
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> list[ConexionDeEnvioOut]:
    """Conexiones de WhatsApp del negocio (Cloud o Twilio) con sus plantillas de marketing aprobadas."""
    require_owner_or_master(principal)
    tenant_id = principal.tenant_id
    async with get_session() as session:
        conexiones = (
            await session.execute(
                select(ChannelConnection)
                .where(
                    ChannelConnection.tenant_id == tenant_id,
                    ChannelConnection.deleted_at.is_(None),
                    ChannelConnection.channel == "whatsapp",
                    or_(ChannelConnection.meta_connection_id.is_not(None), ChannelConnection.provider == "twilio"),
                )
                .order_by(ChannelConnection.created_at)
                .limit(50)
            )
        ).scalars().all()
    salida = []
    for c in conexiones:
        plantillas = await envios.plantillas_de_la_conexion(tenant_id, c.id, c.provider, c.meta_connection_id)
        salida.append(
            ConexionDeEnvioOut(
                id=c.id,
                label=c.label or c.external_id,
                motivo_pausa=await envios.motivo_pausa_de_conexion(c),
                plantillas=[
                    PlantillaDeEnvio(id=t.id, name=t.nombre, language=t.idioma, body=t.texto({}), variables=t.placeholders)
                    for t in plantillas
                ],
            )
        )
    return salida


@router.post(
    "/acciones/plantilla/vista-previa", response_model=VistaPreviaOut, responses=plan_limit_responses_de(funcion=True)
)
async def vista_previa_de_envio(
    body: VistaPreviaIn,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
    q: Annotated[str | None, Query()] = None,
    channel: Annotated[str | None, Query()] = None,
    connection_id: Annotated[uuid.UUID | None, Query()] = None,
    lead_id: Annotated[uuid.UUID | None, Query(description="Solo este cliente.")] = None,
    filtro: FiltroQuery = None,
) -> VistaPreviaOut:
    """Cuántos clientes del filtro recibirían la plantilla y por qué quedan fuera los demás.
    Todavía no sale nada: si hay a quién enviar, el envío queda en borrador por 10 minutos."""
    require_owner_or_master(principal)
    tenant_id = principal.tenant_id
    enabled, _ = await _providers(principal)
    consulta = await _consulta(
        tenant_id,
        enabled=enabled,
        q=q,
        channel=channel,
        connection_id=connection_id,
        filtro=filtro,
        customer_id=lead_id,
    )
    try:
        vista = await envios.vista_previa(
            tenant_id=tenant_id,
            admin_id=principal.admin.id,
            admin_label=_quien(principal),
            consulta=consulta,
            filtro={
                "q": q,
                "channel": channel,
                "connection_id": str(connection_id) if connection_id else None,
                "lead_id": str(lead_id) if lead_id else None,
                "filtro": filtro or [],
            },
            connection_id=body.connection_id,
            template_id=body.template_id,
            variables={k: v.model_dump() for k, v in body.variables.items()},
        )
    except envios.EnvioError as exc:
        raise _error(exc) from exc
    except PlanNoIncluye as exc:  # campañas completas (HU-BILL-26): no se guardó el borrador
        raise plan_limit_error(exc) from exc
    return VistaPreviaOut(
        envio_id=vista.envio_id,
        candidatos=vista.candidatos,
        elegibles=vista.elegibles,
        excluidos=[
            ExcluidoOut(motivo=m, label=envios.MOTIVOS.get(m, m), total=n)
            for m, n in sorted(vista.excluidos.items(), key=lambda kv: -kv[1])
        ],
        muestra=vista.muestra,
        texto=vista.texto,
        costo_creditos=vista.costo_creditos,
        tope=vista.tope,
        limite_diario=vista.limite_diario,
        bloqueo=vista.bloqueo,  # type: ignore[arg-type]
        expira=vista.expira,
    )


@router.post(
    "/acciones/plantilla/{envio_id}/confirmar",
    response_model=EnvioOut,
    status_code=202,
    responses=plan_limit_responses_de(funcion=True),
)
async def confirmar_envio(
    envio_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=200)],
) -> EnvioOut:
    """Confirma el envío de la vista previa. Repetir con la misma clave no envía dos veces."""
    require_owner_or_master(principal)
    try:
        await envios.confirmar(
            tenant_id=principal.tenant_id,
            admin_id=principal.admin.id,
            envio_id=envio_id,
            idempotency_key=idempotency_key,
        )
        return await _envio(principal.tenant_id, envio_id)
    except envios.EnvioError as exc:
        raise _error(exc) from exc
    except PlanNoIncluye as exc:  # campañas completas (HU-BILL-26): no sale nada
        raise plan_limit_error(exc) from exc


@router.get("/acciones/plantilla/{envio_id}", response_model=EnvioOut)
async def ver_envio(
    envio_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> EnvioOut:
    """Estado del envío: pendientes, omitidos y, de los encolados, lo que reporta Meta."""
    require_owner_or_master(principal)
    try:
        return await _envio(principal.tenant_id, envio_id)
    except envios.EnvioError as exc:
        raise _error(exc) from exc


async def _envio(tenant_id: uuid.UUID, envio_id: uuid.UUID) -> EnvioOut:
    envio, conteo, fallas = await envios.detalle(tenant_id, envio_id)
    return EnvioOut(
        id=envio.id,
        estado=envio.estado,
        plantilla=envio.template_name,
        total=envio.total,
        creado_por=envio.admin_label or "el equipo",
        created_at=envio.created_at,
        confirmed_at=envio.confirmed_at,
        finished_at=envio.finished_at,
        conteo=conteo,
        fallas=[FallaOut(cliente=c, motivo=m) for c, m in fallas],
    )


# ------------------------------------------------------------------ consentimiento


@router.get("/{lead_id}/consentimiento", response_model=ConsentimientoOut)
async def ver_consentimiento(
    lead_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("leads"))],
) -> ConsentimientoOut:
    """Consentimiento del cliente para recibir promociones y su historial (hasta 20)."""
    tenant_id = principal.tenant_id
    from core.api.routers.leads import _cliente

    async with get_session() as session:
        await _cliente(session, tenant_id, lead_id)
        filas = (
            await session.execute(
                select(CustomerConsent)
                .where(
                    CustomerConsent.tenant_id == tenant_id,
                    CustomerConsent.customer_id == lead_id,
                    CustomerConsent.proposito == envios.PROPOSITO,
                )
                .order_by(CustomerConsent.created_at.desc(), CustomerConsent.id.desc())
                .limit(20)
            )
        ).scalars().all()
    return ConsentimientoOut(
        estado=filas[0].estado if filas else "sin_registro",  # type: ignore[arg-type]
        historial=[
            ConsentimientoItem(
                estado=f.estado, origen=f.origen, evidencia=f.evidencia,
                quien=f.actor_label or ("el cliente" if f.origen in envios.ORIGENES_DE_BAJA_DEL_CLIENTE else "el equipo"),
                created_at=f.created_at,
            )
            for f in filas
        ],
    )


@router.post("/{lead_id}/consentimiento", response_model=ConsentimientoOut, status_code=201)
async def registrar_consentimiento(
    lead_id: uuid.UUID,
    body: ConsentimientoIn,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> ConsentimientoOut:
    """Marca que el cliente aceptó (o ya no acepta) recibir promociones. Se guarda cómo se obtuvo
    y quién lo marcó; nunca se edita una fila anterior (ADR-0150).

    Registrar que **aceptó** exige evidencia con cualquier forma de obtenerlo (400 `evidencia_requerida`
    si viene vacía o solo con espacios) y es solo del propietario o el master (D-SPEC-33-9): es la autorización
    que responde ante Meta y la Ley 1581 y la que gasta créditos del propietario. Y nadie la
    registra sobre una baja pedida por el cliente (`palabra_de_baja`) o impuesta por Meta
    (`meta_131050`): 409 `baja_del_cliente` (y registrar que ya no acepta sobre esa baja no agrega
    fila). Registrar que **ya no acepta** sigue abierto a quien tiene Clientes en escritura (es el
    sentido seguro)."""
    # Se comprueba antes de leer nada: un colaborador recibe 403 igual con cualquier cliente (#698).
    if body.estado == "otorgado" and not es_owner_o_master(principal):
        raise ApiError.forbidden("Solo el propietario del negocio puede registrar que un cliente aceptó recibir promociones.")
    evidencia = f"{_COMO[body.como]}" + (f": {body.evidencia}" if body.evidencia else "")
    # Después del 403 por rol y antes del 409 por baja del cliente. `strip_whitespace` ya dejó la
    # evidencia de solo espacios en "".
    if body.estado == "otorgado" and not body.evidencia:
        raise ApiError.bad_request("Cuenta cómo lo obtuviste.", "evidencia_requerida")
    try:
        await envios.registrar_consentimiento(
            principal.tenant_id,
            lead_id,
            estado=body.estado,
            origen="ficha",
            evidencia=evidencia,
            actor_admin_id=principal.admin.id,
            actor_label=_quien(principal),
            respetar_baja_del_cliente=True,
        )
    except envios.EnvioError as exc:
        raise _error(exc) from exc
    return await ver_consentimiento(lead_id, principal)


# ------------------------------------------------------------------ consentimiento de datos (HU-CRM-16)


class ConsentimientoDatosItem(BaseModel):
    estado: Literal["informado", "otorgado", "revocado"]
    origen: str
    quien: str
    version_aviso: str | None
    evidencia: str
    created_at: datetime


class ConsentimientoDatosOut(BaseModel):
    """Estado del cliente frente al aviso de tratamiento de datos y su historial (hasta 20)."""

    aviso_activo: bool
    estado: Literal["sin_aviso", "informado", "otorgado", "revocado"]
    historial: list[ConsentimientoDatosItem]


class RevocacionDatosOut(ConsentimientoDatosOut):
    datos_retirados: list[str]
    # La supresión dentro de los módulos depende de ADR-0164, que aún no existe: queda avisado.
    supresion_en_modulos_pendiente: bool = True


async def _consentimiento_datos(tenant_id: uuid.UUID, lead_id: uuid.UUID) -> ConsentimientoDatosOut:
    from core import consentimiento
    from core.datos_cliente import aviso as aviso_mod
    from core.db.models import AppSettings

    async with get_session() as session:
        behavior = (
            await session.execute(
                select(AppSettings.behavior_config).where(
                    AppSettings.tenant_id == tenant_id, AppSettings.deleted_at.is_(None)
                )
            )
        ).scalar_one_or_none()
        aviso = aviso_mod.desde(behavior)
        filas = (
            await session.execute(
                select(CustomerConsent)
                .where(
                    CustomerConsent.tenant_id == tenant_id,
                    CustomerConsent.customer_id == lead_id,
                    CustomerConsent.proposito == consentimiento.PROPOSITO,
                )
                .order_by(CustomerConsent.created_at.desc(), CustomerConsent.id.desc())
                .limit(20)
            )
        ).scalars().all()
        estado = consentimiento.estado_de(filas[0] if filas else None, aviso.version)
    return ConsentimientoDatosOut(
        aviso_activo=aviso.activo,
        estado=estado,  # type: ignore[arg-type]
        historial=[ConsentimientoDatosItem(**consentimiento.como_dict(f)) for f in filas],  # type: ignore[arg-type]
    )


@router.get("/{lead_id}/consentimiento-datos", response_model=ConsentimientoDatosOut)
async def ver_consentimiento_datos(
    lead_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("leads"))],
) -> ConsentimientoDatosOut:
    """Estado del cliente frente al aviso de datos (informado, aceptó, rechazó)."""
    from core.api.routers.leads import _cliente

    async with get_session() as session:
        await _cliente(session, principal.tenant_id, lead_id)
    return await _consentimiento_datos(principal.tenant_id, lead_id)


@router.post("/{lead_id}/consentimiento-datos/revocar", response_model=RevocacionDatosOut)
async def revocar_consentimiento_datos(
    lead_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> RevocacionDatosOut:
    """El cliente pidió que no se guarden más datos suyos: se registra la revocación y se retiran del
    perfil sus datos personales. Solo dueño o master. Los registros de los módulos (pedidos, citas…)
    no se borran aquí: la supresión en los módulos queda pendiente (aviso en la respuesta y auditoría)."""
    # Retirar datos personales no se deshace: el permiso de sección (Clientes en escritura) no
    # alcanza. Se comprueba antes de leer nada (agent-core#692).
    if not es_owner_o_master(principal):
        raise ApiError.forbidden("Solo el propietario del negocio puede retirar los datos de un cliente.")

    from core import consentimiento
    from core.api.routers.leads import _cliente
    from core.datos_cliente import aviso as aviso_mod
    from core.db.models import AppSettings, AuditLog
    from core.memory import facts

    tenant_id = principal.tenant_id
    async with get_session() as session:
        await _cliente(session, tenant_id, lead_id)
        behavior = (
            await session.execute(
                select(AppSettings.behavior_config).where(
                    AppSettings.tenant_id == tenant_id, AppSettings.deleted_at.is_(None)
                )
            )
        ).scalar_one_or_none()
        aviso = aviso_mod.desde(behavior)
        await facts._bloquear_cliente(session, tenant_id, lead_id)
        fila = await consentimiento.ultima_fila(session, tenant_id, lead_id)
        if fila is not None and fila.estado == consentimiento.REVOCADO:
            retirados: list[str] = []
        else:
            await consentimiento.registrar(
                session,
                tenant_id=tenant_id,
                customer_id=lead_id,
                estado=consentimiento.REVOCADO,
                version=aviso.version,
                origen=consentimiento.ORIGEN_FICHA,
                evidencia="Revocado desde la ficha por el equipo.",
                actor_admin_id=principal.admin.id,
                actor_label=_quien(principal),
            )
            retirados = await facts.retirar_hechos(session, tenant_id=tenant_id, customer_id=lead_id)
            session.add(
                AuditLog(
                    tenant_id=tenant_id,
                    actor=f"admin:{principal.admin.email}",
                    action="consentimiento_datos.revocado",
                    input={
                        "customer_id": str(lead_id),
                        "claves_retiradas": retirados,
                        "supresion_en_modulos_pendiente": True,
                    },
                )
            )
    base = await _consentimiento_datos(tenant_id, lead_id)
    return RevocacionDatosOut(**base.model_dump(), datos_retirados=retirados)
