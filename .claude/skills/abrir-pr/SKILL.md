---
name: abrir-pr
description: >
  Abre un PR de agent-core hacia develop con todo verificado: fragmento de changelog,
  números de migración y ADR libres frente a develop y a los PRs abiertos, una sola cabeza de
  Alembic, tests sin nombres repetidos, ruff y pytest en verde, y el cuerpo armado con la
  plantilla del repo. Lo abre en borrador y lo pasa a listo cuando el trabajo de la rama
  terminó. Usar cuando el usuario diga "abre el PR", "sube esto a PR", "ya está listo para
  PR" o "pásalo a listo". No mergea ni despliega.
argument-hint: "[título convencional, p. ej. feat(editor): … (HU-AOS-50)]"
---

Abre el PR de la rama actual hacia **`develop`**. `$ARGUMENTS` es el título si el usuario lo
dio; si no, propónlo (formato `tipo(ámbito): resumen (HU-XXX)`).

Los release a `main` van por la skill `release`, no por esta. Mergear y desplegar a test
va por `desplegar-test-agent-core`.

## Reglas que no se saltan

- **Nunca** `--no-verify`, `git push --force`, ni abrir el PR si el verificador da `ERROR`.
  Se arreglan (o se le explica al usuario por qué no se puede) antes de continuar.
- Si el árbol tiene cambios sin commitear, **pregunta** antes de commitear: no commitees por
  tu cuenta cosas que el usuario no te pidió incluir.
- Crear el PR es publicar: muestra título y cuerpo completos y **espera el OK del usuario**
  antes de `git push` y `gh pr create`.
- El PR se abre **en borrador** (`--draft`): el hook bloquea `gh pr create` hacia `develop`
  sin esa opción. En borrador el CI no corre, así que los commits que siguen llegando a la
  rama no gastan runner. Se pasa a listo en el paso 7, no al momento de mergear.
- No marques casillas de la plantilla que no hayas verificado. Una casilla sin marcar con
  la nota «no aplica» es mejor que una marca falsa.

## Pasos

1. **Verificador.** Desde la raíz del repo o worktree:
   `python3 -I .claude/skills/abrir-pr/verificar_pr.py --titulo "<título>"`
   (hace `git fetch`; con `--sin-fetch` no). El hook `guards.py` lo vuelve a correr antes de
   `gh pr create` hacia `develop` y bloquea el comando si da `ERROR`. Revisa fragmento de changelog, migraciones
   (número libre en develop y en PRs abiertos, una cabeza de Alembic, tenant_id + RLS),
   ADR, nombres de test repetidos, `.env` versionados y el formato del título. Sale con 1
   si hay errores. Si el número de migración o de ADR choca, renumera **solo las líneas de
   tu commit** (`git show <sha> --unified=0`): un reemplazo global ya pisó referencias ajenas.
2. **Lint y tests.** El `.venv/bin` tiene el shebang roto: usa `python -m`.
   - `python -m ruff check` (el `pre-commit` ya lo corre, pero confírmalo).
   - `timeout 900 python -m pytest -q` **completo**, no por carpetas: recoge `tests/` e
     `integration/` juntos y así aparecen los choques de nombres que por separado no se ven.
   - En un worktree, el venv es el del checkout principal: exporta
     `PYTHONPATH=$PWD:$(ls -d $PWD/packages/*/ | tr '\n' :)` y comprueba con
     `python -c "import pack_commerce; print(pack_commerce.__file__)"` que sale del worktree.
3. **Revisiones según lo que tocó el diff** (`git diff --name-only origin/develop...HEAD`):

   | Si toca | Hacer |
   |---|---|
   | `core/db/`, consultas, migraciones, tools, packs o rutas de la API | subagente `auditor-multitenant` (CLAUDE.md lo exige antes de cerrar la tanda) |
   | `docs/openapi.json` o `core/api/` | subagente `contrato-api-reviewer`; si hay cambio incompatible, no abras el PR sin que el usuario lo vea |
   | prompts, playbooks, `AgentSpec` o tools | confirmar que `evals/cassettes/` está actualizado; **no** grabar con LLM real sin OK del usuario |
   | una decisión de arquitectura | skill `adr` (número verificado contra develop y PRs abiertos) |
   | `alembic/versions/` | skill `db-migration` si no se usó al crearla |

