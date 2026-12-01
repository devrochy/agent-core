#!/usr/bin/env bash
# Verificación local de la observabilidad (ADR-0188, runbook §2). Solo lectura, sin secretos.
#
#   verificar.sh test|prod     backend instrumentado + stack del host + salud profunda
#   verificar.sh infra         configuración de solvershub-infra sin red (dashboards, reglas)
#
# Lo que NO puede ver desde aquí (hay que mirarlo en Grafana, ver SKILL.md): series en Prometheus,
# trazas en Tempo, presupuesto de series, secretos en spans.
set -uo pipefail

ENT="${1:-test}"
INFRA="${REPO_INFRA:-$HOME/Proyectos/solvershub/solvershub-infra/observabilidad}"
FALLAS=0; AVISOS=0
ok() { printf '  \033[32mOK\033[0m    %s\n' "$*"; }
mal() { printf '  \033[31mFALLA\033[0m %s\n' "$*"; FALLAS=$((FALLAS+1)); }
av() { printf '  \033[33mAVISO\033[0m %s\n' "$*"; AVISOS=$((AVISOS+1)); }

case "$ENT" in
  test) RECURSOS="api:tr0vpdei5av6szcgwpe1vwcg worker:uqfcdd4a3cf5d4iqa0uosrp0 beat:set9kgdxianzvsmprklzyym7 conector:yqd5gq5j1r1wrgqtjedom16m"; PUERTO=3013; ESPERADO=test;;
  prod) RECURSOS="api:ggzjdyc7zsemt6kzafx5rg7m worker:wv6kycjeae0lmfj11dprkasq beat:hwh7s5gscnn1k3yqf88xceja"; PUERTO=3003; ESPERADO=prod;;
  infra) RECURSOS="";;
  *) sed -n 2,9p "$0"; exit 1;;
esac

verificar_infra() {
  echo "== solvershub-infra (sin red)"
  [ -d "$INFRA" ] || { mal "no existe $INFRA"; return; }
  (cd "$INFRA/.." && uv run observabilidad/scripts/grafana_apply.py --validar >/tmp/obs-validar.$$ 2>&1) \
    && ok "grafana_apply.py --validar" || { mal "grafana_apply.py --validar"; tail -5 /tmp/obs-validar.$$; }
  (cd "$INFRA/.." && uv run observabilidad/tests/test_config.py >/tmp/obs-test.$$ 2>&1) \
    && ok "tests/test_config.py ($(grep -Eo 'Ran [0-9]+ tests' /tmp/obs-test.$$ | head -1))" || { mal "tests/test_config.py"; tail -8 /tmp/obs-test.$$; }
  rm -f /tmp/obs-validar.$$ /tmp/obs-test.$$
}

verificar_host() {
  echo "== stack del host"
  for c in obs-alloy obs-otelcol-es obs-elasticsearch obs-kibana; do
    docker ps --filter "name=^$c\$" --format '{{.Status}}' | grep -q '^Up' && ok "$c arriba" || mal "$c caído (sin Alloy no llega nada; solo Synthetic alerta desde fuera)"
  done
  docker ps --filter name=obs-elasticsearch --format '{{.Status}}' | grep -q healthy || av "Elasticsearch no está healthy"
  local raiz datos
  raiz="$(df --output=pcent / | tail -1 | tr -dc 0-9)"; datos="$(df --output=pcent /mnt/data-ext4 2>/dev/null | tail -1 | tr -dc 0-9)"
  if [ "$raiz" -ge 85 ]; then mal "disco raíz al ${raiz} % (≥85 %: Elasticsearch pasa a solo lectura)"
  elif [ "$raiz" -ge 80 ]; then av "disco raíz al ${raiz} % (aviso a 80 %)"; else ok "disco raíz al ${raiz} %"; fi
  mountpoint -q /mnt/data-ext4 && ok "datos de Elastic montados (${datos:-?} % usado)" || mal "/mnt/data-ext4 sin montar"
}

