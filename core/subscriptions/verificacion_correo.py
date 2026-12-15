"""Verificación del correo por código en el chat de un negocio vendedor (ADR-0219).

Antes de inscribir por chat, el cliente prueba que controla el correo: recibe un código de 6 dígitos y lo escribe en la
conversación. El estado vive solo en Redis (sin tablas) y todas las claves llevan el `tenant_id` (invariante 1):

- código pendiente, por (negocio, cliente): hash del código, correo exacto e intentos. Un `hincrby` + `hgetall` en una
  transacción cuenta el intento y lee código y correo juntos, así un `enviar` simultáneo a otro correo no puede hacer que
  el código de uno verifique el otro;
- marcador de verificado, por (negocio, cliente, correo exacto): no se consume al leerlo;
- cupos: el del cliente cuenta cada intento; el del correo (normalizado, sin `+etiqueta` ni puntos de Gmail) y el diario
  del vendedor son `guards` de solo lectura que se registran **solo cuando el correo sale**, para que nadie pueda
  bloquear el correo de un tercero con peticiones que no envían nada. Ver ADR-0219 §5.

Falla cerrado: sin Redis, sin SMTP de sistema o con el envío fallido no queda nada pendiente y el resultado es
`verificacion_no_disponible`. `limite_alcanzado` es el mismo código para el cupo por correo, el del cliente, el diario y el cerrojo, pero no es un
oráculo perfecto: quien tiene el cupo del vendedor libre y recibe `limite_alcanzado` con un correo ajeno deduce que ese
correo recibió 3 códigos en 24 h. Es un residuo aceptado (ADR-0219).
"""

from __future__ import annotations

import hmac
import re
import secrets
import uuid
from dataclasses import dataclass, field
from typing import Any

from redis.exceptions import RedisError

from core.config import get_settings
from core.gateway.email_templates import html_generico
from core.gateway.system_email import send_system_email
from core.memory.working import get_redis
from core.security import rate_limit
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id

log = get_logger(__name__)

# Resultados de la tool (códigos de estado; la guía al modelo vive en el procedimiento y el playbook).
CODIGO_ENVIADO = "codigo_enviado"
VERIFICADO = "verificado"
CODIGO_INCORRECTO = "codigo_incorrecto"
CODIGO_VENCIDO = "codigo_vencido"
DEMASIADOS_INTENTOS = "demasiados_intentos"
LIMITE_ALCANZADO = "limite_alcanzado"
ESPERA_EN_CURSO = "espera_en_curso"
NO_DISPONIBLE = "verificacion_no_disponible"
CORREO_INVALIDO = "correo_invalido"
NO_APLICA = "no_aplica"

_ASUNTO = "Tu código de verificación de SolversHub"
_DIA_S = 24 * 3600
_CERROJO_S = 45  # más que el timeout del SMTP de sistema (30 s)
_HORA_S = 3600


@dataclass(frozen=True)
class Resultado:
    estado: str
    correo: str | None = field(
        default=None, repr=False
    )  # dato personal: que un log del objeto no lo muestre

    def como_dict(self) -> dict[str, Any]:
        # `correo_verificado` llena el dato homónimo del procedimiento (`setBy: action:sub_verificar_correo`); solo se
        # manda en positivo, para que un intento fallido no pise un dato ya fijado.
        if self.estado == VERIFICADO:
            return {"status": self.estado, "correo_verificado": True}
        return {"status": self.estado}


class VerificacionNoDisponible(Exception):
    """Sin Redis (o sin poder leer el estado): quien llama falla cerrado."""


# Mismo patrón que `core.alta_acceso` (que `core.subscriptions` no puede importar: contrato de capas del aprovisionamiento).
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _correo_valido(valor: Any) -> str | None:
    texto = str(valor or "").strip().lower()
    if not texto or len(texto) > 254 or not _EMAIL.match(texto):
        return None
    return texto


def correo_exacto(valor: Any) -> str | None:
    """El correo tal como llega a `datos_alta` y recibe el acceso: recortado, en minúsculas y con el tope de 254.

    Rechaza las variantes que llegan al mismo buzón pero que `normalizar_correo` no unifica (local entre comillas,
    punto final en el dominio): cada una tendría su propio cupo y servirían para inundar de códigos a un tercero."""
    correo = _correo_valido(valor)
    if correo is None or '"' in correo or correo.rpartition("@")[2].endswith("."):
        return None
    return correo


def _claves(tenant_id: uuid.UUID, cliente: uuid.UUID) -> dict[str, str]:
    return {
        "pendiente": f"vercorreo:pend:{tenant_id}:{cliente}",
        "espera": f"vercorreo:espera:{tenant_id}:{cliente}",
    }


