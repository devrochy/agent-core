## Tienda virtual: logo y contrato para la aplicación (2026-12-22)

- HU-TDA-03 (SPEC-63, ADR-0235 y su adenda), parte del backend. Sin migración.
- `POST /api/v1/pack/commerce/tienda/logo` sube el logo (PNG, JPEG o WebP, 2 MB), sin metadatos. Se usa en `config.marca.logo`.
- `GET /api/pack/pack_commerce/tienda/{subdominio}/logo` lo publica y `/resolver` agrega `logo_url`.
- La configuración admite `catalogo.mensaje_vacio` y `contacto.whatsapp`, los dos opcionales.
- Leer una configuración omite los campos que no conoce, y los vacíos no se guardan: se puede volver a una versión anterior del backend sin tumbar tiendas.
- `docs/openapi-tienda.json`: contrato de las rutas públicas de la tienda, con prueba de que está al día.
- `docs/openapi.json` recoge además tres campos de agenda que ya estaban en el código (`referencia` y `correo_obligatorio`).
