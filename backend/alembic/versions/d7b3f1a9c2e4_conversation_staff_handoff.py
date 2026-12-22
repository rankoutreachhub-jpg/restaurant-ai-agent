"""conversation staff handoff state

Revision ID: d7b3f1a9c2e4
Revises: c4e8a2d6b1f9
Create Date: 2026-12-22

Purely additive (AI Receptionist Task 4 — human staff handoff), all on
`conversations`:
  - needs_attention (boolean, not null, server default false) — an open
    handoff the restaurant's staff have not resolved yet. Existing rows
    get false.
  - handoff_count (integer, not null, server default 0) — how many
    handoffs this conversation has had; part of each notification's
    Idempotency-Key.
  - handoff_reason, handoff_summary, handoff_requested_at,
    handoff_email_status, handoff_email_at, handoff_resolved_at
    (all nullable).
  - index ix_conversations_restaurant_needs_attention
    (restaurant_id, needs_attention) for the staff "needs attention" list.
No existing column, table, constraint or index is altered or dropped.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd7b3f1a9c2e4'
down_revision: Union[str, Sequence[str], None] = 'c4e8a2d6b1f9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('conversations', schema=None) as batch_op:
        batch_op.add_column(sa.Column('needs_attention', sa.Boolean(), nullable=False, server_default=sa.false()))
        batch_op.add_column(sa.Column('handoff_count', sa.Integer(), nullable=False, server_default='0'))
        batch_op.add_column(sa.Column('handoff_reason', sa.String(length=40), nullable=True))
        batch_op.add_column(sa.Column('handoff_summary', sa.String(length=500), nullable=True))
        batch_op.add_column(sa.Column('handoff_requested_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('handoff_email_status', sa.String(length=40), nullable=True))
        batch_op.add_column(sa.Column('handoff_email_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('handoff_resolved_at', sa.DateTime(), nullable=True))
        batch_op.create_index(
            'ix_conversations_restaurant_needs_attention', ['restaurant_id', 'needs_attention'], unique=False
        )


def downgrade() -> None:
    with op.batch_alter_table('conversations', schema=None) as batch_op:
        batch_op.drop_index('ix_conversations_restaurant_needs_attention')
        batch_op.drop_column('handoff_resolved_at')
        batch_op.drop_column('handoff_email_at')
        batch_op.drop_column('handoff_email_status')
        batch_op.drop_column('handoff_requested_at')
        batch_op.drop_column('handoff_summary')
        batch_op.drop_column('handoff_reason')
        batch_op.drop_column('handoff_count')
        batch_op.drop_column('needs_attention')
