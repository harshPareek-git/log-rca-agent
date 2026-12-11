"""services, deployments, incident suspects

Revision ID: 5a1c2e7b9d10
Revises: 9e5f13b2b641
Create Date: 2026-12-11 20:00:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '5a1c2e7b9d10'
down_revision: str | Sequence[str] | None = '9e5f13b2b641'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('services',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('repo_id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['repo_id'], ['repos.id'], name=op.f('fk_services_repo_id_repos'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_services')),
    sa.UniqueConstraint('name', name=op.f('uq_services_name'))
    )
    op.create_index(op.f('ix_services_repo_id'), 'services', ['repo_id'], unique=False)
    op.create_table('deployments',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('service_id', sa.Uuid(), nullable=False),
    sa.Column('env', sa.String(length=50), nullable=False),
    sa.Column('ref', sa.String(length=200), nullable=False),
    sa.Column('sha', sa.String(length=64), nullable=True),
    sa.Column('deployed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['service_id'], ['services.id'], name=op.f('fk_deployments_service_id_services'),
                            ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_deployments'))
    )
    op.create_index(op.f('ix_deployments_service_id'), 'deployments', ['service_id'], unique=False)
    op.create_index(op.f('ix_deployments_deployed_at'), 'deployments', ['deployed_at'], unique=False)
    op.add_column('incidents', sa.Column('suspects', postgresql.JSONB(astext_type=sa.Text()),
                                         server_default='[]', nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('incidents', 'suspects')
    op.drop_index(op.f('ix_deployments_deployed_at'), table_name='deployments')
    op.drop_index(op.f('ix_deployments_service_id'), table_name='deployments')
    op.drop_table('deployments')
    op.drop_index(op.f('ix_services_repo_id'), table_name='services')
    op.drop_table('services')
