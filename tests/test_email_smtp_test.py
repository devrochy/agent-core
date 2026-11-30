"""Prueba de conexión SMTP (HU-CONN-30, ADR-0215 §3).

Unitarios sin red: el destino se valida con `getaddrinfo` falso y el socket se abre contra un
servidor SMTP falso en 127.0.0.1 (el anti-SSRF prohíbe el loopback; `_abrir_socket` es la costura).
"""

from __future__ import annotations

import asyncio
import base64
import smtplib
import socket
import ssl
import threading
import uuid

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from core.gateway import email_smtp_test as prueba
from core.gateway import smtp_seguro
from core.gateway.smtp_seguro import DestinoNoPermitido, validar_destino
from core.security import rate_limit

TENANT = uuid.uuid4()
ADMIN = uuid.uuid4()
IP_PUBLICA = "93.184.216.34"


# --- anti-SSRF -------------------------------------------------------------------------------


def _resolver(monkeypatch: pytest.MonkeyPatch, *ips: str) -> list[tuple]:
    llamadas: list[tuple] = []

    def falso(host, port, *args, **kw):
        llamadas.append((host, port))
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]

    monkeypatch.setattr(socket, "getaddrinfo", falso)
    return llamadas


@pytest.mark.parametrize(
    "ip",
    [
        "10.0.0.5",
        "172.16.3.4",
        "192.168.1.10",
        "127.0.0.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:10.0.0.1",
        "::ffff:127.0.0.1",
        "64:ff9b::7f00:1",
        "2002:7f00:1::1",
        "2001:0:4136:e378:8000:63bf:3fff:fdd2",
    ],
)
def test_ip_no_publica_se_rechaza(monkeypatch: pytest.MonkeyPatch, ip: str) -> None:
    _resolver(monkeypatch, ip)
    with pytest.raises(DestinoNoPermitido) as exc:
        validar_destino("smtp.ejemplo.com", 587)
    assert exc.value.codigo == "host_no_permitido"


def test_nombre_con_a_publica_y_aaaa_privada_se_rechaza(monkeypatch: pytest.MonkeyPatch) -> None:
    _resolver(monkeypatch, IP_PUBLICA, "fd00::1")
    with pytest.raises(DestinoNoPermitido):
        validar_destino("smtp.ejemplo.com", 587)


