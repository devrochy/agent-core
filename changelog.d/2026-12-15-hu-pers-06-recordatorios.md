## HU-PERS-06: recordatorios de pago propios del asistente personal (agent-core#1123, ADR-0227 §4)

- `pack_personal` 0.2.0: tabla `pack_personal_recordatorios` (árbol Alembic propio del pack, `pack_personal_0001`) con RLS
  forzada, sin DELETE para el runtime y dueño = agente (`agent_id`); `customer_id` es la persona que lo pidió.
- Cuatro tools `pers_*` (crear, listar, cambiar, cancelar). Crear, cambiar y cancelar son `sensible`: el motor confirma
  antes de ejecutarlas. Idempotencia por `INSERT … ON CONFLICT`; cancelar es `deleted_at` y no se recrea con un reintento.
  La moneda del monto la fija el servidor; la fecha usa el día del negocio; el monto se valida (sin NaN ni infinitos).
- Procedimiento `pack_personal.crear_recordatorio` 2.0.0 (confirmación en la misma etapa que la acción) y nuevo
  `pack_personal.cambiar_recordatorio` 1.0.0; el resumen de la confirmación lo arma el pack. El tipo `personal` declara los dos por defecto.
- Los asistentes personales creados con el pack 0.1.0 no reciben las tools nuevas: hay que agregarlas en el editor y republicar.
- Pendiente: grabar el golden set (crear, cambiar, cancelar y rechazar un cobro a tercero), que gasta saldo y necesita el OK del dueño.
- Sin cambios en `packages/contracts`, en la API HTTP ni en el Coordinador. Adenda en el ADR-0227.
