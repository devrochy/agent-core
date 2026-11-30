"""Salida SMTP segura hacia un host que elige el usuario (ADR-0215 §3a, HU-CONN-30).

Una conexión de correo guarda un `host` y un `port` que escribe el negocio: sin controles sería un
escáner de red interna (SSRF) desde el servidor. Este módulo es la **única** validación de destino y
la única forma de abrir el socket; la usan la prueba de conexión, el guardado (`POST /manual`) y el
envío real (`EmailSmtpOutbound`).

- `validar_destino` resuelve el nombre UNA vez (`getaddrinfo`), exige que TODAS las respuestas A y
  AAAA sean públicas y devuelve la IP ya validada. No hay IP literales ni formas numéricas.
- `SmtpIpFija` y `SmtpSslIpFija` conectan a esa IP (no vuelven a resolver el nombre: sin reasignación
  de DNS entre validar y conectar) y verifican el certificado contra el nombre original.
"""

from __future__ import annotations

import ipaddress
import re
import smtplib
import socket
import ssl
from collections.abc import Callable
from dataclasses import dataclass

PUERTOS_PERMITIDOS: frozenset[int] = frozenset({25, 465, 587, 2525})
SEGURIDADES: tuple[str, ...] = ("ssl", "starttls")

# Nombre con el que nos presentamos en EHLO. `smtplib` usaría `socket.getfqdn()`, que consulta DNS.
EHLO_NOMBRE = "solvershub.site"

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST_RE = re.compile(rf"^{_LABEL}(?:\.{_LABEL})+$")
# Sufijos que no existen en Internet pública: se cortan sin consultar DNS.
_TLD_INTERNOS = frozenset(
    {"local", "localhost", "localdomain", "internal", "intranet", "lan", "home", "corp", "private", "test", "invalid"}
)
_REDES_NO_PERMITIDAS = tuple(
    ipaddress.ip_network(n) for n in ("64:ff9b::/96", "2002::/16", "2001::/32")  # NAT64, 6to4, Teredo
)


class DestinoNoPermitido(Exception):
    """El host o el puerto no pasan la validación. `codigo` es uno de los códigos estables de la prueba."""

    def __init__(self, codigo: str) -> None:
        super().__init__(codigo)
        self.codigo = codigo


@dataclass(frozen=True)
class DestinoValidado:
    host: str  # nombre original: se usa para el certificado TLS y el EHLO
    ip: str  # IP pública ya validada: es a la única a la que se conecta
    port: int


def validar_puerto(port: int) -> None:
    if isinstance(port, bool) or port not in PUERTOS_PERMITIDOS:
        raise DestinoNoPermitido("puerto_no_permitido")


def normalizar_host(host: str) -> str:
    """Nombre en minúsculas y en ASCII (punycode). Rechaza IP literales, nombres sin punto o internos
    y las formas numéricas que `inet_aton` aceptaría (`2130706433`, `0177.0.0.1`, `0x7f.1`)."""
    crudo = (host or "").strip().rstrip(".").lower()
    if not crudo or len(crudo) > 253:
        raise DestinoNoPermitido("host_no_permitido")
    try:
        nombre = crudo.encode("idna").decode("ascii")
    except UnicodeError:
        raise DestinoNoPermitido("host_no_permitido") from None
    if not _HOST_RE.match(nombre):
        raise DestinoNoPermitido("host_no_permitido")
    tld = nombre.rsplit(".", 1)[1]
    if tld in _TLD_INTERNOS or not any(c.isalpha() for c in tld):
        raise DestinoNoPermitido("host_no_permitido")
    try:
        socket.inet_aton(nombre)
    except OSError:
        return nombre
    raise DestinoNoPermitido("host_no_permitido")


def es_ip_publica(texto: str) -> bool:
    try:
        ip = ipaddress.ip_address(texto.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv6Address) and any(ip in red for red in _REDES_NO_PERMITIDAS):
        return False
    return ip.is_global and not ip.is_multicast


