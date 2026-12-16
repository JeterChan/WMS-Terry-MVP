"""movements: a movement can be reversed once only

Revision ID: 0004
Revises: 0003
"""
from alembic import op


revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index('uq_movements_reverses_id', 'movements', ['reverses_id'], unique=True)


def downgrade() -> None:
    op.drop_index('uq_movements_reverses_id', table_name='movements')
