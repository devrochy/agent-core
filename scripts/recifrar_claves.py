"""Re-cifra los secretos guardados con una clave vieja a la clave activa (HU-ARCH-43, ADR-0027).

Para rotar `TOKEN_MASTER_KEYS` sin perder datos: añade la clave nueva junto a la vieja, ponla en
`TOKEN_ACTIVE_KEY_ID`, corre este script y, cuando el conteo de la clave vieja sea 0, quítala.

Uso:
  python scripts/recifrar_claves.py                 # dry-run: no escribe nada, informa por tabla
  python scripts/recifrar_claves.py --apply         # re-cifra de verdad
  python scripts/recifrar_claves.py --tenant <uuid> [--apply]

Es idempotente (lo que ya está con la clave activa no se toca), recorre negocio por negocio bajo RLS y
no imprime ni loguea ningún valor. Sale con código 1 si alguna fila no se pudo descifrar. Una fila que
alguien guarda mientras corre se cuenta como «cambiada» y queda para otra pasada.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))


def _aad_facturacion(fila: dict) -> bytes:
    from pack_invoicing.emisor import _aad

    return _aad(fila["tenant_id"], fila["id"])


def _aad_cuenta_de_pago(fila: dict) -> bytes:
    from pack_payments.cuentas import _aad

    return _aad(fila["tenant_id"], fila["id"])


def columnas_completas() -> tuple:
    """Columnas del core más las de los packs (cada pack aporta su AAD; el core no puede importarlos)."""
    from core.shared.recifrado import COLUMNAS_CORE, ColumnaCifrada

    return (
        *COLUMNAS_CORE,
        ColumnaCifrada("pack_invoicing_settings", "secretos_cifrados", ("id",), _aad_facturacion),
        ColumnaCifrada("pack_payments_accounts", "secretos_cifrados", ("id",), _aad_cuenta_de_pago),
    )


def _informe(resultado: dict, *, aplicar: bool, activa: str) -> int:
    from core.shared.recifrado import Conteo

    total = Conteo("TOTAL")
    cabecera = f"{'columna':48} {'filas':>6} {'al día':>7} {'migradas' if aplicar else 'a migrar':>9} {'fallidas':>9} {'cambiadas':>10}"
    print(f"Clave activa: {activa}  ·  modo: {'APLICAR' if aplicar else 'dry-run (no escribe)'}")
    print(cabecera)
    for nombre in sorted(resultado):
        c = resultado[nombre]
        total.sumar(c)
        extra = "  (tabla ausente: pack no instalado)" if c.ausente else ""
        print(f"{nombre:48} {c.total:>6} {c.al_dia:>7} {c.migradas:>9} {c.fallidas:>9} {c.cambiadas:>10}{extra}")
    print(
        f"{'TOTAL':48} {total.total:>6} {total.al_dia:>7} {total.migradas:>9} {total.fallidas:>9} {total.cambiadas:>10}"
    )
    print("Filas por clave al empezar:", dict(sorted(total.por_clave.items())) or "ninguna")
    for fallo in total.fallos:
        print("  FALLO", fallo)
    if total.cambiadas:
        print("Hay filas cambiadas durante la corrida: vuelve a correr el script.")
    restantes = {k: n for k, n in total.por_clave.items() if k != activa}
    if aplicar and not total.fallidas and not total.cambiadas:
        print("Listo: ninguna fila queda con otra clave." if restantes else "Todo estaba al día.")
    return 1 if total.fallidas else 0


async def _main(args: argparse.Namespace) -> int:
    from core.shared.recifrado import clave_activa, recifrar_todo

    tenant = uuid.UUID(args.tenant) if args.tenant else None
    resultado = await recifrar_todo(aplicar=args.apply, tenant_id=tenant, columnas=columnas_completas())
    return _informe(resultado, aplicar=args.apply, activa=clave_activa())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="re-cifra de verdad (sin esto es dry-run)")
    parser.add_argument("--dry-run", action="store_true", help="no escribe (es el modo por defecto)")
    parser.add_argument("--tenant", help="solo este negocio (uuid)")
    args = parser.parse_args()
    if args.apply and args.dry_run:
        parser.error("--apply y --dry-run son excluyentes")
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
