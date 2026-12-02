# Altas automáticas en revisión (runbook)

El alta automática de negocios (HU-SH-03, ADR-0121) deja en `revision` lo que no puede resolver sola.
Cada alta es una fila de `provisioning_requests` en el negocio vendedor (`solvershub`). Avisa por push a
los dueños del vendedor con dos títulos:

- **"Alta automática en revisión"**: no se creó el negocio, o se creó pero no se pudo invitar al dueño.
- **"Alta sin acceso enviado"**: el negocio está creado, pero el correo con el acceso no salió (sin SMTP).

Este runbook trata el alta automática. El negocio creado **a mano** desde Plataforma tiene su propio
correo de acceso y sus estados: ver § 10.

Los comandos se corren en el contenedor de la app o del worker (mismo entorno), con el **UUID** del
vendedor. Lo mismo se puede hacer desde el panel, en **Plataforma → Alta automática** (solo el master):
la cola de altas en revisión con aprobar y descartar, el interruptor y los documentos legales (HU-SH-07,
ADR-0125).

## 1. Ver las altas

```bash
agent-core tenant altas <uuid-del-vendedor>                 # las que están en revisión
agent-core tenant altas <uuid-del-vendedor> --estado todas  # todas, las más nuevas primero
```

Cada fila muestra la referencia (el número del pedido), el estado, los intentos, el negocio creado (si
lo hay) y el motivo. El detalle completo está en `provisioning_requests.detalle`: preset, entrega, pasos
y la huella del correo. Lo auditado está en `audit_log`, con actor `provisioning` y acciones
`aprovisionamiento_*` y `negocio_aprovisionado`.

## 2. Decidir según el motivo

| Motivo | Qué hacer |
|---|---|
| El pedido no trae un correo válido del dueño | Confirmar el correo con el cliente, corregir `datos_alta.email` del pedido y **reintentar** |
| El pedido todavía no es visible o no está pagado (3 intentos) | Revisar el pago del pedido; si se pagó, **reintentar** |
| Plan de la plataforma desconocido | Corregir el atributo `precio_de_plan` de la variante y **reintentar** |
| El vendedor no tiene una habilidad de pedidos que dé los datos del alta | Con la app corriendo, es que ningún agente activo del vendedor tiene instalada una habilidad que dé los datos del pedido (Suscripciones, para las altas de la landing): instalarla y **reintentar**. Si lo viste justo después de aprobar o reintentar **desde un script o un Python suelto**, no es un problema del vendedor: ver § 3.c |
| Ya hubo un alta para este cliente o este correo (un Free más) | Es el antiabuso: **descartar**. Si es legítimo, que compre un plan pago o crear el negocio a mano desde Plataforma |
| No se puede invitar a ese correo (master, permisos globales o cuenta desactivada) | **Descartar** y pedirle al cliente otro correo (un pedido nuevo) |
| El cliente del pedido no coincide con el de la suscripción | Posible manipulación: revisar la conversación y **descartar** |
| El correo del pedido no es el de la cuenta que esta alta ya había preparado | El correo se corrigió después de crear la cuenta del anterior: volver al correo original y **reintentar**, o **descartar** y crear el negocio a mano (ver § 5) |
| El slug ya es de otro negocio | No debería pasar (el slug lleva un sufijo propio): **descartar** y crear el negocio a mano |
| La suscripción se activó sin un pedido | Activación manual o un journey: **descartar** (o crear el negocio a mano) |
| El alta automática está pausada por el master | Se pausó por un ataque (§ 7). Revisar cada una: **aprobar** las legítimas y **descartar** el resto. Al reanudar, también se pueden **reintentar** |
| No hay aceptación registrada de términos, privacidad y DPA | Faltaban documentos publicados (§ 8) o el pedido se creó a mano. Si el cliente aceptó por otro medio (p. ej. por correo, guardado), **aprobar**; si no, pedirle que acepte en un pedido nuevo y **descartar** este |
| Un Free por persona: ese teléfono o documento ya tuvo un Free en los últimos 12 meses | Antiabuso: **descartar** y ofrecerle un plan pago. Si es legítimo (otra persona con el mismo teléfono de la empresa, por ejemplo), **aprobar** |
| Señal de riesgo: correo de un dominio desechable | Escribirle al cliente para que use un correo permanente (pedido nuevo) y **descartar**; si es legítimo, **aprobar** |
| Señal de riesgo: N pedidos de alta de la misma persona en 24 h | Revisar las altas de esa persona (`altas --estado todas`): si son pruebas o abuso, **descartar**; si es un cliente con varios negocios, **aprobar** |
| Señal de riesgo: datos inconsistentes (documento_invalido, telefono_invalido) | Confirmar los datos con el cliente en la conversación; si cuadran, **aprobar** |

