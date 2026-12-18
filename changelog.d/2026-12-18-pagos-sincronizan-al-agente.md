## Cambiar los pagos pone al día al agente en vivo (2026-12-18)

- Cuando el dueño agrega, edita, apaga, predetermina o borra un tipo de pago, o cambia lo que ofrece un agente, el servidor corrige el borrador del agente (los superpoderes de pago salen de lo que ofrece, ADR-0220) y, si el dueño no tiene cambios sin publicar, publica una versión nueva en sus conexiones. Antes el agente en vivo seguía con lo de antes hasta la próxima publicación.
- Con cambios del dueño sin publicar solo se corrige el borrador (el panel ya avisa de que hay cambios sin publicar).
- La lógica vive en `core/agents/sincronizar_pagos.py`; `scripts/normalizar_superpoderes_de_pago.py` la reutiliza. Un fallo de la sincronización queda en el log y no rompe el guardado de los pagos.
