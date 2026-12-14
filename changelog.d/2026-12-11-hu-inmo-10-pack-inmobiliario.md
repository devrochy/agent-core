## Pack inmobiliario: inventario geoespacial (2026-12-11)

- HU-INMO-10 (SPEC-28, ADR-0156). Pack nuevo `pack_inmobiliario` 0.1.0 con árbol Alembic propio: `inmuebles`, `medios` y `asesores` con RLS forzada, PK compuesta `(tenant_id, id)`, únicos parciales con `tenant_id` al frente, sin borrado físico, `geom` por trigger con GIST `(tenant_id, geom)`, `tsv` en español sin tildes y CHECK de coherencia precio/operación.
- Servicio `pack_inmobiliario.inventario` (alta, estado, retiro, asesores validados contra `tenant_user` y medios restringidos a la carpeta del inmueble) y seed de ejemplo de Manizales: 250 inmuebles (180 arriendo y 70 venta) y 4 asesores.
- Pendiente a propósito: `partes` (documento cifrado) llega con HU-INMO-18/09, tras la supresión por titular (ADR-0164).
