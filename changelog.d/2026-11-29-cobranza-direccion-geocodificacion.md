## Cobranza: dirección del cliente y geocodificación (HU-COB-01, SPEC-56, 2026-11-29)

- Migración `pack_cobranza_0020` (idempotente): `direccion_negocio`, `direccion_domicilio` y el estado de
  la geocodificación (`geo_estado`: `sin_direccion`, `pendiente`, `ubicado`, `sin_ubicar`, `manual`;
  además `geo_motivo`, `geo_precision`, `geo_proveedor`, `geo_en`). Los clientes que ya tenían
  coordenadas quedan `manual`.
- `pack_cobranza/ubicacion.py`: al crear o editar un cliente (API admin y API del gestor) se geocodifica
  la dirección con `core/geocoding` (LocationIQ, con los topes de ADR-0154). Es best-effort: si el
  proveedor falla o no está configurado el cliente se guarda igual y nunca se inventan coordenadas; unas
  coordenadas puestas a mano ganan sobre la geocodificación; sin cambio de dirección no se vuelve a llamar.
- Sin ubicación ya no es un error: `POST /portfolios/{id}/route/optimize` y `POST /gestor/carteras/{id}/trayecto`
  devuelven el plan vacío con la lista `sin_ubicar` / `sinUbicar` en vez de 400.
- `ClientIn`, `ClientRow` y `RoutePlan` suman campos opcionales; el gestor recibe `direccionNegocio`,
  `direccionDomicilio` y `geoEstado`.
- El alta del gestor acepta `direccionNegocio` y `ubicacionManual=1`: con dirección y sin esa marca, el pin que manda la APK (por defecto el centro del mapa) no cuenta y se geocodifica la dirección. Sin dirección se conserva el comportamiento de siempre.
- Importación (`clientes_y_prestamos`): columna `direccion`. Al importar se ubican hasta 40 clientes con
  el proveedor; el resto queda `pendiente` (`geo_motivo=en_cola`). `POST /portfolios/{id}/clients/geolocate`
  ubica hasta 40 pendientes de la cartera por llamada y devuelve `ubicados`, `sin_ubicar` y `pendientes`.
- `sembrar_cartera` acepta `direccion_negocio` y `lat`/`lng` por cliente (sin llamar al proveedor): base de los
  datos de prueba con ubicación (HU-COB-02).
- Pendiente de esta HU: ampliar ADR-0154 a cobranza.
