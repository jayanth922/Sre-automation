"""Keep the reliability advice a cluster's owner paid for.

The Trends page asked a model for advice and showed it once: nothing stored it,
so a reload lost it and reading it again meant paying again.

Revision ID: a4b5c6d7e8f9
Revises: f3a4b5c6d7e8
Create Date: 2026-12-22 00:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a4b5c6d7e8f9"
down_revision: Union[str, None] = "f3a4b5c6d7e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("clusters", sa.Column("advice", sa.Text(), nullable=True))
    op.add_column("clusters", sa.Column("advice_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("clusters", "advice_at")
    op.drop_column("clusters", "advice")
