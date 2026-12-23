## Tienda virtual: dirección propia (2026-12-23)

- HU-TDA-04 (SPEC-63, ADR-0235 y su adenda). Migración `crm_0026`: dos tablas nuevas y la función `storefront_resolve`.
- La tienda toma su dirección al publicarse, a partir del nombre de la marca o de `subdominio`. Si no se puede, responde 409 o 422 con alternativas y no publica.
- `PUT /api/v1/pack/commerce/tienda/subdominio` la cambia y `GET …/subdominio/disponible` la consulta. La anterior redirige a la nueva y un nombre usado nunca se libera.
- `TiendaOut` agrega `subdominio` y `url`; `/resolver` agrega `redirige_a`.
- `TIENDA_URL` reemplaza a `TIENDA_DOMINIO`. En test: `https://tienda-test.solvershub.site/{subdominio}`.
- Para volver a la imagen anterior hay que bajar antes `crm_0026`; no se pierden nombres.
- `scripts/verificar_borde.sh` y la guía del comodín de producción, que todavía no se aplica.
