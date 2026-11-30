"""Adaptador saliente de correo por SMTP (ADR-0071).

Solo salida: un correo que dispara el asistente (p. ej. la confirmación de una
cita) se modela como un `Message` del canal `email` y se envía por SMTP,
reutilizando la cola/reintentos/DLQ de `outbound_send`. El `Message` no tiene
columna de asunto: viaja como primera línea `Subject: …` del contenido y este
adaptador la separa del cuerpo.

Sin dependencias nuevas: usa `smtplib` de la stdlib en un hilo.
"""

from __future__ import annotations

import asyncio
from email.message import EmailMessage
from email.utils import getaddresses, make_msgid
from typing import Any

from core.gateway.channels.base import OutboundAdapter
from core.gateway.smtp_seguro import EHLO_NOMBRE, DestinoNoPermitido, abrir_cliente, validar_destino
from core.shared.logger import get_logger

log = get_logger(__name__)

SUBJECT_PREFIX = "Subject:"


def single_recipient(value: str) -> str | None:
    """Normaliza a UN solo email válido, o None.

    Rechaza listas (`a@x.com, b@y.com`), `;` y CR/LF: `smtplib.send_message`
    enviaría a TODAS las direcciones de los headers (abuso de la cuenta).
    """
    raw = (value or "").strip()
    if not raw or any(c in raw for c in "\r\n,;"):
        return None
    parsed = getaddresses([raw])
    if len(parsed) != 1:
        return None
    _name, addr = parsed[0]
    addr = (addr or "").strip()
    if not addr or "@" not in addr:
        return None
    return addr


def split_subject(text: str) -> tuple[str, str]:
    """Separa `"Subject: X\\n\\ncuerpo"` en (asunto, cuerpo)."""
    stripped = text.lstrip()
    if stripped[: len(SUBJECT_PREFIX)].lower() == SUBJECT_PREFIX.lower():
        first, _, rest = stripped.partition("\n")
        subject = first[len(SUBJECT_PREFIX):].strip()
        return subject or "(sin asunto)", rest.lstrip("\n")
    return "(sin asunto)", text


def _truthy(value: Any) -> bool:
    return str(value).strip().lower() in ("1", "true", "on", "yes")


def render_outbound_html(asunto: str, cuerpo: str) -> str | None:
    """Envuelve el texto que redactó el asistente en el diseño de correo de SolversHub.

    El HTML es solo presentación: si la plantilla fallara, se devuelve `None` y el
    correo sale en texto plano (nunca se pierde el envío por el diseño).
    """
    try:
        from core.gateway.email_templates import html_generico

        return html_generico(asunto=asunto, cuerpo=cuerpo)
    except Exception:  # el diseño nunca debe tumbar un envío
        log.warning("email_template_render_failed", exc_info=True)
        return None


def _send_sync(
    credentials: dict[str, Any],
    to_external_id: str,
    subject: str,
    body: str,
    html: str | None = None,
) -> str:
    host = str(credentials.get("host", "") or "")
    port = int(credentials.get("port", 587) or 587)
    username = str(credentials.get("username", "") or "")
    password = str(credentials.get("password", "") or "")
    from_address = str(credentials.get("from_address", "") or "") or username
    use_tls = _truthy(credentials.get("use_tls", "true"))
    if not host or not from_address:
        raise ValueError("Conexión de correo incompleta (falta host o remitente)")

    msg = EmailMessage()
    msg["From"] = from_address
    msg["To"] = to_external_id
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=EHLO_NOMBRE)
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")

    # Misma validación de destino que la prueba (HU-CONN-30): un host guardado que apunte a la red
    # interna no se alcanza, y se conecta a la IP ya validada (sin segunda resolución de DNS).
    try:
        destino = validar_destino(host, port)
    except DestinoNoPermitido as exc:
        raise ValueError(f"Destino de correo no permitido ({exc.codigo})") from None
    security = str(credentials.get("security", "") or "")
    if security not in ("ssl", "starttls"):
        # Conexiones viejas sin `security`: el 465 es SSL y el resto sigue `use_tls`.
        security = "ssl" if port == 465 else "starttls" if use_tls else "sin_cifrado"
    smtp = abrir_cliente(destino, security, timeout=30)
    try:
        if username:
            smtp.login(username, password)
        smtp.send_message(msg)
    finally:
        try:
            smtp.quit()
        except Exception:  # cerrar no puede cambiar el resultado del envío
            smtp.close()
    return str(msg["Message-ID"])


class EmailSmtpOutbound(OutboundAdapter):
    provider = "smtp"

    async def send_text(
        self, credentials: dict[str, Any], to_external_id: str, text: str
    ) -> str:
        subject, body = split_subject(text)
        html = render_outbound_html(subject, body)
        return await asyncio.to_thread(
            _send_sync, credentials, to_external_id, subject, body, html
        )

    async def send_text_with_html(
        self, credentials: dict[str, Any], to_external_id: str, text: str, html: str
    ) -> str:
        subject, body = split_subject(text)
        return await asyncio.to_thread(
            _send_sync, credentials, to_external_id, subject, body, html
        )

    async def send_image(
        self,
        credentials: dict[str, Any],
        to_external_id: str,
        image_url: str,
        caption: str = "",
    ) -> str:
        raise NotImplementedError("El canal de correo todavía no adjunta imágenes")
