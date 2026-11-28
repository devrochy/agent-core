## Referidos: endpoints del owner (2026-11-28)

- HU-REF-10 (SPEC-55, ADR-0214 §4 y §9). `GET /api/v1/referidos/mi-codigo` (código de 8 caracteres sin `0 O 1 I L`,
  enlace `?ref=`, estado del programa y recompensas vigentes, informativo; crea el código si no existe, idempotente por
  el único parcial), `GET /api/v1/referidos/mis-referidos` (página por `(created_at, id)`, filtro por `estado` y resumen
  de créditos ganados, en espera y referidos activos) y `POST /api/v1/referidos/mi-codigo/regenerar` (retira el código
  y crea otro; `Idempotency-Key` obligatoria, guardada 24 h en Redis con candado por negocio; las atribuciones vigentes
  siguen valiendo). Sección RBAC `referidos`, solo owner. Nunca salen `referido_tenant_id`, el motivo interno, el pago ni
  datos personales. Sin migración. El programa sigue apagado.
