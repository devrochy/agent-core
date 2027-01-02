---
name: desplegar-produccion
description: >
  Guía el despliegue a PRODUCCIÓN en Coolify, que ejecuta el dueño: preflight de solo lectura,
  respaldo, orden de los recursos (API → worker/beat → conector → panel/landing), comandos listos para
  copiar, verificación posterior y rollback. Úsala cuando el dueño diga "vamos a desplegar a
  producción", "subir a prod" o "aplicar la release". Claude prepara y verifica; no despliega.
  Complementa a `release` (PR develop → main, CHANGELOG, tag).
disable-model-invocation: true
argument-hint: "[api|panel|landing|todo]"
---

# Desplegar a producción (lo corre el dueño)

**Claude no ejecuta deploys de producción** (`deploy-test-lo-hace-usuario`, `docs/runbooks/observabilidad.md`).
Esta skill hace tres cosas: (1) prepara y comprueba todo lo que se puede leer sin riesgo, (2) le
da al dueño los comandos exactos en orden, (3) verifica el resultado leyendo. El script rechaza
alias de producción en `deploy`; el hook `guards.py` pregunta ante cualquier comando que toque un
UUID de producción.

Producción hoy (verificado 2026-12-01): Coolify local de esta máquina, entorno `production`,
base **`agent_core_prod`** dentro del Postgres `huvhzaxim2notqkcxqa5930a`. Para ver el estado real
en cualquier momento: `$S inventario`.

| Alias del script | Recurso | UUID | Puerto / rama |
| --- | --- | --- | --- |
| `p-api` | app (en Coolify se llama `agent-core-test`) | `ggzjdyc7zsemt6kzafx5rg7m` | `127.0.0.1:3003`, `main` |
| `p-worker` / `p-beat` | Celery | `wv6kycjeae0lmfj11dprkasq` / `hwh7s5gscnn1k3yqf88xceja` | `main` |
| `p-conector` | WhatsApp por QR (`agent-core-prod-connector`) | `g89hlzoxtt3tpioezrmono22` | `main` |
| `p-panel` | panel-web | `5tunkm0hek7kjn7zzgggqc5b` | `main` |
| `p-landing` | solvershub-landing | `fupeqdguanrrt61pncihbwzf` | `main` |

`S=.claude/skills/coolify-diagnostico/scripts/coolify.sh`

## Puertas de entrada (todo debe cumplirse; si no, no hay deploy)

1. **Pasó por test**: el commit a desplegar está corriendo en test (`$S inventario`) y las
   pruebas del dueño sobre ese cambio están hechas. Lo que no pasó por test no entra.
2. **Release hecha** con la skill `release`: PR develop → main mergeado, CI de `main` en verde,
   versión alineada en `pyproject.toml`, CHANGELOG y tag.
3. **Ventana**: no viernes por la tarde sin razón escrita. Avisar al equipo si afecta clientes.
4. **Variables nuevas** cargadas en Coolify **antes** del deploy, en app, worker y beat
   (`docs/despliegue-coolify.md` › Variables por recurso). Los env de Coolify van cifrados: se
   cargan por UI o API, nunca por SQL.
5. **Secretos y túneles intactos**: no tocar el TXT de verificación de Meta en Cloudflare ni la
   configuración del túnel.

## Preflight (Claude, solo lectura)

```bash
$S verificar-prod        # estado ANTES de tocar nada; guarda la salida en el reporte
git fetch origin && git log --oneline origin/main..origin/develop     # alcance (si aún no se mergeó)
git diff --name-only <commit-en-prod>..origin/main -- alembic/versions 'packages/*/alembic/versions'
```

`verificar-prod` imprime la migración actual de `agent_core_prod` contra el head de `origin/main`:
si difieren, **esas migraciones se aplicarán en el arranque de la API** (`AGENT_CORE_ROLE=api`
migra; worker y beat no). Revisar cada una con la skill `db-migration` / agente
`auditor-multitenant`: sin pérdida de datos no prevista, aplicables y reversibles.

Reportar al dueño: commit actual → commit objetivo, migraciones que entran, variables nuevas,
paquetes de packs que suben de versión, y el rollback concreto (abajo).

## Respaldo (siempre antes de migrar, mientras no exista PITR — HU-ARCH-03)

Lo corre el dueño:

```bash
docker exec huvhzaxim2notqkcxqa5930a pg_dump -U postgres -Fc agent_core_prod \
  > ~/Proyectos/solvershub/respaldos/prod-$(date +%Y%m%d-%H%M)-antes-<release>.dump
ls -lh ~/Proyectos/solvershub/respaldos | tail -2     # comprobar que no pesa 0
```

## Despliegue (el dueño, en este orden)

