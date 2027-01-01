"""Preguntas al chat de ayuda (HU-AYU-03, SPEC-64, ADR-0240 §6, §8 y §10).

`ayuda_consultas` es tabla de NEGOCIO: `tenant_id`, RLS habilitada y FORZADA (patrón de 0162) e índices que empiezan
por `tenant_id`, salvo `ix_ayuda_consultas_global`, que solo usan las funciones de abajo.

Una fila por pregunta. Nace `en_proceso` como reserva de su `idempotency_key` y se completa con la respuesta. Guarda
los tokens porque el tope mensual de la plataforma se suma desde aquí; `tokens_cache` es la parte de la entrada que el
proveedor cobró como caché, cincuenta veces más barata. La RLS no separa a dos personas del mismo
negocio: eso lo filtra la aplicación por `admin_id`.

Sin borrado (invariante 8): `prevent_mutation()` en DELETE y TRUNCATE. A los 90 días un cron vacía `pregunta`,
`respuesta` y `motivo_no_util`; la fila queda. `purge_tenant` (0072) la cubre sin cambios: la descubre por `tenant_id`.

Tres funciones `SECURITY DEFINER` de solo lectura (ADR-0012), porque el tope y la bandeja del equipo son entre
negocios. Ninguna devuelve texto: la suma de tokens del mes, los ids de la bandeja y los conteos del resumen. Como
`app_runtime` es el rol de todas las peticiones, el «solo master» lo pone la aplicación, igual que en 0162.

Aditiva: tabla nueva y vacía. **Rollback:** primero el código anterior (o `AYUDA_ENABLED` apagada), después el
`downgrade`, que borra las preguntas guardadas.

Revision ID: 0175
Revises: 0174
Create Date: 2027-01-01
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0175"
down_revision = "0174"
branch_labels = None
depends_on = None

_RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_FUNCIONES = (
    "ayuda_tokens_del_mes()",
    "ayuda_bandeja(text, boolean, timestamptz, uuid, integer)",
    "ayuda_resumen(timestamptz, timestamptz)",
)
_PUEDE_SALTAR_RLS = "select rolsuper or rolbypassrls from pg_roles where rolname = current_user"


def _tabla() -> None:
    op.execute(
        """
        CREATE TABLE ayuda_consultas (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL,
          admin_id uuid NOT NULL,
          conversacion_id uuid NOT NULL,
          idempotency_key text NOT NULL,
          pregunta text,
          respuesta text,
          resultado text NOT NULL DEFAULT 'en_proceso',
          secciones jsonb NOT NULL DEFAULT '[]'::jsonb,
          contenido_version integer,
          nivel text NOT NULL,
          superficie text NOT NULL,
          ruta text,
          intentos integer NOT NULL DEFAULT 1,
          tokens_entrada integer NOT NULL DEFAULT 0,
          tokens_cache integer NOT NULL DEFAULT 0,
          tokens_salida integer NOT NULL DEFAULT 0,
          util boolean,
          motivo_no_util text,
          reservada_en timestamptz NOT NULL DEFAULT now(),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT uq_ayuda_consultas_idempotencia UNIQUE (tenant_id, admin_id, idempotency_key),
          CONSTRAINT ck_ayuda_consultas_idempotency_key CHECK (length(idempotency_key) BETWEEN 8 AND 128),
          CONSTRAINT ck_ayuda_consultas_pregunta CHECK (pregunta IS NULL OR length(pregunta) BETWEEN 2 AND 1000),
          CONSTRAINT ck_ayuda_consultas_resultado CHECK (resultado IN (
            'en_proceso', 'respondida', 'sin_respuesta', 'fuera_de_tema', 'requiere_administrador', 'solo_enlaces',
            'error'
          )),
          CONSTRAINT ck_ayuda_consultas_secciones CHECK (jsonb_typeof(secciones) = 'array'),
          CONSTRAINT ck_ayuda_consultas_nivel CHECK (nivel IN ('usuario', 'administrador')),
          CONSTRAINT ck_ayuda_consultas_superficie CHECK (superficie IN ('panel', 'apk')),
          CONSTRAINT ck_ayuda_consultas_ruta CHECK (ruta IS NULL OR length(ruta) <= 200),
          CONSTRAINT ck_ayuda_consultas_intentos CHECK (intentos >= 1),
          CONSTRAINT ck_ayuda_consultas_tokens CHECK (
            tokens_salida >= 0 AND tokens_cache >= 0 AND tokens_entrada >= tokens_cache
          ),
          CONSTRAINT ck_ayuda_consultas_motivo CHECK (
            motivo_no_util IS NULL
            OR (util IS FALSE AND motivo_no_util IN ('incorrecta', 'incompleta', 'no_entendi'))
          )
        );
        CREATE INDEX ix_ayuda_consultas_autor ON ayuda_consultas (tenant_id, admin_id, created_at DESC);
        CREATE INDEX ix_ayuda_consultas_negocio ON ayuda_consultas (tenant_id, created_at DESC);
        -- El tope del mes y la bandeja del equipo recorren todos los negocios (funciones definer).
        CREATE INDEX ix_ayuda_consultas_global ON ayuda_consultas (created_at, id);

        CREATE TRIGGER ayuda_consultas_sin_borrar BEFORE DELETE ON ayuda_consultas
          FOR EACH ROW EXECUTE FUNCTION prevent_mutation();
        CREATE TRIGGER ayuda_consultas_sin_vaciar BEFORE TRUNCATE ON ayuda_consultas
          FOR EACH STATEMENT EXECUTE FUNCTION prevent_mutation();
        """
    )
    op.execute("ALTER TABLE ayuda_consultas ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE ayuda_consultas FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY ayuda_consultas_tenant_isolation ON ayuda_consultas "
        f"USING (tenant_id = {_RLS}) WITH CHECK (tenant_id = {_RLS})"
    )


def _funciones() -> None:
    op.execute(
        """
        -- Tokens del mes en curso (UTC) de todos los negocios: con ellos se mide el tope de la plataforma.
        CREATE FUNCTION ayuda_tokens_del_mes()
        RETURNS TABLE(entrada bigint, cache bigint, salida bigint)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
            SELECT coalesce(sum(c.tokens_entrada), 0)::bigint, coalesce(sum(c.tokens_cache), 0)::bigint,
                   coalesce(sum(c.tokens_salida), 0)::bigint
            FROM public.ayuda_consultas c
            WHERE c.created_at >= date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC';
        $$;

        -- Bandeja del equipo: SOLO ids, negocio y fecha. El texto se lee bajo `tenant_scope` de cada fila.
        CREATE FUNCTION ayuda_bandeja(
            p_resultado text, p_util boolean, p_cursor_ts timestamptz, p_cursor_id uuid, p_limit integer
        )
        RETURNS TABLE(id uuid, tenant_id uuid, created_at timestamptz)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
            SELECT c.id, c.tenant_id, c.created_at
            FROM public.ayuda_consultas c
            WHERE (p_resultado IS NULL OR c.resultado = p_resultado)
              AND (p_util IS NULL OR c.util = p_util)
              AND (p_cursor_ts IS NULL OR (c.created_at, c.id) < (p_cursor_ts, p_cursor_id))
            ORDER BY c.created_at DESC, c.id DESC
            LIMIT least(greatest(coalesce(p_limit, 50), 1), 100);
        $$;

        -- Cifras de un periodo, sin decir de qué negocio son.
        CREATE FUNCTION ayuda_resumen(p_desde timestamptz, p_hasta timestamptz)
        RETURNS TABLE(
            resultado text, util boolean, preguntas bigint, tokens_entrada bigint, tokens_cache bigint, tokens_salida bigint
        )
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
            SELECT c.resultado, c.util, count(*), sum(c.tokens_entrada)::bigint, sum(c.tokens_cache)::bigint,
                   sum(c.tokens_salida)::bigint
            FROM public.ayuda_consultas c
            WHERE c.created_at >= p_desde AND c.created_at < p_hasta
            GROUP BY c.resultado, c.util;
        $$;
        """
    )
    for funcion in _FUNCIONES:
        op.execute(f"REVOKE ALL ON FUNCTION {funcion} FROM PUBLIC")


def _permisos() -> None:
    ejecutar = "\n".join(f"                GRANT EXECUTE ON FUNCTION {f} TO app_runtime;" for f in _FUNCIONES)
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
                REVOKE ALL ON ayuda_consultas FROM app_runtime;
                -- Quién preguntó, en qué negocio, con qué clave y cuándo no se reescribe.
                GRANT SELECT, INSERT, UPDATE (
                  pregunta, respuesta, resultado, secciones, contenido_version, tokens_entrada, tokens_cache,
                  tokens_salida, util, motivo_no_util, nivel, intentos, reservada_en,
                  updated_at
                ) ON ayuda_consultas TO app_runtime;
{ejecutar}
            END IF;
        END $do$;
        """
    )


def upgrade() -> None:
    # Sin BYPASSRLS la suma de tokens daría 0 en silencio y el tope mensual de gasto dejaría de aplicarse.
    if not op.get_bind().execute(sa.text(_PUEDE_SALTAR_RLS)).scalar():
        raise RuntimeError("0175: el rol de migraciones no puede saltar la RLS de ayuda_consultas; usa el dueño.")
    _tabla()
    _funciones()
    _permisos()


def downgrade() -> None:
    for funcion in _FUNCIONES:
        op.execute(f"DROP FUNCTION {funcion}")
    op.execute("DROP TABLE ayuda_consultas")
