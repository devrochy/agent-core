## Enmienda propuesta del ADR-0155: lo bloqueante cierra «Publicar» (2026-12-11)

- ADR-0155, sección «Enmienda 2026-12-11» (propuesta, HU-UX-34 de SPEC-52): un requisito que impide que algo
  que el dueño encendió funcione desactiva «Publicar» en el panel; lo opcional sigue siendo un aviso.
- Propone `bloqueante: bool` aditivo en los requisitos (primera lista cerrada: cobro en línea sin cuenta
  Wompi). El backend no rechaza `publish` por esto. Solo documentación: sin código ni migraciones.
