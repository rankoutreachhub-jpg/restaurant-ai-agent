"""platform admin mfa

Revision ID: b8e2d4f6a0c1
Revises: a6c4e8f2d0b3
Create Date: 2026-12-24

Purely additive (Receptionist Task 19): admin_mfa (one encrypted TOTP
authenticator per admin user), admin_mfa_recovery_codes (single-use codes,
sha256 hashes only) and admin_sessions.mfa_verified_at (nullable). Existing
rows are untouched; a platform admin simply enrolls at their next sign-in.
Downgrade removes exactly these.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b8e2d4f6a0c1'
down_revision: Union[str, Sequence[str], None] = 'a6c4e8f2d0b3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('admin_mfa',
    sa.Column('admin_user_id', sa.Integer(), nullable=False),
    sa.Column('secret_ciphertext', sa.String(length=500), nullable=False),
    sa.Column('enabled_at', sa.DateTime(), nullable=True),
    sa.Column('last_used_step', sa.BigInteger(), nullable=True),
    sa.Column('failed_attempts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('locked_until', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['admin_user_id'], ['admin_users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('admin_user_id')
    )
    op.create_table('admin_mfa_recovery_codes',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('admin_user_id', sa.Integer(), nullable=False),
    sa.Column('code_hash', sa.String(length=64), nullable=False),
    sa.Column('used_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['admin_user_id'], ['admin_users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('admin_user_id', 'code_hash', name='uq_admin_mfa_recovery_user_code')
    )
    with op.batch_alter_table('admin_mfa_recovery_codes', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_admin_mfa_recovery_codes_admin_user_id'), ['admin_user_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_admin_mfa_recovery_codes_id'), ['id'], unique=False)

    with op.batch_alter_table('admin_sessions', schema=None) as batch_op:
        batch_op.add_column(sa.Column('mfa_verified_at', sa.DateTime(), nullable=True))



def downgrade() -> None:
    with op.batch_alter_table('admin_sessions', schema=None) as batch_op:
        batch_op.drop_column('mfa_verified_at')

    with op.batch_alter_table('admin_mfa_recovery_codes', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_admin_mfa_recovery_codes_id'))
        batch_op.drop_index(batch_op.f('ix_admin_mfa_recovery_codes_admin_user_id'))

    op.drop_table('admin_mfa_recovery_codes')
    op.drop_table('admin_mfa')
