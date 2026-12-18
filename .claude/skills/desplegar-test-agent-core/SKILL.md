---
name: desplegar-test-agent-core
description: >
  Mergea un PR a develop (opcional) y despliega a TEST de Coolify los recursos que cambiaron
  (API, worker, beat, conector del QR, panel), todos al mismo commit, con respaldo previo si
  hay migraciones, y verifica que quedó sano. Úsala cuando el usuario diga "desplegar a test",
  "subir esto a test", "validar en test" o pida mergear un PR y verlo corriendo. Nunca toca
  producción (eso es `desplegar-produccion`, y lo corre el dueño).
disable-model-invocation: true
---

# Desplegar a test (agent-core, worker, beat, conector y panel)

Ciclo: PR → `develop` → (respaldo) → deploy → verificación. Todo lo mecánico está en
`.claude/skills/coolify-diagnostico/scripts/coolify.sh` (alias de test: `api worker beat
conector panel landing`). La fuente de verdad de UUID y puertos es `docs/despliegue-coolify.md`;
si el documento y esta skill difieren, gana el documento y se corrige la skill.

> ⚠️ En Coolify la app **de producción** (`ggzjdyc7zsemt6kzafx5rg7m`) también se llama
> `agent-core-test`. Guiarse por el UUID y por `coolify.environmentName`, nunca por el nombre. El
> script rechaza cualquier deploy que no sea de un alias de test y el hook `guards.py` pregunta
> ante cualquier comando sobre UUID de producción.

## Reglas de la casa (no negociables)

1. **Solo con OK explícito del dueño en la sesión y token pedido en ese momento.** El token de
   la API de Coolify no se guarda en ningún archivo ni en memoria, y no se reutiliza uno que
   aparezca en un resumen pegado. Sin OK: pedirle que despliegue él y esperar.
2. **Los recursos del backend se despliegan juntos y al mismo commit**: API, worker, beat **y
   conector** (`yqd5gq5…`). El 2026-12-01 el conector quedó atrás porque `develop` avanzó a mitad
   del despliegue. Fijar el commit objetivo al empezar y no mergear nada más hasta terminar.
3. **Orden**: primero la API (aplica las migraciones al arrancar); cuando esté `healthy`,
   worker, beat y conector; el panel solo si cambió.
4. Un `POST …/restart` **reconstruye desde `develop`**, no reinicia la imagen vigente. Para cargar
   variables nuevas hay que avisar que habrá rebuild y comprobar antes que `develop` esté sano.

## 0. Estado de partida

```bash
S=.claude/skills/coolify-diagnostico/scripts/coolify.sh
$S inventario                      # qué commit corre cada recurso de test
$S verificar-test                  # ¿estaba sano antes de tocar nada?
git fetch origin && git log --oneline <commit-desplegado>..origin/develop   # qué entra
git diff --name-only <commit-desplegado>..origin/develop -- alembic/versions 'packages/*/alembic/versions'
```

Si el rango trae **migraciones**: ir al paso 2 (respaldo). Si cambia código de tareas Celery,
worker y beat son obligatorios (misma imagen; si no, siguen con el código anterior).

## 1. Mergear el PR (si se pidió)

- Si la PR sigue en borrador, pásala a listo (`gh pr ready <n>`) para que corra su CI. Es
  tarde: lo normal es pasarla a listo al terminar el trabajo (skill `abrir-pr`, paso 7).
- CI de la PR en verde. El "Gate de evals" tiene 2-3 escenarios flaky por criterio del LLM;
  confirmar en el log del job que lo que falla es eso y no un `ModuleNotFoundError` o un fallo
  que rompa todos los escenarios (ahí sí es infraestructura). Ante la duda, agente `ci-triage`.
- Confirmar el merge con el usuario (es visible para terceros). Mejor con la skill `mergear-pr`.
- Después del merge, **esperar el CI del push a develop** (integración completa y evals):

```bash
gh run list --workflow ci.yml --branch develop --event push --limit 1
gh run watch <run-id> --exit-status
```

Si sale en rojo, **no desplegar**: avisar con el paso que falló.

## 2. Respaldo previo (solo si hay migraciones nuevas)

Pedir permiso (lee datos del entorno) y usar la skill `respaldo-test`, que lo guarda en
`respaldos-test/` con nombre estándar y lo valida al terminar:

