## Skills de despliegue en Coolify y de observabilidad (2026-12-02)

- Nueva `coolify-diagnostico` (solo lectura) con `scripts/coolify.sh`: inventario de test y producción, estado, causa de un build fallido, imágenes para restaurar y `verificar-test` / `verificar-prod`.
- `desplegar-test-agent-core` reescrita: despliega API, worker, beat, conector y panel al mismo commit, con respaldo previo si hay migraciones y verificación que falla con exit 1.
- Nueva `desplegar-produccion`: guía para el dueño (el deploy de producción no lo corre Claude) con preflight, respaldo, orden, verificación y rollback. `release` ahora la referencia.
- Nuevas `obs-verificar` (con `scripts/verificar.sh`), `obs-agregar-metrica` y `obs-alerta` sobre ADR-0188.
- Sin cambios de código, API, migraciones ni variables de entorno.
