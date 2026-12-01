#!/usr/bin/env bash
# Respaldos de la base de TEST (agent_core). Producción NO: el respaldo de producción lo corre el dueño
# (skill desplegar-produccion).
#
#   respaldo.sh crear <motivo> [--tenants]   pg_dump -Fc con nombre estándar, validado al terminar
#   respaldo.sh listar                       respaldos, tamaño, edad y migración con que se tomaron
#   respaldo.sh verificar <archivo>          lo restaura en una base de usar y tirar y la compara
#   respaldo.sh retener [dias] [--aplicar]   qué se puede borrar (por defecto solo lista)
#
# Nombre: test-AAAAMMDD-HHMM-<migración>-<motivo>.dump  (+ test-…-tenants.tgz con --tenants)
# Para conservar uno para siempre, añade «conservar» al motivo: retener nunca lo propone.
set -uo pipefail

PG="${PG_TEST:-48h2r2laml64eyrggfg6eqld}"
BD=agent_core
DIR="${RESPALDOS_TEST:-$HOME/Proyectos/solvershub/respaldos-test}"
API_PREFIJO=tr0vpdei5av6szcgwpe1vwcg
MINIMO_A_CONSERVAR=5
psql_() { docker exec "$PG" psql -U postgres -d "${2:-$BD}" -tAc "$1"; }

crear() {
  local motivo="${1:-}"; shift || true
  [ -z "$motivo" ] && { echo "Falta el motivo (p. ej. antes-0170, antes-purga, antes-republicar)." >&2; exit 1; }
  motivo="$(echo "$motivo" | tr 'A-Z ' 'a-z-' | tr -cd 'a-z0-9._-')"
  mkdir -p "$DIR"
  local mig fecha base
  mig="$(psql_ 'select version_num from alembic_version')" || { echo "No se pudo leer la base de test." >&2; exit 1; }
  fecha="$(date +%Y%m%d-%H%M)"; base="$DIR/test-$fecha-$mig-$motivo"
  [ -e "$base.dump" ] && { echo "Ya existe $base.dump (mismo minuto y motivo)." >&2; exit 1; }
  local libre; libre="$(df --output=avail -BM "$DIR" | tail -1 | tr -dc 0-9)"
  local tam; tam="$(psql_ "select pg_database_size('$BD')/1024/1024")"
  [ "$libre" -lt $((tam + 500)) ] && { echo "Poco espacio: libres ${libre} MB, base ${tam} MB." >&2; exit 1; }

  echo "==> pg_dump de $BD (migración $mig, base ${tam} MB)"
  docker exec "$PG" pg_dump -U postgres -Fc "$BD" > "$base.dump.tmp" || { rm -f "$base.dump.tmp"; echo "pg_dump falló." >&2; exit 1; }
  [ -s "$base.dump.tmp" ] || { rm -f "$base.dump.tmp"; echo "El volcado salió vacío." >&2; exit 1; }
  # El archivo debe ser legible por pg_restore: se valida el índice antes de darlo por bueno.
  local n; n="$(docker exec -i "$PG" pg_restore -l < "$base.dump.tmp" | grep -c 'TABLE DATA')"
  [ "$n" -gt 0 ] || { rm -f "$base.dump.tmp"; echo "El volcado no tiene tablas con datos." >&2; exit 1; }
  mv "$base.dump.tmp" "$base.dump"; chmod 600 "$base.dump"
  echo "    $base.dump  ($(du -h "$base.dump" | cut -f1), $n tablas con datos)"

  if [ "${1:-}" = "--tenants" ]; then
    local api; api="$(docker ps --format '{{.Names}}' | grep -m1 "^$API_PREFIJO")"
    [ -z "$api" ] && { echo "Sin contenedor de la API: no se respaldaron los artefactos de tenants." >&2; exit 1; }
    docker exec "$api" tar czf - -C /app/tenants . > "$base-tenants.tgz.tmp" && [ -s "$base-tenants.tgz.tmp" ] \
      && mv "$base-tenants.tgz.tmp" "$base-tenants.tgz" && chmod 600 "$base-tenants.tgz" \
      && echo "    $base-tenants.tgz  ($(du -h "$base-tenants.tgz" | cut -f1))" \
      || { rm -f "$base-tenants.tgz.tmp"; echo "Falló el respaldo de artefactos de tenants." >&2; exit 1; }
  fi
  echo "LISTO: $base.dump"
}

