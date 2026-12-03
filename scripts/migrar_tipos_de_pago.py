"""Migra lo que los packs guardaban de pagos a los tipos de pago del negocio (ADR-0220, HU-PAG-04).

Lee, por negocio: la cuenta Wompi que eligió cada agente con Pagos, las cuentas de transferencia y las formas de pago de
cada agente de Ventas (config fusionada con la del negocio) y la cuenta informativa de cobranza. Crea los tipos que
faltan y guarda la selección de los agentes cuyo comportamiento difiere del valor por defecto. Las reglas están en
`core.payments.migracion` (puras y con pruebas).

Uso:
  python scripts/migrar_tipos_de_pago.py                                  # dry-run: muestra el plan, no escribe
  python scripts/migrar_tipos_de_pago.py --tenant <uuid>                  # dry-run de un negocio
  python scripts/migrar_tipos_de_pago.py --apply --respaldo-confirmado    # aplica

Antes de `--apply`: respaldo de la base (pg_dump), y que el despliegue con la migración 0168 ya esté. No borra ni toca la
config vieja (`transfer_accounts`, `payment_forms`, instalaciones de Pagos): eso lo retira HU-PAG-05. Es idempotente:
correrlo otra vez no crea nada que ya exista. Un negocio por encima del tope de su plan conserva sus cuentas (no puede
agregar más). Imprime un JSON con el plan y los avisos por negocio; un negocio que falla no detiene a los demás.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent.parent))


async def _config_de_comercio(agent_id: uuid.UUID) -> Any:
    """La config de Comercio del agente fusionada con la del negocio. Sin config del negocio (la habilidad quedó pendiente),
    solo lo que el agente guardó en su instalación: ahí viven las cuentas y las formas, y un agente así no frena el job."""
    from types import SimpleNamespace

    from core.agents.instalaciones_agente import config_del_agente
    from core.plugin_manager import plugin_manager
    from core.shared.exceptions import PluginConfigError
    from core.shared.tenant import get_current_tenant_id

    try:
        return await plugin_manager.load_config("pack_commerce", agent_id=agent_id)
    except PluginConfigError:
        tenant_id = get_current_tenant_id()
        propios = await config_del_agente(tenant_id, agent_id, "pack_commerce") if tenant_id else None
        return SimpleNamespace(**(propios or {}))


async def _entrada_de_agentes() -> list[Any]:
    """Un `AgenteEntrada` por agente con Comercio o Pagos instalado (dentro del `tenant_scope` del negocio)."""
    from pack_payments.cuentas import cuenta_del_agente
    from sqlalchemy import text

    from core.db.session import get_session
    from core.payments.migracion import AgenteEntrada
    from core.shared.tenant import get_current_tenant_id

    async with get_session() as session:
        filas = (
            await session.execute(
                text(
                    "SELECT agent_id, array_agg(DISTINCT pack_id) AS packs FROM pack_installations "
                    "WHERE tenant_id = :t AND scope = 'agent' AND deleted_at IS NULL "
                    "AND pack_id IN ('pack_commerce', 'pack_payments') GROUP BY agent_id ORDER BY agent_id"
                ),
                {"t": get_current_tenant_id()},
            )
        ).all()
    agentes = []
    for fila in filas:
        tiene_comercio, tiene_pagos = "pack_commerce" in fila.packs, "pack_payments" in fila.packs
        config = await _config_de_comercio(fila.agent_id) if tiene_comercio else None
        cuenta = await cuenta_del_agente(fila.agent_id) if tiene_pagos else None
        agentes.append(
            AgenteEntrada(
                agent_id=fila.agent_id,
                tiene_comercio=tiene_comercio,
                tiene_pagos=tiene_pagos,
                cuenta_id=str(cuenta) if cuenta else None,
                cuentas=[dict(c) for c in (getattr(config, "transfer_accounts", None) or []) if isinstance(c, dict)],
                formas=getattr(config, "payment_forms", None),
                proof=bool(getattr(config, "transfer_proof_required", True)),
                ocr=bool(getattr(config, "transfer_ocr_enabled", True)),
            )
        )
    return agentes


async def _cobranza() -> dict[str, Any] | None:
    from core.plugin_manager import plugin_manager

    try:
        config = await plugin_manager.load_config("pack_cobranza")
    except Exception:
        return None
    if config is None:
        return None
    return {c: getattr(config, c, "") for c in ("pago_banco", "pago_tipo_cuenta", "pago_numero_cuenta", "pago_titular", "pago_alias")}


async def _migrar_negocio(tenant_id: uuid.UUID, *, aplicar: bool) -> dict[str, Any]:
    from core.payments import tipos_servicio
    from core.payments.migracion import clave_de_tipo, clave_visible, planear
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tenant_id):
        existentes = await tipos_servicio.listar()
        plan = planear(existentes, await _entrada_de_agentes(), await _cobranza())
        resumen: dict[str, Any] = {
            "tenant_id": str(tenant_id),
            "crear": [{"clave": clave_visible(t.clave), "kind": t.kind, "nombre": t.nombre} for t in plan.crear],
            "selecciones": {str(a): [clave_visible(k) for k in claves] for a, claves in plan.selecciones.items()},
            "avisos": list(plan.avisos),
        }
        if not aplicar:
            return resumen
        ids = {k: t.id for t in existentes if (k := clave_de_tipo(t))}
        for nuevo in plan.crear:
            try:
                ids[nuevo.clave] = (
                    await tipos_servicio.crear(nuevo.kind, nuevo.nombre, nuevo.config, respetar_tope=False)
                ).id
            except ValueError as exc:  # p. ej. una cuenta Wompi que ya no existe: no frena el resto del negocio
                resumen["avisos"].append(f"No se creó {clave_visible(nuevo.clave)}: {type(exc).__name__}")
        for agente, claves in plan.selecciones.items():
            faltan = [k for k in claves if k not in ids]
            if faltan:
                resumen["avisos"].append(f"El agente {agente} no recibió selección: faltan {[clave_visible(k) for k in faltan]}.")
                continue
            await tipos_servicio.guardar_seleccion(agente, [ids[k] for k in claves])
        resumen["aplicado"] = True
        return resumen


async def _negocios(solo: uuid.UUID | None) -> list[uuid.UUID]:
    from sqlalchemy import text

    from core.db.session import get_session

    if solo is not None:
        return [solo]
    async with get_session() as session:
        filas = (await session.execute(text("SELECT id FROM tenants WHERE status = 'active' ORDER BY created_at"))).all()
    return [f.id for f in filas]


async def _main(args: argparse.Namespace) -> int:
    if args.apply and not args.respaldo_confirmado:
        print("Con --apply hace falta --respaldo-confirmado: haz el respaldo de la base antes.", file=sys.stderr)
        return 2
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    reportes, fallos = [], 0
    for tenant_id in await _negocios(uuid.UUID(args.tenant) if args.tenant else None):
        try:
            reportes.append(await _migrar_negocio(tenant_id, aplicar=args.apply))
        except Exception as exc:
            fallos += 1
            reportes.append({"tenant_id": str(tenant_id), "error": type(exc).__name__})
    print(json.dumps({"aplicado": args.apply, "negocios": reportes}, ensure_ascii=False, indent=2))
    return 1 if fallos else 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="escribe (por defecto solo muestra el plan)")
    parser.add_argument("--respaldo-confirmado", action="store_true", help="confirma que ya hiciste el respaldo de la base")
    parser.add_argument("--tenant", help="solo este negocio (uuid)")
    raise SystemExit(asyncio.run(_main(parser.parse_args())))


if __name__ == "__main__":
    main()
