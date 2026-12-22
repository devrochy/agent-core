## Tienda virtual: configuración con versiones (2026-12-22)

- HU-TDA-01 (SPEC-63, ADR-0235). Cada negocio con Comercio guarda la marca, los colores, los textos y las secciones de su tienda como configuración validada, sin HTML, enlaces, precios ni código. Si un color no se lee bien (WCAG AA), se rechaza y se propone uno cercano que sí.
- Guardar crea una versión y no toca lo publicado; volver atrás es publicar una anterior. La base no deja editar una versión guardada.
- API del panel en `/api/v1/pack/commerce/tienda`: ver, validar, guardar borrador, listar versiones, publicar, pausar y reanudar.
- Publicar exige un plan desde Basic (`features.tienda`) y la suscripción al día. El cron `pack_commerce.revisar_tiendas` retira la tienda a los 30 días sin derecho a ella y la devuelve igual cuando el negocio se pone al día.
- Migración `crm_0025` (dos tablas nuevas). Variable nueva `TIENDA_ENABLED`, apagada por defecto: con ella apagada no se crean, publican ni reanudan tiendas. Todavía no hay vitrina pública.
