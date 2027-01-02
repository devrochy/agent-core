# ADR-0120 — CI por niveles: rápido en las PRs a develop, completo hacia main

- **Estado:** aceptado
- **Fecha:** 2026-10-08

## Contexto
- Una PR tardaba entre 8 y 40 min en tener resultado.
- El job `gate` dura unos 6 min: integración 3 min 10 s, pip sin caché 41–90 s y `apt-get install postgis` 30–45 s en cada corrida.
- Lo que más pesa es la cola: hay **un solo runner** self-hosted, y cada PR y cada push a develop corren uno detrás de otro, dos veces por cambio. Los puertos fijos (55432/56379) impedían un 2º runner en el host.
- El CI usaba `pgvector:pg16`; producción usa pg17 + PostGIS (`docker/postgres/Dockerfile`).

## Decisión
El CI corre en dos niveles según el destino. El nivel completo se reserva para lo que ya entró a develop y para lo que va hacia main.

| Evento | Nivel | Qué corre |
|---|---|---|
| PR → develop (o cualquier base que no sea main) | rápido | ruff, basedpyright, import-linter, `pytest -q`, gitleaks solo sobre los commits de la PR y, si la PR toca rutas que cubre la integración, `pytest tests/integration -m aislamiento` |
| push → develop, PR → main, push → main | completo | lo anterior, más la integración completa, el gate de evals y journeys, gitleaks sobre toda la historia y, hacia main, drift de `docs/openapi.json` |

Detalle:
- **Marker `aislamiento`.** Agrupa los tests de integración que protegen el invariante 1: RLS forzada, aislamiento entre tenants, webhooks multi-tenant y por slug, IDOR, filtro `tenant_id` explícito, RBAC y ciclo de vida del tenant. Un test nuevo de aislamiento lleva este marker.
- **Rutas relevantes** (`RUTAS_INTEGRACION` en `ci.yml`): `core/`, `packages/`, `plugins/`, `alembic/`, `cli/`, `tests/integration/`, `tests/conftest.py`, `alembic.ini`, `scripts/init_db.py`, `scripts/install_plugins.sh`, `pyproject.toml`, `uv.lock`, `.github/` y `docker/postgres/`.
- **Imagen de Postgres.** El Postgres del CI es la misma imagen que producción, publicada en GHCR (`ci-postgres-image.yml`).
- **Puertos dinámicos.** Los services usan puertos de host dinámicos, para que varios runners puedan compartir la máquina.
- **Instalación.** Se hace con `uv pip` y una caché persistente en el host (`.github/actions/preparar-entorno`), compartida con `evals-nightly.yml`.

## Alternativas consideradas
| Opción | Por qué no |
|---|---|
| Filtro por rutas y la integración completa en la PR | 36 de las últimas 40 PRs tocaban rutas relevantes: casi nunca se saltaría |
| Toda la integración post-merge | El aislamiento entre tenants (invariante 1) quedaría sin verificar antes del merge |
| Paralelizar la integración con pytest-xdist | Los tests comparten un loop de sesión y el estado de la base: tocaría reescribir fixtures |
| Runners hospedados por GitHub | El repo es privado en el plan gratuito (minutos limitados). Además el runner self-hosted ya existe y tiene recursos de sobra (8 núcleos, 62 GB) |

## Consecuencias
**Positivas:**
- La PR a develop baja de ~6 min (más la cola) a ~1 min sin integración y a ~2–2,5 min con el subconjunto.
- Con 2 runners, la cola deja de serializar las PRs.
- El CI prueba pg17 + PostGIS como producción y ya no instala PostGIS en cada corrida.

**Negativas / lo que aceptamos pagar:**
- Un fallo de integración fuera del subconjunto, o una regresión de evals, se ve **después** del merge, en el push a develop.
- Mitigación: no se despliega a test con el CI de develop en rojo (skill `desplegar-test-agent-core`). La release exige el nivel completo en verde.
- La imagen de GHCR es un artefacto más que mantener: se reconstruye cuando cambia `docker/postgres/`.

