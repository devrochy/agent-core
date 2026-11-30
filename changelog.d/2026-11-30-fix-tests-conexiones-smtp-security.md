## Tests: las altas SMTP por formulario envían `security` (2026-11-30)

- HU-CONN-29 hizo obligatorio `security` en `email_smtp`; `test_conexiones_selector_canal.py` seguía enviando solo `use_tls` y dos tests fallaban en el CI completo de develop (alta rechazada con «Faltan campos: security»).
- Los tres formularios del archivo (alta, alta previa a editar y edición) envían ahora `security: starttls`. Sin cambios de código de producción.