Token de la API de Coolify **de producción**, pedido en el momento y sin guardar. Un solo
Coolify en juego para test y prod en esta máquina; los UUID distinguen el entorno.

```bash
T='<id>|<texto>'
H="Authorization: Bearer $T"
# 1. API primero: migra al arrancar
curl -s -X POST "http://127.0.0.1:8000/api/v1/applications/ggzjdyc7zsemt6kzafx5rg7m/start" -H "$H" -H "Accept: application/json"
```

Claude puede vigilar sin token: `$S esperar p-api` y `$S estado p-api`. **Cuando la API esté
`healthy` y en el commit nuevo**, siguiente:

```bash
# 2. worker y beat al MISMO commit (el beat en una sola instancia)
curl -s -X POST "http://127.0.0.1:8000/api/v1/applications/wv6kycjeae0lmfj11dprkasq/start" -H "$H" -H "Accept: application/json"
curl -s -X POST "http://127.0.0.1:8000/api/v1/applications/hwh7s5gscnn1k3yqf88xceja/start" -H "$H" -H "Accept: application/json"
# 3. conector de WhatsApp por QR, al MISMO commit (no mientras un negocio se esté vinculando)
curl -s -X POST "http://127.0.0.1:8000/api/v1/applications/g89hlzoxtt3tpioezrmono22/start" -H "$H" -H "Accept: application/json"
# 4. panel y landing, solo si cambiaron
curl -s -X POST "http://127.0.0.1:8000/api/v1/applications/5tunkm0hek7kjn7zzgggqc5b/start" -H "$H" -H "Accept: application/json"
curl -s -X POST "http://127.0.0.1:8000/api/v1/applications/fupeqdguanrrt61pncihbwzf/start" -H "$H" -H "Accept: application/json"
```

Notas que ya costaron incidentes:
- Nunca dos conectores a la vez con la misma sesión: comprobar con `docker ps` que no convivan el
  contenedor viejo y el nuevo (`docs/despliegue-coolify.md` › Conector de WhatsApp Web).
- `restart` **reconstruye desde la rama**, no reinicia; para cambios de env también hay redeploy (`/start`).
- Un build puede fallar por timeouts de red (pip/GitHub): `$S fallo p-api`; el contenedor
  viejo sigue sirviendo, reintentar.
- Un contenedor en crash-loop bloquea el siguiente deploy: `docker rm -f` del atascado y relanzar.
- **Nunca** editar AgentSpec, prompts ni datos directamente en la BD de producción: se versiona
  en el panel y se activa o revierte con `agent-core agent activate|rollback`.

## Verificación posterior

```bash
$S verificar-prod
```

Lee: `environmentName=production`; healthy / Up y 0 reinicios; **app, worker, beat y conector en el
mismo commit**; migración de `agent_core_prod` = head de `origin/main` y versiones de packs; 0 tablas
con RLS sin FORCE; `app.solvershub.site/healthz` y `www` por HTTP (un cero en el log del túnel no
prueba nada: mirar la respuesta). Dentro del contenedor de la API, el dueño corre:

```bash
docker exec <contenedor-api> python scripts/verificar_aislamiento.py
docker exec <contenedor-api> python scripts/verify_production.py     # latido del worker incluido
```

Después: checklist de producción en el panel (`rls_forced` en verde) y un turno real con «Probar
asistente» si el cambio toca el motor.

## 24 h de observación

Contra la línea base de la release anterior (skill `obs-verificar` cuando exista; si no,
Grafana › dashboards): tasa de escalamiento, costo por conversación, errores de tool y packs
auto-deshabilitados, webhooks rechazados, DLQ, latencia, `agentcore_worker_heartbeat_age_seconds`.
Cualquiera peor que la línea base → rollback, sin discusión. Tabla de respuesta por alerta en
`docs/runbooks/observabilidad.md` §4.

## Rollback (escrito en el PR de la release, ejecutado por el dueño)

1. **Código**: `git revert -m 1 <merge>` en `main` y redeploy en el mismo orden. O restaurar la
   imagen anterior (ver `coolify-diagnostico` › imágenes): el contenedor previo suele seguir en
   disco como imagen sin etiqueta.
2. **Migraciones**: `alembic downgrade` en orden inverso de las del rango (lista explícita en el
   PR). Si una migración no es reversible, restaurar el respaldo (`pg_restore`) con el servicio
   parado — decisión del dueño.
3. **Agentes**: `agent-core agent rollback <tenant>` si cambió un AgentSpec o un playbook.

## Al terminar

Reporte con datos: commit antes/después por recurso, migraciones aplicadas, respaldo (ruta y
tamaño), salida de `verificar-prod`, y lo que quedó pendiente. Dejar una memoria
`despliegue-produccion-<fecha>` con el commit, el respaldo y el grupo anterior para rollback.
