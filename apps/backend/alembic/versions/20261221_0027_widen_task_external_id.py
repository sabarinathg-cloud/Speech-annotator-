"""Preserve full audio paths when they are used as task identifiers."""

import sqlalchemy as sa
from alembic import op

revision = "20261221_0027"
down_revision = "20260905_0026"
branch_labels = None
depends_on = None


def upgrade():
    # SQLite already stores VARCHAR values without enforcing their length.
    if op.get_bind().dialect.name == "sqlite":
        return
    op.alter_column(
        "annotation_tasks", "external_id",
        existing_type=sa.String(255), type_=sa.Text(), existing_nullable=False,
    )


def downgrade():
    if op.get_bind().dialect.name == "sqlite":
        return
    if op.get_bind().execute(
        sa.text("SELECT 1 FROM annotation_tasks WHERE length(external_id) > 255 LIMIT 1")
    ).first():
        raise RuntimeError("Cannot downgrade while task IDs longer than 255 characters exist")
    op.alter_column(
        "annotation_tasks", "external_id",
        existing_type=sa.Text(), type_=sa.String(255), existing_nullable=False,
    )
