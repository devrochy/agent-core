# ADR-0155 — Superpoderes por enfoque y requisitos visibles al crear un agente

- **Estado:** propuesto (falta que lo acepte el dueño).
- **Fecha:** 2026-10-23
- **Contexto:** HU-AOS-50. **Enmienda:** ADR-0139 (plantillas y editor, adenda HU-AOS-24) y usa ADR-0118
  (oferta fail-closed por agente), ADR-0138 (enrutamiento léxico) y ADR-0151 §6 (las fotos solo se describen).

## Contexto

El editor de agentes (`GET /admin/agent-superpowers`) lista todos los superpoderes de los packs que el negocio
tiene habilitados, sin mirar el enfoque del agente. Un agente de Cobranza puede marcar «Tomar un pedido» y el
dueño, que no es técnico, no sabe qué es de qué agente. «Enfoque» no es un campo del agente: es la plantilla
(`ventas`, `agenda`, `cobranza`, `suscripciones`) con la que se creó, y el agente guarda esa `key`.

Marcar un superpoder en el editor **no agrega tools** al agente (`derivar_contenido` las filtra solo al crear),
pero el superpoder ajeno corre a medias: `permitida_para_el_agente` deja pasar las acciones de la etapa en foco.
El daño real es de **enrutamiento**: con ADR-0138 el dueño de un procedimiento es el agente que declara menos
procedimientos, así que un Cobranza con dos poderes puede quitarle tráfico a Ventas.

## Decisión

1. **El enfoque de un agente son los `procedimientos` de su plantilla.** Es el único origen de verdad; no se
   duplica en otro catálogo. `procedimientos_del_enfoque(key)` devuelve ese conjunto, o `None` si la `key` no es
   de una plantilla (`general`, `coordinador`, especialistas por API o presets v1): esos no se restringen.
2. **La API ofrece solo lo del enfoque.** `GET /admin/agent-superpowers?agent_id=` devuelve los superpoderes del
   negocio que pertenecen a la plantilla del agente. El `agent_id` se resuelve dentro del negocio del principal
   (404 si es de otro). Sin `agent_id` el comportamiento no cambia.
3. **Publicar valida el enfoque.** `problemas_de_superpoderes` emite `superpoder_fuera_de_enfoque` (422 por
   campo, `procedures[i].id`) si el agente declara un procedimiento que existe pero no es de su plantilla.
4. **El editor deja quitarlo.** Un superpoder marcado que el catálogo del agente ya no ofrece (de otro enfoque o de
   una habilidad que el negocio dejó de tener) se muestra aparte con un botón «Quitar»; sin él, el 422 sería
   imposible de corregir.
5. **No se toca `procedure/1`, los packs ni `pack-versions.lock.json`.** Las plantillas siguen siendo
   configuración del core.

## Brecha conocida

La guarda corre en `publish` (`publicar_en_conexiones`). `POST /admin/agents/{id}/versions` y los agentes
armados por CLI no pasan por ella; un agente creado a mano con la `key` de una plantilla queda sujeto a la regla.
Es aceptable: el editor es el camino del dueño no técnico.

## Agentes que ya existen

No se republican ni se migran en esta decisión (la adenda de ADR-0139 del 2026-10-19 descartó republicar agentes
existentes). Un agente con un superpoder fuera de su enfoque sigue funcionando hasta su siguiente publicación, que
fallará con `superpoder_fuera_de_enfoque` hasta que el dueño lo quite. Una limpieza automática exigiría derogar
esa adenda y se decide solo después de medir cuántos agentes están afectados.

**Medición (2026-10-25, solo lectura, entorno de test):** de 8 especialistas, 5 tienen la `key` de una plantilla y
ninguno declara un procedimiento fuera de su enfoque, ni en la última versión ni en el borrador. **Decisión: no hay
limpieza automática ni migración**; la adenda de ADR-0139 del 2026-10-19 sigue vigente. Producción no se midió: si
allí aparece un agente afectado, lo corrige el dueño al siguiente publish (el 422 se lo pide) y no se revisa esta
decisión.

## Requisitos visibles (entrega 2)

6. **Un aviso, no una puerta** (enmendado el 2026-12-11 para los requisitos bloqueantes: ver «Enmienda 2026-12-11»). `core/agents/requisitos.py` calcula, para cada plantilla y negocio, lo que falta
   configurar. Publicar no se bloquea por esto (lo que bloquea sigue siendo D-35 y el tope del plan).
7. **Dos hechos, sin lógica por habilidad.** `habilidad_sin_configurar`: una habilidad que el agente necesita y el
   negocio no habilitó (las opcionales de la plantilla, como el cobro en línea de Ventas, y las que otra habilidad
   pide en `required_connections`, como Suscripciones). `sin_contenido`: una habilidad habilitada sin nada que ofrecer,
   según el hook `BaseModule.contenido_cargado` que ya usan los Primeros pasos. Una opcional acotada a unas acciones
   (`acciones_opcionales`, Agenda con `crear_lead`) no se avisa.
8. **Los textos son del pack** (`display_name`, `setup_guide`); el panel traduce `kind` y lleva a la pantalla según
   `section`. El core no guarda rutas ni textos de interfaz. Las lecturas devuelven solo nombres, cantidades en cero o
   no y secciones, nunca claves ni datos de clientes.
