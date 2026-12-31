"""Agentes con borrador editable y versiones inmutables (ADR-0113, ADR-0117, HU-AOS-12).

- Un agente (`agents`) tiene un `kind` (`core` → `kernelspec/1`; `specialist` y `backoffice` →
  `agentspec/3`), un borrador (`agent_drafts`) y versiones (`agent_versions`, append-only).
- **Borrador:** se guarda con concurrencia optimista. `UPDATE ... WHERE lock_version = :v`; si
  otro lo cambió antes, `Conflicto` (409). Se valida con el mismo validador del CLI y de CI
  (`revisar_spec`) más las referencias a secretos: un spec inválido no se guarda.
- **Publicar:** congela el borrador en una versión con `content_hash` = sha256 del JSON
  canónico (claves ordenadas, sin espacios) del contenido ya normalizado. Mismo hash que la
  versión MÁS RECIENTE → se devuelve esa (idempotente); igual a una anterior → versión nueva (0169). El número es `max + 1` con la fila del
  agente bloqueada (`FOR UPDATE`), así dos publicaciones a la vez no chocan. Publicar no
  activa nada: la release por conexión llega con HU-AOS-14.
- `publicar(..., contenido=...)` es también el camino del backfill
  de HU-AOS-13: misma validación y mismo hash.

Todo corre dentro del `tenant_scope` del negocio (RLS) y además filtra por `tenant_id`.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from typing import Any

from agentcore_contracts import AgentSpecV3
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError

from core.agents.claves import KEYS_RESERVADAS
from core.agents.contrato_v3 import Contrato, revisar_spec, validar_spec
from core.agents.credenciales import referencias_de_tool
from core.db.models import AgentDraftRecord, AgentRecord, AgentVersionRecord, utcnow
from core.db.session import get_session
from core.kernel.procedures import Catalogo, Issue
from core.shared.tenant import get_current_tenant_id

CONTRATO_POR_KIND: dict[str, Contrato] = {
    "core": "kernelspec/1",
    "specialist": "agentspec/3",
    "backoffice": "agentspec/3",
}
KINDS = tuple(CONTRATO_POR_KIND)


class AgenteNoEncontrado(LookupError):
    pass


class Conflicto(RuntimeError):
    def __init__(self, mensaje: str, lock_version: int | None = None, codigo: str = "conflict") -> None:
        super().__init__(mensaje)
        self.lock_version = lock_version
        self.codigo = codigo


class ErroresDeContrato(ValueError):
    def __init__(self, issues: list[Issue]) -> None:
        super().__init__(f"{len(issues)} problema(s) del contrato")
        self.issues = issues


def _exigir_scope(tenant_id: uuid.UUID) -> None:
    if get_current_tenant_id() != tenant_id:
        raise PermissionError("agentes: fuera del tenant_scope del negocio")


def content_hash(contenido: Mapping[str, Any]) -> str:
    """sha256 del JSON canónico (claves ordenadas, sin espacios, UTF-8)."""
    canonico = json.dumps(contenido, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonico.encode()).hexdigest()


def contenido_inicial(kind: str) -> dict[str, Any]:
    """Borrador válido de un agente nuevo: los defaults del contrato."""
    from agentcore_contracts import KernelSpec

    from core.agents.defaults_negocio import POR_DEFECTO

    if CONTRATO_POR_KIND[kind] == "kernelspec/1":
        return KernelSpec().model_dump(mode="json", by_alias=True)
    modelo = {"primary": POR_DEFECTO.model.primary}
    return AgentSpecV3.model_validate({"model": modelo}).model_dump(mode="json", by_alias=True)



async def _validar(tenant_id: uuid.UUID, contenido: Any, contrato: Contrato, catalogo: Catalogo) -> dict[str, Any]:
    """Valida forma, linter y secretos. Devuelve el contenido normalizado."""
    issues = revisar_spec(contenido, catalogo, contrato)
    if issues:
        raise ErroresDeContrato(issues)
    spec, _ = validar_spec(contenido, contrato)
    assert spec is not None
    if isinstance(spec, AgentSpecV3):
        from core.security.secretos import secretos_configurados

        configurados = await secretos_configurados(tenant_id)
        faltan: list[Issue] = []
        from core.mcp.declarative import MENSAJE_PATRON_INSEGURO, patrones_inseguros

        for i, tool in enumerate(spec.declarativeTools):
            for patron in patrones_inseguros(tool.parameters):
                faltan.append(Issue("patron_inseguro", f"declarativeTools[{i}].parameters", MENSAJE_PATRON_INSEGURO.format(patron)))
            # Headers, URL y body (adenda de HU-AOS-13 en ADR-0113).
            for nombre in sorted(referencias_de_tool(tool)):
                if nombre not in configurados:
                    faltan.append(
                        Issue(
                            "secreto_inexistente",
                            f"declarativeTools[{i}]",
                            f"El secreto '{nombre}' no está configurado en el negocio.",
                        )
                    )
                elif not set(tool.allowedDomains) <= set(configurados[nombre]):
                    faltan.append(
                        Issue(
                            "secreto_fuera_de_dominio",
                            f"declarativeTools[{i}].allowedDomains",
                            f"El secreto '{nombre}' no puede viajar a todos estos dominios.",
                        )
                    )
        if faltan:
            raise ErroresDeContrato(faltan)
    return spec.model_dump(mode="json", by_alias=True)


# ------------------------------------------------------------------ lectura
async def obtener_agente(tenant_id: uuid.UUID, agent_id: uuid.UUID) -> AgentRecord:
    _exigir_scope(tenant_id)
    async with get_session() as session:
        agente = (
            await session.execute(
                select(AgentRecord).where(
                    AgentRecord.tenant_id == tenant_id,
                    AgentRecord.id == agent_id,
                    AgentRecord.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
    if agente is None:
        raise AgenteNoEncontrado(str(agent_id))
    return agente


async def listar_agentes(tenant_id: uuid.UUID) -> list[tuple[AgentRecord, int | None]]:
    """Agentes del negocio con el número de su última versión."""
    _exigir_scope(tenant_id)
    ultima = (
        select(AgentVersionRecord.agent_id, func.max(AgentVersionRecord.version).label("v"))
        .where(AgentVersionRecord.tenant_id == tenant_id)
        .group_by(AgentVersionRecord.agent_id)
        .subquery()
    )
    async with get_session() as session:
        filas = (
            await session.execute(
                select(AgentRecord, ultima.c.v)
                .outerjoin(ultima, ultima.c.agent_id == AgentRecord.id)
                .where(AgentRecord.tenant_id == tenant_id, AgentRecord.deleted_at.is_(None))
                .order_by(AgentRecord.created_at, AgentRecord.id)
                .limit(500)
            )
        ).all()
    return [(a, v) for a, v in filas]


async def obtener_borrador(tenant_id: uuid.UUID, agent_id: uuid.UUID) -> AgentDraftRecord:
    await obtener_agente(tenant_id, agent_id)
    async with get_session() as session:
        borrador = (
            await session.execute(
                select(AgentDraftRecord).where(
                    AgentDraftRecord.tenant_id == tenant_id,
                    AgentDraftRecord.agent_id == agent_id,
                    AgentDraftRecord.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
    if borrador is None:
        raise AgenteNoEncontrado(str(agent_id))
    return borrador


async def listar_versiones(tenant_id: uuid.UUID, agent_id: uuid.UUID) -> list[AgentVersionRecord]:
    await obtener_agente(tenant_id, agent_id)
    async with get_session() as session:
        return list(
            (
                await session.execute(
                    select(AgentVersionRecord)
                    .where(AgentVersionRecord.tenant_id == tenant_id, AgentVersionRecord.agent_id == agent_id)
                    .order_by(AgentVersionRecord.version.desc())
                    .limit(200)
                )
            ).scalars()
        )


async def obtener_version(tenant_id: uuid.UUID, agent_id: uuid.UUID, version_id: uuid.UUID) -> AgentVersionRecord:
    await obtener_agente(tenant_id, agent_id)
    async with get_session() as session:
        fila = (
            await session.execute(
                select(AgentVersionRecord).where(
                    AgentVersionRecord.tenant_id == tenant_id,
                    AgentVersionRecord.agent_id == agent_id,
                    AgentVersionRecord.id == version_id,
                )
            )
        ).scalar_one_or_none()
    if fila is None:
        raise AgenteNoEncontrado(str(version_id))
    return fila


# ------------------------------------------------------------------ escritura
async def _nivel_inicial(tenant_id: uuid.UUID, kind: str) -> str:
    """El nivel de IA con el que nace el agente (ADR-0223 §3): el por defecto del negocio, solo para un especialista
    (`agentspec/3`). Si el plan ya no incluye Avanzado nace en Estándar, sin error: un dato viejo nunca sube el costo."""
    from core.agents import defaults_negocio
    from core.billing.nivel_ia import plan_del_negocio
    from core.llm import niveles

    if CONTRATO_POR_KIND[kind] != "agentspec/3":
        return niveles.ESTANDAR
    nivel = niveles.normalizar((await defaults_negocio.leer(tenant_id)).nivel_ia)
    if nivel == niveles.ESTANDAR:
        return nivel
    plan = await plan_del_negocio(tenant_id)
    if plan.techo is not None and not niveles.plan_incluye(nivel, {"nivel_ia": plan.techo}):
        return niveles.ESTANDAR
    return nivel


async def crear_agente(
    tenant_id: uuid.UUID,
    *,
    key: str,
    kind: str,
    name: str,
    description: str = "",
    actor: uuid.UUID | None = None,
) -> AgentRecord:
    """Crea el agente y su borrador (con los defaults del contrato). Las keys del lector
    tolerante están reservadas para el backfill (adenda de ADR-0113)."""
    _exigir_scope(tenant_id)
    if key in KEYS_RESERVADAS:
        raise Conflicto(f"La key '{key}' está reservada para el agente que crea el sistema.")
    if kind not in CONTRATO_POR_KIND:
        raise ValueError(f"kind inválido: {kind}")
    nivel = await _nivel_inicial(tenant_id, kind)
    agente = AgentRecord(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        key=key,
        kind=kind,
        name=name,
        description=description,
        nivel_ia=nivel,
        created_by=actor,
    )
    try:
        async with get_session() as session:
            session.add(agente)
            await session.flush()
            session.add(
                AgentDraftRecord(
                    tenant_id=tenant_id, agent_id=agente.id, content=contenido_inicial(kind), updated_by=actor
                )
            )
    except IntegrityError as exc:
        if "uq_agents_tenant_key" in str(exc.orig):
            raise Conflicto(f"Ya existe un agente con la key '{key}'.") from exc
        raise
    return agente


async def actualizar_agente(
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    *,
    name: str | None = None,
    description: str | None = None,
    status: str | None = None,
    nivel_ia: str | None = None,
) -> AgentRecord:
    """Nombre, descripción, estado y nivel de IA. `key` y `kind` no cambian (la instancia fija su rol por
    FK). Archivar el General o el Coordinador (vienen con el negocio: sin ellos las conexiones
    nuevas, el backfill y los presets fallan) o un agente instanciado en una conexión → `Conflicto`.

    `nivel_ia` (ADR-0210 §1 y §4): solo para un AgentSpec v3; se aplica al publicar. Un nivel que el plan no
    incluye → `niveles.NivelNoIncluido`, antes de escribir nada."""
    _exigir_scope(tenant_id)
    async with get_session() as session:
        agente = (
            await session.execute(
                select(AgentRecord)
                .where(AgentRecord.tenant_id == tenant_id, AgentRecord.id == agent_id, AgentRecord.deleted_at.is_(None))
                .with_for_update(key_share=True)
            )
        ).scalar_one_or_none()
        if agente is None:
            raise AgenteNoEncontrado(str(agent_id))
        if status == "archived" and agente.status != "archived":
            if agente.key in KEYS_RESERVADAS:
                raise Conflicto(
                    "El Coordinador viene con el negocio y no se archiva. Para que otro agente no "
                    "atienda en una conexión, ponlo como principal y quita al Coordinador de ella.",
                    codigo="agent_reserved",
                )
            instanciado = (
                await session.execute(
                    text(
                        "select 1 from agent_instances where tenant_id = :t and agent_id = :a "
                        "and deleted_at is null limit 1"
                    ),
                    {"t": tenant_id, "a": agent_id},
                )
            ).first()
            if instanciado is not None:
                raise Conflicto(
                    "El agente está en una conexión: quítalo de ella antes de archivarlo.", codigo="agent_in_use"
                )
            await _exigir_que_no_este_publicado(session, tenant_id, agente)
        if nivel_ia is not None and nivel_ia != agente.nivel_ia:
            await _exigir_nivel(session, tenant_id, agente, nivel_ia)
        if name is not None:
            agente.name = name
        if description is not None:
            agente.description = description
        if status is not None:
            agente.status = status
        if nivel_ia is not None:
            agente.nivel_ia = nivel_ia
    return agente


async def _exigir_que_no_atienda_por_defecto(session: Any, tenant_id: uuid.UUID, agente: AgentRecord) -> None:
    """Enmienda 2026-12-19 de ADR-0200: el agente que atiende por defecto en una release publicada (activa o canary)
    no se pausa. Pausado, esa conexión deja de responder: no hay a quién pasar el turno. Primero se publica una
    versión con otro agente por defecto → `Conflicto` (`agent_is_default`). Se mira la release congelada, no el
    borrador: en el incidente del 2026-12-15 el borrador ya tenía otro por defecto sin publicar."""
    from core.releases.por_defecto import describir, donde_atiende_por_defecto

    atenciones = await donde_atiende_por_defecto(session, tenant_id, agente.id)
    if not atenciones:
        return
    conexiones = "esas conexiones dejan" if len({a.connection_id for a in atenciones}) > 1 else "esa conexión deja"
    raise Conflicto(
        f"«{agente.name}» atiende por defecto en {describir(atenciones)}. Si lo pausas, {conexiones} de responder "
        "a los clientes. Publica antes una versión con otro agente por defecto. Para detener al asistente ya, pausa "
        "el negocio (tu equipo sigue pudiendo escribir) o la conexión (frena también los mensajes de tu equipo).",
        codigo="agent_is_default",
    )


async def _exigir_que_no_este_publicado(session: Any, tenant_id: uuid.UUID, agente: AgentRecord) -> None:
    """Enmienda 2026-12-19 de ADR-0200: un agente que sigue en una release publicada (activa o canary) no se archiva,
    aunque el borrador ya no lo tenga: la release congelada lo sigue usando y, archivado, ya no se puede pausar
    → `Conflicto` (`agent_in_release`)."""
    from core.releases.por_defecto import describir, donde_esta_publicado

    publicadas = await donde_esta_publicado(session, tenant_id, agente.id)
    if not publicadas:
        return
    raise Conflicto(
        f"«{agente.name}» sigue en la versión publicada de {describir(publicadas)} y atiende desde ahí. Publica antes "
        "una versión sin él y después archívalo.",
        codigo="agent_in_release",
    )


async def _exigir_nivel(session: Any, tenant_id: uuid.UUID, agente: AgentRecord, nivel_ia: str) -> None:
    """Gate del nivel de IA (ADR-0210 §4): solo un AgentSpec v3 lo usa, y solo el plan que lo incluye lo elige.
    Bajar a Estándar siempre se puede. Sin suscripción no hay techo (grandfathered, `nivel_ia.plan_del_negocio`)."""
    from core.billing.nivel_ia import plan_del_negocio
    from core.llm import niveles

    if not niveles.es_nivel(nivel_ia):
        raise Conflicto("Ese nivel de IA no existe.", codigo="nivel_ia_invalido")
    if CONTRATO_POR_KIND[agente.kind] != "agentspec/3":
        raise Conflicto("El nivel de IA se elige en los agentes especialistas.", codigo="nivel_ia_not_applicable")
    if nivel_ia == niveles.ESTANDAR:
        return
    plan = await plan_del_negocio(tenant_id, session=session)
    if plan.techo is not None and not niveles.plan_incluye(nivel_ia, {"nivel_ia": plan.techo}):
        raise niveles.NivelNoIncluido(nivel_ia, plan.plan_id, plan.plan_name)


async def _usa_llave_propia(session: Any, tenant_id: uuid.UUID) -> bool:
    """BYOK del negocio (proveedor y llave en `app_settings`): el mismo criterio que el turno."""
    from core.llm.niveles import usa_llave_propia

    fila = (
        await session.execute(
            text(
                "select llm_provider, llm_api_key_encrypted from app_settings "
                "where tenant_id = :t and deleted_at is null limit 1"
            ),
            {"t": tenant_id},
        )
    ).first()
    return usa_llave_propia(fila)


async def pausar_agente(
    tenant_id: uuid.UUID, agent_id: uuid.UUID, *, pausar: bool, admin_id: uuid.UUID | None, motivo: str | None
) -> AgentRecord:
    """Pausa o reanuda un agente (HU-ARCH-38, ADR-0200). Estado vivo, sin publicar: un especialista pausado no
    atiende y el turno pasa al agente por defecto. El Coordinador no se pausa (para eso está la pausa del negocio)
    y un agente archivado tampoco → `Conflicto`. Queda en la auditoría del negocio."""
    from core.shared.audit import record_audit

    _exigir_scope(tenant_id)
    razon = " ".join((motivo or "").split())[:300] or None
    async with get_session() as session:
        agente = (
            await session.execute(
                select(AgentRecord)
                .where(AgentRecord.tenant_id == tenant_id, AgentRecord.id == agent_id, AgentRecord.deleted_at.is_(None))
                .with_for_update(key_share=True)
            )
        ).scalar_one_or_none()
        if agente is None:
            raise AgenteNoEncontrado(str(agent_id))
        if pausar and agente.key in KEYS_RESERVADAS:
            raise Conflicto(
                "El Coordinador no se pausa: para detener al asistente, pausa el negocio.", codigo="agent_reserved"
            )
        if pausar and agente.status == "archived":
            raise Conflicto("Un agente archivado no atiende: no hace falta pausarlo.", codigo="agent_archived")
        if pausar and agente.paused_at is None:
            await _exigir_que_no_atienda_por_defecto(session, tenant_id, agente)
        if pausar:
            agente.paused_at = agente.paused_at or utcnow()
            agente.paused_by = admin_id
            agente.paused_reason = razon
        else:
            agente.paused_at = None
            agente.paused_by = None
            agente.paused_reason = None
    accion = "agent.paused" if pausar else "agent.resumed"
    await record_audit(f"admin:{admin_id}" if admin_id else "sistema", accion, input_data={"agent_id": str(agent_id), "motivo": razon})
    try:
        from core.observability.metricas_negocio import kill_switch_cambio

        kill_switch_cambio("agent", "activated" if pausar else "deactivated")
    except Exception:  # la métrica nunca rompe la acción
        pass
    from core.shared.logger import get_logger

    get_logger(__name__).info("agente_pausa", agent_id=str(agent_id), pausado=pausar)
    return agente


async def guardar_borrador(
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    contenido: Any,
    lock_version: int,
    *,
    catalogo: Catalogo,
    actor: uuid.UUID | None = None,
) -> AgentDraftRecord:
    """Valida y guarda el borrador si `lock_version` es el vigente; si no, `Conflicto`."""
    agente = await obtener_agente(tenant_id, agent_id)
    if agente.status != "active":
        raise Conflicto("El agente está archivado.")
    normalizado = await _validar(tenant_id, contenido, CONTRATO_POR_KIND[agente.kind], catalogo)
    async with get_session() as session:
        nuevo = (
            await session.execute(
                update(AgentDraftRecord)
                .where(
                    AgentDraftRecord.tenant_id == tenant_id,
                    AgentDraftRecord.agent_id == agent_id,
                    AgentDraftRecord.lock_version == lock_version,
                    AgentDraftRecord.deleted_at.is_(None),
                    # Un archivado en paralelo no deja guardar.
                    select(AgentRecord.id)
                    .where(
                        AgentRecord.tenant_id == tenant_id,
                        AgentRecord.id == agent_id,
                        AgentRecord.status == "active",
                        AgentRecord.deleted_at.is_(None),
                    )
                    .exists(),
                )
                .values(
                    content=normalizado,
                    lock_version=AgentDraftRecord.lock_version + 1,
                    updated_by=actor,
                    updated_at=func.now(),
                )
                .returning(AgentDraftRecord.lock_version)
            )
        ).scalar_one_or_none()
    if nuevo is None:
        actual = await obtener_borrador(tenant_id, agent_id)
        raise Conflicto("Otra persona guardó este borrador antes: recárgalo.", actual.lock_version)
    return await obtener_borrador(tenant_id, agent_id)


async def guardar_horario(
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    horario: Any,
    lock_version: int,
    *,
    actor: uuid.UUID | None = None,
) -> AgentDraftRecord:
    """Guarda el horario propio del agente (HU-AOS-82) con el mismo `lock_version` del borrador.
    `None` vuelve a heredar el del negocio. Lanza `horario_agente.HorarioInvalido` si no sirve."""
    from core.agents import horario_agente

    agente = await obtener_agente(tenant_id, agent_id)
    if agente.status != "active":
        raise Conflicto("El agente está archivado.")
    normalizado = horario_agente.normalizar(horario)
    async with get_session() as session:
        nuevo = (
            await session.execute(
                update(AgentDraftRecord)
                .where(
                    AgentDraftRecord.tenant_id == tenant_id,
                    AgentDraftRecord.agent_id == agent_id,
                    AgentDraftRecord.lock_version == lock_version,
                    AgentDraftRecord.deleted_at.is_(None),
                )
                .values(
                    schedule=normalizado,
                    lock_version=AgentDraftRecord.lock_version + 1,
                    updated_by=actor,
                    updated_at=func.now(),
                )
                .returning(AgentDraftRecord.lock_version)
            )
        ).scalar_one_or_none()
    if nuevo is None:
        actual = await obtener_borrador(tenant_id, agent_id)
        raise Conflicto("Otra persona guardó este borrador antes: recárgalo.", actual.lock_version)
    return await obtener_borrador(tenant_id, agent_id)


async def guardar_flujo(
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    flow: Any,
    lock_version: int,
    *,
    acciones: list[Any],
    actor: uuid.UUID | None = None,
) -> AgentDraftRecord:
    """Valida y guarda el flujo de atención del agente (ADR-0195) con el mismo `lock_version`.

    `acciones` son las del agente (`hda.acciones`): una sección que nombra una acción que el
    agente no puede ejecutar no se guarda, para no dejar un flujo que falle al publicar.
    """
    agente = await obtener_agente(tenant_id, agent_id)
    if agente.status != "active":
        raise Conflicto("El agente está archivado.")
    from core.agents.flujo_agente import (
        FlowInvalido,
        acciones_permitidas,
        normalizar,
        validar_acciones,
    )

    try:
        normalizado = normalizar(flow)
    except FlowInvalido as exc:
        raise ErroresDeContrato(exc.issues) from None
    issues = validar_acciones(normalizado, acciones_permitidas(acciones))
    if issues:
        raise ErroresDeContrato(issues)
    async with get_session() as session:
        nuevo = (
            await session.execute(
                update(AgentDraftRecord)
                .where(
                    AgentDraftRecord.tenant_id == tenant_id,
                    AgentDraftRecord.agent_id == agent_id,
                    AgentDraftRecord.lock_version == lock_version,
                    AgentDraftRecord.deleted_at.is_(None),
                    select(AgentRecord.id)
                    .where(
                        AgentRecord.tenant_id == tenant_id,
                        AgentRecord.id == agent_id,
                        AgentRecord.status == "active",
                        AgentRecord.deleted_at.is_(None),
                    )
                    .exists(),
                )
                .values(
                    flow=normalizado,
                    lock_version=AgentDraftRecord.lock_version + 1,
                    updated_by=actor,
                    updated_at=func.now(),
                )
                .returning(AgentDraftRecord.lock_version)
            )
        ).scalar_one_or_none()
    if nuevo is None:
        actual = await obtener_borrador(tenant_id, agent_id)
        raise Conflicto("Otra persona guardó este borrador antes: recárgalo.", actual.lock_version)
    return await obtener_borrador(tenant_id, agent_id)


async def publicar(
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    *,
    catalogo: Catalogo,
    actor: uuid.UUID | None = None,
    notes: str = "",
    label: str | None = None,
    contenido: Any = None,
    lock_version: int | None = None,
    modelo: str | None = None,
) -> tuple[AgentVersionRecord, bool]:
    """Congela el borrador (o `contenido`, para el backfill) en una versión inmutable.
    Devuelve `(versión, creada)`; con el mismo hash que la versión más reciente, `creada = False`.

    `modelo` reemplaza `model.primary` solo en la versión (HU-AOS-79): el borrador no cambia. Con la llave de la
    plataforma lo ignora: el nivel de IA del agente fija `model.primary` y `model.router` (ADR-0210 §3)."""
    agente = await obtener_agente(tenant_id, agent_id)
    if agente.status != "active":
        raise Conflicto("El agente está archivado.")
    flujo: dict[str, Any] | None = None
    horario: dict[str, Any] | None = None
    if contenido is None:
        borrador = await obtener_borrador(tenant_id, agent_id)
        if lock_version is not None and borrador.lock_version != lock_version:
            raise Conflicto("El borrador cambió desde que lo abriste: recárgalo antes de publicar.")
        contenido = borrador.content
        flujo = borrador.flow
        horario = getattr(borrador, "schedule", None)
    contrato = CONTRATO_POR_KIND[agente.kind]
    if contrato == "agentspec/3" and isinstance(contenido, Mapping):
        # Nivel de IA (ADR-0210 §3): con la llave de la plataforma fija `primary` y `router` ANTES del hash, y
        # manda sobre el `modelo` de reemplazo. Con llave propia no aplica: se conserva el modelo del negocio.
        async with get_session() as session:
            byok = await _usa_llave_propia(session, tenant_id)
        if not byok:
            from core.llm import niveles

            del_nivel = niveles.modelos_de(getattr(agente, "nivel_ia", None))
            actual = contenido.get("model")
            contenido = {
                **contenido,
                "model": {
                    **(actual if isinstance(actual, Mapping) else {}),
                    "primary": del_nivel.primary,
                    "router": del_nivel.router,
                },
            }
            modelo = None
    if modelo and contrato == "agentspec/3" and isinstance(contenido, Mapping):
        actual = contenido.get("model")
        contenido = {**contenido, "model": {**(actual if isinstance(actual, Mapping) else {}), "primary": modelo}}
    normalizado = await _validar(tenant_id, contenido, contrato, catalogo)
    huella = content_hash(normalizado)
    # Flujo de atención (ADR-0195): se congela con la versión. Un agente sin flujo propio
    # nace con la semilla de sus packs; un KernelSpec no lleva flujo.
    if contrato == "agentspec/3":
        from core.agents import flujo_agente as fa
        from core.agents import habilidades_del_agente as hda
        from core.agents.editor import habilitados_del_negocio

        if flujo is None:
            # Sin flujo propio se sigue leyendo `flow_tenant` (conducta anterior y evals). El
            # panel guarda la semilla cuando el dueño la confirma; publicar solo no la crea.
            huella_flujo = None
        else:
            packs = await hda.packs_del_agente(tenant_id, agent_id, await habilitados_del_negocio(tenant_id))
            acciones = hda.acciones(normalizado, packs)
            issues = fa.validar_acciones(flujo, fa.acciones_permitidas(acciones))
            if issues:
                raise ErroresDeContrato(issues)
            huella_flujo = fa.flow_hash(flujo)
    else:
        flujo = None
        huella_flujo = None
    # HU-AOS-82: el horario propio se congela con la versión (un KernelSpec no lleva horario).
    from core.agents import horario_agente

    horario = horario_agente.efectivo(horario, None) if contrato == "agentspec/3" else None
    huella_horario = horario_agente.huella(horario)
    async with get_session() as session:
        # Serializa las publicaciones del agente (el número es max + 1) y vuelve a mirar el
        # estado bajo el lock: un archivado en paralelo no deja publicar.
        estado = (
            await session.execute(
                select(AgentRecord.status)
                .where(
                    AgentRecord.tenant_id == tenant_id,
                    AgentRecord.id == agent_id,
                    AgentRecord.deleted_at.is_(None),
                )
                .with_for_update(key_share=True)
            )
        ).scalar_one_or_none()
        if estado is None:
            raise AgenteNoEncontrado(str(agent_id))
        if estado != "active":
            raise Conflicto("El agente está archivado.")
        # Idempotencia solo contra la versión MÁS RECIENTE (la vigente: todo lo que lee «la última» usa
        # `max(version)`). Si el contenido coincide con una anterior (apagar y volver a encender una acción) es
        # una versión nueva: devolver la vieja dejaría vigente la última, con el cambio sin deshacer.
        reciente = (
            await session.execute(
                select(AgentVersionRecord)
                .where(AgentVersionRecord.tenant_id == tenant_id, AgentVersionRecord.agent_id == agent_id)
                .order_by(AgentVersionRecord.version.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if (
            reciente is not None
            and reciente.content_hash == huella
            and reciente.flow_hash == huella_flujo
            and reciente.schedule_hash == huella_horario
        ):
            return reciente, False
        ultimo = (
            await session.execute(
                select(func.max(AgentVersionRecord.version)).where(
                    AgentVersionRecord.tenant_id == tenant_id, AgentVersionRecord.agent_id == agent_id
                )
            )
        ).scalar_one()
        numero = (ultimo or 0) + 1
        version = AgentVersionRecord(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            agent_id=agent_id,
            version=numero,
            label=(label or f"v{numero}")[:60],
            contract=contrato,
            content=normalizado,
            content_hash=huella,
            flow=flujo,
            flow_hash=huella_flujo,
            schedule=horario,
            schedule_hash=huella_horario,
            notes=notes[:2000],
            created_by=actor,
        )
        session.add(version)
        await session.flush()
        await session.execute(
            update(AgentDraftRecord)
            .where(AgentDraftRecord.tenant_id == tenant_id, AgentDraftRecord.agent_id == agent_id)
            .values(base_version_id=version.id)
        )
    return version, True


__all__ = [
    "CONTRATO_POR_KIND",
    "KINDS",
    "AgenteNoEncontrado",
    "Conflicto",
    "ErroresDeContrato",
    "actualizar_agente",
    "contenido_inicial",
    "content_hash",
    "crear_agente",
    "guardar_borrador",
    "guardar_flujo",
    "listar_agentes",
    "listar_versiones",
    "obtener_agente",
    "obtener_borrador",
    "obtener_version",
    "publicar",
]
