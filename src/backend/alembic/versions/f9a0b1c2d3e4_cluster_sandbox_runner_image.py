"""Save the image a code fix is tested in on the cluster.

It was only ever read from the worker's environment, which nothing set, so no
code fix could reach its test. It belongs to the project being fixed, like the
repository next to it.

Revision ID: f9a0b1c2d3e4
Revises: e8f9a0b1c2d3
Create Date: 2026-12-27 00:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f9a0b1c2d3e4"
down_revision: Union[str, None] = "e8f9a0b1c2d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("clusters", sa.Column("sandbox_runner_image", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("clusters", "sandbox_runner_image")
