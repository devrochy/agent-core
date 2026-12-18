## Normalizar superpoderes de pago: publicar con flujo guardado (2026-12-18)

- `scripts/normalizar_superpoderes_de_pago.py` registra las skills del core y activa los packs en el proceso antes de publicar. Sin eso, un agente con flujo guardado veía todas sus acciones como «no disponibles» y la publicación fallaba con `accion_no_disponible` (visto en test con el negocio `perro-amor-4963d4`).