verificar_backend() {
  echo "== backend $ENT"
  for par in $RECURSOS; do
    local alias="${par%%:*}" uuid="${par##*:}" c
    c="$(docker ps --format '{{.Names}}' | grep -m1 "^$uuid")"
    if [ -z "$c" ]; then mal "$alias: sin contenedor"; continue; fi
    local envs; envs="$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$c" | grep -E '^(OTEL_ENABLED|OTEL_METRICS_ENABLED|OTEL_SERVICE_NAME|OTEL_RESOURCE_ATTRIBUTES|OTEL_EXPORTER_OTLP_ENDPOINT|OTEL_EXPORTER_OTLP_METRICS_ENDPOINT|OTEL_EXPORTER_OTLP_HEADERS|SLACK_ALERTS_WEBHOOK_URL)=')"
    v() { echo "$envs" | grep -m1 "^$1=" | cut -d= -f2-; }
    [ "$(v OTEL_ENABLED)" = true ] && ok "$alias: OTEL_ENABLED=true" || mal "$alias: OTEL_ENABLED=$(v OTEL_ENABLED)"
    [ "$(v OTEL_METRICS_ENABLED)" = true ] && ok "$alias: OTEL_METRICS_ENABLED=true" || mal "$alias: OTEL_METRICS_ENABLED=$(v OTEL_METRICS_ENABLED)"
    [ "$(v OTEL_SERVICE_NAME)" = "agent-core-${alias/conector/connector}" ] && ok "$alias: service=$(v OTEL_SERVICE_NAME)" || mal "$alias: OTEL_SERVICE_NAME='$(v OTEL_SERVICE_NAME)'"
    echo "$(v OTEL_RESOURCE_ATTRIBUTES)" | grep -q "deployment.environment=$ESPERADO" \
      && ok "$alias: deployment.environment=$ESPERADO" || mal "$alias: OTEL_RESOURCE_ATTRIBUTES='$(v OTEL_RESOURCE_ATTRIBUTES)' (esperado deployment.environment=$ESPERADO)"
    echo "$(v OTEL_EXPORTER_OTLP_ENDPOINT)" | grep -q '/v1/traces$' || av "$alias: OTEL_EXPORTER_OTLP_ENDPOINT sin la ruta completa /v1/traces ('$(v OTEL_EXPORTER_OTLP_ENDPOINT)')"
    echo "$(v OTEL_EXPORTER_OTLP_METRICS_ENDPOINT)" | grep -q '/v1/metrics$' || av "$alias: OTEL_EXPORTER_OTLP_METRICS_ENDPOINT sin /v1/metrics"
    [ -n "$(v OTEL_EXPORTER_OTLP_HEADERS)" ] && mal "$alias: OTEL_EXPORTER_OTLP_HEADERS definido (las credenciales de Grafana van solo en Alloy)"
    [ -n "$(v SLACK_ALERTS_WEBHOOK_URL)" ] && ok "$alias: SLACK_ALERTS_WEBHOOK_URL presente" || av "$alias: sin SLACK_ALERTS_WEBHOOK_URL"

    local logs; logs="$(docker logs "$c" 2>&1)"
    local n; n="$(grep -c metricas_configuradas <<<"$logs")"
    [ "$n" -ge 1 ] && ok "$alias: metricas_configuradas x$n en los logs" || mal "$alias: sin 'metricas_configuradas' en los logs"
    for mala in metricas_sin_endpoint metricas_sdk_no_disponible; do
      [ "$(grep -c "$mala" <<<"$logs")" -gt 0 ] && mal "$alias: aparece $mala"
    done
    local sf; sf="$(grep -c sonda_fallo <<<"$logs")"; [ "$sf" -gt 0 ] && av "$alias: sonda_fallo x$sf (esa medición no llega; ver error_type)"
    [ "$alias" = api ] && { [ "$(grep -c sondas_arrancadas <<<"$logs")" -gt 0 ] && ok "api: sondas_arrancadas" || mal "api: sin 'sondas_arrancadas'"; }
  done

  echo "-- salud profunda (puerto local $PUERTO)"
  local h; h="$(curl -s -m 10 -w ' [%{http_code}]' "http://127.0.0.1:$PUERTO/healthz/deep")"
  echo "$h" | grep -q '\[200\]' && echo "$h" | grep -q '"status":"ok"' && ok "/healthz/deep → $h" || mal "/healthz/deep → ${h:-sin respuesta}"
}

[ "$ENT" = infra ] && verificar_infra || { verificar_host; verificar_backend; }
echo; echo "fallas: $FALLAS · avisos: $AVISOS"
[ "$FALLAS" -eq 0 ]
