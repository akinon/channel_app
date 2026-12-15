"""create log_flow_last_runs heartbeat table

Revision ID: a1b2c3d4e5f6
Revises: 6d5ae5b9c541
Create Date: 2026-06-10 13:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a1b2c3d4e5f6'
down_revision: Union[str, None] = '6d5ae5b9c541'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'log_flow_last_runs',
        sa.Column('flow_name', sa.String(length=255), nullable=False),
        sa.Column('last_run_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('last_status', sa.String(length=32), nullable=True),
        sa.Column('last_transaction_id', sa.UUID(), nullable=True),
        sa.Column('last_failed_rows_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('last_total_steps', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('persisted', sa.Boolean(), nullable=False, server_default=sa.text('false')),
        sa.Column('last_s3_key', sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint('flow_name'),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('log_flow_last_runs')
