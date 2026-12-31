#!/usr/bin/env bash
# Operación de Coolify (local) para las skills desplegar-test-agent-core,
# desplegar-produccion y coolify-diagnostico.
#
#   coolify.sh inventario                 recursos por entorno, último deploy y contenedor
#   coolify.sh estado <alias|uuid>        contenedor, entorno, commit, reinicios, último deploy
#   coolify.sh fallo <alias|uuid>         cola del log del último deploy (lee coolify-db, sin token)
#   coolify.sh imagenes <alias|uuid>      imágenes del recurso (para restaurar una anterior)
#   coolify.sh deploy <alias>             dispara el deploy (SOLO test; pide COOLIFY_TOKEN)
#   coolify.sh esperar <alias|uuid> [seg] espera a que el último deploy termine (sin token)
#   coolify.sh verificar-test             chequeo post-despliegue de test (solo lectura)
#   coolify.sh verificar-prod             chequeo de solo lectura de producción
#
# Alias de test: api worker beat conector panel landing. Producción: p-api p-worker
# p-beat p-panel p-landing (solo lectura: el deploy de producción lo corre el dueño).
#
# El token de la API de Coolify NO se guarda en ningún lado: se pasa en la línea
# de comandos (COOLIFY_TOKEN=... coolify.sh deploy api) y solo `deploy` lo usa.
set -uo pipefail

COOLIFY_URL="${COOLIFY_URL:-http://127.0.0.1:8000}"
REPO="${REPO_BACKEND:-$HOME/Proyectos/solvershub/solvershub-backend}"
PG_TEST="48h2r2laml64eyrggfg6eqld"
PG_PROD="huvhzaxim2notqkcxqa5930a"

declare -A UUID=(
  [api]=tr0vpdei5av6szcgwpe1vwcg [worker]=uqfcdd4a3cf5d4iqa0uosrp0 [beat]=set9kgdxianzvsmprklzyym7
  [conector]=yqd5gq5j1r1wrgqtjedom16m [panel]=eyfamlms7ipmba4h6cct2i4a [landing]=gc4h8s4jlv2t0umvuzyclgnu
  [p-api]=ggzjdyc7zsemt6kzafx5rg7m [p-worker]=wv6kycjeae0lmfj11dprkasq [p-beat]=hwh7s5gscnn1k3yqf88xceja
  [p-panel]=5tunkm0hek7kjn7zzgggqc5b [p-landing]=fupeqdguanrrt61pncihbwzf
  [p-conector]=g89hlzoxtt3tpioezrmono22
)
TEST_ALIASES=(api worker beat conector panel landing)
PROD_ALIASES=(p-api p-worker p-beat p-conector p-panel p-landing)

