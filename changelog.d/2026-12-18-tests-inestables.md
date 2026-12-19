## Tests que fallaban según la carga, el orden o la hora (2026-12-18)

Fallaban en CI y pasaban al relanzar sin cambios (develop y PRs, 2026-12-08 a 2026-12-18):

- **Tiempo de CPU, no de pared.** `test_pedido_patron_lineal_ante_texto_armado`, `test_rachas_de_espacios_no_bloquean` y `test_un_mensaje_con_cientos_de_horas_tiene_tope` miden `process_time` con más margen. Con el runner cargado el reloj de pared pasaba de 1 s, aunque el trabajo tarda unos 0,2 s. Un retroceso cuadrático seguiría tardando minutos.
- **Orden entre archivos.** `test_consumer_reclaim_dlq` pide `tenant_setup`: si su worker no había creado antes el negocio de prueba, el consumer descartaba el mensaje. `test_encargo_y_consulta` activa `pack_calendar` en el proceso si nadie lo había activado; antes, sus 7 tests fallaban en el setup. Los dos fallaban siempre corridos solos sobre una base nueva (reproducido); ahora pasan. Mismo riesgo, latente, en `test_pack_commerce_completion_claims_tenant`, `test_plugin_health_per_tenant` (sin la fila en `plugins`) y `test_pack_commerce_monto_alto` (sin contra entrega): también fallaban solos y ya no.
- **Medianoche UTC.** `test_sin_cargo_pendiente_o_ya_pagado_el_link_no_inventa_nada` paga el cargo creado (`cargo_id`), no el período de `HOY`, que se calcula al importar. Si el run cruzaba la medianoche, se pagaba otro mes (reproducido con `HOY` en el día anterior).
- **Una sola muestra.** La búsqueda inmobiliaria con 10.000 inmuebles toma la mejor de tres `EXPLAIN ANALYZE`; la latencia ya la mide el p95.
- **Gate de evals en vivo.** El escenario 36 acepta «10» o «diez» (suposición: nadie vio qué respondió el modelo cuando falló). Un `must_contain_any` fallido muestra la respuesta del modelo: antes no había forma de saber qué dijo.
