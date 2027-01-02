"""Crons del chat de ayuda (SPEC-64, HU-AYU-04, ADR-0240 §8 y §10).

- `vaciar_textos_vencidos`: a los `AYUDA_RETENCION_DIAS` vacía pregunta, respuesta y motivo. La fila queda para las
  cifras (invariante 8).
- `avisar_tope`: un correo al 80 % y otro al 100 % del tope, una vez al mes cada uno. Por correo de sistema porque el
  centro de notificaciones es por negocio.

Corren aunque la ayuda esté apagada: lo ya guardado también vence.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update

from core.ayuda.gasto import gastado_en_el_mes, marcar_avisos
from core.config import get_settings
from core.db.models import AyudaConsulta, Tenant
from core.db.session import get_session
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope

log = get_logger(__name__)

LOTE = 1000
UMBRALES = (100, 80)


async def vaciar_textos_vencidos(ahora: datetime | None = None) -> dict[str, int]:
    corte = (ahora or datetime.now(UTC)) - timedelta(days=get_settings().ayuda_retencion_dias)
    tabla = AyudaConsulta
    async with get_session() as session:
        negocios = (await session.scalars(select(Tenant.id))).all()
    vaciadas = fallos = 0
    for tenant_id in negocios:
        vencidas = (
            select(tabla.id)
            .where(
                tabla.tenant_id == tenant_id,
                tabla.created_at < corte,
                or_(tabla.pregunta.is_not(None), tabla.respuesta.is_not(None), tabla.motivo_no_util.is_not(None)),
            )
            .limit(LOTE)
        )
        try:
            async with tenant_scope(tenant_id):
                while True:
                    async with get_session() as session:
                        hechas = await session.execute(
                            update(tabla)
                            .where(tabla.tenant_id == tenant_id, tabla.id.in_(vencidas))
                            .values(pregunta=None, respuesta=None, motivo_no_util=None)
                            .returning(tabla.id)
                            .execution_options(synchronize_session=False)
                        )
                        n = len(hechas.all())
                    vaciadas += n
                    if n < LOTE:
                        break
        except Exception as exc:  # un negocio con problemas no deja a los demás sin limpiar
            fallos += 1
            log.warning("ayuda_retencion_fallo", tenant_id=str(tenant_id), error=type(exc).__name__)
    log.info("ayuda_retencion", vaciadas=vaciadas, fallos=fallos)
    return {"vaciadas": vaciadas, "fallos": fallos}


async def avisar_tope(ahora: datetime | None = None) -> str:
    """`enviado`, `sin_novedad`, `sin_destino` o `sin_smtp`. Si el correo falla, lanza y se reintenta en una hora."""
    from core.gateway.email_templates import html_generico
    from core.gateway.system_email import send_system_email

    s = get_settings()
    mes = (ahora or datetime.now(UTC)).date().replace(day=1)
    async with get_session() as session:
        gastado = await gastado_en_el_mes(session)
        porcentaje = 100.0 if s.ayuda_tope_usd_mensual <= 0 else gastado / s.ayuda_tope_usd_mensual * 100
        cruzados = [u for u in UMBRALES if gastado > 0 and porcentaje >= u]
        if not cruzados:
            return "sin_novedad"
        # La marca y el correo van juntos: si el correo falla, la transacción se deshace y no queda como avisado. Al
        # pasar de una vez al 100 % se marca también el 80 %, para mandar un solo correo.
        if cruzados[0] not in await marcar_avisos(session, mes, cruzados):
            return "sin_novedad"
        destino = s.ayuda_aviso_email.strip()
        resultado = "enviado"
        if not destino:
            resultado = "sin_destino"
        else:
            asunto = f"La ayuda de SolversHub llegó al {cruzados[0]} % de su tope del mes"
            cuerpo = (
                f"El chat de ayuda lleva {gastado:.2f} USD de {s.ayuda_tope_usd_mensual:.2f} USD este mes.\n\n"
                + (
                    "Hasta el próximo mes responderá solo con enlaces a la guía, sin IA.\n"
                    if cruzados[0] == 100
                    else "Al llegar al 100 % responderá solo con enlaces a la guía, sin IA.\n"
                )
            )
            if await send_system_email(destino, asunto, cuerpo, html_generico(asunto=asunto, cuerpo=cuerpo)) is None:
                resultado = "sin_smtp"
        if resultado != "enviado":
            await session.rollback()  # sin aviso no hay marca: se vuelve a intentar cuando se configure
    log.info("ayuda_aviso_tope", umbral=cruzados[0], resultado=resultado)
    return resultado
