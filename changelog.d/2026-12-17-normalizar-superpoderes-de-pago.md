## Script para normalizar los superpoderes de pago de los agentes existentes (2026-12-17)

- `scripts/normalizar_superpoderes_de_pago.py`: pone al día los borradores y, con `--publicar`, las versiones vigentes de los agentes que ya existen, con el mismo criterio con que el editor corrige al publicar. Dry-run por defecto; `--apply` escribe; `--tenant` limita a un negocio; no publica a un agente con cambios del dueño sin publicar; idempotente; deja auditoría. Hacer respaldo antes de `--apply` (skill `respaldo-test`).
