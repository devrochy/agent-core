## Capas del core con la deuda congelada (2026-12-31)

- ADR-0237. import-linter exige que los imports del core solo bajen: entrega, canales, motor y negocio, base. Los 183 imports que ya rompían el orden quedan listados y la lista solo puede bajar.
- Los packs y canales instalables no pueden abrir usos nuevos de `core.api`, `core.admin`, `core.qa` ni `core.tasks`; los 20 módulos que ya usan siguen permitidos.
- Entran a las reglas `pack_invoicing`, `pack_voice` y los cuatro `packages/channel-*`. `core/security` pasa a ser un paquete de Python.
