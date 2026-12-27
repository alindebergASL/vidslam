"""Studio: a name for a result, and a bin

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-28 09:00:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '0017'
down_revision: Union[str, Sequence[str], None] = '0016'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns('asset_generation_jobs')}
    if 'binned_at' in have:
        return
    with op.batch_alter_table('asset_generation_jobs') as batch:
        batch.add_column(sa.Column('name', sa.String(length=80), nullable=False, server_default=''))
        batch.add_column(sa.Column('binned_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    """Downgrade schema (names are lost, and what is in the bin is back
    among the other results)."""
    with op.batch_alter_table('asset_generation_jobs') as batch:
        batch.drop_column('binned_at')
        batch.drop_column('name')
