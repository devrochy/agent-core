## CI: base-segura vuelve a correr en los PR y develop no se salta la integración (2026-12-18)

- `base-segura` se dispara con `pull_request`: desde el 2026-12-02 GitHub bloquea por defecto `pull_request_target` en repos públicos y cada run en PR moría en `startup_failure`.
- El push a develop decide si corre la integración completa comparando contra el último develop con el CI en verde (`scripts/ci_ultimo_verde_develop.sh`), no contra el commit anterior: un merge solo de docs ya no se salta la integración de un merge con código cuyo run se canceló o falló.
