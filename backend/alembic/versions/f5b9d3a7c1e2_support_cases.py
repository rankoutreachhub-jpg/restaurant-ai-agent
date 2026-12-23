"""customer support cases

Revision ID: f5b9d3a7c1e2
Revises: e4a8c2f6b9d1
Create Date: 2026-12-23

Purely additive (Receptionist Task 13): three new tables —
  - support_cases (one row per customer support case; a partial unique
    index allows at most one unresolved case per conversation),
  - support_case_messages (customer messages, staff replies with delivery
    status, internal notes),
  - support_case_events (status / assignment / priority history).
No existing table, column, constraint, index or row is altered or dropped;
downgrade removes exactly these three tables.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f5b9d3a7c1e2'
down_revision: Union[str, Sequence[str], None] = 'e4a8c2f6b9d1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OPEN = "status NOT IN ('resolved', 'closed')"


def upgrade() -> None:
    op.create_table(
        'support_cases',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('restaurant_id', sa.Integer(), nullable=False),
        sa.Column('conversation_id', sa.Integer(), nullable=True),
        sa.Column('channel', sa.String(length=20), nullable=False),
        sa.Column('customer_name', sa.String(length=200), nullable=True),
        sa.Column('customer_phone', sa.String(length=40), nullable=True),
        sa.Column('customer_email', sa.String(length=320), nullable=True),
        sa.Column('subject', sa.String(length=500), nullable=False),
        sa.Column('category', sa.String(length=40), nullable=False),
        sa.Column('priority', sa.String(length=10), nullable=False),
        sa.Column('status', sa.String(length=30), nullable=False),
        sa.Column('assigned_admin_user_id', sa.Integer(), nullable=True),
        sa.Column('initial_message', sa.Text(), nullable=True),
        sa.Column('version', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.Column('resolved_at', sa.DateTime(), nullable=True),
        sa.Column('closed_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['assigned_admin_user_id'], ['admin_users.id']),
        sa.ForeignKeyConstraint(['conversation_id'], ['conversations.id']),
        sa.ForeignKeyConstraint(['restaurant_id'], ['restaurants.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_support_cases_id'), 'support_cases', ['id'], unique=False)
    op.create_index(op.f('ix_support_cases_restaurant_id'), 'support_cases', ['restaurant_id'], unique=False)
    op.create_index('ix_support_cases_restaurant_status_updated', 'support_cases',
                    ['restaurant_id', 'status', 'updated_at'], unique=False)
    op.create_index('uq_support_cases_open_conversation', 'support_cases', ['conversation_id'], unique=True,
                    sqlite_where=sa.text(OPEN), postgresql_where=sa.text(OPEN))

    op.create_table(
        'support_case_messages',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('case_id', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(length=20), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('author_admin_user_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('delivery_status', sa.String(length=30), nullable=True),
        sa.Column('delivery_channel', sa.String(length=20), nullable=True),
        sa.Column('delivered_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['author_admin_user_id'], ['admin_users.id']),
        sa.ForeignKeyConstraint(['case_id'], ['support_cases.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_support_case_messages_id'), 'support_case_messages', ['id'], unique=False)
    op.create_index(op.f('ix_support_case_messages_case_id'), 'support_case_messages', ['case_id'], unique=False)

    op.create_table(
        'support_case_events',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('case_id', sa.Integer(), nullable=False),
        sa.Column('event_type', sa.String(length=20), nullable=False),
        sa.Column('from_value', sa.String(length=60), nullable=True),
        sa.Column('to_value', sa.String(length=60), nullable=True),
        sa.Column('actor_type', sa.String(length=30), nullable=False),
        sa.Column('actor_admin_user_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['case_id'], ['support_cases.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_support_case_events_id'), 'support_case_events', ['id'], unique=False)
    op.create_index(op.f('ix_support_case_events_case_id'), 'support_case_events', ['case_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_support_case_events_case_id'), table_name='support_case_events')
    op.drop_index(op.f('ix_support_case_events_id'), table_name='support_case_events')
    op.drop_table('support_case_events')
    op.drop_index(op.f('ix_support_case_messages_case_id'), table_name='support_case_messages')
    op.drop_index(op.f('ix_support_case_messages_id'), table_name='support_case_messages')
    op.drop_table('support_case_messages')
    op.drop_index('uq_support_cases_open_conversation', table_name='support_cases',
                  sqlite_where=sa.text(OPEN), postgresql_where=sa.text(OPEN))
    op.drop_index('ix_support_cases_restaurant_status_updated', table_name='support_cases')
    op.drop_index(op.f('ix_support_cases_restaurant_id'), table_name='support_cases')
    op.drop_index(op.f('ix_support_cases_id'), table_name='support_cases')
    op.drop_table('support_cases')