@pytest.mark.parametrize(
    "host",
    ["localhost", "0.0.0.0", "::1", "[::1]", "::ffff:10.0.0.1", "2130706433", "0x7f.1", "0177.0.0.1",
     "0x7f.0x0.0x0.0x1", "169.254.169.254", "127.1", "mail.local", "servidor.internal", "sin-punto", "", "a b.com",
     "smtp.ejemplo.com\r\nRCPT TO:x"],
)
def test_vectores_de_red_se_rechazan_sin_consultar_dns(monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    llamadas = _resolver(monkeypatch, IP_PUBLICA)
    with pytest.raises(DestinoNoPermitido) as exc:
        validar_destino(host, 587)
    assert exc.value.codigo == "host_no_permitido"
    assert llamadas == []  # ni se resuelve: no se distingue si el nombre existe


@pytest.mark.parametrize("port", [0, 22, 80, 443, 3306, 6379, 5432, 65535, True])
def test_puerto_fuera_de_la_lista(monkeypatch: pytest.MonkeyPatch, port: int) -> None:
    llamadas = _resolver(monkeypatch, IP_PUBLICA)
    with pytest.raises(DestinoNoPermitido) as exc:
        validar_destino("smtp.ejemplo.com", port)
    assert exc.value.codigo == "puerto_no_permitido"
    assert llamadas == []


@pytest.mark.parametrize("port", [25, 465, 587, 2525])
def test_puertos_permitidos_y_una_sola_resolucion(monkeypatch: pytest.MonkeyPatch, port: int) -> None:
    llamadas = _resolver(monkeypatch, "2606:2800:220:1::1", IP_PUBLICA)
    destino = validar_destino("SMTP.Ejemplo.com.", port)
    assert len(llamadas) == 1
    assert destino.host == "smtp.ejemplo.com"
    assert destino.ip == IP_PUBLICA  # IPv4 primero


# --- servidor SMTP falso ---------------------------------------------------------------------


class SmtpFalso:
    """SMTP mínimo en 127.0.0.1. `rechaza_auth`/`rechaza_from` fuerzan los errores; `ssl_ctx` lo vuelve SMTPS."""

    def __init__(self, *, rechaza_auth: str | None = None, rechaza_from: bool = False, silencio: bool = False,
                 ssl_ctx: ssl.SSLContext | None = None, starttls_ctx: ssl.SSLContext | None = None) -> None:
        self.rechaza_auth = rechaza_auth
        self.rechaza_from = rechaza_from
        self.silencio = silencio
        self.ssl_ctx = ssl_ctx
        self.starttls_ctx = starttls_ctx
        self.mensajes: list[dict] = []
        self.conexiones = 0
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(5)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self) -> None:
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            self.conexiones += 1
            threading.Thread(target=self._atender, args=(c,), daemon=True).start()

    def _atender(self, c: socket.socket) -> None:
        try:
            if self.silencio:
                threading.Event().wait(30)
                return
            if self.ssl_ctx is not None:
                c = self.ssl_ctx.wrap_socket(c, server_side=True)
            f = c.makefile("rwb")

            def w(txt: str) -> None:
                f.write(txt.encode() + b"\r\n")
                f.flush()

            w("220 fake ESMTP")
            msg: dict = {"auth": None, "from": None, "to": [], "data": b""}
            while True:
                linea = f.readline()
                if not linea:
                    return
                cmd = linea.decode().strip()
                up = cmd.upper()
                if up.startswith("EHLO"):
                    w("250-fake")
                    if self.starttls_ctx is not None and not isinstance(c, ssl.SSLSocket):
                        w("250-STARTTLS")
                    w("250 AUTH PLAIN LOGIN")
                elif up == "STARTTLS":
                    w("220 listo")
                    c = self.starttls_ctx.wrap_socket(c, server_side=True)  # type: ignore[union-attr]
                    f = c.makefile("rwb")
                elif up.startswith("AUTH PLAIN"):
                    if self.rechaza_auth:
                        w(self.rechaza_auth)
                    else:
                        msg["auth"] = base64.b64decode(cmd.split()[2])
                        w("235 ok")
                elif up.startswith("MAIL FROM"):
                    if self.rechaza_from:
                        w("553 5.7.1 sender not allowed")
                    else:
                        msg["from"] = cmd
                        w("250 ok")
                elif up.startswith("RCPT TO"):
                    msg["to"].append(cmd)
                    w("250 ok")
                elif up == "DATA":
                    w("354 go")
                    datos = b""
                    while True:
                        l2 = f.readline()
                        if l2 in (b".\r\n", b""):
                            break
                        datos += l2
                    msg["data"] = datos
                    self.mensajes.append(msg)
                    w("250 queued")
                elif up == "QUIT":
                    w("221 bye")
                    return
                else:
                    w("250 ok")
        except Exception:  # un cliente que cierra a medias no debe tumbar el hilo del servidor
            return
        finally:
            try:
                c.close()
            except OSError:
                pass

    def cerrar(self) -> None:
        self.srv.close()


@pytest.fixture
def smtp_falso_factory(monkeypatch: pytest.MonkeyPatch):
    creados: list[SmtpFalso] = []
    ips_conectadas: list[tuple[str, int]] = []

    def crear(**kw) -> SmtpFalso:
        s = SmtpFalso(**kw)
        creados.append(s)

        def abrir(ip: str, port: int, timeout: float) -> socket.socket:
            ips_conectadas.append((ip, port))
            sock = socket.socket()
            sock.settimeout(timeout)
            sock.connect(("127.0.0.1", s.port))
            return sock

        monkeypatch.setattr(smtp_seguro, "_abrir_socket", abrir)
        return s

    crear.ips = ips_conectadas  # type: ignore[attr-defined]
    yield crear
    for s in creados:
        s.cerrar()


def _datos(host: str = "smtp.ejemplo.com", port: int = 587, security: str = "starttls", **kw) -> prueba.DatosPrueba:
    base = dict(host=host, port=port, security=security, username="ventas@ejemplo.com",
                password="s3cr3t-Clave!", from_address="ventas@ejemplo.com")
    base.update(kw)
    return prueba.DatosPrueba(**base)


async def _probar(datos: prueba.DatosPrueba, destinatario: str = "dueno@negocio.co") -> prueba.ResultadoPrueba:
    return await prueba.probar_conexion(datos, tenant_id=TENANT, admin_id=ADMIN, destinatario=destinatario)


def _certificado(tmp_path):
    """Cert autofirmado para smtp.ejemplo.com con el CLI de openssl (el repo no trae trustme)."""
    import shutil
    import subprocess

    if shutil.which("openssl") is None:
        pytest.skip("openssl no disponible")
    key, crt = tmp_path / "k.pem", tmp_path / "c.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(crt),
         "-days", "2", "-subj", "/CN=smtp.ejemplo.com", "-addext", "subjectAltName=DNS:smtp.ejemplo.com"],
        check=True, capture_output=True,
    )
    srv = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv.load_cert_chain(str(crt), str(key))
    return srv, str(crt)


