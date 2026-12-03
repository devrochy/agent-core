## Pack `pack_invoicing` 0.1.0: datos fiscales del emisor y credenciales selladas (ADR-0221, HU-FAC-01)

- Pack transversal nuevo `packages/pack-invoicing` con `requires_config = False`: la configuración vive en su tabla, no en `plugin_configs`. Sin handler ni tools todavía (llegan con HU-FAC-03 y HU-FAC-04).
- Migración `pack_invoicing_0001`: `pack_invoicing_settings` (una fila por negocio), `pack_invoicing_invoices` (una factura por pedido, sin borrado lógico por ser documento legal) y `pack_invoicing_counters`, todas con RLS forzada y sin `DELETE` para el runtime. `pack_invoicing_next_seq(p_tenant, p_prefix)` numera por `(negocio, prefijo)` y rechaza un negocio ajeno por el `WITH CHECK`.
- Credenciales del proveedor selladas con AES-GCM y AAD `pack_invoicing:<tenant_id>:<id>`; la API devuelve solo sus últimos caracteres y rotar es reenviarlas.
- API `GET/PUT /api/v1/pack/invoicing/settings`: solo propietario o master (también para leer); encender o apagar la facturación es solo de master hasta HU-QA-23. Cambios de credenciales, modo, NIT, proveedor y consumidor final quedan en auditoría (solo nombres de campos) y avisan al propietario.
- `pack_commerce` 4.9.0: `pack_invoicing` en `habilidades_transversales` del tipo Ventas, en el mismo PR que crea el pack (si no, `validar_catalogo` falla al arrancar).
- La facturación nace apagada por negocio. Sin proveedor, el documento será un comprobante interno.