sql() { docker exec coolify-db psql -U coolify -d coolify -tA -F '|' -c "$1"; }
resolver() { echo "${UUID[$1]:-$1}"; }
es_prod() { local u a; u="$(resolver "$1")"; for a in "${PROD_ALIASES[@]}"; do [ "${UUID[$a]}" = "$u" ] && return 0; done; return 1; }
contenedor() { docker ps --format '{{.Names}}' | grep -m1 "^$1" || true; }
entorno_de() { docker inspect --format '{{index .Config.Labels "coolify.environmentName"}}' "$1" 2>/dev/null; }
commit_de() { docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$1" 2>/dev/null | grep -m1 '^SOURCE_COMMIT=' | cut -d= -f2 | cut -c1-8; }
ok() { printf '  \033[32mOK\033[0m   %s\n' "$*"; }
mal() { printf '  \033[31mFALLA\033[0m %s\n' "$*"; FALLAS=$((FALLAS+1)); }
FALLAS=0

ultimo_deploy() {  # <uuid> -> id|deployment_uuid|status|commit|created_at
  sql "select q.id,q.deployment_uuid,q.status,left(q.commit,8),q.created_at::timestamp(0) from application_deployment_queues q
       join applications a on a.id::text=q.application_id where a.uuid='$1' order by q.id desc limit 1"
}

cmd_inventario() {
  sql "select e.name,a.uuid,a.name from applications a join environments e on e.id=a.environment_id
       where e.name in ('test','production') order by e.name,a.name" | while IFS='|' read -r env uuid nombre; do
    c="$(contenedor "$uuid")"; est="-"; com="-"
    [ -n "$c" ] && est="$(docker ps --filter "name=^$c" --format '{{.Status}}' | cut -c1-24)" && com="$(commit_de "$c")"
    printf '%-10s %-26s %-36s %-9s %s\n' "$env" "$uuid" "$nombre" "${com:--}" "$est"
  done
}

cmd_estado() {
  local u c; u="$(resolver "$1")"; c="$(contenedor "$u")"
  [ -z "$c" ] && { echo "Sin contenedor corriendo para $u"; ultimo_deploy "$u"; return 1; }
  echo "contenedor : $c"
  echo "entorno    : $(entorno_de "$c")"
  echo "estado     : $(docker ps --filter "name=^$c" --format '{{.Status}}')"
  echo "commit     : $(commit_de "$c")"
  echo "reinicios  : $(docker inspect --format '{{.RestartCount}}' "$c")"
  echo "último dep.: $(ultimo_deploy "$u")   (id|deployment|status|commit|fecha)"
}

cmd_fallo() {
  local u; u="$(resolver "$1")"
  local fila; fila="$(ultimo_deploy "$u")"; echo "último deploy: $fila"
  sql "select o->>'output' from application_deployment_queues q join applications a on a.id::text=q.application_id,
       jsonb_array_elements(q.logs::jsonb) o where a.uuid='$u' and q.id=${fila%%|*} and (o->>'hidden')::boolean is false
       order by (o->>'order')::int desc limit 40" | tac | cut -c1-240
  echo "--- Si dice timeout de red (pip/GitHub), reintentar el deploy. El contenedor viejo sigue vivo."
}

cmd_imagenes() {
  local u; u="$(resolver "$1")"
  docker images --format '{{.Repository}}:{{.Tag}}\t{{.ID}}\t{{.CreatedSince}}\t{{.Size}}' | grep -E "^$u|<none>" | head -12
}

cmd_deploy() {
  local a="$1"
  if es_prod "$a" || [ -z "${UUID[$a]:-}" ]; then
    echo "Rechazado: '$a' no es un alias de test. El deploy de producción lo corre el dueño (skill desplegar-produccion)." >&2; exit 2
  fi
  [ -z "${COOLIFY_TOKEN:-}" ] && { echo "Falta COOLIFY_TOKEN (pedírselo al dueño; no se guarda)." >&2; exit 2; }
  local c; c="$(contenedor "${UUID[$a]}")"
  if [ -n "$c" ] && [ "$(entorno_de "$c")" != "test" ]; then
    echo "Rechazado: el contenedor $c no tiene coolify.environmentName=test." >&2; exit 2
  fi
  curl -sS -X POST "$COOLIFY_URL/api/v1/applications/${UUID[$a]}/start" \
    -H "Authorization: Bearer $COOLIFY_TOKEN" -H "Accept: application/json"; echo
}

cmd_esperar() {
  local u fin; u="$(resolver "$1")"; fin=$((SECONDS + ${2:-900}))
  while [ $SECONDS -lt $fin ]; do
    local f s; f="$(ultimo_deploy "$u")"; s="$(echo "$f" | cut -d'|' -f3)"
    echo "$(date +%T) $f"
    case "$s" in finished) return 0;; failed|cancelled-by-user) echo "Deploy $s: ver 'fallo'." >&2; return 1;; esac
    sleep 15
  done
  echo "Tiempo agotado." >&2; return 1
}

