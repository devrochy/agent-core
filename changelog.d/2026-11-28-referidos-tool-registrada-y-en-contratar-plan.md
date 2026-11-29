## Referidos: la tool se registra en el host y llega a las etapas de `contratar_plan` (2026-11-28)

- HU-REF-14 (SPEC-55). La grabación de los journeys 12-15 de solvershub (pass@1 6 %) dejó dos defectos.
  **1) La tool no existía al ejecutar:** `registrar_codigo_de_referido` estaba en `declared_skills` del pack de
  Suscripciones (solo alimenta el catálogo y el manifiesto) pero `on_activate` nunca la registraba en el host, así que
  `mcp_host.get_tool` devolvía `None`: no se ofrecía al modelo y el loop respondía «no está disponible para este tenant»
  aunque el binding la concediera. Ahora `SubscriptionsModule.on_activate` hace `host.register_skill(ReferidosSkill())`.
  Quién la ve no cambia: binding v3 explícito del master, predicado de vendedor y canal `test` → `no_disponible`.
  **2) La regla no llegaba al turno:** con una tarea en foco el motor solo ofrece las acciones de la etapa (más el
  core), y la tool no estaba en ninguna, así que dentro de `contratar_plan` el modelo no podía llamarla ni preguntar
  «¿alguien te recomendó?». `contratar_plan` 2.3.0 la agrega a las etapas `elegir_plan`, `cotizar` y `datos` (no a
  `confirmar`/`pagar`: `atribucion` rechaza con un alta en curso); se ofrece solo a un agente con el binding. La
  descripción de la tool lleva la regla (código en el primer mensaje → llamarla; si no, preguntar UNA vez; no inventar
  ni sugerir; no revelar al referidor ni si el código existe; no condicionar la venta).
- Pack de Suscripciones 0.12.0 y lock de versiones actualizado. Sin migración.
- Falta (con OK del dueño): republicar el agente de planes de solvershub en test y regrabar los journeys 12-15.
