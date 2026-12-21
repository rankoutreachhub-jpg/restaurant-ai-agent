"""activation email re-delivery counter

Revision ID: c4e8a2d6b1f9
Revises: f3a91c7d2b6e
Create Date: 2026-12-21

Purely additive (Hardening Batch 2, B2-4):
  - pending_signups.activation_delivery_seq (integer, not null, server
    default 0) — how many times the current activation link has been
    re-delivered by a manual resend. Existing rows get 0, which keeps every
    in-flight email's Idempotency-Key exactly as before.
No existing column, table, constraint or index is altered or dropped.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c4e8a2d6b1f9'
down_revision: Union[str, Sequence[str], None] = 'f3a91c7d2b6e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('pending_signups', schema=None) as batch_op:
        batch_op.add_column(sa.Column('activation_delivery_seq', sa.Integer(), nullable=False, server_default='0'))


def downgrade() -> None:
    with op.batch_alter_table('pending_signups', schema=None) as batch_op:
        batch_op.drop_column('activation_delivery_seq')
