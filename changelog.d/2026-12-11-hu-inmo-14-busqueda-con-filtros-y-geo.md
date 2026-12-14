## Pack inmobiliario: búsqueda con filtros y consultas geoespaciales (2026-12-11)

- HU-INMO-14 (SPEC-28, ADR-0156 §2). Herramienta nueva `inmo_buscar` (no cambia ninguna existente): inmuebles PUBLICADOS por operación (obligatoria), tipo, precio, habitaciones, baños, área, características indispensables, texto libre (español sin tildes), zona (con sus zonas hijas), radio, rango («entre 1 y 3 km») y cercanía a categorías de POI. Todos los filtros se cumplen; ≤ 5 resultados con el total encontrado y lista interactiva (`inm:N`).
- El punto de referencia sale del lugar que el CLIENTE confirmó con `inmo_resolver_ubicacion`; el modelo no escribe coordenadas. «Cerca» sin cifra usa el radio del contexto de la zona (urbano 500 m, suburbano 1000 m, máximo 10 km, configurables).
- Presupuesto con la tolerancia del negocio (10 % por defecto) como filtro duro; lo que pasa del máximo del cliente sale marcado `sobre_presupuesto` y va después de lo que cabe.
- Bajo RLS (`app_runtime`, sin evadirla): la consulta acota con `lat`/`lng` antes de medir con PostGIS (`ST_DWithin` no es LEAKPROOF). Con 10⁴ inmuebles (y otro negocio de 5·10³) el p95 medido es ~15 ms.
- Privacidad: las distancias salen redondeadas a 100 m y los radios se ajustan a múltiplos de 100 m; el orden usa la distancia redondeada; nunca salen coordenadas, dirección ni ids. Tope diario de búsquedas por conversación (30) contra la triangulación.
- Migración `pack_inmobiliario` 0008: `busquedas` (append-only, RLS forzada, PK con `tenant_id`). Sin coordenada cruda (zona o celda de ~1 km) ni texto libre (indicador y hash). `suprimir_titular` anonimiza `customer_id`, `conversation_id` y `parametros`; la estadística se conserva.
- Los ids reales de lo mostrado quedan en Redis (`inmuebles_mostrados`) con numeración acumulada en la conversación: contrato con la ficha de HU-INMO-17.
- Pack 0.4.0. Sin puntaje, explicación ni relajación (HU-INMO-15) y sin `recomendaciones` ni `perfiles_busqueda` (HU-INMO-15/16).
