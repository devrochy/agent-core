"""Crons del pack inmobiliario (HU-INMO-13, design.md «Crons»).

- `recalcular_cercanias`: nocturno (02:30 hora de Colombia). Inmuebles publicados con ubicación nueva o cambiada.
- `expirar_geocache`: diario (03:30 hora de Colombia). Anula las coordenadas vencidas según la licencia del proveedor.
- `importar_zonas`: diario (04:00 hora de Colombia). Solo atiende negocios sin zonas de OpenStreetMap recientes (90 días).
- `refrescar_pois`: diario (03:00 hora de Colombia) pero solo atiende las ciudades vencidas (más de 30 días): así es
  «mensual por ciudad» sin depender de una fecha fija y cabe en el límite de tiempo de Celery (retoma al día siguiente).
  Baja OpenStreetMap una vez por ciudad y escribe por negocio.

- `cerrar_contratos_vencidos`: diario (05:30 hora de Colombia). Pasa a `terminado` los contratos cuyo fin ya pasó y cuya suscripción terminó.
- `procesar_ajustes_canon`: diario (09:00 hora de Colombia: el aviso al arrendatario sale en horario hábil). Propone, notifica y aplica el incremento anual del canon (HU-INMO-24).

- `seguimiento_post_visita`: cada 30 min. Manda la encuesta a las visitas realizadas hace `horas_encuesta_post_visita` o más (HU-INMO-21).

- `alertas_coincidencias`: cada hora (minuto 20). Cruza los perfiles con alertas con lo publicado desde su última revisión (HU-INMO-22).
- `reenganche_leads`: diario (10:00 hora de Colombia). Reengancha las oportunidades sin actividad en `dias_reenganche` días (HU-INMO-22).
- `avisos_baja_precio`: cada hora (minuto 50). Avisa a quienes mostraron interés en un inmueble cuyo precio bajó (HU-INMO-39).
  Los tres solo emiten dentro del horario legal de contacto de la zona del negocio; fuera de él no hacen nada y retoman en la siguiente corrida.

Cada uno recorre los negocios activos y un negocio que falla no corta a los demás (ver `cercanias.py`).
"""

from __future__ import annotations

from core.shared.logger import get_logger
from core.tasks.decorators import register_cron
from pack_inmobiliario import (
    ajustes,
    alertas,
    cercanias,
    contratos,
    precio,
    seguimiento,
    ubicacion,
    zonas,
)

PACK_ID = "pack_inmobiliario"
log = get_logger(__name__)


@register_cron(PACK_ID, "30 7 * * *")
async def recalcular_cercanias() -> None:
    inmuebles = await cercanias.recalcular_todos()
    if inmuebles:
        log.info("inmobiliario_recalcular_cercanias_completado", inmuebles=inmuebles)


@register_cron(PACK_ID, "0 8 * * *")
async def refrescar_pois() -> None:
    puntos = await cercanias.refrescar_todos()
    if puntos:
        log.info("inmobiliario_refrescar_pois_completado", puntos=puntos)


@register_cron(PACK_ID, "30 8 * * *")
async def expirar_geocache() -> None:
    anuladas = await ubicacion.expirar_geocache_todos()
    if anuladas:
        log.info("inmobiliario_expirar_geocache_completado", anuladas=anuladas)


@register_cron(PACK_ID, "0 9 * * *")
async def importar_zonas() -> None:
    escritas = await zonas.importar_zonas_todos()
    if escritas:
        log.info("inmobiliario_importar_zonas_completado", zonas=escritas)


@register_cron(PACK_ID, "30 10 * * *")
async def cerrar_contratos_vencidos() -> None:
    cerrados = await contratos.cerrar_vencidos_todos()
    if cerrados:
        log.info("inmobiliario_cerrar_contratos_completado", contratos=cerrados)


@register_cron(PACK_ID, "0 14 * * *")
async def procesar_ajustes_canon() -> None:
    resumen = await ajustes.procesar_todos()
    if resumen.propuestos or resumen.notificados or resumen.aplicados:
        log.info(
            "inmobiliario_ajustes_canon_completado",
            propuestos=resumen.propuestos,
            aprobados=resumen.aprobados,
            notificados=resumen.notificados,
            aplicados=resumen.aplicados,
        )


@register_cron(PACK_ID, "*/30 * * * *")
async def seguimiento_post_visita() -> None:
    enviadas = await seguimiento.enviar_encuestas_todos()
    if enviadas:
        log.info("inmobiliario_seguimiento_post_visita_completado", encuestas=enviadas)


@register_cron(PACK_ID, "20 * * * *")
async def alertas_coincidencias() -> None:
    emitidas = await alertas.enviar_alertas_todos()
    if emitidas:
        log.info("inmobiliario_alertas_coincidencias_completado", alertas=emitidas)


@register_cron(PACK_ID, "0 15 * * *")
async def reenganche_leads() -> None:
    enviados = await alertas.reenganchar_todos()
    if enviados:
        log.info("inmobiliario_reenganche_leads_completado", reenganches=enviados)


@register_cron(PACK_ID, "50 * * * *")
async def avisos_baja_precio() -> None:
    avisos = await precio.avisar_todos()
    if avisos:
        log.info("inmobiliario_avisos_baja_precio_completado", avisos=avisos)
