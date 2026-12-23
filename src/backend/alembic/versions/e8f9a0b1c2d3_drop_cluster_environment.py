"""Drop the per-cluster environment label.

Any value but production relaxed the safety rules. Every cluster now gets the
production rules, so there is nothing left to choose.

Revision ID: e8f9a0b1c2d3
Revises: d7e8f9a0b1c2
Create Date: 2026-12-23 22:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e8f9a0b1c2d3"
down_revision: Union[str, None] = "d7e8f9a0b1c2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_column("clusters", "environment")


def downgrade() -> None:
    op.add_column("clusters", sa.Column("environment", sa.String(), nullable=True))
