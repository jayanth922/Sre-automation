"""Keep each cluster's Kubernetes CA certificate.

Reads and writes now connect to the API server saved on the cluster. Most
clusters sign that server's certificate with their own CA, which has to be
saved for the connection to be verified.

Revision ID: c6d7e8f9a0b1
Revises: b5c6d7e8f9a0
Create Date: 2026-12-23 00:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c6d7e8f9a0b1"
down_revision: Union[str, None] = "b5c6d7e8f9a0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("clusters", sa.Column("k8s_ca_cert", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("clusters", "k8s_ca_cert")
