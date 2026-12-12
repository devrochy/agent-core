## Pack inmobiliario: fichas en el chat y verificación de hechos (2026-12-12)

- HU-INMO-17 (SPEC-28, ADR-0156 §5, ADR-0165, ADR-0119). Herramienta nueva `inmo_ver_ficha(indice)` (solo lectura): entra por el
  número de un inmueble ya mostrado y entrega la portada (`_image_url`, URL firmada con la vigencia de los canales) y la ficha del
  servidor (`_safe_append`: precio, área, habitaciones, cercanías a 100 m). Solo inmuebles PUBLICADOS del negocio. Sin migración.
- Verificación: los montos de la ficha van numéricos bajo `precio` y `monto` (también la administración, anidada), que el
  verificador del core ya compara; un precio que ninguna acción del turno devolvió falla y se aplica `guardrail_fail_action`. El pack
  declara dos afirmaciones (`afirmaciones.py`): `ficha_enviada` y `link_inmueble`. Sin guardrail heurístico propio.
- Dirección reservada (D-SPEC-28-8): `revelar_direccion = siempre` la entrega; `nunca`, jamás; `tras_agendar`, solo con una visita
  confirmada de ese cliente a ese inmueble. **`ficha.tiene_visita_confirmada` es hoy un punto de extensión que devuelve siempre
  `False`** (las visitas llegan con HU-INMO-19): con `tras_agendar` la dirección no sale todavía. Mientras no se revela, tampoco
  sale la descripción (puede traerla) ni un mapa.
- Texto nuevo del negocio: `texto_ficha_direccion_reservada`. Playbook `fichas-y-hechos-del-inmueble`. Pack 0.10.0.
- Pendiente: golden con el modelo para los hechos (requiere el preset de HU-INMO-25 y grabar cassettes); ningún journey grabado
  incluye aún el pack inmobiliario, así que no hay cassettes viejas.
