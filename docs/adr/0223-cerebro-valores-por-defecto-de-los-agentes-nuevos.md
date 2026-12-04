# ADR-0223 — Cerebro: valores por defecto de los agentes nuevos, sin modelos y con nivel de IA

- **Estado:** aceptado (2026-12-02, por decisión del dueño, que también resolvió el modelo de respaldo y el presupuesto en
  los puntos 5 y 6). El código va en HU-CFG-15 (core y panel) y HU-CFG-16 (presupuesto).
- **Nota de estado:** ADR-0225 (propuesto, 2026-12-04): el nivel de IA deja de ser un valor de partida y pasa a ser el nivel del negocio, que manda sobre los agentes existentes: enmienda §1 y §3. Temperatura, herramientas y presupuesto siguen como aquí.
- **Fecha:** 2026-12-02
- **Contexto:** HU-CFG-15 (`solvershub-docs`, SPEC-37).
  **Usa:** ADR-0206 §6 (`app_settings.agent_defaults`), ADR-0191 §4 (Configuración siembra, no edita), ADR-0210 (nivel de
  IA) y ADR-0211 (el Coordinador tiene su propio nivel).
  **Enmienda:** ADR-0210 §5, última frase de la segunda viñeta («`model.primary`, `fallback` y `router` quedan solo para el
  master (`settings.py`, `cerebro`)»).

## Contexto

La tarjeta **Cerebro** de Configuración (`GET/PUT /settings/brain`) edita `agent_defaults`: modelo principal, de razonamiento y
de respaldo, temperatura, herramientas por turno y presupuesto por conversación. Revisando el código se ve que:

1. **Los valores por defecto no mandan en ningún turno** (`core/agents/defaults_negocio.py`). Solo siembran el contenido
   inicial de un agente nuevo (`core/agents/base.contenido_base`) y el `KernelSpec` del Coordinador en el alta
   (`kernel_del_negocio`). Cambiarlos no toca a ningún agente que ya existe.
2. **El nivel de IA pisa los modelos.** Con la llave de la plataforma, `versiones.publicar` reemplaza `model.primary` y
   `model.router` de la versión con el mapa de `core/llm/niveles.py` (ADR-0210 §3). Lo que Cerebro guarde en esos dos
   campos se descarta al publicar. El modelo de respaldo no está en el mapa y solo recibe el recorte del techo del plan.
3. **El panel ya oculta los modelos al gestor** (ADR-0210 §5), pero el master los sigue viendo y editando en una tarjeta
   donde dos de los tres no tienen efecto. Mostrarlos engaña, y contradice la decisión de D-79 de que el negocio elige un
   nivel, no un proveedor.
4. **El presupuesto por conversación tampoco llega a los negocios existentes.** El turno lo lee del `KernelSpec` del
   Coordinador (`AgenteDelTurno.policies`), que se creó en el alta; `sembrar_voz_del_negocio` solo re-sincroniza la voz.
   Además está en dólares, mientras los planes v3 miden todo en créditos (ADR-0208).
5. La descripción de la tarjeta («Qué modelos de IA usa el asistente y sus límites por turno») promete lo contrario de lo
   que hace.

## Decisión

**Cerebro pasa a ser «valores con los que nacen los agentes nuevos». No muestra ni edita modelos a nadie, ofrece el nivel de
IA por defecto y dice con claridad que no cambia los agentes que ya existen.**

1. **Alcance declarado.** La sección se presenta como valores de partida de los agentes nuevos. El panel muestra el aviso
   «Esto no cambia tus agentes actuales; cada uno se ajusta en su ficha». Aplicar un valor a los agentes existentes queda
   fuera de esta decisión (republica versiones y puede costar créditos; si se quiere, va en una HU y un ADR propios).
2. **Ningún modelo en Configuración.**
   - `model_primary` y `model_router` salen de la tarjeta **para todos, también para el master**, y de los campos que el
     registro de opciones ofrece como editables.
   - **Contrato de la API sin cambios incompatibles:** `GET/PUT /settings/brain` conserva los tres campos de modelo, porque
     la APK instalada los lee (`model_primary` es obligatorio). Salen vacíos (`""`/`null`) para todos y `PUT` los ignora. El
     cambio es aditivo para quien los lea.
   - **Dónde se cambia un modelo:** el master, en el JSON del agente (como ya pasa) o agregándolo al mapa de niveles
     (ADR-0210 §5). `agent_defaults.model.primary/router` ya guardados quedan sin uso; no hace falta migrarlos.
   - **Qué siembra un agente nuevo:** `contenido_base` ya no lee el modelo guardado: siembra el modelo de la plataforma
     (`POR_DEFECTO.model.primary`), sin `router` ni `fallback` propios (valen los del despliegue), y deja que
     `versiones.publicar` fije el modelo del nivel (ADR-0210 §3). No siembra el mapa del nivel porque con llave propia
     (BYOK) `publicar` conserva el `router` del contenido, y uno de Avanzado saldría hacia el proveedor del negocio. Con
     llave propia el modelo lo sigue fijando el flujo de ADR-0210 §3, sin cambios.
