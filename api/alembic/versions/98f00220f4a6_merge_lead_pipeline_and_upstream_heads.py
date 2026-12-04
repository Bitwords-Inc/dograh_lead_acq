"""merge lead pipeline and upstream heads

Revision ID: 98f00220f4a6
Revises: b8c4e2a7d913, eac3f1de7658
Create Date: 2026-12-03 17:27:44.861253

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '98f00220f4a6'
down_revision: Union[str, None] = ('b8c4e2a7d913', 'eac3f1de7658')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
