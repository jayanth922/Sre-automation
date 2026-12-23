"""Let an admin connect Slack from the console, replies included.

Only the bot token was stored. The app-level token the bot needs to hear a
reply was a host variable nobody had set, so incidents could be posted to Slack
and never approved there.

Revision ID: b5c6d7e8f9a0
Revises: a4b5c6d7e8f9
Create Date: 2026-12-23 00:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b5c6d7e8f9a0"
down_revision: Union[str, None] = "a4b5c6d7e8f9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("organizations", sa.Column("slack_app_token", sa.Text(), nullable=True))
    op.add_column("organizations", sa.Column("slack_channel", sa.String(length=80), nullable=True))


def downgrade() -> None:
    op.drop_column("organizations", "slack_channel")
    op.drop_column("organizations", "slack_app_token")
