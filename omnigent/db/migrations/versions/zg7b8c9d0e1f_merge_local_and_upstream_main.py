"""Merge local compatibility history and the upstream main schema.

Revision ID: zg7b8c9d0e1f
Revises: 2f989bb985f7, zf6a7b8c9d0e
"""

revision: str = "zg7b8c9d0e1f"
down_revision: tuple[str, ...] = ("2f989bb985f7", "zf6a7b8c9d0e")
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