El cliente ya recibió por WhatsApp el mismo aviso que en un alta normal ("el acceso llega a tu correo"), así
que conviene escribirle si el alta se descarta.

## 3. Reintentar

```bash
agent-core tenant reintentar-alta <uuid-del-vendedor> <referencia>
```

Vuelve a correr el alta desde el principio y retoma el mismo negocio, porque el id y el slug son
deterministas: no crea otro. El reintento queda en `audit_log` (`aprovisionamiento_reintentado`, actor
`cli`). Si el problema sigue, el alta vuelve a revisión con el motivo nuevo.

Si el negocio de esa alta se purgó, el reintento lo vuelve a crear con el mismo id. Antes de crearlo
borra el estado Redis que haya quedado con ese id (una purga cuya limpieza de Redis falló): no hace falta
correr `agent-core tenant purge-redis` primero. Si Redis no responde, el negocio no se crea y el alta
vuelve a revisión con el motivo «no se pudo limpiar el estado Redis previo del negocio». No reintentes
mientras la purga del negocio está corriendo: su limpieza de Redis podría borrar claves del negocio que el
reintento acaba de crear.

## 3.b Aprobar (HU-SH-07)

```bash
agent-core tenant aprobar-alta <uuid-del-vendedor> <referencia>
```

Una persona revisó el alta y la deja seguir: corre **sin** los controles de riesgo que la frenaron
(interruptor, aceptación, un Free por persona, señales, Free repetido, recompra). El motivo lista **todos**
los controles que fallaron: leerlo entero antes de aprobar. Las validaciones de datos (plan, correo, pedido
pagado, cliente, owner) siguen aplicando. Queda en `audit_log` (`aprovisionamiento_aprobado`) con quién
aprobó y por qué estaba en revisión.

- Solo se aprueba un alta en revisión **por un control de riesgo** (los motivos de la tabla que dicen
  **aprobar**). Una en revisión por un dato (correo, cliente, pago, plan) se corrige y se **reintenta**.
- Desde el panel, aprobar deja el alta `en_curso` y el worker la corre en segundos (evento
  `provisioning.alta_aprobada` del outbox, con sus reintentos). Desde la CLI, además corre en el acto.
- La aprobación es de un solo uso: si el alta vuelve a revisión por otro motivo, hay que aprobarla de
  nuevo. Reintentar la borra y vuelve a aplicar todos los controles: sirve después de corregir un dato.

## 3.c Aprobar o reintentar fuera de la app: cargar las habilidades primero

Los datos del alta (y por tanto el reintento y la aprobación con proceso inmediato) vienen de la **fuente de
datos que registra cada habilidad al arrancar** (por ejemplo, Suscripciones para las altas de la landing).
Los comandos `agent-core tenant aprobar-alta` y `reintentar-alta` la cargan (`ensure_process_activation`).
Un script que llame a `aprobar_y_procesar` o `reintentar_alta` directamente **no**, y el alta vuelve a
revisión con «el vendedor no tiene una habilidad de pedidos…», aunque el vendedor sí la tenga.

- **Qué hacer siempre:** usar los comandos de § 3, § 3.b y § 4, o el panel. Si hay que escribir un script,
  empezar con `await plugin_manager.ensure_process_activation()` (con `plugin_manager.scan()` solo no basta: no
  registra las fuentes).
- **Si ya pasó:** ese intento fallido deja el alta en revisión **por un dato** (ya no por riesgo), y `aprobar`
  responde «está en revisión por un dato…». Correr `agent-core tenant reintentar-alta` (vuelve a aplicar los
  controles de riesgo y la deja otra vez en revisión por riesgo) y después `agent-core tenant aprobar-alta`.
  Pasó en test con SUB-0017 (2026-12-01).
- **Un alta aprobada sin proceso inmediato** (desde el panel) la corre el worker, que sí tiene las
  habilidades cargadas.

## 4. Descartar

```bash
agent-core tenant descartar-alta <uuid-del-vendedor> <referencia> --motivo "pedido de prueba"
```

El alta queda `omitido` con el motivo (`aprovisionamiento_descartado` en `audit_log`). Un evento repetido
del mismo pedido no la reabre. Si ya se había creado un negocio, sigue existiendo: se suspende o se purga
desde Plataforma.

