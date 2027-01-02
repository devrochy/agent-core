"""Tarea Celery de envío de salida -- corre en el proceso `celery-worker`
(ya separado del API en `docker-compose.yml`), no en el proceso que
atiende webhooks/HTTP.

Idempotencia: `sender.py::send_to_conversation` inserta la fila de
`Message` con `status='queued'` y `client_message_id` ANTES de encolar --
esta tarea relee la fila por `message_id` y hace no-op si ya está en un
estado terminal (protección extra más allá del índice único parcial de
`client_message_id`, para el caso de que la MISMA tarea de Celery se
reintente y ya haya llegado a completar el envío).

Rate limiting alineado a Meta: la decisión de reintentar (y con qué delay)
vive en `decide_retry`, una función PURA separada de la mecánica de Celery
-- así se puede testear "estimated_time_to_regain_access=3 -> 180000ms"
sin simular un `self` de Celery real.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from sqlalchemy import and_, or_, select

from core.admin.envios_segmento import es_de_un_envio
from core.db.models import Conversation, Customer, Message, utcnow
from core.db.session import get_session
from core.gateway.channels.base import ErrorCategory, ProviderError
from core.gateway.channels.registry import CANALES_DE_MENSAJERIA_META, outbound_adapter_for
from core.gateway.meta_errors import REENGAGEMENT_WINDOW_CODE, GraphError
from core.gateway.sender import resolve_credentials
from core.shared.async_bridge import run_async
from core.shared.audit import record_audit
from core.shared.exceptions import ChannelError
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope
from core.tasks.celery_app import celery
from core.waweb.handoff import WaWebPolicyBlocked

log = get_logger(__name__)

MAX_ATTEMPTS = 3  # `attempts: 3` del ticket (cola de salida)
_DEFAULT_RETRY_S = 60.0

_POLICY_DEFER_PREFIX = "outbound:policy_defer:"
MAX_POLICY_DEFERRALS = 96  # ~24 h de reprogramaciones con cadencia de pausa
_POLICY_PAUSE_RETRY_S = 15 * 60
_POLICY_DEFER_TTL_S = 2 * 24 * 3600
# Meta no entrega marketing a quien dejó de recibirlo (HU-CRM-06): se registra la baja.
CODIGO_SIN_MARKETING = 131050

# Categorías que ni el tiempo ni otro intento arreglan (ADR-0186): fallan al primer intento y no
# van a la DLQ.
CATEGORIAS_SIN_REINTENTO: frozenset[ErrorCategory] = frozenset(
    {"PERMANENT", "AUTH", "CONFIG", "WINDOW", "OPT_OUT", "RECIPIENT", "CONTENT"}
)
# Cupo agotado del proveedor (63038 de Twilio): se reintenta a la hora, salvo que pida otro plazo.
_QUOTA_RETRY_S = 3600.0
# Timeout de lectura: el proveedor pudo haber enviado. Un solo reintento, para no duplicar más.
_AMBIGUOUS_MAX_RETRIES = 1


class ConexionPausadaError(GraphError):
    """La conexión de la conversación está pausada o eliminada (ADR-0122). Falla sin
    reintentos y sin escalar: la pausa es a propósito, no un error que atender."""

    def __init__(self, motivo: str) -> None:
        super().__init__(motivo, category="PERMANENT")


class PausaAutomaticaError(ConexionPausadaError):
    """El negocio o el cliente quedó en pausa con el mensaje automático ya en la cola (HU-ARCH-37, D-76).
    Como la pausa de la conexión: falla con el motivo, sin reintentos y sin escalar."""


@dataclass
class RetryDecision:
    action: Literal["retry", "fail_permanent", "defer"]
    countdown_s: float | None = None


def decide_retry(
    exc: ProviderError, attempts_made: int, max_attempts: int = MAX_ATTEMPTS
) -> RetryDecision:
    """Decide por la categoría del error, no por el código de cada proveedor (ADR-0186).

    Nunca usa el backoff genérico para un rate limit: usa el plazo que dio el
    proveedor (`estimated_time_to_regain_access` de Meta, ya convertido por
    `meta_errors._retry_after_from_usage`) tal cual. 131047 (re-engagement)
    y las categorías de `CATEGORIAS_SIN_REINTENTO` nunca reintentan: ni el
    tiempo ni los reintentos cambian el resultado."""
    if exc.category == "POLICY":
        # Rechazo anti-baneo de waweb (pausa o tope): no es un fallo de envío.
        # El mensaje sigue en cola y se reprograma (ADR-0103).
        return RetryDecision("defer")

    if exc.category in CATEGORIAS_SIN_REINTENTO or (
        exc.provider == "meta" and exc.code == REENGAGEMENT_WINDOW_CODE
    ):
        return RetryDecision("fail_permanent")

    if attempts_made >= max_attempts:
        return RetryDecision("fail_permanent")

    if exc.category == "AMBIGUOUS":
        if attempts_made >= _AMBIGUOUS_MAX_RETRIES:
            return RetryDecision("fail_permanent")
        return RetryDecision("retry", _DEFAULT_RETRY_S)

    if exc.category == "RATE_LIMIT":
        return RetryDecision("retry", exc.retry_after or _DEFAULT_RETRY_S)

    if exc.category == "QUOTA":
        return RetryDecision("retry", exc.retry_after or _QUOTA_RETRY_S)

    # TRANSIENT: backoff exponencial acotado (60s, 120s, 240s, tope 900s)
    countdown_s = min(_DEFAULT_RETRY_S * (2**attempts_made), 900.0)
    return RetryDecision("retry", countdown_s)


async def _is_earliest_queued(
    conversation_id: uuid.UUID, tenant_id: uuid.UUID, created_at, msg_id: uuid.UUID
) -> bool:
    """¿Es este mensaje el outbound 'queued' más antiguo de la conversación?

    El envío es estrictamente secuencial por conversación: un mensaje solo se
    envía cuando no hay otro outbound pendiente con (created_at, id) anterior.
    Si no es el más antiguo, la tarea sale como no-op y el predecesor lo
    encadena al terminar (orden garantizado dentro del turno y entre turnos:
    burbujas, avisos de calendario y respuestas humanas).
    """
    async with get_session() as session:
        earlier = await session.execute(
            select(Message.id)
            .where(
                Message.conversation_id == conversation_id,
                Message.tenant_id == tenant_id,
                Message.direction == "outbound",
                Message.status == "queued",
                or_(
                    Message.created_at < created_at,
                    and_(Message.created_at == created_at, Message.id < msg_id),
                ),
            )
            .limit(1)
        )
        return earlier.scalar_one_or_none() is None


async def _enqueue_next(
    conversation_id: uuid.UUID,
    tenant_id: uuid.UUID,
    after_created_at,
    after_id: uuid.UUID,
) -> None:
    """Encadena el siguiente outbound 'queued' de la conversación (por orden).

    Solo hay una tarea viva por conversación en vuelo: al terminar un mensaje
    se encola el siguiente más antiguo, así la cadena avanza en orden y nunca
    se corta (aunque una burbuja falle de forma permanente, la siguiente sale).

    Abre su propio `tenant_scope`: tras un fallo permanente se llama fuera del
    scope del envío y, con RLS forzada en `messages`, sin él la consulta no veía
    filas y la cola de la conversación quedaba cortada (incidente 2026-10-05).
    """
    async with tenant_scope(tenant_id), get_session() as session:
        nxt = await session.execute(
            select(Message.id)
            .where(
                Message.conversation_id == conversation_id,
                Message.tenant_id == tenant_id,
                Message.direction == "outbound",
                Message.status == "queued",
                or_(
                    Message.created_at > after_created_at,
                    and_(Message.created_at == after_created_at, Message.id > after_id),
                ),
            )
            .order_by(Message.created_at, Message.id)
            .limit(1)
        )
        next_id = nxt.scalar_one_or_none()
    if next_id is not None:
        outbound_send_task.delay(str(next_id), str(tenant_id))


_CLAIM_TTL_S = 300

# Marcas en Redis que el barrido de salientes atascadas (`core/tasks/outbound_sweeper.py`) lee
# para distinguir una fila `queued` huérfana de una que espera a propósito.
# - Programado: la tarea tiene un reintento o una reprogramación con plazo (`self.retry` con
#   countdown, pausa anti-baneo). El TTL cubre ese plazo más un margen.
# - Enviado sin registrar: el proveedor aceptó el mensaje pero falló el update a `sent`. Quien
#   vuelva a correr la tarea registra el envío sin volver a mandarlo.
_PROGRAMADO_PREFIX = "outbound:programado:"
_PROGRAMADO_MARGEN_S = 120
_ENVIADO_PREFIX = "outbound:enviado:"
_ENVIADO_TTL_S = 2 * 24 * 3600


class ClaimNoDisponibleError(Exception):
    """Redis no respondió al tomar el claim: no se envía (falla cerrado)."""


def claim_key(tenant_id: uuid.UUID, conversation_id: uuid.UUID, message_id: uuid.UUID) -> str:
    return f"outbound:claim:{tenant_id}:{conversation_id}:{message_id}"


def programado_key(tenant_id: uuid.UUID, message_id: uuid.UUID) -> str:
    return f"{_PROGRAMADO_PREFIX}{tenant_id}:{message_id}"


def _enviado_key(tenant_id: uuid.UUID, message_id: uuid.UUID) -> str:
    return f"{_ENVIADO_PREFIX}{tenant_id}:{message_id}"


async def _marcar_programado(tenant_id: uuid.UUID, message_id: uuid.UUID, segundos: float) -> None:
    """Deja constancia de que el mensaje tiene una ejecución futura (best-effort: sin la marca, a
    lo sumo el barrido lo reencola antes de tiempo y el claim evita el doble envío)."""
    from core.memory.working import get_redis

    try:
        await get_redis().set(
            programado_key(tenant_id, message_id), "1", ex=max(1, int(segundos)) + _PROGRAMADO_MARGEN_S
        )
    except Exception as exc:
        log.warning(
            "outbound_marca_programado_fallida",
            message_id=str(message_id),
            motivo=type(exc).__name__,
        )


async def _recordar_enviado(tenant_id: uuid.UUID, message_id: uuid.UUID, wamid: str | None) -> None:
    from core.memory.working import get_redis

    try:
        await get_redis().set(_enviado_key(tenant_id, message_id), wamid or "", ex=_ENVIADO_TTL_S)
    except Exception as exc:
        log.error(
            "outbound_enviado_sin_marca",
            message_id=str(message_id),
            motivo=type(exc).__name__,
            detalle="si se reencola, el mensaje puede salir dos veces",
        )


async def _envio_sin_registrar(tenant_id: uuid.UUID, message_id: uuid.UUID) -> str | None:
    """El wamid de un envío que salió pero no quedó en la base, o `None`. Si Redis falla devuelve
    `None`: el claim acaba de responder, así que es un fallo raro y no frena el envío."""
    from core.memory.working import get_redis

    try:
        valor = await get_redis().get(_enviado_key(tenant_id, message_id))
    except Exception:
        return None
    if valor is None:
        return None
    return valor.decode() if isinstance(valor, bytes) else str(valor)


async def _registrar_enviado(tenant_id: uuid.UUID, message_id: uuid.UUID, wamid: str | None) -> bool:
    """Pasa la fila a `sent`. Devuelve False si la base falló (el envío ya salió: se recuerda en
    Redis para que el siguiente intento no lo repita)."""
    try:
        async with tenant_scope(tenant_id), get_session() as session:
            db_message = await session.get(Message, message_id)
            if db_message is not None and db_message.tenant_id == tenant_id:
                db_message.status = "sent"
                db_message.external_message_id = wamid or None
                db_message.status_updated_at = utcnow()
    except Exception as exc:
        log.error(
            "outbound_sent_sin_registrar",
            message_id=str(message_id),
            motivo=type(exc).__name__,
        )
        await _recordar_enviado(tenant_id, message_id, wamid)
        return False
    return True


async def _claim_outbound(
    message_id: uuid.UUID, conversation_id: uuid.UUID, tenant_id: uuid.UUID
) -> bool:
    """Claim atómico (Redis SETNX) para que UNA sola tarea envíe el mensaje.

    Un mensaje puede encolarse dos veces (batch + cadena), ser redeliverado
    por Celery tras un crash o reencolarlo el barrido (H3); el claim evita el
    doble envío. Falla cerrado: si Redis falla, lanza `ClaimNoDisponibleError`
    y `_send_one` no envía (lo reintenta después). Antes se enviaba igual, y con
    el barrido eso podía duplicar el mensaje.
    """
    from core.memory.working import get_redis

    try:
        claimed = await get_redis().set(
            claim_key(tenant_id, conversation_id, message_id),
            "1",
            nx=True,
            ex=_CLAIM_TTL_S,
        )
    except Exception as exc:
        raise ClaimNoDisponibleError(type(exc).__name__) from exc
    return bool(claimed)


async def _release_claim(
    message_id: uuid.UUID, conversation_id: uuid.UUID, tenant_id: uuid.UUID
) -> None:
    from core.memory.working import get_redis

    try:
        await get_redis().delete(claim_key(tenant_id, conversation_id, message_id))
    except Exception:
        pass


async def _preparar_envio(
    message: Message, conversation: Conversation, customer: Customer, tenant_id: uuid.UUID
) -> tuple[str, dict[str, str], object] | ProviderError:
    """Pausas, credenciales y adaptador del envío. Devuelve el `ProviderError` que corta el envío
    (sin proveedor, pausado, ritmo) o `(provider, credentials, adapter)`. Corre con el claim
    tomado: quien lo llama lo libera si esto falla o lanza."""
    # Encolado antes de pausar o eliminar la conexión (ADR-0122): falla sin escalar. La
    # cuenta sale de la conexión canónica si la conversación la tiene (ADR-0115 §2).
    from core.gateway.meta_connection_state import motivo_pausa_de_conversacion

    if (motivo := await motivo_pausa_de_conversacion(conversation)) is not None:
        return ConexionPausadaError(motivo)

    # El negocio o el cliente quedó en pausa con un mensaje automático en la cola (HU-ARCH-37): lo de
    # una persona sale; lo automático (agente, avisos, segmentos) falla con el motivo.
    from core.gateway.pausa_automatica import es_envio_automatico, motivo_pausa_automatica

    if es_envio_automatico(getattr(message, "sender_type", None), getattr(message, "client_message_id", None)) and (
        motivo := await motivo_pausa_automatica(conversation, customer)
    ):
        return PausaAutomaticaError(motivo)

    provider, credentials = await resolve_credentials(
        conversation.connection_id,
        conversation.meta_connection_id,
        expected_tenant_id=tenant_id,
        # Una plantilla nunca sale por el número de la plataforma (ADR-0108).
        allow_env_fallback=not message.template_name,
    )
    # Canal `web` (HU-CHAN-02): sin proveedor externo; el adaptador solo
    # marca el mensaje como enviado y el widget lo lee por polling.
    if conversation.channel == "web":
        provider, credentials = "web", {}
    elif provider == "meta" and not credentials.get("access_token"):
        # Sin credenciales (la conexión viva no tiene número o token, ADR-0122): ni el
        # tiempo ni los reintentos lo arreglan. Falla ya y se escala.
        return GraphError(
            "La conexión de WhatsApp no tiene credenciales para enviar", category="PERMANENT"
        )
    elif provider == "twilio" and not (
        credentials.get("account_sid")
        and credentials.get("auth_token")
        and credentials.get("from")
    ):
        # Igual que Meta: una conexión de Twilio sin credenciales completas no se arregla reintentando.
        return ProviderError(
            "La conexión de Twilio no tiene credenciales para enviar",
            provider="twilio",
            category="CONFIG",
        )
    elif (provider == "telegram" or conversation.channel == "telegram") and not (
        provider == "telegram" and credentials.get("bot_token") and credentials.get("bot_id")
    ):
        # Telegram (ADR-0199): conexión borrada, pausada, sin token o con el kill-switch apagado, o una conversación de
        # Telegram que no resolvió a su bot (nunca sale por otro proveedor). No se arregla reintentando.
        return ProviderError(
            "La conexión de Telegram no puede enviar", provider="telegram", category="CONFIG"
        )
    if provider == "telegram":
        # Ritmo por bot y por chat (y la pausa tras un 429): se reprograma con `retry_after`, sin gastar el envío.
        from core.gateway.telegram import ritmo

        espera = await ritmo.esperar(tenant_id, credentials["bot_id"], customer.external_id)
        if espera > 0:
                return ProviderError(
                "Ritmo de Telegram: el envío espera", provider="telegram", category="RATE_LIMIT",
                retry_after=espera,
            )
    if conversation.channel in CANALES_DE_MENSAJERIA_META:
        # Ventana y autoría para decidir `RESPONSE` o `HUMAN_AGENT` (ADR-0152): los datos del
        # mensaje que el adaptador no ve.
        credentials = {
            **credentials,
            "service_window_expires_at": (
                conversation.service_window_expires_at.isoformat()
                if conversation.service_window_expires_at
                else ""
            ),
            "human": "true" if message.sender_type == "human" else "false",
        }
    try:
        adapter = outbound_adapter_for(provider, conversation.channel)
    except KeyError as exc:
        # Canal sin adaptador de salida: ni el tiempo ni los reintentos lo arreglan.
        return GraphError(str(exc), category="PERMANENT")
    return provider, credentials, adapter


# La URL firmada de la nota dura `URL_TTL_CANAL` (1 h) desde la síntesis, que es posterior a la fila: contar desde
# `created_at` con margen nunca reusa una vencida (p. ej. tras una pausa anti-baneo larga).
_NOTA_REUSABLE_S = 45 * 60


def _nota_ya_sintetizada(message: Message) -> str | None:
    creado = getattr(message, "created_at", None)
    if not message.media_url or creado is None:
        return None
    return message.media_url if (utcnow() - creado).total_seconds() < _NOTA_REUSABLE_S else None


async def _send_one(message_id: uuid.UUID, tenant_id: uuid.UUID) -> ProviderError | None:
    """Devuelve el `ProviderError` si falló (para que el caller decida retry/DLQ),
    `None` si se envió bien o si no había nada que hacer (idempotencia)."""
    async with tenant_scope(tenant_id):
        async with get_session() as session:
            message = await session.get(Message, message_id)
            if message is None or message.status != "queued":
                return None  # ya terminal (sent/delivered/read/failed) -- no-op
            # `tenant_id` llega como string plano en los args de la tarea
            # Celery, sin ligadura criptográfica al `message_id` -- defensa
            # en profundidad además de RLS (hallazgo auditor-multitenant
            # 2026-09-20): si por bug/race el tenant pasado no es el dueño
            # real de la fila, se loguea fuerte en vez de un no-op
            # silencioso de RLS.
            if message.tenant_id != tenant_id:
                log.error(
                    "outbound_send_tenant_mismatch",
                    message_id=str(message_id),
                    task_tenant_id=str(tenant_id),
                    message_tenant_id=str(message.tenant_id),
                )
                return None

            conversation = await session.get(Conversation, message.conversation_id)
            customer = (
                await session.get(Customer, conversation.customer_id) if conversation else None
            )
        if conversation is None or customer is None:
            return None

        # ORDEN: solo se envía si es el outbound 'queued' más antiguo de la
        # conversación. Si no, esta tarea es un no-op y el predecesor encadena
        # este mensaje cuando termine (envío secuencial por conversación).
        if not await _is_earliest_queued(
            message.conversation_id, tenant_id, message.created_at, message.id
        ):
            return None

        # CLAIM (Redis): evita doble envío si el mismo mensaje se encoló dos
        # veces (batch + cadena), Celery lo redeliveró tras un crash o lo
        # reencoló el barrido. Sin Redis no se envía: se reintenta después.
        try:
            if not await _claim_outbound(message.id, message.conversation_id, tenant_id):
                return None
        except ClaimNoDisponibleError as exc:
            log.warning(
                "outbound_claim_redis_caido",
                message_id=str(message.id),
                tenant_id=str(tenant_id),
                motivo=str(exc),
            )
            return GraphError(
                "Redis no disponible para el claim del envío", category="TRANSIENT", is_transient=True
            )

        # Salió por el proveedor en un intento anterior pero falló el update a `sent`: se registra
        # sin volver a mandarlo.
        if (wamid_previo := await _envio_sin_registrar(tenant_id, message.id)) is not None:
            log.warning(
                "outbound_sent_registrado_tarde", message_id=str(message.id), tenant_id=str(tenant_id)
            )
            await _release_claim(message.id, message.conversation_id, tenant_id)
            if await _registrar_enviado(tenant_id, message_id, wamid_previo):
                await _enqueue_next(message.conversation_id, tenant_id, message.created_at, message.id)
            return None

        # Lo que falle entre el claim y el envío (credenciales, base, Redis del ritmo) libera el
        # claim y se reintenta: antes la excepción dejaba la fila `queued` sin tarea y la
        # conversación bloqueada para siempre (H3).
        try:
            preparado = await _preparar_envio(message, conversation, customer, tenant_id)
        except Exception as exc:
            await _release_claim(message.id, message.conversation_id, tenant_id)
            log.warning(
                "outbound_preparacion_fallida",
                message_id=str(message.id),
                tenant_id=str(tenant_id),
                motivo=type(exc).__name__,
            )
            return GraphError(
                f"Error preparando el envío: {type(exc).__name__}", category="TRANSIENT", is_transient=True
            )
        if isinstance(preparado, ProviderError):
            await _release_claim(message.id, message.conversation_id, tenant_id)
            return preparado
        provider, credentials, adapter = preparado
        if provider == "waweb":
            # El reintento de esta misma fila reconoce el envío anterior si la confirmación llegó tarde.
            from core.waweb.handoff import clave_de_envio

            clave_de_envio.set(str(message.id))

        # Presentación del correo (ADR-0204); `getattr` tolera filas/objetos viejos sin la columna.
        html_correo = getattr(message, "html", None)
        try:
            if message.template_name:
                # Una plantilla que el canal no sabe enviar (`ChannelError`) es permanente: reintentarla como error
                # de red no la arregla. La de Twilio (ADR-0186) va por su `ContentSid`.
                try:
                    if provider == "twilio":
                        from core.gateway.twilio.plantillas_en_uso import contenido_de, enviable

                        contenido = contenido_de(message.template_components)
                        if contenido is None:
                            raise ChannelError("La plantilla de Twilio no trae su ContentSid")
                        if not await enviable(tenant_id, conversation.connection_id, contenido[0]):
                            raise ChannelError(
                                "La plantilla ya no está aprobada en la conexión actual de la conversación"
                            )
                        wamid = await adapter.send_content_template(
                            credentials, customer.external_id, contenido[0], contenido[1]
                        )
                    else:
                        wamid = await adapter.send_template(
                            credentials,
                            customer.external_id,
                            message.template_name,
                            message.template_language or "es",
                            list(message.template_components or []),
                        )
                except ProviderError:
                    raise
                except ChannelError as exc:
                    await _release_claim(message.id, message.conversation_id, tenant_id)
                    if provider == "twilio":
                        return ProviderError(
                            f"Plantilla no enviable: {exc}", provider="twilio", category="PERMANENT"
                        )
                    return GraphError(f"Plantilla no enviable: {exc}", category="PERMANENT")
            elif message.interactive:
                # Botones de respuesta (HU-AOS-09): el sender ya validó canal, ventana y topes. Si
                # la conexión dejó de ser de Meta o el payload no sirve, el `ChannelError` es
                # permanente: reintentarlo como error de red no lo arregla.
                # En Twilio (ADR-0186 §9) sale como un Content de su forma, con el cuerpo, los títulos y los ids en
                # variables. Sin texto de respaldo aquí, igual que en Meta: quien no acepta degradar (opciones
                # directas, confirmaciones) ya decidió antes de encolar.
                try:
                    if provider == "twilio":
                        from core.gateway.twilio import interactivos

                        wamid = await interactivos.enviar(
                            tenant_id,
                            conversation.connection_id,
                            credentials,
                            customer.external_id,
                            dict(message.interactive),
                            outbound=adapter,
                        )
                    elif provider == "telegram":
                        # Los ids que no caben en `callback_data` (64 bytes) van como token; el webhook los resuelve.
                        from core.gateway.telegram import interactivos as tg_interactivos

                        preparado = await tg_interactivos.preparar(
                            tenant_id, credentials["bot_id"], dict(message.interactive)
                        )
                        wamid = await adapter.send_interactive(credentials, customer.external_id, preparado)
                    else:
                        wamid = await adapter.send_interactive(
                            credentials, customer.external_id, dict(message.interactive)
                        )
                except ProviderError:
                    raise  # el error ya clasificado del proveedor decide su reintento
                except ChannelError as exc:
                    await _release_claim(message.id, message.conversation_id, tenant_id)
                    if provider == "twilio":
                        return ProviderError(
                            f"Mensaje interactivo no enviable: {exc}",
                            provider="twilio",
                            category="PERMANENT",
                        )
                    return GraphError(
                        f"Mensaje interactivo no enviable: {exc}", category="PERMANENT"
                    )
            elif message.media_type == "audio/tts":
                # Respuesta por voz (ADR-0197): se sintetiza en el worker, no en el turno. Si el
                # pack no puede (sin llave, proveedor caído), se degrada al texto ya escrito.
                from core.mcp.host import mcp_host

                texto = message.media_transcription or message.content
                # Un reintento reusa la nota ya sintetizada (y ya cobrada) mientras su URL firmada siga viva.
                audio_url = _nota_ya_sintetizada(message)
                sintesis = (
                    None if audio_url else await mcp_host.synthesize_voice(message.conversation_id, texto)
                )
                if sintesis is not None:
                    audio_url = sintesis.audio_url
                    async with get_session() as session:
                        db_message = await session.get(Message, message_id)
                        if db_message is not None:
                            db_message.media_url = audio_url
                if audio_url is None:
                    async with get_session() as session:
                        db_message = await session.get(Message, message_id)
                        if db_message is not None:
                            db_message.content = texto
                            db_message.media_type = None
                            db_message.media_url = None
                    wamid = await adapter.send_text(credentials, customer.external_id, texto)
                else:
                    # El tipo pasa a audio solo si salió: un reintento (red, ritmo) vuelve por esta rama `audio/tts` y no
                    # por el texto, que en la fila de la nota está vacío.
                    try:
                        wamid = await adapter.send_audio(
                            credentials, customer.external_id, audio_url
                        )
                        async with get_session() as session:
                            db_message = await session.get(Message, message_id)
                            if db_message is not None:
                                db_message.media_type = sintesis.mimetype if sintesis else "audio/ogg"
                                db_message.media_url = audio_url
                    except (ProviderError, ChannelError) as exc:
                        # El canal no sabe mandar voz (`ChannelError`) o rechazó el audio (`CONTENT`): sale el texto ya
                        # escrito, como cuando el TTS no puede. Otro error del proveedor sigue su camino de reintento.
                        if isinstance(exc, ProviderError) and exc.category != "CONTENT":
                            raise
                        log.info(
                            "voz_degradada_a_texto",
                            provider=provider,
                            motivo=type(exc).__name__,
                            tenant_id=str(tenant_id),
                        )
                        async with get_session() as session:
                            db_message = await session.get(Message, message_id)
                            if db_message is not None:
                                db_message.content = texto
                                db_message.media_type = None
                                db_message.media_url = None
                        wamid = await adapter.send_text(credentials, customer.external_id, texto)
            elif message.media_type == "image" and message.media_url:
                wamid = await adapter.send_image(
                    credentials, customer.external_id, message.media_url, message.content
                )
            elif html_correo:
                # El correo trae su diseño en la fila (ADR-0204): no se rearma en el canal.
                wamid = await adapter.send_text_with_html(
                    credentials, customer.external_id, message.content, html_correo
                )
            else:
                wamid = await adapter.send_text(credentials, customer.external_id, message.content)
        except ProviderError as exc:
            await _release_claim(message.id, message.conversation_id, tenant_id)
            if provider == "twilio":
                _medir_sandbox(exc, credentials, tenant_id)
            if provider == "telegram":
                await _tras_error_de_telegram(exc, credentials, tenant_id, conversation.connection_id)
            return exc
        except WaWebPolicyBlocked as exc:
            await _release_claim(message.id, message.conversation_id, tenant_id)
            return GraphError(str(exc), category="POLICY", is_transient=True)
        except Exception as exc:  # transporte no clasificado (ej. httpx.ConnectError sin envolver)
            await _release_claim(message.id, message.conversation_id, tenant_id)
            return GraphError(
                f"Error de red enviando mensaje: {exc}", category="TRANSIENT", is_transient=True
            )

        registrado = await _registrar_enviado(tenant_id, message_id, wamid)
        await _release_claim(message.id, message.conversation_id, tenant_id)
        if not registrado:
            # La fila sigue `queued`: el barrido la reencola y el siguiente intento solo la registra.
            return None
        # Encadena el siguiente pendiente de la conversación (la cola avanza
        # en orden incluso si este mensaje fue un "batch" inicial).
        await _enqueue_next(message.conversation_id, tenant_id, message.created_at, message.id)
        return None


async def _mark_failed(
    message_id: uuid.UUID,
    tenant_id: uuid.UUID,
    exc: ProviderError,
    *,
    dlq: bool,
    escalar: bool = True,
) -> tuple[uuid.UUID, object, uuid.UUID] | None:
    async with tenant_scope(tenant_id):
        async with get_session() as session:
            db_message = await session.get(Message, message_id)
            if db_message is None:
                return None
            if db_message.tenant_id != tenant_id:
                log.error(
                    "outbound_mark_failed_tenant_mismatch",
                    message_id=str(message_id),
                    task_tenant_id=str(tenant_id),
                    message_tenant_id=str(db_message.tenant_id),
                )
                return None
            db_message.status = "failed"
            # Subcódigo y fbtrace_id solo existen en los errores de Meta.
            error_subcode = getattr(exc, "error_subcode", None)
            fbtrace_id = getattr(exc, "fbtrace_id", None)
            db_message.error_code = exc.code
            db_message.error_subcode = error_subcode
            db_message.error_fbtrace_id = fbtrace_id
            db_message.error_reason = exc.message
            db_message.status_updated_at = utcnow()
            conversation_id = db_message.conversation_id
            de_un_envio = es_de_un_envio(db_message.client_message_id)
            created_at = db_message.created_at
            failed_id = db_message.id

        if dlq:
            log.error(
                "outbound_dlq",
                message_id=str(message_id),
                tenant_id=str(tenant_id),
                error_code=exc.code,
                error_subcode=error_subcode,
                fbtrace_id=fbtrace_id,
            )

        if de_un_envio:
            # HU-CRM-06 (ADR-0150): una promoción que no llega no escala la conversación ni pausa
            # al agente. Si el cliente dejó de recibir marketing (131050 de Meta, OPT_OUT de Twilio), queda la baja.
            escalar = False
            if exc.provider == "meta" and exc.code == CODIGO_SIN_MARKETING:
                await _baja_por_proveedor(conversation_id, tenant_id, exc.message, "meta_131050")
            elif exc.provider == "twilio" and exc.category == "OPT_OUT":
                await _baja_por_proveedor(conversation_id, tenant_id, exc.message, "twilio_21610")

        if escalar:
            from core.orchestrator.escalation import escalate

            await escalate(conversation_id, reason="send_failed", summary=exc.message[:500])

    return conversation_id, created_at, failed_id


async def _tras_error_de_telegram(
    exc: ProviderError, credentials: dict[str, str], tenant_id: uuid.UUID, connection_id: uuid.UUID | None
) -> None:
    """Un 429 pausa el bot `retry_after` segundos; un 401 o un 409 cambian el estado de la conexión (ADR-0199 §6).
    Un 403 (bloqueado) es `RECIPIENT`: falla este envío y NO da de baja al cliente."""
    from core.gateway.telegram import operacion, ritmo

    if exc.category == "RATE_LIMIT" and exc.retry_after:
        await ritmo.pausar(credentials.get("bot_id", ""), exc.retry_after)
    log.info(
        "telegram.envio.fallo" if exc.category != "AMBIGUOUS" else "telegram.envio.ambiguo",
        tenant_id=str(tenant_id),
        connection_id=str(connection_id) if connection_id else None,
        bot_id=credentials.get("bot_id"),
        category=exc.category,
        status=exc.http_status,
    )
    await operacion.marcar_por_envio(tenant_id, connection_id, exc)


def _medir_sandbox(exc: ProviderError, credentials: dict[str, str], tenant_id: uuid.UUID) -> None:
    """Sandbox de Twilio (HU-CONN-20): cuenta los 63015 (destinatario sin unir) y los reintentos por ritmo (un mensaje
    cada 3 s). Si se pierden mensajes de un turno, una HU posterior agrega un limitador por conexión."""
    try:
        from core.gateway.twilio import sandbox

        if not sandbox.es_from_del_sandbox(credentials):
            return
        if exc.code == sandbox.CODIGO_NO_UNIDO:
            log.info("twilio_sandbox_no_unido", tenant_id=str(tenant_id), via="envio")
            sandbox.contar("no_unido")
        elif exc.category == "RATE_LIMIT":
            log.info("twilio_sandbox_reintento_ritmo", tenant_id=str(tenant_id), code=exc.code)
            sandbox.contar("reintento_ritmo")
    except Exception as fallo:  # medir nunca cambia el error que ya se clasificó
        log.warning("metrica_fallo", error_type=type(fallo).__name__)


async def _baja_por_proveedor(
    conversation_id: uuid.UUID, tenant_id: uuid.UUID, detalle: str, origen: str
) -> None:
    from core.admin.envios_segmento import estados_de_consentimiento, registrar_consentimiento

    async with get_session() as session:
        customer_id = (
            await session.execute(
                select(Conversation.customer_id).where(
                    Conversation.id == conversation_id, Conversation.tenant_id == tenant_id
                )
            )
        ).scalar_one_or_none()
        if (
            customer_id is not None
            and (await estados_de_consentimiento(session, tenant_id, [customer_id])).get(
                customer_id
            )
            == "revocado"
        ):
            return  # ya estaba de baja: un error repetido no agrega filas
    if customer_id is not None:
        await registrar_consentimiento(
            tenant_id, customer_id, estado="revocado", origen=origen, evidencia=detalle[:500]
        )


async def _bump_policy_deferrals(message_id: uuid.UUID) -> int:
    """Cuenta las reprogramaciones del mensaje (tope de 24 h para no reeditarse sin fin)."""
    from core.memory.working import get_redis

    try:
        key = f"{_POLICY_DEFER_PREFIX}{message_id}"
        r = get_redis()
        total = int(await r.incr(key))
        if total == 1:
            await r.expire(key, _POLICY_DEFER_TTL_S)
        return total
    except Exception:
        return 1


async def _policy_eta(tenant_id: uuid.UUID):
    """Momento en que se volverá a intentar el envío bloqueado por política:
    justo después del reinicio del tope diario (00:00 UTC), o en 15 minutos
    si el canal está pausado a mano."""
    from core.waweb.limits import is_paused

    try:
        if await is_paused(tenant_id):
            return utcnow() + timedelta(seconds=_POLICY_PAUSE_RETRY_S)
    except Exception:
        pass
    manana = utcnow() + timedelta(days=1)
    return manana.replace(hour=0, minute=2, second=0, microsecond=0)


async def _handle_policy_defer(
    message_id: uuid.UUID, tenant_id: uuid.UUID, error: ProviderError
) -> None:
    """Reprograma un mensaje bloqueado por política anti-baneo.

    El mensaje se queda en `queued` (no se marca `failed` ni se escala la
    conversación): al reiniciarse el tope, la conversación sigue atendida por
    el bot. Tras 24 h de bloqueo se deja constancia en auditoría del negocio.
    """
    deferrals = await _bump_policy_deferrals(message_id)
    if deferrals > MAX_POLICY_DEFERRALS:
        log.error(
            "outbound_policy_defer_exhausted",
            message_id=str(message_id),
            tenant_id=str(tenant_id),
        )
        async with tenant_scope(tenant_id):
            await record_audit(
                actor="core:outbound",
                action="outbound_bloqueado_por_politica",
                input_data={"message_id": str(message_id), "motivo": error.message[:200]},
            )
        return
    eta = await _policy_eta(tenant_id)
    await _marcar_programado(tenant_id, message_id, (eta - utcnow()).total_seconds())
    outbound_send_task.apply_async(args=[str(message_id), str(tenant_id)], eta=eta)
    log.warning(
        "outbound_deferred_policy",
        message_id=str(message_id),
        tenant_id=str(tenant_id),
        eta=eta.isoformat(),
        deferral=deferrals,
    )


@celery.task(bind=True, max_retries=MAX_ATTEMPTS, name="core.outbound_send")
def outbound_send_task(self, message_id: str, tenant_id: str) -> None:
    error = run_async(_send_one(uuid.UUID(message_id), uuid.UUID(tenant_id)))
    if error is None:
        return

    decision = decide_retry(error, attempts_made=self.request.retries)
    if decision.action == "retry":
        # El barrido no reencola un mensaje que espera su reintento (hasta 1 h con QUOTA).
        run_async(_marcar_programado(uuid.UUID(tenant_id), uuid.UUID(message_id), decision.countdown_s or _DEFAULT_RETRY_S))
        raise self.retry(exc=error, countdown=decision.countdown_s)
    if decision.action == "defer":
        run_async(_handle_policy_defer(uuid.UUID(message_id), uuid.UUID(tenant_id), error))
        return

    dlq = self.request.retries >= MAX_ATTEMPTS and error.category not in (
        *CATEGORIAS_SIN_REINTENTO,
        "AMBIGUOUS",  # pudo haber salido: queda `failed`, no se reencola desde la DLQ
    )
    info = run_async(
        _mark_failed(
            uuid.UUID(message_id),
            uuid.UUID(tenant_id),
            error,
            dlq=dlq,
            escalar=not isinstance(error, ConexionPausadaError),
        )
    )
    # La cadena no se corta: aunque esta burbuja falló para siempre, el
    # siguiente mensaje pendiente de la conversación sigue en orden.
    if info is not None:
        conversation_id, created_at, failed_id = info
        run_async(_enqueue_next(conversation_id, uuid.UUID(tenant_id), created_at, failed_id))
