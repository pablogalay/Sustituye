"""store instants as timestamptz (UTC)

absences.created_at and email_logs.sent_at were naive ``timestamp`` columns written with
datetime.utcnow(), i.e. UTC wall time without an offset. They become ``timestamptz``,
interpreting every existing value as UTC: no row is lost or shifted, only the type gains
the offset. The downgrade converts back to naive UTC wall time.

Revision ID: 008_utc_timestamps
Revises: 007_email_logs
Create Date: 2026-12-05
"""
from alembic import op
import sqlalchemy as sa

revision = '008_utc_timestamps'
down_revision = '007_email_logs'
branch_labels = None
depends_on = None

COLUMNS = (('absences', 'created_at'), ('email_logs', 'sent_at'))


def upgrade():
    for table, column in COLUMNS:
        op.alter_column(table, column, existing_type=sa.DateTime(), type_=sa.DateTime(timezone=True),
            existing_nullable=False, postgresql_using=f"{column} AT TIME ZONE 'UTC'")


def downgrade():
    for table, column in COLUMNS:
        op.alter_column(table, column, existing_type=sa.DateTime(timezone=True), type_=sa.DateTime(),
            existing_nullable=False, postgresql_using=f"{column} AT TIME ZONE 'UTC'")
