## La base del core deja de importar de arriba (2026-12-31)

- ADR-0239. Ningún módulo de la base importa de canales, motor ni entrega. La lista congelada de imports baja de 179 a 96, y la de packs hacia la entrega, de 20 a 18.
- Nuevo paquete `core/composicion`: handlers de eventos, avisos de packs, tools propias del core y sondas. Reemplaza a `core.tools.core_skill`, `core.events.core_handlers`, `core.events.avisos_de_pack` y `core.observability.sondas`.
- Cambian de lugar, entre otros, `core.agents.playbooks` (ahora `core.shared.playbooks`), `core.billing.tarifario` (`core.ia.tarifario`), `core.admin.roles` (`core.security.roles`) y `core.kernel.mensajes` (`core.shared.mensajes`).
- Cada pack declara en `objetos_de_cierre` qué cosas cierran sus acciones. Lo que lee el cliente no cambia.
