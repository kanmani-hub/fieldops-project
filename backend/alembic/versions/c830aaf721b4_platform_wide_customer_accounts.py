"""Allow platform-wide customer accounts and save signup coordinates."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "c830aaf721b4"
down_revision: Union[str, Sequence[str], None] = (
    "2d3db6c0e7a4",
    "30cd13a2cc68",
    "a1d0f87c42b6",
    "a27d91c42e60",
    "e39a601d2b71",
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch_op:
        batch_op.alter_column(
            "tenant_id",
            existing_type=sa.String(length=50),
            nullable=True,
        )
    with op.batch_alter_table("customer_profiles_extended") as batch_op:
        batch_op.alter_column(
            "tenant_id",
            existing_type=sa.String(length=50),
            nullable=True,
        )
    with op.batch_alter_table("password_reset_tokens") as batch_op:
        batch_op.alter_column(
            "tenant_id",
            existing_type=sa.String(length=50),
            nullable=True,
        )
    op.add_column(
        "customer_profiles_extended",
        sa.Column("latitude", sa.Float(), nullable=True),
    )
    op.add_column(
        "customer_profiles_extended",
        sa.Column("longitude", sa.Float(), nullable=True),
    )
    op.create_index(
        "uq_users_global_customer_email",
        "users",
        ["email"],
        unique=True,
        postgresql_where=sa.text("tenant_id IS NULL AND role = 'customer'"),
        sqlite_where=sa.text("tenant_id IS NULL AND role = 'customer'"),
    )


def downgrade() -> None:
    op.drop_index("uq_users_global_customer_email", table_name="users")
    op.drop_column("customer_profiles_extended", "longitude")
    op.drop_column("customer_profiles_extended", "latitude")
    with op.batch_alter_table("customer_profiles_extended") as batch_op:
        batch_op.alter_column(
            "tenant_id",
            existing_type=sa.String(length=50),
            nullable=False,
        )
    with op.batch_alter_table("password_reset_tokens") as batch_op:
        batch_op.alter_column(
            "tenant_id",
            existing_type=sa.String(length=50),
            nullable=False,
        )
    with op.batch_alter_table("users") as batch_op:
        batch_op.alter_column(
            "tenant_id",
            existing_type=sa.String(length=50),
            nullable=False,
        )
