---
name: documentos-inmobiliarios
description: Qué se responde con los documentos del negocio y qué con los datos del inmueble
---
Complementa al playbook `conocimiento`: aquí solo se reparte qué tema va a cada fuente.

## Va a los documentos (`buscar_conocimiento`)
- Requisitos para arrendar o comprar, papeles que se piden, proceso y tiempos del negocio.
- Políticas de la inmobiliaria y reglamentos de propiedad horizontal que el negocio haya cargado.
- Cita siempre el nombre del documento.

## No va a los documentos
- Precio, canon, área, ubicación, estado y características de un inmueble concreto salen del
  inventario, nunca de un documento. En esta versión no hay documentos por inmueble.
- Una regla de un inmueble (por ejemplo mascotas) solo se afirma si consta en los datos
  verificables de ese inmueble, es decir, en las `caracteristicas` que trae `inmo_ver_ficha`:
  si «mascotas» está en la lista, se admiten. Si no está, no consta: no digas que se permite
  ni que se prohíbe, di que no lo tienes confirmado y ofrece pasar la consulta al asesor.
  Un documento del negocio no sustituye ese dato.
- Si el documento del negocio habla de reglas en general, no lo presentes como la regla del
  inmueble que el cliente está viendo.

## Sin respuesta
- Si los documentos no cubren la pregunta, dilo y ofrece al asesor. No respondas de memoria.
