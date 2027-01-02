# ADR-0050 — AgentSpec v2.0.0: contrato que no miente y agente configurable

- **Estado:** aceptado
- **Fecha:** 2026-09-23

## Contexto

El contrato `AgentSpec` v1.0.0 (`packages/contracts/agentcore_contracts/contracts.py`,
ADR-0011) anticipó un agente empresarial —memoria, políticas, horarios, scopes de
tools— pero buena parte de esos campos **nunca se leen en runtime**: `temperature`,
`model.fallback/router`, todo `memory.*`, `policies.escalation.*`,
`confirmBeforeWrite` y `tools[].scopes/maxCallsPerConversation/requiresConfirmation`.
Un contrato con campos muertos es una promesa falsa: quien configura espera un efecto
que no ocurre. El inventario campo a campo está en `docs/AGENTSPEC-V2-INVENTARIO.md`.

## Decisión

Se publica **`AgentSpec` v2.0.0** y cada campo pasa a tener efecto real o desaparece:

1. **Persona**: `tone`, `warmth`, `emojis` se inyectan como variables en el prompt
   (`prompt_builder`); `forbiddenPhrases` se evalúa como guardrail post-LLM;
   `maxLength` limita la longitud del turno. Se **elimina `locale`** (el idioma vive
   en `AppSettings.language`).
2. **Model**: `temperature` se pasa al provider; `fallback` es un segundo modelo real
   si el primario falla; `router` define el modelo de razonamiento **por tenant**
   (hoy global).
3. **Memory**: `shortTermTurns`, `rag.topK` y `rag.minScore` reemplazan las
   constantes hardcodeadas de `working.py`/`vector.py`. Se **eliminan `summarize` y
   `rag.collections`** (no se implementan en esta entrega).
4. **Policies**: se mantienen `maxToolCallsPerTurn` y `budgetUsdPerConversation`. Se
   **elimina `escalation`** (la escalación operativa vive en
   `AppSettings.escalation_config`; horarios/SLA son Tanda 3) y `confirmBeforeWrite`.
5. **ToolBinding**: se implementa el **motor real** de `scopes`,
   `maxCallsPerConversation` y `requiresConfirmation` en la costura de ejecución de
   tools (`loop.py`). `enabled` ya funcionaba.
6. **Nuevo campo `extensions`** (JSON libre) para extensibilidad por tenant sin fork.
   En esta entrega se persiste y viaja en el spec; el motor de hooks que lo consume es
   Tanda 3 (alcance explícito).
7. **Una fuente por campo**: lo **versionable** (persona, modelo, memoria, tools,
   extensions) vive en el spec; lo **operativo** (kill-switch, BYOK, umbrales de
   routing, keywords de escalamiento) en `AppSettings`. Se deprecia
   `behavior_config["tono"]`.

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| Dejar v1.0.0 y agregar campos nuevos | No arregla la mentira: siguen los muertos; el contrato crece sin control. |
| Solo eliminar los muertos, sin implementar nada | Pierde capacidades valiosas (temperatura, memoria configurable) que ya estaban pensadas. |
| Implementar todo incluido horarios/SLA/`summarize` | Scope creep: horarios/SLA son operación (Tanda 3) y `summarize` no tiene caso de uso hoy. |
| Contrato nuevo en paralelo (v3) sin tocar v1 | Duplicación y dos fuentes; nadie migra. |

## Consecuencias

**Positivas:** el contrato deja de prometer en vano; el agente es configurable en
modelo, memoria, personas y tools con efecto real; la separación versionable/operativo
elimina duplicados; `extensions` abre la puerta a personalización sin fork.

**Negativas / lo que aceptamos pagar:** **rompe la forma congelada** (bump major
v1.0.0 → v2.0.0) y exige `load_active_spec` tolerante (specs v1 guardados siguen
cargando: los campos eliminados se ignoran y los nuevos toman default); hay que tocar
runtime sensible (`loop.py`, providers, memoria); `requiresConfirmation` introduce un
estado de "espera de confirmación" en el loop que agrega complejidad.

**Qué haría que revisáramos esto:** que `extensions` se use sin motor que lo consuma
(campo muerto otra vez), o que el motor de `scopes` no sea suficiente para las
necesidades de autorización por tool y haga falta un RBAC de tools completo.

