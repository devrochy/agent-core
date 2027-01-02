"""Promoción, rollback en un clic y lectura de las releases de una conexión (ADR-0117 §5 y §6, HU-AOS-14).

- **Promover** cambia el puntero `channel_connections.active_release_id` y deja un evento
  `promoted` (`from_release_id`, `reason`). La promoción es total: el canary con porcentaje
  llega en HU-AOS-32 (`core/releases/canary.py`): con un canary vivo, promover y volver atrás
  responden 409 `canary_en_curso`, salvo las exenciones internas, que lo detienen con
  `reemplazado`. Antes pasa `gate_aprobado`, el gate
  de pass^k (HU-AOS-21): calcula qué procedimientos tocó la candidata frente a la activa y lo
  anota en el evento (`gate`, `gate_tocados`). Un veredicto `rejected` bloquea; sin veredicto, con la
  bandera del negocio encendida (parte 4, `core/releases/gate.py`) responde 409 `gate_pendiente`, y
  con la bandera apagada pasa con `sin_evaluar`.
- **Rollback** vuelve el puntero a una release anterior: por defecto, la más reciente que estuvo
  activa (tiene `promoted`), no es la activa y no fue retirada por `rolled_back` después de ese
  `promoted`. Así dos clics seguidos no rebotan entre dos releases. Deja `rolled_back` en la
  release que se deja (`to_release_id`, `reason`) y `promoted` en la de destino
  (`reason = 'rollback'`).
- El efecto es en el siguiente turno de cada conversación (≤ 5 s): el kernel lee el puntero en
  cada turno y las conversaciones de una release retirada por rollback cambian a mitad de
  episodio (`core.kernel.release_del_turno`).

Ambas bloquean la fila de la conexión (`FOR UPDATE`): se serializan entre sí y con el insert de
un build. Corren dentro del `tenant_scope` del negocio y además filtran por `tenant_id`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text

from core.agents import personal
from core.db.session import get_session
from core.gateway.acceso import ACCESO_PUBLICO
from core.releases.build import ConexionNoEncontrada, registrar_evento
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id

log = get_logger(__name__)

# Eventos de ciclo de vida: los que deciden si una release está "en uso" o retirada. Los del
# gate (`evaluated`, `approved`, `rejected`) no cuentan (ADR-0117 §4, HU-AOS-21).
CICLO_DE_VIDA = ("promoted", "canary_started", "rolled_back", "canary_stopped", "invalid")
# Tras uno de estos, las conversaciones de la release cambian en su siguiente turno.
RETIRAN = frozenset({"rolled_back", "canary_stopped", "invalid"})
# HU-AOS-27: el dueño detiene una candidata (`invalid` con este `reason`); `retired` queda para el
# drenado del §4 de ADR-0117.
DETENIDA_POR_DUENO = "detenida_por_dueno"
# HU-AOS-32: motivos de `canary_stopped`. Solo los del sistema (la versión fue peor) la bloquean para
# siempre; la detenida por el dueño o reemplazada por una exención se puede volver a probar.
REEMPLAZADO = "reemplazado"
BLOQUEAN = frozenset({"no_inferioridad", "senal_dura"})


def bloqueada(tipo: str | None, reason: str | None) -> bool:
    """¿El último evento de ciclo de vida deja la release inservible? `invalid` (incluida la detenida
    por el dueño, HU-AOS-27) o un canary retirado por el sistema por ir peor (HU-AOS-32)."""
    return tipo == "invalid" or (tipo == "canary_stopped" and reason in BLOQUEAN)


async def ultimo_ciclo(session: Any, tenant_id: uuid.UUID, release_id: uuid.UUID) -> tuple[str | None, str | None]:
    fila = (
        await session.execute(
            text(
                "SELECT type, data->>'reason' FROM release_events WHERE tenant_id = :t AND release_id = :r "
                "AND type = ANY(:tipos) ORDER BY created_at DESC LIMIT 1"
            ),
            {"t": tenant_id, "r": release_id, "tipos": list(CICLO_DE_VIDA)},
        )
    ).first()
    return (fila[0], fila[1]) if fila is not None else (None, None)


class ReleaseNoEncontrada(LookupError):
    pass


class ConflictoDeRelease(RuntimeError):
    def __init__(self, codigo: str, mensaje: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(mensaje)
        self.codigo = codigo
        self.details = details or {}


@dataclass(frozen=True)
class Cambio:
    connection_id: uuid.UUID
    from_release_id: uuid.UUID | None
    to_release_id: uuid.UUID
    gate: str


def _exigir_scope(tenant_id: uuid.UUID) -> None:
    if get_current_tenant_id() != tenant_id:
        raise PermissionError("releases: fuera del tenant_scope del negocio")


# Exenciones del gate (adenda HU-AOS-21 de ADR-0117): las pasan los llamadores internos por
# palabra clave; la API nunca las envía y sus motivos están reservados en el router. Release 1
# no está aquí: se reconoce porque la conexión no tiene release activa.
EXENCIONES = frozenset({"migrar_referencias", "qa_datos", "hotfix_yanked"})
# Tope de motivos anotados en el evento (el detalle completo irá en el veredicto, parte 3).
_MAX_TOCADOS_EN_EVENTO = 50


async def gate_aprobado(
    session: Any,
    tenant_id: uuid.UUID,
    release_id: uuid.UUID,
    activa: uuid.UUID | None,
    *,
    exencion: str | None = None,
    forzado: bool = False,
) -> tuple[bool, str, dict[str, str]]:
    """El gate de promoción (HU-AOS-21). Devuelve `(aprobado, gate, tocados)`.

    Lee, no mide: corre dentro del `FOR UPDATE` de `promover` y solo cree el último veredicto de
    la candidata medido contra la release activa de ahora (`base_release_id`). Valores de `gate`:
    `exento_release_1`, `exento_primer_especialista`, `exento_<exencion>`, `forzado`, `sin_cambios`, `aprobado`, `rechazado`,
    `sin_evaluar`, `sin_medir` y `pendiente`. Un veredicto `rejected` la bloquea. Sin veredicto:
    con la bandera del negocio apagada pasa con `sin_evaluar`; encendida (parte 4) pasa con
    `sin_medir` si la última medición no encontró escenarios (decisión del dueño, 2026-10-25) y
    si no queda `pendiente` (no aprobada)."""
    if activa is None:
        return True, "exento_release_1", {}
    if forzado:
        return True, "forzado", {}
    if exencion is not None:
        if exencion not in EXENCIONES:
            raise ValueError(f"exención desconocida: {exencion}")
        if exencion == "qa_datos" and not await _es_negocio_de_prueba(session, tenant_id):
            raise ConflictoDeRelease("exencion_invalida", "Esa exención solo aplica a negocios de prueba.")
        return True, f"exento_{exencion}", {}
    from core.releases.cargar import cargar_release
    from core.releases.diferencias import procedimientos_tocados

    candidata = await cargar_release(session, tenant_id, release_id)
    base = await cargar_release(session, tenant_id, activa)
    if candidata is None:
        raise ReleaseNoEncontrada(str(release_id))
    if base is not None and await _es_primer_especialista(session, tenant_id, candidata.connection_id, candidata, base):
        return True, "exento_primer_especialista", {}
    tocados = procedimientos_tocados(candidata, base)
    if not tocados:
        return True, "sin_cambios", tocados
    from core.releases import veredicto

    previo = await veredicto.ultimo(session, tenant_id, release_id, activa)
    if previo is None:
        from core.releases import gate

        if not await gate.cerrado(session, tenant_id):
            return True, "sin_evaluar", tocados
        medicion = await gate.ultima_medicion(session, tenant_id, release_id, activa)
        if medicion is not None and medicion["estado"] == "sin_escenarios":
            return True, "sin_medir", tocados
        return False, "pendiente", tocados
    if previo["tipo"] == veredicto.RECHAZADO:
        return False, "rechazado", tocados
    # Un `approved` solo cubre lo que midió (más lo que declaró sin medir). Si hoy se tocan más
    # procedimientos (otro binario, p. ej. los permisos de HU-AOS-27), cuenta como sin veredicto.
    cubiertos = set(previo.get("por_procedimiento") or {}) | set(previo.get("sin_medir") or [])
    if set(tocados) - cubiertos:
        from core.releases import gate

        if not await gate.cerrado(session, tenant_id):
            return True, "sin_evaluar", tocados
        return False, "pendiente", tocados
    return True, "aprobado", tocados


def _con_especialistas(release: Any) -> bool:
    return any(a.role == "specialist" for a in release.componentes)


async def _es_primer_especialista(
    session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID, candidata: Any, base: Any | None
) -> bool:
    """ADR-0205 §4 (adenda): la conexión pasa de atenderla solo el Coordinador a su primer especialista. Exenta
    del gate como la release 1, pero solo si la conexión NUNCA tuvo promovida una release con especialistas: un
    rollback a la release del Coordinador no reabre la exención para saltarse el gate en cada publicación. Corre
    bajo el `FOR UPDATE` de la conexión que toma `promover`."""
    if candidata.connection_id != connection_id:
        return False
    if (base is not None and _con_especialistas(base)) or not _con_especialistas(candidata):
        return False

    tuvo = (
        await session.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM release_events e JOIN connection_releases r "
                "ON r.tenant_id = e.tenant_id AND r.id = e.release_id "
                "WHERE e.tenant_id = :t AND e.connection_id = :c AND e.type = 'promoted' "
                "AND r.manifest -> 'components' @> '[{\"role\": \"specialist\"}]'::jsonb)"
            ),
            {"t": tenant_id, "c": connection_id},
        )
    ).scalar()
    return not tuvo


async def _es_negocio_de_prueba(session: Any, tenant_id: uuid.UUID) -> bool:
    slug = (
        await session.execute(
            text("SELECT slug FROM tenants WHERE id = :t AND deleted_at IS NULL"), {"t": tenant_id}
        )
    ).scalar_one_or_none()
    return isinstance(slug, str) and slug.startswith("qa-")


async def _bloquear(
    session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    fila = (
        await session.execute(
            text(
                "SELECT active_release_id, canary_release_id FROM channel_connections "
                "WHERE tenant_id = :t AND id = :c AND deleted_at IS NULL FOR UPDATE"
            ),
            {"t": tenant_id, "c": connection_id},
        )
    ).first()
    if fila is None:
        raise ConexionNoEncontrada(str(connection_id))
    return fila[0], fila[1]


async def _release(
    session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID, release_id: uuid.UUID
) -> dict[str, Any]:
    fila = (
        (
            await session.execute(
                text(
                    "SELECT id, number, origin, manifest_hash FROM connection_releases "
                    "WHERE tenant_id = :t AND connection_id = :c AND id = :r"
                ),
                {"t": tenant_id, "c": connection_id, "r": release_id},
            )
        )
        .mappings()
        .first()
    )
    if fila is None:
        raise ReleaseNoEncontrada(str(release_id))
    return dict(fila)


async def _exigir_utilizable(
    session: Any, tenant_id: uuid.UUID, release_id: uuid.UUID, connection_id: uuid.UUID
) -> None:
    """409 si la release está bloqueada (`bloqueada`: invalidada, también la detenida por el dueño, o
    un canary retirado por el sistema; `rolled_back` y un canary detenido a mano sí se pueden
    reactivar), o si fija una versión de habilidad retirada por seguridad (`yanked`, ADR-0117 §3)."""
    if bloqueada(*await ultimo_ciclo(session, tenant_id, release_id)):
        raise ConflictoDeRelease(
            "release_retirada", "Esa versión fue retirada y no se puede activar."
        )
    # ADR-0228 §9: ni promover, ni volver atrás, ni probar una release que lleva un asistente personal en una conexión
    # pública (el build ya lo rechaza al construirla, pero la conexión pudo pasar a pública después).
    if await personal.acceso_de(session, tenant_id, connection_id) == ACCESO_PUBLICO and (
        await personal.personales_de_la_release(session, tenant_id, release_id)
    ):
        raise ConflictoDeRelease(personal.CODIGO, personal.MENSAJE)
    yanked = (
        await session.execute(
            text(
                "SELECT 1 FROM connection_releases r "
                "CROSS JOIN LATERAL jsonb_array_elements(r.manifest->'skills') s "
                "JOIN pack_versions pv ON pv.pack_id = s->>'pack_id' AND pv.version = s->>'version' "
                "WHERE r.tenant_id = :t AND r.id = :r AND pv.yanked LIMIT 1"
            ),
            {"t": tenant_id, "r": release_id},
        )
    ).first()
    if yanked is not None:
        raise ConflictoDeRelease(
            "habilidad_retirada", "Esa versión usa una habilidad retirada por seguridad."
        )


async def exigir_por_defecto_despierto(session: Any, tenant_id: uuid.UUID, release_id: uuid.UUID) -> None:
    """409 `agente_por_defecto_pausado` si el agente que atendería por defecto con esa versión está en pausa: la conexión
    dejaría de responder (enmienda 2027-01-02 de ADR-0200). El por defecto sale de la release con la regla del turno
    (`foco(None)`). `FOR SHARE` espera a una pausa a medias y hace esperar a la que llegue: esa ya ve la versión
    nueva y responde `agent_is_default`. No corre al volver atrás: un rollback de emergencia no recibe este 409."""
    from core.releases.cargar import ErrorDeRelease, cargar_release

    release = await cargar_release(session, tenant_id, release_id)
    if release is None:
        return
    try:
        por_defecto = release.foco(None)
    except ErrorDeRelease:
        return  # sin por defecto el turno ya falla cerrado por otro camino
    fila = (
        await session.execute(
            text("SELECT name, paused_at FROM agents WHERE tenant_id = :t AND id = :a FOR SHARE"),
            {"t": tenant_id, "a": por_defecto.agent_id},
        )
    ).first()
    if fila is not None and fila[1] is not None:
        raise ConflictoDeRelease(
            "agente_por_defecto_pausado",
            f"«{fila[0]}» atiende por defecto en esa versión y está en pausa: la conexión dejaría de responder a los "
            "clientes. Reanúdalo o crea una versión con otro agente por defecto.",
            {"agent_id": str(por_defecto.agent_id)},
        )


async def _apuntar(
    session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID, release_id: uuid.UUID
) -> None:
    await session.execute(
        text(
            "UPDATE channel_connections SET active_release_id = :r WHERE tenant_id = :t AND id = :c"
        ),
        {"t": tenant_id, "c": connection_id, "r": release_id},
    )


async def detener_canary(
    session: Any,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    canary_id: uuid.UUID,
    *,
    motivo: str,
    actor: str,
    metricas: dict[str, Any] | None = None,
) -> None:
    """`canary_stopped` con su motivo (`reason`) y los punteros del canary en NULL y 0, en la
    transacción de quien llama (con la conexión ya bloqueada). Como `canary_stopped` está en
    `RETIRAN`, sus conversaciones pasan a la activa en el siguiente turno."""
    await session.execute(
        text(
            "UPDATE channel_connections SET canary_release_id = NULL, canary_percent = 0 "
            "WHERE tenant_id = :t AND id = :c"
        ),
        {"t": tenant_id, "c": connection_id},
    )
    datos: dict[str, Any] = {"reason": motivo[:40]}
    if metricas:
        datos["metricas"] = metricas
    await registrar_evento(session, tenant_id, connection_id, canary_id, "canary_stopped", actor, datos)
    log.info("release_canary_detenido", connection_id=str(connection_id), reason=motivo)


async def promover(
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    release_id: uuid.UUID,
    *,
    actor: str,
    motivo: str = "manual",
    exencion: str | None = None,
    forzado_por_master: str | None = None,
) -> Cambio:
    """Activa la release (promoción total). 409 si ya es la activa, el gate la rechaza o hay un
    canary en curso (HU-AOS-32; las exenciones lo detienen con `reemplazado`).

    `exencion` solo la pasan los llamadores internos (`migrar_referencias`,
    `qa_datos`, `hotfix_yanked`); la API nunca la envía. `forzado_por_master` es el motivo escrito con el
    que un master salta el gate (la API lo exige de un master); queda en el evento."""
    _exigir_scope(tenant_id)
    async with get_session() as session:
        activa, canary = await _bloquear(session, tenant_id, connection_id)
        if canary is not None:
            if exencion is None:
                raise ConflictoDeRelease(
                    "canary_en_curso",
                    "Hay una versión en prueba con una parte de los clientes: detenla o publícala primero.",
                )
            await detener_canary(session, tenant_id, connection_id, canary, motivo=REEMPLAZADO, actor=actor)
        return await promover_en(
            session, tenant_id, connection_id, release_id, activa,
            actor=actor, motivo=motivo, exencion=exencion, forzado_por_master=forzado_por_master,
        )


async def promover_primer_especialista(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, release_id: uuid.UUID, *, actor: str
) -> bool:
    """ADR-0205 §4 (adenda, decisión del dueño del 2026-11-21): al publicar el primer especialista en una conexión
    que atendía solo el Coordinador, su release se activa sola. True si la promovió. No hace nada si la activa ya
    tiene especialistas, si la candidata no los tiene o si hay un canary en curso (ahí decide el dueño); el gate la
    deja pasar con `exento_primer_especialista` solo si la conexión nunca tuvo especialistas promovidos."""
    from core.releases.cargar import cargar_release

    _exigir_scope(tenant_id)
    async with get_session() as session:
        activa, canary = await _bloquear(session, tenant_id, connection_id)
        if canary is not None or activa == release_id:
            return False
        candidata = await cargar_release(session, tenant_id, release_id)
        base = await cargar_release(session, tenant_id, activa) if activa is not None else None
        if candidata is None or (activa is not None and base is None):
            return False
        if not await _es_primer_especialista(session, tenant_id, connection_id, candidata, base):
            return False
        try:
            await promover_en(
                session, tenant_id, connection_id, release_id, activa, actor=actor, motivo="primer_especialista"
            )
        except ConflictoDeRelease as exc:
            log.warning("primer_especialista_sin_promover", connection_id=str(connection_id), codigo=exc.codigo)
            return False
    return True


async def promover_en(
    session: Any,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    release_id: uuid.UUID,
    activa: uuid.UUID | None,
    *,
    actor: str,
    motivo: str = "manual",
    exencion: str | None = None,
    forzado_por_master: str | None = None,
    gate_heredado: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> Cambio:
    """El cuerpo de la promoción, en la sesión de quien llama (con la conexión bloqueada y la
    `activa` leída bajo ese lock). `gate_heredado`: el resultado del gate guardado al iniciar el
    canary (HU-AOS-32), válido porque la base no cambió; `extra` se suma al evento `promoted`."""
    forzado = bool(forzado_por_master and forzado_por_master.strip())
    release = await _release(session, tenant_id, connection_id, release_id)
    if activa == release_id:
        raise ConflictoDeRelease("ya_activa", "Esa versión ya es la activa.")
    await _exigir_utilizable(session, tenant_id, release_id, connection_id)
    if exencion is None:  # los procesos internos no se cortan: queda la alerta del turno
        await exigir_por_defecto_despierto(session, tenant_id, release_id)
    if gate_heredado is not None:
        aprobado, gate = True, str(gate_heredado.get("gate") or "sin_evaluar")
        tocados = dict(gate_heredado.get("gate_tocados") or {})
        if gate_heredado.get("gate_motivo"):
            forzado, forzado_por_master = True, str(gate_heredado["gate_motivo"])
    else:
        aprobado, gate, tocados = await gate_aprobado(
            session, tenant_id, release_id, activa, exencion=exencion, forzado=forzado
        )
    if not aprobado and gate == "pendiente":
        from core.releases import gate as svc_gate

        # `pendiente` solo sale con una activa (sin activa el gate es `exento_release_1`).
        medicion = (
            await svc_gate.ultima_medicion(session, tenant_id, release_id, activa) if activa is not None else None
        )
        raise ConflictoDeRelease(
            "gate_pendiente",
            "La versión todavía no se ha medido contra la activa. La medición está en camino; "
            "vuelve a intentarlo cuando termine.",
            {
                "estado": medicion["estado"] if medicion else "sin_medicion",
                "base_release_id": str(activa),
                "tocados": len(tocados),
            },
        )
    if not aprobado:
        raise ConflictoDeRelease(
            "gate_rechazado",
            "La versión no pasó el gate de pass^k: algún procedimiento quedó bajo el umbral "
            "o peor que la versión activa.",
        )
    await _apuntar(session, tenant_id, connection_id, release_id)
    datos: dict[str, Any] = {
        "from_release_id": str(activa) if activa else None,
        "reason": motivo[:40],
        "gate": gate,
        "gate_tocados": dict(sorted(tocados.items())[:_MAX_TOCADOS_EN_EVENTO]),
    }
    if forzado:
        datos["gate_motivo"] = str(forzado_por_master).strip()[:200]
    if gate == "aprobado":
        from core.releases import veredicto as svc_veredicto

        previo = await svc_veredicto.ultimo(session, tenant_id, release_id, activa)
        sin_medir = previo.get("sin_medir") if previo else None
        if sin_medir:
            datos["gate_sin_medir"] = list(sin_medir)[:_MAX_TOCADOS_EN_EVENTO]
    if extra:
        datos.update(extra)
    await registrar_evento(session, tenant_id, connection_id, release_id, "promoted", actor, datos)
    if forzado:
        from core.db.models import AuditLog

        # En la misma transacción que la promoción: no queda un forzado sin auditoría.
        session.add(
            AuditLog(
                tenant_id=tenant_id,
                actor=actor,
                action="release_gate_forzado",
                input={
                    "connection_id": str(connection_id),
                    "release_id": str(release_id),
                    "motivo": datos["gate_motivo"],
                },
            )
        )
    log.info(
        "release_promoted",
        connection_id=str(connection_id),
        number=release["number"],
        reason=motivo,
        gate=gate,
        procedimientos_tocados=len(tocados),
    )
    return Cambio(connection_id, activa, release_id, gate)


async def destino_de_rollback(
    session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID, activa: uuid.UUID
) -> uuid.UUID | None:
    """La release más reciente que estuvo activa, no es la activa y no se retiró por
    `rolled_back` después de su último `promoted`."""
    return (
        await session.execute(
            text(
                "WITH ultima AS ("
                "  SELECT release_id, max(created_at) AS promovida FROM release_events "
                "  WHERE tenant_id = :t AND connection_id = :c AND type = 'promoted' GROUP BY release_id) "
                "SELECT u.release_id FROM ultima u "
                "WHERE u.release_id <> :activa AND NOT EXISTS ("
                "  SELECT 1 FROM release_events e WHERE e.tenant_id = :t AND e.release_id = u.release_id "
                "  AND e.type = ANY(:retiran) AND e.created_at >= u.promovida) "
                "ORDER BY u.promovida DESC LIMIT 1"
            ),
            {"t": tenant_id, "c": connection_id, "activa": activa, "retiran": sorted(RETIRAN)},
        )
    ).scalar_one_or_none()


async def rollback(
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    *,
    actor: str,
    to_release_id: uuid.UUID | None = None,
    motivo: str = "manual",
) -> Cambio:
    """Vuelve a una release anterior (cambio de puntero). 409 sin release activa, sin destino
    posible, o si el destino es la activa o nunca estuvo activa."""
    _exigir_scope(tenant_id)
    async with get_session() as session:
        activa, canary = await _bloquear(session, tenant_id, connection_id)
        if activa is None:
            raise ConflictoDeRelease(
                "sin_release_activa", "La conexión no tiene una versión activa."
            )
        if canary is not None:
            raise ConflictoDeRelease(
                "canary_en_curso",
                "Hay una versión en prueba con una parte de los clientes: detenla primero.",
            )
        if to_release_id is None:
            destino = await destino_de_rollback(session, tenant_id, connection_id, activa)
            if destino is None:
                raise ConflictoDeRelease(
                    "sin_version_anterior", "No hay una versión anterior a la cual volver."
                )
        else:
            destino = to_release_id
            await _release(session, tenant_id, connection_id, destino)
            if destino == activa:
                raise ConflictoDeRelease("ya_activa", "Esa versión ya es la activa.")
            estuvo = (
                await session.execute(
                    text(
                        "SELECT 1 FROM release_events WHERE tenant_id = :t AND release_id = :r "
                        "AND type = 'promoted' LIMIT 1"
                    ),
                    {"t": tenant_id, "r": destino},
                )
            ).first()
            if estuvo is None:
                raise ConflictoDeRelease(
                    "nunca_activa", "Esa versión nunca estuvo activa: promuévela."
                )
        await _exigir_utilizable(session, tenant_id, destino, connection_id)
        await _apuntar(session, tenant_id, connection_id, destino)
        await registrar_evento(
            session,
            tenant_id,
            connection_id,
            activa,
            "rolled_back",
            actor,
            {"to_release_id": str(destino), "reason": motivo[:40]},
        )
        await registrar_evento(
            session,
            tenant_id,
            connection_id,
            destino,
            "promoted",
            actor,
            {"from_release_id": str(activa), "reason": "rollback"},
        )
    log.info("release_rolled_back", connection_id=str(connection_id), reason=motivo)
    return Cambio(connection_id, activa, destino, "rollback")


# ------------------------------------------------------------------ lectura
@dataclass(frozen=True)
class ReleaseVista:
    id: uuid.UUID
    number: int
    origin: str
    manifest_hash: str
    created_at: datetime
    active: bool
    canary: bool
    last_event: str | None
    last_event_at: datetime | None
    # HU-AOS-27: el último evento de ciclo de vida (`last_event` lo pisan los del gate) y si fue la
    # detención del dueño (`invalid` con `reason = detenida_por_dueno`).
    lifecycle: str | None = None
    detenida: bool = False


async def _punteros(
    session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID
) -> tuple[Any, Any]:
    fila = (
        await session.execute(
            text(
                "SELECT active_release_id, canary_release_id FROM channel_connections "
                "WHERE tenant_id = :t AND id = :c AND deleted_at IS NULL"
            ),
            {"t": tenant_id, "c": connection_id},
        )
    ).first()
    if fila is None:
        raise ConexionNoEncontrada(str(connection_id))
    return fila[0], fila[1]


async def listar(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, *, limite: int = 50, antes_de: int | None = None
) -> list[ReleaseVista]:
    """Releases de la conexión, de la más nueva a la más vieja (keyset por `number`)."""
    _exigir_scope(tenant_id)
    async with get_session() as session:
        activa, canary = await _punteros(session, tenant_id, connection_id)
        filas = (
            await session.execute(
                text(
                    "SELECT r.id, r.number, r.origin, r.manifest_hash, r.created_at, e.type, e.created_at, "
                    "  v.type, v.data->>'reason' "
                    "FROM connection_releases r "
                    "LEFT JOIN LATERAL (SELECT type, created_at FROM release_events ev "
                    "  WHERE ev.tenant_id = r.tenant_id AND ev.release_id = r.id "
                    "  ORDER BY ev.created_at DESC LIMIT 1) e ON true "
                    "LEFT JOIN LATERAL (SELECT type, data FROM release_events cv "
                    "  WHERE cv.tenant_id = r.tenant_id AND cv.release_id = r.id AND cv.type = ANY(:ciclo) "
                    "  ORDER BY cv.created_at DESC LIMIT 1) v ON true "
                    "WHERE r.tenant_id = :t AND r.connection_id = :c AND (cast(:antes AS integer) IS NULL OR r.number < cast(:antes AS integer)) "
                    "ORDER BY r.number DESC LIMIT :lim"
                ),
                {
                    "t": tenant_id,
                    "c": connection_id,
                    "antes": antes_de,
                    "lim": max(1, min(limite, 200)),
                    "ciclo": list(CICLO_DE_VIDA),
                },
            )
        ).all()
    return [
        ReleaseVista(
            f[0], f[1], f[2], f[3], f[4], f[0] == activa, f[0] == canary, f[5], f[6], f[7],
            bloqueada(f[7], f[8]),
        )
        for f in filas
    ]


async def obtener(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, release_id: uuid.UUID
) -> tuple[ReleaseVista, dict[str, Any], list[dict[str, Any]]]:
    """La release, su manifiesto (completo: quien llama lo resume) y sus eventos."""
    _exigir_scope(tenant_id)
    async with get_session() as session:
        activa, canary = await _punteros(session, tenant_id, connection_id)
        fila = (
            await session.execute(
                text(
                    "SELECT id, number, origin, manifest_hash, created_at, manifest FROM connection_releases "
                    "WHERE tenant_id = :t AND connection_id = :c AND id = :r"
                ),
                {"t": tenant_id, "c": connection_id, "r": release_id},
            )
        ).first()
        if fila is None:
            raise ReleaseNoEncontrada(str(release_id))
        eventos = [
            dict(e)
            for e in (
                await session.execute(
                    text(
                        "SELECT type, data, actor, created_at FROM release_events "
                        "WHERE tenant_id = :t AND release_id = :r ORDER BY created_at, id LIMIT 500"
                    ),
                    {"t": tenant_id, "r": release_id},
                )
            ).mappings()
        ]
    ultimo = eventos[-1] if eventos else None
    ciclo = next((e for e in reversed(eventos) if e["type"] in CICLO_DE_VIDA), None)
    vista = ReleaseVista(
        fila[0],
        fila[1],
        fila[2],
        fila[3],
        fila[4],
        fila[0] == activa,
        fila[0] == canary,
        ultimo["type"] if ultimo else None,
        ultimo["created_at"] if ultimo else None,
        ciclo["type"] if ciclo else None,
        bool(ciclo and bloqueada(ciclo["type"], (ciclo["data"] or {}).get("reason"))),
    )
    return vista, fila[5], eventos


async def detener(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, release_id: uuid.UUID, *, actor: str
) -> None:
    """El dueño detiene una candidata (HU-AOS-27): queda `invalid` y no se puede promover. Bajo el
    `FOR UPDATE` de la conexión. 409 si es la activa, la canary o ya está retirada."""
    _exigir_scope(tenant_id)
    async with get_session() as session:
        activa, canary = await _bloquear(session, tenant_id, connection_id)
        await _release(session, tenant_id, connection_id, release_id)
        if release_id == activa:
            raise ConflictoDeRelease("ya_activa", "Esa versión es la activa: para dejarla, vuelve a la anterior.")
        if release_id == canary:
            raise ConflictoDeRelease("es_canary", "Esa versión está en prueba con una parte de los clientes.")
        if bloqueada(*await ultimo_ciclo(session, tenant_id, release_id)):
            raise ConflictoDeRelease("ya_detenida", "Esa versión ya está detenida.")
        await registrar_evento(
            session, tenant_id, connection_id, release_id, "invalid", actor, {"reason": DETENIDA_POR_DUENO}
        )
    log.info("release_detenida", connection_id=str(connection_id), release_id=str(release_id))


async def esta_detenida(tenant_id: uuid.UUID, release_id: uuid.UUID) -> bool:
    """¿La release está bloqueada (detenida por el dueño o retirada por el sistema por ir peor)? El
    build idempotente la devuelve si se reconstruye lo mismo y responde 409 `version_detenida`."""
    _exigir_scope(tenant_id)
    async with get_session() as session:
        return bloqueada(*await ultimo_ciclo(session, tenant_id, release_id))


__all__ = [
    "BLOQUEAN",
    "CICLO_DE_VIDA",
    "DETENIDA_POR_DUENO",
    "REEMPLAZADO",
    "RETIRAN",
    "Cambio",
    "ConflictoDeRelease",
    "ReleaseNoEncontrada",
    "ReleaseVista",
    "bloqueada",
    "destino_de_rollback",
    "detener",
    "detener_canary",
    "esta_detenida",
    "gate_aprobado",
    "listar",
    "obtener",
    "promover",
    "promover_en",
    "rollback",
    "ultimo_ciclo",
]
