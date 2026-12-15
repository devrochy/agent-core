# ADR-0226 — Cambiar un dato antes de confirmar: el error del motor enseña el camino

- **Estado:** aceptado el 2026-12-07 por decisión del dueño (propuesto el 2026-12-05 en agent-core#1043). HU: HU-AOS-106 (SPEC-26).
- **Fecha:** 2026-12-05
- **Nota de estado (2026-12-07):** el cambio de texto ya está en `develop` (agent-core#1045, commit 3e219092), mergeado antes de que este ADR se aceptara y **sin medir**: la medición del punto 4 sigue pendiente y el despliegue en test espera el OK del dueño. Si Estándar baja de 1,00 o Avanzado no llega a 0,85, se revierte ese commit.
- **Contexto de la decisión:** el gate de pass^k rechazó el nivel Avanzado (`deepseek-v4-pro`) en el agente
  `suscripciones` de solvershub: pass^k 0,33 contra 1,00 de Estándar (`deepseek-flash`), con la misma release, los
  mismos packs y el mismo cliente simulado. Es el requisito que la adenda de ADR-0225 pone para encender
  `NIVEL_IA_NEGOCIO_ENABLED` (HU-CFG-18).
- **Relacionado:** ADR-0113 (motor de procedimientos y comandos), ADR-0117 (gate de pass^k), ADR-0210 y ADR-0225
  (nivel de IA). No cambia `@agentcore/contracts` (invariante 4), ni el esquema, ni el modelo multi-tenant.

## Contexto

Hechos medidos el 2026-12-05 (gate en test y tres corridas locales con el stack efímero; la conversación de los
intentos fallidos se pudo ver gracias a agent-core#1042):

1. **El fallo es siempre el mismo escenario.** `procedimientos/02-cambia-de-plan-antes-de-confirmar` (el cliente pide el
   Premium mensual, ve el resumen y dice que mejor quiere el anual). Falló 4 de 4 en el gate; el 01 (compra sin
   cambios) falló 1 de 4 y el 05 (solo informar) 0 de 4.
2. **Estándar lo resuelve, Avanzado no.** Control local con la misma configuración: flash 4/4 (01 y 02, k=2);
   v4-pro 2/4 (01: 2/2; 02: 0/2). Mismos playbooks, mismo procedimiento, temperatura 0,3 en ambos; el router de
   dificultad no actúa con tools; la política de riesgo enciende `thinking` en la etapa `pagar` para los dos.
3. **Qué hace Avanzado.** Tras ver el resumen, en vez de guardar el cambio con el comando `actualizar_tarea`
   (`slots: {plan_code: …}`, que rebobina el recorrido a `cotizar` y recalcula solo), llama
   `sub_cotizar_inscripcion` con `plan_code="PREMIUM-ANO"`. El motor lo rechaza con `argumento_ligado`:

   > El valor de {dato} no coincide con el dato vigente del recorrido. Usa el de la tarjeta de estado u **omítelo**: el
   > sistema lo completa.

   El modelo obedece la segunda mitad: omite el dato, la cotización vuelve con el mensual, y el ciclo se repite
   hasta seis veces. Después hace una de tres cosas: llama `escalate_to_human` (`reason=solicitud_cliente`; es el
   «relevo» del gate), se queda sin turnos, o termina diciendo que la inscripción «quedó confirmada» sin haber
   llamado `sub_inscribir`.
4. **Un intento de Avanzado sí usó `actualizar_tarea`** y pasó (rebobinó a `cotizar`, mostró el resumen del anual,
   inscribió). El comando está ofrecido en la etapa `confirmar`; el problema es que el mensaje de error no lo nombra.
5. **Una prueba solo de texto del procedimiento no bastó.** Se probó añadir `sub_cotizar_inscripcion` a la etapa
   `confirmar` y pedir «vuelve a cotizar con el plan nuevo»: arregló el resumen obsoleto, pero llevó al modelo a
   reintentar con `plan_code` en la tool y apareció el mismo bucle (1/2 en el 02). Pedir «vuelve a cotizar» sin
   nombrar el comando es lo que provoca el error.

## Decisión

Cambios de texto y de una lista de frases, sin código nuevo en el motor. Todos viven en archivos versionados
(invariante 3).

### 1. El error `argumento_ligado` nombra las dos salidas

`core/playbooks/kernel/motor.md`, sección `argumento_ligado`: el texto explica que hay dos casos:

- si el cliente **pidió cambiar** ese dato, se guarda con `actualizar_tarea` (con sus mismas palabras) y el recorrido
  vuelve solo a la etapa que corresponde; no se pasa como argumento de otra acción;
- si no, se usa el de la tarjeta de estado o se omite.

Es el cambio de mayor efecto: aplica a todo procedimiento y a todo modelo, y corrige una instrucción que hoy empuja a
Avanzado al camino equivocado.

### 2. La etapa `confirmar` de `contratar_plan` nombra el comando

`contratar_plan` 2.5.0 (`pack_subscriptions` 0.15.0): el objetivo de la etapa `confirmar` dice que si el cliente
cambia de plan (o de código de promoción) antes de confirmar, se guarda el cambio con `actualizar_tarea` y se
muestra el resumen nuevo; y que, al confirmar el cliente, se llama `sub_inscribir` (y `sub_link_pago` si paga en
línea) en el mismo turno, sin anunciar «procedo a inscribirte». **No se agrega `sub_cotizar_inscripcion` a las
acciones de `confirmar`** (el punto 5 del contexto).

### 3. Una frase más en `claims` de estado

En `contratar_plan.claims`, la afirmación de estado (que exige `slot:subscription_id`) incluye «inscripción quedó confirmada» y
«suscripción quedó confirmada» (las frases que quedaron en agent-core#1045) además de las frases actuales. Así «tu inscripción quedó confirmada» sin que `sub_inscribir` haya
tenido éxito lo frena el verificador en vez de llegar al cliente.

### 4. Medición y criterio de aceptación

Local con `--modelo-asistente deepseek-v4-pro` (k = 4; escenarios 01 y 02), después el gate real en test con k = 4.
Se acepta si Avanzado llega a pass^k ≥ 0,85 y Estándar sigue en 1,00, con el replay de cassettes en verde. Si no
llega, se vuelve a este ADR y la salida es la alternativa D.

## Alternativas

| Alternativa | Qué hace | Por qué sí / por qué no |
|---|---|---|
| **A. Solo texto: error y objetivo (esta decisión)** | Los tres cambios de arriba | Barata, sin tocar el motor, cubre el fallo medido y su causa; se mide con el mismo gate. **Elegida.** |
| B. Que el motor aplique el cambio solo | Si el valor distinto aparece en lo que dijo el cliente, el motor guarda el dato y rebobina | Más robusta, pero rompe «el LLM propone y el kernel decide» y la regla de que el modelo no corrige solo (revisión de seguridad de ADR-0113); es un cambio de contrato del motor. Se reconsidera solo si A no alcanza. |
| C. Poner `sub_cotizar_inscripcion` también en `confirmar` | Más acciones en la etapa | Medido: no resolvió y reintrodujo el bucle. Descartada. |
| D. No ofrecer Avanzado en Suscripciones | El gate ya lo rechaza; el negocio queda en Estándar | Cero riesgo, pero Avanzado no se puede prometer en el recorrido que más importa. Plan B de A. |
| E. Cambiar el escenario | Quitar el cambio de plan del 02 | No: el cambio de opinión es lo normal en una venta y el fallo es real. |

## Consecuencias

- **Afecta a todos los modelos y procedimientos** por el texto del error: por eso el criterio exige que Estándar siga
  en 1,00 y que el replay no cambie (los cassettes no incluyen el texto del error del motor; se verifica).
- **Versiones:** `contratar_plan` 2.4.0 → 2.5.0 y `pack_subscriptions` 0.14.0 → 0.15.0 (las versiones de pack son
  inmutables por hash: no se reutiliza un número ya registrado en una base). Las releases vigentes no cambian hasta
  su próxima construcción.
- **Costo de la medición:** ≈ 0,2 USD local y ≈ 0,11 USD por nivel en el gate real; ambos con OK del dueño.
- **Lo que no resuelve:** el hallazgo de `agenda` aprobada sin cobertura (HU-CFG-18) y la política de `thinking` en la
  etapa de riesgo alto. Quedan aparte.
