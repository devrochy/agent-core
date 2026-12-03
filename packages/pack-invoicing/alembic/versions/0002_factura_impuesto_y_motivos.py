"""pack_invoicing: impuesto congelado, motivos cerrados y el índice de la cola (ADR-0221 §10, §12, §13, HU-FAC-03).

- `tax` y `vat_rate` en la factura: el IVA y la tarifa que se aplicaron quedan congelados con el documento.
- `provider_number`: el número completo del proveedor (la columna `number` es solo el consecutivo interno).
- `pending_reason` con valores cerrados. `datos_vencidos` es solo una marca sobre `esperando_datos` (no un motivo de
  revisión): el cron la pone cuando vence `datos_hasta` y el negocio no permite consumidor final.
- Índice parcial de la cola de emisión: el cron busca por `(negocio, next_attempt_at)` solo entre las `emitiendo`.

Cambio aditivo y de solo metadatos (columnas con valor por defecto constante): no reescribe la tabla.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "pack_invoicing_0002"
down_revision = "pack_invoicing_0001"
branch_labels = None
depends_on = None

INVOICES = "pack_invoicing_invoices"
MOTIVOS = ("monto_no_cuadra", "snapshot_desconocido", "reintentos_agotados", "sin_consulta_por_llave", "datos_vencidos")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(INVOICES, sa.Column("tax", sa.Numeric(14, 2), nullable=False, server_default=sa.text("0")))
    op.add_column(INVOICES, sa.Column("vat_rate", sa.Numeric(5, 2), nullable=True))
    # El número completo que da el proveedor (p. ej. «SETP990000001»): `number` es solo el consecutivo interno.
    op.add_column(INVOICES, sa.Column("provider_number", sa.Text(), nullable=True))
    # La fecha del documento al emitirse: un PDF regenerado por el barrido lleva la MISMA fecha, no la del barrido.
    op.add_column(INVOICES, sa.Column("issued_at", sa.DateTime(timezone=True), nullable=True))
    motivos = ", ".join(f"'{m}'" for m in MOTIVOS)
    op.create_check_constraint(
        "ck_pack_invoicing_invoices_motivo", INVOICES, f"pending_reason IS NULL OR pending_reason IN ({motivos})"
    )
    op.create_check_constraint("ck_pack_invoicing_invoices_impuesto", INVOICES, "tax >= 0")
    op.create_index(
        "ix_pack_invoicing_invoices_cola",
        INVOICES,
        ["tenant_id", "next_attempt_at"],
        postgresql_where=sa.text("status = 'emitiendo'"),
    )


def downgrade() -> None:
    op.drop_index("ix_pack_invoicing_invoices_cola", table_name=INVOICES)
    op.drop_constraint("ck_pack_invoicing_invoices_impuesto", INVOICES, type_="check")
    op.drop_constraint("ck_pack_invoicing_invoices_motivo", INVOICES, type_="check")
    op.drop_column(INVOICES, "issued_at")
    op.drop_column(INVOICES, "provider_number")
    op.drop_column(INVOICES, "vat_rate")
    op.drop_column(INVOICES, "tax")
