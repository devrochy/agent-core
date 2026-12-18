"""Mantiene al día los superpoderes de pago de los agentes cuando cambian los pagos del negocio (ADR-0220).

Los activa el servidor según lo que cada agente ofrece (`core.agents.procedimientos_de_pago`). Eso se aplica al
PUBLICAR; este módulo lo aplica también cuando el dueño cambia los pagos, para que el agente en vivo no se quede con
lo de antes hasta la próxima publicación:

1. **Borrador:** se corrige igual que lo haría el editor al publicar.
2. **Versión vigente:** si difiere de lo derivado, se publica una versión nueva en las conexiones donde el agente ya
   está. Es lo mismo que hace el dueño al publicar: queda una release **candidata** por conexión; activarla sigue el
   flujo de siempre (salvo el primer especialista de una conexión, que se activa sola, ADR-0205 §4). Se salta al agente
   cuyo borrador tiene cambios del dueño sin publicar (no se publica trabajo a medias; solo recibe el arreglo en el
   borrador y el panel ya avisa de que hay cambios sin publicar) y a quien no puede publicar (`puede_publicar=False`:
   publicar pide también la sección `connections` con escritura).

Lo usan las rutas de tipos de pago (`sincronizar_tras_cambio_de_pagos`, nunca rompe la respuesta) y el script
`scripts/normalizar_superpoderes_de_pago.py` (`sincronizar_negocio`).
"""

from __future__ import annotations

import uuid
from typing import Any

import structlog

log = structlog.get_logger(__name__)

ACTOR_AUTOMATICO = "sistema:pagos_del_agente"
_NOTA = "Superpoderes de pago al día con los tipos de pago del negocio."


def ids_de(contenido: Any) -> list[str]:
    refs = contenido.get("procedures") if isinstance(contenido, dict) else None
    return [str(r.get("id")) for r in refs or [] if isinstance(r, dict)]


def comparable(contenido: Any) -> dict[str, Any]:
    """El contenido sin lo que fija el publicar (el modelo principal y el del router salen del nivel de IA)."""
    base = dict(contenido) if isinstance(contenido, dict) else {}
    modelo = base.get("model")
    if isinstance(modelo, dict):
        base["model"] = {k: v for k, v in modelo.items() if k not in ("primary", "router")}
    return base


def diferencia(antes: Any, despues: Any) -> dict[str, list[str]]:
    a, d = ids_de(antes), ids_de(despues)
    return {"agrega": [i for i in d if i not in a], "quita": [i for i in a if i not in d]}


async def sincronizar_negocio(
    tenant_id: uuid.UUID,
    *,
    aplicar: bool,
    publicar: bool,
    actor: str = ACTOR_AUTOMATICO,
    agent_id: uuid.UUID | None = None,
    admin_id: uuid.UUID | None = None,
    puede_publicar: bool = True,
) -> dict[str, Any]:
    """Pone al día (o, sin `aplicar`, solo informa) los agentes especialistas activos del negocio.

    `agent_id` limita a un agente. `admin_id`/`actor` dejan rastro de quién causó el cambio; `puede_publicar=False`
    (quien cambió los pagos no tiene permiso de publicar) deja solo el arreglo del borrador. Devuelve `{"tenant_id", "agentes": [...]}` con una fila por agente que cambia.
    """
    from core.agents import editor, versiones
    from core.db.models import AuditLog
    from core.db.session import get_session
    from core.kernel.procedures import catalogo_de_acciones
    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    publicar = publicar and puede_publicar
    resumen: dict[str, Any] = {"tenant_id": str(tenant_id), "agentes": []}
    async with tenant_scope(tenant_id):
        habilitados = await editor.habilitados_del_negocio(tenant_id)
        catalogo = catalogo_de_acciones(plugin_manager.list_modules())
        for agente, _ultima in await versiones.listar_agentes(tenant_id):
            if agente.kind != "specialist" or agente.status != "active":
                continue
            if agent_id is not None and agente.id != agent_id:
                continue
            borrador = await versiones.obtener_borrador(tenant_id, agente.id)
            contenido = borrador.content if isinstance(borrador.content, dict) else {}
            derivado = await editor.derivar_superpoderes_de_pago(tenant_id, agente, contenido, habilitados)
            vigentes = await versiones.listar_versiones(tenant_id, agente.id)
            vigente = vigentes[0] if vigentes else None
            publicada = vigente.content if vigente is not None and isinstance(vigente.content, dict) else None
            derivada_publicada = (
                await editor.derivar_superpoderes_de_pago(tenant_id, agente, publicada, habilitados)
                if publicada is not None
                else None
            )
            cambia_borrador = derivado != contenido
            cambia_publicada = derivada_publicada is not None and derivada_publicada != publicada
            if not cambia_borrador and not cambia_publicada:
                continue
            # Sin cambios del dueño pendientes: el borrador es lo publicado, o lo publicado ya corregido (si una
            # corrida anterior arregló el borrador y falta publicar).
            sin_pendientes = publicada is not None and comparable(contenido) in (
                comparable(publicada),
                comparable(derivada_publicada),
            )
            fila: dict[str, Any] = {
                "agente_id": str(agente.id),
                "key": agente.key,
                "borrador": diferencia(contenido, derivado) if cambia_borrador else None,
                "publicada": diferencia(publicada, derivada_publicada) if cambia_publicada else None,
                "publicar": "no_aplica",
            }
            resumen["agentes"].append(fila)
            if cambia_publicada:
                if not sin_pendientes:
                    fila["publicar"] = "omitida: el borrador tiene cambios del dueño sin publicar"
                elif not publicar:
                    fila["publicar"] = "pendiente (usa --publicar)"
                else:
                    fila["publicar"] = "se publicará"
            if not aplicar:
                continue
            try:
                lock = borrador.lock_version
                if cambia_borrador:
                    guardado = await versiones.guardar_borrador(
                        tenant_id, agente.id, derivado, borrador.lock_version, catalogo=catalogo, actor=None
                    )
                    lock = guardado.lock_version
                    async with get_session() as session:
                        session.add(
                            AuditLog(
                                tenant_id=tenant_id,
                                actor=actor,
                                action="agent.superpoderes_de_pago_normalizados",
                                input={"agente_id": str(agente.id), **fila["borrador"]},
                            )
                        )
                if cambia_publicada and sin_pendientes and publicar:
                    # El `lock_version` es el de ESTE borrador (el que se decidió publicar): si el dueño lo editó
                    # mientras tanto, el editor lo rechaza en vez de publicar su trabajo a medias.
                    fila["publicar"] = await _publicar(tenant_id, agente, habilitados, catalogo, actor, admin_id, lock)
            except Exception as exc:  # un agente que falla no deja sin sincronizar a los demás
                log.exception("sincronizar_pagos_agente_fallo", tenant_id=str(tenant_id), agente=str(agente.id))
                fila["publicar"] = f"falló: {type(exc).__name__}"
    return resumen