# --- flujo completo ---------------------------------------------------------------------------


async def test_exito_starttls_envia_solo_al_usuario_que_prueba(
    monkeypatch, rl_redis, smtp_falso_factory, tmp_path
) -> None:
    srv_ctx, crt = _certificado(tmp_path)
    cliente = ssl.create_default_context(cafile=crt)
    monkeypatch.setattr(smtp_seguro, "contexto_tls", lambda: cliente)
    _resolver(monkeypatch, IP_PUBLICA)
    s = smtp_falso_factory(starttls_ctx=srv_ctx)

    r = await _probar(_datos())

    assert (r.ok, r.codigo) == (True, "ok")
    assert smtp_falso_factory.ips == [(IP_PUBLICA, 587)]  # conectó a la IP validada, no al nombre
    (m,) = s.mensajes
    assert [t.lower() for t in m["to"]] == ["rcpt to:<dueno@negocio.co>"]
    assert m["auth"] == b"\x00ventas@ejemplo.com\x00s3cr3t-Clave!"
    assert b"Subject: Prueba de correo de SolversHub" in m["data"]


async def test_exito_ssl(monkeypatch, rl_redis, smtp_falso_factory, tmp_path) -> None:
    srv_ctx, crt = _certificado(tmp_path)
    monkeypatch.setattr(smtp_seguro, "contexto_tls", lambda: ssl.create_default_context(cafile=crt))
    _resolver(monkeypatch, IP_PUBLICA)
    s = smtp_falso_factory(ssl_ctx=srv_ctx)

    r = await _probar(_datos(port=465, security="ssl"))

    assert r.ok and len(s.mensajes) == 1


async def test_certificado_invalido_es_tls_fallo(monkeypatch, rl_redis, smtp_falso_factory, tmp_path) -> None:
    srv_ctx, _crt = _certificado(tmp_path)  # autofirmado: no está en el almacén de confianza
    _resolver(monkeypatch, IP_PUBLICA)
    s = smtp_falso_factory(starttls_ctx=srv_ctx)

    r = await _probar(_datos())

    assert (r.ok, r.codigo) == (False, "tls_fallo")
    assert s.mensajes == []


async def test_certificado_de_otro_nombre_es_tls_fallo(monkeypatch, rl_redis, smtp_falso_factory, tmp_path) -> None:
    srv_ctx, crt = _certificado(tmp_path)
    monkeypatch.setattr(smtp_seguro, "contexto_tls", lambda: ssl.create_default_context(cafile=crt))
    _resolver(monkeypatch, IP_PUBLICA)
    smtp_falso_factory(starttls_ctx=srv_ctx)

    r = await _probar(_datos(host="otro.ejemplo.com"))  # el cert es de smtp.ejemplo.com

    assert r.codigo == "tls_fallo"


async def test_servidor_sin_starttls_no_degrada(monkeypatch, rl_redis, smtp_falso_factory) -> None:
    _resolver(monkeypatch, IP_PUBLICA)
    s = smtp_falso_factory()  # no ofrece STARTTLS

    r = await _probar(_datos())

    assert r.codigo == "tls_fallo"
    assert s.mensajes == [] and not any(b"\x00" in m.get("auth", b"") for m in s.mensajes)


async def test_gmail_con_clave_normal_pide_contrasena_de_aplicacion(monkeypatch, rl_redis, smtp_falso_factory,
                                                                    tmp_path) -> None:
    srv_ctx, crt = _certificado(tmp_path)
    monkeypatch.setattr(smtp_seguro, "contexto_tls", lambda: ssl.create_default_context(cafile=crt))
    _resolver(monkeypatch, IP_PUBLICA)
    smtp_falso_factory(starttls_ctx=srv_ctx, rechaza_auth="534 5.7.9 Application-specific password required")

    # el certificado es de smtp.ejemplo.com: probamos con ese nombre y comprobamos la traducción aparte
    r = await _probar(_datos())
    assert r.codigo == "auth_invalida"
    assert prueba.traducir_error(smtplib.SMTPAuthenticationError(534, b"5.7.9 x"), "smtp.gmail.com") == (
        "auth_requiere_app_password"
    )
    assert "contraseña de aplicación" in prueba.MENSAJES["auth_requiere_app_password"]


