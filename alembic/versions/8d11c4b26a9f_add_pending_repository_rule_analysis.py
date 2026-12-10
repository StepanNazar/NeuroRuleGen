"""Add pending state for repository rule analyses.

Revision ID: 8d11c4b26a9f
Revises: a1b2c3d4e5f6
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "8d11c4b26a9f"
down_revision: Union[str, Sequence[str], None] = "a1b2c3d4e5f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint("runstatus", "repository_rule_analyses", type_="check")
    op.create_check_constraint(
        "runstatus",
        "repository_rule_analyses",
        "status IN ('PENDING', 'RUNNING', 'COMPLETED', 'FAILED')",
    )
    op.alter_column(
        "repository_rule_analyses",
        "status",
        server_default="PENDING",
        existing_type=sa.Enum(
            "PENDING",
            "RUNNING",
            "COMPLETED",
            "FAILED",
            name="runstatus",
            native_enum=False,
        ),
        existing_nullable=False,
    )


def downgrade() -> None:
    op.execute(
        "UPDATE repository_rule_analyses SET status = 'RUNNING' "
        "WHERE status = 'PENDING'"
    )
    op.alter_column(
        "repository_rule_analyses",
        "status",
        server_default="RUNNING",
        existing_type=sa.Enum(
            "PENDING",
            "RUNNING",
            "COMPLETED",
            "FAILED",
            name="runstatus",
            native_enum=False,
        ),
        existing_nullable=False,
    )
    op.drop_constraint("runstatus", "repository_rule_analyses", type_="check")
    op.create_check_constraint(
        "runstatus",
        "repository_rule_analyses",
        "status IN ('RUNNING', 'COMPLETED', 'FAILED')",
    )
