#!/usr/bin/env bash
# Graba el golden `inmobiliaria-base` (HU-INMO-25, escenarios 42 a 52) con el LLM REAL: gasta saldo, solo con OK del dueño.
#   export LLM_API_KEY=...        # en la terminal; el script no la imprime
#   bash scripts/grabar_inmo25.sh
# La imagen de Postgres es la local (agent-core-postgres:pg17-pgvector-postgis; en CI es la de GHCR, la misma con otro nombre).
# Levanta su propio Postgres y Redis efímeros (puertos 35725/36725). Deja las grabaciones en evals/cassettes/golden/;
# después sumar `42,43,…,52` a `GOLDEN` de scripts/gate_evals.sh para que entren al gate de replay. Los journeys de la
# vertical no llaman al LLM y no se graban.
set -uo pipefail
cd "$(dirname "$0")/.."
# Requiere el entorno del repo con los packs instalados (uv pip install -e ".[dev]" && bash scripts/install_plugins.sh).
[ -f .venv-ci/bin/activate ] && source .venv-ci/bin/activate
CLAVE="${LLM_API_KEY:?exporta LLM_API_KEY}"
for v in $(env | sed -n 's/^\(LLM_[A-Z_]*\|DEMO_MODE\|EMBEDDING_[A-Z_]*\|OPENAI_API_KEY\|ANTHROPIC_API_KEY\|TENANTS_ROOT\|AGENT_CORE_INTEGRATION\)=.*/\1/p'); do unset "$v"; done
export DATABASE_URL="postgresql+asyncpg://app_runtime:app_runtime@localhost:35725/agent_core"
export MIGRATIONS_DATABASE_URL="postgresql+asyncpg://agent_core:agent_core@localhost:35725/agent_core"
export REDIS_URL="redis://localhost:36725/0"
export MASTER_ENCRYPTION_KEY='GpsiZ2sgMd4SvLHGp4Bs5xdaQLlQ1cByyK6DCNxVwL4='
export TOKEN_MASTER_KEYS='{"k1":"MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="}'
export TOKEN_ACTIVE_KEY_ID=k1 APP_SECRET_KEY='ci-only-not-a-secret-app-key' APP_ENV=development

tapar() {
  KEY="$CLAVE" python -u -c 'import os,sys
k=os.environ.get("KEY") or "\0"
for l in sys.stdin: sys.stdout.write(l.replace(k,"**********"))'
}
trap 'docker rm -f inmo25-grabar-pg inmo25-grabar-redis >/dev/null 2>&1' EXIT
docker rm -f inmo25-grabar-pg inmo25-grabar-redis >/dev/null 2>&1
docker run -d --name inmo25-grabar-pg -p 127.0.0.1:35725:5432 -e POSTGRES_USER=agent_core -e POSTGRES_PASSWORD=agent_core \
  -e POSTGRES_DB=agent_core --tmpfs /var/lib/postgresql/data agent-core-postgres:pg17-pgvector-postgis >/dev/null
docker run -d --name inmo25-grabar-redis -p 127.0.0.1:36725:6379 redis:7-alpine >/dev/null
until docker exec inmo25-grabar-pg pg_isready -U agent_core -h 127.0.0.1 >/dev/null 2>&1; do sleep 1; done
sleep 3
agent-core db migrate >/dev/null 2>&1
ADMIN_PASSWORD=admin123 python scripts/init_db.py >/dev/null 2>&1

echo "== grabar golden inmobiliaria-base (k = 1; el pass^4 se mide en el nightly)"
LLM_CASSETTE=record LLM_API_KEY="$CLAVE" python evals/runner.py inmobiliaria --k 1 --grabacion record 2>&1 | tapar | grep -E "✓|✗|excepción|Traceback|Golden set"
