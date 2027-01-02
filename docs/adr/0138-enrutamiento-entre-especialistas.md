# ADR-0138 — Enrutamiento entre especialistas: tarea en foco, reglas, disparadores léxicos y modo sombra

- **Estado:** propuesto (HU-AOS-17, 2026-10-18; decisiones revisables por el dueño marcadas abajo)
- **Fecha:** 2026-10-18
- **Contexto:** SPEC-26 (D-AOS-8, design §5.2 y §7.1, R3), HU-AOS-17 (#378). **Usa:** ADR-0112 (banderas y
  ledger del Coordinador), ADR-0113 (KernelSpec `routing`, `procedure/1` `triggers`), ADR-0117 (adendas HU-AOS-15
  y HU-AOS-16: `elegir_foco` y dueño de la conversación), ADR-0118 (procedimientos por agente).

## Contexto

Hasta HU-AOS-16 la release de una conexión podía traer varios especialistas, pero el turno siempre lo atendía
el de `elegir_foco` (dueño vigente → `is_default` → `routing.defaultAgent` → único) y `core_decisions.route_source`
era siempre `default`. El KernelSpec ya traía `routing` (reglas sin regex, umbrales de disparadores, coprocesador,
estabilidad del dueño, `shadowMode`) y cada `procedure/1` sus `triggers.examples`, pero nadie los leía. No hay
embeddings en producción (P-19, R-AOS-11) y la tanda no permite gastar LLM.

## Decisión

1. **Router del kernel** (`core/kernel/router.py`), sin LLM, llamado por `release_del_turno.asignar` bajo el lock
   de la conversación. Orden:
   1. **Tarea en foco** (activa, posición 0): atiende su `owner_instance_id` (o quien declara su procedimiento),
      sin puntuar el texto (`task`). Solo una regla con `when.flowStage` sobre esa etapa la adelanta.
      *Decisión revisable:* se desvía del pseudo `prepare` de design §7.1 (que evalúa reglas aunque haya tarea);
      así una regla como «cliente en mora → cobranza» no le quita una venta en curso a Ventas. La digresión
      con dos tareas es de HU-AOS-20.
   2. **Reglas** (`routing.rules`), la primera que cumple todas sus condiciones (`rule`, `rule_id`, confianza 1):
      `interactivePayloadPrefix`, `keywordAny` (frase normalizada completa), `customerFact` (hecho vigente de
      `memory_facts` escrito por el sistema: se excluye `source = 'agent'`, lo que el modelo extrajo de lo que
      dijo el cliente, invariante 7), `flowStage`, `channel`, `withinHours` (zona del negocio). `agent` → ese especialista;
      `start` → el especialista que declara el procedimiento, y **el motor** lo inicia con `_iniciar` al empezar
      el turno (`ContextoMotor.al_empezar_turno`), después de las políticas, con sus guardas de salud del pack y
      de tarea en curso. El router nunca escribe tareas. El payload del botón llega por Redis
      (`aos:ruteo:payload:{negocio}:{conversación}`, 2 min, GETDEL): lo guarda `entrada_sin_llm` solo con el
      ruteo encendido. El motor solo inicia un procedimiento que el agente del turno declara. El `started` de esa tarea queda con `turn_id` NULL (como las confirmaciones al empezar:
      la cabecera del turno se escribe después; ADR-0112 lo admite). Reaplicar el payload a la tarea nueva
      (llenar el dato del botón) queda fuera de alcance.
   3. **Disparadores** (`trigger`): con un candidato ≥ `strongScore` y `margin` sobre el segundo, atiende el
      especialista que declara ese procedimiento. No inicia nada: el hilo elige con `iniciar_procedimiento`.
   4. **Por defecto** (`default`): `elegir_foco` de siempre.
   - **Estabilidad:** una regla o disparador que cambiaría al dueño vigente no lo cambia si en los últimos 6
     turnos enrutados ya hubo `maxOwnerChangesPer6Turns` cambios (se consulta `core_decisions` solo en ese caso;
     el ledger es best-effort y puede contar de menos).
   - Cambiar quién atiende **no es un handoff** (HU-AOS-19): se escribe `conversations.active_agent_instance_id`
     y `owner_since` como en HU-AOS-15. Un episodio nuevo suelta al dueño.
