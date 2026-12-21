"""Add independent queue controls and per-operator studio saves."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261221_0045"
down_revision = "20261111_0044"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "salad_deployments",
        sa.Column(
            "studio_observation", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=True
        ),
    )
    op.create_table(
        "studio_lanes",
        sa.Column("version_id", sa.Uuid(), sa.ForeignKey("release_versions.id"), primary_key=True),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
    )
    op.create_table(
        "studio_items",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("payload", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("user_id", "kind", "name"),
    )


def downgrade() -> None:
    op.drop_column("salad_deployments", "studio_observation")
    op.drop_table("studio_items")
    op.drop_table("studio_lanes")