## Impacto en el código

`packages/contracts/agentcore_contracts/contracts.py` + `__init__.py` (v2.0.0),
`core/agents/spec.py` (`DEFAULT_SPEC`/`ensure_default_spec` tolerante),
`core/llm/prompt_builder.py` y `core/llm/base.py`+providers (temperature/persona),
`core/llm/__init__.py`/`core/orchestrator/loop.py` (fallback/router/scopes/maxCalls/
requiresConfirmation), `core/memory/working.py` y `vector.py` (memoria/rag),
`core/orchestrator/guardrails.py` (forbiddenPhrases), `core/admin/templates/spec.html`
y pestañas. Fixtures/tests: `tests/test_agent_spec.py` y los que construyen `AgentSpec`.
Ver `docs/AGENTSPEC-V2-INVENTARIO.md`.

## Coherencia de la navegación (misma tanda)

El editor `/admin/spec` se movió a la pestaña **"Avanzado"** de Configuración
(historial de versiones + `raw_json`). `/admin/spec` se conserva como ruta que
redirige al tab (compatibilidad con enlaces/docs); la sección RBAC `spec` se
absorbe en `settings`. La pestaña **Identidad** gana los campos de persona que solo
estaban en `raw_json` (`role`/`warmth`/`emojis`/`forbiddenPhrases`/`maxLength`).

La barra de pestañas pasa a ser un **partial compartido del core**
(`_config_tabs.html`) alimentado por `config_tabs()` (fuente única): antes la
pestaña "Pagos" (del pack) dibujaba su propia barra con solo dos pestañas, así que
al abrirla "desaparecían" las del core. Ahora el pack no hardcodea la barra.

## Correcciones post-auditoría (`auditor-multitenant`)

- **Fallback real**: `_resolved_provider_fallback` ahora usa `resolve_provider` (el
  clon por `__dict__` fallaba siempre y reintentaba el primario).
- **`maxCallsPerConversation`**: cuenta solo `action="execute"` (denegaciones y
  pedidos de confirmación ya no consumen el cupo).
- **`requiresConfirmation`**: limpia `pending_confirmation` tras ejecutar y actualiza
  el estado en memoria para que la repetición dentro del mismo turno funcione.
- **Habilidades (POST)**: filtra por `enabled_packs` (no pisa bindings de packs
  deshabilitados ni persiste tools ajenas).
- **`scopes`**: enforcement real — si la tool declara scopes y el binding no los
  concede, se deniega.
- **Escalación v1**: `_migrate_legacy_escalation` copia `policies.escalation.triggers`
  a `AppSettings.escalation_config` antes de depurar (sin pérdida silenciosa).
- **Bajos**: clamp de `temperature`/`maxToolCallsPerTurn`, `rag.minScore` invertido a
  distancia (label correcto), `_persona_guard` sin interpolar la frase,
  `_load_history` con `tenant_id` explícito, clave Redis con namespace de tenant.

## Adenda (2026-10-10): `persona.maxLength` es un tope blando

Pendiente de aprobación del dueño (PR a `develop`). La revisó el agente `arquitecto` antes de
escribir código. La forma del contrato no cambia (`maxLength: int`); cambia solo el efecto en runtime.

**Caso.** En los journeys del asistente de SolversHub (HU-SH-08, `evals/journeys.py --tenant solvershub 01
--k 4`, 2026-10-09), "¿qué planes tienen y cuánto cuestan?" escaló 1 de 4 veces: el modelo listó los 4
planes, pasó de 500 caracteres dos veces seguidas y el turno escaló y pausó el bot. Un exceso de largo no es
una afirmación falsa, y escalar una consulta válida pierde ventas.

**Decisión.**
- `persona.maxLength` es una guía de estilo, no un guardrail. Nunca escala, nunca pausa el bot y nunca
  responde neutral (`verifying`). `0` lo apaga, y el negocio puede subir su valor.
- Se mide sobre el borrador que escribió el modelo (después de `strip_markdown` y de quitar links sin
  respaldo), sin los `_safe_append` del servidor.
