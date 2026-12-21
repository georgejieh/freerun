"""Registration of freerun's tools and hooks with Hermes."""

import dataclasses
from pathlib import Path

from . import schemas
from .budget import Limits
from .consent import Consent
from .handlers import FileTools
from .route import RouteTable
from .settings import Settings

TOOLSET = "freerun"
SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"


def register(ctx: object) -> None:
    """Register the tools and hooks; Hermes calls this once when the plugin is enabled."""
    raw = {field.name: ctx.get_config(field.name) for field in dataclasses.fields(Settings)}
    settings = Settings.from_mapping(raw)
    routes = RouteTable()
    tools = FileTools(settings, routes, Limits())
    ctx.register_tool(
        name="freerun_metadata", toolset=TOOLSET, schema=schemas.METADATA, handler=tools.metadata
    )
    ctx.register_tool(name="freerun_read", toolset=TOOLSET, schema=schemas.READ, handler=tools.read)
    ctx.register_hook("pre_api_request", routes.on_pre_api_request)
    consent = Consent(ctx)
    ctx.register_hook("pre_tool_call", consent.on_pre_tool_call)
    ctx.register_hook("pre_approval_request", consent.on_pre_approval_request)
    ctx.register_hook("post_approval_response", consent.on_post_approval_response)
    ctx.register_hook("on_tool_start", consent.on_tool_start)
    ctx.register_hook("post_tool_call", consent.on_post_tool_call)
    ctx.register_hook("post_compaction", consent.on_post_compaction)
    ctx.register_hook("on_session_finalize", consent.on_session_finalize)
    ctx.register_hook("on_session_reset", consent.on_session_reset)
    for skill_md in sorted(SKILLS_DIR.glob("*/SKILL.md")):
        ctx.register_skill(skill_md.parent.name, skill_md)
