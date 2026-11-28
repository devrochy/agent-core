"""Crons del programa de referidos (HU-REF-08, SPEC-55, ADR-0214 §6): liberación de los dos abonos, reintento del
regalo del referido y recalificación de un pago cuyo evento se perdió.

Registrados en `celery_app.py` junto a los de facturación (`core_cron`, ADR-0183); la lógica vive en
`core/referrals/liberacion.py`. Con el programa apagado no hacen nada.
"""

from __future__ import annotations

from typing import Any


def liberar() -> Any:
    from core.referrals.liberacion import liberar as _liberar

    return _liberar()


def regalo_referido() -> Any:
    from core.referrals.liberacion import regalo_referido as _regalo

    return _regalo()


def recalificar() -> Any:
    from core.referrals.liberacion import recalificar as _recalificar

    return _recalificar()
