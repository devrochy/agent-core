# ADR-0162 — Herramientas de análisis de la vertical inmobiliaria

- **Estado:** propuesto (se acepta al firmarse el piloto, D-31 de solvershub-docs).
- **Fecha:** 2026-10-24
- **Contexto:** SPEC-28, HU-INMO-32 a 36, 39, 41 y 42; D-44 y D-SPEC-28-10 de solvershub-docs; P-33. **Usa:** ADR-0017 (copy en configuración), ADR-0119 (verificador y `_safe_append`) y ADR-0156.

## Contexto

D-44 suma simulador de crédito, precio por comparables (CMA), rentabilidad, entorno, desplazamiento, comparación y apoyo de negociación. El verificador de hoy solo comprueba montos completos en pesos bajo `MONEY_KEYS`. No verifica porcentajes, minutos, m² ni cifras abreviadas, y las afirmaciones de la vertical llegan en la fase 5 (HU-INMO-27). La simulación tomada como oferta y el rango tomado como avalúo son riesgos legales.

## Decisión

Las herramientas de análisis son tools **deterministas** del pack (de lectura, salvo `inmo_registrar_oferta`, que escribe en el pack), con parámetros del negocio y salida en **bloque determinista**. Lo arquitectónico son los puntos 1 a 3; el 4 y el 6 son reglas del pack que se dejan aquí para que no se pierdan.

1. **Bloque determinista hasta la fase 5.**
   - Cifras, diferencias y el aviso obligatorio («simulación informativa, no es una oferta de crédito»; «orientativo, no es un avalúo») los arma el servidor, con el molde de `_safe_append`.
   - Los textos salen de configuración (ADR-0017).
   - El LLM pone una frase de entrada y no repite cifras; un golden lo comprueba.
   - El bloque usa `_safe_append` tal cual: no se agrega ninguna clave reservada al core.
   - Fuera del bloque, el resultado visible al modelo no lleva porcentajes, minutos, m² ni cifras abreviadas; solo montos bajo `MONEY_KEYS` (`monto`/`total`), que el verificador ya contrasta.
2. **Cálculo en el servidor.**
   - Las cifras derivadas (Δ entre inmuebles, inicial + gastos, año de equilibrio) las calcula el servidor; el modelo nunca suma ni resta.
   - Las tools devuelven solo valores redondeados: 100 m y 5 min.
3. **Parámetros con fuente y fecha** (P-33).
   - Tasas por producto, % financiable, UVR, inflación supuesta, gastos de compra y costos del arriendo son `InmobiliarioConfig.analisis`, que carga el negocio con fuente y fecha.
   - El panel avisa a los 30 días.
   - No hay constantes en el código ni integración automática en v1.
4. **CMA solo con el inventario del negocio.**
   - Comparables en `cma_comparables`, con FK compuesta `(tenant_id, inmueble_id)`.
   - Al cliente y al propietario solo se les da rango, `n` y confianza, nunca la lista ni precios de cierre.
   - El informe y el detalle son solo del asesor.
5. **Sin asesoría.**
   - No hay preaprobación, tasas de un banco concreto ni estudio de crédito: esos pedidos van al asesor.
   - El avalúo certificado (Ley 1673) queda fuera.
6. **La banda de negociación nunca entra al turno.**
   - La calcula `inmo_registrar_oferta` y se guarda en `oportunidad_eventos`.
   - Solo la ve el asesor.
   - Nunca va a `escalations` del core.

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| Redacción libre con verificador ampliado ya | Ampliar `MONEY_KEYS` y agregar parsers del verificador es un cambio del core que hoy no tiene más consumidores. Llega con HU-INMO-27 |
| Que el modelo estime cuotas o precios | Viola la constitución §1.2.1: cifras inverificables |
| Integrar tasas automáticas (Banco de la República, Superfinanciera) | Una integración más que mantener, y las tasas publicadas son promedios, no ofertas |

## Consecuencias

**Positivas:** respuestas de decisión dentro del chat con cifras verificables y avisos que no dependen del modelo.

**Negativas / lo que aceptamos pagar:**
- Respuestas menos "naturales" mientras rige el bloque.
- Parámetros que el negocio debe mantener al día.

**Qué haría que revisáramos esto:**
- Que HU-INMO-27 esté en producción con afirmaciones de porcentaje, minutos y cifras abreviadas: entonces la redacción libre se habilita por negocio.
- Que más del 20 % de los parámetros del piloto pasen 30 días sin actualizar.

## Impacto en el código

