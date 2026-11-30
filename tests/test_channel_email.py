"""Canal de correo saliente: asunto embebido y envío SMTP (ADR-0071)."""

from __future__ import annotations

from core.gateway.channels.email import _send_sync, single_recipient, split_subject
from core.gateway.channels.registry import outbound_adapter_for


def test_single_recipient_rechaza_listas_y_crlf():
    assert single_recipient("cliente@ejemplo.com") == "cliente@ejemplo.com"
    assert single_recipient("Nombre <cliente@ejemplo.com>") == "cliente@ejemplo.com"
    assert single_recipient("a@x.com, b@y.com") is None
    assert single_recipient("a@x.com\r\nBcc: b@y.com") is None
    assert single_recipient("no-es-email") is None
    assert single_recipient("") is None


def test_split_subject_con_y_sin_prefijo():
    assert split_subject("Subject: Hola\n\nCuerpo del correo") == ("Hola", "Cuerpo del correo")
    assert split_subject("sin asunto definido") == ("(sin asunto)", "sin asunto definido")


def test_registry_resuelve_el_adaptador_smtp():
    adapter = outbound_adapter_for("smtp")
    assert adapter.provider == "smtp"


_CRED = {
    "host": "smtp.ejemplo.com",
    "port": "587",
    "username": "u",
    "password": "p",
    "from_address": "negocio@ejemplo.com",
    "use_tls": "true",
}


def _parchea_envio(monkeypatch, calls: dict):
    from core.gateway.channels import email as mod
    from core.gateway.smtp_seguro import DestinoValidado

    class _FakeSMTP:
        def login(self, user, password):
            calls["login"] = (user, password)

        def send_message(self, msg):
            calls["subject"] = msg["Subject"]
            calls["to"] = msg["To"]
            calls["from"] = msg["From"]

        def quit(self):
            calls["quit"] = True

    def validar(host, port):
        calls["host"], calls["port"] = host, port
        return DestinoValidado(host=host, ip="93.184.216.34", port=port)

    def abrir(destino, security, *, timeout):
        calls["ip"], calls["security"] = destino.ip, security
        return _FakeSMTP()

    monkeypatch.setattr(mod, "validar_destino", validar)
    monkeypatch.setattr(mod, "abrir_cliente", abrir)


def test_send_sync_conecta_a_la_ip_validada_con_starttls_y_login(monkeypatch):
    calls: dict[str, object] = {}
    _parchea_envio(monkeypatch, calls)

    message_id = _send_sync(_CRED, "cliente@ejemplo.com", "Asunto", "Cuerpo")

    assert (calls["host"], calls["port"]) == ("smtp.ejemplo.com", 587)
    assert calls["ip"] == "93.184.216.34"
    assert calls["security"] == "starttls"
    assert calls["login"] == ("u", "p")
    assert calls["to"] == "cliente@ejemplo.com"
    assert calls["from"] == "negocio@ejemplo.com"
    assert calls["subject"] == "Asunto"
    assert calls["quit"] is True
    assert message_id.startswith("<")


def test_send_sync_seguridad_explicita_y_conexiones_viejas(monkeypatch):
    calls: dict[str, object] = {}
    _parchea_envio(monkeypatch, calls)

    _send_sync({**_CRED, "security": "ssl", "port": "465"}, "c@ejemplo.com", "A", "B")
    assert calls["security"] == "ssl"
    _send_sync({**_CRED, "port": "465"}, "c@ejemplo.com", "A", "B")  # vieja: el 465 implica ssl
    assert calls["security"] == "ssl"
    _send_sync({**_CRED, "use_tls": "false"}, "c@ejemplo.com", "A", "B")  # vieja sin cifrado: sigue enviando
    assert calls["security"] == "sin_cifrado"


def test_send_sync_rechaza_un_host_guardado_que_apunta_a_la_red_interna(monkeypatch):
    import socket

    import pytest

    from core.gateway.channels import email as mod

    llamadas: list = []
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda h, p, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.7", p))]
    )
    monkeypatch.setattr(mod, "abrir_cliente", lambda *a, **k: llamadas.append(a))
    for cred in ({**_CRED, "host": "interno.ejemplo.com"}, {**_CRED, "host": "169.254.169.254"}, {**_CRED, "port": "6379"}):
        with pytest.raises(ValueError, match="no permitido"):
            _send_sync(cred, "c@ejemplo.com", "A", "B")
    assert llamadas == []
