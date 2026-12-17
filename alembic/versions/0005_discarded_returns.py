"""returns: a discarded draft no longer counts as the loan's one return

Revision ID: 0005
Revises: 0004
"""
import sqlalchemy as sa
from alembic import op


revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index('uq_documents_loan_id', table_name='documents')
    live = sa.text("status != 'discarded'")
    op.create_index(
        'uq_documents_loan_id', 'documents', ['loan_id'], unique=True, sqlite_where=live, postgresql_where=live
    )


def downgrade() -> None:
    # Fails if a loan has both a discarded and a live return: the old index cannot hold them.
    op.drop_index('uq_documents_loan_id', table_name='documents')
    op.create_index('uq_documents_loan_id', 'documents', ['loan_id'], unique=True)
