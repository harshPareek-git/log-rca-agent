"""config snapshots

Revision ID: b7d41f0c2a91
Revises: 5a1c2e7b9d10
Create Date: 2026-12-11 23:00:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'b7d41f0c2a91'
down_revision: str | Sequence[str] | None = '5a1c2e7b9d10'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('config_snapshots',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('namespace', sa.String(length=63), nullable=False),
    sa.Column('name', sa.String(length=253), nullable=False),
    sa.Column('resource_version', sa.String(length=64), nullable=False),
    sa.Column('digest', sa.String(length=64), nullable=False),
    sa.Column('data', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('changed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('observed_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_config_snapshots')),
    sa.UniqueConstraint('namespace', 'name', 'resource_version',
                        name=op.f('uq_config_snapshots_namespace_name_resource_version'))
    )
    op.create_index(op.f('ix_config_snapshots_name'), 'config_snapshots', ['name'], unique=False)
    op.create_index(op.f('ix_config_snapshots_changed_at'), 'config_snapshots', ['changed_at'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_config_snapshots_changed_at'), table_name='config_snapshots')
    op.drop_index(op.f('ix_config_snapshots_name'), table_name='config_snapshots')
    op.drop_table('config_snapshots')
