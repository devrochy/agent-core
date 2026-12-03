"""Estados de la factura y la tabla de transiciones (ADR-0221 §12, HU-FAC-03).

Una sola fuente: el servicio solo cambia de estado con un `UPDATE … WHERE status = <desde>` y antes comprueba aquí que
la transición exista. Cualquier otra se rechaza. `emitida` es terminal en F1 (las notas crédito son F3).
"""

from __future__ import annotations

ESPERANDO_DATOS = "esperando_datos"
PENDIENTE_APROBACION = "pendiente_aprobacion"
EMITIENDO = "emitiendo"
EMITIDA = "emitida"
RECHAZADA = "rechazada"
DESCARTADA = "descartada"
REQUIERE_REVISION = "requiere_revision"

ESTADOS = (ESPERANDO_DATOS, PENDIENTE_APROBACION, EMITIENDO, EMITIDA, RECHAZADA, DESCARTADA, REQUIERE_REVISION)
TERMINALES = frozenset({EMITIDA, DESCARTADA})

# Motivos de `requiere_revision` y la marca de `esperando_datos` (columna `pending_reason`).
MONTO_NO_CUADRA = "monto_no_cuadra"
SNAPSHOT_DESCONOCIDO = "snapshot_desconocido"
REINTENTOS_AGOTADOS = "reintentos_agotados"
SIN_CONSULTA_POR_LLAVE = "sin_consulta_por_llave"
DATOS_VENCIDOS = "datos_vencidos"

# Sin salida salvo descartar: el dato del pedido está mal y no hay a quién reintentar.
MOTIVOS_SOLO_DESCARTAR = frozenset({MONTO_NO_CUADRA, SNAPSHOT_DESCONOCIDO})
# Se pueden reintentar, pero descartarlas exige una consulta registrada: el proveedor pudo haber emitido.
MOTIVOS_CON_CONSULTA = frozenset({REINTENTOS_AGOTADOS, SIN_CONSULTA_POR_LLAVE})
# Resultados de la consulta que permiten descartar.
CONSULTA_NO_ENCONTRADA = "no_encontrada"
CONSULTA_ENCONTRADA = "encontrada"

TRANSICIONES: frozenset[tuple[str, str]] = frozenset(
    {
        (ESPERANDO_DATOS, PENDIENTE_APROBACION),
        (ESPERANDO_DATOS, EMITIENDO),
        (ESPERANDO_DATOS, DESCARTADA),
        (PENDIENTE_APROBACION, EMITIENDO),
        (PENDIENTE_APROBACION, DESCARTADA),
        (REQUIERE_REVISION, DESCARTADA),
        (REQUIERE_REVISION, EMITIENDO),
        (EMITIENDO, EMITIDA),
        (EMITIENDO, RECHAZADA),
        (EMITIENDO, REQUIERE_REVISION),
        (RECHAZADA, EMITIENDO),
        (RECHAZADA, DESCARTADA),
    }
)


def puede_pasar(desde: str, hacia: str, *, pending_reason: str | None = None, consulta_resultado: str | None = None) -> bool:
    """¿Existe la transición `desde → hacia` para una factura con este motivo y esta consulta registrada?"""
    if (desde, hacia) not in TRANSICIONES:
        return False
    if desde == REQUIERE_REVISION:
        if pending_reason in MOTIVOS_SOLO_DESCARTAR:
            return hacia == DESCARTADA  # nunca se reintenta ni se aprueba
        if hacia == DESCARTADA and pending_reason in MOTIVOS_CON_CONSULTA:
            return consulta_resultado == CONSULTA_NO_ENCONTRADA
        if hacia == EMITIENDO:
            return pending_reason in MOTIVOS_CON_CONSULTA
    return True
