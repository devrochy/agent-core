## CI: PRs en borrador sin CI y push a develop selectivo (2026-12-02)

- Los PRs en borrador no corren `rapido` ni `integracion`: el CI corre al pasar a *Ready for review* o con la etiqueta `ejecutar-ci`. Menos cola en los runners self-hosted.
- El push a `develop` corre la integración completa solo si el lote toca rutas que la cubren; el replay de evals corre siempre.
