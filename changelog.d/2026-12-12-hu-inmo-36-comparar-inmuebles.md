## Pack inmobiliario: comparar inmuebles lado a lado (2026-12-12)

- HU-INMO-36 (SPEC-28, ADR-0162). Herramienta nueva `inmo_comparar(indices)` (lectura): compara 2 o 3 inmuebles ya mostrados con precio o canon, precio/m², administración, área, habitaciones, baños, parqueaderos, estrato, las cercanías pedidas y, si hay destino confirmado, el tiempo. El servidor calcula las diferencias (Δ precio, Δ minutos, Δ área) y arma el bloque (`_safe_append`); el modelo no ve cifras. Bloques por inmueble en WhatsApp y tabla en el chat web.
- Un índice no mostrado, repetido, un inmueble de otro negocio o ya no publicado rechaza la comparación. Sin dirección (solo barrio) y distancias a 100 m.
- Textos de las diferencias en la configuración del negocio (`texto_comparar_*`). Playbook `entorno-y-desplazamiento` ampliado. Pack 0.14.0. Sin migración.
- Pendiente: golden con el modelo (requiere regrabar cassettes, las descripciones de tools del agente cambian).
