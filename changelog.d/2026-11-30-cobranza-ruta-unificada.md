## Cobranza: ruta del día unificada, segmentada y comparada con lo real (HU-COB-04, SPEC-56, 2026-11-30)

- `pack_cobranza/rutas.py` es el único módulo de la ruta: se borran las copias de `admin.py` y
  `admin_api.py` y el panel, el panel clásico y la API del gestor ordenan **los mismos clientes** (préstamo
  vigente con cuotas pendientes) con la misma regla y devuelven el mismo orden. Antes el gestor ordenaba
  todos los clientes de la cartera.
- Segmentación en trayectos de hasta 9 paradas agrupadas por cercanía (K-means portado de
  `segmentacion-trayectos.ts` de la app original); el trayecto más cercano al punto de apertura va primero y
  cada uno se ordena por vecino más cercano. Determinista. Tiempo estimado: 20 km/h + 5 min por parada.
- Migración `pack_cobranza_0022` (aditiva): `trayectos` en `pack_cobranza_cartera_optimizada`.
  `orden_clientes` sigue plano; los planes anteriores se leen como un solo trayecto.
- `POST /portfolios/{id}/route/optimize` devuelve `trayectos`; `GET /portfolios/{id}/route` agrega `real`
  (km y puntos de la trayectoria real de hoy) para comparar con el plan.
- Corrección: el último plan ya no puede ser un registro de trayectoria real (rompía la lectura del plan y
  el trayecto del gestor después de enviar la trayectoria).