- `packages/pack-inmobiliario/` (tools `inmo_simular_credito`, `inmo_gastos_compra`, `inmo_arrendar_vs_comprar`, `inmo_rentabilidad`, `inmo_precio_sugerido`, `inmo_entorno`, `inmo_desplazamiento`, `inmo_comparar`, `inmo_registrar_oferta`).
- Sin cambios en el core: el bloque usa `_safe_append` (`core/orchestrator/safe_renderer.py`) tal cual.

## Adenda — HU-INMO-33, precio sugerido por comparables (2026-12-12)

- **`inmo_precio_sugerido` es `side_effect="write"`** (como `inmo_buscar`): registra el cálculo en `cma_calculos` (append-only). Sigue siendo determinista y el modelo solo ve `estado`; el rango, el número de comparables, la confianza y el aviso salen en `_safe_append`.
- **Parámetros `cma_*` en la raíz de `InmobiliarioConfig`**, no en `analisis`: son coeficientes que se calibran con los cierres del propio negocio, no tasas externas con fuente y fecha. Pisos de privacidad no configurables a la baja: `cma_min_comparables ≥ 3` (con menos se deduciría el precio de otro propietario) y aviso «no es un avalúo» no vacío.
- **Datos nuevos:** `inmuebles.precio_cierre` y `cerrado_at` (captura manual desde el panel, opcionales). Para arriendos queda abierto leer los cierres de `contratos` (HU-INMO-23) en vez de la captura manual: decisión pendiente del dueño.
- **`cma_calculos` no tiene anonimizador:** `atributos_usados` guarda solo atributos del inmueble (con las características filtradas al vocabulario del negocio), sin dirección, coordenadas ni propietario; `parametros` guarda solo coeficientes.
- **Pendientes:** informe PDF (`informe_storage_key` ya existe, sin librería de PDF ni perfil `informe` en el core todavía), pantalla del panel y el golden de «el modelo no repite cifras» (deuda compartida con HU-INMO-35).


## Adenda — HU-INMO-36, comparar inmuebles (2026-12-12)

- **`inmo_comparar(indices[2..3])` es de solo lectura** (`side_effect="read"`) y entra por el índice de lo mostrado, como `inmo_entorno`: un índice no mostrado (o repetido) rechaza toda la consulta; un inmueble ya no publicado o de otro negocio también (se lee con `ficha.cargar`, bajo RLS).
- **Todo es del servidor.** La tabla (precio o canon, precio/m², administración, área, habitaciones, baños, parqueaderos, estrato, cercanías pedidas en `categorias`, tiempo al destino) y las diferencias (Δ precio, Δ minutos, Δ área: el mejor frente al peor de cada medida) salen en `_safe_append`; el modelo solo recibe `estado` y los títulos. No emite montos con `MONEY_KEYS`. El verificador compara los montos del borrador con los de toda la conversación, así que un precio repetido de una ficha anterior pasa y los minutos y m² no los verifica nadie: «el modelo no repite cifras» depende de la descripción de la tool y del playbook, y su golden queda como deuda (junto a HU-INMO-33 y HU-INMO-35).
- **Operación.** Los precios se restan solo en una misma operación (venta si todos tienen precio de venta, si no arriendo; o la que pase el cliente en `operacion`). Con operaciones mezcladas cada uno muestra la suya y no hay Δ precio ni precio/m².
- **Tiempo.** Solo si el cliente ya confirmó un destino (`inmo_guardar_destino`); reutiliza `desplazamiento.tiempos_a_destino` (origen en la celda gruesa, caché, redondeo a 5 min). Si el ruteo falla se dice con `texto_ruteo_no_disponible`; nunca un tiempo de memoria.
- **Cercanías.** Un inmueble sin cercanías calculadas (recién publicado, sin ubicación) muestra `texto_entorno_sin_datos`, no «ninguno a menos de X m».
- **Áreas.** `area_m2` es el área privada o, si falta, la construida (`ficha.py`); la fila «Área», su diferencia y el precio/m² pueden mezclar ambas. Pendiente: comparar solo áreas del mismo tipo.
- **Varios destinos.** Sin `destino_indice` la comparación sale sin tiempos y devuelve los destinos para que el modelo ofrezca añadirlos; nunca bloquea.
- **Formato por canal.** Bloques cortos por inmueble (WhatsApp y demás) y tabla markdown en el canal `web`. Sin dirección ni descripción (D-SPEC-28-8); distancias a 100 m.
- **Textos de las diferencias** en la configuración del negocio (`texto_comparar_dif_*`, canal `whatsapp` en `json_schema_extra`). Sin migración.