2. **Disparadores léxicos, no embeddings** (`core/kernel/disparadores.py`). *Decisión revisable (respuesta
   provisional a P-19):* puntaje determinista sobre los ejemplos y la descripción de cada procedimiento más los
   `procedures[].overrides.examples` del agente: normalización, equivalencias y vacías del playbook del kernel
   `disparadores` (invariante 3), raíz de 5 letras, pesos IDF y media geométrica 0,6/0,4 de cuánto del ejemplo
   dice el texto y cuánto del texto explica el ejemplo. `triggers.embeddings = true` del contrato se ignora y
   `trigger_embeddings` sigue vacía. El índice se arma una vez por release (inmutable, en la caché de
   `ReleaseCongelada`). Golden `evals/ruteo/golden.jsonl` (80 casos, 11 escritos después del ajuste):
   precisión 1,00 en los cinco procedimientos; recall 0,85–1,00 (contratar_plan 11/13 = 0,846, bajo la meta de
   0,85 de R3 por nombres de plan que ningún ejemplo trae). Se sube con ejemplos en el pack o en el agente.
3. **Coprocesador no implementado**: exige LLM; con los valores por defecto (`whenCandidatesAbove` 8 >
   `maxCandidates` 6) nunca aplicaría. Queda pendiente con P-16.
4. **Bandera `tenants.aos_routing`** (`off` | `shadow` | `active`, por defecto `off`; migración 0094), del master,
   con `CHECK (aos_routing = 'off' OR aos_runtime = 'v3')`. Orden de encendido de ADR-0112 ampliado:
   `AOS_CONNECTION_ROUTING` → `aos_runtime = v3` → (`aos_procedures`) → `aos_routing`; `migrar-a-v3 --volver`
   la apaga en el mismo UPDATE. `routing.shadowMode = true` de un KernelSpec solo baja `active` a `shadow`.
   CLI: `agent-core db ruteo --tenant X --modo …` (rol dueño). Con `off`: ni una consulta ni un Redis más; el
   gate en replay no cambia.
5. **Modo sombra en `core_decisions.shadow_route`** (jsonb, migración 0094; `CHECK` gemelo de
   `ck_core_decisions_routed`, `NOT VALID` hasta el contract). `route_source` es siempre lo que pasó de verdad
   (en sombra, `default`); `shadow_route` guarda la decisión sin texto del cliente (`agent_key`, `instance_id`,
   `route_source`, `rule_id`, `procedure_id`, `start`, `confidence`); `candidates` (lo que vio el router) va en
   los dos modos. Las columnas del router solo se escriben en turnos `routed`. Reporte:
   `agent-core db reporte-ruteo --tenant X --dias 7`: precisión y recall por procedimiento frente al primer
   procedimiento iniciado entre ese turno y el siguiente. **Precondiciones:** hay verdad solo con
   `aos_procedures`; y como `iniciar_procedimiento` ofrece solo los del agente en foco, la medida es justa si el
   agente por defecto los declara todos (el General).
6. **Dueño de la tarea:** `ContextoMotor._iniciar` escribe `owner_instance_id` = el especialista del turno.
   Efecto aceptado: en un negocio v3 con procedimientos cambia también `memory_facts.written_by_instance_id` de lo
   que consolida esa tarea, aunque el ruteo esté en `off` (dato, no prompt).
7. **El build valida el ruteo** (`ErrorDelBuild('ruteo_invalido')`): `rules[].agent` es especialista de la
   conexión y `rules[].start` lo declara algún especialista. `defaultAgent` no se exige.

## Contrato de `routing` para los presets (HU-AOS-46)

Fuente única: el **KernelSpec del Coordinador** (`kernelspec/1`, `routing`), que la release congela por su
`agent_version` (componente `core` del manifiesto `release/2`). No hay un campo nuevo en el manifiesto.

