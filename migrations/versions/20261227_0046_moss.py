"""Add an isolated MOSS family; leave existing approvals and releases unchanged."""

import sqlalchemy as sa
from alembic import op

revision = "20261227_0046"
down_revision = "20261221_0045"
branch_labels = None
depends_on = None

_CHECKS = (
    (
        "model_artifact_approvals",
        "ck_model_artifact_approvals_generation_model_family",
        "'illustrious', 'anima', 'minimax_h3'",
    ),
    (
        "workflow_approvals",
        "ck_workflow_approvals_workflow_generation_model_family",
        "'illustrious', 'anima'",
    ),
)


def _change(*, include_moss: bool) -> None:
    for table, constraint, old in _CHECKS:
        values = old + ", 'moss'" if include_moss else old
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(op.f(constraint), type_="check")
            batch.create_check_constraint(op.f(constraint), f"model_family IN ({values})")


def upgrade() -> None:
    _change(include_moss=True)


def downgrade() -> None:
    for table, _, _ in _CHECKS:
        approvals = sa.table(table, sa.column("model_family"))
        if (
            op.get_bind()
            .execute(
                sa.select(approvals.c.model_family)
                .where(approvals.c.model_family == "moss")
                .limit(1)
            )
            .first()
        ):
            raise RuntimeError("cannot downgrade while MOSS approvals exist")
    _change(include_moss=False)
