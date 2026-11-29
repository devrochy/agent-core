# Programa de referidos: encendido, alertas y reparaciones (runbook)

SPEC-55, D-83, ADR-0214 (en `solvershub-docs`). Cuando un negocio referido se da de alta y paga su primer plan, el referidor y el referido reciben créditos `bonificacion` tras la espera (15 días por defecto). El abono es inmutable (`credit_grants` es de solo inserción) y **no hay abonos negativos**: lo que se otorga mal no se deshace solo, por eso las alertas críticas importan.

- Métricas y alertas: [observabilidad.md](observabilidad.md) (ADR-0188). Las reglas y el tablero «SolversHub · Referidos» viven en `solvershub-infra`.
- **Producción la despliega y configura solo el dueño.** En test, una sesión solo despliega con OK y token del dueño.
- Quién opera el programa: solo `master` (el rol `tester` no lo toca).

## 1. Verificación previa a encender

El programa se despliega **apagado**. Antes de encenderlo en un entorno, comprobar los seis puntos (en test con el OK del dueño; en producción solo el dueño):

1. **HU-REF-08 y HU-REF-09 mergeadas y desplegadas** (liberación y reversa), y HU-REF-14 (playbook de ventas y journeys) en ese entorno. Sin la reversa, un pago revertido en la espera no anula al referido.
2. **Columna `revertido_en`** en `subscription_payments` (migración 0165):

   ```sql
   SELECT column_name FROM information_schema.columns
   WHERE table_name = 'subscription_payments' AND column_name = 'revertido_en';
   ```

3. **Constraint `bonificacion`** en `credit_grants` (migración 0161): el tipo debe estar admitido. `POST /admin/platform/referidos/programa/encender` ya lo comprueba y responde con error si falta, pero conviene verlo antes:

   ```sql
   SELECT pg_get_constraintdef(oid) FROM pg_constraint
   WHERE conrelid = 'credit_grants'::regclass AND contype = 'c' AND pg_get_constraintdef(oid) LIKE '%bonificacion%';
   ```

4. **Migraciones al día** (0164, 0165 y 0166 para la salud) y funciones presentes: `SELECT * FROM referral_salud();` devuelve una fila de tres números.
5. **Métricas llegando** (`OTEL_METRICS_ENABLED=true`, ver observabilidad.md §2): en Grafana, `referrals_program_active` existe y vale 0 con el programa apagado. Sin esa serie las alertas de fila vencida no saben si el programa está encendido.
6. **Variable `REFERIDOS_MAX_RECOMPENSA`** (techo duro de entorno, 50 000 créditos por defecto): mayor que la recompensa más alta configurada.

## 2. Encender y apagar

Panel de plataforma → Referidos → Programa (HU-REF-12), o la API de master:

| Acción | Endpoint |
|---|---|
| Ver la configuración y su versión | `GET /api/v1/admin/platform/referidos/programa` |
| Cambiar espera, topes y recompensas | `PUT /api/v1/admin/platform/referidos/programa` |
| Encender | `POST /api/v1/admin/platform/referidos/programa/encender` (con motivo) |
| Apagar | `POST /api/v1/admin/platform/referidos/programa/apagar` (con motivo) |

Cada cambio sube `version` y queda en `audit_log` del vendedor.

**Qué hace apagar:** congela todo sin perder estado. Los tres crons (`core.referrals_liberar` al minuto 10, `core.referrals_recalificar` al 25 y `core.referrals_regalo` al 40 de cada hora) salen sin hacer nada; la tool de atribución responde `no_disponible`; las filas siguen donde estaban y al volver a encender se retoman. Las alertas de fila vencida y de regalo pendiente se silencian solas mientras `referrals_program_active` vale 0: lo que se acumuló apagado no es un atasco. Al encender de nuevo, la primera corrida libera todo lo vencido; mirar el tablero (§3) y los topes del programa antes de encender si hubo mucho acumulado.

**Apagado de emergencia** (abono mal calculado, sospecha de fraude): apagar primero, investigar después. No pierde datos y detiene los abonos desde la corrida siguiente.

## 3. Cómo se ve la salud

Tablero «SolversHub · Referidos» (uid `sh-referidos`). Métricas (todas sin ids ni datos del negocio; etiquetas de conjuntos cerrados):

