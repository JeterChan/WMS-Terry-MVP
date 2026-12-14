"""initial

Revision ID: 0001
Revises: 
"""
from alembic import op
import sqlalchemy as sa


revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    warehouses = op.create_table('warehouses',
    sa.Column('code', sa.String(), nullable=False),
    sa.Column('kind', sa.String(), nullable=False),
    sa.Column('paired_with', sa.String(), nullable=True),
    sa.ForeignKeyConstraint(['paired_with'], ['warehouses.code'], ),
    sa.PrimaryKeyConstraint('code')
    )
    op.create_table('items',
    sa.Column('code', sa.String(), nullable=False),
    sa.Column('name', sa.String(), nullable=False),
    sa.Column('spec', sa.String(), nullable=False),
    sa.Column('registered', sa.Boolean(), nullable=False),
    sa.PrimaryKeyConstraint('code')
    )
    op.create_table('users',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('username', sa.String(), nullable=False),
    sa.Column('display_name', sa.String(), nullable=False),
    sa.Column('password_hash', sa.String(), nullable=False),
    sa.Column('session_version', sa.Integer(), server_default='0', nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('username')
    )
    op.create_table('activity_log',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('method', sa.String(), nullable=False),
    sa.Column('path', sa.String(), nullable=False),
    sa.Column('status_code', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('documents',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(), nullable=False),
    sa.Column('number', sa.String(), nullable=False),
    sa.Column('status', sa.String(), nullable=False),
    sa.Column('from_wh', sa.String(), nullable=False),
    sa.Column('to_wh', sa.String(), nullable=False),
    sa.Column('tray_no', sa.String(), nullable=True),
    sa.Column('loan_id', sa.Integer(), nullable=True),
    sa.Column('pairing_overridden', sa.Boolean(), nullable=False),
    sa.Column('needs_physical_check', sa.Boolean(), nullable=False),
    sa.Column('physical_check_reason', sa.Text(), nullable=True),
    sa.Column('created_by', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('submitted_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ),
    sa.ForeignKeyConstraint(['from_wh'], ['warehouses.code'], ),
    sa.ForeignKeyConstraint(['loan_id'], ['documents.id'], ),
    sa.ForeignKeyConstraint(['to_wh'], ['warehouses.code'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('number')
    )
    op.create_table('feedback',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('screen', sa.String(), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('photo_key', sa.String(), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('gtin_bindings',
    sa.Column('gtin', sa.String(), nullable=False),
    sa.Column('item_code', sa.String(), nullable=False),
    sa.Column('bound_by', sa.Integer(), nullable=False),
    sa.Column('bound_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['bound_by'], ['users.id'], ),
    sa.ForeignKeyConstraint(['item_code'], ['items.code'], ),
    sa.PrimaryKeyConstraint('gtin'),
    sa.UniqueConstraint('item_code')
    )
    op.create_table('document_lines',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('document_id', sa.Integer(), nullable=False),
    sa.Column('item_code', sa.String(), nullable=False),
    sa.Column('lot', sa.String(), nullable=True),
    sa.Column('mfg_date', sa.Date(), nullable=True),
    sa.Column('exp_date', sa.Date(), nullable=True),
    sa.Column('qty', sa.Integer(), nullable=False),
    sa.Column('confirmed_qty', sa.Integer(), nullable=False),
    sa.Column('source', sa.String(), nullable=False),
    sa.Column('source_tray', sa.String(), nullable=True),
    sa.Column('removed', sa.Boolean(), nullable=False),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('used_qty', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['document_id'], ['documents.id'], ),
    sa.ForeignKeyConstraint(['item_code'], ['items.code'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('movements',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('document_id', sa.Integer(), nullable=True),
    sa.Column('item_code', sa.String(), nullable=False),
    sa.Column('lot', sa.String(), nullable=True),
    sa.Column('mfg_date', sa.Date(), nullable=True),
    sa.Column('exp_date', sa.Date(), nullable=True),
    sa.Column('qty', sa.Integer(), nullable=False),
    sa.Column('from_wh', sa.String(), nullable=False),
    sa.Column('from_tray', sa.String(), nullable=True),
    sa.Column('to_wh', sa.String(), nullable=False),
    sa.Column('to_tray', sa.String(), nullable=True),
    sa.Column('reverses_id', sa.Integer(), nullable=True),
    sa.Column('created_by', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ),
    sa.ForeignKeyConstraint(['document_id'], ['documents.id'], ),
    sa.ForeignKeyConstraint(['from_wh'], ['warehouses.code'], ),
    sa.ForeignKeyConstraint(['item_code'], ['items.code'], ),
    sa.ForeignKeyConstraint(['reverses_id'], ['movements.id'], ),
    sa.ForeignKeyConstraint(['to_wh'], ['warehouses.code'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('photos',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('document_id', sa.Integer(), nullable=False),
    sa.Column('key', sa.String(), nullable=False),
    sa.Column('uploaded_by', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['document_id'], ['documents.id'], ),
    sa.ForeignKeyConstraint(['uploaded_by'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )

    # Fixed warehouse list (7 physical + 2 virtual locations). Frozen copy:
    # a migration must not change when app.seed.WAREHOUSES changes later.
    # Paired company warehouses go first so the self-referencing FK holds.
    op.bulk_insert(warehouses, [
        {"code": "冠亞暫存倉", "kind": "company", "paired_with": None},
        {"code": "天誠寄存倉", "kind": "company", "paired_with": None},
        {"code": "林口長庚", "kind": "hospital", "paired_with": None},
        {"code": "台北長庚", "kind": "hospital", "paired_with": None},
        {"code": "基隆長庚", "kind": "hospital", "paired_with": None},
        {"code": "已使用", "kind": "consumed", "paired_with": None},
        {"code": "期初", "kind": "opening", "paired_with": None},
        {"code": "冠亞倉", "kind": "supplier", "paired_with": "冠亞暫存倉"},
        {"code": "天誠倉", "kind": "supplier", "paired_with": "天誠寄存倉"},
    ])


def downgrade() -> None:
    op.drop_table('photos')
    op.drop_table('movements')
    op.drop_table('document_lines')
    op.drop_table('gtin_bindings')
    op.drop_table('feedback')
    op.drop_table('documents')
    op.drop_table('activity_log')
    op.drop_table('warehouses')
    op.drop_table('users')
    op.drop_table('items')