def _marcador(tenant_id: uuid.UUID, cliente: uuid.UUID, correo: str) -> str:
    from core.provisioning.antiabuso import huella

    return f"vercorreo:ok:{tenant_id}:{cliente}:{huella('vcorreo', correo)}"


def _hash_del_codigo(tenant_id: uuid.UUID, cliente: uuid.UUID, codigo: str) -> str:
    from core.provisioning.antiabuso import huella

    return huella("vcodigo", f"{tenant_id}:{cliente}:{codigo}")


async def _redis_disponible() -> None:
    try:
        await get_redis().ping()
    except RedisError as exc:
        raise VerificacionNoDisponible from exc


def activa() -> bool:
    return get_settings().verificacion_correo_en_chat


async def aplica(tenant_id: uuid.UUID | None) -> bool:
    """La verificación solo existe en un negocio vendedor y con la bandera encendida (ADR-0219 §1, §9)."""
    if tenant_id is None or not activa():
        return False
    from core.provisioning.vendedores import es_vendedor

    return await es_vendedor(tenant_id)


async def esta_verificado(tenant_id: uuid.UUID, cliente: uuid.UUID, correo: str) -> bool:
    """¿Hay marcador para este cliente y este correo exacto? Sin Redis lanza `VerificacionNoDisponible` (falla cerrado)."""
    try:
        return bool(await get_redis().exists(_marcador(tenant_id, cliente, correo)))
    except RedisError as exc:
        log.warning("verificacion_correo_sin_redis", exc_info=True)
        raise VerificacionNoDisponible from exc


def _cuerpo(codigo: str, minutos: int) -> str:
    # Sin texto tecleado por el usuario (sirve para phishing), como pide ADR-0215.
    return (
        f"Tu código de verificación es {codigo}.\n\n"
        f"Escríbelo en la conversación. Vence en {minutos} minutos.\n\n"
        "Si no lo pediste, ignora este correo: sin el código nadie puede usar tu correo."
    )