| Métrica | Qué dice |
|---|---|
| `referrals_transitions_total{a_estado,motivo}` | cada paso de un referido (`atribuido`, `en_espera`, `otorgado`, `anulado`, `rechazado`) con el código del motivo (`ok` si no hay) |
| `referrals_credits_granted_total{rol,plan}` | créditos abonados al referidor y al referido, por plan |
| `referrals_antiabuso_rejections_total{regla}` | rechazos al calificar por regla (`mismo_dueno`, `mismo_correo`, `misma_persona`) |
| `referrals_tool_attempts_total{resultado}` | resultados de la tool de atribución (`registrado`, `ya_registrado`, `invalido`, `no_disponible`, `limite`) |
| `referrals_reversal_after_grant_total` | reversas de pago sobre un referido ya `otorgado` |
| `referrals_release_run_seconds{job}` | duración de cada corrida de `liberar`, `regalo_referido` y `recalificar` |
| `referrals_release_failures_total{job}` | filas que fallaron en una corrida |
| `referrals_overdue_oldest_age_seconds` | edad de la fila `en_espera` vencida más vieja (sin las que esperan por tope o ciclo) |
| `referrals_gift_pending_oldest_age_seconds` | edad del regalo al referido `pendiente` más viejo |
| `referrals_inconsistent_rows` | referidos cuyo estado no coincide con el abono |
| `referrals_program_active` | 1 si el programa está encendido |

**El indicador de salud del cron es la edad de la fila vencida más vieja.** No hay healthcheck propio: si el beat o el worker se caen, esa edad sube a más de una hora y a más de 24 h salta la alerta. Esa edad no cuenta las filas que esperan a propósito por tope o por falta de ciclo, así que con todas las vencidas en esa situación vale 0 aunque el cron esté parado: por eso existe además la alerta «cron sin correr» (sin corridas en 3 h con el programa encendido), y el indicador real es la combinación de las dos. Los gauges de edad y de inconsistencias los mide la API cada 30 s con `referral_salud()` (función de solo lectura que devuelve números, no ids); `referrals_program_active` se mide aparte desde la configuración, para que un fallo de configuración no apague la alerta crítica. Un valor ausente significa que la medición falló, no que esté sano: sin dato, las alertas no saltan (`NoData` = OK), así que una serie ausente en el tablero es motivo para revisar los logs `sonda_fallo`.

La contabilidad real es la tabla y los abonos, no los contadores: un contador puede contar una anulación cuya transacción se deshizo después.

## 4. Qué hacer ante cada alerta

| Alerta | Severidad | Primer paso | Siguiente |
|---|---|---|---|
| **Fila vencida hace más de 24 h sin liberar** (`sh-ref-fila-vencida`) | aviso | ¿Están corriendo los crons? Panel → Crons, `core.referrals_liberar`: último resultado y clase del error. ¿El worker y el beat están arriba? (alerta «Worker sin latido») | Mirar `referrals_release_failures_total` y los logs `referral_cron_fallo` (`error=` es solo el tipo). Con la serie ocupada (`referral_cron_serie_ocupada`) otra corrida tiene el candado `referidos:programa`: esperar a la siguiente. Corregida la causa, ejecutar el cron a mano desde el panel (ADR-0183) |
| **Regalo del referido pendiente más de 48 h** (`sh-ref-regalo-pendiente`; puede ser ruidosa: no distingue a los que esperan ciclo) | aviso | El referido no tiene ciclo de facturación todavía (log `referral_regalo_sin_ciclo`) o el cron `core.referrals_regalo` no corre | Es normal hasta `espera_sin_ciclo_max_dias` (90) si el referido no ha pagado ciclo: a los 90 días queda `omitido`. Si el cron corre y el referido tiene ciclo, revisar `referral_regalo_fallo` en los logs y ejecutar `core.referrals_regalo` a mano |
| **Reversa recibida sobre un referido `otorgado`** (`sh-ref-reversa-tras-otorgar`, crítica; también llega a Slack desde el backend como «Referido revertido después de otorgarse») | crítica | Ver §5 | Resolver a mano; no hay abono negativo |
| **Estado del referido no coincide con el abono** (`sh-ref-inconsistencia`, crítica; Slack «Referido con el abono inconsistente») | crítica | Ver §6 | Resolver a mano |
| **Tasa anómala de rechazos antiabuso** (`sh-ref-antiabuso-tasa`) | aviso | Mirar `regla` en el tablero. Un solo valor que salta suele ser un cliente repitiendo el alta o un intento de autorreferido | Bandeja del master → filtrar `rechazado` → revisar el negocio. Si es un patrón de abuso, apagar el programa (§2) |
| **Intentos anómalos de la tool** (`sh-ref-tool-anomala`) | aviso | Muchos `invalido` o `limite` en pocos minutos: alguien sondea códigos. Los límites (5 por hora por cliente, 10 por día por código) ya lo frenan | Revisar `audit_log` y los logs `referral_atribucion` del vendedor (sin el texto del código). Si el patrón sigue, apagar la tool apagando el programa |
| **Cron de liberación sin correr** (`sh-ref-cron-sin-correr`) | aviso | No hubo ninguna corrida de `liberar` en 3 h con el programa encendido: beat o worker caídos | Ver «Worker sin latido» y «Cron crítico fallido» en observabilidad.md §4 |
| **Fallas del cron** (`sh-ref-cron-fallos`) | aviso | `referral_cron_fallo` en los logs: `referral_id` y tipo de error | La fila queda como estaba y se reintenta en la corrida siguiente. Si es siempre la misma fila, abrir la fila en la bandeja del master |

