# ADR-0222 — Mora del plan de la plataforma y avisos de cobro escalonados

- **Estado:** propuesto (pendiente de la firma del dueño; las decisiones abiertas están al final). Revisado por el
  agente `arquitecto` el 2026-12-02 (cinco defectos de fondo y varias correcciones, ya incorporados).
- **Fecha:** 2026-12-02
- **Contexto de la decisión:** el 2026-12-02 el negocio `solvershub` en test dejó de atender el chat web sin ningún
  aviso: su período de la plataforma terminó a las 12:50 UTC y el consumer descartó sus mensajes. El dueño pidió un
  tope de días de mora configurable antes de bloquear y avisos antes, durante y después del día de pago, en el panel
  y en el celular.
- **Enmienda:**
  - **ADR-0045 §3:** el bloqueo duro al vencer el plan pasa a ser un bloqueo tras una gracia (su tabla de alternativas
    rechazó el «bloqueo suave»; con `BILLING_DIAS_GRACIA = 0` se conserva exactamente).
  - **ADR-0123 (consecuencias):** «el bloqueo sigue siendo duro al vencer `period_end`» deja de ser cierto con gracia > 0.
  - **ADR-0167 §10:** los avisos de facturación de la plataforma, que quedaron fuera del centro de notificaciones y
    salían con `notify_owners_push`, entran al centro (hay precedente: los créditos, `core/notifications/catalog.py`).
- **Relacionado:** ADR-0209 (créditos), ADR-0136 (ciclo de vida del negocio, que **no** se toca). No cambia
  `@agentcore/contracts` (invariante 4) ni el modelo multi-tenant (invariante 1: no hay tablas ni columnas nuevas).

## Contexto

Hechos verificados en el código el 2026-12-02 (el de los datos de test, en la base de test):

1. **No hay gracia.** `tenant_operativo` (`core/billing/enforcement.py`) devuelve `None` en cuanto pasa `period_end`, o
   si el estado es `expired`, `canceled` o `past_due`. Los canales de entrada (`gateway/webhooks.py`,
   `gateway/telegram/webhook.py`, `gateway/twilio/*`) y el consumer descartan el mensaje sin responder (los webhooks
   contestan 200 «ignored»): el chat web queda mostrando «escribiendo» y nunca contesta
   (`inbound_tenant_not_operational`). La API del panel **no** usa ese chequeo para dejar entrar (un negocio bloqueado
   puede abrir `/plan` y pagar), pero sí lo muestra: `subscription_overview` → `operational`.
2. **El estado llega tarde.** `normalize_expired_subscriptions` (`core/tasks/billing_lifecycle.py`) corre una vez al
   día, a las 04:00 UTC: una suscripción que vence a las 12:50 sigue `active` en el panel hasta el día siguiente, aunque
   el bloqueo (calculado en vivo) ya está activo.
3. **Un solo aviso.** El cron `core.billing_renovacion` (`core/billing/renovacion.py`, 13:00 UTC = 08:00 en Bogotá,
   `sensitive`) genera el cobro del período siguiente `BILLING_DIAS_RENOVACION` (5) días antes y manda **un** correo a
   los dueños (por el SMTP del vendedor si lo tiene, si no por el de la plataforma) y un push con `notify_owners_push`.
   No escribe nada en el centro de notificaciones, no repite el día del vencimiento y no avisa durante la mora ni al
   bloquear. El canal WhatsApp solo existe para negocios dados de alta por un vendedor (canal «asistente», ADR-0123);
   `solvershub` no tiene vendedor.
4. **El cobro nace sin enlace, y el enlace dura un día.** La fila de renovación (`provider = 'plataforma'`) queda con
   `checkout_url` vacío; el enlace de Wompi se crea cuando el dueño pulsa pagar en `/plan`
   (`POST /api/v1/admin/plan/subscribe` → `start_subscription`), con `expires_at` a 24 h, y se reutiliza hasta 20 h.