```json
"routing": {
  "defaultAgent": "ventas",
  "rules": [
    { "id": "boton_plan", "when": { "interactivePayloadPrefix": "plan:" }, "start": "pack_commerce.contratar_plan" },
    { "id": "cliente_en_mora", "when": { "customerFact": { "namespace": "cobranza", "key": "en_mora", "equals": true } }, "agent": "cobranza" }
  ],
  "triggers": { "minScore": 0.45, "strongScore": 0.80, "margin": 0.15, "maxCandidates": 6 },
  "owner": { "maxOwnerChangesPer6Turns": 2 },
  "shadowMode": false
}
```

- `rules[].agent` = `agents.key` de un especialista instanciado en la conexión; `rules[].start` = id de un
  procedimiento que declara (en `procedures`) algún especialista de la conexión. Si no, el build falla.
- El **dueño de un procedimiento** es el especialista que lo declara en `procedures`. Si lo declaran varios
  (con los presets v2 el General, por defecto, declara también los de Ventas, Agenda y Suscripciones), gana el
  **más específico**: el que declara menos procedimientos; entre empatados, el dueño vigente, luego el que no es
  el agente por defecto, luego por key. *Decisión revisable, conservadora:* no se quita nada al General (sigue
  atendiendo lo que solo él declara y los saludos); solo deja de «ganar» los procedimientos que un especialista
  también declara.
- Ejemplos propios de un agente: `procedures[].overrides.examples` del AgentSpec v3 (suman a los del pack).
- `is_default` de la instancia y `defaultAgent` siguen siendo dos fuentes; gana `is_default` (adenda HU-AOS-16 de
  ADR-0117). Un preset coherente pone los dos iguales. **No se unifican en esta HU** (revisable): hacerlo exige
  que el build rechace la diferencia (rompería a un dueño que cambió `is_default` por la API sin publicar el
  Coordinador) o reescribir el KernelSpec al cambiar la instancia (otra versión del Coordinador por cada
  cambio). Lo conservador es que `is_default` sea la fuente por conexión y `defaultAgent` solo el respaldo de una
  `release/1`; retirarlo del contrato va con el próximo major de `kernelspec`.
- Verificado de punta a punta con el preset `suscripciones` v2 (`presets-v2 --aplicar`): las reglas `preset_*`
  (`keywordAny`) pasan el build y «quiero agendar una demo» la atiende Agenda (`rule`); sin palabra de regla,
  «¿tienen espacio el jueves?» también (`trigger`), aunque el General declare `agendar_cita`.
- Encender: `agent-core db ruteo --tenant X --modo shadow`; una semana y `reporte-ruteo` antes de `active`.

## Consecuencias

- `route_source ≠ default` y `active_agent_instance_id` del especialista elegido con `aos_routing = active`;
  `focus_task_id` con la tarea de una regla `start`. Con `off`, idéntico a HU-AOS-16.
- Costo: sin LLM; 1 lectura de la tarea en foco por turno con el ruteo encendido, más hechos u hora local solo si
  alguna regla los usa y el conteo de estabilidad solo si cambiaría el dueño.
- **Pendientes:** embeddings y `trigger_embeddings` por release (P-19, cuando el golden lo justifique); coprocesador
  (P-16); la ventana de 7 días en sombra (operación); el DDL de design §4.3 (`shadow_route`, `aos_routing`) en
  solvershub-docs; ~~panel del master para la bandera~~ (hecho: adenda HU-AOS-15 de ADR-0112, 2026-10-20).

## Adenda 2026-11-03 — el reporte mide con dos fuentes y no depende de que el agente inicie nada

**Problema.** El §5 comparaba lo que predijo el router con la primera tarea iniciada en esa conversación. En
`shadow` el router no inicia nada: lo inicia el agente por defecto con `iniciar_procedimiento`. Si no lo hace,
«Reales» sale 0 y la precisión 0,00 aunque la predicción sea correcta (visto en `solvershub`: 7 predicciones
correctas, 0 falsas, Reales = 0). Y con `aos_routing = active` no se escribe `shadow_route`, así que el reporte
quedaba vacío justo al pasar a activo.

