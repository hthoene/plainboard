"""Tickets released for outside people as GitHub issues: the project's settings, the source they go to and the offers."""

import sqlalchemy as sa
from alembic import op

revision = "0146"
down_revision = "0145"
branch_labels = None
depends_on = None

ACTIVE = sa.text("state IN ('proposed', 'publishing', 'open', 'taken', 'taken_over', 'started')")


def upgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("collab_settings", sa.JSON(), nullable=True))
    with op.batch_alter_table("issue_sources") as batch:
        batch.add_column(sa.Column("collab", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "collab_offers",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True),
        sa.Column("source_id", sa.Integer(), sa.ForeignKey("issue_sources.id", ondelete="SET NULL"), nullable=True),
        sa.Column("issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="SET NULL"), nullable=True),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("token", sa.String(40), nullable=False),
        sa.Column("author", sa.String(200), nullable=False),
        sa.Column("decided_by", sa.String(200), nullable=False),
        sa.Column("note", sa.String(500), nullable=False),
        sa.Column("error", sa.String(500), nullable=False),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("changed_at", sa.DateTime(), nullable=False),
        sa.Column("taker", sa.String(200), nullable=False),
        sa.Column("taken_at", sa.DateTime(), nullable=True),
        sa.Column("assigned_at", sa.DateTime(), nullable=True),
        sa.Column("last_comment_id", sa.Integer(), nullable=False),
        sa.Column("told", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    for column in ("project_id", "task_id", "source_id", "issue_id"):
        op.create_index(f"ix_collab_offers_{column}", "collab_offers", [column])
    op.create_index("uq_collab_offers_task_id_active", "collab_offers", ["task_id"], unique=True, sqlite_where=ACTIVE, postgresql_where=ACTIVE)


def downgrade() -> None:
    op.drop_table("collab_offers")
    with op.batch_alter_table("issue_sources") as batch:
        batch.drop_column("collab")
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("collab_settings")
