"""merge independent customer and technician skill migration heads

Revision ID: f10a54c59d88
Revises: d4b8e7a19c52, e7a91c4d62b8
Create Date: 2026-11-19 13:38:56.669532

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f10a54c59d88'
down_revision: Union[str, Sequence[str], None] = ('d4b8e7a19c52', 'e7a91c4d62b8')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
