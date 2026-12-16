"""Add indexes for scoped queue ordering, status filters and case navigation."""
from alembic import op

revision = "20260905_0026"
down_revision = "20260803_0025"
branch_labels = None
depends_on = None

INDEXES = {
    "ix_tasks_queue_assignee": ["organization_id", "assignee_id", "updated_at", "id"],
    "ix_tasks_queue_assignee_status": ["organization_id", "assignee_id", "status", "updated_at", "id"],
    "ix_tasks_queue_org": ["organization_id", "updated_at", "id"],
    "ix_tasks_queue_org_status": ["organization_id", "status", "updated_at", "id"],
    "ix_tasks_navigation": ["organization_id", "upload_job_id", "assignee_id", "created_at", "id"],
}


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        # Large existing batches must remain writable while indexes are built.
        with op.get_context().autocommit_block():
            for name, columns in INDEXES.items():
                op.create_index(name, "annotation_tasks", columns, postgresql_concurrently=True, if_not_exists=True)
    else:
        for name, columns in INDEXES.items():
            op.create_index(name, "annotation_tasks", columns, if_not_exists=True)


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            for name in reversed(INDEXES):
                op.drop_index(name, table_name="annotation_tasks", postgresql_concurrently=True, if_exists=True)
    else:
        for name in reversed(INDEXES):
            op.drop_index(name, table_name="annotation_tasks", if_exists=True)