## 5. El dueño no puede usar el enlace (409)

El enlace solo define la contraseña de una cuenta **limpia**: sin contraseña, sin acceso a ningún
negocio y sin otras invitaciones pendientes. Si el correo ya tiene otra invitación pendiente (por
ejemplo, compró dos negocios con el mismo correo) o acceso a otro negocio, el canje responde 409
(`account_exists`). En ese caso, el dueño:

1. Entra con **"olvidé mi contraseña"** usando su correo: el código le llega ahí y define la contraseña.
2. Inicia sesión y **acepta en la app** cada invitación pendiente (una por negocio).

El enlace de la invitación ya no hace falta.

Si el alta queda en revisión con "el correo del pedido no es el de la cuenta que esta alta ya había
preparado", es que el correo se corrigió después de que el alta creó la cuenta del correo anterior. El
enlace no se manda al correo nuevo. Hay que decidir a mano: volver al correo original y **reintentar**,
o **descartar** el alta y crear el negocio desde Plataforma con el correo correcto (el dueño recibe allí
su propio enlace: § 10).

## 6. "Alta sin acceso enviado"

1. Configurar `SYSTEM_SMTP_*` (`docs/despliegue-coolify.md`).
2. El dueño entra con **"olvidé mi contraseña"** usando su correo: la cuenta se creó sin contraseña y el
   código de recuperación le sirve para definirla.
3. Después acepta la invitación en la app.

El enlace del alta deja de servir en cuanto la cuenta tiene contraseña.

Esto vale para el alta automática. Si el negocio lo creó una persona desde el panel y el correo no salió,
no hace falta la recuperación de contraseña: se usa **Reenviar acceso** (§ 10).

## 7. Interruptor: pausar el alta automática ante un ataque

```bash
agent-core tenant interruptor-altas <uuid-del-vendedor> --pausar --motivo "ráfaga de Free"
agent-core tenant interruptor-altas <uuid-del-vendedor>             # ver el estado
agent-core tenant interruptor-altas <uuid-del-vendedor> --reanudar
```

O desde **Plataforma → Alta automática**. Con el alta pausada, los pedidos y las suscripciones siguen
registrándose, pero cada alta nueva queda en revisión ("el alta automática está pausada por el master") con
un push al equipo: nada se pierde. Pausar y reanudar quedan en `audit_log` del vendedor. Para cortar además
los pedidos, se pausa el asistente del vendedor (kill-switch del negocio). Si el ataque viene de un mismo
número, el cupo `ALTA_PEDIDOS_POR_HORA` ya lo frena.

## 8. Documentos legales (términos, privacidad y DPA)

Se publican desde **Plataforma → Alta automática → Documentos legales**: tipo, versión y enlace `https`.
Una versión nueva rige desde que se publica y no reemplaza la historia: cada aceptación guarda la versión
que vio el comprador (`pedidos_de_alta.aceptacion`, y en el negocio creado,
`tenants.settings["alta"]["aceptacion"]`). Conviene que el enlace sea propio de esa versión (p. ej.
`/terminos/2026-10`), para que lo aceptado no cambie si se edita la página.

Mientras falte alguno de los tres, el asistente no pide la aceptación y **toda** alta va a revisión con "no hay
aceptación registrada". Los textos de hoy son preliminares: cuando lleguen los del abogado (HU-GTM-02), se
publica una versión nueva de cada uno, sin tocar código. Una versión publicada no se edita ni se borra (la
base lo impide): si tiene un error, se publica otra.

## 9. Requisitos del vendedor para el antiabuso

- `checkout_fields.plan` del vendedor (configuración de comercio) tiene que pedir `id_document` (por
  defecto lo pide) y conviene que pida `phone`: "un Free por persona" usa esos datos además del número de
  WhatsApp.
- Un Free descartado sigue contando 12 meses para esa persona. Si alguien legítimo queda bloqueado
  (`free_no_disponible` en el chat), crear el negocio a mano desde Plataforma (§ 10).

## 10. Negocio creado a mano desde Plataforma (ADR-0175)

Al crear un negocio con **Plataforma → Negocios → Nuevo negocio** (solo master y tester), el panel ya no
pide contraseña: pide el **Email del dueño** y a ese correo llega un **enlace de un solo uso** para
definir su contraseña y entrar. Es el mismo mecanismo de § 5 (vence a los 7 días; el enlace va en el
fragmento `#`, no en el servidor). El negocio se crea siempre; lo que cambia es el resultado del envío,
que el diálogo muestra al terminar:

