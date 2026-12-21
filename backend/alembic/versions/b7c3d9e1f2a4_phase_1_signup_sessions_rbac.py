"""phase 1 signup, sessions, rbac foundation

Revision ID: b7c3d9e1f2a4
Revises: e939329b9fc1
Create Date: 2026-12-17 12:02:14.274903

Purely additive (Jantar AI Phase 1 — platform foundation & security):

  - admin_sessions: database-backed, individually revocable login
    sessions (app/sessions.py). Only sha256(session secret) is stored.
  - pending_signups: self-service signup bookkeeping + the activation
    email's transactional outbox state (app/account_provisioning.py).
    Only token hashes are stored.
  - uq_pending_signups_unverified_owner_email: a PARTIAL unique index —
    at most one unverified signup attempt per email — closing the
    concurrent-duplicate-signup race. Declared per-dialect
    (postgresql_where / sqlite_where) because production is PostgreSQL
    and the test suite / local dev is SQLite; both support partial
    indexes natively.
  - admin_users.email / password_hash / password_updated_at /
    platform_role: nullable, so every existing (key-only) admin row is
    untouched — no backfill.
  - password_reset_tokens: single-use, expiring reset tokens (hash only).
  - audit_events: append-only audit trail (app/audit.py). No foreign
    keys by design, so audit history outlives the rows it describes.
  - admin_restaurant_access.role: NOT NULL with server_default 'owner'.
    The server default is what lets this be added to a table that
    already has rows without a separate backfill step; every existing
    grant was created by a superadmin as a full restaurant admin, which
    is exactly what "owner" means in app/roles.py.

No existing column, table, constraint, or index is altered or dropped.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b7c3d9e1f2a4'
down_revision: Union[str, Sequence[str], None] = 'e939329b9fc1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_UNVERIFIED = sa.text("email_verified_at IS NULL")


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('admin_sessions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('session_id', sa.String(), nullable=False),
    sa.Column('session_secret_hash', sa.String(), nullable=False),
    sa.Column('admin_user_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.Column('expires_at', sa.DateTime(), nullable=False),
    sa.Column('revoked_at', sa.DateTime(), nullable=True),
    sa.Column('last_seen_at', sa.DateTime(), nullable=True),
    sa.Column('user_agent', sa.String(), nullable=True),
    sa.ForeignKeyConstraint(['admin_user_id'], ['admin_users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('admin_sessions', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_admin_sessions_admin_user_id'), ['admin_user_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_admin_sessions_id'), ['id'], unique=False)
        batch_op.create_index(batch_op.f('ix_admin_sessions_session_id'), ['session_id'], unique=True)

    op.create_table('pending_signups',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('restaurant_id', sa.Integer(), nullable=False),
    sa.Column('owner_email', sa.String(), nullable=False),
    sa.Column('email_verification_token_hash', sa.String(), nullable=False),
    sa.Column('email_verification_expires_at', sa.DateTime(), nullable=False),
    sa.Column('email_verified_at', sa.DateTime(), nullable=True),
    sa.Column('checkout_access_token_hash', sa.String(), nullable=True),
    sa.Column('checkout_access_expires_at', sa.DateTime(), nullable=True),
    sa.Column('activation_token_hash', sa.String(), nullable=True),
    sa.Column('activation_expires_at', sa.DateTime(), nullable=True),
    sa.Column('activated_at', sa.DateTime(), nullable=True),
    sa.Column('activation_status', sa.String(), nullable=False, server_default='not_needed'),
    sa.Column('activation_attempts', sa.Integer(), nullable=False, server_default='0'),
    sa.Column('activation_lease_token', sa.String(), nullable=True),
    sa.Column('activation_lease_expires_at', sa.DateTime(), nullable=True),
    sa.Column('next_attempt_at', sa.DateTime(), nullable=True),
    sa.Column('activation_last_attempted_at', sa.DateTime(), nullable=True),
    sa.Column('activation_queued_at', sa.DateTime(), nullable=True),
    sa.Column('activation_first_attempted_at', sa.DateTime(), nullable=True),
    sa.Column('activation_outcome_uncertain', sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column('activation_last_error', sa.String(), nullable=True),
    sa.Column('activation_event_id', sa.String(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['restaurant_id'], ['restaurants.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('pending_signups', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_pending_signups_activation_token_hash'), ['activation_token_hash'], unique=False)
        batch_op.create_index(batch_op.f('ix_pending_signups_checkout_access_token_hash'), ['checkout_access_token_hash'], unique=False)
        batch_op.create_index(batch_op.f('ix_pending_signups_email_verification_token_hash'), ['email_verification_token_hash'], unique=False)
        batch_op.create_index(batch_op.f('ix_pending_signups_id'), ['id'], unique=False)
        batch_op.create_index(batch_op.f('ix_pending_signups_owner_email'), ['owner_email'], unique=False)
        batch_op.create_index(batch_op.f('ix_pending_signups_restaurant_id'), ['restaurant_id'], unique=True)

    op.create_index(
        'uq_pending_signups_unverified_owner_email',
        'pending_signups',
        ['owner_email'],
        unique=True,
        postgresql_where=_UNVERIFIED,
        sqlite_where=_UNVERIFIED,
    )

    with op.batch_alter_table('admin_restaurant_access', schema=None) as batch_op:
        batch_op.add_column(sa.Column('role', sa.String(), nullable=False, server_default='owner'))

    with op.batch_alter_table('admin_users', schema=None) as batch_op:
        batch_op.add_column(sa.Column('email', sa.String(), nullable=True))
        batch_op.add_column(sa.Column('password_hash', sa.String(), nullable=True))
        batch_op.add_column(sa.Column('password_updated_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('platform_role', sa.String(), nullable=True))
        batch_op.create_index(batch_op.f('ix_admin_users_email'), ['email'], unique=True)

    op.create_table('password_reset_tokens',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('admin_user_id', sa.Integer(), nullable=False),
    sa.Column('token_hash', sa.String(), nullable=False),
    sa.Column('expires_at', sa.DateTime(), nullable=False),
    sa.Column('consumed_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['admin_user_id'], ['admin_users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('password_reset_tokens', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_password_reset_tokens_admin_user_id'), ['admin_user_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_password_reset_tokens_id'), ['id'], unique=False)
        batch_op.create_index(batch_op.f('ix_password_reset_tokens_token_hash'), ['token_hash'], unique=True)

    op.create_table('audit_events',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('action', sa.String(), nullable=False),
    sa.Column('actor_type', sa.String(), nullable=False),
    sa.Column('actor_admin_user_id', sa.Integer(), nullable=True),
    sa.Column('restaurant_id', sa.Integer(), nullable=True),
    sa.Column('details', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('audit_events', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_audit_events_action'), ['action'], unique=False)
        batch_op.create_index(batch_op.f('ix_audit_events_actor_admin_user_id'), ['actor_admin_user_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_audit_events_created_at'), ['created_at'], unique=False)
        batch_op.create_index(batch_op.f('ix_audit_events_id'), ['id'], unique=False)
        batch_op.create_index('ix_audit_events_restaurant_id_created_at', ['restaurant_id', 'created_at'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('audit_events', schema=None) as batch_op:
        batch_op.drop_index('ix_audit_events_restaurant_id_created_at')
        batch_op.drop_index(batch_op.f('ix_audit_events_id'))
        batch_op.drop_index(batch_op.f('ix_audit_events_created_at'))
        batch_op.drop_index(batch_op.f('ix_audit_events_actor_admin_user_id'))
        batch_op.drop_index(batch_op.f('ix_audit_events_action'))

    op.drop_table('audit_events')

    with op.batch_alter_table('password_reset_tokens', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_password_reset_tokens_token_hash'))
        batch_op.drop_index(batch_op.f('ix_password_reset_tokens_id'))
        batch_op.drop_index(batch_op.f('ix_password_reset_tokens_admin_user_id'))

    op.drop_table('password_reset_tokens')

    with op.batch_alter_table('admin_users', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_admin_users_email'))
        batch_op.drop_column('platform_role')
        batch_op.drop_column('password_updated_at')
        batch_op.drop_column('password_hash')
        batch_op.drop_column('email')

    with op.batch_alter_table('admin_restaurant_access', schema=None) as batch_op:
        batch_op.drop_column('role')

    op.drop_index('uq_pending_signups_unverified_owner_email', table_name='pending_signups')

    with op.batch_alter_table('pending_signups', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_pending_signups_restaurant_id'))
        batch_op.drop_index(batch_op.f('ix_pending_signups_owner_email'))
        batch_op.drop_index(batch_op.f('ix_pending_signups_id'))
        batch_op.drop_index(batch_op.f('ix_pending_signups_email_verification_token_hash'))
        batch_op.drop_index(batch_op.f('ix_pending_signups_checkout_access_token_hash'))
        batch_op.drop_index(batch_op.f('ix_pending_signups_activation_token_hash'))

    op.drop_table('pending_signups')
    with op.batch_alter_table('admin_sessions', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_admin_sessions_session_id'))
        batch_op.drop_index(batch_op.f('ix_admin_sessions_id'))
        batch_op.drop_index(batch_op.f('ix_admin_sessions_admin_user_id'))

    op.drop_table('admin_sessions')
