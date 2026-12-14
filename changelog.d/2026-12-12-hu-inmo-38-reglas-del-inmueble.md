## Preguntas sobre documentos: la regla del inmueble sale de sus características (HU-INMO-38, parcial)

- `pack-inmobiliario` 0.18.0: el playbook `documentos-inmobiliarios` indica que la regla de un inmueble (p. ej. mascotas) solo se afirma si consta en las `caracteristicas` que devuelve `inmo_ver_ficha`; si no está, no consta y se ofrece al asesor. Un documento del negocio no la sustituye (en v1 no hay documentos por inmueble).
- Tests: la ficha entrega `caracteristicas` estructuradas al modelo (sin la descripción libre) y el pack no importa `pack_knowledge` (invariante 5).
- **La HU sigue abierta**: declarar `buscar_conocimiento`, el playbook `conocimiento` y `pack_knowledge` en el tipo de agente depende de HU-INMO-30 (no hay `tipo_de_agente.json` del pack ni agente v3 de la vertical); el golden de punta a punta (cubiertas, no cubiertas, de otro inmueble) necesita ese agente y cassettes grabados con OK del dueño. Sin migración ni cambios de API.
