## CI: el nivel rápido corre el núcleo de aislamiento y los tests de lo que toca la PR (2026-11-30)

- ADR-0120, adenda de 2026-11-30. `-m aislamiento` ya cubría 273 de 306 archivos (2602 tests, 13 min bajo carga), así que dejó de ser un subconjunto.
- Las PRs a develop corren ahora `tests/integration/nucleo_aislamiento.txt` (34 archivos de RLS, tenants, IDOR y webhooks) más los tests que la PR toca o que citan los módulos que toca (`scripts/seleccion_integracion.py`).
- Migraciones, `pyproject`, `.github/`, conftest, contratos y `cli/` siguen corriendo todo lo marcado. El push a develop y la etiqueta `integracion-completa` no cambian.
- Un test nuevo de aislamiento se agrega al archivo del núcleo, además del marker.