**Qué haría que revisáramos esto:**
- Más de 2 reversiones o arreglos en develop en un mes por fallos de integración que el subconjunto no detectó. En ese caso, ampliar el subconjunto o volver a la integración completa en la PR.
- Que el nivel rápido con subconjunto pase de 4 min.

## Impacto en el código
- **Workflows:** `.github/workflows/ci.yml` (reescrito: jobs `rapido` e `integracion`), `.github/workflows/ci-postgres-image.yml` (nuevo) y `.github/workflows/evals-nightly.yml`.
- **Acción compuesta:** `.github/actions/preparar-entorno/action.yml` (nueva).
- **Scripts:** `scripts/install_plugins.sh` respeta `$PIP`.
- **Tests:** marker `aislamiento` en `pyproject.toml` y en 12 archivos de `tests/integration/`.
- **Skills:** `desplegar-test-agent-core` y `release`.
- **Documentación:** `docs/WORKFLOW.md`, sección "CI".

## Adenda (2026-10-10): gate de evals en replay en las PRs a develop

El dueño la aprobó el 2026-10-10. Usa el modo grabar/reproducir de la adenda del 2026-10-10 de ADR-0119.

- **Nivel rápido:** suma el job `evals-replay`. Corre en todas las PRs a `develop`, también las de Dependabot, porque no
  necesita secretos. Hace lo siguiente:
  - levanta su propia base nueva (pg17 + PostGIS de GHCR), migrada y sembrada como al grabar;
  - corre el mismo gate que el push a develop (golden `06,07,08,21,22,23,24,25,26` y journeys `01,05` con umbral
    1.0) con `bash scripts/gate_evals.sh replay`;
  - toma las respuestas del LLM de `evals/cassettes/`, sin red y con `LLM_API_KEY` vacía.
- **Si la PR cambia un prompt, una tool o el flujo sin regrabar:** el job falla con exit 3, el diff y el comando para
  regrabar. Quien hizo el cambio regraba el gate con OK del dueño (`bash scripts/gate_evals.sh record`, unas 9 llamadas,
  ~0,01 USD) y commitea los JSON en la misma PR.
- **Nivel completo y nightly:** sin cambios. El gate del push a develop y el nightly siguen con el LLM real: son la
  medición de ADR-0119. El replay no mide el modelo, solo detecta antes del merge que el código determinista o el
  prompt cambiaron.
- **Costo:** la PR suma un job de unos 2–3 min en el runner self-hosted, en paralelo a la integración. No gasta saldo
  del proveedor.
- **Qué haría que revisáramos esto:** regrabaciones tan frecuentes que el costo o la fricción superen al de correr el
  gate en vivo en la PR, o grabaciones que no coinciden entre la máquina local y el CI.

## Adenda (2026-10-10): develop no gasta LLM

Decisión del dueño: **develop no genera costos de LLM y producción los mínimos.**

- **Push a `develop`:** el gate de evals y journeys corre en replay (paso de `integracion` desde la adenda 2026-10-28, base nueva, sin
  `LLM_API_KEY`), igual que en las PRs a `develop`. Antes corría en vivo en cada merge.
- **PR de release hacia `main`:** el único punto del CI que llama al LLM real: el mismo gate (golden
  `06,07,08,21,22,23,24,25,26` y journeys `01,05`, k = 1), una vez por release. El push a `main` ya no lo repite.
- **Set completo (`evals-nightly.yml`):** sin `schedule`. Se lanza a mano (`workflow_dispatch`, `k` = 2 por
  defecto) cuando haga falta medir pass^k, por ejemplo antes de una release. Antes corría todas las noches con
  k = 4 (~0,5–0,8 USD por noche).
- **Lo que se pierde:** la señal diaria de inestabilidad del modelo y el criterio «≥ 95 % tres noches seguidas»
  (HU-SUB-12, ADR-0119): pasa a medirse en corridas a demanda antes de la release.
- **Qué haría que revisáramos esto:** una regresión del modelo que llegue a una release porque nadie lanzó la
  medición a demanda, o un cambio de proveedor o modelo (eso siempre se mide en vivo antes de activarlo).


## Adenda (2026-10-28): menos espera en el CI del backend

