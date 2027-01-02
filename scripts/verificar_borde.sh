#!/usr/bin/env bash
# Cómo responde cada dirección pública, para comparar antes y después de tocar el túnel o el DNS. Solo lee.
#   scripts/verificar_borde.sh > antes.txt   …   scripts/verificar_borde.sh > despues.txt && diff antes.txt despues.txt
set -uo pipefail
D=${1:-solvershub.site}

ver() {
  local r
  r=$(curl -s -o /dev/null --max-time 15 -w '%{http_code} %{content_type} %{redirect_url}' "https://$1")
  # Un login de Access lleva datos distintos en cada visita: basta con a qué sitio manda.
  printf '%-60s %s\n' "$1" "$(sed -E 's/\?.*//' <<<"$r")"
}

for ruta in \
  "$D/" "www.$D/" "www.$D/robots.txt" "www.$D/widget.js" \
  "app.$D/" "app.$D/login" "app.$D/healthz" "app.$D/webhooks/whatsapp" "app.$D/api/v1/files/x" \
  "api.$D/" "api.$D/healthz" "api.$D/webhooks/whatsapp" "api.$D/api/v1/auth/login" \
  "test.$D/" "test.$D/healthz" "test.$D/webhooks/whatsapp" \
  "landing-test.$D/" "tienda-test.$D/" \
  "nombre-que-no-existe-7f3a.$D/"
do ver "$ruta"; done