- Se evalúa **al final**: después de `forbiddenPhrases`, del verificador (ADR-0119) y de los guardrails de
  packs. Un borrador que falla algo de eso sigue el camino de siempre (`guardrail_max_retries`,
  `guardrail_fail_action`).
- Tiene **un** reintento propio, fijo, que no toca `guardrail_retries` ni lee `guardrail_fail_action`: esos
  son de veracidad (ADR-0092, ADR-0113 §4).
- **El reintento de largo nunca empeora el resultado.** El borrador largo ya verificado se guarda. Si el texto
  acortado falla una verificación dura (p. ej. redondea o inventa un precio), se entrega el borrador largo.
  Si pasa, se entrega el acortado, siga largo o no.
- Solo se reintenta si queda una vuelta del bucle (`maxToolCallsPerTurn`) y presupuesto
  (`budgetUsdPerConversation`). Si no, el reintento terminaría en `max_iterations` (escala) o en el cierre
  por presupuesto, y la respuesta se entrega sin reintento.
- La instrucción del reintento es la sección `persona_max_length` del playbook `respuestas` (invariante 3),
  con `{max_length}` reemplazado por el entero del spec. En código queda solo el texto de respaldo, igual al
  que había. La sección se agrega con la próxima regrabación de las evals: `respuestas` entra en el system
  prompt de todos los negocios y cambiarlo invalida todas las grabaciones (adenda de ADR-0119).
- **Rastro:** cada respuesta entregada por encima del tope deja una fila en `audit_log`
  (`actor = core:persona`, `action = persona_max_length_excedido`) con `largo`, `tope` y `entregado`
  (`reintento`, `guardado` o `sin_reintento`), sin texto. Es un dato por turno: HU-AOS-10 lo mueve a
  `turn_outcomes` cambiando solo `_registrar_largo_excedido`, como `registrar_veredicto`.
- El envío ya parte la respuesta en burbujas según `split_style`. Como ahora puede llegar con miles de
  caracteres, ninguna burbuja pasa el límite técnico de WhatsApp (4096): también se parten la cola que
  junta el tope de burbujas y un párrafo enorme.
- La regla declarativa `max_length` de `extensions["guardrails"]` (ADR-0051 §3) **no cambia**: es el tope
  duro que un negocio pide de forma explícita, con su `action`.

**Descartado.** Recortar por oraciones (pierde justo lo que el cliente pidió, p. ej. el precio del cuarto
plan, y puede dejar una afirmación a medias). Subir el default de 500 (el número sirve para WhatsApp: el
problema era la consecuencia). Hacerlo configurable por negocio (YAGNI: `0` y el valor ya lo controlan).

**Qué haría que revisáramos esto:** que `persona_max_length_excedido` aparezca en más del 10 % de los turnos
de un negocio (su tope no le sirve) o quejas de mensajes demasiado largos.

**Código:** `core/orchestrator/loop.py` (`_persona_frase_prohibida`, `_persona_excede_largo`,
`_instruccion_largo`, `_registrar_largo_excedido`; se retira `_persona_guard`),
`core/gateway/message_splitter.py`. Tests: `tests/integration/test_persona_largo_loop.py`,
`tests/test_agent_spec.py`, `tests/test_message_splitter.py`.

## Adenda (2026-11-09): la confirmación no se concede en el mismo turno y tiene un piso en código

Pendiente de aprobación del dueño (HU-ARCH-36). La revisó el agente `arquitecto` antes de escribir código. La
forma del contrato no cambia. **Revierte** la corrección de arriba sobre `requiresConfirmation`: la repetición
dentro del mismo turno ya no cuenta como confirmada.

**Caso.** `requiresConfirmation` estaba en 0 de 71 versiones de agente, 0 de 18 specs y 0 de 74 releases de test,
y aun activado el modelo podía pedir la confirmación y concedérsela sin que el cliente escribiera nada.

**Decisión.**
- Una acción pide confirmación si su binding lo dice **o** si la tool registrada es `sensible`. Un binding en
  `false` no quita ese piso, y el panel lo mostrará como «no requiere» en esas tools hasta que se ajuste.
