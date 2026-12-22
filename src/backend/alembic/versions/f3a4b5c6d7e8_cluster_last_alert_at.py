"""Keep the last alert's time apart from the last connectivity signal.

``last_heartbeat`` was only ever written by an Alertmanager delivery, so a quiet
cluster read as offline. The API now also asks each cluster's Prometheus every
few seconds and records the answer there. That would hide when Alertmanager last
called, which the settings page reports, so it gets its own column.

Revision ID: f3a4b5c6d7e8
Revises: e2f3a4b5c6d7
Create Date: 2026-12-22 00:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f3a4b5c6d7e8"
down_revision: Union[str, None] = "e2f3a4b5c6d7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "clusters",
        sa.Column("last_alert_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        "UPDATE clusters SET last_alert_at = last_heartbeat "
        "WHERE heartbeat_source = 'alertmanager'"
    )


def downgrade() -> None:
    op.drop_column("clusters", "last_alert_at")
