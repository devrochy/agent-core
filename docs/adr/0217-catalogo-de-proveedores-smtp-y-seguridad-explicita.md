# ADR-0217 — Catálogo de proveedores SMTP y seguridad explícita del correo

- **Estado:** aceptado (2026-11-29) para lo que toca a HU-CONN-29 (catálogo y `security`). La prueba de conexión (HU-CONN-30) y el respaldo con el correo de la plataforma (HU-CONN-32) del borrador de SPEC-56 siguen sin decidir y tendrán su propio ADR cuando se implementen.
- **Fecha:** 2026-11-29
- **Contexto:** D-84, SPEC-56 (`solvershub-docs`), HU-CONN-29. El borrador de SPEC-56 lo numeraba 0215; ese número lo tomó la alta pública desde la landing (PR #973), así que este es el 0217 y el 0216 queda reservado para la cita pendiente de confirmación.
- **Usa:** ADR-0069 (catálogo de tipos de conexión), ADR-0071 (correo saliente por SMTP) y el cifrado de credenciales por conexión (`core/shared/crypto.py`).
- **No cambia:** `channel_connections`, el cifrado, los contratos de `@agentcore/contracts` (invariante 4), `queue_outbound_email`, la tool `send_email` ni `setup_kind` de `email_smtp` (sigue `manual`).

## Contexto

1. El formulario de `email_smtp` (`_EMAIL_SCHEMA`) pedía host, puerto, usuario, contraseña, remitente y `use_tls` sin ninguna ayuda: un dueño sin conocimientos técnicos no lo completa.
2. `use_tls` es ambiguo y puede ser inseguro. El adaptador usaba `SMTP_SSL` solo en el puerto 465 y en los demás hacía `starttls` únicamente con `use_tls` verdadero: con `use_tls` apagado en 587 la contraseña viaja en claro.
3. Host, puerto y guía de cada proveedor no existían en ningún lado; el asistente del panel (HU-CONN-31) necesita una fuente única para no repetirlos.

## Decisión

### 1. Catálogo único en el backend

`core/gateway/email_providers.py` define `PROVEEDORES_SMTP`, una tupla inmutable de `ProveedorSmtp` (dataclass congelado): `id`, `nombre`, `host`, `port`, `security`, qué va en el usuario y en la contraseña, `usuario_literal` (`apikey`, `resend`), `pasos` con enlaces oficiales, `aviso`, `remitente_libre`, `host_editable`, `docs_url` y `revisado_el`. Proveedores: Gmail, Outlook y Microsoft 365, Zoho, Yahoo, Hostinger y cPanel, Brevo, SendGrid, Mailgun, Amazon SES, Resend y «Otro» (host, puerto y seguridad vacíos).

Se sirve por `GET /api/v1/admin/connections/email-providers` (permiso `connections` de lectura, el mismo que `/catalog`). Es igual para todos los negocios y no lleva credenciales ni datos de ninguno. Los textos de la guía son datos del catálogo, no código del panel. (El borrador escribía `/api/v1/connections/...`; el router real cuelga de `/admin/connections`.)

### 2. `security` explícito (se conserva)

El esquema de `email_smtp` suma `security` (`ssl` | `starttls`), obligatorio. **Se conserva** y no se deriva solo del puerto: Amazon SES y Resend ofrecen SSL fuera del 465 (2465), y un puerto no basta para saber cómo abrir el socket.

- `use_tls` queda en el esquema como campo `oculto` y solo para **leer** conexiones viejas.
- `seguridad_efectiva(credenciales)`: `security` manda; sin ella, el puerto 465 implica `ssl`, y los demás `starttls` si `use_tls` era verdadero o faltaba, y `none` si estaba apagado.
- `EmailSmtpOutbound` conecta según `seguridad_efectiva`. Una conexión vieja sin cifrado **sigue enviando** (no se rompe un negocio en producción).
- Al guardar (`POST /manual`), `resolver_seguridad_al_guardar` fija `security`: respeta la enviada, o la deriva como arriba para clientes del esquema viejo. Si el resultado sería «sin cifrado» (alta nueva con `use_tls` apagado, o edición de una conexión vieja sin cifrar sin elegir seguridad) responde 400 con `email_sin_cifrado` y un mensaje claro. Al guardar queda `use_tls = true` para que ninguna lectura vieja contradiga a `security`.
- La ficha (`GET /{id}/credentials`) trae `avisos` con una advertencia cuando la conexión envía sin cifrar.
- No hay migración de datos: las credenciales viven cifradas en `channel_connections.credentials_encrypted`.

## Alternativas descartadas

| Opción | Por qué no |
|---|---|
| Derivar siempre la seguridad del puerto y quitar `security` | SES y Resend usan SSL en 2465; el puerto no basta |
| Migrar las conexiones viejas a `security` | Hay que descifrar y reescribir credenciales de todos los negocios sin necesidad: la lectura con respaldo en `use_tls` cubre el caso |
| Bloquear el envío de las conexiones viejas sin cifrar | Rompe correos de negocios en producción; se avisa y se corrige al editar |
| Guardar el catálogo en base de datos | Es contenido versionado con el código y revisado en PR; mismo criterio que `connection_types.py` |

## Consecuencias

- **Positivas:** el panel puede mostrar un asistente sin repetir datos técnicos; las altas nuevas nunca envían la contraseña en claro; el catálogo es verificable por tests (campos completos, puerto válido, coherencia puerto/seguridad).
- **Negativas:** las guías envejecen: cada proveedor lleva `revisado_el` y enlaces oficiales; Microsoft 365 puede tener SMTP autenticado desactivado por el administrador y está retirando la contraseña simple, y el catálogo lo advierte.
- **Fuera de alcance:** el adaptador sigue sin verificar el certificado en `SMTP_SSL` (comportamiento previo); la validación de host y puertos permitidos llega con la prueba de conexión (HU-CONN-30).
