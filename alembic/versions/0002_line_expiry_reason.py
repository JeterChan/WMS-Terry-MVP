"""loan rules: reason an expiring piece was loaned

Revision ID: 0002
Revises: 0001
"""
from alembic import op
import sqlalchemy as sa


revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('document_lines') as batch:
        batch.add_column(sa.Column('expiry_reason', sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('document_lines') as batch:
        batch.drop_column('expiry_reason')