5. **Datos de test.** Los dos cobros de `solvershub` están `pendiente` y ninguno se ha pagado nunca: su suscripción
   fue sembrada como `active` con un `period_end`. Funcionó hasta que ese `period_end` pasó.
6. **Ya existe una excepción por negocio.** `POST /platform/tenants/{id}/plan` con `extend_days` alarga `period_end`
   de un negocio puntual, auditado y solo para master (`core/api/routers/platform.py`).
7. **Con la mora el crédito se reinicia.** La ventana de créditos es mensual y avanza aunque `period_start` no se
   mueva (`core/billing/periodos.py`, `core/billing/creditos.py`): un negocio en mora arranca el ciclo siguiente con el
   crédito mensual completo, y `past_due` cuenta como período pago para lo que acumula (`cierre_de_ciclo.py`).

## Decisión

El plan de la plataforma tiene un ciclo de cobro explícito con un tope de mora configurable:
**al día → por vencer → en mora (sigue operando) → bloqueado por pago**, y cada cambio de fase avisa por el centro
de notificaciones y el celular, con correo en los hitos.

1. **Tope de mora (`BILLING_DIAS_GRACIA`).** Un negocio sigue operando mientras `ahora < period_end + días de gracia`.
   Configuración de la plataforma, valor por defecto 5 (criterio de diseño, no medido), **rango 0–27**: debe ser
   menor que un período, porque con una gracia de un período o más el pago en mora iniciaría un período «desde cero»
   (`periodo_a_cobrar`) y movería `period_start` y `dia_ancla`, con lo que la mora se regalaría. **0 conserva el
   comportamiento de hoy.** Se calcula en vivo, sin depender del cron. **No hay valor por negocio**: las excepciones
   se hacen con `extend_days`, que ya existe, está auditado y es solo de master.
2. **Un estado de cobro derivado, no solo `status`.** Una función pura `estado_de_cobro(suscripción, ahora)` devuelve
   `al_dia`, `por_vencer`, `en_mora` o `bloqueado_por_pago`. Lo usan el enforcement, el panel (`PlanOverview`,
   `plan_summary`) y los avisos; quien hoy lee `status` o trata `past_due` como bloqueado (el panel y la APK) debe pasar
   a leer el estado derivado. `past_due` deja de bloquear por sí mismo: bloquea según la gracia. `expired` (prueba
   vencida) y `canceled` siguen bloqueando de inmediato. **`tenants.status` no se toca**: el nombre `suspended` es el
   ciclo de vida del negocio (ADR-0136, condición de `purge_tenant`) y este estado no es ese.
3. **Avisos escalonados, en el cron que ya existe.** `core.billing_renovacion` calcula la fase de cada negocio y avisa:
   no se crea un segundo cron que recorra los mismos negocios ni queda ambiguo quién manda el D-5. Idempotente por
   `dedupe_key = plat_cobro:<referencia>:<fase>:<día>`; no avisa si el período ya está pagado. Calendario relativo a
   `period_end` (día calendario de Colombia):
   - **Antes:** D-5 (el actual) y D-1.
   - **El día:** D0.
   - **Durante la mora:** un aviso por día hasta el último día de gracia, que lo dice («último día»).
   - **Al bloquear:** un aviso, y uno por semana durante un máximo de 4 semanas (se calcula del período vencido más
     reciente, no de una fila de cobro, que ya no existe pasado un período).
   Canales: **centro de notificaciones y push siempre**, con `category = "sistema"` y `section = "plan"` (no `cobros`:
   esa categoría es la de los cobros que el dueño hace a sus propios clientes, y apagarla apagaría también estos);
   severidad `info` → `warning` → `critical`. **Correo a los dueños** en D-5, D0, el último día de gracia y al bloquear,
   con la misma regla de remitente de hoy (SMTP del vendedor si lo tiene, si no el de la plataforma). Los textos son
   constantes del core (ADR-0167), con monto, período, días de mora y días de gracia restantes; nunca datos de clientes
   ni de modelos. El push migra de `notify_owners_push` a `notify()` en el mismo cambio, para no avisar dos veces. Con
   `section = "plan"` el push también llega a los colaboradores con acceso a esa sección (ADR-0167 §2): se acepta.
