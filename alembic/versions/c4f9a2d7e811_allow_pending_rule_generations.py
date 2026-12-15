"""Allow pending rule generations.

Revision ID: c4f9a2d7e811
Revises: f8d1c2b9a604
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op


revision: str = "c4f9a2d7e811"
down_revision: Union[str, Sequence[str], None] = "f8d1c2b9a604"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint(
        op.f("ck_rule_generations_`runstatus`"),
        "rule_generations",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_rule_generations_`runstatus`"),
        "rule_generations",
        "status IN ('PENDING', 'RUNNING', 'COMPLETED', 'FAILED')",
    )
    op.alter_column(
        "rule_generations",
        "status",
        server_default="PENDING",
        existing_type=sa.Enum(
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
        "UPDATE rule_generations SET status = 'RUNNING' WHERE status = 'PENDING'"
    )
    op.alter_column(
        "rule_generations",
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
    op.drop_constraint(
        op.f("ck_rule_generations_`runstatus`"),
        "rule_generations",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_rule_generations_`runstatus`"),
        "rule_generations",
        "status IN ('RUNNING', 'COMPLETED', 'FAILED')",
    )
