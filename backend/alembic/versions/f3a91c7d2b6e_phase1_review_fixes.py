"""phase 1 review fixes: checkout reference, checkout marker, trusted devices

Revision ID: f3a91c7d2b6e
Revises: b7c3d9e1f2a4
Create Date: 2026-12-18

Purely additive:
  - pending_signups.checkout_reference_hash (nullable, unique index) —
    stable per-signup Paddle association reference (H1).
  - pending_signups.checkout_started_at (nullable) — cleanup never deletes
    a signup that entered checkout (H2).
  - trusted_devices — device cookies so failed-login limits cannot lock an
    owner out of their own account (M1).
No existing column, table, constraint or index is altered or dropped.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f3a91c7d2b6e'
down_revision: Union[str, Sequence[str], None] = 'b7c3d9e1f2a4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('pending_signups', schema=None) as batch_op:
        batch_op.add_column(sa.Column('checkout_reference_hash', sa.String(), nullable=True))
        batch_op.add_column(sa.Column('checkout_started_at', sa.DateTime(), nullable=True))
        batch_op.create_index(batch_op.f('ix_pending_signups_checkout_reference_hash'), ['checkout_reference_hash'], unique=True)

    op.create_table('trusted_devices',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('admin_user_id', sa.Integer(), nullable=False),
    sa.Column('device_hash', sa.String(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.Column('last_used_at', sa.DateTime(), nullable=True),
    sa.Column('expires_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['admin_user_id'], ['admin_users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('trusted_devices', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_trusted_devices_admin_user_id'), ['admin_user_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_trusted_devices_device_hash'), ['device_hash'], unique=True)
        batch_op.create_index(batch_op.f('ix_trusted_devices_id'), ['id'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('trusted_devices', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_trusted_devices_id'))
        batch_op.drop_index(batch_op.f('ix_trusted_devices_device_hash'))
        batch_op.drop_index(batch_op.f('ix_trusted_devices_admin_user_id'))
    op.drop_table('trusted_devices')

    with op.batch_alter_table('pending_signups', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_pending_signups_checkout_reference_hash'))
        batch_op.drop_column('checkout_started_at')
        batch_op.drop_column('checkout_reference_hash')