async def test_remitente_rechazado(monkeypatch, rl_redis, smtp_falso_factory, tmp_path) -> None:
    srv_ctx, crt = _certificado(tmp_path)
    monkeypatch.setattr(smtp_seguro, "contexto_tls", lambda: ssl.create_default_context(cafile=crt))
    _resolver(monkeypatch, IP_PUBLICA)
    smtp_falso_factory(starttls_ctx=srv_ctx, rechaza_from=True)

    assert (await _probar(_datos())).codigo == "remitente_rechazado"


async def test_puerto_cerrado_es_puerto_bloqueado(monkeypatch, rl_redis) -> None:
    _resolver(monkeypatch, IP_PUBLICA)

    def rechazar(ip, port, timeout):
        raise ConnectionRefusedError

    monkeypatch.setattr(smtp_seguro, "_abrir_socket", rechazar)
    assert (await _probar(_datos())).codigo == "puerto_bloqueado"


async def test_host_que_no_existe(monkeypatch, rl_redis) -> None:
    def no_existe(*a, **k):
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", no_existe)
    assert (await _probar(_datos())).codigo == "host_no_resuelve"


async def test_reasignacion_de_dns_se_conecta_a_la_ip_validada(monkeypatch, rl_redis, smtp_falso_factory) -> None:
    """DNS devuelve una IP pública al validar y una privada después: no hay segunda resolución, así que
    el socket va a la IP validada; y si alguna respuesta ya es privada, ni se conecta."""
    respuestas = iter([[IP_PUBLICA], ["10.0.0.9"]])

    def cambia(host, port, *args, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in next(respuestas)]

    monkeypatch.setattr(socket, "getaddrinfo", cambia)
    smtp_falso_factory()
    await _probar(_datos())
    assert smtp_falso_factory.ips == [(IP_PUBLICA, 587)]

    _resolver(monkeypatch, IP_PUBLICA, "10.0.0.9")
    smtp_falso_factory.ips.clear()
    r = await _probar(_datos(username="otro@ejemplo.com"))
    assert r.codigo == "host_no_permitido" and smtp_falso_factory.ips == []


async def test_plazo_total_cierra_el_socket(monkeypatch, rl_redis, smtp_falso_factory) -> None:
    monkeypatch.setattr(prueba, "PLAZO_TOTAL_S", 0.5)
    _resolver(monkeypatch, IP_PUBLICA)
    smtp_falso_factory(silencio=True)  # acepta y no saluda

    r = await _probar(_datos())

    assert r.codigo == "tiempo_agotado"


async def test_ip_literal_y_puerto_se_rechazan_antes_de_conectar(monkeypatch, rl_redis, smtp_falso_factory) -> None:
    _resolver(monkeypatch, IP_PUBLICA)
    smtp_falso_factory()
    assert (await _probar(_datos(host="169.254.169.254"))).codigo == "host_no_permitido"
    assert (await _probar(_datos(port=6379))).codigo == "puerto_no_permitido"
    assert smtp_falso_factory.ips == []


async def test_datos_con_saltos_de_linea(monkeypatch, rl_redis) -> None:
    _resolver(monkeypatch, IP_PUBLICA)
    assert (await _probar(_datos(from_address="a@b.com\r\nBcc: x@y.com"))).codigo == "remitente_invalido"
    assert (await _probar(_datos(username="u\r\nMAIL"))).codigo == "remitente_invalido"
    assert (await _probar(_datos(password="x\r\ny"))).codigo == "auth_invalida"
    assert (await _probar(_datos(from_address="a@b.com, c@d.com"))).codigo == "remitente_invalido"


# --- límites ----------------------------------------------------------------------------------


async def test_limite_por_usuario_10_por_hora(monkeypatch, rl_redis, rl_clock) -> None:
    _resolver(monkeypatch, IP_PUBLICA)
    monkeypatch.setattr(smtp_seguro, "_abrir_socket", lambda *a: (_ for _ in ()).throw(ConnectionRefusedError()))
    for i in range(10):
        r = await _probar(_datos(host=f"smtp{i}.ejemplo.com", username=f"u{i}@x.com"))
        assert r.codigo == "puerto_bloqueado"
    r = await _probar(_datos(host="smtp99.ejemplo.com"))
    assert (r.codigo, r.espera_s) == ("demasiadas_pruebas", 3600)
    rl_clock.now += 3601
    assert (await _probar(_datos(host="smtp99.ejemplo.com"))).codigo == "puerto_bloqueado"


