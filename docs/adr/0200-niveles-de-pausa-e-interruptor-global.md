# ADR-0200 — Niveles de pausa e interruptor global

- **Estado:** propuesto
- **Fecha:** 2026-11-16
- **Contexto:** HU-ARCH-37 y HU-ARCH-38 (SPEC-01, piso de control). D-76 (docs): D-SPEC-01-4 y D-SPEC-01-5, opción A, y las decisiones del dueño del 2026-11-16.
- **Enmienda:** ADR-0183 (un cron programado que escribe a clientes no corre con el interruptor global).
- **Usa:** ADR-0122 (pausa de la conexión), ADR-0107 (outbox), ADR-0188 (observabilidad).

## Contexto

Había pausa por negocio (`app_settings.bot_paused`), cliente y conversación, que solo frenaban el turno. Lo proactivo (seguimientos, recordatorios, avisos de cobro, envíos a segmento) seguía saliendo. Tampoco existía un nivel global: el comentario de `core/db/models.py` lo anunciaba en «Redis/env» y nunca se construyó. Ante un modelo que responde mal o una inyección en curso, había que pausar negocio por negocio.

## Decisión

**Hay seis niveles de pausa. Cada uno se lee en caliente, sin publicar una release ni desplegar. Lo automático hacia el cliente se frena en un solo guardián; lo que escribe una persona sigue saliendo, salvo con la conexión pausada.**

1. **Niveles y precedencia** (el primero que aplica decide el motivo):

   | Nivel | Dónde vive | Frena | Motivo |
   |---|---|---|---|
   | Global | `platform_kill_switch` (tabla de sistema, una fila) | turnos y todo lo automático de todos los negocios | `kill_switch` |
   | Conexión | ADR-0122 | también a las personas (no hay por dónde enviar) | el de ADR-0122 |
   | Negocio | `app_settings.bot_paused` | turnos y todo lo automático del negocio | `negocio_pausado` |
   | Cliente | `customers.bot_paused` | turnos y lo automático hacia ese cliente | `cliente_pausado` |
   | Conversación | `conversations.bot_paused` | turnos de esa conversación (la enciende el escalamiento) | `kill_switch` en `core_decisions` |
   | Agente | columna del agente (HU-ARCH-38, segunda parte) | turnos de ese especialista, que pasan al agente por defecto | `default_agent_paused` si no hay a quién pasarlos (enmienda 2026-12-19; antes `kill_switch`) |

   En la entrada del turno el global va primero de todo; después la conexión, como ya hacía `politicas_de_entrada`.

2. **Guardián único de lo automático** (`core/gateway/pausa_automatica.py`, HU-ARCH-37). Lo llaman el sender (texto, voz, plantilla e interactivo, antes del canal de prueba), el worker para lo ya encolado (`PausaAutomaticaError`, sin reintentos ni escalamiento), los avisos por evento (resultado propio, sin `NoticeNotSentError`), `egress` (no escala una respuesta frenada), el correo, las opciones y los envíos a segmento. «Automático» es todo lo que no tiene `sender_type="human"`, más los envíos a segmento, que se reconocen por su `client_message_id`. Lo frenado queda `failed` con el motivo y **no se reenvía al reactivar**. No mira `conversations.bot_paused`: el escalamiento la enciende justo antes de mandar su aviso.

3. **Interruptor global.**
   - Lo escribe solo `core/admin/kill_switch_service.py`, desde la ruta `PUT /api/v1/admin/platform/kill-switch` (solo `es_master`; un no master recibe 403 y queda una fila `denied` en el historial) y la CLI `agent-core admin kill-switch`. Activarlo exige un motivo. Cada cambio queda en `platform_kill_switch_events` (solo inserciones), con alerta a Slack y la métrica `agentcore_kill_switch_changes_total`.
   - Lo lee `core/shared/kill_switch.py` con caché por proceso de 5 s: frena en ≤ 5 s sin desplegar. **Falla cerrado**: si no se puede leer, se trata como activo, con evento de error, métrica y alerta. Por eso la migración siembra la fila apagada.
   - Lo que hace con cada camino: la entrada y el preámbulo del loop cierran el turno en silencio con `kill_switch` (el mensaje queda en la bandeja); el consumer no gasta en descargar ni transcribir; el guardián frena lo automático.
   - **Crons** (enmienda a ADR-0183): `CronMeta.writes_to_customers` marca los que escriben a clientes (seguimientos de leads y cotizaciones, recordatorios de cita, avisos de cobro; todo cron así es `sensitive`). Con el interruptor activo no corren programados (`skipped`, `kill_switch`). Los que solo escriben datos (cargos, mora, cierre, renovación) siguen. **A mano sí corren** (decisión del dueño), pero lo que intenten enviar lo frena el guardián.
   - **Al reactivar no hay avalancha.** La recuperación de pendientes no corre con el interruptor activo y, reactivado, no reprograma lo que llegó antes de la última reactivación: eso queda en la bandeja para una persona.

4. **Pausa por agente** (segunda parte de HU-ARCH-38). Es estado vivo fuera de la release (`agent_instances.enabled` queda congelado en ella). Se lee al asignar el turno: un especialista pausado no atiende y el turno pasa al agente por defecto, sin cambiar el dueño de la conversación (al reanudar vuelve al especialista); si el pausado es el de por defecto, el turno se cierra en silencio con `default_agent_paused` y alerta (ver la enmienda 2026-12-19). A2A le niega el handoff y la consulta. No frena jobs: los jobs corren por negocio.

### Enmienda 2026-12-19: el agente por defecto no se pausa en silencio

