## Cobranza: gestores en campo y recorrido de hoy en vivo (HU-COB-11, 2026-12-18)

- `GET /api/v1/pack/cobranza/collectors/live` (permiso `pack_cobranza:carteras`): cada gestor activo con su última posición de hoy y su estado: `en_linea` (reportó hace menos de 5 min), `sin_senal` o `sin_jornada` (no reportó hoy, o mandó su trayectoria después del último reporte). Lo sondea el panel cada 30 s.
- La Ruta del día (`GET …/portfolios/{id}/route`) trae `gestor`, el gestor de la cartera con la jornada abierta. El recorrido real se arma con las posiciones de hoy mientras la jornada sigue abierta; antes solo aparecía cuando el gestor enviaba la trayectoria al cerrar.
- «Hoy» se calcula en la zona horaria del negocio (ADR-0202), así que a las 8 p. m. de Colombia el recorrido de la tarde sigue visible.
- Migración `pack_cobranza_0023`: índice `(tenant_id, registrada_en)` en `pack_cobranza_posicion_gestor`, creado `CONCURRENTLY`. Cada sondeo lee solo las filas de hoy: 1,4 ms con una semana de datos.
- Retención de 30 días para las posiciones en vivo del gestor (ADR-0232, decisión del dueño): el cron `pack_cobranza.purgar_posiciones` (diario, 3:40 a. m. de Colombia, no configurable) las borra en lotes, negocio por negocio. Es una excepción declarada a la invariante 8: una baja lógica dejaría la ubicación guardada y no cumpliría lo que dice el aviso de privacidad de la APK.