async def test_limite_por_host_y_usuario_smtp(monkeypatch, rl_redis) -> None:
    _resolver(monkeypatch, IP_PUBLICA)
    monkeypatch.setattr(smtp_seguro, "_abrir_socket", lambda *a: (_ for _ in ()).throw(ConnectionRefusedError()))
    for _ in range(5):
        assert (await _probar(_datos())).codigo == "puerto_bloqueado"
    assert (await _probar(_datos())).codigo == "demasiadas_pruebas"
    # otra cuenta SMTP del mismo host sí pasa
    assert (await _probar(_datos(username="otra@ejemplo.com"))).codigo == "puerto_bloqueado"


async def test_limite_global_por_host_entre_negocios(monkeypatch, rl_redis) -> None:
    _resolver(monkeypatch, IP_PUBLICA)
    monkeypatch.setattr(smtp_seguro, "_abrir_socket", lambda *a: (_ for _ in ()).throw(ConnectionRefusedError()))
    for i in range(20):
        r = await prueba.probar_conexion(
            _datos(username=f"u{i}@x.com"), tenant_id=uuid.uuid4(), admin_id=uuid.uuid4(), destinatario="a@b.co"
        )
        assert r.codigo == "puerto_bloqueado"
    r = await prueba.probar_conexion(
        _datos(username="nuevo@x.com"), tenant_id=uuid.uuid4(), admin_id=uuid.uuid4(), destinatario="a@b.co"
    )
    assert r.codigo == "demasiadas_pruebas"


async def test_las_claves_llevan_negocio_y_hashes_no_datos_en_claro(monkeypatch, rl_redis) -> None:
    _resolver(monkeypatch, IP_PUBLICA)
    monkeypatch.setattr(smtp_seguro, "_abrir_socket", lambda *a: (_ for _ in ()).throw(ConnectionRefusedError()))
    await _probar(_datos(username="secreto@ejemplo.com"))
    claves = rl_redis.keys()
    assert any(str(TENANT) in k and str(ADMIN) in k for k in claves)
    assert not any("secreto" in k or "smtp.ejemplo.com" in k for k in claves)
    # aislamiento: el límite de un negocio no cuenta contra otro
    otro = uuid.uuid4()
    for _ in range(10):
        await prueba.probar_conexion(_datos(), tenant_id=otro, admin_id=uuid.uuid4(), destinatario="a@b.co")
    assert (await _probar(_datos(host="smtp2.ejemplo.com"))).codigo == "puerto_bloqueado"


async def test_redis_caido_falla_cerrado_y_no_conecta(monkeypatch) -> None:
    _resolver(monkeypatch, IP_PUBLICA)
    conectado: list = []
    monkeypatch.setattr(smtp_seguro, "_abrir_socket", lambda *a: conectado.append(a))

    def caido():
        raise RedisConnectionError("down")

    monkeypatch.setattr(rate_limit, "get_redis", caido)
    r = await _probar(_datos())
    assert r.codigo == "demasiadas_pruebas" and conectado == []


async def test_una_prueba_a_la_vez_por_negocio(monkeypatch, rl_redis, smtp_falso_factory) -> None:
    _resolver(monkeypatch, IP_PUBLICA)
    monkeypatch.setattr(prueba, "PLAZO_TOTAL_S", 1.5)
    smtp_falso_factory(silencio=True)
    primera = asyncio.create_task(_probar(_datos()))
    await asyncio.sleep(0.3)
    segunda = await _probar(_datos(username="b@ejemplo.com"))
    assert segunda.codigo == "demasiadas_pruebas"
    assert (await primera).codigo == "tiempo_agotado"
    # el cupo se libera al terminar
    assert not any(k.startswith("smtp_test:slot") for k in rl_redis.keys())


# --- sin secretos -----------------------------------------------------------------------------


async def test_ni_la_contrasena_ni_el_usuario_llegan_a_los_logs(monkeypatch, rl_redis, caplog, capsys) -> None:
    _resolver(monkeypatch, IP_PUBLICA)

    def falla(ip, port, timeout):
        raise OSError("servidor dijo s3cr3t-Clave! ventas@ejemplo.com")

    monkeypatch.setattr(smtp_seguro, "_abrir_socket", falla)
    caplog.set_level("DEBUG")
    r = await _probar(_datos())
    salida = capsys.readouterr()
    todo = caplog.text + salida.out + salida.err + repr(r) + repr(_datos())
    assert "s3cr3t-Clave!" not in todo
    assert "ventas@ejemplo.com" not in todo
    assert "dijo" not in todo  # tampoco el texto crudo de la excepción


def test_mensajes_en_espanol_y_sin_texto_del_servidor() -> None:
    for codigo, texto in prueba.MENSAJES.items():
        assert texto and "smtplib" not in texto and "Traceback" not in texto, codigo
