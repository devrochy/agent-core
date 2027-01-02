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

La lógica vive en `core/agents/sincronizar_pagos.py`: las rutas de tipos de pago la corren solas cuando el dueño cambia
sus pagos; este script sirve para ponerse al día de una vez (por ejemplo tras un despliegue).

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


def _diferencia(antes: Any, despues: Any) -> dict[str, list[str]]:
    from core.agents.sincronizar_pagos import diferencia

    return diferencia(antes, despues)


async def _normalizar_negocio(tenant_id: uuid.UUID, *, aplicar: bool, publicar: bool) -> dict[str, Any]:
    from core.agents.sincronizar_pagos import sincronizar_negocio

    return await sincronizar_negocio(tenant_id, aplicar=aplicar, publicar=publicar, actor=ACTOR)


async def _ejecutar(
    tenant: uuid.UUID | None, *, aplicar: bool, publicar: bool
) -> list[dict[str, Any]]:
    from sqlalchemy import select

    from core.composicion.core_skill import register_core_skills_lazy
    from core.db.models import Tenant
    from core.db.session import get_session
    from core.plugin_manager import plugin_manager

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
