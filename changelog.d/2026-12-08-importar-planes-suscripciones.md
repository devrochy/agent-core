## Suscripciones: plantilla de importación de planes (HU-QA-12, #695)

- El agente de Suscripciones ya ofrece «Importar datos»: plantilla `planes` (`sku`, `nombre`, `precio`, `periodicidad`, `dias_de_prueba`, `descripcion`). Crea con `planes.crear` (misma validación del catálogo, D-16 incluida y auditoría), omite los códigos que ya existen (sin distinguir mayúsculas) y registra lo creado como lote para retirarlo. `pack-subscriptions` ahora declara `plantillas_de_importacion` e `importar_filas`.
