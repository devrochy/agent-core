## Automatizaciones: filtro por ajuste (2026-12-07)

- HU-CFG-19 (SPEC-37). `GET /api/v1/admin/automatizaciones` acepta `?modulo=` (un pack, `captar_leads` o `plataforma`) y devuelve solo las de ese ajuste; un valor que no existe responde 400 `invalid_module`. Cada automatización trae su `ajuste`. Sin el parámetro devuelve todo, como antes.
- El `ajuste` se deriva del catálogo (el pack, `captar_leads` o `plataforma`); un test exige que todo cron de negocio tenga uno.
