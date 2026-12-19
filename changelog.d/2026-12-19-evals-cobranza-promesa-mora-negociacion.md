## Evals de cobranza: promesa, mora y negociación (HU-COB-06, 2026-12-19)

- Golden de cobranza: escenarios 53 (promesa con fecha y valor se registra), 54 (mora sin presión ni promesa vaga) y 55 (abono parcial se evalúa antes de aceptar), en el gate de replay (HU-COB-06).
- `scripts/grabar_gate_local.sh` acepta `GATE_SOLO_GOLDEN=53,54,55` para grabar solo escenarios nuevos del golden y exigir después que el gate completo pase en replay.