**Incidente.** El 2026-12-15 el dueño de un negocio pausó y archivó a su agente de ventas. El borrador ya tenía otro agente por defecto, pero no se publicó: las releases activas de WhatsApp y del chat web seguían con el pausado como `is_default`. Durante cuatro días cada turno terminó `blocked/kill_switch` en silencio (19 mensajes de clientes sin respuesta). No hubo alerta, y en los registros parecía el interruptor global, que estaba apagado.

1. **La API no deja pausar al agente que atiende por defecto** en una release publicada (la activa o la canary de una conexión viva). Responde 409 `agent_is_default` con un mensaje que nombra la conexión y la versión, y da la salida: publicar antes una versión con otro agente por defecto o, para detener al asistente ya, pausar el negocio (las personas siguen escribiendo) o la conexión (frena también a las personas). El agente por defecto se calcula sobre la release congelada, no sobre el borrador, y con la misma regla del turno (`ReleaseCongelada.foco(None)`: `is_default`, `routing.defaultAgent` o el único especialista). En el incidente, el borrador ya tenía otro agente por defecto. Reanudar siempre se puede.
   - Esto matiza el principio de la Decisión («cada nivel se lee en caliente, sin publicar»): pausar al agente por defecto exige publicar antes. La contención inmediata sigue disponible con la pausa del negocio, de la conexión o del interruptor global. El precedente es el Coordinador, que tampoco se pausa (`agent_reserved`).
   - En un negocio con un solo especialista, ese agente siempre es el de por defecto, así que su pausa siempre responde 409. El panel debería desactivar el botón y explicar por qué; queda para una historia del panel.
2. **No se archiva un agente que sigue en una release publicada** (activa o canary), aunque el borrador ya no lo tenga: responde 409 `agent_in_release`. Archivarlo no lo saca del turno, porque la release congelada lo sigue usando, y además, ya archivado, no se puede pausar. El chequeo anterior (`agent_in_use`) solo miraba el borrador.
3. **Las conversaciones con un episodio abierto en una release vieja donde quedarían sin atender** (su dueño, o el de por defecto si no tiene, y el de por defecto en pausa) **pasan a la activa**, igual que una release retirada (precedente: ADR-0205 §4, con la revalidación de tareas de siempre). Sin esto, publicar otra versión y pausar después al agente anterior dejaría en silencio esas conversaciones hasta que pasaran `idleMinutes` sin mensajes. Una conversación cuyo dueño sigue atendiendo se queda en su release: no salta a mitad de episodio.
4. **Si aun así pasa**, el turno se cierra en silencio con `blocked_by = default_agent_paused`, no con `kill_switch`. Puede pasar por promover, volver atrás o abrir un canary hacia una versión cuyo agente por defecto ya estaba pausado, por un agente pausado antes de esta enmienda o por la carrera entre pausar y publicar, que usan candados distintos. La migración 0172 agrega el valor al CHECK de `core_decisions`; tiene que llegar antes que el código, porque `decidir` descarta en silencio una fila que el CHECK rechaza. A propósito no hay guarda al volver atrás: un rollback de emergencia no debe recibir un 409.
5. **Alerta a plataforma** una vez al día por negocio y conexión (`send_alert_once`, severidad `critical`), fuera de la transacción del turno y sin datos del cliente, más el log `agente_por_defecto_pausado` en cada turno. Si Redis no responde, `send_alert_once` alerta en cada turno: es a propósito (mejor de más que callar).

Seguimientos: el aviso al dueño en el centro de notificaciones (un `event_key` nuevo, como el de conexión pausada; con 300 negocios, la alerta a plataforma sola no escala), la guarda opcional al promover un build nuevo o al abrir un canary, y el botón de pausar del panel.

### Enmienda 2027-01-02: no se publica una versión con su agente por defecto en pausa

**Estado:** aceptada (aprobada por el dueño el 2027-01-02).

Es la guarda que la enmienda anterior dejó como seguimiento. Promover una versión, abrir un canary con ella o publicar el canary responde 409 `agente_por_defecto_pausado` si el agente que atendería por defecto está en pausa. La salida es reanudarlo o crear una versión con otro agente por defecto.

- El agente por defecto sale de la versión congelada, con la regla del turno (`foco(None)`).
- La fila del agente se lee con `FOR SHARE`, que espera a la pausa (`FOR NO KEY UPDATE`) y la hace esperar. Así se cierra la carrera entre pausar y publicar del punto 4.
- Forzar el gate (`forzado_por_master`) no salta esta guarda: el gate mide calidad y esto deja la conexión muda.
- Sigue sin guarda volver atrás (un rollback de emergencia no recibe un 409) ni las promociones internas con exención del gate. Ahí cubren el cierre en silencio con su motivo y la alerta.

## Consecuencias

- Un incidente se contiene en segundos con un comando, sin desplegar y sin pausar negocio por negocio.
- Durante el interruptor global no salen recordatorios ni avisos de cobro: un cliente puede quedarse sin un aviso. Lo no enviado queda registrado con su motivo.
- Una base caída detiene la plataforma (falla cerrado). Es a propósito: sin la base tampoco corre el turno.
- Riesgos que quedan escritos: las tareas abiertas de un agente pausado no se reasignan; la recuperación de pendientes sigue sin tope de tiempo fuera del interruptor global.

## Alternativas descartadas

- **Interruptor en Redis:** los controles en Redis del proyecto fallan abiertos y se pierden si Redis reinicia sin persistencia.
- **Variable de entorno:** exige reiniciar, y en Coolify reiniciar reconstruye desde la rama.
- **`paused` en `agents.status`:** el estado se copia a la release congelada y pausar no debe archivar.