| Estado | Qué significa | Qué hacer |
|---|---|---|
| `enviado` | El correo salió | Nada. Si el dueño no lo ve, que revise spam y, si hace falta, **Reenviar acceso** |
| `sin_smtp` | No hay `SYSTEM_SMTP_*` en este entorno | Configurarlo (`docs/despliegue-coolify.md`) y usar **Reenviar acceso** |
| `fallido` | El SMTP falló o tardó más de 10 s | **Reenviar acceso**. El correo pudo haber salido: el reenvío manda el mismo enlace |
| `ya_emitida` | Ya había un acceso pendiente (doble envío del formulario); no se mandó otro correo | Si el dueño no recibió nada, **Reenviar acceso** |
| `ya_es_miembro` | Esa cuenta ya es del negocio | Nada |

- **Reenviar acceso:** en **Acciones** del negocio, sección «Acceso del dueño» (negocio activo). Es
  `POST /admin/platform/tenants/{id}/owner-invitation/resend`. Reusa el enlace vigente; si venció, lo
  renueva. Solo actúa sobre la invitación `owner` pendiente de ese negocio y escribe al correo de esa
  invitación (no se puede cambiar el destinatario). Un correo que no salió se muestra como error, no
  como éxito.
- **Si el correo ya tenía cuenta** (con contraseña o con acceso a otro negocio), no se manda enlace: el
  correo lo invita a **aceptar la invitación en el panel**, y no queda vinculado hasta que acepte
  (antes el master la dejaba vinculada al instante).
- **Errores al crear:** 409 `owner_email_rejected` (el correo es de un master, de un tester, de una cuenta
  con permisos globales o de una cuenta desactivada: no se crea nada; usar otro correo, y para sí mismo
  invitarse desde Colaboradores), 400 `invalid_owner_email`, 409 `slug_en_uso` (otro negocio tomó el slug
  a la vez), 400 `admin_password_no_soportado` (un panel viejo que aún manda contraseña: desplegar
  backend y panel juntos). Al reenviar: 404 `tenant_no_encontrado`, 409 `tenant_inactivo` y 409
  `sin_invitacion_pendiente` (el dueño ya entró o no hay acceso emitido).
- **Si el enlace ya no sirve** (409 `account_exists` al canjear): § 5, "olvidé mi contraseña" y aceptar
  en la app.
- **Producción:** `PANEL_BASE_URL` tiene que apuntar al panel. Si falta, el enlace sale con el host de
  la API y no abre.
- **Límite conocido:** un tester puede reenviar el acceso de cualquier negocio, y no hay enfriamiento
  entre reenvíos (ADR-0175, «Consecuencias»). No lo reenvíes en ráfaga.
- **Auditoría y logs:** acción `tenant.owner_access` en `audit_log` del negocio y eventos
  `tenant_owner_access_*` con el correo enmascarado; ninguno lleva el enlace ni el token.

## 11. Altas de la landing: pruebas repetidas y referido

Las altas directas desde la landing (HU-UX-06, `origen = landing`) entran por el mismo control de riesgo:
varias pruebas de la misma persona (mismo teléfono o cliente) en 24 h suman «N pedidos de alta de la misma
persona» y las siguientes quedan en revisión aunque el pago se haya aprobado. Es lo esperado, no un fallo.

- **Probando:** usar un correo y un WhatsApp distintos en cada intento, o **aprobar** las repetidas desde
  Plataforma → Alta automática. Las pruebas que no se van a usar: **descartar** el alta y, como el pago ya se
  aprobó, **cancelar la suscripción** (descartar el alta no la cancela ni reembolsa; si se deja activa, cobra en
  el próximo ciclo). Desde Suscripciones del vendedor o `SubscriptionCapabilityImpl.cancel` con el
  `plugin_manager` activado (§ 3.c).
- **Referido (HU-REF-18):** si el formulario traía un código válido, la atribución (`origen = formulario`)
  queda registrada **al confirmar el correo**, aunque el alta pase a revisión. El referido nace
  (`via = landing`, `en_espera`) cuando el negocio se crea, es decir, **al aprobar** el alta. Descartar el alta
  deja la atribución `vigente` hasta que vence (`vigencia_atribucion_dias`) o un código nuevo la reemplace;
  no genera crédito.
- **Con tu propio código no hay referido:** el código del propio vendedor (SolversHub) o uno inventado da
  `invalido` al confirmar y el alta sigue igual, sin mensaje de «código aplicado».