3. **Nivel de IA por defecto del negocio.**
   - **Dónde se guarda:** `agent_defaults.nivel_ia` (`estandar` | `avanzado`, `estandar` por defecto). Es JSONB: sin
     migración (ADR-0206 §6).
   - **Qué hace:** es el `agents.nivel_ia` inicial de un especialista nuevo. El Coordinador no lo usa: tiene el suyo
     (`recepcion_nivel_ia`, ADR-0211).
   - **Gate de plan:** el mismo de ADR-0210 §4. Guardar `avanzado` con un plan que no lo incluye responde 409
     `plan_nivel_ia_not_included` y no escribe nada. Al crear un agente, si el plan ya no lo incluye, el agente nace en
     Estándar sin error (nunca sube el costo por un dato viejo). Bajar a Estándar siempre se puede.
   - **Sin suscripción:** se aplica la regla vigente de `plan_del_negocio` (sin techo). La enmienda sobre si un negocio sin
     plan puede usar Avanzado sigue abierta como seguimiento de HU-BILL-24 y no se cierra aquí.
4. **Temperatura y herramientas por turno** siguen sembrando agentes nuevos, con el mismo rango y la misma validación
   (`policy_max_tool_calls` 1–50, temperatura 0–2). Cambia el texto: dicen que valen para agentes nuevos.
5. **Modelo de respaldo: sale de Configuración** (decisión del dueño, 2026-12-02). Queda con el valor de plataforma
   (`LLM_MODEL_FALLBACK`) y, para el master, en el JSON del agente. No entra al mapa de niveles: ADR-0210 §2 («el
   `fallback` no está en el mapa») no cambia y no hace falta regrabar el replay.
6. **Presupuesto por conversación: en créditos y con efecto real** (decisión del dueño, 2026-12-02).
   - **Unidad:** deja de ofrecerse en dólares y pasa a créditos, como los planes v3 (ADR-0208). El dueño nunca ve el costo en
     dólares.
   - **Efecto:** su cambio llega al Coordinador igual que la voz: `sembrar_…` publica una versión nueva del Coordinador cuando
     el presupuesto cambia, y la release siguiente lo congela.
   - **Antes de escribir código** se mide en test si hoy cambiarlo afecta a un negocio ya creado, y cuántos negocios tienen un
     valor guardado en dólares que hay que convertir. La conversión de los valores existentes y la mecánica exacta se cierran
     en una HU aparte (HU-CFG-16), con migración de datos si hace falta; esta decisión no la toca.
   - **Mientras tanto:** la tarjeta conserva el campo en dólares con el aviso del punto 1.

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| Un `fallback` por nivel en el mapa | Cambia ADR-0210 §2 y exige regrabar el replay con LLM real para un valor que casi nunca se usa |
| Dejar los modelos solo para el master | Dos de los tres no tienen efecto con la llave de plataforma: el master configuraría algo que se descarta al publicar |
| Quitar la tarjeta Cerebro entera | La temperatura, las herramientas por turno y el nivel por defecto siguen siendo útiles al crear agentes |
| Hacer que Cerebro mande sobre los agentes existentes | Contradice ADR-0191 §4 y cada publicación pasa por el gate pass^k y el canary (ADR-0117); un cambio de Configuración los saltaría |
| Quitar los campos de modelo del contrato de la API | Rompe la APK instalada (`model_primary` obligatorio); se vacían sin quitarlos |
| Nivel por defecto como columna nueva | `agent_defaults` ya es el lugar de los valores por defecto y es JSONB: no hace falta migración |

## Consecuencias

**Positivas:**
- La tarjeta dice la verdad: lo que se ve en pantalla es lo que tiene efecto.
- El nombre de un modelo deja de aparecer en Configuración, para cualquier rol.
- Un negocio Premium puede hacer que todos sus agentes nuevos nazcan en Avanzado sin entrar a cada ficha.

**Negativas / lo que aceptamos pagar:**
- El master ya no cambia el modelo desde Configuración: lo hace en el JSON del agente o en el mapa.
- La API conserva tres campos que ya no significan nada, hasta que no haya APK instalada que los lea.
- Un negocio con Avanzado por defecto gasta unas 4 veces más créditos por agente nuevo (ADR-0210); el panel lo avisa con
  «≈ N créditos por conversación» antes de guardar.

**Qué haría que revisáramos esto:**
- Que los dueños pidan aplicar un valor a todos los agentes existentes (entonces va HU y ADR de «aplicar a mis agentes»).
- Que la APK deje de leer `model_primary` (se pueden quitar los tres campos).

## Impacto en el código

- **`core/agents/defaults_negocio.py`:** `DefaultsDelNegocio.nivel_ia`.
- **`core/agents/base.py`:** `contenido_base` siembra el modelo de la plataforma y no el guardado.
- **`core/agents/versiones.py`:** `crear_agente` fija `agents.nivel_ia` inicial desde el nivel por defecto y degrada a
  Estándar si el plan ya no incluye Avanzado.
- **`core/config_registro/opciones.py`** (grupo `CEREBRO`): opción `default_nivel_ia`; `model_primary`, `model_router` y
  `model_fallback` salen de las ofrecidas (vigilado por `tests/test_cfg09_campos_ocultos.py`).
- **`core/api/routers/settings.py`:** `BrainSettings`/`BrainUpdate` con `nivel_ia`; los modelos salen vacíos para todos y
  `_cerebro_del_payload` los ignora; 409 `plan_nivel_ia_not_included`.
- **`core/admin/templates/settings.html` y `core/admin/views.py`:** la pestaña Cerebro sin los campos de modelo.
- **`docs/openapi.json`:** campo nuevo; `oasdiff breaking` sin cambios incompatibles.
- **Panel y APK:** `BrainForm` sin modelos y con el selector de nivel (HU-CFG-15); la APK solo si tiene pantalla equivalente.
- **Sin migración de datos** en este ADR. El presupuesto en créditos (punto 6) puede traer una y va en HU-CFG-16.