Medido sobre los últimos 25 runs de `ci.yml`: el job `rapido` dura 2–3,5 min; la integración, ~11 min en la PR
(`-m aislamiento`) y ~19–20 min en el push a develop (1829 tests en serie). Además, 6 de 24 runs esperaron entre
416 y 864 s a que arrancara el primer job: `solvershub-ci-2`, el segundo runner con el que contaba este ADR, llevaba
apagado desde el 2026-10-09.

- **Job `nivel`.** El cálculo del nivel y de las rutas relevantes sale de `rapido` a un job corto (checkout + diff).
  `rapido` (que ya no depende de nadie), `integracion` y `evals-replay` arrancan a la vez, en vez de esperar a
  `rapido`. Si lint falla, la integración ya habrá corrido: es el costo aceptado. **Requiere el segundo runner en
  línea:** con uno solo, GitHub no garantiza qué job listo toma primero, y un error de lint podría verse tras 11–20 min
  en vez de ~2.
- **Gitleaks** usa un binario cacheado en el host (`~/.cache/ci-bin/`) en vez de bajarlo en cada corrida.
- **Unitarios con `pytest -n 4`** (pytest-xdist). Exige que la colección sea idéntica en todos los workers: los ids de
  `parametrize` no pueden usar `uuid4()`; se usan `uuid5` con nombre fijo.
- **Medición de la integración.** `--durations=40` y un junit XML subido como artifact (`integracion-junit`, 14 días).
  Con ese perfil se decide si la integración se reparte entre workers.
- **La integración sigue en serie.** Paralelizarla con xdist (una base `agent_core_gwN` por worker, copiada de la
  plantilla migrada, y una base de Redis por worker) sigue siendo la opción de mayor ahorro, pero sigue exigiendo
  aislar tenants fijos, claves de Redis globales, `TENANTS_ROOT` y los roles de `test_tenant_lifecycle`. Se decide con
  los datos del artifact; este ADR no la acepta todavía.
- **Qué haría que revisáramos esto:** la mediana de pared de una PR a develop (cola + ejecución) sigue sobre 8 min con
  dos runners en línea, o la CPU del host se satura al correr dos jobs de integración a la vez.

## Adenda (2026-10-28, 2): integración en paralelo con pytest-xdist

Con el junit del primer push a develop (1915 tests, 251 archivos, 1365 s de tiempo de tests por 1382 s de job), el
tiempo no se concentra: el archivo más pesado es el 5 % y los 20 tests más lentos suman 222 s. Un reparto por archivo da
casi el ideal (3 workers: 455 s; 4 workers: 341 s), así que se reabre la opción que ADR-0120 descartó.

- **Aislamiento por worker** (`tests/integration/_aislamiento_xdist.py`, llamado desde el conftest de integración
  después de cargar el `.env` y antes de importar `core.config`): cada worker `gwK` clona la base migrada y sembrada
  con `CREATE DATABASE agent_core_gwK TEMPLATE agent_core` (serializado con un advisory lock), usa la base de Redis `K+1` y
  su propio `TENANTS_ROOT` temporal, y borra su base al salir. Sin xdist, o sin `AGENT_CORE_INTEGRATION=1`, no hace nada: la
  corrida serial no cambia.
- **Reparto `--dist loadfile`:** un archivo entero va a un solo worker, porque los fixtures `tenant_setup`, `app_client` y
  `moto_setup` son de scope `module`.
- **Por qué no se reescriben los fixtures:** los tenants de prueba fijos, los contactos fijos y la limpieza global de Redis
  siguen valiendo, porque cada worker tiene su propia base y su propio Redis.
- **Roles de Postgres:** son del cluster y no de la base. Solo `test_tenant_lifecycle.py` crea roles con nombre fijo, y al ser
  un único archivo corre en un único worker; el resto usa nombres generados.
- **Tiempos medidos** (1915 tests, host con carga 12–18 sobre 8 núcleos, es decir pesimista): serie en el CI 23 min;
  3 workers 8 y 10 min; 4 workers 5 min 35 s. Se arranca con 3 por la CPU compartida con el segundo runner.
- **Validación:** tres corridas completas (3, 3 y 4 workers) con el mismo conjunto de pasados y fallados; el conjunto de tests que pasan en paralelo coincide con el de la corrida serial del CI (1893 de 1893
  comparables; la única diferencia son 21 tests de `pack_knowledge` que fallan también en serie en el venv local por un
  módulo faltante).
