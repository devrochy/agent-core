## Tienda virtual: asistente web (2026-12-23)

- HU-TDA-05 (SPEC-63, ADR-0235 y su adenda). Sin migración.
- La configuración de la tienda agrega `asistente` (`activo`, `etiqueta`, `color`), apagado por defecto.
- Al publicar o cambiar la dirección con el asistente encendido, el chat web del negocio admite la tienda y la landing (`LANDING_BASE_URL`), sin quitar otros sitios. Ese chat queda abierto a los visitantes.
- `/resolver` agrega `asistente_url`, solo si el chat respondería. `TiendaOut` agrega `asistente_visible`.
