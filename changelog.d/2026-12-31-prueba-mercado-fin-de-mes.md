## La prueba de mercado no falla la noche de fin de mes (2026-12-31)

- `test_la_serie_reconstruye_el_precio_vigente_de_cada_mes` tomaba el mes en UTC y el reporte lo agrupa en la hora del negocio: fallaba el último día de cada mes entre las 7 p. m. y la medianoche de Colombia. Solo cambia la prueba.