- **Qué haría que revisáramos esto:** un test inestable que solo falle en paralelo (se aísla con `xdist_group`, no se
  reintenta), o la CPU del host saturada al correr dos jobs de integración a la vez (se baja a `-n 2`).

## Adenda (2026-10-28, 3): sin job `nivel`

El job `nivel` de la primera adenda duraba 10–30 s, pero pedía un hueco de runner como cualquier otro: con el host
cargado empezó a los +129, +164 y +243 s, y la integración no arrancó hasta después (+156, +273, +389 s). Era espera
pura. Se elimina:

- `evals-replay` lee el nivel del evento (`pull_request` a una rama que no es `main`, o push a `develop`) y ya no
  depende de nadie.
- `integracion` calcula las rutas tocadas (`git diff` contra la base) en su primer paso, con el historial completo,
  y los pasos pesados llevan `if: steps.nivel.outputs.relevante == 'true'`. Una PR que no toca rutas de integración
  levanta Postgres y Redis sin correr nada; es el caso minoritario (≈10 %, ver la tabla de alternativas).
- El filtro de forks queda en el `if:` de cada job.

## Adenda (2026-10-28, 4): el replay de evals pasa a ser un paso de `integracion`

Medido en el run 40647595544 (PR #619): `evals-replay` duró 192 s, de los cuales **el gate son 12 s**; los otros
~180 s eran infraestructura duplicada (hueco de runner, contenedores de Postgres y Redis, entorno Python, migración y
siembra) que `integracion` ya paga. Con 3 jobs para 2 runners, además, el tercero esperaba hasta los +216 s.

- Se elimina el job `evals-replay`. `bash scripts/gate_evals.sh replay` es ahora el último paso de `integracion`, con
  `if: !cancelled() && replay == 'true' && migrar == success`: corre aunque los tests hayan fallado, así se ven los
  dos resultados, y cualquiera de los dos deja el job en rojo.
- El paso `nivel` suma la salida `replay` (PR a una rama que no es `main`, o push a `develop`: la misma condición de
  antes). **No depende de `relevante`:** una PR que solo toca `evals/` o `scripts/gate_evals.sh` no está en
  `RUTAS_INTEGRACION` y hoy solo la verifica el replay. Por eso el entorno y la migración corren si
  `relevante == 'true' || replay == 'true'`.
- **Por qué comparten base:** el replay exige una base recién migrada y sembrada. Desde la adenda de xdist los workers
  trabajan en clones (`agent_core_gwN`) y `agent_core` solo es la plantilla, o sea que sigue intacta cuando terminan
  los tests. Redis `/0` para el replay; los workers usan `/1..N`. Por eso el replay va **después** de los tests: si
  fuera antes dejaría filas en la plantilla y los clones las heredarían.
- **Qué haría que revisáramos esto:** que el replay dé un resultado distinto al del job aparte (se vuelve al job
  separado: es revertir un commit), o que alguien haga que un test escriba en `agent_core` sin clonar.

## Adenda (2026-11-30): núcleo de aislamiento y selección por rutas en el nivel rápido

Medido en el run 46416653424 (PR #981): `-m aislamiento` corrió **2602 tests en 13 min 22 s** con el host en carga 21 sobre
8 núcleos. El marker ya estaba en 273 de 306 archivos de integración (el ADR lo definió para 12): la regla «un test nuevo de
aislamiento lleva este marker» lo fue extendiendo a casi todo, y dejó de ser un subconjunto. El tiempo no se concentra
(el archivo más pesado es el 2 %), así que no había un culpable que quitar. Con 7 PRs apiladas y 2 runners, la cola pasaba
de 45 min.

- **Núcleo fijo** (`tests/integration/nucleo_aislamiento.txt`, 34 archivos, ~350 tests, ~1 min con 3 workers): RLS forzada,
  aislamiento entre tenants, IDOR, webhooks por negocio y por slug, RBAC, ciclo de vida del tenant. Curado a mano por nombre
  y contenido, no por palabras clave (una búsqueda por texto no separa bien: probada con varios umbrales). Corre siempre.
- **Selección por rutas** (`scripts/seleccion_integracion.py`): además del núcleo, corre los tests que la PR toca y los que
  citan `core.<módulo>` o el paquete del pack/canal que la PR toca. Si un módulo lo citan más de 60 archivos es transversal
  y se corre todo.
- **Cambios transversales → `completa`:** `alembic/`, `pyproject.toml`, `uv.lock`, `.github/`, `docker/postgres/`, los
  conftest, `packages/contracts`, `plugins/` y `cli/` corren todo lo marcado `aislamiento`, como antes de esta adenda.
- **El marker `aislamiento` no se toca:** sigue sirviendo para correrlo en local y para el caso `completa`.
- **Qué se pierde:** una PR que rompe algo fuera de su módulo y fuera del núcleo lo verá en el push a develop (integración
  completa), no antes del merge. Es el mismo trato que ya hacía este ADR, con un corte más fino.
- **Qué haría que revisáramos esto:** dos roturas en develop en el mismo mes que la selección hubiera podido ver; entonces
  se baja `MAX_TESTS_POR_MODULO` o se amplía el núcleo.
- **Mantenimiento:** un test nuevo de aislamiento se agrega a `nucleo_aislamiento.txt` además de llevar el marker.

## Adenda (2026-12-31): develop no repite lo que probó la PR, y el nivel rápido se acota mejor

Fase 1 («destrabar el CI») de la propuesta de arquitectura del 2026-12-31. Medido sobre los 149 merges de diciembre,
126 con rutas de integración; 100 % es el tiempo de una integración completa:

| | Antes | Ahora (simulado) |
|---|---|---|
| PR que corren todo lo marcado | 95 de 126 | 24 de 126 |
| Integración media en la PR | 70 % | 42 % |
| Integración media en el push a develop | 100 % | 69 % |
| Suma por cambio | 170 % | 111 % |

- **Reutilizar lo probado** (`scripts/ci_verificado.py`). 109 de los 149 merges dejaron en develop el mismo árbol de git que
  tenía la rama. Cuando un job de la PR pasa, sube el artifact `verificado-<job>-<árbol>` con lo que corrió. El push a develop
  con ese mismo árbol no repite lint, tipos, capas ni unitarios, y en integración corre solo lo que faltó: entre los dos
  corren toda la suite. Gitleaks, C4, los demás drifts y el replay corren siempre.
- **Cuándo no se reutiliza:** árbol distinto (develop se movió antes del merge), API caída, registro que no cuadra, o que viene
  de un fork, de otro workflow o de otro evento. Entonces corre todo, como antes. El registro vence a los 3 días porque las
  dependencias de Python no están fijadas en el CI. Hacia `main` nunca se reutiliza.
- **`MAX_TESTS_POR_MODULO` pasa de 60 a 150.** El corte se fijó con 306 archivos; hoy son 465 y módulos como
  `core.orchestrator` (88) o `pack-commerce` (135) lo pasaban, así que se corrían 362 archivos en vez de los que los citan.
  `core.db` y `core.shared` (más de 400) siguen corriendo todo lo marcado.
- **Los `packages/*.lock.json` ya no piden la suite completa.** Solo los leen scripts y tests unitarios.
- **El marker `aislamiento` sigue sin tocarse.** Quitarlo dejaría los cambios de base de datos, migraciones y conftest con solo
  el núcleo; el corte nuevo consigue el ahorro sin eso.
- **Qué se pierde.** Más fallos fuera de lo que cita la PR se verán en el push a develop. Con los 5 runs con fallos de integración
  del 18 al 31 de diciembre, la regla nueva solo deja de elegir un archivo que antes sí elegía (`test_credito_mensual_medicion`),
  y ese fallo fue un tiempo agotado de 300 s en Alembic, no un defecto de la PR.
- **Qué haría que revisáramos esto:** dos roturas en develop en un mes que la selección anterior habría visto (se baja el
  corte), o un fallo del «resto» que no salga con la suite completa (los tests dependen del orden: se apaga la reutilización
  quitando el paso `previo` y la búsqueda en `nivel`).
