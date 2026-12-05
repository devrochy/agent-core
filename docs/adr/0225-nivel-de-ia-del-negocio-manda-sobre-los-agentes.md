# ADR-0225 — Nivel de IA del negocio: un solo nivel que manda sobre todos los agentes, con excepciones del master

- **Estado:** aceptado (2026-12-04, por decisión del dueño, con la regla de migración del punto 5 tal como está escrita;
  propuesto en agent-core#1039). Pendiente antes del primer PR de código: la medición del costo de aplicar un cambio (ver
  «Antes de escribir código»). El código va en HU-CFG-18 (`solvershub-docs`, SPEC-37, docs#388).
- **Nota de estado:** adenda del 2026-12-05 (medición en test de HU-CFG-18, propuesta): corrige §3 en tres puntos (versión que toma el build, gate y canary opcionales, cobertura del gate) y fija un requisito antes de encender `NIVEL_IA_NEGOCIO_ENABLED`.
- **Nota de estado:** segunda adenda del 2026-12-05 (diagnóstico de por qué Avanzado no pasa el gate): la causa próxima es el relevo, no se guardaba la traza (corregido en agent-core#1042) y el requisito de la bandera se reformula (confirmado por el dueño).
- **Fecha:** 2026-12-04
- **Contexto:** HU-CFG-18, que nace de revisar con el dueño las tarjetas «Cuenta y proveedor» y «Cerebro y modelos» de
  Configuración. Decisiones del dueño (2026-12-04): el nivel es **por negocio**, el plan limita Avanzado, hay **dos niveles** y
  el del negocio **pisa a todos los agentes salvo las excepciones que fije el master**.
  **Usa:** ADR-0117 (releases por conexión, gate y canary), ADR-0206 §6 (`app_settings.agent_defaults`), ADR-0208 (créditos),
  ADR-0211 §4 (el Coordinador tiene su propio nivel) y HU-AOS-79 (el modelo se fija al publicar).
  **Enmienda:**
  - ADR-0210 §1 (el nivel es dato del agente), §3 (el nivel se lee de `agents.nivel_ia` y «cambiar el nivel no hace nada hasta
    publicar») y §5 (quién cambia el nivel).
  - ADR-0223 §1 (alcance «solo agentes nuevos») y §3 («qué hace: el `agents.nivel_ia` inicial de un especialista nuevo»).
  - ADR-0191 §4 («Configuración deja de editar agentes»), solo para el nivel de IA.

## Contexto

Hoy el nivel de IA vive en dos lugares que no se hablan:

1. **Por agente** (ADR-0210 §1): `agents.nivel_ia`, que el dueño elige en la ficha de cada agente (panel#336). Se traduce a
   modelo en `versiones.publicar` con el mapa de `core/llm/niveles.py`.
2. **Valor de partida del negocio** (ADR-0223 §3, HU-CFG-15, agent-core#1032): `agent_defaults.nivel_ia`, que solo fija el
   nivel inicial de un agente nuevo. La tarjeta dice «Esto no cambia tus agentes actuales».

Un dueño Premium con seis agentes que quiere subir de nivel lo repite seis veces, y no tiene un solo lugar para decir qué tan
capaz es su asistente. El nivel es la única palanca de inteligencia que el cliente entiende y la que se conecta con el costo
en créditos del plan (ADR-0208); que valga a medias le quita valor al plan Premium.

ADR-0223 descartó que Cerebro mande sobre los agentes existentes por tres razones: contradice ADR-0191 §4, un cambio de
Configuración saltaría el gate pass^k y el canary (ADR-0117), y republica versiones con costo en créditos. Este ADR responde a
las tres en vez de ignorarlas.

## Decisión

**El nivel de IA es del negocio y manda sobre todos sus agentes especialistas. Cambiarlo publica cada agente afectado y arma
una release candidata por conexión que pasa por el gate y el canary de ADR-0117, sin exención. Solo el master fija excepciones
por agente.**

1. **El nivel del negocio.**
   - **Dónde se guarda:** `agent_defaults.nivel_ia` (`estandar` | `avanzado`), el mismo dato de ADR-0223 §3. Es JSONB: no hay
     migración de datos. Cambia su significado: de «valor de partida» a **nivel del negocio**.
   - **Quién lo cambia:** quien tenga escritura en configuración, con el gate de plan de ADR-0210 §4. Guardar `avanzado` con un
     plan que no lo incluye responde 409 `plan_nivel_ia_not_included` y no escribe nada.
   - **Alcance:** solo los agentes especialistas. El Coordinador conserva el suyo (`recepcion_nivel_ia`, ADR-0211 §4).
2. **Nivel efectivo de un agente.**
   - **Regla:** si el agente es una excepción, vale su `agents.nivel_ia`; si no, vale el nivel del negocio. Función pura nueva
     en `core/llm/niveles.py` (`efectivo(agente, defaults)`), que `versiones.publicar` usa en lugar de leer `agents.nivel_ia`.
   - **Marca de excepción:** columna `agents.nivel_ia_excepcion boolean not null default false` (migración aditiva,
     `backend-design:migration-safety`).
   - **La columna `nivel_ia` se conserva y se mantiene al día:** al aplicar un cambio, el nivel de cada agente que sigue al
     negocio se reescribe con el del negocio. Así la API y el panel que ya leen `agents.nivel_ia` siguen mostrando la verdad.
   - **Agentes nuevos:** nacen siguiendo al negocio (`nivel_ia_excepcion = false`) con el nivel del negocio, degradado a
     Estándar si el plan ya no incluye Avanzado (ADR-0223 §3, sin cambios).
3. **Cómo se aplica un cambio de nivel.**
   - **Qué dispara:** guardar un nivel distinto en el negocio, o pasar un agente de «excepción» a «sigue al negocio».
   - **Es una tarea en segundo plano, idempotente, no una escritura síncrona.** El `PUT` valida, guarda y responde con el
     resumen de lo que se va a aplicar («N agentes»); el trabajo corre aparte y se puede reintentar.
   - **Por agente:** para cada agente que sigue al negocio y cuyo nivel efectivo difiere del de su última versión, llama a
     `versiones.publicar`. Si el contenido y el modelo ya existían, el hash repite una versión anterior y se reusa
     (ADR-0117 §1): volver de Avanzado a Estándar no crea versiones nuevas. Un agente que ya está en el nivel no publica nada.
   - **Por conexión:** con las versiones de los agentes que cambiaron, arma **una release candidata** con
     `releases.build.construir(..., origin="platform")` y la promueve por el gate y el canary de ADR-0117, igual que la
     actualización de habilidades (ADR-0117 §3). Una conversación en curso conserva su release hasta que empieza un episodio
     nuevo (canary sticky, ADR-0117 §4): el cliente final no ve ningún corte.
   - **Sin exención.** `core/releases/referencias_retiradas.py` promueve con `exencion=` porque corrige referencias que ya no
     existen. Un cambio de nivel cambia el comportamiento del modelo y **no se exime del gate**.
   - **Si una conexión ya tiene un canary en curso:** la release se construye pero no se promueve; queda «pendiente» con ese
     motivo, como ya hace ese módulo.
   - **Si un agente no pasa el gate o el canary:** sigue en su versión anterior, el resto sí cambia, y el resultado por agente
     y por conexión (`aplicado` | `pendiente` con motivo | `sin_cambio`) queda visible en la tarjeta con un «Reintentar».
   - **Reintentar es seguro:** cada paso compara el nivel efectivo con el de la última versión antes de publicar, así que
     aplicarlo dos veces no duplica versiones.
4. **Excepciones: solo el master.**
   - **Quién:** el master fija el nivel de un agente concreto en su ficha; eso lo marca como excepción y ningún cambio del
     negocio lo toca. «Seguir al negocio» lo devuelve y dispara la aplicación del punto 3.
   - **El dueño ya no elige el nivel por agente.** `PATCH` del nivel de un agente enviado por un no master responde 403. En la
     ficha ve «Sigue el nivel de tu negocio» o «Excepción del equipo de SolversHub», sin selector. Esto enmienda ADR-0210 §5 y
     retira el selector que HU-BILL-24 puso en la ficha (panel#336).
5. **Lo que ya existe al aplicar este ADR (migración).** Regla determinista, sin publicar nada:
   - Si todos los especialistas de un negocio comparten el mismo nivel, ese nivel pasa a ser el del negocio y ninguno queda
     como excepción.
   - Si difieren, el negocio conserva su valor guardado y los agentes cuyo nivel no coincide quedan como excepción, con su
     nivel actual.
   - **Por qué:** nadie recibe una publicación ni un cobro que no pidió. El master tiene un listado de excepciones con «Seguir
     al negocio» para decidir cuáles pasar.
6. **Plan.** El techo del plan en el turno (ADR-0210 §4) no cambia.
   - **Bajar de plan:** no republica nada. El turno atiende con el nivel que el plan incluye y el valor guardado se conserva.
   - **Volver a subir:** los agentes vuelven a Avanzado sin que el dueño guarde otra vez.
   - **Llave propia (BYOK):** el nivel no decide nada (ADR-0210 §3 y §7). No se publican versiones por cambio de nivel y la
     tarjeta lo dice.
7. **Qué se enmienda, punto por punto.**

   | ADR | Antes | Ahora |
   |---|---|---|
   | 0210 §1 | El nivel es dato del agente; el dueño lo elige por agente | El nivel es del negocio; el agente solo guarda su valor si es excepción |
   | 0210 §3 | `publicar` lee `agents.nivel_ia`; cambiar el nivel no hace nada hasta publicar | `publicar` lee el nivel efectivo; cambiar el del negocio dispara la publicación (punto 3) |
   | 0210 §5 | El gestor solo ve `nivel_ia` y «≈ N créditos» | Igual, y solo el master cambia el nivel de un agente |
   | 0223 §1 | Cerebro son valores de partida; el aviso dice «no cambia tus agentes actuales» | Temperatura, herramientas por turno y presupuesto siguen siendo valores de partida; el **nivel de IA** ya no: es del negocio |
   | 0223 §3 | `agent_defaults.nivel_ia` es el nivel inicial de un agente nuevo | Es el nivel del negocio; el agente nuevo lo sigue |
   | 0191 §4 | Configuración no edita agentes | Sigue sin editar su **contenido**; solo puede pedir publicar el **nivel** por el flujo de releases, con resultado visible |

   ADR-0191 §4 buscaba que Configuración no cambiara agentes «en silencio» (`refrescar_desde_v2`). Esto no lo reintroduce: pasa
   por `publicar`, el gate y el canary, el dueño lo confirma con el costo a la vista y ve el resultado por agente.
8. **Cobro y aviso.** Cada conversación en Avanzado gasta cerca de cuatro veces los créditos de Estándar (ADR-0210 §7). Antes
   de confirmar, el panel dice cuántos agentes cambian y el equivalente en conversaciones del saldo.
9. **Salida controlada.** La aplicación va detrás de la bandera `NIVEL_IA_NEGOCIO_ENABLED` (apagada por defecto, desde el
   panel del master, HU-AOS-15). Con ella apagada, el nivel del negocio se guarda pero no publica nada y el agente conserva el
   comportamiento de HU-CFG-15.

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| Dejar el nivel por agente y un botón «aplicar a todos» | Deja dos fuentes de verdad: el dueño no sabe si el nivel mostrado es el del negocio o el de una ficha vieja |
| Pisar sin gate, con `exencion` como `migrar-referencias` | Cambia el modelo de todos los agentes sin comprobar que siguen pasando pass^k; ese módulo corrige referencias muertas, no cambia el comportamiento |
| Aplicarlo de golpe y síncrono en el `PUT` | Publicar N agentes y construir M releases no cabe en una petición, y un fallo a medias deja el negocio sin resumen ni reintento |
| Pisar también a los agentes que hoy difieren, al migrar | Publica y cobra algo que nadie pidió; ese costo se evita marcándolos como excepción |
| Que el dueño pueda marcar excepciones | Reintroduce el estado ambiguo por agente que este ADR quiere quitar; la excepción es una herramienta del equipo |
| Un tercer nivel («Equilibrado») | El mapa solo tiene dos modelos y la calibración de créditos es de dos niveles (HU-BILL-29); agregarlo exige elegir otro modelo, recalibrar y regrabar el replay |
| Nivel en `AgentModelV3` | Cambia un contrato congelado (invariante 4) para guardar una preferencia que el core resuelve antes de publicar |

## Consecuencias

**Positivas:**
- El dueño elige la inteligencia de su asistente en un solo lugar, con palabras y créditos, sin ver modelos.
- Cambiar de proveedor o de modelo sigue siendo tocar el mapa, sin que el cliente lo note (ADR-0210).
- Un cambio de nivel pasa por el mismo gate y canary que cualquier otra publicación; no hay un camino que los salte.

**Negativas / lo que aceptamos pagar:**
- **Un clic puede publicar varios agentes y multiplicar por cuatro el consumo.** Por eso el aviso previo es obligatorio y la
  aplicación va detrás de una bandera.
- **El gate y el canary pueden gastar créditos.** Quién los paga (el negocio o la plataforma) se fija con la medición de más
  abajo, antes del primer PR de código.
- **El replay de Avanzado** debe grabarse con el LLM real para que el gate lo evalúe (ADR-0210, consecuencias); requiere OK del
  dueño.
- **Negocios Premium que ya tenían agentes en Avanzado por separado** y con niveles mezclados quedan con excepciones hasta que
  el master los pase a «Seguir al negocio».
- **Se retira el selector de nivel de la ficha para el dueño** (panel#336), y la APK instalada no lo tenía.
- **Dos momentos deciden el modelo:** el nivel efectivo al publicar y el techo del plan en el turno. La regla de ADR-0210 §4
  (prioridad al plan) no cambia.

**Antes de escribir código:**
- Medir en test cuánto cuesta aplicar un cambio de nivel a un negocio de seis agentes (créditos del gate y del canary, tiempo)
  y decidir quién lo paga.
- ~~Confirmar con el dueño la regla de migración del punto 5~~ — confirmada el 2026-12-04. El Coordinador queda fuera, como
  está escrito en el punto 1.

**Qué haría que revisáramos esto:**
- Que más del 30 % de los negocios Premium necesite excepciones permanentes: el nivel por negocio no alcanzaría.
- Que el costo del gate al aplicar el cambio supere lo que el plan puede absorber.
- Que se decida un tercer nivel o un segundo proveedor con parámetros que el mapa no puede expresar.

## Impacto en el código

- **`core/llm/niveles.py`:** `efectivo(agente, defaults)`; el resto del módulo no cambia.
- **`core/agents/versiones.py`:** `publicar` usa el nivel efectivo; `crear_agente` deja `nivel_ia_excepcion = false`;
  `_exigir_nivel` queda para el master y para el negocio.
- **`core/agents/defaults_negocio.py`:** el campo `nivel_ia` pasa a documentarse como nivel del negocio.
- **`core/db/models.py` y una migración aditiva:** `agents.nivel_ia_excepcion`, con la regla de migración del punto 5.
- **`core/releases/`:** un servicio nuevo de aplicación (publica por agente y construye y promueve por conexión, sin exención),
  que reusa `build.construir` y `promocion.promover` como ya hacen la actualización de habilidades y `referencias_retiradas`.
- **`core/tasks/`:** la tarea en segundo plano, idempotente y con reintento.
- **`core/api/routers/settings.py`:** `PUT /settings/brain` con el resumen de lo que se aplicará y el 409; lectura del estado
  por agente y por conexión; reintento.
- **`core/api/routers/agents.py`:** el cambio de nivel de un agente, solo master (403 al resto); listado de excepciones.
- **`core/config_registro/`:** el grupo `cerebro` presenta el nivel como del negocio; la bandera `NIVEL_IA_NEGOCIO_ENABLED`.
- **`docs/openapi.json`:** campos nuevos; `oasdiff breaking` sin cambios incompatibles (la API conserva los tres campos de
  modelo vacíos por la APK instalada, ADR-0223 §2).
- **Panel:** sección «Inteligencia» (renombra «Cerebro y modelos»), ficha del agente sin selector para el dueño y control de
  excepción para el master, y «Ajustes técnicos» plegado para el master (HU-CFG-18).
- **Pruebas:** nivel efectivo, excepción, idempotencia, gate sin exención, canary en curso, aislamiento entre dos negocios con
  niveles distintos (`auditor-multitenant`), y migración con niveles iguales y mezclados.

## Adenda (2026-12-05, medición en test de HU-CFG-18): lo que §3 daba por hecho y no es así

**Estado de esta adenda: propuesta.** Los tres cambios a §3 que siguen alteran lo que el dueño aceptó el 2026-12-04 y pasan
a ser parte del ADR cuando él los confirme. Lo medido (punto 1) es un hecho y no necesita confirmación.

### 1. Qué se midió

Con OK del dueño (2 corridas, tope 0,40 USD) se publicó en test, en `solvershub`, un agente en Avanzado desde el contenido de
su última versión, se construyó la release candidata de la conexión web (sin promoverla) y se encoló la medición del gate con
el LLM real (`solicitar_medicion`, k = 4). Después se restauró el negocio. Total gastado: **0,1514 USD**.

| | Corrida 1 | Corrida 2 |
|---|---|---|
| Agente en Avanzado (`deepseek-v4-pro`) | `agenda` | `suscripciones` (el agente por defecto) |
| Release candidata | 26 | 27 |
| Escenarios que corrió el gate | 3, todos de `pack_subscriptions` | los mismos 3 |
| Veredicto | `approved` (pass^k = 1,00) | **`rejected`** (pass^k = 0,33; pass^1 = 0,58; umbral 0,85) |
| Costo (base en Estándar + candidata) | 0,0446 USD (1,51 M tokens de entrada) | 0,1068 USD (1,04 M tokens de entrada) |
| USD por millón de tokens de entrada | 0,030 | 0,103 |
| Duración | unos 3,5 min | unos 5 min |

Detalle de la corrida 2: `01-contratar-premium-mensual` pass^1 = 0,75 y pass^k = 0; `02-cambia-de-plan-antes-de-confirmar`
0 y 0; `05-informar-planes-sin-comprar` 1 y 1. El rechazo cita `pack_subscriptions.contratar_plan`.

### 2. Qué dice sobre §3

1. **El gate midió otra cosa en la corrida 1.** Cambiar `agenda` tocó procedimientos de `pack_calendar`, pero el gate no tiene
   escenarios para ellos y corrió los de suscripciones, que no usan `agenda`. Aprobó sin haber evaluado Avanzado: el costo
   por millón de tokens (0,030 USD) es el de Estándar. **Un cambio de nivel en un agente sin escenarios obtiene un `approved`
   sin cobertura.** Solo la corrida 2, con el agente que sí ejecutan los escenarios, midió Avanzado de verdad.
2. **Avanzado no pasa el gate con los playbooks de hoy.** Con `suscripciones` en `deepseek-v4-pro`, dos de tres escenarios
   bajan de 1,00 a 0,00 y 0,75. No se investigó la causa (los playbooks se afinaron con Estándar; el modo de razonamiento no
   se revisó) y esta adenda no la supone. Es justo el caso que ADR-0210 dejó como motivo de revisión («que Avanzado no mejore
   el gate pass^k»).
3. **El gate y el canary no son obligatorios por defecto.** Ninguno de los 22 negocios de test tiene `evals.gate = "cerrado"`
   (la ausencia es abierta, `core/releases/gate.py`) y en test hubo 144 promociones y una sola medición antes de estas dos, y ningún
   canary (`canary_started`: 0). El canary exige 200 conversaciones y 72 horas de muestra (`canary_evaluacion.UMBRALES`), que un
   negocio pequeño no alcanza. §3 dice que la release se promueve «por el gate y el canary»: eso solo ocurre si el negocio
   cerró el gate o ya tiene un canary en curso.
4. **El build toma la versión de número más alto.** `core/releases/build.py` elige cada agente con `ORDER BY version DESC
   LIMIT 1` salvo que se le pasen `fijadas`, y ningún llamador las usa. `publicar` con un hash que ya existe devuelve esa
   versión vieja sin crear una nueva. Entonces, tras pasar a Avanzado (versión N+1), volver a Estándar devuelve la versión N
   y **la N+1 sigue siendo la que se construye**. §3 dice que volver «reusa la versión que ya tenía, sin versión nueva» y eso
   deja al negocio en Avanzado sin que nadie lo pida. En la limpieza de test hubo que republicar con una marca
   (`extensions.restaurada_tras_medicion_hu_cfg_18`, como hace `referencias_retiradas`) para que ganara una versión Estándar.
5. **Quién paga y cuánto.** El gate corre en un subproceso y su gasto queda en `usage_ledger` con `kind = eval`, contra el tope
   mensual del negocio (`EVAL_TOPE_USD_MENSUAL`, 10 USD por defecto), a cargo de la plataforma (D-SPEC-51-6). Con 0,107 USD
   por conexión medida, aplicar un cambio a `solvershub` (8 conexiones) cuesta **como máximo unos 0,85 USD y unos 40 minutos**
   (la medición toma un candado por negocio y va una tras otra), y solo si el negocio cerró el gate o el master lo pide.

### 3. Cambios a §3 (propuestos)

1. **Aplicar respeta la bandera del gate del negocio.** La aplicación construye la release candidata por conexión y la
   promueve de forma total (ADR-0117 §2). Con el gate cerrado, la promoción responde `gate_pendiente`, encola la medición y
   la conexión queda «pendiente» hasta el veredicto; con el gate abierto, promueve sin medir. El canary solo interviene si la
   conexión ya tiene uno en curso: entonces el cambio queda pendiente y no se promueve. Se quita la frase «por el gate y el
   canary» de §3.
2. **Elegir la versión de cada agente es explícito.** El servicio de aplicación pasa `fijadas` a `construir` con la versión
   que corresponde al nivel efectivo de cada agente, en vez de depender de «la última por número». Para que un `construir`
   normal (del dueño o de una actualización de habilidad) no vuelva al nivel equivocado, `publicar` crea una versión nueva
   con marca en `extensions` cuando el contenido ya existe pero no es la última. Se acepta una versión más por cada cambio de
   nivel; deja de valer «volver reusa la versión» de §3.
3. **El resultado de la aplicación dice la cobertura.** Por cada agente cambiado informa si el gate tenía escenarios que lo
   ejerzan (`con_cobertura` | `sin_cobertura`) y la tarjeta lo muestra («aplicado sin evaluar: este agente no tiene
   pruebas»). Un `approved` de otros procedimientos no cuenta como evaluación del agente.

### 4. Requisito antes de encender `NIVEL_IA_NEGOCIO_ENABLED`

La bandera no se enciende, ni en test ni en producción, mientras Avanzado no pase el gate de al menos el agente por defecto
de un negocio de referencia (`suscripciones` en `solvershub`) con pass^k ≥ 0,85, medido con el LLM real. Si no pasa, hay que
ajustar los playbooks o el modo de razonamiento del nivel antes de ofrecerlo como mejora (ADR-0210, «Qué haría que
revisáramos esto»); vender Avanzado sin esa prueba es prometer una mejora que el propio gate rechaza. Cada corrida real
requiere OK del dueño y cuesta del orden de 0,1 USD.

### 5. Estado de test tras la medición

`agenda` (versión 5) y `suscripciones` (versión 6) volvieron a Estándar con la marca de restauración y contenido idéntico al
de las versiones 3 y 4. La release activa de la conexión web no cambió y nada se promovió. Quedan construidas y sin promover las
releases candidatas 26 y 27 (esta última, `rejected`). Las versiones 4 y 5 de `agenda` y `suscripciones` en Avanzado siguen
existiendo, porque las versiones son inmutables.

## Adenda (2026-12-05, diagnóstico del rechazo de Avanzado): qué se sabe, qué no y cómo cambia el requisito

**Estado de esta adenda: el requisito del punto 4 fue confirmado por el dueño el 2026-12-05**; lo demás son hechos medidos. Corrige o precisa
el punto 2.2 de la adenda anterior («no se investigó la causa»).

### 1. Qué se sabe del rechazo

- **El fallo es un relevo.** `eval_results.detail` de la release 27 sí quedó registrado (no estaba vacío): los escenarios
  `01-contratar-premium-mensual` y `02-cambia-de-plan-antes-de-confirmar` terminan por «relevo» con `tool=escalate_to_human`,
  es decir, el propio modelo llamó a `escalate_to_human` en medio de la compra. Fue 1 de 4 intentos en el 01, 4 de 4 en el 02
  y 0 de 4 en el escenario que solo informa (05).
- **La candidata difiere del control solo en el modelo.** La release 26 (`suscripciones` en Estándar, mismos packs y mismo core)
  pasó 3 de 3 con pass^k = 1,00. La 27 cambia únicamente `model.primary` y `model.router` (de Estándar a `deepseek-v4-pro`).
  Temperatura, tokens máximos y router de dificultad son iguales en ambos niveles.
- **No es una aserción frágil.** Un relevo en medio de una compra es un fallo legítimo del escenario.

### 2. Qué no se sabe

La traza de los intentos fallidos no se guardaba: el gate corre en una base efímera que se purga y su subproceso no deja salida.
Por eso **no se sabe por qué** Avanzado escala. Una corrida local posterior (escenarios 01 y 02, Avanzado, k = 2, 4 intentos,
base efímera, sin escribir en test) **no reprodujo el relevo**: el 01 pasó 2 de 2 y el 02 pasó 1 de 2. El intento fallido del 02
fue de otro tipo: el asistente dijo «tu inscripción quedó confirmada» sin llamar a `sub_inscribir` ni a `sub_link_pago`, y el
cliente se quedó con un aviso falso. Con 4 intentos esto es una pista, no una prueba, y el relevo depende del entorno o de la
suerte. Las dos corridas locales costaron del orden de 0,1 a 0,2 USD en total (una midió 0,1156 USD; la otra no se midió), por
encima de lo estimado.

### 3. Lo que cambia en el código

- agent-core#1042: el gate guarda la conversación de hasta dos intentos fallidos por escenario en `eval_results.simulator`
  (`trazas_de_fallos`) y el motivo del relevo incluye el `reason`, el `detalle` y el resumen que el modelo puso en
  `escalate_to_human`. `evals/journeys.py --modelo-asistente` fija el modelo solo del asistente.
- agent-core#1044: arreglo de tests de integración de Comercio, ajeno a esta decisión (visto al intentar mergear #1042).

### 4. El requisito antes de encender la bandera se reformula (confirmado)

Antes: «Avanzado ≥ 0,85 en `suscripciones` de `solvershub`». Ahora:

1. **Avanzado debe estar aprobado por el gate en los procedimientos que el negocio usa**, con evidencia de la traza (no solo el
   veredicto). Un `rejected` es el comportamiento correcto del gate, no un bloqueo de la HU: el negocio sigue en Estándar.
2. **Un `approved` sin cobertura no cuenta como éxito.** El hallazgo de `agenda` (aprobada sin escenarios de calendario) se
   cierra aparte, con el resultado `con_cobertura` | `sin_cobertura` del punto 3.3 de la adenda anterior.
3. **La release 26 es el control de esa medición.** La base de la primera corrida (release 25) se construyó con un core
   anterior (`pack_subscriptions` 0.13.0) y no es un control limpio.

### 5. Pendiente

Decidir entre ajustar el playbook de `contratar_plan` (toca a los dos niveles y exige HU y ADR; hay un cambio en esa dirección
en agent-core#1045, sin mergear al escribir esta adenda) y no ofrecer Avanzado en suscripciones. Cualquier corrida real
adicional requiere OK del dueño, con el número de intentos y el costo dichos antes.
