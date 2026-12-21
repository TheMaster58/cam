"""initial schema

Revision ID: 0001
Revises:
Create Date: 2026-12-21 23:25:00.649480
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "cam_mcp_servers",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("type", sa.String(length=16), nullable=False),
        sa.Column("command", sa.Text(), nullable=True),
        sa.Column(
            "args",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column(
            "env",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "headers",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("timeout_ms", sa.Integer(), nullable=True),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "(type = 'local' AND command IS NOT NULL) OR (type <> 'local' AND url IS NOT NULL)",
            name=op.f("ck_cam_mcp_servers_target"),
        ),
        sa.CheckConstraint("type IN ('local', 'http', 'sse')", name=op.f("ck_cam_mcp_servers_type")),
        sa.CheckConstraint(
            "timeout_ms IS NULL OR timeout_ms > 0", name=op.f("ck_cam_mcp_servers_timeout_positive")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cam_mcp_servers")),
        sa.UniqueConstraint("name", name=op.f("uq_cam_mcp_servers_name")),
    )
    op.create_table(
        "cam_pipelines",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cam_pipelines")),
        sa.UniqueConstraint("name", name=op.f("uq_cam_pipelines_name")),
    )
    op.create_table(
        "cam_prompts",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("active_version_id", sa.UUID(), nullable=True),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cam_prompts")),
        sa.UniqueConstraint("name", name=op.f("uq_cam_prompts_name")),
    )
    op.create_table(
        "cam_scripts",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("interpreter", sa.String(length=16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("timeout_s", sa.Integer(), server_default=sa.text("300"), nullable=False),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "interpreter IN ('python', 'bash', 'node')", name=op.f("ck_cam_scripts_interpreter")
        ),
        sa.CheckConstraint("timeout_s > 0", name=op.f("ck_cam_scripts_timeout_positive")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cam_scripts")),
        sa.UniqueConstraint("name", name=op.f("uq_cam_scripts_name")),
    )
    op.create_table(
        "cam_secrets",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("ciphertext", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cam_secrets")),
        sa.UniqueConstraint("name", name=op.f("uq_cam_secrets_name")),
    )
    op.create_table(
        "cam_skills",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "files",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cam_skills")),
        sa.UniqueConstraint("name", name=op.f("uq_cam_skills_name")),
    )
    op.create_table(
        "cam_mcp_tools",
        sa.Column("server_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=256), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column(
            "input_schema",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "discovered_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["server_id"],
            ["cam_mcp_servers.id"],
            name=op.f("fk_cam_mcp_tools_server_id_cam_mcp_servers"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cam_mcp_tools")),
        sa.UniqueConstraint("server_id", "name", name=op.f("uq_cam_mcp_tools_server_id_name")),
    )
    op.create_index(op.f("ix_cam_mcp_tools_server_id"), "cam_mcp_tools", ["server_id"], unique=False)
    op.create_table(
        "cam_prompt_versions",
        sa.Column("prompt_id", sa.UUID(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(length=128), nullable=True),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("version >= 1", name=op.f("ck_cam_prompt_versions_version_positive")),
        sa.ForeignKeyConstraint(
            ["prompt_id"],
            ["cam_prompts.id"],
            name=op.f("fk_cam_prompt_versions_prompt_id_cam_prompts"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cam_prompt_versions")),
        sa.UniqueConstraint("prompt_id", "version", name=op.f("uq_cam_prompt_versions_prompt_id_version")),
    )
    op.create_index(
        op.f("ix_cam_prompt_versions_prompt_id"), "cam_prompt_versions", ["prompt_id"], unique=False
    )
    # Added after both tables exist (prompts <-> prompt_versions reference each other).
    op.create_foreign_key(
        op.f("fk_cam_prompts_active_version_id_cam_prompt_versions"),
        "cam_prompts",
        "cam_prompt_versions",
        ["active_version_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_table(
        "cam_agents",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("display_name", sa.String(length=128), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column("reasoning_effort", sa.String(length=32), nullable=True),
        sa.Column("prompt_id", sa.UUID(), nullable=True),
        sa.Column("pinned_prompt_version_id", sa.UUID(), nullable=True),
        sa.Column("infer", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["pinned_prompt_version_id"],
            ["cam_prompt_versions.id"],
            name=op.f("fk_cam_agents_pinned_prompt_version_id_cam_prompt_versions"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["prompt_id"],
            ["cam_prompts.id"],
            name=op.f("fk_cam_agents_prompt_id_cam_prompts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cam_agents")),
        sa.UniqueConstraint("name", name=op.f("uq_cam_agents_name")),
    )
    op.create_index(
        op.f("ix_cam_agents_pinned_prompt_version_id"),
        "cam_agents",
        ["pinned_prompt_version_id"],
        unique=False,
    )
    op.create_index(op.f("ix_cam_agents_prompt_id"), "cam_agents", ["prompt_id"], unique=False)
    op.create_table(
        "cam_agent_scripts",
        sa.Column("agent_id", sa.UUID(), nullable=False),
        sa.Column("script_id", sa.UUID(), nullable=False),
        sa.ForeignKeyConstraint(
            ["agent_id"],
            ["cam_agents.id"],
            name=op.f("fk_cam_agent_scripts_agent_id_cam_agents"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["script_id"],
            ["cam_scripts.id"],
            name=op.f("fk_cam_agent_scripts_script_id_cam_scripts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("agent_id", "script_id", name=op.f("pk_cam_agent_scripts")),
    )
    op.create_index(op.f("ix_cam_agent_scripts_script_id"), "cam_agent_scripts", ["script_id"], unique=False)
    op.create_table(
        "cam_agent_skills",
        sa.Column("agent_id", sa.UUID(), nullable=False),
        sa.Column("skill_id", sa.UUID(), nullable=False),
        sa.ForeignKeyConstraint(
            ["agent_id"],
            ["cam_agents.id"],
            name=op.f("fk_cam_agent_skills_agent_id_cam_agents"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["skill_id"],
            ["cam_skills.id"],
            name=op.f("fk_cam_agent_skills_skill_id_cam_skills"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("agent_id", "skill_id", name=op.f("pk_cam_agent_skills")),
    )
    op.create_index(op.f("ix_cam_agent_skills_skill_id"), "cam_agent_skills", ["skill_id"], unique=False)
    op.create_table(
        "cam_agent_subagents",
        sa.Column("parent_agent_id", sa.UUID(), nullable=False),
        sa.Column("child_agent_id", sa.UUID(), nullable=False),
        sa.Column("position", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint("parent_agent_id <> child_agent_id", name=op.f("ck_cam_agent_subagents_not_self")),
        sa.CheckConstraint("position >= 1", name=op.f("ck_cam_agent_subagents_position_positive")),
        sa.ForeignKeyConstraint(
            ["child_agent_id"],
            ["cam_agents.id"],
            name=op.f("fk_cam_agent_subagents_child_agent_id_cam_agents"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["parent_agent_id"],
            ["cam_agents.id"],
            name=op.f("fk_cam_agent_subagents_parent_agent_id_cam_agents"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("parent_agent_id", "child_agent_id", name=op.f("pk_cam_agent_subagents")),
    )
    op.create_index(
        op.f("ix_cam_agent_subagents_child_agent_id"), "cam_agent_subagents", ["child_agent_id"], unique=False
    )
    op.create_table(
        "cam_agent_tools",
        sa.Column("agent_id", sa.UUID(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("mcp_server_id", sa.UUID(), nullable=True),
        sa.Column("tool_name", sa.String(length=256), nullable=False),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "(kind = 'mcp') = (mcp_server_id IS NOT NULL)", name=op.f("ck_cam_agent_tools_mcp_server_iff_mcp")
        ),
        sa.CheckConstraint("kind IN ('custom', 'mcp', 'builtin')", name=op.f("ck_cam_agent_tools_kind")),
        sa.ForeignKeyConstraint(
            ["agent_id"],
            ["cam_agents.id"],
            name=op.f("fk_cam_agent_tools_agent_id_cam_agents"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["mcp_server_id"],
            ["cam_mcp_servers.id"],
            name=op.f("fk_cam_agent_tools_mcp_server_id_cam_mcp_servers"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cam_agent_tools")),
        sa.UniqueConstraint(
            "agent_id",
            "kind",
            "mcp_server_id",
            "tool_name",
            name=op.f("uq_cam_agent_tools_agent_id_kind_mcp_server_id_tool_name"),
            postgresql_nulls_not_distinct=True,
        ),
    )
    op.create_index(op.f("ix_cam_agent_tools_agent_id"), "cam_agent_tools", ["agent_id"], unique=False)
    op.create_index(
        op.f("ix_cam_agent_tools_mcp_server_id"), "cam_agent_tools", ["mcp_server_id"], unique=False
    )
    op.create_table(
        "cam_pipeline_steps",
        sa.Column("pipeline_id", sa.UUID(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("agent_id", sa.UUID(), nullable=False),
        sa.Column("input_template", sa.Text(), nullable=False),
        sa.Column("requires_approval", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint("position >= 1", name=op.f("ck_cam_pipeline_steps_position_positive")),
        sa.ForeignKeyConstraint(
            ["agent_id"],
            ["cam_agents.id"],
            name=op.f("fk_cam_pipeline_steps_agent_id_cam_agents"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["pipeline_id"],
            ["cam_pipelines.id"],
            name=op.f("fk_cam_pipeline_steps_pipeline_id_cam_pipelines"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cam_pipeline_steps")),
        sa.UniqueConstraint(
            "pipeline_id", "position", name=op.f("uq_cam_pipeline_steps_pipeline_id_position")
        ),
    )
    op.create_index(op.f("ix_cam_pipeline_steps_agent_id"), "cam_pipeline_steps", ["agent_id"], unique=False)
    op.create_index(
        op.f("ix_cam_pipeline_steps_pipeline_id"), "cam_pipeline_steps", ["pipeline_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_cam_pipeline_steps_pipeline_id"), table_name="cam_pipeline_steps")
    op.drop_index(op.f("ix_cam_pipeline_steps_agent_id"), table_name="cam_pipeline_steps")
    op.drop_table("cam_pipeline_steps")
    op.drop_index(op.f("ix_cam_agent_tools_mcp_server_id"), table_name="cam_agent_tools")
    op.drop_index(op.f("ix_cam_agent_tools_agent_id"), table_name="cam_agent_tools")
    op.drop_table("cam_agent_tools")
    op.drop_index(op.f("ix_cam_agent_subagents_child_agent_id"), table_name="cam_agent_subagents")
    op.drop_table("cam_agent_subagents")
    op.drop_index(op.f("ix_cam_agent_skills_skill_id"), table_name="cam_agent_skills")
    op.drop_table("cam_agent_skills")
    op.drop_index(op.f("ix_cam_agent_scripts_script_id"), table_name="cam_agent_scripts")
    op.drop_table("cam_agent_scripts")
    op.drop_index(op.f("ix_cam_agents_prompt_id"), table_name="cam_agents")
    op.drop_index(op.f("ix_cam_agents_pinned_prompt_version_id"), table_name="cam_agents")
    op.drop_table("cam_agents")
    op.drop_constraint(
        op.f("fk_cam_prompts_active_version_id_cam_prompt_versions"), "cam_prompts", type_="foreignkey"
    )
    op.drop_index(op.f("ix_cam_prompt_versions_prompt_id"), table_name="cam_prompt_versions")
    op.drop_table("cam_prompt_versions")
    op.drop_index(op.f("ix_cam_mcp_tools_server_id"), table_name="cam_mcp_tools")
    op.drop_table("cam_mcp_tools")
    op.drop_table("cam_skills")
    op.drop_table("cam_secrets")
    op.drop_table("cam_scripts")
    op.drop_table("cam_prompts")
    op.drop_table("cam_pipelines")
    op.drop_table("cam_mcp_servers")
