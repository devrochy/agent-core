"""Normaliza los superpoderes de pago de los agentes existentes (fase 3 de «Lo que sabe»).

Desde la fase 3 el servidor activa solo `pago_en_linea` y `comprobar_transferencia` según los tipos de pago que el
agente ofrece, y `tomar_pedido` siempre (`core/agents/procedimientos_de_pago.py`). Eso se aplica al PUBLICAR; este
script pone al día lo que ya existe, sin esperar a que el dueño publique:

1. **Borrador:** lo corrige igual que lo haría el editor al publicar (y deja auditoría).
2. **Versión publicada** (solo con `--publicar`): si la versión vigente difiere de lo derivado, publica una nueva en
   las conexiones donde el agente ya está. Se salta al agente cuyo borrador tiene cambios del dueño sin publicar: no se
   publica trabajo a medias; ese agente solo recibe el arreglo en el borrador.

Uso:
  python scripts/normalizar_superpoderes_de_pago.py                      # dry-run: no escribe nada
  python scripts/normalizar_superpoderes_de_pago.py --tenant <uuid>      # un negocio
  python scripts/normalizar_superpoderes_de_pago.py --apply              # corrige borradores
  python scripts/normalizar_superpoderes_de_pago.py --apply --publicar   # y publica donde haga falta

Idempotente: sobre lo ya normalizado no hace nada. Hacer respaldo antes de `--apply` (skill `respaldo-test`).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent.parent))

ACTOR = "script:normalizar_superpoderes_de_pago"


def _ids(contenido: Any) -> list[str]:
    refs = contenido.get("procedures") if isinstance(contenido, dict) else None
    return [str(r.get("id")) for r in refs or [] if isinstance(r, dict)]


def _comparable(contenido: Any) -> dict[str, Any]:
    """El contenido sin lo que fija el publicar (el modelo principal y el del router salen del nivel de IA)."""
    base = dict(contenido) if isinstance(contenido, dict) else {}
    modelo = base.get("model")
    if isinstance(modelo, dict):
        base["model"] = {k: v for k, v in modelo.items() if k not in ("primary", "router")}
    return base


def _diferencia(antes: Any, despues: Any) -> dict[str, list[str]]:
    a, d = _ids(antes), _ids(despues)
    return {"agrega": [i for i in d if i not in a], "quita": [i for i in a if i not in d]}


async def _normalizar_negocio(
    tenant_id: uuid.UUID, *, aplicar: bool, publicar: bool
) -> dict[str, Any]:
    from core.agents import editor, versiones
    from core.db.models import AuditLog
    from core.db.session import get_session
    from core.kernel.procedures import catalogo_de_acciones
    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    resumen: dict[str, Any] = {"tenant_id": str(tenant_id), "agentes": []}
    async with tenant_scope(tenant_id):
        habilitados = await editor.habilitados_del_negocio(tenant_id)
        catalogo = catalogo_de_acciones(plugin_manager.list_modules())
        for agente, _ultima in await versiones.listar_agentes(tenant_id):
            if agente.kind != "specialist" or agente.status != "active":
                continue
            borrador = await versiones.obtener_borrador(tenant_id, agente.id)
            contenido = borrador.content if isinstance(borrador.content, dict) else {}
            derivado = await editor.derivar_superpoderes_de_pago(
                tenant_id, agente, contenido, habilitados
            )
            vigentes = await versiones.listar_versiones(tenant_id, agente.id)
            vigente = vigentes[0] if vigentes else None
            publicada = (
                vigente.content
                if vigente is not None and isinstance(vigente.content, dict)
                else None
            )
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
            # corrida anterior con --apply arregló el borrador y falta publicar).
            sin_pendientes = publicada is not None and _comparable(contenido) in (
                _comparable(publicada),
                _comparable(derivada_publicada),
            )
            fila: dict[str, Any] = {
                "agente_id": str(agente.id),
                "key": agente.key,
                "borrador": _diferencia(contenido, derivado) if cambia_borrador else None,
                "publicada": _diferencia(publicada, derivada_publicada)
                if cambia_publicada
                else None,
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

            if cambia_borrador:
                await versiones.guardar_borrador(
                    tenant_id,
                    agente.id,
                    derivado,
                    borrador.lock_version,
                    catalogo=catalogo,
                    actor=None,
                )
                async with get_session() as session:
                    session.add(
                        AuditLog(
                            tenant_id=tenant_id,
                            actor=ACTOR,
                            action="agent.superpoderes_de_pago_normalizados",
                            input={"agente_id": str(agente.id), **fila["borrador"]},
                        )
                    )
            if cambia_publicada and sin_pendientes and publicar:
                fila["publicar"] = await _publicar(tenant_id, agente, habilitados, catalogo)
    return resumen


async def _publicar(tenant_id: uuid.UUID, agente: Any, habilitados: set[str], catalogo: Any) -> str:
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
            admin_id=None,
            actor=ACTOR,
            lock_version=borrador.lock_version,
            notes="Superpoderes de pago al día con los tipos de pago del negocio.",
        )
    except (ErrorDelEditor, versiones.ErroresDeContrato) as exc:
        return f"falló: {exc}"
    return f"publicada v{resultado.version.version} en {len(conexiones)} conexión(es)"


async def _ejecutar(
    tenant: uuid.UUID | None, *, aplicar: bool, publicar: bool
) -> list[dict[str, Any]]:
    from sqlalchemy import select

    from core.db.models import Tenant
    from core.db.session import get_session
    from core.plugin_manager import plugin_manager
    from core.tools.core_skill import register_core_skills_lazy

    plugin_manager.scan()  # los procedimientos y el catálogo salen de los packs instalados
    # Las acciones del agente salen de `mcp_host`, que solo se llena al activar los packs: sin esto un
    # flujo guardado ve todas sus acciones como «no disponibles» y la publicación falla (como en el worker).
    register_core_skills_lazy()  # las del core (captar leads, datos del cliente…), como en el arranque de la API
    await plugin_manager.ensure_process_activation()
    async with get_session() as session:
        consulta = select(Tenant.id).where(Tenant.deleted_at.is_(None))
        if tenant is not None:
            consulta = consulta.where(Tenant.id == tenant)
        ids = list((await session.execute(consulta)).scalars().all())

    salida: list[dict[str, Any]] = []
    for tenant_id in ids:
        resumen = await _normalizar_negocio(tenant_id, aplicar=aplicar, publicar=publicar)
        if resumen["agentes"]:
            salida.append(resumen)
    return salida


def _linea(cambio: dict[str, list[str]] | None) -> str:
    if not cambio:
        return "sin cambios"
    partes = [f"+{i}" for i in cambio["agrega"]] + [f"-{i}" for i in cambio["quita"]]
    return ", ".join(partes)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--tenant", type=uuid.UUID, default=None, help="Solo este negocio.")
    parser.add_argument(
        "--apply", action="store_true", help="Corrige los borradores (sin esto es dry-run)."
    )
    parser.add_argument(
        "--publicar",
        action="store_true",
        help="Con --apply: publica donde la versión vigente difiere.",
    )
    args = parser.parse_args()
    if args.publicar and not args.apply:
        parser.error("--publicar necesita --apply")

    resumen = asyncio.run(_ejecutar(args.tenant, aplicar=args.apply, publicar=args.publicar))
    modo = "APLICADO" if args.apply else "DRY-RUN"
    total = sum(len(f["agentes"]) for f in resumen)
    print(f"[{modo}] negocios con cambios: {len(resumen)} · agentes: {total}")
    for fila in resumen:
        print(f"- {fila['tenant_id']}")
        for a in fila["agentes"]:
            print(f"  · {a['key']} ({a['agente_id']})")
            print(f"      borrador: {_linea(a['borrador'])}")
            print(f"      publicada: {_linea(a['publicada'])} → {a['publicar']}")
    if not args.apply and resumen:
        print("\nNada se escribió. Vuelve a ejecutarlo con --apply para corregir los borradores.")


if __name__ == "__main__":
    main()
