# ADR-0227 — Asistente personal: un tipo de agente con su propio pack, no un General

- **Estado:** aceptado (2026-12-10, por decisión del dueño en las tres preguntas de «Decisiones del dueño»). Sin código todavía.
- **Fecha:** 2026-12-10
- **Enmienda:** [ADR-0207](0207-manifiesto-del-tipo-de-agente-y-tools-por-habilidad.md) §1 (cuántos tipos hay y quién los declara). No enmienda ADR-0192 ni ADR-0205: los respeta.
- **Usa:** invariantes 1 (multi-tenant con RLS), 2 (sin fork por cliente), 3 (cero prompts en código), 4 (los contratos no cambian: este ADR no toca `agentspec/3`) y 5 (un pack no importa de otro); [ADR-0190](0190-habilidades-por-agente.md) (habilidades por agente), ADR-0205 (el Coordinador no responde con herramientas ajenas), ADR-0142 (planes por agentes), HU-CAL-08 (varias agendas).

## Contexto
Se quiere un agente para una persona (no para los clientes de un negocio) que maneje su agenda, responda desde su
base de conocimiento, le recuerde pagos y, más adelante, otras cosas. Los hechos de hoy (develop `70a3f793`):
- Un tipo de agente lo declara un pack de especialidad en `pack_<x>/tipo_de_agente.json` (`AgentTypeManifest`).
  Hay cuatro: `agenda`, `cobranza`, `comercio` y `suscripciones`. Ninguno junta agenda con recordatorios de pago.
- Un agente puede tener varias habilidades instaladas (Ventas ya tiene comercio, facturación y conocimiento).
  El manifiesto nombra las habilidades por id, así que un tipo puede componer packs sin que uno importe a otro.
- El agente `general` se retiró (D-69, ADR-0192) y ADR-0205 rechazó explícitamente volver a una plantilla
  «Recepción»/General como especialista, porque mezclaba funciones y quedaba fuera del plan. Hay que evitar que
  este agente se vuelva a llamar «general».
- `pack_cobranza` modela deudores, carteras, mora y gestores: cobrar lo que otros deben. Recordar pagos que la
  persona debe hacer es otra cosa.
- Todo el modelo supone que quien escribe es un cliente del negocio. Una persona que usa su propio asistente no lo es.

## Decisión
Se crea el tipo de agente **`personal`** («Asistente personal»), declarado por un pack nuevo y delgado,
**`pack_personal`**, que aporta solo lo que de verdad falta (recordatorios) y compone por id lo que ya existe.
No se reintroduce el General y el Coordinador no cambia.

Detalle:
1. **Nombre.** En código y panel se llama `personal` / «Asistente personal». No se usa «general»: ese nombre quedó
   retirado y confunde con el Coordinador.
2. **Un pack, un tipo.** `pack_personal/tipo_de_agente.json` declara el tipo (ADR-0207 §1 se mantiene: el tipo lo
   declara un pack de especialidad). El manifiesto exige al menos una habilidad obligatoria y un procedimiento por
   defecto, así que `pack_personal` trae `recordatorios` y el procedimiento `pack_personal.crear_recordatorio`.
3. **Composición por id, sin importar packs.**
   - `habilidades_obligatorias`: `pack_personal`.
   - `habilidades_opcionales`: `pack_calendar` (agenda), acotada a sus acciones personales con `acciones_opcionales`.
   - `habilidades_transversales`: `pack_knowledge` (conocimiento) y las que haya después.
   - La agenda personal es una agenda más del negocio (HU-CAL-08), no un calendario nuevo.
4. **Recordatorios de pago propios van en `pack_personal`, no en `pack_cobranza`.** Un recordatorio es título, fecha,
   monto opcional, recurrencia y aviso previo. Tabla nueva con `tenant_id`, RLS forzada y política de
   aislamiento (invariante 1). Las tools piden confirmación antes de crear, cambiar o borrar (sin borrado físico,
   invariante 8, y con idempotencia por clave).
5. **«Más»: se agrega como habilidad, no como especialidad nueva.** Una capacidad nueva entra como pack
   transversal u opcional del tipo; el tipo no se multiplica.
6. **Prompt.** Las instrucciones son un playbook versionado dentro del pack (`playbooks/personal.md`), nunca en
   código (invariante 3). Habla en primera persona de servicio a una sola persona y no vende ni cobra.
7. **Plan.** Cuenta como un agente más en el cupo del plan (ADR-0142), como cualquier especialista. El Coordinador
   sigue sin contar.
8. **Quién puede escribirle.** Este ADR no lo resuelve (ver «Qué no decide»). Mientras tanto, el agente se prueba
   en el Centro de pruebas y en una conexión creada para ese fin.

### Decisiones del dueño (2026-12-10)
- **Recordatorios de pago: solo los propios.** Si más adelante también se quiere cobrar a terceros, `pack_cobranza`
  entra como habilidad opcional sin cambiar este diseño.
- **Dónde vive: un agente dentro de un negocio existente**, no un negocio propio con plan propio. No hace falta un
  tipo de cuenta nuevo.
- **Cupo del plan: cuenta** como un agente más (punto 7).

### Qué no decide
La **identidad**: cómo se reconoce a la persona en un canal y cómo se impide que otro escriba a su asistente.
Necesita una conexión con acceso restringido a contactos autorizados. Es otra decisión y va en un ADR aparte
(un ADR por decisión). Hasta entonces, este tipo no se ofrece en conexiones con clientes.

