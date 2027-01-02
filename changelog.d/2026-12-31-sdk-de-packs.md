## SDK de packs y Asistente personal como piloto (2026-12-31)

- ADR-0238. Nuevo paquete `packages/sdk` (`agentcore_sdk`): los tipos de los packs, la plataforma por contrato, el manifiesto `pack.json` y un kit de pruebas. `core.mcp.types` reexporta los mismos objetos.
- `pack_personal` importa de la plataforma solo el SDK y no cambia de conducta ni de versión. Su tarea de recordatorios se declara en su `pack.json`, no en `core/tasks/cron_catalog.py`.
- Las pruebas del pack viven en `packages/pack-personal/tests` y corren sin cargar el core.
- Quien ya tenga un entorno de desarrollo debe instalar el SDK una vez: `pip install -e packages/sdk`.