async def _publicar(
    tenant_id: uuid.UUID,
    agente: Any,
    habilitados: set[str],
    catalogo: Any,
    actor: str,
    admin_id: uuid.UUID | None,
    lock_version: int,
) -> str:
    """Publica una versión nueva en las conexiones donde el agente ya está."""
    from core.agents import editor, versiones
    from core.agents.editor import ErrorDelEditor

    borrador = await versiones.obtener_borrador(tenant_id, agente.id)
    necesarias = editor.habilidades_del_contenido(borrador.content)
    destinos = await editor.destinos(tenant_id, agente.id, necesarias, habilitados)
    conexiones = [d.connection_id for d in destinos if d.installed]
    if not conexiones:
        return "omitida: el agente no está en ninguna conexión"
    try:
        resultado = await editor.publicar_en_conexiones(
            tenant_id,
            agente.id,
            conexiones,
            catalogo=catalogo,
            admin_id=admin_id,
            actor=actor,
            lock_version=lock_version,
            notes=_NOTA,
        )
    except (ErrorDelEditor, versiones.ErroresDeContrato) as exc:
        return f"falló: {exc}"
    bien = [c for c in resultado.connections if c.error is None]
    fallidas = len(resultado.connections) - len(bien)
    texto = f"publicada v{resultado.version.version} en {len(bien)} conexión(es)"
    return texto + (f"; {fallidas} con error" if fallidas else "")


async def sincronizar_tras_cambio_de_pagos(
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID | None = None,
    *,
    admin_id: uuid.UUID | None = None,
    puede_publicar: bool = True,
) -> None:
    """Para las rutas de pagos: pone al día los agentes del negocio (o uno) y publica donde haga falta.

    Nunca lanza: el dueño ya guardó su cambio de pagos y eso no debe fallar porque la sincronización tenga un problema;
    queda en el log y el próximo publicar (o el script) lo corrige.
    """
    try:
        resumen = await sincronizar_negocio(
            tenant_id,
            aplicar=True,
            publicar=True,
            actor=f"admin:{admin_id}" if admin_id else ACTOR_AUTOMATICO,
            agent_id=agent_id,
            admin_id=admin_id,
            puede_publicar=puede_publicar,
        )
    except Exception:
        log.exception("sincronizar_pagos_fallo", tenant_id=str(tenant_id), agent_id=str(agent_id) if agent_id else None)
        return
    for fila in resumen["agentes"]:
        log.info("sincronizar_pagos", tenant_id=str(tenant_id), agente=fila["agente_id"], publicar=fila["publicar"])