- Lista inicial: `confirmar_cotizacion`, `cob_registrar_abono`, `sub_cancelar`, `sub_cambiar_plan` y
  `cancel_calendar_event`. La venta confirma una vez, sobre el total: `crear_pedido` exige la cotización aceptada y
  `confirmar_pago_pedido` solo genera el link.
- El pendiente guarda el id del último mensaje del cliente. Solo vale si llegó un mensaje posterior y la pregunta
  salió en el turno inmediatamente anterior (`core/kernel/confirmacion_pendiente.py`).
- El pendiente vigente entra al bloque dinámico como dato, porque el historial es solo texto y el modelo no vería
  los argumentos que debe repetir.
- `confirmation_required` deja de ser evidencia para el verificador y los guardrails, también en el camino del
  motor: la acción no ocurrió.
- Aplica a todo lo que el motor no gobierna: legacy, v3 en sombra y v3 sin tarea en foco o en acciones del core que
  no son puerta de un procedimiento. La acción gobernada sigue con la confirmación del motor.

## Adenda (2026-12-22): el «sí» a la pregunta que hizo el agente

**Estado:** propuesta; el dueño pidió evitar la segunda pregunta en las visitas (2026-12-22). La aprueba al aceptar el PR.

**Caso.** En el chat web de test el agente de Inmobiliaria preguntó «¿Confirmas la visita…?» sin llamar la acción. El cliente dijo «Sí», y esa primera llamada abrió el pendiente: se le preguntó otra vez lo mismo.

**Decisión.** La primera llamada de una acción que pide confirmación ejecuta solo si se cumple todo; ante cualquier duda o error se pregunta como siempre:
- la tool define `MCPTool.ya_preguntada` y reconoce en lo último que escribió el agente la misma acción con los mismos datos;
- todo lo que el cliente escribió después es un «sí» directo (`es_si_directo`); «confirmo el pedido» o «acepto los términos» no valen;
- cada salida desde el mensaje anterior del cliente es del agente y está enviada (un aviso automático también entra en el texto que revisa la tool);
- no hay otra acción esperando respuesta y ese «sí» no confirmó ya otra acción (`confirmation_used_by`) ni algo del motor (`task_events`);
- bajo el bloqueo de la conversación, ese «sí» sigue siendo lo último que dijo el cliente.

**Alcance.** Solo `inmo_agendar_visita` e `inmo_reprogramar_visita`. Cancelar es irreversible y siempre lo pregunta el sistema: el core ignora `ya_preguntada` si la acción no es `write`.

**Qué pregunta vale** (revisión de seguridad). La pregunta completa tiene que ser una de las formas cerradas («¿confirmas la visita…?», «¿la agendo así?», «¿confirmas el cambio?») y el mensaje tiene que decir cuál inmueble; no basta con que mencione «agendar».

**Queda abierto.** El pendiente normal guarda la posición del horario, no la hora: si la lista cambia entre la pregunta y el «sí», puede agendarse otra (ya pasaba antes). Y lo que alguien del equipo escribe desde su celular no se guarda: un «sí» dirigido a esa persona puede validar la pregunta anterior del agente.

**Riesgo aceptado.** La evidencia es un texto que escribió el modelo. Lo acota que la fecha, la hora y el inmueble se comparan con lo que el servidor tiene ofrecido.

**Caducidad.** Es un puente: el campo se retira cuando exista el procedimiento `agendar_visita` (ADR-0156), que pregunta con el resumen del servidor. El agente `arquitecto` recomienda ese camino y no extender este a otras tools.

## Segunda adenda (2026-12-22): la pregunta la hace el sistema

**Estado:** propuesta; el dueño eligió este comportamiento («Pregunta el sistema»). La aprueba al aceptar el PR.

**Caso.** En la prueba real siguiente el agente escribió «…para visitar el apartamento de Palermo. ¿Confirmas?» sin llamar la acción. La adenda anterior no reconoció el inmueble (no estaba el título completo) y el cliente tuvo que decir «Sí» dos veces. Mientras la pregunta la escriba el modelo, siempre habrá una redacción que no se reconozca.

