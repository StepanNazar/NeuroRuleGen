"""Persist message-log boundaries and run metadata.

Revision ID: e14b7a6c9320
Revises: c4f9a2d7e811
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op


revision: str = "e14b7a6c9320"
down_revision: Union[str, Sequence[str], None] = "c4f9a2d7e811"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("ai_analyses", sa.Column("head_checkpoint_id", sa.Text()))

    op.add_column("rule_generations", sa.Column("head_checkpoint_id", sa.Text()))
    op.add_column("rule_generations", sa.Column("repo_commit_sha", sa.Text()))
    op.add_column(
        "rule_generations", sa.Column("skills_config_hash", sa.LargeBinary())
    )


def downgrade() -> None:
    op.drop_column("rule_generations", "skills_config_hash")
    op.drop_column("rule_generations", "repo_commit_sha")
    op.drop_column("rule_generations", "head_checkpoint_id")

    op.drop_column("ai_analyses", "head_checkpoint_id")