```bash
R=.claude/skills/respaldo-test/scripts/respaldo.sh
$R crear antes-<migración>             # p. ej. antes-0170; añadir --tenants si cambian artefactos en disco
$R verificar <archivo>                 # recomendado si la migración borra o transforma datos
```

Si una migración borra o transforma datos (ej. SUB-0013), correr su **precheck** antes de
desplegar y reportar el resultado. Los datos de test son de prueba (se pueden borrar si chocan
con una migración), pero avisar y respaldar antes.

## 3. Desplegar

Pedir el token al dueño y pasarlo solo en la línea de comandos:

```bash
COOLIFY_TOKEN='<id>|<texto>' $S deploy api        # → {"deployment_uuid": "..."}
$S esperar api                                    # sondea coolify-db cada 15 s (sin token)
$S estado api                                     # healthy, commit, reinicios
# con la API healthy:
COOLIFY_TOKEN='…' $S deploy worker; $S esperar worker
COOLIFY_TOKEN='…' $S deploy beat;   $S esperar beat
COOLIFY_TOKEN='…' $S deploy conector; $S esperar conector
COOLIFY_TOKEN='…' $S deploy panel;  $S esperar panel     # solo si cambió el panel
```

Si un build falla: `$S fallo <alias>` muestra la cola del log. Los timeouts de red de pip o
GitHub desde esta máquina son frecuentes (2 builds fallidos el 2026-12-01): reintentar el deploy;
el contenedor viejo sigue vivo mientras tanto. Un contenedor en crash-loop bloquea el siguiente
deploy (`No such container`): pedir permiso para `docker rm -f <contenedor>` y relanzar.

## 4. Verificar (no basta el "finished" de Coolify)

```bash
$S verificar-test
```

Comprueba, y falla con exit 1 si algo no cuadra: `environmentName=test` en cada recurso;
`healthy` / `Up`; 0 reinicios; **los cuatro del backend en el mismo commit**; migración del core
igual al head de `origin/develop`; versiones de cada pack; 0 tablas con RLS sin FORCE;
`/healthz`, `/healthz/deep` y panel `/login` por los puertos locales (por el dominio, Cloudflare
Access redirige).

Además, comprobar a mano que el **código del cambio** está en el contenedor nuevo:

```bash
docker exec <contenedor-api> grep -n "<línea del cambio>" /app/<ruta.py>
```

Para probar lógica sin credenciales del panel se puede correr código dentro del contenedor
(`docker exec … python3 -c`, importando bajo `tenant_scope`). Si hace INSERT/UPDATE/DELETE,
cuenta como escritura en datos del entorno: pedir permiso. Los datos demo se siembran con
`docker exec <contenedor-api> python scripts/seed_demo_login.py` (con permiso).

Si se desplegó un cambio de **playbooks, voz o skills de un agente**: las releases no se
reconstruyen solas; republicar el agente (nota: una release congela voz y playbooks).

## 5. Reportar

Con datos, no adjetivos: commit desplegado en cada recurso, migraciones (core y packs), RLS,
resultado de `/healthz` y `/login`, ruta del respaldo si lo hubo, y lo que quedó a medias. Dejar
una memoria `despliegue-test-<fecha>` si el despliegue trae decisiones o pendientes. A producción
se llega con la skill `release` (PR develop → main) y `desplegar-produccion`.

## Si algo falla

| Síntoma | Causa probable | Qué hacer |
| --- | --- | --- |
| Deploy "Success" pero el contenedor desaparece | migración pendiente o import roto | `docker logs <contenedor>`; buscar el traceback |
| `restart` movió el commit | restart = rebuild desde develop | ver regla 4; restaurar con `$S imagenes api` y `coolify-diagnostico` |
| Worker en bucle de reinicios tras rebuild | dependencia sin fijar en develop (ej. kombu/packaging, #678) | `docker logs`; restaurar imagen anterior |
| Conector en otro commit | se desplegó aparte | `deploy conector` otra vez |
| Gate de evals rojo en CI | flaky del LLM vs infra real | ver paso 1 |
| Conector con dos contenedores falla | duplicado vivo | `$S estado conector`; quitar el sobrante con permiso |