## 5. Reversa recibida sobre un referido `otorgado`

Pasa cuando el proveedor revierte el pago de plan que calificó al referido **después** de que el abono del referidor ya salió. El backend no deshace nada (no hay abonos negativos): marca la fila (`ultimo_motivo_espera = pago_revertido_tras_otorgar`), pasa a `omitido` el regalo del referido si aún no había salido y alerta una sola vez.

1. **Localizar el referido.** El mensaje de Slack trae `referral_id`, el negocio referidor y el pago. En la bandeja del master la fila aparece con `pago_revertido`.
2. **Localizar el abono.** Como dueño de la base (los abonos tienen RLS por negocio):

   ```sql
   SELECT tenant_id, ciclo, tipo, creditos, origen, created_at
   FROM credit_grants
   WHERE origen IN ('referral:<referral_id>:referidor', 'referral:<referral_id>:referido');
   ```

3. **Decidir.** Los créditos son de regalo, no dinero, y ya pueden haberse gastado (se arrastran y no vencen). Hoy el programa **no tiene contra-abono**: `credit_grants` no admite filas negativas ni se puede borrar (trigger de solo inserción). Las opciones son aceptar la pérdida (lo normal si la reversa fue un error o un contracargo legítimo) o, si hay sospecha de abuso, apagar el programa (§2), suspender al referidor y revisar sus otros referidos desde la bandeja. Un contra-abono automático requeriría un ADR nuevo.
4. **Dejar constancia** en el canal de operaciones con el `referral_id`, la decisión y los créditos afectados: la marca de la fila ya queda en `audit_log` (`referido_pago_revertido_tras_otorgar`), pero la decisión no.
5. **Confirmar** que la alerta se resolvió: la marca se escribe una sola vez, un replay del evento no repite la alerta.

## 6. Inconsistencia entre el estado y el abono

`referral_salud().inconsistentes` cuenta, sin ventana de tiempo, referidos que (a) están `otorgado` sin abono `referral:<id>:referidor`, (b) tienen ese abono sin estar `otorgado`, o (c) tienen el regalo `entregado` sin abono `referral:<id>:referido`. La liberación está hecha para que no ocurra (el abono y el paso a `otorgado` van en la misma transacción), así que cualquier caso es un bug o una intervención manual en la base. Un negocio referido purgado (`purge_tenant`) no cuenta en el caso (c): sus abonos se borran con él.

