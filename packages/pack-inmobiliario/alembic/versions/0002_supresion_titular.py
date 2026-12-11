"""Función del trigger de las tablas append-only del pack: solo deja pasar la anonimización (ADR-0164, HU-INMO-09).

Las tablas append-only de la vertical (`oportunidad_eventos`, `cma_calculos`, `consentimientos`…, HU-INMO-18/20/33)
no admiten UPDATE ni DELETE, salvo para suprimir los datos de un titular (Ley 1581). Esta migración solo crea la función
genérica; cada tabla la engancha en su migración con sus columnas personales como argumentos:

    CREATE TRIGGER <tabla>_solo_anonimizar BEFORE UPDATE OR DELETE ON <tabla>
    FOR EACH ROW EXECUTE FUNCTION pack_inmobiliario_solo_anonimizar('monto', 'banda');

Reglas de la función:
- Todo lo que no sea UPDATE (DELETE, vaciado) se rechaza.
- UPDATE: se rechaza si cambia cualquier columna que no esté en los argumentos, y cada columna personal solo puede
  quedar igual, en NULL, en el marcador `"[suprimido]"` o vacía (`{}` / `[]`). Sin argumentos, ningún UPDATE pasa.

Nunca una RULE: `purge_tenant` apaga los triggers con `session_replication_role = replica` (migración 0072 del core), y una RULE lo rompería. Por eso estos triggers nunca pueden ser `ENABLE ALWAYS`. Las tablas append-only que los usen no llevan columnas que cambien solas en un UPDATE (`updated_at`, `actualizado_por`) ni otros BEFORE UPDATE triggers que modifiquen NEW, y además llevan un trigger BEFORE de vaciado por sentencia que lance error.
Función `SECURITY INVOKER` con `search_path` fijo. No toca tablas: sin bloqueos ni reescrituras.

Revision ID: pack_inmobiliario_0002
Revises: pack_inmobiliario_0001
Create Date: 2026-12-11
"""

from __future__ import annotations

from alembic import op

revision = "pack_inmobiliario_0002"
down_revision = "pack_inmobiliario_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        r"""
        CREATE OR REPLACE FUNCTION pack_inmobiliario_solo_anonimizar() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        DECLARE
            col text;
            personales text[] := COALESCE(TG_ARGV, ARRAY[]::text[]);
            viejo jsonb;
            nuevo jsonb;
        BEGIN
            IF TG_OP <> 'UPDATE' THEN
                RAISE EXCEPTION 'la tabla % es append-only: no admite %', TG_TABLE_NAME, TG_OP
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            viejo := to_jsonb(OLD);
            nuevo := to_jsonb(NEW);
            FOREACH col IN ARRAY personales LOOP
                IF (nuevo -> col) IS NOT NULL
                   AND (nuevo -> col) NOT IN (viejo -> col, 'null'::jsonb, '"[suprimido]"'::jsonb, '{}'::jsonb, '[]'::jsonb)
                THEN
                    RAISE EXCEPTION 'la tabla % es append-only: la columna % solo admite anonimización', TG_TABLE_NAME, col
                        USING ERRCODE = 'integrity_constraint_violation';
                END IF;
            END LOOP;
            IF (nuevo - personales) IS DISTINCT FROM (viejo - personales) THEN
                RAISE EXCEPTION 'la tabla % es append-only: solo se anonimizan sus columnas personales', TG_TABLE_NAME
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS pack_inmobiliario_solo_anonimizar()")
