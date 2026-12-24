"""Studio results: who each one is kept with (a label), apart from who it was made under

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-24 01:10:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '0014'
down_revision: Union[str, Sequence[str], None] = '0013'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = (('for_avatar_id', 'avatars', 'avatar'), ('for_ingredient_id', 'ingredients', 'ingredient'))


def upgrade() -> None:
    """Upgrade schema."""
    conn = op.get_bind()
    have = {c["name"] for c in sa.inspect(conn).get_columns('asset_generation_jobs')}
    if 'for_avatar_id' in have:
        return
    with op.batch_alter_table('asset_generation_jobs') as batch:
        for column, table, _kind in _COLUMNS:
            batch.add_column(sa.Column(column, sa.Integer(), nullable=True))
            batch.create_foreign_key(f'fk_asset_generation_jobs_{column}', table, [column], ['id'], ondelete='SET NULL')
    # Everyone starts where they were: with the character or scene the result
    # was made under, when that is still there; a result made for nobody,
    # with the one it was saved to since.
    for column, table, kind in _COLUMNS:
        conn.execute(sa.text(
            f"UPDATE asset_generation_jobs SET {column} = owner_id "
            f"WHERE owner_kind = '{kind}' AND owner_id IN (SELECT id FROM {table})"))
    for column, _table, kind in _COLUMNS:
        saved = f"SELECT min({kind}_id) FROM assets WHERE assets.generation_job_id = asset_generation_jobs.id"
        conn.execute(sa.text(
            f"UPDATE asset_generation_jobs SET {column} = ({saved}) "
            "WHERE owner_kind = 'none' AND for_avatar_id IS NULL AND for_ingredient_id IS NULL"))


def downgrade() -> None:
    """Downgrade schema (who results are kept with is lost, not the results)."""
    with op.batch_alter_table('asset_generation_jobs') as batch:
        for column, _table, _kind in _COLUMNS:
            batch.drop_constraint(f'fk_asset_generation_jobs_{column}', type_='foreignkey')
            batch.drop_column(column)