1. Obtener los ids con el dueño de la base:

   ```sql
   SELECT r.id, r.tenant_id, r.referido_tenant_id, r.estado, r.regalo_referido_estado, r.motivo_codigo
   FROM referrals r
   WHERE r.created_at >= now() - interval '90 days'
     AND ((r.estado = 'otorgado' AND NOT EXISTS (SELECT 1 FROM credit_grants g WHERE g.tenant_id = r.tenant_id
            AND g.origen = 'referral:' || r.id || ':referidor'))
       OR (r.estado <> 'otorgado' AND EXISTS (SELECT 1 FROM credit_grants g WHERE g.tenant_id = r.tenant_id
            AND g.origen = 'referral:' || r.id || ':referidor'))
       OR (r.regalo_referido_estado = 'entregado' AND NOT EXISTS (SELECT 1 FROM credit_grants g
            WHERE g.tenant_id = r.referido_tenant_id AND g.origen = 'referral:' || r.id || ':referido')));
   ```

2. **Abono existe y la fila no está `otorgado`** (lo que el cron alerta como «Referido con el abono inconsistente»): la transacción se deshizo y la fila sigue en espera, pero un abono previo existe, p. ej. de otro ciclo. La corrida horaria vuelve a tomarla y vuelve a fallar (la alerta de Slack se deduplica a una por día), y como la fila sigue vencida también salta «Referido vencido sin liberar»: son dos alertas por el mismo problema. Verificar con el dueño si el referidor ya recibió su regalo; si sí, la fila debe pasar a `otorgado` por un arreglo manual auditado (no hay endpoint; como dueño de la base y acotado a la fila: `UPDATE referrals SET estado='otorgado', otorgado_en=now(), regalo_referido_estado='pendiente' WHERE tenant_id=:referidor AND id=:id AND estado='en_espera'` (el trigger de la tabla valida la transición), más una fila en `audit_log` del referidor) y no abonar de nuevo; si no, investigar quién escribió el abono. Una fila `anulado` o `rechazado` con abono no se puede devolver a `otorgado` (el trigger de inmutabilidad lo impide): ahí el abono ya está dado y no hay contra-abono; se deja constancia como en §5.
3. **Fila `otorgado` sin abono:** el referidor no recibió el regalo. Con el dueño, abonar con la misma función del programa, bajo el negocio **referidor** (`r.tenant_id`, no el referido): `async with tenant_scope(referidor): async with get_session() as s: await acreditar_bonificacion_unica(s, referidor, f"referral:{id}:referidor", creditos)`. Es idempotente por `origen` y no duplica.
4. Después de arreglar, `SELECT * FROM referral_salud();` debe volver a `inconsistentes = 0`.

## 7. Alta manual sin evento (reparación)

El alta manual (`POST /admin/platform/tenants` con `codigo_referido`) crea el negocio y emite `provisioning.negocio_completado` por el outbox. Si la emisión falla, **el negocio queda creado** sin referido, con alerta crítica «Alta manual sin evento de negocio completado» y un paso visible en la respuesta. **Repetir el POST no lo recupera** (el slug ya existe).

Reparación, con el dueño del negocio ya creado y mientras el programa esté encendido: emitir el evento a mano con la misma clave que usa el alta, `negocio_completado:<tenant_id>` (única por negocio, así que no duplica si ya había salido) y llamar a `on_negocio_completado`. Es el mismo camino que el alta; `tests/integration/test_referidos_liberacion.py::_alta` muestra la secuencia (`emit_domain` en el negocio nuevo, con payload `{origen: "manual", plan_id, codigo_referido, admin_id}`). Si el primer pago de plan ya se aplicó, el nacimiento califica en el acto. Un negocio que ya tiene fila en `referrals` no se duplica (`UNIQUE (referido_tenant_id)`).

Si el pago de plan se aplicó **antes** de reparar y su evento se perdió, el cron `core.referrals_recalificar` lo recupera en la corrida siguiente.

## 8. Reintentos del cron

- `liberar`, `recalificar` y `regalo_referido` corren cada hora, **en serie** (candado `referidos:programa`); una corrida con la serie ocupada se salta.
- Una fila que falla no frena a las demás y se reintenta en la siguiente corrida.
- Una espera por falta de ciclo o por referidor suspendido se reintenta a diario y a los 90 días (`espera_sin_ciclo_max_dias`) se anula con `referidor_sin_ciclo`. Una espera por tope sigue hasta el mes siguiente.
- El regalo al referido es una transacción aparte y reintentable; deduplica por `origen`, así que repetirlo no abona dos veces aunque caiga en otro ciclo.
- Ejecutar a mano uno de los crons desde el panel (ADR-0183) es seguro: es idempotente por estado.
