## Referidos: tool de atribución `registrar_codigo_de_referido` (2026-11-28)

- HU-REF-06 (SPEC-55, ADR-0214 §4). `core/referrals/atribucion.py::registrar_atribucion` y la tool
  `registrar_codigo_de_referido(codigo)` del pack de Suscripciones (0.11.0). Respuesta siempre neutra:
  `registrado | ya_registrado | invalido | no_disponible | limite`. El código se normaliza y tiene que aparecer
  literalmente, como token completo, en un mensaje **entrante** de la conversación del `ToolContext` (dentro de
  `vigencia_atribucion_dias`). Límites en Redis (fail-open con warn): 5 intentos por hora por cliente y 10 atribuciones
  por día por código. No registra con el programa apagado, fuera de un tenant vendedor, si el cliente ya tiene un
  negocio o un alta en curso, ni con un código que `referral_resolve_code` no resuelve (ni el del propio vendedor).
  Un segundo código reemplaza al vigente (queda `descartada`, motivo `reemplazada` en `audit_log`) bajo un candado por
  (vendedor, cliente) que HU-REF-07 debe tomar con `clave_de_candado`. La tool no se enlaza sola en ningún agente
  (`herramienta_propia`) ni aparece en el panel sin binding: el master la habilita a mano en el agente de planes de
  solvershub. Sin migración. Nada la consume todavía; el programa sigue apagado.