# ---- verificaciones ---------------------------------------------------------
verificar_entorno() {  # <pg> <base> <esperado_env> <rama_git> <aliases...>
  local pg="$1" bd="$2" esperado="$3" rama="$4"; shift 4
  local commits=()
  for a in "$@"; do
    local c; c="$(contenedor "${UUID[$a]}")"
    if [ -z "$c" ]; then mal "$a: sin contenedor"; continue; fi
    local env st com rc; env="$(entorno_de "$c")"; st="$(docker ps --filter "name=^$c" --format '{{.Status}}')"
    com="$(commit_de "$c")"; rc="$(docker inspect --format '{{.RestartCount}}' "$c")"
    [ "$env" = "$esperado" ] && ok "$a: environmentName=$env" || mal "$a: environmentName=$env (esperado $esperado)"
    case "$a" in *api|*panel|*landing) echo "$st" | grep -q healthy && ok "$a: healthy ($com)" || mal "$a: $st";;
                 *) echo "$st" | grep -q '^Up' && ok "$a: $st ($com)" || mal "$a: $st";; esac
    [ "$rc" = "0" ] && ok "$a: 0 reinicios" || mal "$a: $rc reinicios"
    case "$a" in *api|*worker|*beat|*conector) commits+=("$com");; esac
  done
  [ "$(printf '%s\n' "${commits[@]}" | sort -u | wc -l)" -le 1 ] && ok "backend: todos en el mismo commit (${commits[0]:-?})" \
    || mal "backend: commits distintos: ${commits[*]}"

  echo "-- migraciones"
  (cd "$REPO" && git fetch -q origin "$rama" 2>/dev/null)
  local head_core; head_core="$(cd "$REPO" && git ls-tree --name-only "origin/$rama" alembic/versions/ 2>/dev/null \
    | sed 's#.*/##' | grep -E '^[0-9]{4}_' | sort | tail -1 | cut -c1-4)"
  local db_core; db_core="$(docker exec "$pg" psql -U postgres -d "$bd" -tAc 'SELECT version_num FROM alembic_version;' 2>/dev/null)"
  [ -n "$head_core" ] && [ "$head_core" = "$db_core" ] && ok "core en $db_core" \
    || mal "core: base=$db_core, origin/$rama=$head_core (¿falta migrar o el deploy no es de esa rama?)"
  docker exec "$pg" psql -U postgres -d "$bd" -tAc "select tablename from pg_tables where tablename like 'alembic_version_pack_%' order by 1" 2>/dev/null |
    while read -r t; do
      v="$(docker exec "$pg" psql -U postgres -d "$bd" -tAc "select version_num from $t")"; echo "     $t = $v"
    done

  echo "-- RLS"
  local rls; rls="$(docker exec "$pg" psql -U postgres -d "$bd" -tAc "select c.relname from pg_class c join pg_namespace n on n.oid=c.relnamespace
    where n.nspname='public' and c.relkind='r' and c.relrowsecurity and not c.relforcerowsecurity;" 2>/dev/null)"
  if ! docker exec "$pg" psql -U postgres -d "$bd" -tAc 'select 1' >/dev/null 2>&1; then mal "RLS: no se pudo consultar la base"
  elif [ -z "$rls" ]; then ok "0 tablas con RLS sin FORCE"; else mal "RLS sin FORCE: $(echo "$rls" | tr '\n' ' ')"; fi
}

cmd_verificar_test() {
  echo "== TEST"
  verificar_entorno "$PG_TEST" agent_core test develop api worker beat conector panel
  echo "-- HTTP local"
  [ "$(curl -s http://127.0.0.1:3013/healthz)" = '{"status":"ok"}' ] && ok "API /healthz" || mal "API /healthz"
  curl -s http://127.0.0.1:3013/healthz/deep | grep -q '"status":"ok"' && ok "API /healthz/deep" || mal "API /healthz/deep"
  [ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:3014/login)" = "200" ] && ok "panel /login 200" || mal "panel /login"
  echo; [ "$FALLAS" -eq 0 ] && echo "TODO EN VERDE" || { echo "$FALLAS fallas"; return 1; }
}

cmd_verificar_prod() {
  echo "== PRODUCCIÓN (solo lectura)"
  verificar_entorno "$PG_PROD" agent_core_prod production main p-api p-worker p-beat p-conector p-panel p-landing
  echo "-- HTTP"
  for u in https://app.solvershub.site/healthz https://www.solvershub.site/; do
    echo "     $(curl -s -o /dev/null -m 10 -w '%{http_code}' "$u") $u"
  done
  echo "     procesos cloudflared: $(pgrep -c -x cloudflared) (test y prod, 2 por túnel; si baja, ver el watchdog)"
  echo "     El 'verify_production.py' y 'verificar_aislamiento.py' los corre el dueño dentro del contenedor de la API."
  echo; [ "$FALLAS" -eq 0 ] && echo "TODO EN VERDE" || { echo "$FALLAS fallas"; return 1; }
}

case "${1:-}" in
  inventario) cmd_inventario;;
  estado) cmd_estado "${2:?alias o uuid}";;
  fallo) cmd_fallo "${2:?alias o uuid}";;
  imagenes) cmd_imagenes "${2:?alias o uuid}";;
  deploy) cmd_deploy "${2:?alias de test}";;
  esperar) cmd_esperar "${2:?alias o uuid}" "${3:-}";;
  verificar-test) cmd_verificar_test;;
  verificar-prod) cmd_verificar_prod;;
  *) sed -n '2,17p' "$0"; exit 1;;
esac
