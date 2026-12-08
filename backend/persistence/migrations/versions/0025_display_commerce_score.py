"""逐次展示的私有模拟商业分；历史事件没有展示时刻的依赖，保留空值。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("run_events", sa.Column("commerce_score", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("run_events", "commerce_score")