9. **API aditiva:** `requirements[]` en cada `agent-templates` y `GET /admin/agents/{id}/requirements` (404 si el
   agente es de otro negocio; vacío para keys sin plantilla). Se muestra al elegir plantilla, en el paso Superpoderes y
   en el paso Publicar.

Fuera de esta entrega, a propósito: la conexión de Google Calendar (el calendario interno es el valor por defecto y
no la necesita), el proveedor de suscripciones (`core.subscriptions.estado_proveedor`), los documentos del paso
Memoria (pertenecen al agente, ADR-0145) y la visión de imágenes (es de entrada y aplica a todo el negocio). El
estado de una habilidad opcional se calcula por negocio: un agente creado antes de activar el cobro en línea no
tiene esas tools (ADR-0139, adenda 2026-10-19), aunque el aviso ya no lo diga.

## Siguiente (fuera de este ADR)

- **Catálogo en los packs:** cuando HU-AOS-16 parte 2 declare capacidades en los packs, el enfoque y los requisitos
  pasarán de la plantilla a esa declaración.

## Consecuencias

- Tres de las cuatro plantillas tienen un solo procedimiento: el filtro les deja una casilla. El valor para el
  dueño está en no ver lo ajeno y, en la entrega 2, en saber qué le falta configurar.
- Quitar un procedimiento de un agente cambia el desempate de enrutamiento en vivo (ADR-0138).
- Se agregan al OpenAPI el parámetro `agent_id`, el campo `requirements` y la ruta de requisitos (aditivos).

## Enmienda 2026-12-11 — lo obligatorio cierra «Publicar» en el panel (SPEC-52, HU-UX-34)

- **Estado de la enmienda:** aceptada por el dueño el 2026-12-11 (opción B y respuestas a dos preguntas, abajo); el resto
  del ADR sigue «propuesto». Corregida el mismo día tras revisar el código (ver «Corrección»). Enmienda el §6 de este ADR
  («Publicar no se bloquea por esto»).
- **Por qué:** el aviso solo informa y el dueño podía publicar un agente que ofrece cobrar en línea sin poder hacerlo. La regla
  vieja evitó que un requisito dudoso frenara la publicación; la nueva solo frena el caso que no admite duda.

### Decisión

10. **Lo obligatorio se calcula en el panel, sin campo nuevo en la API.** Desde ADR-0220 el cobro en línea es un tipo de
    pago del negocio (`payment_types`), no una habilidad opcional: Ventas declara `habilidades_opcionales: []` y
    Suscripciones `required_connections = []`, así que `requisitos.py` no emite ningún requisito de cobro en línea al que
    marcar `bloqueante`. El panel ya conoce el hecho (tipos de pago del negocio y selección del agente). Es **obligatorio**
    solo esto: el agente ofrece «Pago en línea» (su selección incluye un tipo `pago_en_linea`) y el negocio ya no tiene un
    tipo de pago en línea encendido (p. ej. se quitó la cuenta Wompi después). `habilidad_sin_configurar` y `sin_contenido`
    siguen siendo avisos. Cada ampliación de la lista se aprueba aparte y se agrega a este ADR.
11. **Quién bloquea.** El panel desactiva «Publicar» y dice cuántas cosas obligatorias faltan (HU-UX-34). El backend **no**
    rechaza `publish` por esto (sin `422 requisito_bloqueante`): la API, el CLI y los clientes viejos siguen publicando como
    hoy. Imponerlo en la API, si algún día hace falta, sería otro ADR junto con su efecto en los agentes ya publicados.
12. **Lo que no cambia.** D-35 y el tope del plan siguen bloqueando como hasta ahora; los agentes que ya existen no se
    republican ni se migran; «Publicar» no se bloquea por avisos (WhatsApp sin conectar, frase del negocio, catálogo vacío,
    «Conectar Wompi» cuando el agente aún no ofrece pago en línea).

### Respuestas del dueño (2026-12-11)

- **¿Qué es bloqueante?** El cobro en línea, **solo si esa opción está encendida** y no hay con qué cobrar. Lista cerrada
  (§10): Agenda sin tipos de cita y los demás `sin_contenido` siguen siendo aviso.
- **¿Dónde bloquea?** **Solo en el panel.** El backend no rechaza `publish`; si se quiere imponer en la API, será otro ADR (§11).

### Corrección (2026-12-11, mismo día)

La versión inicial de esta enmienda (agent-core#1069) proponía `bloqueante: bool` aditivo en `Requisito` y `requirements[]`.
Era un error: no hay requisito de cobro en línea que marcar (ver §10). En el panel, «Pago en línea» no se puede encender sin
un tipo de pago en línea del negocio (la tarjeta queda deshabilitada con «Necesita Wompi»), así que en el recorrido normal
«Conectar Wompi» es una acción **opcional** y lo obligatorio solo aparece si el estado cambia después de elegirlo. No se
toca la API ni el OpenAPI.

### Consecuencias

- Sin cambios de API, de OpenAPI ni de migraciones; la regla vive en el panel (HU-UX-34).
- Cambia la regla «Habilidad sin configurar: se habilita igual y se avisa (no bloquea)» de `solvershub-docs`
  (`decisiones.md`), ya actualizada en solvershub-docs#417; solo se aclara que lo obligatorio se calcula en el panel.
- Riesgo: una regla mal clasificada como obligatoria impediría publicar sin salida. Mitigación: lista cerrada, «Configurar»
  siempre abre en el panel lateral lo que lo resuelve y el dueño puede quitar la opción que lo exige.
