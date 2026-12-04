"""Store the outreach track inferred from company research."""

from alembic import op
import sqlalchemy as sa


revision = "de44675fd601"
down_revision = "7ce2302142f0"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("companies", sa.Column("company_track", sa.Text(), nullable=True))


def downgrade():
    with op.batch_alter_table("companies") as batch:
        batch.drop_column("company_track")
