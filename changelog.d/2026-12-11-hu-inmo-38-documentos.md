## Preguntas sobre documentos de la inmobiliaria: preparación (HU-INMO-38, parcial)

Trabajo preparatorio: la HU **sigue abierta**, porque aún no hay tipo de agente, preset ni agente v3 de la vertical (HU-INMO-25/29/30) que declaren la tool.

- `pack-inmobiliario` 0.2.0: playbook `documentos-inmobiliarios`. Solo reparte los temas (requisitos, políticas y reglamentos van a `buscar_conocimiento`; precio, área, ubicación y reglas de un inmueble salen del inventario) y complementa a `conocimiento` sin repetirlo. Nadie lo carga todavía: lo nombrará el tipo de agente de HU-INMO-30 en `playbooks_por_defecto`, junto con `conocimiento`, y `pack_knowledge` en `habilidades_transversales` y `buscar_conocimiento` en `tools`.
- Sin alcance por inmueble (v1): la regla de un inmueble (mascotas, PH) solo se afirma si consta en sus datos verificables; si no consta, se ofrece al asesor. HU-INMO-17 debe distinguir «no consta» de «no».
- `setup_guide` avisa que los documentos los sube el negocio y que no van contratos firmados ni datos personales (Ley 1581).
- Golden de recuperación inmobiliario ficticio en `evals/conocimiento-inmobiliario/`; `evals/conocimiento.py` acepta `--carpeta` (por defecto sigue el del café) y `scripts/grabar_conocimiento.sh` acepta `EVAL_ARGS`. Corre sin llave con `--hash`; **la grabación de embeddings queda pendiente del OK del dueño**.
- Sin migración, sin cambios en `buscar_conocimiento` (descripción y parámetros intactos: los cassettes no cambian).
