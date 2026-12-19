#!/usr/bin/env bash
# Imprime el sha del último push a develop con el CI en verde que sea ancestro de HEAD.
# Si no hay ninguno, o la API falla, no imprime nada: quien lo llama corre toda la integración.
#
# Lo usa el paso `nivel` del job `integracion` (ci.yml) para decidir si un push a develop toca
# rutas de la integración. Comparar contra `github.event.before` dejaba un hueco: si el run de
# un merge con código se cancelaba (concurrency) o fallaba y luego entraba un merge solo de docs,
# el segundo se comparaba contra el primero y se saltaba la integración (develop 2026-12-04,
# #1037→#1039, y 2026-12-10, #1058→#1059/#1061). Por inducción, cada run verde dejó probada en
# integración su versión de las rutas cubiertas, así que basta comparar contra el último verde.
#
# Requiere GH_TOKEN (actions: read) y GITHUB_REPOSITORY. Variables para reproducir un caso viejo:
#   HASTA=2026-12-04T15:00:00Z  solo runs creados antes de esa fecha
#   CABEZA=<sha>                 en vez de HEAD
set -uo pipefail

: "${GITHUB_REPOSITORY:?falta GITHUB_REPOSITORY}"
cabeza="${CABEZA:-HEAD}"
filtro=""
[ -n "${HASTA:-}" ] && filtro="&created=<${HASTA}"

# Los más recientes primero. Se toma el primero que sea ancestro: un run verde de un sha que no
# está en la historia de HEAD (force-push, carrera entre pushes) no sirve de base.
shas=$(gh api "repos/${GITHUB_REPOSITORY}/actions/workflows/ci.yml/runs?branch=develop&event=push&status=success&per_page=30${filtro}" \
  -q '.workflow_runs[].head_sha') || exit 0

for sha in $shas; do
  if git cat-file -e "${sha}^{commit}" 2>/dev/null && git merge-base --is-ancestor "$sha" "$cabeza" 2>/dev/null; then
    echo "$sha"
    exit 0
  fi
done
exit 0
