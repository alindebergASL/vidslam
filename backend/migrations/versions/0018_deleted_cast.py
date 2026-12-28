"""Recently deleted characters and scenes, to put back for a while

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-28 21:00:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '0018'
down_revision: Union[str, Sequence[str], None] = '0017'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    if 'deleted_cast' in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        'deleted_cast',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(length=20), nullable=False),
        sa.Column('ref_id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=120), nullable=False),
        sa.Column('data_json', sa.JSON(), nullable=False),
        sa.Column('deleted_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_deleted_cast_deleted_at', 'deleted_cast', ['deleted_at'])


def downgrade() -> None:
    """Downgrade schema (what was recently deleted can't be put back, and
    its picture files stay on disk)."""
    op.drop_index('ix_deleted_cast_deleted_at', table_name='deleted_cast')
    op.drop_table('deleted_cast')
