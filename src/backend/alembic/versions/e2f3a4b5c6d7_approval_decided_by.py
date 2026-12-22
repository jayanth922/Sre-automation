"""Record who decided an approval request: a person or the benchmark harness.

The harness approves through the same admin route a person uses, so the row
named only the account. A trial's own record said `harness_approved`, but the
approval row an operator reads said a person had approved. New decisions write
`human` or `harness`; rows decided before this migration stay NULL, which the
API and dashboard report as "not recorded", not as either.

Revision ID: e2f3a4b5c6d7
Revises: d0e1f2a3b4c5
Create Date: 2026-12-21 00:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e2f3a4b5c6d7"
down_revision: Union[str, None] = "d0e1f2a3b4c5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "approval_requests",
        sa.Column("decided_by", sa.String(length=20), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("approval_requests", "decided_by")
