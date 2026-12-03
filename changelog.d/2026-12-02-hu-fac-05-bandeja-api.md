## HU-FAC-05: API de la bandeja de facturación (2026-12-02)

- Nueva API `/api/v1/pack/invoicing/invoices`: lista con conteos por estado y filtros, detalle, descarga con enlace
  firmado, exportación CSV auditada y acciones aprobar, descartar, reintentar, consultar, completar datos,
  consumidor final y reenviar entrega. Etiquetas en español, `Cache-Control: no-store`, 404 para facturas de otro
  negocio. `pack_invoicing` pasa a 0.6.0 y la sección es opt-in (ADR-0169): un colaborador sin concesión no la ve.
- `facturas.consumidor_final` comprueba primero que la factura exista (404) y después si el negocio lo permite.