## Alternativas consideradas
| Opción | Por qué no |
|---|---|
| Volver al agente General | Ya descartado en D-69, ADR-0192 y ADR-0205: mezcla recepción, enrutado y respuesta, y cuenta distinto en el plan |
| Hacer que el Coordinador sea el asistente personal | Sus tools son un conjunto cerrado de 7 (ADR-0205 §5, 409 `coordinador_inmutable`) y debe seguir siendo el kernel determinista (ADR-0205 §6) |
| Estirar `pack_cobranza` para pagos propios | Su modelo es de deudores, carteras y mora; los recordatorios propios no tienen deudor ni gestor y ensuciarían el pack |
| Estirar `pack_calendar` con recordatorios | Es una agenda de citas con clientes; un recordatorio de pago no es una cita |
| Tipo definido en el core, sin pack | Contradice ADR-0207 §1: el tipo lo declara un pack de especialidad, para no volver a las plantillas del core |
| Un agente por especialidad (agenda, conocimiento, recordatorios) | Obliga a la persona a hablar con tres agentes y a mantener tres identidades; el valor está en una sola conversación |

## Consecuencias
**Positivas:**
- Un solo agente con una sola voz para las tres necesidades, sin cambiar el Coordinador ni los contratos.
- Reutiliza agenda, conocimiento y varias agendas ya construidos; lo nuevo es solo `pack_personal`.
- Nuevas capacidades entran como habilidades, no como tipos, así que el catálogo de tipos no crece sin control.
- El nombre «personal» no se confunde con el General retirado.

**Negativas / lo que aceptamos pagar:**
- Un pack nuevo que mantener (código, migración, playbook, versión en `pack-versions.lock.json`).
- El tipo es inútil para uso real hasta que exista la conexión con acceso restringido (ADR aparte).
- Si la persona pide cobrar a terceros, `pack_cobranza` y `pack_personal` se solapan en la conversación y habrá que
  decidir qué playbook manda.
- Hasta que el arreglo de oferta de tools (agent-core#1058) esté en producción, `buscar_conocimiento` no llega a un
  agente con flujo; este tipo depende de él.

**Qué haría que revisáramos esto:** que pasados 60 días de uso real más del 80 % de los asistentes personales usen una
sola habilidad (entonces conviene un agente de esa especialidad y no un tipo compuesto), o que sumar una segunda
capacidad exija cambios al core y no solo un pack (entonces la composición por id no alcanza).

## Impacto en el código
- Nuevo `packages/pack-personal/` con `pack_personal/{module.py,skills.py,tipo_de_agente.json}`, `playbooks/personal.md`
  y migración con RLS forzada para `recordatorios`; registro en `packages/pack-versions.lock.json` y en el catálogo de
  nombres (`packages/catalogo-nombres.lock.json`).
- Sin cambios en `packages/contracts` (`agentspec/3` intacto) ni en el Coordinador.
- `core/mcp/types.py` (`AgentTypeManifest`) no cambia: el manifiesto ya admite composición por id.
- Panel y APK: el asistente de creación muestra el tipo «Asistente personal» y sus preguntas desde el manifiesto.
- Documentación: D-xx y SPEC/HU en `solvershub-docs` cuando el dueño decida.

## Adenda (2026-12-15): de quién es cada recordatorio (HU-PERS-06)

Decisión del dueño, tras la revisión del arquitecto: **el dueño de un recordatorio es el agente**, no el negocio ni la
persona. Nada garantiza una sola persona por negocio (ADR-0228 admite varios contactos por conexión y
`core/agents/personal.py` devuelve listas de asistentes), así que filtrar solo por `tenant_id` dejaría que dos asistentes
del mismo negocio vieran y cancelaran los pagos del otro, sin que la RLS lo detecte.

- `pack_personal_recordatorios` lleva `agent_id` (de `ToolContext.agent_id`; sin él, la tool falla cerrada) y
  `customer_id` (quien lo pidió, destinatario del aviso de HU-PERS-07). Toda consulta filtra por `(tenant_id, agent_id)`
  además de la RLS.
- La moneda de un monto la fija el servidor con la del negocio; el modelo no la elige.
- `fecha` guarda la próxima ocurrencia y `dia_ancla` el día del mes original, para que un mensual del 31 vuelva al 31.
- Cancelar es `deleted_at`; la clave de idempotencia sigue siendo única tras cancelar (un reintento no recrea lo cancelado).
- El procedimiento `pack_personal.crear_recordatorio` pasa a 2.0.0 (confirma y anota en la misma etapa) y se suma
  `pack_personal.cambiar_recordatorio`. Cancelar es una tool suelta, irreversible y sensible. Las releases ya
  publicadas con 1.0.0 siguen con su copia; un asistente creado con el pack 0.1.0 necesita republicarse para recibir las
  tools nuevas.
- Visibilidad: todos los contactos autorizados de un mismo asistente ven y cambian los recordatorios de ese asistente
  (es una sola agenda de pagos, como la agenda y el conocimiento del tipo). Si más adelante una conexión admite varias
  personas con pagos separados, se filtra además por `customer_id`.
- Pendiente (fuera de HU-PERS-06): implementar `suprimir_titular` (ADR-0164) para los recordatorios de un `customer_id`.
