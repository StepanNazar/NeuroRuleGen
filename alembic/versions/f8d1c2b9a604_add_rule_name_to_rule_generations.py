"""Persist the user-supplied rule name on generation requests.

Revision ID: f8d1c2b9a604
Revises: 8d11c4b26a9f
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f8d1c2b9a604"
down_revision: Union[str, Sequence[str], None] = "8d11c4b26a9f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "rule_generations",
        sa.Column("rule_name", sa.Text(), nullable=True),
    )
    op.execute(
        """
        UPDATE rule_generations
        SET rule_name = COALESCE(
            (
                SELECT deterministic_rules.name
                FROM deterministic_rules
                WHERE deterministic_rules.id = rule_generations.generated_rule_id
            ),
            'Generated rule ' || rule_generations.id
        )
        """
    )
    op.alter_column("rule_generations", "rule_name", nullable=False)
    op.create_check_constraint(
        "rule_generations_rule_name",
        "rule_generations",
        "length(trim(rule_name)) > 0",
    )


def downgrade() -> None:
    op.drop_constraint(
        "rule_generations_rule_name", "rule_generations", type_="check"
    )
    op.drop_column("rule_generations", "rule_name")