async def enviar(cliente: uuid.UUID, correo_pedido: Any) -> Resultado:
    """Genera y envía el código. Orden: validar, ping, espera, cerrojo del correo, cupos, guardar el pendiente, enviar
    (si falla, se borra) y registrar el envío en los cupos del correo y del vendedor."""
    tenant_id = get_current_tenant_id()
    if tenant_id is None or not await aplica(tenant_id):
        return Resultado(NO_APLICA)
    correo = correo_exacto(correo_pedido)
    from core.provisioning.antiabuso import huella_de_correo_normalizado

    huella_correo = huella_de_correo_normalizado(correo) if correo else None
    if correo is None or huella_correo is None:
        return Resultado(CORREO_INVALIDO)
    ajustes = get_settings()
    claves = _claves(tenant_id, cliente)
    cerrojo = f"vercorreo:cerrojo:{tenant_id}:{huella_correo}"
    tengo_cerrojo = False
    try:
        await _redis_disponible()
        redis = get_redis()
        # Un envío dentro de la espera: el mismo correo repite el resultado sin generar otro código (si el modelo
        # llama dos veces en el mismo turno, el primero sigue siendo válido); otro correo debe esperar.
        if not await redis.set(
            claves["espera"], "1", ex=ajustes.verificacion_correo_espera_s, nx=True
        ):
            if await redis.hget(claves["pendiente"], "correo") == correo:
                return Resultado(CODIGO_ENVIADO, correo)
            return Resultado(ESPERA_EN_CURSO)
        # Un envío a la vez por correo: el cupo del correo se registra después de enviar, y sin este cerrojo varias
        # conversaciones simultáneas lo pasarían todas antes de que el primer envío cuente (el SMTP tarda).
        tengo_cerrojo = await rate_limit.acquire_slot(
            cerrojo, _CERROJO_S, name="verificacion_correo"
        )
        if not tengo_cerrojo:
            await redis.delete(claves["espera"])
            return Resultado(LIMITE_ALCANZADO)
        por_cliente = rate_limit.Bucket(
            f"rl:vercorreo:cliente:{tenant_id}:{cliente}",
            ajustes.verificacion_correo_por_cliente_hora,
            _HORA_S,
        )
        por_correo = rate_limit.Bucket(
            f"rl:vercorreo:correo:{tenant_id}:{huella_correo}",
            ajustes.verificacion_correo_por_correo_dia,
            _DIA_S,
        )
        por_vendedor = rate_limit.Bucket(
            f"rl:vercorreo:vendedor:{tenant_id}",
            ajustes.verificacion_correo_por_vendedor_dia,
            _DIA_S,
        )
        # Solo el del cliente cuenta aquí; los otros dos son guards de solo lectura (se registran al enviar).
        if await rate_limit.hit(
            por_cliente,
            guards=(por_correo, por_vendedor),
            name="verificacion_correo",
            fail_closed=True,
        ):
            await redis.delete(claves["espera"])
            return Resultado(LIMITE_ALCANZADO)
        codigo = f"{secrets.randbelow(10**6):06d}"
        # Una sola transacción: sin un pendiente a medias (sin TTL o con un código que nunca se envió).
        async with redis.pipeline(transaction=True) as pipe:
            pipe.delete(claves["pendiente"])
            pipe.hset(
                claves["pendiente"],
                mapping={
                    "hash": _hash_del_codigo(tenant_id, cliente, codigo),
                    "correo": correo,
                    "intentos": 0,
                },
            )
            pipe.expire(claves["pendiente"], ajustes.verificacion_correo_ttl_codigo_s)
            await pipe.execute()

        enviado = False
        try:
            cuerpo = _cuerpo(codigo, ajustes.verificacion_correo_ttl_codigo_s // 60)
            html = html_generico(asunto=_ASUNTO, cuerpo=cuerpo)
            enviado = (await send_system_email(correo, _ASUNTO, cuerpo, html)) is not None
        except Exception as exc:
            # Solo el tipo: el texto de `SMTPRecipientsRefused` lleva la dirección completa.
            log.warning("verificacion_correo_envio_fallo", error=type(exc).__name__)
        if not enviado:
            await _borrar_pendiente(claves)
            return Resultado(NO_DISPONIBLE)
        # Cuenta solo lo que salió: los intentos rechazados no alargan el bloqueo del correo de un tercero.
        await rate_limit.record(por_correo, name="verificacion_correo")
        await rate_limit.record(por_vendedor, name="verificacion_correo")
        return Resultado(CODIGO_ENVIADO, correo)
    except (RedisError, VerificacionNoDisponible):
        log.warning("verificacion_correo_sin_redis", exc_info=True)
        await _borrar_pendiente(claves)
        return Resultado(NO_DISPONIBLE)
    finally:
        if tengo_cerrojo:
            await rate_limit.release_slot(cerrojo, name="verificacion_correo")


async def _borrar_pendiente(claves: dict[str, str]) -> None:
    try:
        redis = get_redis()
        await redis.delete(claves["pendiente"])
        await redis.delete(claves["espera"])
    except RedisError:
        log.warning("verificacion_correo_limpieza_fallo", exc_info=True)


async def confirmar(cliente: uuid.UUID, codigo: Any) -> Resultado:
    """Compara el código con el pendiente; si coincide deja el marcador del correo que el pendiente guardó."""
    tenant_id = get_current_tenant_id()
    if tenant_id is None or not await aplica(tenant_id):
        return Resultado(NO_APLICA)
    texto = "".join(str(codigo or "").split())
    if not (texto.isascii() and texto.isdigit() and len(texto) == 6):
        return Resultado(CODIGO_INCORRECTO)
    ajustes = get_settings()
    claves = _claves(tenant_id, cliente)
    try:
        redis = get_redis()
        # Una sola transacción: cuenta el intento y lee el código y el correo del mismo pendiente.
        async with redis.pipeline(transaction=True) as pipe:
            pipe.hincrby(claves["pendiente"], "intentos", 1)
            pipe.hgetall(claves["pendiente"])
            intentos, datos = await pipe.execute()
        if not datos or "hash" not in datos or "correo" not in datos:
            await redis.delete(claves["pendiente"])  # `hincrby` crea la clave si no existía
            return Resultado(CODIGO_VENCIDO)
        if int(intentos) > ajustes.verificacion_correo_intentos:
            await redis.delete(claves["pendiente"])
            return Resultado(DEMASIADOS_INTENTOS)
        if not hmac.compare_digest(_hash_del_codigo(tenant_id, cliente, texto), str(datos["hash"])):
            if int(intentos) >= ajustes.verificacion_correo_intentos:
                await redis.delete(claves["pendiente"])
                return Resultado(DEMASIADOS_INTENTOS)
            return Resultado(CODIGO_INCORRECTO)
        correo = str(datos["correo"])
        await redis.set(
            _marcador(tenant_id, cliente, correo),
            "1",
            ex=ajustes.verificacion_correo_ttl_marcador_s,
        )
        await redis.delete(claves["pendiente"])
        await redis.delete(claves["espera"])
        return Resultado(VERIFICADO, correo)
    except RedisError:
        log.warning("verificacion_correo_sin_redis", exc_info=True)
        return Resultado(NO_DISPONIBLE)
