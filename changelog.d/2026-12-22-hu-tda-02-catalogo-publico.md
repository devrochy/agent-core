## Tienda virtual: API pública de catálogo (2026-12-22)

- HU-TDA-02 (SPEC-63, ADR-0235 y su adenda). Rutas de solo lectura, sin sesión, en `/api/pack/pack_commerce/tienda`: `resolver`, `{subdominio}/catalogo`, `{subdominio}/productos/{id}` y `{subdominio}/fotos/{id}`.
- Muestra productos con alguna variante activa, su precio y si hay «disponible», «pocas unidades» o «agotado». No publica SKU, aliado, claves de archivo ni la cantidad en stock.
- Una dirección inexistente, una tienda sin publicar, pausada o retirada, un negocio suspendido o sin Comercio y la tienda apagada dan el mismo 404. La mora no cierra la vitrina.
- Las fotos tienen dirección fija, que no vence, y salen sin ubicación ni datos de cámara. La limpieza de metadatos pasa de Inmobiliario al core (`core/almacenamiento/metadatos.py`), cubre también PNG y WebP y corta lo que venga después del final de un JPEG.
- Cupo por tienda e IP: quien llame desde un servidor debe reenviar `X-Forwarded-For`.
- Variable nueva `TIENDA_DOMINIO` (por defecto `solvershub.site`). Sin migración. Con `TIENDA_ENABLED` apagada, ninguna tienda se muestra.
