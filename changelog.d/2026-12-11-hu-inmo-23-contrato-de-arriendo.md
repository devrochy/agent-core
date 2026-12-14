## Pack inmobiliario: contrato de arriendo y cobro del canon (2026-12-11)

- HU-INMO-23 (SPEC-28, ADR-0156 §8 y ADR-0160). Migración `pack_inmobiliario` 0009: `contratos` (un único vigente por inmueble) y `contrato_cargos` (espejo de los cargos alimentado por eventos), con RLS forzada, PK y únicos con `tenant_id` al frente y sin DELETE. Sin FK ni lectura hacia `pack_subscriptions`.
- Marcar un contrato vigente crea su suscripción de plazo fijo con `core.subscriptions.crear_contrato` (referencia `contrato:<id>`, sin autogestión, pack dueño `pack_inmobiliario`): el cobro, los recordatorios en horario legal y la mora siguen siendo de pack-subscriptions. Los eventos `subscription.charge_created`, `charge_paid` y `past_due` actualizan el espejo y el estado de cobro del contrato (`al_dia`, `pendiente`, `en_mora`).
- Herramienta nueva `inmo_link_canon` (no cambia ninguna existente): el link de pago del canon solo para el arrendatario del contrato, con el monto y el link del cargo pendiente.
- API `/api/v1/pack/inmobiliario/contratos` (sección de permiso `pack_inmobiliario:contratos`): lista, alta en borrador, edición del borrador, ficha con cargos, marcar vigente y terminar. Cron diario `cerrar_contratos_vencidos`.
- Supresión del titular: los contratos vigentes y terminados se conservan y se informan; los borradores se retiran. Pack 0.4.0.
