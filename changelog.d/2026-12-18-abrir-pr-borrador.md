## Los PR a develop se abren en borrador (2026-12-18)

- La skill `abrir-pr` abre el PR con `--draft` y lo pasa a listo (`gh pr ready`) cuando la rama no va a recibir más commits, no al momento de mergear. En borrador el CI no corre: del 4 al 18 de diciembre, 37 de los 60 runs sobre commits intermedios de PR quedaron verdes o se cancelaron porque llegó otro commit.
- El hook `guards.py` bloquea `gh pr create` hacia `develop` sin `--draft` y dice cómo seguir. Para ver el CI sin salir del borrador está la etiqueta `ejecutar-ci`.
- `desplegar-test-agent-core` pasa a listo una PR que siga en borrador antes de mergearla.
