"""Preguntar a la ayuda (HU-AYU-04, ADR-0240 §5 a §10).

Una pregunta se paga una vez. Transacción 1, con un candado por negocio: réplica guardada, límites, tope del mes y
reserva de la fila. Después, sin conexión tomada, las dos llamadas al modelo: elegir secciones y responder.
Transacción 2: guardar la respuesta y los tokens.

La RLS separa negocios, no personas: toda lectura filtra además por `admin_id`. Los logs llevan ids, resultado y
tokens; nunca el texto.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import ColumnElement, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.ayuda import contenido as publicado
from core.ayuda.buscador import Seccion
from core.ayuda.gasto import tope_alcanzado
from core.ayuda.nivel import NIVELES, Nivel, alcanza
from core.ayuda.selector import PLAYBOOK as PLAYBOOK_ELEGIR
from core.ayuda.selector import Eleccion
from core.billing.tipos_de_uso import AYUDA
from core.config import get_settings
from core.db.models import AyudaConsulta
from core.db.session import get_session
from core.ia.estructurado import Consumo, ErrorFormato, ErrorProveedor, generar_estructurado
from core.shared.logger import get_logger

log = get_logger(__name__)

PLAYBOOK_RESPONDER = "ayuda"
# Explícito: sin él se usaría `LLM_MODEL`, y el tope se mide con la tarifa de este modelo (ADR-0240 §5).
MODELO = "deepseek-flash"
ESPERA_ELEGIR_S = 6.0
ESPERA_RESPONDER_S = 15.0
SALIDA_ELEGIR = 200
SALIDA_RESPONDER = 600
# Una reserva más vieja quedó a medias (el proceso murió) y se puede retomar. Mayor que las dos esperas juntas.
RESERVA_VIVA = timedelta(seconds=60)
# Una clave sin respuesta deja de servir: retomarla más tarde la sacaría de la ventana del límite.
CLAVE_RETOMABLE = timedelta(hours=1)
# Un fallo no gasta una pregunta, pero puede costar: los intentos tienen un techo de tantas veces el límite.
INTENTOS_POR_PREGUNTA = 2
VUELTAS_ANTERIORES = 3
LARGO_MINIMO, LARGO_MAXIMO = 2, 1000
MAX_FUENTES = 4
# Desde qué parte cubierta de la pregunta se dice «eso lo maneja un administrador» en vez de «no lo encontré».
COBERTURA_DE_ADMINISTRADOR = 0.5

SIN_TERMINAR = ("en_proceso", "error")
TEXTO_FIJO = {
    "sin_respuesta": "No encontré eso en la guía de SolversHub. Prueba con otras palabras o escríbele al equipo de soporte.",
    "fuera_de_tema": "Solo respondo preguntas sobre cómo usar y configurar SolversHub.",
    "requiere_administrador": "Eso lo maneja quien administra tu negocio. Pídele ayuda a esa persona.",
    "solo_enlaces": "Ahora no puedo redactar una respuesta, pero estas páginas de la guía pueden servirte.",
}

Resultado = Literal["respondida", "sin_respuesta", "fuera_de_tema", "requiere_administrador", "solo_enlaces"]
Superficie = Literal["panel", "apk"]
Motivo = Literal["incorrecta", "incompleta", "no_entendi"]


class ErrorAyuda(Exception):
    """Error de dominio con status y código estables; el router lo traduce a `ApiError`."""

    def __init__(self, status: int, code: str, message: str, *, reintentar_en: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = None if reintentar_en is None else {"Retry-After": str(max(1, reintentar_en))}


def _en_proceso() -> ErrorAyuda:
    return ErrorAyuda(409, "pregunta_en_proceso", "Esa pregunta ya se está respondiendo.", reintentar_en=3)


@dataclass(frozen=True)
class Pregunta:
    tenant_id: uuid.UUID
    admin_id: uuid.UUID
    nivel: Nivel
    texto: str
    superficie: Superficie
    clave: str
    conversacion_id: uuid.UUID | None = None
    ruta: str | None = None


@dataclass(frozen=True)
class Fuente:
    titulo: str
    pagina: str
    slug: str
    ancla: str


@dataclass(frozen=True)
class Consulta:
    """Una pregunta ya contestada, lista para mostrar."""

    id: uuid.UUID
    conversacion_id: uuid.UUID
    pregunta: str | None
    respuesta: str | None
    resultado: str
    fuentes: list[Fuente]
    util: bool | None
    motivo_no_util: str | None
    created_at: datetime


class RespuestaDelModelo(BaseModel):
    """Dato no confiable: las citas se comprueban contra lo que se entregó."""

    resultado: Literal["respondida", "sin_respuesta", "fuera_de_tema"]
    respuesta: str = Field(default="", max_length=6000)
    secciones: list[int] = Field(default_factory=list, max_length=50)

    @field_validator("resultado", mode="before")
    @classmethod
    def _etiqueta_desconocida(cls, valor: object) -> object:
        """El modelo a veces escribe «sin_respondida»: lo que no se reconoce es «no lo encontré», no un fallo."""
        return valor if valor in ("respondida", "fuera_de_tema") else "sin_respuesta"


@dataclass
class _Tokens:
    entrada: int = 0
    cache: int = 0
    salida: int = 0

    def sumar(self, consumo: Consumo) -> None:
        self.entrada += consumo.input_tokens
        self.cache += min(consumo.cached_tokens, consumo.input_tokens)
        self.salida += consumo.output_tokens

    def estimar(self, caracteres: int, salida: int) -> None:
        """Una llamada sin respuesta pudo cobrarse: se anota lo más que pudo costar."""
        self.entrada += caracteres // 3
        self.salida += salida


@dataclass
class _Reserva:
    id: uuid.UUID
    conversacion_id: uuid.UUID
    momento: datetime
    con_modelo: bool
    vueltas: list[dict[str, str]] = field(default_factory=list)


# ------------------------------------------------------------------------------------- preguntar
async def preguntar(p: Pregunta) -> tuple[Consulta, bool]:
    """La respuesta y si es nueva (`False` si la clave ya se había respondido)."""
    p = _validar(p)
    actual = await publicado.vigente()
    reserva = await _reservar(p, hay_contenido=actual is not None)
    if isinstance(reserva, AyudaConsulta):
        return _armar(reserva, actual, p.nivel), False
    assert actual is not None  # sin contenido, `_reservar` ya respondió 503
    tokens = _Tokens()
    try:
        resultado, respuesta, secciones = await _responder(p, reserva, actual, tokens)
    except Exception as exc:
        await _cerrar(p, reserva, tokens, resultado="error")
        log.warning(
            "ayuda_pregunta_fallo", consulta_id=str(reserva.id), tenant_id=str(p.tenant_id), error=type(exc).__name__
        )
        if isinstance(exc, (ErrorProveedor, ErrorFormato)):
            raise ErrorAyuda(
                503, "ayuda_no_disponible", "No pudimos responder ahora. Intenta de nuevo.", reintentar_en=5
            ) from None  # la causa puede citar la respuesta del modelo
        raise
    fila = await _cerrar(
        p, reserva, tokens, resultado=resultado, respuesta=respuesta, secciones=secciones, version=actual.version
    )
    log.info(
        "ayuda_pregunta",
        consulta_id=str(reserva.id),
        tenant_id=str(p.tenant_id),
        resultado=resultado,
        nivel=p.nivel,
        superficie=p.superficie,
        contenido_version=actual.version,
        tokens_entrada=tokens.entrada,
        tokens_cache=tokens.cache,
        tokens_salida=tokens.salida,
    )
    return _armar(fila, actual, p.nivel), True


_ID_EN_RUTA = re.compile(r"(?<=/)(?:[0-9a-f]{8}-[0-9a-f-]{27}|\d+)(?=/|$)", re.IGNORECASE)


def _guardable(texto: str) -> str:
    """Sin el carácter nulo, que Postgres no admite."""
    return texto.replace("\x00", "")


def _validar(p: Pregunta) -> Pregunta:
    texto = _guardable(p.texto).strip()
    if not LARGO_MINIMO <= len(texto) <= LARGO_MAXIMO:
        raise ErrorAyuda(
            422, "pregunta_invalida", f"Escribe una pregunta de {LARGO_MINIMO} a {LARGO_MAXIMO} caracteres."
        )
    # La pantalla de origen se guarda sin parámetros ni ids: dice dónde surgió la duda, no sobre qué cliente.
    ruta = re.split(r"[?#]", _guardable(p.ruta or ""), maxsplit=1)[0]
    ruta = _ID_EN_RUTA.sub(":id", ruta)[:200] or None
    return Pregunta(**{**p.__dict__, "texto": texto, "ruta": ruta})


def _mias(p_tenant: uuid.UUID, p_admin: uuid.UUID) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    return AyudaConsulta.tenant_id == p_tenant, AyudaConsulta.admin_id == p_admin


async def _reservar(p: Pregunta, *, hay_contenido: bool) -> _Reserva | AyudaConsulta:
    """Devuelve la fila si la clave ya está respondida; si no, la deja `en_proceso` a nombre de esta petición."""
    ahora = datetime.now(UTC)
    async with get_session() as session:
        # Uno por negocio a la vez: si no, una ráfaga contaría lo mismo cinco veces y pasaría completa.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"ayuda:{p.tenant_id}"}
        )
        previa = (
            await session.execute(
                select(AyudaConsulta).where(*_mias(p.tenant_id, p.admin_id), AyudaConsulta.idempotency_key == p.clave)
            )
        ).scalar_one_or_none()
        if previa is not None:
            if previa.pregunta is not None and previa.pregunta != p.texto:
                raise ErrorAyuda(409, "idempotency_key_en_uso", "Esa clave ya se usó con otra pregunta.")
            if previa.resultado not in SIN_TERMINAR:
                return previa
            if previa.resultado == "en_proceso" and previa.reservada_en > ahora - RESERVA_VIVA:
                raise _en_proceso()
            if previa.created_at <= ahora - CLAVE_RETOMABLE:
                raise ErrorAyuda(409, "idempotency_key_vencida", "Esa pregunta ya venció. Envíala de nuevo.")
        if not hay_contenido:
            raise ErrorAyuda(503, "ayuda_sin_contenido", "La ayuda todavía no está lista.", reintentar_en=60)
        conversacion = previa.conversacion_id if previa is not None else p.conversacion_id
        vueltas = []
        if conversacion is not None:
            vueltas = await _vueltas(session, p, conversacion, exigir=previa is None)
        await _comprobar_limites(session, p, ahora, excepto=previa.id if previa is not None else None)
        con_modelo = not await tope_alcanzado(session)
        fila = previa or AyudaConsulta(
            tenant_id=p.tenant_id,
            admin_id=p.admin_id,
            conversacion_id=conversacion or uuid.uuid4(),
            idempotency_key=p.clave,
            superficie=p.superficie,
            ruta=p.ruta,
            created_at=ahora,
        )
        fila.pregunta = p.texto
        fila.nivel = p.nivel
        fila.resultado = "en_proceso"
        fila.intentos = (fila.intentos or 0) + 1
        fila.reservada_en = ahora
        session.add(fila)
        await session.flush()
        return _Reserva(fila.id, fila.conversacion_id, ahora, con_modelo, vueltas)


async def _vueltas(session: AsyncSession, p: Pregunta, conversacion: uuid.UUID, *, exigir: bool) -> list[dict[str, str]]:
    """Las últimas vueltas de la conversación, de la más vieja a la más nueva. 404 si no es de quien pregunta."""
    de_la_conversacion = (*_mias(p.tenant_id, p.admin_id), AyudaConsulta.conversacion_id == conversacion)
    if exigir and await session.scalar(select(AyudaConsulta.id).where(*de_la_conversacion).limit(1)) is None:
        raise ErrorAyuda(404, "not_found", "No encontrado.")
    filas = await session.execute(
        select(AyudaConsulta.pregunta, AyudaConsulta.respuesta)
        .where(
            *de_la_conversacion,
            AyudaConsulta.resultado.not_in(SIN_TERMINAR),
            AyudaConsulta.pregunta.is_not(None),
            # Lo que se respondió con un nivel que esta persona ya no tiene no vuelve a salir.
            AyudaConsulta.nivel.in_([n for n in NIVELES if alcanza(p.nivel, n)]),
            AyudaConsulta.idempotency_key != p.clave,
        )
        .order_by(AyudaConsulta.created_at.desc())
        .limit(VUELTAS_ANTERIORES)
    )
    return [{"pregunta": q, "respuesta": r or ""} for q, r in reversed(filas.all())]


async def _comprobar_limites(session: AsyncSession, p: Pregunta, ahora: datetime, *, excepto: uuid.UUID | None) -> None:
    """Cuenta en la base y sin los fallos: un error nuestro no le quita una pregunta a nadie (ADR-0240 §8).

    Aparte, un techo de intentos con los fallos incluidos: quien los provoque no puede agotar el tope de todos.
   """
    s = get_settings()
    del_negocio = AyudaConsulta.tenant_id == p.tenant_id
    for filtro, limite, ventana, code, mensaje in (
        (
            (del_negocio, AyudaConsulta.admin_id == p.admin_id),
            s.ayuda_max_por_hora_usuario,
            timedelta(hours=1),
            "demasiadas_preguntas",
            "Llegaste al máximo de preguntas por hora. Puedes volver a preguntar en {minutos} min.",
        ),
        (
            (del_negocio,),
            s.ayuda_max_por_dia_negocio,
            timedelta(days=1),
            "demasiadas_preguntas_del_negocio",
            "Tu negocio llegó al máximo de preguntas por día. Puedes volver a preguntar en {minutos} min.",
        ),
    ):
        recientes = (
            select(AyudaConsulta.created_at)
            .where(*filtro, AyudaConsulta.created_at > ahora - ventana, AyudaConsulta.resultado != "error")
            .order_by(AyudaConsulta.created_at.desc())
            .limit(limite)
        )
        if excepto is not None:
            recientes = recientes.where(AyudaConsulta.id != excepto)
        sub = recientes.subquery()
        total, mas_vieja = (await session.execute(select(func.count(), func.min(sub.c.created_at)))).one()
        if total >= limite:
            segundos = max(1, int((mas_vieja + ventana - ahora).total_seconds()) + 1)
            raise ErrorAyuda(429, code, mensaje.format(minutos=-(-segundos // 60)), reintentar_en=segundos)
        intentos, primera = (
            await session.execute(
                select(func.coalesce(func.sum(AyudaConsulta.intentos), 0), func.min(AyudaConsulta.created_at)).where(
                    *filtro, AyudaConsulta.created_at > ahora - ventana
                )
            )
        ).one()
        if intentos >= limite * INTENTOS_POR_PREGUNTA:
            segundos = max(1, int((primera + ventana - ahora).total_seconds()) + 1)
            raise ErrorAyuda(429, code, mensaje.format(minutos=-(-segundos // 60)), reintentar_en=segundos)


async def _cerrar(
    p: Pregunta,
    reserva: _Reserva,
    tokens: _Tokens,
    *,
    resultado: str,
    respuesta: str | None = None,
    secciones: list[str] | None = None,
    version: int | None = None,
) -> AyudaConsulta:
    """Guarda el resultado si la reserva sigue siendo nuestra. Los tokens se suman siempre: ya se pagaron."""
    tabla = AyudaConsulta
    suma = {
        "tokens_entrada": tabla.tokens_entrada + tokens.entrada,
        "tokens_cache": tabla.tokens_cache + tokens.cache,
        "tokens_salida": tabla.tokens_salida + tokens.salida,
    }
    es_la_fila = (tabla.tenant_id == p.tenant_id, tabla.id == reserva.id)
    async with get_session() as session:
        fila = (
            await session.execute(
                update(tabla)
                .where(*es_la_fila, tabla.resultado == "en_proceso", tabla.reservada_en == reserva.momento)
                .values(
                    resultado=resultado, respuesta=respuesta, secciones=secciones or [], contenido_version=version, **suma
                )
                .returning(tabla)
            )
        ).scalar_one_or_none()
        if fila is None:
            await session.execute(update(tabla).where(*es_la_fila).values(**suma))
    if fila is None:  # otra petición retomó la misma clave: esa es la que responde
        raise _en_proceso()
    return fila


# ------------------------------------------------------------------------------------ responder
def _proveedor() -> Any:
    """La llave y el modelo de la plataforma, nunca los del negocio (ADR-0240 §5)."""
    from core.llm import resolve_provider

    return resolve_provider(model=MODELO, thinking=False)


async def _llamar[M: BaseModel](
    p: Pregunta, tokens: _Tokens, *, playbook: str, esquema: type[M], entrada: str, contexto: str, salida: int, espera: float
) -> M:
    try:
        r = await generar_estructurado(
            p.tenant_id,
            playbook=playbook,
            esquema=esquema,
            entrada=entrada,
            contexto=contexto,
            kind=AYUDA,
            result={"paso": playbook},
            proveedor=_proveedor,
            key_mode="platform",
            max_tokens=salida,
            temperatura=0.0,
            timeout_s=espera,
            sin_creditos=True,
        )
    except ErrorFormato as exc:
        tokens.sumar(exc.consumo)
        raise
    except ErrorProveedor as exc:
        if exc.causa == "TimeoutError":
            tokens.estimar(len(contexto) + len(entrada), salida)
        raise
    tokens.sumar(r.consumo)
    return r.datos


async def _responder(
    p: Pregunta, reserva: _Reserva, actual: publicado.Contenido, tokens: _Tokens
) -> tuple[Resultado, str, list[str]]:
    anterior = reserva.vueltas[-1]["pregunta"] if reserva.vueltas else ""
    busqueda = f"{p.texto}\n{anterior}".strip()
    if not reserva.con_modelo:
        encontradas = [h.seccion.id for h in actual.indice.buscar(busqueda, p.nivel)]
        if not encontradas:
            return _sin_respuesta(p, actual)
        return "solo_enlaces", TEXTO_FIJO["solo_enlaces"], encontradas
    try:
        eleccion = await _llamar(
            p,
            tokens,
            playbook=PLAYBOOK_ELEGIR,
            esquema=Eleccion,
            entrada=f"Pregunta anterior: {anterior}\nPregunta: {p.texto}" if anterior else p.texto,
            contexto=actual.selector.lista(p.nivel),
            salida=SALIDA_ELEGIR,
            espera=ESPERA_ELEGIR_S,
        )
    except (ErrorProveedor, ErrorFormato) as exc:
        log.warning("ayuda_eleccion_fallo", consulta_id=str(reserva.id), error=exc.causa)
        eleccion = None
    entregadas = actual.selector.secciones(busqueda, p.nivel, eleccion)
    if not entregadas:
        return _sin_respuesta(p, actual)
    datos = await _llamar(
        p,
        tokens,
        playbook=PLAYBOOK_RESPONDER,
        esquema=RespuestaDelModelo,
        entrada=_entrada(p, reserva, entregadas),
        contexto="",
        salida=SALIDA_RESPONDER,
        espera=ESPERA_RESPONDER_S,
    )
    if datos.resultado == "fuera_de_tema":
        return "fuera_de_tema", TEXTO_FIJO["fuera_de_tema"], []
    citadas = list(dict.fromkeys(entregadas[n - 1].id for n in datos.secciones if 0 < n <= len(entregadas)))
    respuesta = _sin_enlaces(_guardable(datos.respuesta), entregadas).strip()
    if datos.resultado != "respondida" or not citadas or not respuesta:
        return _sin_respuesta(p, actual)
    return "respondida", respuesta, citadas


def _entrada(p: Pregunta, reserva: _Reserva, entregadas: list[Seccion]) -> str:
    secciones = [
        {"numero": n, "pagina": s.pagina, "titulo": s.titulo, "texto": s.texto} for n, s in enumerate(entregadas, 1)
    ]
    return json.dumps(
        {"secciones": secciones, "conversacion": reserva.vueltas, "pregunta": p.texto}, ensure_ascii=False
    )


def _sin_respuesta(p: Pregunta, actual: publicado.Contenido) -> tuple[Resultado, str, list[str]]:
    """«No lo encontré», o «lo maneja un administrador» si la guía lo explica en un nivel que esta persona no ve."""
    resultado: Resultado = "sin_respuesta"
    mejor = next(iter(actual.indice.buscar(p.texto, "administrador", 1)), None)
    if mejor and not alcanza(p.nivel, mejor.seccion.acceso) and mejor.cobertura >= COBERTURA_DE_ADMINISTRADOR:
        resultado = "requiere_administrador"
    return resultado, TEXTO_FIJO[resultado], []


_ENLACE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"<?\bhttps?://\w[^\s>)`*]*>?", re.IGNORECASE)


def _sin_enlaces(respuesta: str, entregadas: list[Seccion]) -> str:
    """Los enlaces los arma el servidor; en el texto solo queda una dirección que esté tal cual en lo entregado."""
    de_la_guia = {_direccion(u) for s in entregadas for u in _URL.findall(s.texto)}
    return _URL.sub(lambda m: m[0] if _direccion(m[0]) in de_la_guia else "", _ENLACE.sub(r"\1", respuesta))


def _direccion(url: str) -> str:
    return url.strip("<>").rstrip(".,;:!?»\"'")


# ---------------------------------------------------------------------------- leer y calificar
def _armar(fila: AyudaConsulta, actual: publicado.Contenido | None, nivel: Nivel) -> Consulta:
    """Lo que esta persona puede ver hoy, no cuando preguntó.

    Las fuentes salen de la versión vigente: no se enlaza una sección que ya no existe o que subió de nivel. Si a la
    persona le bajaron el nivel, una respuesta dada con el anterior se cambia por el texto fijo.
    """
    if not alcanza(nivel, fila.nivel):
        return Consulta(
            id=fila.id,
            conversacion_id=fila.conversacion_id,
            pregunta=fila.pregunta,
            respuesta=TEXTO_FIJO["requiere_administrador"],
            resultado="requiere_administrador",
            fuentes=[],
            util=fila.util,
            motivo_no_util=fila.motivo_no_util,
            created_at=fila.created_at,
        )
    vigentes = [actual.por_id[i] for i in fila.secciones if i in actual.por_id] if actual else []
    secciones = [s for s in vigentes if alcanza(nivel, s.acceso)]
    fuentes = {(s.slug, s.ancla): Fuente(s.titulo, s.pagina, s.slug, s.ancla) for s in reversed(secciones)}
    return Consulta(
        id=fila.id,
        conversacion_id=fila.conversacion_id,
        pregunta=fila.pregunta,
        respuesta=fila.respuesta,
        resultado=fila.resultado,
        fuentes=list(reversed(fuentes.values()))[:MAX_FUENTES],
        util=fila.util,
        motivo_no_util=fila.motivo_no_util,
        created_at=fila.created_at,
    )


async def conversacion(
    tenant_id: uuid.UUID, admin_id: uuid.UUID, conversacion_id: uuid.UUID, nivel: Nivel
) -> list[Consulta]:
    """Las preguntas contestadas de una conversación propia, en orden. `ErrorAyuda` 404 si no hay o no es suya."""
    async with get_session() as session:
        filas = (
            await session.scalars(
                select(AyudaConsulta)
                .where(
                    *_mias(tenant_id, admin_id),
                    AyudaConsulta.conversacion_id == conversacion_id,
                    AyudaConsulta.resultado.not_in(SIN_TERMINAR),
                )
                .order_by(AyudaConsulta.created_at)
                .limit(200)
            )
        ).all()
    if not filas:
        raise ErrorAyuda(404, "not_found", "No encontrado.")
    actual = await publicado.vigente()
    return [_armar(f, actual, nivel) for f in filas]


async def calificar(
    tenant_id: uuid.UUID, admin_id: uuid.UUID, consulta_id: uuid.UUID, *, util: bool, motivo: Motivo | None
) -> None:
    """Guarda o cambia la calificación de una respuesta propia."""
    async with get_session() as session:
        hecho = await session.execute(
            update(AyudaConsulta)
            .where(
                *_mias(tenant_id, admin_id),
                AyudaConsulta.id == consulta_id,
                AyudaConsulta.resultado.not_in(SIN_TERMINAR),
            )
            .values(util=util, motivo_no_util=None if util else motivo)
            .returning(AyudaConsulta.id)
        )
        if hecho.scalar_one_or_none() is None:
            raise ErrorAyuda(404, "not_found", "No encontrado.")