4. **WhatsApp: configuración y conciliación, no código nuevo.** Para negocios con vendedor, la mora la avisa el pack del
   vendedor con su configuración (`recordatorios_dias` positivos, `dias_gracia`, `pausar_tras_dias_mora`,
   `packages/pack-subscriptions/.../config.py`), y se añade a la conciliación (`core/billing/conciliacion.py`) una
   comprobación análoga a `anticipacion_distinta`: si `pausar_tras_dias_mora` del vendedor y `BILLING_DIAS_GRACIA`
   difieren, el cliente recibiría «pausamos tu suscripción» mientras el core sigue atendiendo, o al revés. Para
   negocios sin vendedor, como `solvershub`, **no hay WhatsApp** hasta que el dueño decida de qué número sale
   (pregunta abierta 3).
5. **El enlace de pago.** Todo aviso apunta a `/plan` (`target.section = plan`). `/plan` muestra siempre el cobro
   pendiente con su botón de pagar, también en mora y bloqueado, y ahí se crea el enlace. **No** se crea por adelantado:
   el enlace vence a las 24 h (hecho 4), así que uno creado en D-5 llegaría caducado.
6. **Reactivación.** Al aprobarse el pago, `aplicar_pago_de_periodo` reanuda el servicio. Con la gracia menor que un
   período (decisión 1), el período nuevo empieza en el `period_end` original: la mora ni se cobra aparte ni se regala.
7. **Lo que ve el cliente final** de un negocio bloqueado (hoy, silencio) es una decisión aparte con su propia HU
   (pregunta abierta 4): no se mezcla con el cobro.

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| Valor de gracia por negocio (columna en `tenant_subscriptions`) | Nadie lo ha pedido para un caso real, exige migración y un campo en el panel de master, y ya existe `extend_days` para las excepciones. Se puede añadir cuando haya un caso. |
| Gracia por plan | Mezcla una política de cobro con el catálogo de planes; el dueño pidió «un tope» para bloquear el negocio. |
| Bloquear cuando el cron ponga `past_due` | El cron es diario: el momento exacto depende de su hora y no del vencimiento (hecho 2). |
| Un cron nuevo solo para los avisos | Repite el recorrido de `core.billing_renovacion` y deja dos remitentes del D-5 (riesgo de doble push). |
| Dejar solo el correo, pero más veces | Es lo que hoy no se ve: no deja huella en el panel y depende de que el correo llegue. |
| Crear el enlace de Wompi al generar el cobro | Vence a las 24 h (hecho 4): llegaría caducado. |
| Cobrar un recargo por mora | No se pidió y toca el cálculo de períodos y créditos (ADR-0209). |

## Consecuencias

**Positivas:**
- Un negocio deja de bloquearse en silencio: lo ve en el panel y en el celular, y tiene días para pagar.
- El estado de cobro sale de una sola función, la misma para el bloqueo, el panel y los avisos.
- `BILLING_DIAS_GRACIA = 0` vuelve al comportamiento actual sin tocar el código. Sin migración.

**Negativas / lo que aceptamos pagar:**
- **Costo de LLM en mora.** Durante la gracia el negocio opera sin haber pagado, y el ciclo de créditos se reinicia
  mientras `period_start` no se mueve (hecho 7): arranca el ciclo siguiente con el crédito mensual completo más lo que
  tenía acumulado, no con «lo que le quedaba». Si paga, nada se pierde (lo consumido cae dentro del período cobrado).
  Si nunca paga, la plataforma pierde hasta un ciclo de crédito por episodio. Con un tope de 27 días el peor caso es
  casi un mes de uso gratis para quien abandona. **A 50 negocios** es anecdótico; **a 300** con un 5 % que abandona en
  mora son unos 15 ciclos de crédito regalados por mes. Por eso el valor por defecto es 5 y no 27, y la HU de
  implementación debe medir el consumo en mora (hoy no hay esa métrica) o limitarlo al colchón del ciclo.
