"""inventory management

Revision ID: a6c4e8f2d0b3
Revises: f5b9d3a7c1e2
Create Date: 2026-12-23

Purely additive (Receptionist Task 14):
  - inventory_items (stock per ingredient/product; quantities stored as
    whole millionths of the item's unit),
  - stock_movements (append-only stock history; unique per order + item +
    type so an order is deducted at most once; at most one reversal per
    movement),
  - recipe_ingredients (optional staff-entered recipe per menu item),
  - order_stock_deductions (one row per deducted order — idempotency key),
  - menu_items.availability (not null, server default 'available', so
    every existing menu item keeps behaving exactly as before).
No existing column, constraint, index or row is altered or dropped;
downgrade removes exactly these four tables and the one column.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a6c4e8f2d0b3'
down_revision: Union[str, Sequence[str], None] = 'f5b9d3a7c1e2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('inventory_items',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('restaurant_id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('category', sa.String(length=100), nullable=False),
    sa.Column('sku', sa.String(length=64), nullable=True),
    sa.Column('unit', sa.String(length=10), nullable=False),
    sa.Column('quantity_micro', sa.BigInteger(), server_default='0', nullable=False),
    sa.Column('min_threshold_micro', sa.BigInteger(), server_default='0', nullable=False),
    sa.Column('max_threshold_micro', sa.BigInteger(), nullable=True),
    sa.Column('cost_per_unit', sa.Float(), nullable=True),
    sa.Column('supplier_name', sa.String(length=200), nullable=True),
    sa.Column('supplier_contact', sa.String(length=320), nullable=True),
    sa.Column('is_active', sa.Boolean(), server_default=sa.true(), nullable=False),
    sa.Column('alert_level', sa.String(length=10), nullable=True),
    sa.Column('version', sa.Integer(), server_default='1', nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['restaurant_id'], ['restaurants.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('inventory_items', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_inventory_items_id'), ['id'], unique=False)
        batch_op.create_index('ix_inventory_items_restaurant_active', ['restaurant_id', 'is_active'], unique=False)
        batch_op.create_index(batch_op.f('ix_inventory_items_restaurant_id'), ['restaurant_id'], unique=False)
        batch_op.create_index('uq_inventory_items_restaurant_sku', ['restaurant_id', 'sku'], unique=True, sqlite_where=sa.text('sku IS NOT NULL'), postgresql_where=sa.text('sku IS NOT NULL'))

    op.create_table('recipe_ingredients',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('restaurant_id', sa.Integer(), nullable=False),
    sa.Column('menu_item_id', sa.Integer(), nullable=False),
    sa.Column('inventory_item_id', sa.Integer(), nullable=False),
    sa.Column('quantity_micro', sa.BigInteger(), nullable=False),
    sa.Column('entered_quantity', sa.String(length=40), nullable=False),
    sa.Column('entered_unit', sa.String(length=10), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['inventory_item_id'], ['inventory_items.id'], ),
    sa.ForeignKeyConstraint(['menu_item_id'], ['menu_items.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['restaurant_id'], ['restaurants.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('menu_item_id', 'inventory_item_id', name='uq_recipe_menu_item_ingredient')
    )
    with op.batch_alter_table('recipe_ingredients', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_recipe_ingredients_id'), ['id'], unique=False)
        batch_op.create_index(batch_op.f('ix_recipe_ingredients_inventory_item_id'), ['inventory_item_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_recipe_ingredients_menu_item_id'), ['menu_item_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_recipe_ingredients_restaurant_id'), ['restaurant_id'], unique=False)

    op.create_table('order_stock_deductions',
    sa.Column('order_id', sa.Integer(), nullable=False),
    sa.Column('restaurant_id', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('unmapped_items', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('restored_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id'], ),
    sa.ForeignKeyConstraint(['restaurant_id'], ['restaurants.id'], ),
    sa.PrimaryKeyConstraint('order_id')
    )
    with op.batch_alter_table('order_stock_deductions', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_order_stock_deductions_restaurant_id'), ['restaurant_id'], unique=False)

    op.create_table('stock_movements',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('restaurant_id', sa.Integer(), nullable=False),
    sa.Column('inventory_item_id', sa.Integer(), nullable=False),
    sa.Column('movement_type', sa.String(length=20), nullable=False),
    sa.Column('quantity_delta_micro', sa.BigInteger(), nullable=False),
    sa.Column('entered_quantity', sa.String(length=40), nullable=False),
    sa.Column('entered_unit', sa.String(length=10), nullable=False),
    sa.Column('balance_after_micro', sa.BigInteger(), nullable=False),
    sa.Column('reason', sa.String(length=500), nullable=True),
    sa.Column('order_id', sa.Integer(), nullable=True),
    sa.Column('purchase_reference', sa.String(length=100), nullable=True),
    sa.Column('reverses_movement_id', sa.Integer(), nullable=True),
    sa.Column('actor_type', sa.String(length=30), nullable=False),
    sa.Column('actor_admin_user_id', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['actor_admin_user_id'], ['admin_users.id'], ),
    sa.ForeignKeyConstraint(['inventory_item_id'], ['inventory_items.id'], ),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id'], ),
    sa.ForeignKeyConstraint(['restaurant_id'], ['restaurants.id'], ),
    sa.ForeignKeyConstraint(['reverses_movement_id'], ['stock_movements.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('order_id', 'inventory_item_id', 'movement_type', name='uq_stock_movements_order_item_type'),
    sa.UniqueConstraint('reverses_movement_id', name='uq_stock_movements_reverses')
    )
    with op.batch_alter_table('stock_movements', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_stock_movements_id'), ['id'], unique=False)
        batch_op.create_index(batch_op.f('ix_stock_movements_inventory_item_id'), ['inventory_item_id'], unique=False)
        batch_op.create_index('ix_stock_movements_restaurant_created', ['restaurant_id', 'created_at'], unique=False)

    with op.batch_alter_table('menu_items', schema=None) as batch_op:
        batch_op.add_column(sa.Column('availability', sa.String(length=20), server_default='available', nullable=False))



def downgrade() -> None:
    with op.batch_alter_table('menu_items', schema=None) as batch_op:
        batch_op.drop_column('availability')

    with op.batch_alter_table('stock_movements', schema=None) as batch_op:
        batch_op.drop_index('ix_stock_movements_restaurant_created')
        batch_op.drop_index(batch_op.f('ix_stock_movements_inventory_item_id'))
        batch_op.drop_index(batch_op.f('ix_stock_movements_id'))

    op.drop_table('stock_movements')
    with op.batch_alter_table('order_stock_deductions', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_order_stock_deductions_restaurant_id'))

    op.drop_table('order_stock_deductions')
    with op.batch_alter_table('recipe_ingredients', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_recipe_ingredients_restaurant_id'))
        batch_op.drop_index(batch_op.f('ix_recipe_ingredients_menu_item_id'))
        batch_op.drop_index(batch_op.f('ix_recipe_ingredients_inventory_item_id'))
        batch_op.drop_index(batch_op.f('ix_recipe_ingredients_id'))

    op.drop_table('recipe_ingredients')
    with op.batch_alter_table('inventory_items', schema=None) as batch_op:
        batch_op.drop_index('uq_inventory_items_restaurant_sku', sqlite_where=sa.text('sku IS NOT NULL'), postgresql_where=sa.text('sku IS NOT NULL'))
        batch_op.drop_index(batch_op.f('ix_inventory_items_restaurant_id'))
        batch_op.drop_index('ix_inventory_items_restaurant_active')
        batch_op.drop_index(batch_op.f('ix_inventory_items_id'))

    op.drop_table('inventory_items')