**Decisión** (`agent-core db reporte-ruteo`, sin cambio de esquema ni de lo que se escribe en `core_decisions`):

1. **Fuente 1, golden de ruteo (verdad por escenario).** Cada frase de `evals/ruteo/golden.jsonl` (movido desde
   `tests/fixtures/ruteo/` para que viaje en la imagen; `--golden` admite un archivo propio) pasa por el router de
   la **release activa** de cada conexión conversacional viva, sin tarea en foco ni dueño, y la predicción se
   compara con el procedimiento esperado. No depende del tráfico, de `aos_procedures` ni de la bandera: sirve en
   `off`, `shadow` y `active`. Un caso con procedimiento esperado aplica si la release lo tiene (si no, es «no
   aplicable»). Uno sin procedimiento esperado («esto no es ningún procedimiento») aplica siempre, pero el
   golden se escribió con un catálogo de procedimientos: si el router elige uno que ese catálogo no tenía (uno
   propio del negocio), el autor no se pronunció y el caso queda «sin verdad», no como falso positivo. Un
   `--golden` propio sin campo `catalogo` se pronuncia sobre todo. Límite: con releases de varios packs, la
   precisión del golden se apoya sobre todo en las confusiones entre procedimientos esperados. Reglas por
   dato del cliente, etapa u horario no se evalúan sin conversación y se listan. Mide la **configuración de
   ruteo** (ejemplos, reglas, umbrales), no el tráfico.
2. **Fuente 2, tráfico real**, con el origen de la predicción indicado:
   - `sombra`: `shadow_route` (como antes);
   - `activo`: un turno `route_source = 'trigger'` (su procedimiento es el primer candidato de
     `core_decisions.candidates`, que ordena por puntaje; el elegido siempre es el primero) frente a lo que inicia
     el especialista al que se enrutó. Las reglas no se miden en activo: la `start` la inicia el motor por
     construcción (acierta por definición) y la de agente no predice un procedimiento; el reporte las cuenta
     aparte. Los turnos de sombra anteriores en la ventana siguen contando.
3. **«Sin verdad».** En el tráfico real, la verdad es un inicio del agente. Una predicción en un turno donde no se
   inició nada ya no es un fallo: es «sin verdad». La precisión es aciertos entre predicciones **con** verdad
   (no medible si no hay ninguna) y el recall sigue siendo aciertos entre los inicios reales. Un falso positivo es
   un turno donde se inició **otro** procedimiento. Límite aceptado: un falso positivo cuyo agente tampoco inicia
   nada pasa por «sin verdad»; para eso está el golden.
4. El reporte imprime las banderas del negocio y una leyenda que dice qué mide cada fuente y por qué una puede
   salir vacía o sin verdad (ruteo apagado; `active`; `aos_procedures` apagada; ninguna conversación inició nada).

La meta de R3 (precisión ≥ 0,90 y recall ≥ 0,85) se evalúa con el golden; el tráfico real es la evidencia de la
conducta y de que el golden se parece al tráfico.

## Adenda 2026-12-22 — el primer mensaje llega al agente que sí hace lo que piden

- **Estado de la adenda:** propuesta, por revisar por el dueño.

**Problema.** Con varios agentes en una conexión, frases naturales («me interesa el plan, ¿cómo me suscribo?», «quiero
agendar para mañana») no llegaban a `strongScore`: atendía el agente por defecto, que negaba lo que otro sí hace.

**Decisión** (paso 3, `core/kernel/router.py::_sin_fuerte`; sin cambio de contrato ni de `routing`). Si ningún candidato es
fuerte en el mensaje entero:

1. Vale el de una de sus partes, si es el único pedido que se detecta (`detectar_intenciones`).
2. Si no se detecta ninguno y la conversación **no tiene dueño**, basta el mejor candidato sobre `minScore`, con
   `margin` sobre el segundo.