listar() {
  [ -d "$DIR" ] || { echo "No existe $DIR"; return; }
  printf '%-62s %8s %6s  %s\n' ARCHIVO TAMAÑO EDAD MIGRACIÓN
  local f hoy; hoy=$(date +%s)
  for f in $(ls -1t "$DIR" | grep -E '\.(dump|tgz|sql)$'); do
    local mig; mig="$(echo "$f" | grep -oE -- '-(0[0-9]{3}|antes-0[0-9]{3})' | head -1 | grep -oE '0[0-9]{3}')"
    printf '%-62s %8s %5sd  %s\n' "$f" "$(du -h "$DIR/$f" | cut -f1)" "$(( (hoy - $(stat -c %Y "$DIR/$f")) / 86400 ))" "${mig:--}"
  done
  echo; echo "Total: $(du -sh "$DIR" | cut -f1) en $DIR"
}

verificar() {
  local f="${1:-}"; [ -f "$f" ] || { [ -f "$DIR/$f" ] && f="$DIR/$f"; }
  [ -f "$f" ] || { echo "No encuentro el archivo '${1:-}'." >&2; exit 1; }
  local tmp="respaldo_verif_$$"
  echo "==> $f"
  docker exec -i "$PG" pg_restore -l < "$f" >/dev/null 2>&1 || { echo "FALLA: pg_restore no puede leer el índice." >&2; exit 1; }
  echo "==> restaurando en la base temporal $tmp (no toca $BD)"
  docker exec "$PG" psql -U postgres -tAc "create database $tmp" >/dev/null || exit 1
  docker exec -i "$PG" pg_restore -U postgres -d "$tmp" --no-owner --no-privileges < "$f" >/tmp/respaldo-verif.$$.log 2>&1
  local rc=$?
  local errs; errs="$(grep -c 'error:' /tmp/respaldo-verif.$$.log)"
  local tr to mr mo
  tr="$(psql_ "select count(*) from pg_tables where schemaname='public'" "$tmp")"
  to="$(psql_ "select count(*) from pg_tables where schemaname='public'")"
  mr="$(psql_ 'select version_num from alembic_version' "$tmp" 2>/dev/null)"
  mo="$(psql_ 'select version_num from alembic_version')"
  local tenants_r; tenants_r="$(psql_ 'select count(*) from tenants' "$tmp" 2>/dev/null)"
  docker exec "$PG" psql -U postgres -tAc "drop database $tmp" >/dev/null
  echo "    tablas: respaldo $tr · base actual $to"
  echo "    migración: respaldo ${mr:-?} · base actual $mo"
  echo "    negocios en el respaldo: ${tenants_r:-?} · errores de pg_restore: $errs (rc=$rc)"
  [ "$errs" -gt 0 ] && { echo "    primeras líneas de error:"; grep 'error:' /tmp/respaldo-verif.$$.log | head -3 | sed 's/^/      /'; }
  rm -f /tmp/respaldo-verif.$$.log
  [ "$rc" -eq 0 ] && [ "$errs" -eq 0 ] && [ "${tenants_r:-0}" -gt 0 ] && echo "RESULTADO: OK, el respaldo se restaura." \
    || { echo "RESULTADO: REVISAR (un respaldo con errores no es confiable)."; exit 2; }
}

retener() {
  local dias=30 aplicar=0 a
  for a in "$@"; do case "$a" in --aplicar) aplicar=1;; ''|*[!0-9]*) ;; *) dias="$a";; esac; done
  local todos nuevos
  todos="$(ls -1t "$DIR" | grep -E '\.(dump|tgz)$')"
  nuevos="$(echo "$todos" | head -n "$MINIMO_A_CONSERVAR")"
  echo "Candidatos (más de $dias días, fuera de los $MINIMO_A_CONSERVAR más recientes y sin «conservar»):"
  local f n=0
  for f in $todos; do
    echo "$nuevos" | grep -qx "$f" && continue
    echo "$f" | grep -q conservar && continue
    [ "$(( ( $(date +%s) - $(stat -c %Y "$DIR/$f") ) / 86400 ))" -lt "$dias" ] && continue
    echo "  $f  ($(du -h "$DIR/$f" | cut -f1))"; n=$((n+1))
    [ "$aplicar" -eq 1 ] && rm -- "$DIR/$f"
  done
  [ "$n" -eq 0 ] && echo "  ninguno"
  [ "$aplicar" -eq 1 ] && echo "Borrados: $n" || echo "(simulacro: nada se borró; con --aplicar se borran)"
}

case "${1:-}" in
  crear) shift; crear "$@";;
  listar) listar;;
  verificar) verificar "${2:-}";;
  retener) shift; retener "$@";;
  *) sed -n 2,11p "$0"; exit 1;;
esac
