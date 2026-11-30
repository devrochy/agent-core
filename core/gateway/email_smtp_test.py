"""Prueba de conexión SMTP con un correo real (HU-CONN-30, ADR-0215 §3).

El negocio escribe host, puerto, usuario y contraseña; la prueba conecta, saluda, asegura (`ssl` o
`starttls`), autentica y envía un correo fijo SOLO al correo de quien prueba. Nada se guarda.

Es una conexión saliente a un host que elige el usuario, con credenciales que él escribe; por eso:

- el destino pasa por `smtp_seguro.validar_destino` (anti-SSRF) y se conecta a la IP ya validada;
- los límites son por capas y fallan cerrado (sin Redis no se abre ninguna conexión);
- hay un plazo total de 20 s con cierre del socket desde otro hilo y un ejecutor propio y acotado;
- la contraseña, el usuario completo y el texto del servidor no se registran: de una falla solo
  quedan el código estable y la clase de la excepción, y ninguna excepción sale de aquí.
"""

from __future__ import annotations

import asyncio
import hashlib
import smtplib
import socket
import ssl
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import make_msgid

from core.gateway.channels.email import single_recipient
from core.gateway.smtp_seguro import (
    EHLO_NOMBRE,
    DestinoNoPermitido,
    abrir_cliente,
    normalizar_host,
    validar_destino,
    validar_puerto,
)
from core.security import rate_limit
from core.shared.logger import get_logger

log = get_logger(__name__)

PLAZO_TOTAL_S = 20.0
PLAZO_OPERACION_S = 8.0
_MAX_HILOS = 4
_SLOT_TTL_S = 30

# Límites (ADR-0215 §3b). Cada capa cuenta también los intentos rechazados.
LIM_USUARIO = (10, 3600)  # por (negocio, usuario autenticado)
LIM_NEGOCIO_DIA = (50, 86400)  # por negocio: un negocio no agota el tope global de los demás
LIM_HOST_USUARIO = (5, 3600)  # por (negocio, host, usuario SMTP)
LIM_NEGOCIO_HOST = (10, 3600)  # por (negocio, host): antes del tope global del host
LIM_HOST_PLATAFORMA = (20, 3600)  # por host, en toda la plataforma
LIM_DIA_PLATAFORMA = (500, 86400)  # tope diario de la plataforma

ASUNTO = "Prueba de correo de SolversHub"
CUERPO = (
    "Este es un correo de prueba enviado desde SolversHub.\n\n"
    "Si lo recibiste, tu conexión de correo funciona y las confirmaciones de tus clientes "
    "podrán salir desde esta cuenta.\n\n"
    "Puedes borrar este mensaje. Si no lo pediste tú, avisa al equipo de tu negocio."
)

# Proveedores que exigen una contraseña de aplicación: con ellos cualquier fallo de autenticación
# se traduce a esa guía, porque es la causa casi segura.
_HOSTS_APP_PASSWORD = ("gmail.com", "googlemail.com", "yahoo.com", "me.com", "icloud.com")

MENSAJES: dict[str, str] = {
    "ok": "Conexión correcta: te enviamos un correo de prueba. Revisa tu bandeja (y el spam).",
    "auth_requiere_app_password": (
        "Este proveedor no acepta tu contraseña normal por SMTP: pide una contraseña de aplicación. "
        "Actívala en la configuración de seguridad de tu cuenta (con la verificación en dos pasos) y "
        "pégala aquí."
    ),
    "auth_invalida": "El servidor rechazó el usuario o la contraseña. Revisa que estén bien escritos.",
    "host_no_resuelve": "No encontramos ese servidor. Revisa que el nombre esté bien escrito.",
    "host_no_permitido": "Ese servidor no es válido para enviar correo. Usa el servidor SMTP público de tu proveedor.",
    "puerto_no_permitido": "Ese puerto no está permitido. Usa 465, 587, 25 o 2525.",
    "puerto_bloqueado": (
        "No pudimos conectar con el servidor en ese puerto. Revisa el servidor y el puerto; algunos "
        "proveedores bloquean pruebas desde centros de datos: consulta su guía."
    ),
    "tls_fallo": (
        "No se pudo establecer la conexión segura: el certificado no es válido o el servidor no ofrece "
        "el cifrado elegido. Prueba con la otra opción de seguridad (SSL o STARTTLS) o con el puerto de tu proveedor."
    ),
    "remitente_rechazado": (
        "El servidor no autorizó ese correo como remitente. Usa el mismo correo de la cuenta o uno "
        "que tu proveedor tenga verificado."
    ),
    "remitente_invalido": "El correo remitente o el usuario no tienen un formato válido.",
    "tiempo_agotado": "El servidor tardó demasiado en responder. Inténtalo de nuevo en un momento.",
    "demasiadas_pruebas": "Hiciste demasiadas pruebas seguidas. Espera un poco antes de intentarlo de nuevo.",
    "envio_fallo": "Conectamos, pero el servidor no aceptó el correo de prueba. Revisa los datos de tu proveedor.",
}