3. En los dos casos, nunca se le quita el turno al agente por defecto si él también declara ese procedimiento.

**Límites aceptados.** El reparto sigue siendo léxico. Si el cliente saluda primero, la conversación ya tiene dueño y un
parecido débil no cambia de agente. Pasar la conversación desde el agente por defecto exige cambiar sus instrucciones
y queda fuera.

## Adenda 2026-12-29 — el margen del primer mensaje se mide entre agentes

- **Estado de la adenda:** aceptada por el dueño (2026-12-29, agent-core#1212). Cambia quién atiende algunos primeros mensajes.

**Problema.** «¿Cuál es la diferencia entre el Plan Esencia y el Plan Equilibrio?», con Agenda por defecto, se quedaba en
Agenda. `cambiar_plan` (0,541) y `contratar_plan` (0,513) no se sacan `margin`, pero los dos son de Suscripciones: había
duda sobre el procedimiento, no sobre el agente.

**Decisión** (`core/kernel/router.py::_claro_entre_agentes`; sin cambio de contrato, umbrales ni esquema). Cambia el punto 2 de
la adenda 2026-12-22: en el primer mensaje, `margin` se mide contra el mejor candidato de **otro** agente. El dueño de cada
candidato es el de siempre (el más específico).

1. Un candidato sin dueño cuenta como de otro agente: frena, como antes.
2. Si el agente por defecto declara el mejor candidato o cualquiera de los empatados, conserva el turno.
3. **Un empate elige agente, no procedimiento.** La ruta sale con `route_source = trigger` y `procedure_id` vacío. El hilo del
   agente elige con `iniciar_procedimiento`, como con cualquier disparador, y nada se inicia solo.

**Qué no cambia.** Con la conversación andando, un parecido débil sigue sin mover al cliente. La pila y
`detectar_intenciones` conservan el margen entre procedimientos, porque ellas sí abren tareas.

**Medición** (los 112 casos de `golden.jsonl` y `golden_pila.jsonl`, con un negocio de cinco agentes y cada uno por defecto). Cinco
frases pasan de quedarse en el agente por defecto a Suscripciones, y ninguna va a otro agente: «quiero pasarme al plan
premium», «quiero subir mi suscripción al plan pro», «quiero el plan empresarial», «¿cuánto cuesta el plan premium?» y «¿qué
incluye el plan básico?».

**Límites aceptados.**

- Un negocio con Ventas por defecto que responde él mismo los precios de los planes, sin declarar los procedimientos de
  Suscripciones, deja de atender esas preguntas en el primer mensaje.
- `reporte-ruteo` en tráfico activo sigue tomando el primer candidato como predicción, también en un empate: puede contar como
  falso positivo un turno que llegó al agente correcto. El golden no cambia, porque la ruta va sin procedimiento.
- Dos candidatos **fuertes** del mismo agente con la conversación andando siguen frenándose entre sí.

## Adenda 2027-01-01 — una regla hacia un agente que no está en la conexión queda inerte

- **Estado de la adenda:** aceptada por el dueño (2027-01-02, agent-core#1236). Corrige A-25 del ciclo de pruebas 2027-01-01.

**Problema.** Las reglas son del Coordinador y valen para todo el negocio, pero el §7 las revisa contra cada conexión.
Bastaba con que una apuntara a un agente que atiende en otra conexión para no poder publicar a nadie ahí, y quitar de una
conexión a un agente con regla también fallaba. El router ya ignora esas reglas al atender (`_por_regla`).

**Decisión.** Cambia el §7. El build solo rechaza lo que no existe en el negocio: un `rules[].agent` que no es la key de
ningún agente, o un `rules[].start` que ningún procedimiento habilitado tiene. Lo que existe pero no está en la conexión
queda inerte ahí, como los enlaces A2A, y vuelve a valer al asignar el agente. Se anota `ruteo_regla_inerte` en el registro.

**Límite aceptado.** Una regla hacia un agente archivado también queda inerte, sin aviso al dueño.
