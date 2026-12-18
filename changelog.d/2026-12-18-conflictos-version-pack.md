## Menos conflictos por la versión de los packs (2026-12-18)

- El pack inmobiliario declara su versión en un solo lugar: `VERSION` en `module.py`. El `pyproject.toml` la lee de ahí (`dynamic`). Antes se subía en los dos archivos y cada uno chocaba por separado.
- `scripts/resolver_versiones.py` resuelve, al traer develop a una rama, el choque de dos PR que subieron la versión del mismo pack:
  - sube la versión por encima de la de develop con el mismo salto;
  - conserva la nota de la rama en el comentario;
  - regenera `pack-versions.lock.json` y `catalogo-nombres.lock.json`;
  - cubre el caso en que git une las dos versiones sin marcar conflicto.

  Antes de regenerar los locks comprueba que todos los packs del árbol estén registrados en el venv y se importen desde este árbol. En el venv compartido faltaban `pack_inmobiliario`, `pack_invoicing` y `pack_personal`, así que sus locks salían mal sin avisar.
- El verificador de `abrir-pr` avisa cuando otro PR abierto toca el mismo pack.
- La skill `abrir-pr` explica cómo traer develop en ese caso.
