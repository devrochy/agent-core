#!/usr/bin/env bash
# Gate de evals del CI (ADR-0120, adenda 2026-10-10): los MISMOS argumentos en las tres formas
# de correrlo, para que lo grabado y lo reproducido sean el mismo gate.
#
#   bash scripts/gate_evals.sh replay   # PR a develop: desde evals/cassettes/, sin red ni LLM_API_KEY
#   bash scripts/gate_evals.sh record   # regrabar el gate: LLM real (~9 llamadas, ~0,01 USD), con OK del dueño
#   bash scripts/gate_evals.sh off      # en vivo, como el push a develop
#
# Requiere una base RECIÉN migrada y sembrada, igual que el paso de replay de `integracion` en `ci.yml`
# (`agent-core db migrate` + `ADMIN_PASSWORD=admin123 python scripts/init_db.py`). Con una base ya
# usada el prompt cambia (por ejemplo, las tools `sub_*` en el flujo) y el replay no coincide.
set -euo pipefail

modo="${1:?uso: bash scripts/gate_evals.sh off|record|replay}"
case "$modo" in off | record | replay) ;; *) echo "modo inválido: $modo" >&2; exit 2 ;; esac
export LLM_CASSETTE="$modo"
if [ "$modo" = "replay" ]; then
  export LLM_API_KEY=""  # replay nunca usa la clave: si algo la pidiera, falla
fi

GOLDEN="06,07,08,21,22,23,24,25,26,38,39,40,41,53,54,55"
JOURNEYS="01,05"
# Formas de pago (SPEC-48): pago en línea y comprobar transferencia, del set procedimientos.
JOURNEYS_PAGOS="06,07,08,09"
# Vertical inmobiliaria (HU-INMO-25): journeys sin LLM (recorren las tools y verifican las tablas), sin grabación.
SET_INMOBILIARIA="inmobiliaria"

if [ -n "${GATE_SOLO_GOLDEN:-}" ]; then
  # Solo los escenarios del golden nombrados (por ejemplo «53,54,55»), sin journeys: para sumar escenarios
  # nuevos sin regrabar todo el gate. `grabar_gate_local.sh` corre después el replay completo.
  python evals/runner.py "$GATE_SOLO_GOLDEN" || exit $?
  exit 0
fi

if [ -n "${GATE_SOLO_PAGOS:-}" ]; then
  # Lo mismo con los journeys de formas de pago nombrados (por ejemplo «06,07,08,09»), sin el golden.
  python evals/journeys.py "$GATE_SOLO_PAGOS" --set procedimientos --umbral 1.0 || exit $?
  exit 0
fi

if [ "$modo" = "record" ]; then
  # Grabar gasta saldo. Un escenario que falla por la respuesta del modelo (exit 1) igual queda
  # grabado y se sigue; cualquier otra salida (3: error de grabación) corta sin más llamadas.
  estado=0
  salida="$(mktemp)"
  python evals/runner.py "$GOLDEN" 2>&1 | tee "$salida" || estado=${PIPESTATUS[0]}
  if [ "$estado" -ne 0 ] && [ "$estado" -ne 1 ]; then
    echo "Grabación cortada en el golden (exit $estado): no se graban los journeys." >&2
    exit "$estado"
  fi
  # Una `excepción:` (clave inválida, red, proveedor caído) no es una respuesta del modelo.
  if grep -qE "excepción:|Traceback" "$salida"; then
    echo "Grabación cortada en el golden: hubo excepciones (ver arriba), no se graban los journeys." >&2
    exit 4
  fi
  python evals/journeys.py "$JOURNEYS" --umbral 1.0 || { e=$?; [ "$estado" -eq 0 ] && estado=$e; }
  python evals/journeys.py "$JOURNEYS_PAGOS" --set procedimientos --umbral 1.0 || { e=$?; [ "$estado" -eq 0 ] && estado=$e; }
  python evals/journeys.py --set "$SET_INMOBILIARIA" --umbral 1.0 || { e=$?; [ "$estado" -eq 0 ] && estado=$e; }
  exit "$estado"
fi

estado=0
python evals/runner.py "$GOLDEN" || estado=$?
python evals/journeys.py "$JOURNEYS" --umbral 1.0 || { e=$?; [ "$estado" -eq 0 ] && estado=$e; }
python evals/journeys.py "$JOURNEYS_PAGOS" --set procedimientos --umbral 1.0 || { e=$?; [ "$estado" -eq 0 ] && estado=$e; }
python evals/journeys.py --set "$SET_INMOBILIARIA" --umbral 1.0 || { e=$?; [ "$estado" -eq 0 ] && estado=$e; }
exit "$estado"
