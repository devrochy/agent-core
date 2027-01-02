## Configuración: una persona inválida no deja guardados a medias (2027-01-02)

- Panel SSR (`POST /admin/configuracion/asistente`): con un valor de la persona fuera de la lista avisaba
  «personalidad inválida», pero confirmaba el nombre, el comportamiento y el escalamiento. Ahora no guarda nada.
- API de Configuración: el 422 `validation_error` de un valor que rechazan los valores por defecto de los agentes
  (p. ej. más de 100 frases prohibidas) trae `fields` con la clave del formulario y el mensaje en español, en vez del
  texto interno de la validación.
