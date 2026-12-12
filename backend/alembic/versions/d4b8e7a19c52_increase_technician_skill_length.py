"""Increase technician skill length for multiple service categories."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "d4b8e7a19c52"
down_revision: Union[str, Sequence[str], None] = "c830aaf721b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("technicians") as batch_op:
        batch_op.alter_column(
            "technician_skill",
            existing_type=sa.String(length=100),
            type_=sa.String(length=200),
            existing_nullable=False,
        )


def downgrade() -> None:
    with op.batch_alter_table("technicians") as batch_op:
        batch_op.alter_column(
            "technician_skill",
            existing_type=sa.String(length=200),
            type_=sa.String(length=100),
            existing_nullable=False,
        )
