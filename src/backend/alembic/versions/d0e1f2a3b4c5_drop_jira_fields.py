"""Drop the Jira ticketing fields: Slack is the only incident channel.

Removes the per-cluster Jira credentials (including the encrypted API token)
and the per-incident issue key that db94419c24dc added. Downgrade restores the
empty columns only; the dropped values, a stored credential among them, are
not kept anywhere.

Revision ID: d0e1f2a3b4c5
Revises: b8c9d0e1f2a3
Create Date: 2026-12-21 00:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d0e1f2a3b4c5"
down_revision: Union[str, None] = "b8c9d0e1f2a3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_column("incidents", "jira_issue_key")
    op.drop_column("clusters", "jira_project_key")
    op.drop_column("clusters", "jira_api_token")
    op.drop_column("clusters", "jira_email")
    op.drop_column("clusters", "jira_url")


def downgrade() -> None:
    op.add_column("clusters", sa.Column("jira_url", sa.String(), nullable=True))
    op.add_column("clusters", sa.Column("jira_email", sa.String(), nullable=True))
    op.add_column("clusters", sa.Column("jira_api_token", sa.String(), nullable=True))
    op.add_column("clusters", sa.Column("jira_project_key", sa.String(), nullable=True))
    op.add_column("incidents", sa.Column("jira_issue_key", sa.String(length=32), nullable=True))
