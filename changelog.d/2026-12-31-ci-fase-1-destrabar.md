## CI: develop no repite lo que ya probó la PR (2026-12-31)

- ADR-0120, adenda de 2026-12-31. Si el merge deja el mismo código que probó la PR, el push a develop corre solo la integración que faltó y no repite lint, tipos ni unitarios (`scripts/ci_verificado.py`).
- Un módulo se considera transversal desde 150 archivos de test, no 60: menos PR corren la suite grande.
- Subir la versión de un pack ya no pide la suite grande por los `packages/*.lock.json`.
