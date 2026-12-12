"""Backfill demo resolution deadlines for open jobs without one.

Revision ID: a1d0f87c42b6
Revises: 9c17b441eaf2
Create Date: 2026-11-16
"""

from datetime import datetime, timedelta, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a1d0f87c42b6"
down_revision: Union[str, Sequence[str], None] = "9c17b441eaf2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


DEMO_MINUTES = {
    "P1": 120, "CRITICAL": 120,
    "P2": 240, "HIGH": 240,
    "P3": 480, "MEDIUM": 480,
    "P4": 1440, "P5": 1440, "LOW": 1440,
}


def upgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.text(
        "SELECT id, created_at, priority FROM jobs "
        "WHERE sla_deadline IS NULL "
        "AND UPPER(status) NOT IN ('COMPLETED', 'CLOSED', 'CANCELLED', 'CANCELED')"
    )).mappings().all()
    now = datetime.now(timezone.utc)
    for row in rows:
        booked_at = row["created_at"] or now
        if isinstance(booked_at, str):
            booked_at = datetime.fromisoformat(booked_at)
        if booked_at.tzinfo is None:
            booked_at = booked_at.replace(tzinfo=timezone.utc)
        priority = str(row["priority"] or "MEDIUM").strip().upper()
        deadline = booked_at + timedelta(
            minutes=DEMO_MINUTES.get(priority, DEMO_MINUTES["MEDIUM"])
        )
        bind.execute(
            sa.text(
                "UPDATE jobs SET sla_deadline = :deadline "
                "WHERE id = :job_id AND sla_deadline IS NULL"
            ),
            {"deadline": deadline, "job_id": row["id"]},
        )


def downgrade() -> None:
    # Keep populated SLA deadlines on downgrade; the migration cannot safely
    # distinguish generated values from deadlines subsequently edited by users.
    pass