def validar_destino(host: str, port: int) -> DestinoValidado:
    """Valida host y puerto y devuelve la IP pública a la que conectar. Bloqueante (DNS): correr en un hilo.

    Lanza `DestinoNoPermitido` (`puerto_no_permitido`, `host_no_permitido`) o `socket.gaierror` si el nombre
    no existe. Una sola llamada a `getaddrinfo`; si alguna respuesta no es pública se rechaza todo el nombre.
    """
    validar_puerto(port)
    nombre = normalizar_host(host)
    respuestas = socket.getaddrinfo(nombre, port, type=socket.SOCK_STREAM)
    ips = list(dict.fromkeys(str(r[4][0]) for r in respuestas))
    if not ips or not all(es_ip_publica(ip) for ip in ips):
        raise DestinoNoPermitido("host_no_permitido")
    # IPv4 primero: muchos servidores de aplicaciones no tienen salida IPv6.
    ips.sort(key=lambda ip: ":" in ip)
    return DestinoValidado(host=nombre, ip=ips[0], port=port)


def _abrir_socket(ip: str, port: int, timeout: float) -> socket.socket:
    """El único sitio que conecta: siempre a una IP ya validada, nunca a un nombre."""
    return socket.create_connection((ip, port), timeout)


class SmtpIpFija(smtplib.SMTP):
    """`SMTP` que conecta a la IP validada. `starttls` verifica el certificado contra `host`."""

    def __init__(
        self,
        destino: DestinoValidado,
        *,
        timeout: float,
        al_abrir: Callable[[socket.socket], None] | None = None,
    ) -> None:
        self._destino = destino
        self._al_abrir = al_abrir
        super().__init__(
            host=destino.host, port=destino.port, local_hostname=EHLO_NOMBRE, timeout=timeout
        )

    def _get_socket(self, host, port, timeout):
        sock = _abrir_socket(self._destino.ip, self._destino.port, timeout)
        if self._al_abrir is not None:
            self._al_abrir(sock)
        return sock


class SmtpSslIpFija(smtplib.SMTP_SSL):
    """`SMTP_SSL` que conecta a la IP validada y verifica el certificado contra `host`."""

    def __init__(
        self,
        destino: DestinoValidado,
        *,
        timeout: float,
        al_abrir: Callable[[socket.socket], None] | None = None,
    ) -> None:
        self._destino = destino
        self._al_abrir = al_abrir
        super().__init__(
            host=destino.host,
            port=destino.port,
            local_hostname=EHLO_NOMBRE,
            timeout=timeout,
            context=contexto_tls(),
        )

    def _get_socket(self, host, port, timeout):
        crudo = _abrir_socket(self._destino.ip, self._destino.port, timeout)
        if self._al_abrir is not None:
            self._al_abrir(crudo)
        envuelto = self.context.wrap_socket(crudo, server_hostname=self._destino.host)
        if self._al_abrir is not None:
            self._al_abrir(envuelto)
        return envuelto


def contexto_tls() -> ssl.SSLContext:
    """Contexto que verifica certificado y nombre. No existe un modo que los ignore."""
    return ssl.create_default_context()


def abrir_cliente(
    destino: DestinoValidado,
    security: str,
    *,
    timeout: float,
    al_abrir: Callable[[socket.socket], None] | None = None,
) -> smtplib.SMTP:
    """Abre y asegura la conexión: `ssl` (TLS desde el inicio) o `starttls` (se exige, sin degradar).

    `sin_cifrado` existe solo para que las conexiones viejas guardadas con `use_tls` apagado sigan
    enviando (ADR-0215 §2): ninguna entrada nueva puede pedirlo."""
    if security == "ssl":
        return SmtpSslIpFija(destino, timeout=timeout, al_abrir=al_abrir)
    cliente = SmtpIpFija(destino, timeout=timeout, al_abrir=al_abrir)
    if security == "sin_cifrado":
        return cliente
    try:
        cliente.starttls(context=contexto_tls())
    except BaseException:
        cliente.close()
        raise
    return cliente
