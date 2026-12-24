"""Story videos: a project can be the video of a Sound Studio story

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-24 06:30:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '0015'
down_revision: Union[str, Sequence[str], None] = '0014'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns('video_projects')}
    if 'story_id' in have:
        return
    with op.batch_alter_table('video_projects') as batch:
        batch.add_column(sa.Column('story_id', sa.Integer(), nullable=True))
        batch.add_column(sa.Column('story_config_json', sa.JSON(), nullable=True))
        batch.create_foreign_key('fk_video_projects_story_id', 'sound_stories', ['story_id'], ['id'],
                                 ondelete='SET NULL')
        batch.create_unique_constraint('uq_video_projects_story_id', ['story_id'])


def downgrade() -> None:
    """Downgrade schema (which story a video is of is lost, not the video)."""
    with op.batch_alter_table('video_projects') as batch:
        batch.drop_constraint('uq_video_projects_story_id', type_='unique')
        batch.drop_constraint('fk_video_projects_story_id', type_='foreignkey')
        batch.drop_column('story_config_json')
        batch.drop_column('story_id')
