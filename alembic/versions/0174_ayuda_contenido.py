"""Contenido de la ayuda de la plataforma y avisos de su tope de gasto (HU-AYU-03, SPEC-64, ADR-0240 §2 y §8).

- `ayuda_contenido`: cada versión publicada de la wiki que lee el chat de ayuda. Una fila es inmutable salvo
  `vigente`; un índice único parcial garantiza que haya como mucho una vigente. Volver atrás es cambiar cuál lo es.
- `ayuda_avisos`: qué avisos del tope mensual ya se mandaron (`mes`, `umbral`), para no repetirlos.

Tabla de SISTEMA (sin RLS, sin `tenant_id`), las dos: la wiki es la misma para todos los negocios y el tope es de la
plataforma; no guardan datos de ningún negocio. `ayuda_contenido` la escribe solo `core/ayuda/contenido.py`, detrás
de rutas que exigen `role == "master"`. Van en su propia migración porque esta marca exime al archivo entero de la
guarda de RLS, y la tabla de negocio (`ayuda_consultas`, 0175) no puede quedar eximida.

El texto de la wiki no está en este repositorio: llega publicado por la API.

Aditiva: tablas nuevas y vacías. **Rollback:** primero el código anterior, después el `downgrade`, que borra las
versiones publicadas; se recuperan volviendo a publicar el paquete.

Revision ID: 0174
Revises: 0173
Create Date: 2027-01-01
"""

from __future__ import annotations

from alembic import op

revision = "0174"
down_revision = "0173"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE ayuda_contenido (
          version integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
          paquete jsonb NOT NULL,
          sha256 text NOT NULL,
          secciones_total integer NOT NULL,
          vigente boolean NOT NULL DEFAULT false,
          publicado_por uuid NOT NULL,
          publicado_en timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT uq_ayuda_contenido_sha256 UNIQUE (sha256),
          CONSTRAINT ck_ayuda_contenido_sha256 CHECK (sha256 ~ '^[0-9a-f]{64}$'),
          CONSTRAINT ck_ayuda_contenido_secciones CHECK (secciones_total > 0)
        );
        CREATE UNIQUE INDEX uq_ayuda_contenido_vigente ON ayuda_contenido (vigente) WHERE vigente;

        CREATE TABLE ayuda_avisos (
          mes date NOT NULL,
          umbral smallint NOT NULL,
          enviado_en timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY (mes, umbral),
          CONSTRAINT ck_ayuda_avisos_mes CHECK (extract(day FROM mes) = 1),
          CONSTRAINT ck_ayuda_avisos_umbral CHECK (umbral BETWEEN 1 AND 100)
        );
        """
    )
    op.execute(
        """
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
                REVOKE ALL ON ayuda_contenido, ayuda_avisos FROM app_runtime;
                GRANT SELECT, INSERT, UPDATE (vigente) ON ayuda_contenido TO app_runtime;
                GRANT SELECT, INSERT ON ayuda_avisos TO app_runtime;
            END IF;
        END $do$;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE ayuda_avisos")
    op.execute("DROP TABLE ayuda_contenido")