_pool = ThreadPoolExecutor(max_workers=_MAX_HILOS, thread_name_prefix="smtp-test")
_cupos: dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}


def _cupo_del_loop() -> asyncio.Semaphore:
    """Semáforo por event loop (uno solo en producción): no se liga al primer loop que lo importe."""
    loop = asyncio.get_running_loop()
    if loop not in _cupos:
        _cupos[loop] = asyncio.Semaphore(_MAX_HILOS)
    return _cupos[loop]


@dataclass(frozen=True)
class DatosPrueba:
    """Lo que se prueba. La contraseña vive aquí solo durante la llamada; el `repr` la oculta."""

    host: str
    port: int
    security: str
    username: str
    password: str
    from_address: str

    def __repr__(self) -> str:
        return f"DatosPrueba(host={self.host!r}, port={self.port!r})"


@dataclass(frozen=True)
class ResultadoPrueba:
    ok: bool
    codigo: str
    mensaje: str
    espera_s: int | None = None


def _resultado(codigo: str, *, espera_s: int | None = None) -> ResultadoPrueba:
    return ResultadoPrueba(ok=codigo == "ok", codigo=codigo, mensaje=MENSAJES[codigo], espera_s=espera_s)


def _hash(*partes: str) -> str:
    return hashlib.sha256("\x1f".join(partes).encode()).hexdigest()[:32]


def _tiene_control(texto: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in texto)


def validar_datos(datos: DatosPrueba) -> str | None:
    """Código de error de forma (sin tocar la red) o None. Barato: va antes de los límites."""
    try:
        validar_puerto(datos.port)
        normalizar_host(datos.host)
    except DestinoNoPermitido as exc:
        return exc.codigo
    if datos.security not in ("ssl", "starttls"):
        return "tls_fallo"
    usuario = datos.username
    if not usuario or len(usuario) > 254 or _tiene_control(usuario):
        return "remitente_invalido"
    if single_recipient(datos.from_address) is None or len(datos.from_address) > 254:
        return "remitente_invalido"
    if not datos.password or len(datos.password) > 512 or _tiene_control(datos.password):
        return "auth_invalida"
    return None


def traducir_error(exc: BaseException, host: str) -> str:
    """Código estable para una falla de red, TLS o `smtplib`. No mira ni devuelve el texto del servidor
    salvo para decidir entre dos códigos; nunca se registra."""
    if isinstance(exc, DestinoNoPermitido):
        return exc.codigo
    if isinstance(exc, socket.gaierror):
        return "host_no_resuelve"
    if isinstance(exc, TimeoutError):
        return "tiempo_agotado"
    if isinstance(exc, ssl.SSLError):
        return "tls_fallo"
    if isinstance(exc, smtplib.SMTPNotSupportedError):
        return "tls_fallo" if "STARTTLS" in str(exc).upper() else "auth_invalida"
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        if any(host == h or host.endswith("." + h) for h in _HOSTS_APP_PASSWORD):
            return "auth_requiere_app_password"
        return "auth_invalida"
    if isinstance(exc, smtplib.SMTPSenderRefused):
        return "remitente_rechazado"
    if isinstance(exc, (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected, ConnectionError, OSError)):
        return "puerto_bloqueado"
    return "envio_fallo"


class _Vigia:
    """Guarda los sockets abiertos para poder cerrarlos desde otro hilo al vencer el plazo total."""

    def __init__(self) -> None:
        self._socks: list[socket.socket] = []
        self._lock = threading.Lock()
        self.vencido = False

    def registrar(self, sock: socket.socket) -> None:
        with self._lock:
            self._socks.append(sock)
            vencido = self.vencido
        if vencido:  # el plazo ya venció: el socket nuevo no sobrevive
            self.cerrar()
            raise TimeoutError

    def cerrar(self) -> None:
        with self._lock:
            self.vencido = True
            socks = list(self._socks)
        for sock in socks:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


