## Skill de respaldo de la base de test (2026-12-02)

- Nueva `respaldo-test` con `scripts/respaldo.sh`: `crear` (nombre estándar con fecha, migración y motivo; validado antes de darlo por bueno; `--tenants` añade los artefactos de tenants), `listar`, `verificar` (restaura en una base temporal y compara) y `retener` (simulacro de borrado por antigüedad; nunca propone los 5 más recientes ni los marcados «conservar»).
- `desplegar-test-agent-core` usa esta skill en su paso de respaldo previo.
- Sin cambios de código, API, migraciones ni variables de entorno.
