## Verificación del correo por código en el chat de un vendedor (2026-12-02)

- ADR-0219, parte backend. Nueva tool `sub_verificar_correo` (enviar un código de 6 dígitos al correo del cliente y
  confirmarlo), con cupos por cliente, por correo normalizado y por vendedor, y estado solo en Redis.
- `sub_inscribir` exige el correo verificado en un negocio vendedor; `sub_cotizar_inscripcion` devuelve el slot
  `pide_verificar_correo`. **Todo apagado por defecto** (`VERIFICACION_CORREO_EN_CHAT=false`): sin efecto hasta que se
  publique el procedimiento con la etapa nueva y se encienda la bandera por entorno (ver
  `docs/runbooks/verificacion-correo-chat.md`).
- En el canal de pruebas no sale correo y el código `000000` verifica.