def _mensaje(datos: DatosPrueba, destinatario: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = single_recipient(datos.from_address) or ""
    msg["To"] = destinatario
    msg["Subject"] = ASUNTO
    msg["Message-ID"] = make_msgid(domain=EHLO_NOMBRE)
    msg.set_content(CUERPO)
    return msg


def _probar_sync(datos: DatosPrueba, destinatario: str, vigia: _Vigia, tenant_id: uuid.UUID | None = None) -> str:
    """Hace la prueba completa en un hilo y devuelve el código. Atrapa todo: nada sale de aquí."""
    host = datos.host
    try:
        destino = validar_destino(datos.host, datos.port)
        host = destino.host
        smtp = abrir_cliente(destino, datos.security, timeout=PLAZO_OPERACION_S, al_abrir=vigia.registrar)
        try:
            vigia.registrar(smtp.sock)  # tras STARTTLS el socket cambia
            smtp.login(datos.username, datos.password)
            if vigia.vencido:
                raise TimeoutError
            smtp.send_message(_mensaje(datos, destinatario))
        finally:
            try:
                smtp.quit()
            except Exception:  # cerrar no puede cambiar el resultado
                smtp.close()
        return "ok"
    except Exception as exc:
        codigo = "tiempo_agotado" if vigia.vencido else traducir_error(exc, host)
        # Solo el código y la clase: el texto del servidor o de la excepción puede traer datos del usuario.
        log.info("smtp_test_fallo", codigo=codigo, tipo=type(exc).__name__, host=host, tenant_id=str(tenant_id))
        return codigo


async def _limites(tenant_id: uuid.UUID, admin_id: uuid.UUID, host: str, username: str) -> int | None:
    """None si pasa todas las capas; si no, los segundos de espera sugeridos. Falla cerrado."""
    nombre = normalizar_host(host)
    h = _hash(nombre)
    capas = (
        (f"smtp_test:u:{tenant_id}:{admin_id}", LIM_USUARIO),
        (f"smtp_test:hu:{tenant_id}:{h}:{_hash(nombre, username.strip().lower())}", LIM_HOST_USUARIO),
        (f"smtp_test:th:{tenant_id}:{h}", LIM_NEGOCIO_HOST),
        (f"smtp_test:td:{tenant_id}", LIM_NEGOCIO_DIA),
        (f"smtp_test:h:{h}", LIM_HOST_PLATAFORMA),
        ("smtp_test:dia", LIM_DIA_PLATAFORMA),
    )
    for clave, (tope, ventana) in capas:
        if await rate_limit.hit(rate_limit.Bucket(clave, tope, ventana), name="smtp_test", fail_closed=True):
            return ventana
    return None


async def probar_conexion(
    datos: DatosPrueba, *, tenant_id: uuid.UUID, admin_id: uuid.UUID, destinatario: str
) -> ResultadoPrueba:
    """Prueba la conexión y envía el correo fijo a `destinatario` (el correo de quien prueba).

    Devuelve siempre un `ResultadoPrueba`; no lanza por fallas del servidor remoto."""
    codigo = validar_datos(datos)
    if codigo is not None:
        return _resultado(codigo)
    if single_recipient(destinatario) is None:
        return _resultado("remitente_invalido")

    espera = await _limites(tenant_id, admin_id, datos.host, datos.username)
    if espera is not None:
        return _resultado("demasiadas_pruebas", espera_s=espera)
    # Una prueba a la vez por negocio, y un tope de hilos para que un servidor lento no deje sin hilos al resto.
    slot = f"smtp_test:slot:{tenant_id}"
    cupo = _cupo_del_loop()
    if cupo.locked() or not await rate_limit.acquire_slot(slot, _SLOT_TTL_S, name="smtp_test"):
        return _resultado("demasiadas_pruebas", espera_s=_SLOT_TTL_S)
    try:
        await cupo.acquire()
        vigia = _Vigia()
        try:
            futuro = asyncio.get_running_loop().run_in_executor(_pool, _probar_sync, datos, destinatario, vigia, tenant_id)
        except BaseException:
            cupo.release()
            raise
        # El cupo de hilos se devuelve cuando el hilo termina de verdad, no al vencer el plazo.
        futuro.add_done_callback(lambda _f: cupo.release())
        try:
            codigo = await asyncio.wait_for(asyncio.shield(futuro), PLAZO_TOTAL_S)
        except BaseException as exc:  # incluye la cancelación del cliente
            vigia.cerrar()  # desbloquea el hilo: el socket se cierra desde aquí
            await asyncio.wait({futuro}, timeout=3)  # el slot por negocio no se libera con el hilo vivo
            if not isinstance(exc, TimeoutError):
                raise
            codigo = "tiempo_agotado"
        return _resultado(codigo)
    finally:
        await rate_limit.release_slot(slot, name="smtp_test")
