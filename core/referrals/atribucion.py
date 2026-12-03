"""Atribución del código de referido (HU-REF-06, ADR-0214 §4).

Es la única puerta por la que un prospecto queda atribuido a un referidor. La llama la tool del asistente de
solvershub (`registrar_codigo_de_referido`); el cliente y la conversación salen de `ToolContext`, nunca de lo que
diga el modelo. Contrato de la respuesta: siempre uno de cinco valores neutros, que no dicen quién es el referidor ni
si el código existe más allá de «invalido».

Garantías, en el orden en que se aplican:

1. Solo en un tenant vendedor (`es_vendedor`) con el programa encendido; si no, `no_disponible`.
2. Rate limit (Redis, ventana deslizante, fail-open con warn): 5 intentos por hora por cliente (cuentan todos, también
   los inválidos, para que un sondeo se corte) y 10 atribuciones por día por código. Excedido: `limite`.
3. El código se normaliza (mayúsculas, sin espacios ni guiones). Un cliente que ya tiene un negocio (o su alta en
   curso) no se atribuye: va antes de mirar el chat para que la respuesta no confirme si el código existe.
4. La evidencia. En el chat, el código tiene que aparecer **literalmente**, como token completo, en un mensaje entrante
   de la conversación dentro de `vigencia_atribucion_dias` (invariante 7: contra alucinación e inyección). En el alta
   de la landing (`registrar_desde_alta`, HU-REF-18) la evidencia es que el correo del formulario se verificó con el
   enlace de un solo uso: la atribución queda con `origen = 'formulario'` y sin conversación.
5. `referral_resolve_code` (función definer de la 0164) lo resuelve a un referidor activo distinto del vendedor.
6. Se escribe bajo `tenant_scope(vendedor)` y un candado por (vendedor, cliente): un segundo código reemplaza al
   anterior si no fue consumido (el anterior pasa a `descartada`; la tabla no guarda el motivo, queda en `audit_log`).

Los dos caminos comparten todo lo demás (guardas, límites, resolución y reemplazo): `_decidir` recibe la evidencia.

Los logs llevan ids y el resultado, nunca el texto del código.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import or_, select, text

from core.db.models import AuditLog, ProvisioningRequest
from core.db.session import get_session
from core.observability import metricas_negocio as metricas
from core.provisioning.vendedores import es_vendedor
from core.referrals import programa
from core.security.rate_limit import Bucket, hit, record
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope

log = get_logger(__name__)

REGISTRADO: Final = "registrado"
YA_REGISTRADO: Final = "ya_registrado"
INVALIDO: Final = "invalido"
NO_DISPONIBLE: Final = "no_disponible"
LIMITE: Final = "limite"
ORIGEN_CHAT: Final = "chat"
ORIGEN_FORMULARIO: Final = "formulario"
RESULTADOS: Final = frozenset({REGISTRADO, YA_REGISTRADO, INVALIDO, NO_DISPONIBLE, LIMITE})

INTENTOS_POR_HORA: Final = 5
ATRIBUCIONES_POR_DIA_Y_CODIGO: Final = 10

# Alfabeto sin 0 O 1 I L, 8 caracteres (el mismo CHECK de la 0164).
_CODIGO = re.compile(r"[ABCDEFGHJKMNPQRSTUVWXYZ2-9]{8}")
_SEPARADORES = re.compile(r"[\s\-_.]+")
_MAX_ENTRADA = 64
ACTOR = "referidos:atribucion"  # sin prefijo `tool:`: no es un resultado de tool para el verificador


def clave_de_candado(vendedor: uuid.UUID, customer_id: uuid.UUID) -> str:
    """Clave del advisory lock por (vendedor, cliente): la toma `_guardar` al registrar o reemplazar."""
    return f"referido_atribucion:{vendedor}:{customer_id}"


def normalizar(codigo: object) -> str:
    """Mayúsculas y sin espacios, guiones, guiones bajos ni puntos. Un valor que no es texto queda vacío."""
    if not isinstance(codigo, str):
        return ""
    return _SEPARADORES.sub("", codigo[:_MAX_ENTRADA]).upper()


def codigo_con_forma(codigo: object) -> str | None:
    """El código normalizado si tiene la forma (8 caracteres del alfabeto), si no `None`. Solo mira la FORMA: no dice
    si el código existe (el formulario de la landing lo guarda así y lo resuelve al confirmar el correo)."""
    limpio = normalizar(codigo)
    return limpio if _CODIGO.fullmatch(limpio) else None


def _intentos(vendedor: uuid.UUID, customer_id: uuid.UUID) -> Bucket:
    return Bucket(key=f"rl:referido:intentos:{vendedor}:{customer_id}", limit=INTENTOS_POR_HORA, window_s=3600)


def _por_codigo(vendedor: uuid.UUID, codigo: str) -> Bucket:
    return Bucket(
        key=f"rl:referido:codigo:{vendedor}:{codigo}", limit=ATRIBUCIONES_POR_DIA_Y_CODIGO, window_s=86400
    )


def _patron_literal(codigo: str) -> str:
    """Regex de Postgres (`~*`): el código con a lo sumo un separador entre sus caracteres, como un token completo
    (sin letra ni dígito pegados antes o después: «K7M3PQ2XYZ» no contiene «K7M3PQ2X»)."""
    return "(?<![A-Za-z0-9])" + "[ \\t\\-_.]?".join(codigo) + "(?![A-Za-z0-9])"


async def _aparece_en_el_chat(
    vendedor: uuid.UUID, conversation_id: uuid.UUID, codigo: str, desde: datetime
) -> bool:
    """¿El código está en un mensaje ENTRANTE de la conversación? La comparación va en la base con un patrón que arma
    el servidor a partir del código ya validado: el modelo no aporta el texto contra el que se compara."""
    async with tenant_scope(vendedor):
        async with get_session() as session:
            fila = (
                await session.execute(
                    text(
                        "select 1 from messages "
                        "where tenant_id = :t and conversation_id = :c and direction = 'inbound' "
                        "and deleted_at is null and created_at >= :desde "
                        "and (coalesce(content, '') ~* :patron or coalesce(media_transcription, '') ~* :patron) "
                        "limit 1"
                    ),
                    {"t": vendedor, "c": conversation_id, "desde": desde, "patron": _patron_literal(codigo)},
                )
            ).first()
    return fila is not None


async def _referidor_de(codigo: str) -> uuid.UUID | None:
    async with get_session() as session:
        return (await session.execute(text("select referral_resolve_code(:c)"), {"c": codigo})).scalar_one_or_none()


def _consulta_negocio(vendedor: uuid.UUID, customer_id: uuid.UUID):  # type: ignore[no-untyped-def]
    return (
        select(ProvisioningRequest.id)
        .where(
            ProvisioningRequest.tenant_id == vendedor,
            ProvisioningRequest.customer_id == customer_id,
            or_(
                ProvisioningRequest.negocio_tenant_id.isnot(None),
                ProvisioningRequest.estado.in_(("en_curso", "revision", "completado")),
            ),
            ProvisioningRequest.deleted_at.is_(None),
        )
        .limit(1)
    )


async def _ya_tiene_negocio(vendedor: uuid.UUID, customer_id: uuid.UUID) -> bool:
    """El cliente ya tiene un negocio, o su alta está en curso: `_recompra` del alta mira los completados; acá también
    el pedido abierto, porque reemplazar la atribución mientras el nacimiento la consume lo dejaría sin referidor."""
    async with tenant_scope(vendedor):
        async with get_session() as session:
            fila = (await session.execute(_consulta_negocio(vendedor, customer_id))).first()
    return fila is not None


async def _guardar(
    vendedor: uuid.UUID,
    customer_id: uuid.UUID,
    conversation_id: uuid.UUID | None,
    origen: str,
    codigo: str,
    referidor: uuid.UUID,
    vence_en: datetime,
) -> str:
    """Escribe la atribución bajo el candado del cliente. `registrado`, `ya_registrado` o `no_disponible` (carrera)."""
    async with tenant_scope(vendedor):
        async with get_session() as session:
            await session.execute(
                text("select pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                {"k": clave_de_candado(vendedor, customer_id)},
            )
            # Otra vez, ya con el candado: el alta pudo empezar entre la primera comprobación y acá.
            if (await session.execute(_consulta_negocio(vendedor, customer_id))).first() is not None:
                return NO_DISPONIBLE
            vigente = (
                await session.execute(
                    text(
                        "select id, codigo, vence_en from referral_attributions "
                        "where tenant_id = :t and customer_id = :c and estado = 'vigente' for update"
                    ),
                    {"t": vendedor, "c": customer_id},
                )
            ).first()
            ahora = datetime.now(UTC)
            reemplazada: uuid.UUID | None = None
            if vigente is not None:
                if vigente.codigo == codigo and vigente.vence_en > ahora:
                    return YA_REGISTRADO
                reemplazada = vigente.id
                await session.execute(
                    text(
                        "update referral_attributions set estado = 'descartada', updated_at = now() "
                        "where id = :id and tenant_id = :t and estado = 'vigente'"
                    ),
                    {"id": vigente.id, "t": vendedor},
                )
            nueva = (
                await session.execute(
                    text(
                        "insert into referral_attributions "
                        "(tenant_id, customer_id, conversation_id, origen, codigo, referidor_tenant_id, estado, vence_en) "
                        "values (:t, :c, :conv, :origen, :codigo, :ref, 'vigente', :vence) "
                        "on conflict (tenant_id, customer_id) where estado = 'vigente' do nothing returning id"
                    ),
                    {
                        "t": vendedor,
                        "c": customer_id,
                        "conv": conversation_id,
                        "origen": origen,
                        "codigo": codigo,
                        "ref": referidor,
                        "vence": vence_en,
                    },
                )
            ).scalar_one_or_none()
            if nueva is None:  # carrera que el candado no debería dejar pasar: no se adivina, se pide reintentar
                log.warning("referral_atribucion_conflicto", tenant_id=str(vendedor), customer_id=str(customer_id))
                return NO_DISPONIBLE
            session.add(
                AuditLog(
                    tenant_id=vendedor,
                    conversation_id=conversation_id,
                    actor=ACTOR,
                    action="referido_atribucion_registrada",
                    input={"customer_id": str(customer_id)},
                    output={
                        "atribucion_id": str(nueva),
                        "referidor_tenant_id": str(referidor),
                        "origen": origen,
                        "reemplaza": str(reemplazada) if reemplazada else None,
                        "motivo_descarte": "reemplazada" if reemplazada else None,
                    },
                )
            )
    if reemplazada:
        log.info("referral_atribucion_reemplazada", tenant_id=str(vendedor), atribucion_id=str(nueva))
    return REGISTRADO


async def registrar_atribucion(
    *,
    vendedor: uuid.UUID,
    customer_id: uuid.UUID | None,
    conversation_id: uuid.UUID | None,
    codigo: object,
) -> str:
    """Registra (o reemplaza) la atribución vigente del cliente. Devuelve siempre un valor de `RESULTADOS`."""
    # El chat exige conversación: sin ella no hay dónde comprobar el código.
    resultado = (
        INVALIDO
        if conversation_id is None
        else await _decidir(vendedor, customer_id, codigo, _Chat(conversation_id))
    )
    metricas.referido_tool(resultado)
    log.info(
        "referral_atribucion",
        tenant_id=str(vendedor),
        customer_id=str(customer_id) if customer_id else None,
        resultado=resultado,
    )
    return resultado


@dataclass(frozen=True)
class _Chat:
    """Evidencia del asistente: el código aparece literal en un mensaje entrante de esta conversación."""

    conversation_id: uuid.UUID


@dataclass(frozen=True)
class _CorreoVerificado:
    """Evidencia del alta de la landing: el correo del formulario se confirmó con el enlace de un solo uso."""


async def registrar_desde_alta(*, vendedor: uuid.UUID, customer_id: uuid.UUID | None, codigo: object) -> str:
    """Registra la atribución de un código que llegó en el formulario de alta de la landing (HU-REF-18).

    Se llama al confirmar el correo (enlace de un solo uso), nunca al enviar el formulario, y ANTES de inscribir. No
    lanza: cualquier fallo es `no_disponible` y el alta sigue. Sin conversación: `origen = 'formulario'`.
    """
    try:
        resultado = await _decidir(vendedor, customer_id, codigo, _CorreoVerificado())
    except Exception as exc:
        # Solo el tipo: el mensaje de un error de la base puede traer los parámetros, y entre ellos el código.
        log.error(
            "referral_alta_landing_fallo",
            tenant_id=str(vendedor),
            customer_id=str(customer_id) if customer_id else None,
            error=type(exc).__name__,
        )
        return NO_DISPONIBLE
    metricas.referido_tool(resultado)
    log.info(
        "referral_atribucion_alta",
        tenant_id=str(vendedor),
        customer_id=str(customer_id) if customer_id else None,
        resultado=resultado,
    )
    return resultado


async def _decidir(
    vendedor: uuid.UUID, customer_id: uuid.UUID | None, codigo: object, evidencia: _Chat | _CorreoVerificado
) -> str:
    """La evidencia es un tipo cerrado: el chat se comprueba contra los mensajes; el correo verificado no tiene
    mensaje que comprobar. La tool solo puede construir `_Chat` (sin conversación no llega acá)."""
    if customer_id is None:
        return INVALIDO
    if not await es_vendedor(vendedor):
        return NO_DISPONIBLE
    try:
        config = await programa.leer(vendedor)
    except LookupError:
        return NO_DISPONIBLE
    if not config["activo"]:
        return NO_DISPONIBLE

    limpio = normalizar(codigo)
    forma_valida = _CODIGO.fullmatch(limpio) is not None
    # Todo intento cuenta, también el inválido: así un sondeo de códigos se corta a los cinco. El tope diario por
    # código solo aplica a un código con la forma correcta.
    if await hit(_intentos(vendedor, customer_id), name="referido_atribucion"):
        return LIMITE
    if not forma_valida:
        return INVALIDO

    # Antes de mirar el chat y de resolver el código: si no, «no_disponible» vs «invalido» confirmaría que existe.
    if await _ya_tiene_negocio(vendedor, customer_id):
        return NO_DISPONIBLE
    ahora = datetime.now(UTC)
    vigencia = timedelta(days=int(config["vigencia_atribucion_dias"]))
    if isinstance(evidencia, _Chat) and not await _aparece_en_el_chat(
        vendedor, evidencia.conversation_id, limpio, ahora - vigencia
    ):
        return INVALIDO
    referidor = await _referidor_de(limpio)
    if referidor is None or referidor == vendedor:
        return INVALIDO
    # El tope diario por código se mira recién acá: antes confirmaría que un código existe a quien no lo escribió.
    # Cupo de sondeo con límite inalcanzable: `hit` solo se usa para leer el guard.
    sonda = Bucket(key=f"rl:referido:sonda:{vendedor}:{customer_id}", limit=1_000_000, window_s=60)
    if await hit(sonda, guards=[_por_codigo(vendedor, limpio)], name="referido_atribucion_codigo"):
        return LIMITE

    conversation_id = evidencia.conversation_id if isinstance(evidencia, _Chat) else None
    origen = ORIGEN_CHAT if isinstance(evidencia, _Chat) else ORIGEN_FORMULARIO
    resultado = await _guardar(vendedor, customer_id, conversation_id, origen, limpio, referidor, ahora + vigencia)
    if resultado == REGISTRADO:
        await record(_por_codigo(vendedor, limpio), name="referido_atribucion")
    return resultado


__all__ = [
    "ATRIBUCIONES_POR_DIA_Y_CODIGO",
    "INTENTOS_POR_HORA",
    "INVALIDO",
    "LIMITE",
    "NO_DISPONIBLE",
    "REGISTRADO",
    "RESULTADOS",
    "YA_REGISTRADO",
    "clave_de_candado",
    "codigo_con_forma",
    "normalizar",
    "registrar_atribucion",
    "registrar_desde_alta",
]
