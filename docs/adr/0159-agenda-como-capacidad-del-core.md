# ADR-0159 — Agenda como capacidad del core (`SchedulingCapability`)

- **Estado:** aceptado (D-31 levantada por el dueño el 2026-12-11; implementado en HU-INMO-06, ver la adenda).
- **Fecha:** 2026-10-24
- **Contexto:** SPEC-28, HU-INMO-06, D-SPEC-28-4. **Usa:** el molde de ADR-0067 (`payment_registry`) y ADR-0106 (`SubscriptionRegistry.capability_for_tenant`), y ADR-0158.

## Contexto

Para agendar una visita, el pack inmobiliario tiene que reservar en la agenda del asesor del inmueble. Un pack no puede escribir tablas de otro (invariante 5). Que el LLM llame las tools de calendar hace dos escrituras sin vínculo con el inmueble. El encargo A2A del Agent OS no existe antes de R3.

## Decisión

El core define `SchedulingCapability`, que implementa pack-calendar, con interfaz mínima:

- `disponibilidad(admin_id, desde, hasta, duracion)`;
- `reservar(customer_id, admin_id, inicio, duracion, titulo, ref_local, idempotency_key, correo=None)`;
- `reagendar(reserva_ref, inicio)`;
- `cancelar(reserva_ref)`.

1. **Registro y resolución.**
   - `scheduling_registry.register(plugin_id, cap)` en el `on_activate` del pack que implementa la agenda.
   - El consumidor la pide con `scheduling_registry.para(solicitante=<plugin_id del pack que llama>)`, que resuelve el proveedor con `capability_for_tenant(get_current_tenant_id())` (cruza con los packs habilitados del AgentSpec, molde de `core/subscriptions/__init__.py`; nunca `capability_for(None)`).
   - Devuelve un **envoltorio del core**: compone `referencia = f"{solicitante}:{ref_local}"`, la pasa al proveedor y, en `reagendar` y `cancelar`, rechaza referencias con otro prefijo.
2. **Las operaciones no reciben `tenant_id`.**
3. **Choques.** Un choque devuelve horarios alternativos, no una excepción.
4. **Idempotencia y estado.**
   - La idempotencia es por `idempotency_key`.
   - No hay `obtener`: el estado llega por los eventos `appointment.*`. Para eso, `appointment.changed` y `appointment.confirmed` agregan `referencia` y `customer_id` al payload (cambio aditivo). Así, si el asesor cancela una visita en la Agenda, el pack dueño se entera.
5. **Sin estado en la instancia:** nada de cachés de configuración ni de tokens.

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| `encargar(agenda, …)` del Agent OS | No existe antes de R3, agrega un salto y parte la visita en dos tareas |
| El LLM llama las tools de calendar | Dos escrituras del modelo, correo obligatorio, cita sin inmueble |
| Evento `inmobiliario.visita_solicitada` que calendar atiende | Asíncrono: no puede devolver el choque con horarios alternativos dentro del turno |

## Consecuencias

**Positivas:**
- Una escritura determinista que funciona igual antes y después del Agent OS.
- Sirve a cualquier pack que agende (cobranza para visitas de cobro, servicios técnicos).

**Negativas / lo que aceptamos pagar:** una interfaz nueva del core. Su primer consumidor es la vertical, por eso espera al piloto (ADR-0023).

**Qué haría que revisáramos esto:** que el encargo A2A del Agent OS (R3) cubra el caso con una sola tarea y sin salto extra.

## Impacto en el código

- `core/scheduling/` (nuevo registro).
- `packages/pack-calendar/pack_calendar/module.py` (registro).
- `packages/pack-calendar/pack_calendar/capability.py` (nuevo).
- `packages/pack-calendar/pack_calendar/demo.py` y `admin_api.py` (payload de `appointment.changed` y `appointment.confirmed`).

## Adenda 2026-12-11 — decisiones de la implementación (HU-INMO-06)

- **Resolución por negocio.** El proveedor sale de `packs_del_negocio` (ADR-0206 §5), no de los packs del
  AgentSpec: `scheduling_registry.capability_for_tenant(tenant)`. Hoy hay un solo proveedor, así que no hay
  elección por negocio ni ambigüedad (sin `proveedor_configurado`). La resolución por agente (D-68, HU-AOS-61)
  es una enmienda pendiente, cuando esa HU exista.
- **`reserva_ref` es el `ref_local`.** El envoltorio compone `<solicitante>:<ref_local>` también en `reagendar` y
  `cancelar`: la reserva de otro pack no es alcanzable (`reserva_no_encontrada`) sin cargar la fila. `reservar`
  devuelve además `reserva_id` (el `appointment_id`, lo que correlaciona `appointment.confirmed`). `solicitante` lo
  declara quien llama: protege de errores del código, no es una frontera de seguridad. Solo el envoltorio escribe
  `referencia`: ni el LLM ni la API del panel la reciben.
- **`admin_id` → agenda** (HU-CAL-08): la agenda activa y disponible con ese `responsable_admin_id`. Cero →
  `sin_agenda_del_asesor`; dos o más → `agenda_ambigua`; `admin_id=None` usa la principal. La cita queda con
  `asignado_admin_id` = el responsable de la agenda (el aviso llega al asesor).
- **Choque.** `reservar` y `reagendar` devuelven `estado="choque"`, `motivo` y `alternativas` (`fecha`,
  `horarios_libres`, `proximos_dias`), no una excepción. Las excepciones son `SchedulingError(BusinessError)`
  con `code` estable (`sin_agenda_del_asesor`, `agenda_ambigua`, `agenda_no_interna`, `reserva_no_encontrada`,
  `cliente_invalido`, `datos_invalidos`).
- **Idempotencia.** La clave se compone con el solicitante (`<pack>:<clave>`) y repetirla con otro cliente o referencia es `datos_invalidos`. `pack_calendar_appointments.idempotency_key` con único parcial `(tenant_id, idempotency_key)`
  (migración `0008`). Repetir la clave devuelve la reserva ya hecha (`repetida=true`), también si dos llamadas
  corren a la vez. Se mantiene aparte de `referencia` porque el criterio de la HU exige la clave y porque la
  referencia puede repetirse tras cancelar.
- **Una transacción.** La cita, el historial, `appointment.changed` y `appointment.confirmed` (`origen="asistente"`,
  `referencia_cita`) se escriben en la misma sesión por el outbox: el pack dueño no pierde un cambio. El payload de
  `appointment.changed` agrega `referencia` y `customer_id` dentro de `emitir_cambio`.
- **Alcance.** Solo agendas internas (`agenda_no_interna` en Google: necesita el HTTP acotado de una tool y la
  exclusión de solape no cubre Google). Reserva sin tipo de cita, con `duracion` explícita (excepción consciente a
  HU-CAL-09). El proveedor valida que `customer_id` sea del negocio. El correo de la cita solo sale si el pack
  que llama pasa `correo`.