- Más notificaciones (hasta una por día en mora): hay que vigilar que no se vuelvan ruido.
- Los avisos diarios de mora son comunicación de cobro: **Ley 2300** (pregunta abierta 6).
- Un cambio de significado de `past_due` que obliga a actualizar a sus lectores (panel y APK).

**Qué haría que revisáramos esto:** que más de la mitad de los negocios que entran en mora agoten la gracia sin pagar
(la gracia se usa para evitar el cobro, no para un retraso); o que el crédito consumido en mora supere lo que se
cobra en un trimestre (requiere la métrica de la HU); o que los avisos diarios se silencien en bloque (señal de ruido).

## Impacto en el código

- `core/billing/enforcement.py`: `tenant_operativo` usa `estado_de_cobro` y la gracia. `core/billing/` (módulo nuevo
  del estado de cobro) y `core/tasks/billing_lifecycle.py` (sigue marcando `past_due`, pero nada depende de su hora).
- `core/billing/renovacion.py` (fases y avisos en el cron existente), `core/notifications/catalog.py` (eventos de
  `plan`, `category = "sistema"`), `core/billing/conciliacion.py` (la comprobación de la mora del vendedor).
- `core/config.py` (`BILLING_DIAS_GRACIA`, 0–27). **Sin migración y sin columnas nuevas.**
- API del panel: `PlanOverview` y `plan_summary` con el estado de cobro; `/plan` con el botón de pagar siempre
  visible; `docs/openapi.json` se regenera. Panel y APK: leer el estado derivado.
- Tests con reloj fijo en los límites (D-5, D-1, D0, último día de gracia, bloqueo, pago en mora, gracia = 27 con
  febrero); runbook.

## Plan de implementación

1. Este ADR (y las HU con la numeración que corresponda).
2. Backend: `estado_de_cobro`, la gracia en el enforcement y la configuración. Con `BILLING_DIAS_GRACIA = 0` no cambia
   nada.
3. Avisos: las fases en `core.billing_renovacion`, los eventos del centro de notificaciones, el push migrado y los
   correos de los hitos; la comprobación de conciliación con el vendedor.
4. Panel y APK: `/plan` con el estado y el botón de pagar; lectura del estado derivado.
5. Qué ve el cliente final de un negocio bloqueado (HU aparte).
6. Pruebas en test con un negocio de prueba que no sea `solvershub`; revisión con `auditor-multitenant`.

## Decisiones abiertas para el dueño

1. **Valor por defecto de la gracia:** ¿5 días? Con un rango máximo de 27. ¿Y debe poder cambiarse desde el panel de
   master en vez de por variable de entorno (que exige reiniciar)? Hoy no hay una pantalla de configuración de la
   plataforma para esto.
2. **¿La prueba vencida (`trialing` → `expired`) también tiene gracia?** El ADR propone que no.
3. **WhatsApp para negocios sin vendedor** (como `solvershub`): ¿sale de algún número de la plataforma, o solo panel,
   push y correo?
4. **Qué ve el cliente final** de un negocio bloqueado: silencio (hoy), un mensaje fijo en el chat web, o distinto
   según el canal.
5. **¿Se bloquea también el panel en el bloqueo?** El ADR propone que no: el dueño debe poder entrar a pagar. Decir
   que sí exigiría enmendar el ADR-0136.
6. **Ley 2300 en los avisos de mora:** el repo ya aplica horario legal y un aviso por día a los cobros de suscripciones
   (`pack_subscriptions`). ¿Estos avisos, dirigidos a negocios (B2B), quedan fuera, o se aplica el mismo horario y se
   omiten domingos y festivos?
