"""ORM models for every cam_* table (design: PLAN.md §3).

Delete rules:
- deleting an agent removes its link rows (tools, skills, scripts, sub-agent links);
- deleting something still in use (prompt, skill, script, MCP server, an agent used as a
  sub-agent or pipeline step) is refused by the database (RESTRICT);
- deleting a prompt removes its versions; deleting a pipeline removes its steps;
- deleting an MCP server that no agent uses removes its discovered-tool cache.

All relationships use lazy="raise": load them explicitly with selectinload()/joinedload().
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from cam.db.base import Base, CreatedAtMixin, IdMixin, TimestampMixin

NAME_LEN = 128

MCP_SERVER_TYPES = ("local", "http", "sse")
AGENT_TOOL_KINDS = ("custom", "mcp", "builtin")
SCRIPT_INTERPRETERS = ("python", "bash", "node")
DEFAULT_INPUT_TEMPLATE = "{input}\n\n{previous}"


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _uuid_fk(target: str, ondelete: str, *, nullable: bool = False, **kw: Any) -> Any:
    return mapped_column(
        UUID(as_uuid=True), ForeignKey(target, ondelete=ondelete, **kw), nullable=nullable, index=True
    )


# --------------------------------------------------------------------------- secrets


class Secret(IdMixin, TimestampMixin, Base):
    __tablename__ = "cam_secrets"

    name: Mapped[str] = mapped_column(String(NAME_LEN), unique=True)
    ciphertext: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)

    def __repr__(self) -> str:  # never include the ciphertext
        return f"Secret(name={self.name!r})"


# --------------------------------------------------------------------------- MCP


class McpServer(IdMixin, TimestampMixin, Base):
    __tablename__ = "cam_mcp_servers"
    __table_args__ = (
        CheckConstraint(_in("type", MCP_SERVER_TYPES), name="type"),
        CheckConstraint(
            "(type = 'local' AND command IS NOT NULL) OR (type <> 'local' AND url IS NOT NULL)",
            name="target",
        ),
        CheckConstraint("timeout_ms IS NULL OR timeout_ms > 0", name="timeout_positive"),
    )

    name: Mapped[str] = mapped_column(String(NAME_LEN), unique=True)
    description: Mapped[str | None] = mapped_column(Text)
    type: Mapped[str] = mapped_column(String(16))
    command: Mapped[str | None] = mapped_column(Text)
    args: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"), default=list)
    url: Mapped[str | None] = mapped_column(Text)
    env: Mapped[dict[str, str]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"), default=dict)
    headers: Mapped[dict[str, str]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"), default=dict)
    timeout_ms: Mapped[int | None] = mapped_column(Integer)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)

    tools: Mapped[list[McpTool]] = relationship(
        back_populates="server", lazy="raise", passive_deletes=True, order_by="McpTool.name"
    )


class McpTool(IdMixin, Base):
    """Cache of the tools a server reported at its last discovery."""

    __tablename__ = "cam_mcp_tools"
    __table_args__ = (UniqueConstraint("server_id", "name"),)

    server_id: Mapped[uuid.UUID] = _uuid_fk("cam_mcp_servers.id", "CASCADE")
    name: Mapped[str] = mapped_column(String(256))
    description: Mapped[str | None] = mapped_column(Text)
    input_schema: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    discovered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    server: Mapped[McpServer] = relationship(back_populates="tools", lazy="raise")


# --------------------------------------------------------------------------- prompts


class Prompt(IdMixin, TimestampMixin, Base):
    __tablename__ = "cam_prompts"

    name: Mapped[str] = mapped_column(String(NAME_LEN), unique=True)
    description: Mapped[str | None] = mapped_column(Text)
    active_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cam_prompt_versions.id", ondelete="SET NULL", use_alter=True),
        nullable=True,
    )

    versions: Mapped[list[PromptVersion]] = relationship(
        back_populates="prompt",
        foreign_keys="PromptVersion.prompt_id",
        lazy="raise",
        passive_deletes=True,
        order_by="PromptVersion.version.desc()",
    )
    active_version: Mapped[PromptVersion | None] = relationship(
        foreign_keys=[active_version_id], lazy="raise", post_update=True
    )


class PromptVersion(IdMixin, CreatedAtMixin, Base):
    """Immutable: an edit creates a new row."""

    __tablename__ = "cam_prompt_versions"
    __table_args__ = (
        UniqueConstraint("prompt_id", "version"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    prompt_id: Mapped[uuid.UUID] = _uuid_fk("cam_prompts.id", "CASCADE")
    version: Mapped[int] = mapped_column(Integer)
    content: Mapped[str] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(String(NAME_LEN))

    prompt: Mapped[Prompt] = relationship(back_populates="versions", foreign_keys=[prompt_id], lazy="raise")


# --------------------------------------------------------------------------- skills & scripts


class Skill(IdMixin, TimestampMixin, Base):
    __tablename__ = "cam_skills"

    name: Mapped[str] = mapped_column(String(NAME_LEN), unique=True)
    description: Mapped[str] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)
    files: Mapped[dict[str, str]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"), default=dict)


class Script(IdMixin, TimestampMixin, Base):
    __tablename__ = "cam_scripts"
    __table_args__ = (
        CheckConstraint(_in("interpreter", SCRIPT_INTERPRETERS), name="interpreter"),
        CheckConstraint("timeout_s > 0", name="timeout_positive"),
    )

    name: Mapped[str] = mapped_column(String(NAME_LEN), unique=True)
    description: Mapped[str | None] = mapped_column(Text)
    interpreter: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text)
    timeout_s: Mapped[int] = mapped_column(Integer, server_default=text("300"), default=300)


# --------------------------------------------------------------------------- agents


class AgentSkill(Base):
    __tablename__ = "cam_agent_skills"

    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("cam_agents.id", ondelete="CASCADE"), primary_key=True
    )
    skill_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("cam_skills.id", ondelete="RESTRICT"), primary_key=True, index=True
    )


class AgentScript(Base):
    __tablename__ = "cam_agent_scripts"

    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("cam_agents.id", ondelete="CASCADE"), primary_key=True
    )
    script_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("cam_scripts.id", ondelete="RESTRICT"), primary_key=True, index=True
    )


class Agent(IdMixin, TimestampMixin, Base):
    __tablename__ = "cam_agents"

    name: Mapped[str] = mapped_column(String(NAME_LEN), unique=True)
    display_name: Mapped[str | None] = mapped_column(String(NAME_LEN))
    description: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(String(NAME_LEN))
    reasoning_effort: Mapped[str | None] = mapped_column(String(32))
    prompt_id: Mapped[uuid.UUID | None] = _uuid_fk("cam_prompts.id", "RESTRICT", nullable=True)
    pinned_prompt_version_id: Mapped[uuid.UUID | None] = _uuid_fk(
        "cam_prompt_versions.id", "SET NULL", nullable=True
    )
    infer: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)

    prompt: Mapped[Prompt | None] = relationship(foreign_keys=[prompt_id], lazy="raise")
    pinned_prompt_version: Mapped[PromptVersion | None] = relationship(
        foreign_keys=[pinned_prompt_version_id], lazy="raise"
    )
    tools: Mapped[list[AgentTool]] = relationship(
        back_populates="agent", lazy="raise", cascade="all, delete-orphan", passive_deletes=True
    )
    skills: Mapped[list[Skill]] = relationship(
        secondary="cam_agent_skills", lazy="raise", order_by="Skill.name"
    )
    scripts: Mapped[list[Script]] = relationship(
        secondary="cam_agent_scripts", lazy="raise", order_by="Script.name"
    )
    subagent_links: Mapped[list[AgentSubagent]] = relationship(
        foreign_keys="AgentSubagent.parent_agent_id",
        back_populates="parent",
        lazy="raise",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="AgentSubagent.position",
    )


class AgentTool(IdMixin, Base):
    """One tool an agent may use.

    kind=custom:  tool_name is a name in the app's tool registry.
    kind=mcp:     mcp_server_id is set; tool_name is a tool of that server, or '*' for all of them.
    kind=builtin: tool_name is a capability group (files.read, files.write, shell, web.fetch).
    """

    __tablename__ = "cam_agent_tools"
    __table_args__ = (
        CheckConstraint(_in("kind", AGENT_TOOL_KINDS), name="kind"),
        CheckConstraint("(kind = 'mcp') = (mcp_server_id IS NOT NULL)", name="mcp_server_iff_mcp"),
        UniqueConstraint(
            "agent_id", "kind", "mcp_server_id", "tool_name", postgresql_nulls_not_distinct=True
        ),
    )

    agent_id: Mapped[uuid.UUID] = _uuid_fk("cam_agents.id", "CASCADE")
    kind: Mapped[str] = mapped_column(String(16))
    mcp_server_id: Mapped[uuid.UUID | None] = _uuid_fk("cam_mcp_servers.id", "RESTRICT", nullable=True)
    tool_name: Mapped[str] = mapped_column(String(256))

    agent: Mapped[Agent] = relationship(back_populates="tools", lazy="raise")
    mcp_server: Mapped[McpServer | None] = relationship(lazy="raise")


class AgentSubagent(Base):
    __tablename__ = "cam_agent_subagents"
    __table_args__ = (
        CheckConstraint("parent_agent_id <> child_agent_id", name="not_self"),
        CheckConstraint("position >= 1", name="position_positive"),
    )

    parent_agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("cam_agents.id", ondelete="CASCADE"), primary_key=True
    )
    child_agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("cam_agents.id", ondelete="RESTRICT"), primary_key=True, index=True
    )
    position: Mapped[int] = mapped_column(Integer, server_default=text("1"), default=1)

    parent: Mapped[Agent] = relationship(
        foreign_keys=[parent_agent_id], back_populates="subagent_links", lazy="raise"
    )
    child: Mapped[Agent] = relationship(foreign_keys=[child_agent_id], lazy="raise")


# --------------------------------------------------------------------------- pipelines


class Pipeline(IdMixin, TimestampMixin, Base):
    __tablename__ = "cam_pipelines"

    name: Mapped[str] = mapped_column(String(NAME_LEN), unique=True)
    description: Mapped[str | None] = mapped_column(Text)

    steps: Mapped[list[PipelineStep]] = relationship(
        back_populates="pipeline",
        lazy="raise",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="PipelineStep.position",
    )


class PipelineStep(IdMixin, Base):
    __tablename__ = "cam_pipeline_steps"
    __table_args__ = (
        UniqueConstraint("pipeline_id", "position"),
        CheckConstraint("position >= 1", name="position_positive"),
    )

    pipeline_id: Mapped[uuid.UUID] = _uuid_fk("cam_pipelines.id", "CASCADE")
    position: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(NAME_LEN))
    agent_id: Mapped[uuid.UUID] = _uuid_fk("cam_agents.id", "RESTRICT")
    input_template: Mapped[str] = mapped_column(Text, default=DEFAULT_INPUT_TEMPLATE)
    requires_approval: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)

    pipeline: Mapped[Pipeline] = relationship(back_populates="steps", lazy="raise")
    agent: Mapped[Agent] = relationship(lazy="raise")


__all__ = [
    "AGENT_TOOL_KINDS",
    "DEFAULT_INPUT_TEMPLATE",
    "MCP_SERVER_TYPES",
    "SCRIPT_INTERPRETERS",
    "Agent",
    "AgentScript",
    "AgentSkill",
    "AgentSubagent",
    "AgentTool",
    "McpServer",
    "McpTool",
    "Pipeline",
    "PipelineStep",
    "Prompt",
    "PromptVersion",
    "Script",
    "Secret",
    "Skill",
]
