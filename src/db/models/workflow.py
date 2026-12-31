"""Workflow ORM model for DAG workflow definitions.

Each workflow belongs to a tenant and contains a JSONB array
of step definitions that form the directed acyclic graph.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.db.models.base import Base


class Workflow(Base):
    """DAG workflow definitions with trigger configuration."""

    __tablename__ = "workflows"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    trigger_type: Mapped[str] = mapped_column(Text, nullable=False)
    trigger_config: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    steps: Mapped[list] = mapped_column(JSONB, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    webhook_path: Mapped[str | None] = mapped_column(Text, nullable=True, unique=True)
    webhook_secret: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    # Relationships
    tenant: Mapped["Tenant"] = relationship(back_populates="workflows")  # noqa: F821

    __table_args__ = (
        Index("ix_workflows_tenant_is_active", "tenant_id", "is_active"),
        Index("ix_workflows_tenant_trigger_type", "tenant_id", "trigger_type"),
        Index("ix_workflows_webhook_path", "webhook_path"),
    )

    @property
    def has_active_schedule(self) -> bool:
        return (
            self.is_active
            and self.trigger_type == "cron"
            and bool((self.trigger_config or {}).get("cron_expression"))
        )

    def __repr__(self) -> str:
        return f"<Workflow id={self.id} name={self.name!r}>"
