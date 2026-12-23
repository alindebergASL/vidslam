"""Studio folders: named folders for Studio results, one per result

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-23 21:00:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '0013'
down_revision: Union[str, Sequence[str], None] = '0012'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_FK = 'fk_asset_generation_jobs_folder_id'
_IX = 'ix_asset_generation_jobs_folder_id'


def upgrade() -> None:
    """Upgrade schema."""
    insp = sa.inspect(op.get_bind())
    if 'studio_folders' not in insp.get_table_names():
        op.create_table(
            'studio_folders',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('name', sa.String(length=60), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint('id'),
        )
    if 'folder_id' not in {c["name"] for c in insp.get_columns('asset_generation_jobs')}:
        with op.batch_alter_table('asset_generation_jobs') as batch:
            batch.add_column(sa.Column('folder_id', sa.Integer(), nullable=True))
            batch.create_foreign_key(_FK, 'studio_folders', ['folder_id'], ['id'], ondelete='SET NULL')
            batch.create_index(_IX, ['folder_id'])


def downgrade() -> None:
    """Downgrade schema (the folders are lost, not the results in them)."""
    with op.batch_alter_table('asset_generation_jobs') as batch:
        batch.drop_index(_IX)
        batch.drop_constraint(_FK, type_='foreignkey')
        batch.drop_column('folder_id')
    op.drop_table('studio_folders')