4. **Cuerpo del PR.** Lee `.github/pull_request_template.md` y rellénalo con lo que dicen
   los commits y el diff (`git log origin/develop..HEAD`, `git diff --stat`): qué cambia y
   por qué en lenguaje de producto, qué contrato/datos toca, cómo se probó (comandos y
   resultado reales de los pasos 1–3) y los riesgos o el orden de despliegue. Termina el
   cuerpo con la línea `🤖 Generated with [Claude Code](https://claude.com/claude-code)`.
   Guárdalo en un archivo temporal, no en el repo.
5. **Confirmar.** Muestra al usuario título + cuerpo + resultado del verificador, `ruff` y
   `pytest`. Con su OK:
   - `git push -u origin <rama>`
   - `gh pr create --draft --base develop --title "<título>" --body-file <archivo>`
6. **Después.** Devuelve el enlace del PR y di que quedó en borrador. Si la app tiene las
   herramientas de PR, vincula el PR a la sesión (`get_status` y, si no aparece, `bind_pr`).
   Para ver el CI sin salir del borrador (por ejemplo, la integración que no corre en local),
   ponle la etiqueta `ejecutar-ci`: corre en cada push mientras la tenga.
7. **Pasar a listo** cuando no se esperan más commits en la rama: el usuario dice que el
   trabajo terminó o lo pide («pásalo a listo»), o la HU pasa a desplegarse (paso 10 de
   `ejecutar-hu`). No esperes a mergear: el CI tarda 10–20 min y, si se pasa a listo justo
   antes, cada PR de la tanda lo suma en serie.
   - Si hubo commits después de los chequeos del paso 2, repítelos: `ruff check`,
     `basedpyright`, `pytest -q` completo y, si tocó `docs/openapi.json` o `core/api/`, el
     subagente `contrato-api-reviewer`.
   - `gh pr ready <n>`: dispara el CI. Ofrece el Auto-fix de CI; no sondees el CI a mano.
     Si sale rojo, el subagente `ci-triage` dice si es real o flaky.
   - Mergear y desplegar a test: `desplegar-test-agent-core`, solo con OK del usuario.

## Traer develop con conflictos de versión de pack

Cambiar el contenido de un pack sube su versión (ADR-0118 §1), así que dos PR abiertos sobre el
mismo pack suben a la misma versión y el segundo en mergearse choca: en la línea de versión de
`module.py` y en los locks generados (`packages/pack-versions.lock.json`,
`packages/catalogo-nombres.lock.json`). El verificador lo avisa al abrir. Al traer develop
(`git merge origin/develop` en la rama del PR, nunca rebase ni push forzado):

- `python scripts/resolver_versiones.py`: sube la versión por encima de la de develop con el
  mismo salto, conserva la nota de la rama en el comentario y regenera los dos locks. También
  cubre el caso sin conflicto visible (las dos ramas subieron a la misma versión).
- Si dice que faltan packs en el venv, los locks saldrían mal: regístralos o usa
  `PYTHONPATH` del worktree, como dice el mensaje, y vuelve a correrlo.
- Lo que no es versión ni lock queda en conflicto para resolverlo a mano. Después, los
  chequeos del paso 2 antes de commitear el merge.

## Informe final

Enlace del PR y si quedó en borrador o listo, resultado del verificador (errores resueltos y
avisos), `ruff`/`pytest`, qué
revisiones de subagentes se hicieron y qué quedó fuera (por ejemplo, evals con LLM real sin
correr o contrato incompatible pendiente de decisión).
