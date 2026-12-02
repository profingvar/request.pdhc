"""#1072: service_request_patient_deliveries — an order sent to the patient.

A patient delivery is NOT a contract match: no contract, no provider, no
grant (plans/patientapp_patient_tasks.md). Purely additive: one new table,
nothing existing is altered. At most one non-revoked delivery per order is
enforced by a partial unique index.

Revision ID: 7b3df81c3256
Revises: sr_history_1054
"""
from alembic import op
import sqlalchemy as sa

revision = "7b3df81c3256"
down_revision = "sr_history_1054"
branch_labels = None
depends_on = None

TABLE = "service_request_patient_deliveries"
OPEN_WHERE = "status <> 'revoked'"


def upgrade():
    op.create_table(
        TABLE,
        sa.Column("guid", sa.String(36), primary_key=True),
        sa.Column("service_request_guid", sa.String(36),
                  sa.ForeignKey("service_requests.guid"), nullable=False),
        sa.Column("patient_guid", sa.String(36), nullable=False),
        sa.Column("care_unit_guid", sa.String(36), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="sent"),
        sa.Column("created_by_user_guid", sa.String(36), nullable=True),
        sa.Column("created_by_name", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("last_report_at", sa.DateTime(), nullable=True),
        sa.Column("last_report", sa.JSON(), nullable=True),
    )
    op.create_index("ix_service_request_patient_deliveries_service_request_guid",
                    TABLE, ["service_request_guid"])
    op.create_index("ix_service_request_patient_deliveries_patient_guid",
                    TABLE, ["patient_guid"])
    op.create_index("uq_sr_patient_delivery_open", TABLE, ["service_request_guid"],
                    unique=True,
                    postgresql_where=sa.text(OPEN_WHERE),
                    sqlite_where=sa.text(OPEN_WHERE))


def downgrade():
    op.drop_index("uq_sr_patient_delivery_open", table_name=TABLE)
    op.drop_index("ix_service_request_patient_deliveries_patient_guid", table_name=TABLE)
    op.drop_index("ix_service_request_patient_deliveries_service_request_guid",
                  table_name=TABLE)
    op.drop_table(TABLE)
