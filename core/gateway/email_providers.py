"""Catálogo de proveedores SMTP (HU-CONN-29, ADR-0217).

Fuente única de host, puerto, seguridad y guía de cada proveedor de correo. El panel
no repite estos datos: los lee de `GET /api/v1/admin/connections/email-providers`.
Los textos de la guía son **datos del catálogo** (en español), no código del panel.

Es público y de solo lectura: no lleva credenciales ni datos de ningún negocio.

También resuelve la **seguridad efectiva** de una conexión `email_smtp` (`ssl` |
`starttls` | `none`): lee `security` y, en conexiones viejas que solo tienen `use_tls`,
la deriva del puerto (465 → `ssl`; los demás → `starttls` si `use_tls` era verdadero).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

Seguridad = Literal["ssl", "starttls"]
SEGURIDADES: tuple[str, ...] = ("ssl", "starttls")

# Resultado de `seguridad_efectiva`: `none` solo existe en conexiones viejas.
SinCifrado = Literal["none"]


@dataclass(frozen=True)
class Paso:
    texto: str
    # Enlace oficial para hacer el paso; se abre en pestaña nueva.
    enlace: str | None = None


@dataclass(frozen=True)
class ProveedorSmtp:
    id: str
    nombre: str
    # Vacíos en «Otro»: el dueño los llena a mano.
    host: str
    port: int | None
    security: Seguridad | None
    # Qué va en el campo «usuario» y en el de «contraseña», en lenguaje del dueño.
    usuario: str
    contrasena: str
    pasos: tuple[Paso, ...]
    # Valor literal del usuario cuando no es la cuenta del dueño (`apikey`, `resend`).
    usuario_literal: str | None = None
    aviso: str = ""
    # False: el proveedor solo deja enviar desde una dirección o dominio verificado.
    remitente_libre: bool = False
    # True: el servidor depende de la cuenta del dueño (región, dominio) y puede cambiarse.
    host_editable: bool = False
    docs_url: str = ""
    # Fecha (AAAA-MM-DD) de la última revisión de la guía contra la documentación oficial.
    revisado_el: str = ""


_REVISADO = "2026-11-29"

PROVEEDORES_SMTP: tuple[ProveedorSmtp, ...] = (
    ProveedorSmtp(
        id="gmail",
        nombre="Gmail",
        host="smtp.gmail.com",
        port=465,
        security="ssl",
        usuario="Tu correo de Gmail completo (tunombre@gmail.com).",
        contrasena="Una contraseña de aplicación de 16 letras, no la contraseña de tu cuenta.",
        pasos=(
            Paso(
                "Activa la verificación en dos pasos de tu cuenta de Google.",
                "https://myaccount.google.com/signinoptions/two-step-verification",
            ),
            Paso(
                "Crea una contraseña de aplicación con el nombre «SolversHub» y cópiala.",
                "https://myaccount.google.com/apppasswords",
            ),
            Paso("Pégala aquí como contraseña; tu usuario es tu correo completo."),
        ),
        aviso=(
            "Gmail no acepta la contraseña normal: exige verificación en dos pasos y una "
            "contraseña de aplicación. Los correos salen siempre con la dirección de la cuenta."
        ),
        docs_url="https://support.google.com/mail/answer/7126229",
        revisado_el=_REVISADO,
    ),
    ProveedorSmtp(
        id="outlook_m365",
        nombre="Outlook y Microsoft 365",
        host="smtp.office365.com",
        port=587,
        security="starttls",
        usuario="Tu correo completo (tunombre@tuempresa.com u @outlook.com).",
        contrasena=(
            "La contraseña de tu cuenta, o una contraseña de aplicación si tienes "
            "verificación en dos pasos."
        ),
        pasos=(
            Paso(
                "Si usas Microsoft 365, pide al administrador de tu dominio que active "
                "«SMTP autenticado» para tu buzón.",
                "https://learn.microsoft.com/exchange/clients-and-mobile-in-exchange-online/authenticated-client-smtp-submission",
            ),
            Paso(
                "Si tienes verificación en dos pasos, crea una contraseña de aplicación.",
                "https://account.microsoft.com/security",
            ),
            Paso(
                "Si tu cuenta es personal (@outlook.com, @hotmail.com), cambia el servidor "
                "a smtp-mail.outlook.com."
            ),
        ),
        aviso=(
            "Microsoft 365 suele traer el SMTP autenticado desactivado y Microsoft está "
            "retirando el acceso con contraseña simple: si la prueba falla, habla con el "
            "administrador de tu dominio."
        ),
        host_editable=True,
        docs_url=(
            "https://learn.microsoft.com/exchange/clients-and-mobile-in-exchange-online/"
            "authenticated-client-smtp-submission"
        ),
        revisado_el=_REVISADO,
    ),
    ProveedorSmtp(
        id="zoho",
        nombre="Zoho Mail",
        host="smtp.zoho.com",
        port=465,
        security="ssl",
        usuario="Tu correo completo de Zoho (tunombre@tudominio.com).",
        contrasena="La contraseña de tu cuenta, o una contraseña de aplicación si tienes verificación en dos pasos.",
        pasos=(
            Paso(
                "En Zoho Mail, entra a Configuración → Cuenta de correo y activa el acceso SMTP.",
                "https://mail.zoho.com/zm/#settings/all/mailaccounts",
            ),
            Paso(
                "Si tienes verificación en dos pasos, crea una contraseña de aplicación.",
                "https://accounts.zoho.com/home#security/app_password",
            ),
            Paso(
                "Si tu cuenta está en Europa o India, cambia el servidor a smtp.zoho.eu o smtp.zoho.in."
            ),
        ),
        aviso="Zoho tiene un servidor por región: si tu cuenta no es de EE. UU., ajusta el servidor.",
        host_editable=True,
        docs_url="https://www.zoho.com/mail/help/zoho-smtp.html",
        revisado_el=_REVISADO,
    ),
    ProveedorSmtp(
        id="yahoo",
        nombre="Yahoo Mail",
        host="smtp.mail.yahoo.com",
        port=465,
        security="ssl",
        usuario="Tu correo de Yahoo completo (tunombre@yahoo.com).",
        contrasena="Una contraseña de aplicación, no la contraseña de tu cuenta.",
        pasos=(
            Paso(
                "Entra a la seguridad de tu cuenta de Yahoo y genera una contraseña de aplicación.",
                "https://login.yahoo.com/account/security",
            ),
            Paso("Pégala aquí como contraseña; tu usuario es tu correo completo."),
        ),
        aviso="Yahoo exige una contraseña de aplicación para enviar desde programas externos.",
        docs_url="https://help.yahoo.com/kb/SLN4075.html",
        revisado_el=_REVISADO,
    ),
    ProveedorSmtp(
        id="hostinger_cpanel",
        nombre="Hostinger y cPanel",
        host="smtp.hostinger.com",
        port=465,
        security="ssl",
        usuario="La dirección del buzón completa (contacto@tudominio.com).",
        contrasena="La contraseña de ese buzón, la que creaste en el panel de tu hosting.",
        pasos=(
            Paso(
                "Crea el buzón de correo en el panel de tu hosting si aún no existe.",
                "https://support.hostinger.com/es/articles/1583229-como-crear-una-cuenta-de-correo-electronico",
            ),
            Paso(
                "En Hostinger el servidor es smtp.hostinger.com. En cPanel es mail.tudominio.com: "
                "cámbialo en «Ajustes avanzados»."
            ),
            Paso("Usa la dirección completa del buzón como usuario y su contraseña."),
        ),
        aviso=(
            "En cPanel, el servidor, el puerto y la seguridad aparecen en «Configurar cliente "
            "de correo» del buzón. Sirven los mismos datos que usas en el celular."
        ),
        host_editable=True,
        docs_url="https://support.hostinger.com/es/articles/1583396-cual-es-la-configuracion-smtp-pop-e-imap",
        revisado_el=_REVISADO,
    ),
    ProveedorSmtp(
        id="brevo",
        nombre="Brevo",
        host="smtp-relay.brevo.com",
        port=587,
        security="starttls",
        usuario="El «Inicio de sesión SMTP» que Brevo muestra en SMTP y API.",
        contrasena="Una clave SMTP de Brevo, no la contraseña de tu cuenta.",
        pasos=(
            Paso(
                "En Brevo entra a SMTP y API → SMTP y crea una clave SMTP.",
                "https://app.brevo.com/settings/keys/smtp",
            ),
            Paso(
                "Verifica el remitente o el dominio desde el que enviarás.",
                "https://app.brevo.com/senders/list",
            ),
            Paso("Copia el inicio de sesión SMTP como usuario y la clave como contraseña."),
        ),
        aviso="Brevo solo envía desde un remitente o dominio verificado.",
        docs_url="https://help.brevo.com/hc/es/articles/7959631848850",
        revisado_el=_REVISADO,
    ),
    ProveedorSmtp(
        id="sendgrid",
        nombre="SendGrid",
        host="smtp.sendgrid.net",
        port=587,
        security="starttls",
        usuario="La palabra apikey, tal cual.",
        contrasena="Una clave API de SendGrid con permiso de enviar correo (Mail Send).",
        usuario_literal="apikey",
        pasos=(
            Paso(
                "En SendGrid crea una clave API con permiso «Mail Send».",
                "https://app.sendgrid.com/settings/api_keys",
            ),
            Paso(
                "Verifica el remitente o el dominio desde el que enviarás.",
                "https://app.sendgrid.com/settings/sender_auth",
            ),
            Paso("Usa apikey como usuario y la clave API como contraseña."),
        ),
        aviso="SendGrid solo envía desde un remitente o dominio verificado.",
        docs_url="https://www.twilio.com/docs/sendgrid/for-developers/sending-email/integrating-with-the-smtp-api",
        revisado_el=_REVISADO,
    ),
    ProveedorSmtp(
        id="mailgun",
        nombre="Mailgun",
        host="smtp.mailgun.org",
        port=587,
        security="starttls",
        usuario="El usuario SMTP de tu dominio en Mailgun (postmaster@mg.tudominio.com).",
        contrasena="La contraseña SMTP de ese usuario.",
        pasos=(
            Paso(
                "En Mailgun agrega y verifica tu dominio de envío.",
                "https://app.mailgun.com/mg/sending/new-domain",
            ),
            Paso("En el dominio, entra a Credenciales SMTP y crea o restablece la contraseña."),
            Paso("Si tu cuenta es de la región de Europa, cambia el servidor a smtp.eu.mailgun.org."),
        ),
        aviso="Mailgun envía solo desde un dominio verificado en tu cuenta.",
        host_editable=True,
        docs_url="https://documentation.mailgun.com/docs/mailgun/user-manual/sending-messages/send-smtp",
        revisado_el=_REVISADO,
    ),
    ProveedorSmtp(
        id="amazon_ses",
        nombre="Amazon SES",
        host="email-smtp.us-east-1.amazonaws.com",
        port=587,
        security="starttls",
        usuario="El nombre de usuario SMTP que genera SES (no es tu usuario de AWS).",
        contrasena="La contraseña SMTP que genera SES junto con ese usuario.",
        pasos=(
            Paso(
                "En SES verifica el dominio o la dirección desde la que enviarás.",
                "https://console.aws.amazon.com/ses/home#/identities",
            ),
            Paso(
                "Entra a Configuración SMTP y crea las credenciales SMTP.",
                "https://console.aws.amazon.com/ses/home#/smtp",
            ),
            Paso("Cambia el servidor si tu región no es us-east-1 (email-smtp.<región>.amazonaws.com)."),
        ),
        aviso=(
            "Una cuenta nueva de SES está en modo de pruebas y solo envía a direcciones "
            "verificadas: pide la salida del modo de pruebas a AWS."
        ),
        host_editable=True,
        docs_url="https://docs.aws.amazon.com/ses/latest/dg/send-email-smtp.html",
        revisado_el=_REVISADO,
    ),
    ProveedorSmtp(
        id="resend",
        nombre="Resend",
        host="smtp.resend.com",
        port=465,
        security="ssl",
        usuario="La palabra resend, tal cual.",
        contrasena="Una clave API de Resend (empieza con re_).",
        usuario_literal="resend",
        pasos=(
            Paso(
                "En Resend agrega y verifica tu dominio de envío.",
                "https://resend.com/domains",
            ),
            Paso(
                "Crea una clave API con permiso de envío.",
                "https://resend.com/api-keys",
            ),
            Paso("Usa resend como usuario y la clave API como contraseña."),
        ),
        aviso="Resend envía solo desde un dominio verificado en tu cuenta.",
        docs_url="https://resend.com/docs/send-with-smtp",
        revisado_el=_REVISADO,
    ),
    ProveedorSmtp(
        id="otro",
        nombre="Otro",
        host="",
        port=None,
        security=None,
        usuario="El usuario que te dio tu proveedor de correo (casi siempre tu correo completo).",
        contrasena="La contraseña de ese usuario o la clave que te dieron para enviar.",
        pasos=(
            Paso(
                "Pide a tu hosting o proveedor de correo los datos de salida (SMTP): servidor, "
                "puerto y si usa SSL o STARTTLS."
            ),
            Paso("Escribe el servidor y el puerto; elige la seguridad que te indicaron."),
            Paso("Usa el usuario y la contraseña de ese buzón."),
        ),
        aviso=(
            "Casi siempre el puerto 465 usa SSL y el 587 usa STARTTLS. No se envían correos "
            "sin cifrado."
        ),
        remitente_libre=False,
        host_editable=True,
        revisado_el=_REVISADO,
    ),
)

_POR_ID: dict[str, ProveedorSmtp] = {p.id: p for p in PROVEEDORES_SMTP}


def get_proveedor(provider_id: str) -> ProveedorSmtp | None:
    return _POR_ID.get(provider_id)


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on", "si", "sí")
    return bool(value)


def _port(credentials: dict[str, Any]) -> int:
    try:
        return int(credentials.get("port") or 587)
    except (TypeError, ValueError):
        return 587


def seguridad_efectiva(credentials: dict[str, Any]) -> Seguridad | SinCifrado:
    """Seguridad con la que se conecta una conexión `email_smtp`.

    `security` manda. Sin ella (conexión vieja) se deriva de `use_tls` y del puerto:
    465 → `ssl` (como antes); los demás → `starttls` si `use_tls` era verdadero (o faltaba)
    y `none` si estaba apagado.
    """
    explicita = str(credentials.get("security") or "").strip().lower()
    if explicita in SEGURIDADES:
        return explicita  # type: ignore[return-value]
    if _port(credentials) == 465:
        return "ssl"
    return "starttls" if _truthy(credentials.get("use_tls", "true")) else "none"


def resolver_seguridad_al_guardar(
    values: dict[str, Any], previous: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Fija `security` de una alta o edición de `email_smtp`; rechaza el cifrado ausente.

    - `security` válida: se respeta (y `use_tls` queda en verdadero, ya no decide nada).
    - Sin `security`: se deriva como en `seguridad_efectiva` sobre lo que llega más lo
      guardado, de modo que un cliente del esquema viejo (solo `use_tls`) sigue funcionando.
    - Si el resultado sería «sin cifrado», lanza `ValueError` con el mensaje para el usuario.
    """
    out = dict(values)
    cruda = str(out.get("security") or "").strip().lower()
    if cruda and cruda not in SEGURIDADES:
        raise ValueError("La seguridad debe ser SSL o STARTTLS.")
    if not cruda:
        base = {**(previous or {}), **{k: v for k, v in out.items() if v not in (None, "")}}
        # Editar una conexión vieja sin cifrado no la deja así: hay que elegir la seguridad.
        cruda = seguridad_efectiva(base)
        if cruda == "none":
            raise ValueError(
                "El correo debe enviarse con una conexión cifrada: elige SSL (puerto 465) "
                "o STARTTLS (puerto 587)."
            )
    out["security"] = cruda
    out["use_tls"] = True
    return out


def aviso_de_conexion(credentials: dict[str, Any]) -> str | None:
    """Aviso para la ficha de una conexión vieja que envía sin cifrar (no se bloquea)."""
    if seguridad_efectiva(credentials) == "none":
        return (
            "Esta conexión envía los correos sin cifrar, y la contraseña viaja en claro. "
            "Edítala y elige SSL o STARTTLS."
        )
    return None