**Decisión.** Una tool `sensible` y `write` puede definir `MCPTool.pregunta` (`core/kernel/pregunta_del_sistema.py`). Sin tarea del motor en foco:
- si el cliente elige con claridad algo que el servidor le acaba de ofrecer, el turno sale con la pregunta del servidor, sin llamar al modelo, y deja el pendiente abierto;
- si el modelo llama la acción y queda esperando, sale esa misma pregunta en vez de la suya;
- si el cliente contesta «sí» a secas y lo último que leyó es esa pregunta, el sistema llama la acción con los argumentos preguntados; el modelo solo escribe el cierre: su prompt ya no trae la acción por confirmar y, si la repite, recibe el mismo resultado. Antes se redacta otra vez: si el texto cambió (otra hora, inmueble retirado) o no se puede comprobar, el pendiente se descarta y se vuelve a preguntar, también si es el modelo quien repite la llamada. Y si entró otro mensaje después del «sí», no se ejecuta.

La compuerta no cambia: todo pasa por `confirmacion_pendiente.resolver_llamada`, con sus permisos y su auditoría. Ante una duda o un error, sigue el modelo como antes.

**Alcance.** `inmo_agendar_visita` e `inmo_reprogramar_visita`. Los textos son configuración del pack. Funciona con los agentes ya publicados.

**Por qué no el procedimiento `agendar_visita` todavía.** Habría que agregarlo a cada agente y publicarlo, y seguiría dependiendo de que el modelo lo inicie y anote el horario, que es el paso que falló. Sigue siendo el destino de ADR-0156; cuando exista, `pregunta` y `ya_preguntada` se retiran de estas tools.

**Cierra** el riesgo que quedaba abierto arriba (el pendiente guarda la posición y no la hora) para las dos acciones.

**Sigue abierto** el riesgo de la adenda anterior: lo que el equipo escribe desde su celular no se guarda, y un «sí» dirigido a esa persona puede contestar la última pregunta del agente. Ahora pesa más, porque el modelo no lee la conversación antes de ejecutar.

## Adenda (2027-01-01): el agente preguntó sin llamar la acción

**Estado:** propuesta; el dueño pidió quitar la segunda pregunta al cancelar una cita (2027-01-01). La aprueba al aceptar el PR.

**Caso.** En dos pruebas con IA real en test, el agente canceló una cita de dos formas. En una llamó `cancel_calendar_event`, preguntó y ejecutó con el «sí». En la otra escribió «¿Confirmas que cancelo tu cita…?» sin llamarla: el «sí» del cliente abrió el pendiente y se le preguntó otra vez.

**Decisión.** Una tool `sensible` puede declarar cómo se ve esa pregunta (`MCPTool.pregunta_propia`, un patrón). Si la respuesta final del modelo la contiene y no llamó la acción en el turno, el bucle le da un aviso interno, una sola vez por turno, para que la llame. El pendiente queda abierto, el modelo escribe la pregunta con lo que llamó y el «sí» siguiente pasa por la compuerta de siempre.

**Candado.** Desde el aviso hasta el final del turno, `resolver_llamada(solo_abrir=True)` abre o renueva el pendiente y nunca confirma, tampoco para una acción que permitiría el recorrido en foco: la llamada la pidió el sistema, no el cliente.

**Lo que no cambia.** Lo irreversible lo sigue confirmando el sistema: `ya_preguntada` y `pregunta` siguen siendo solo para `write`. El texto del modelo nunca cuenta como confirmación; un patrón que acierta de más abre una pregunta, no ejecuta. Las reglas para confirmar un pendiente son las mismas de antes.

**Alcance.** Solo `cancel_calendar_event`, sin tarea del motor en foco. Funciona con los agentes ya publicados y no cambia el prompt ni el esquema de las tools. El aviso vive en el playbook del kernel `confirmacion-pendiente`.

**Límite.** Cuesta hasta dos llamadas más al modelo, solo en ese turno, y necesita el motor de procedimientos (todo negocio lo tiene, ADR-0191). El modelo puede ignorar el aviso, o repetir la llamada con otros argumentos: entonces se pregunta dos veces, como antes.

**Alternativas descartadas.** Aceptar el «sí» a la pregunta del modelo (`ya_preguntada`) para algo irreversible; reforzar el playbook, que ya lo dice y falló una de dos veces; un procedimiento `cancelar_cita`, que sigue siendo el destino y exige publicar cada agente.
