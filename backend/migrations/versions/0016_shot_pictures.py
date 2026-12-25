"""Shot pictures: a storyboard shot's clip can start from a still picture

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-25 09:00:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '0016'
down_revision: Union[str, Sequence[str], None] = '0015'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns('video_shots')}
    if 'first_frame_job_id' in have:
        return
    with op.batch_alter_table('video_shots') as batch:
        batch.add_column(sa.Column('first_frame_job_id', sa.Integer(), nullable=True))
        batch.add_column(sa.Column('first_frame_asset_id', sa.Integer(), nullable=True))
        batch.add_column(sa.Column('picture_job_ids_json', sa.JSON(), nullable=True))


def downgrade() -> None:
    """Downgrade schema (which picture a shot starts from is lost; the
    pictures stay in the Studio)."""
    with op.batch_alter_table('video_shots') as batch:
        batch.drop_column('picture_job_ids_json')
        batch.drop_column('first_frame_asset_id')
        batch.drop_column('first_frame_job_id')
