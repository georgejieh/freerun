"""Registration of freerun's tools, hooks, command and skills with Hermes."""

from pathlib import Path

from . import schemas
from .act import Acting
from .budget import Limits
from .command import ARGS_HINT, DESCRIPTION, NAME, FreerunCommand
from .consent import Consent
from .live import LiveTools
from .offers import ToolOffers
from .pause import ForegroundPause
from .route import RouteTable
from .routes_guard import RoutesGuard
from .settings import Settings, setting_names

TOOLSET = "freerun"
# What `get_config` returns for a setting the user left out, told apart from an explicit null.
MISSING = object()
SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"


def register(ctx: object) -> None:
    """Register the tools and hooks; Hermes calls this once when the plugin is enabled."""
    values = {name: ctx.get_config(name, MISSING) for name in setting_names()}
    raw = {name: value for name, value in values.items() if value is not MISSING}
    settings = Settings.from_mapping(raw)
    routes = RouteTable()
    consent = Consent(ctx)
    tools = LiveTools(settings, routes, Limits(), consent)
    offers = ToolOffers()
    pause = ForegroundPause(tools, consent)
    acting = Acting(settings, routes, tools, consent, offers, hold=pause.hold)
    guard = RoutesGuard(settings, offers, consent)
    handlers = {
        "freerun_metadata": tools.metadata,
        "freerun_read": tools.read,
        "freerun_start": tools.start,
        "freerun_stop": tools.stop,
        "freerun_status": tools.status,
        "freerun_mark": tools.mark,
        "freerun_watch": tools.watch,
        "freerun_act_and_watch": acting.act_and_watch,
    }
    for schema in schemas.TOOLS:
        name = str(schema["name"])
        ctx.register_tool(name=name, toolset=TOOLSET, schema=schema, handler=handlers[name])
    ctx.register_hook("pre_api_request", routes.on_pre_api_request)
    ctx.register_hook("pre_api_request", offers.on_pre_api_request)
    ctx.register_middleware("llm_execution", offers.on_llm_execution)
    ctx.register_hook("pre_tool_call", consent.on_pre_tool_call)
    ctx.register_hook("pre_tool_call", guard.on_pre_tool_call)
    ctx.register_hook("pre_tool_call", pause.on_pre_tool_call)
    ctx.register_hook("pre_approval_request", consent.on_pre_approval_request)
    ctx.register_hook("post_approval_response", consent.on_post_approval_response)
    ctx.register_hook("on_tool_start", consent.on_tool_start)
    ctx.register_hook("on_tool_start", acting.on_tool_start)
    ctx.register_hook("post_tool_call", consent.on_post_tool_call)
    ctx.register_hook("post_tool_call", acting.on_post_tool_call)
    ctx.register_hook("post_tool_call", guard.on_post_tool_call)
    ctx.register_hook("pre_llm_call", acting.on_pre_llm_call)
    ctx.register_hook("post_compaction", consent.on_post_compaction)
    # The recording hooks look up the ending session's conversation and end it in Consent, so they
    # run before Consent's own hooks, which then find nothing left to drop.
    ctx.register_hook("on_session_finalize", tools.on_session_finalize)
    ctx.register_hook("on_session_reset", tools.on_session_reset)
    ctx.register_hook("on_session_finalize", consent.on_session_finalize)
    ctx.register_hook("on_session_finalize", offers.on_session_finalize)
    ctx.register_hook("on_session_finalize", guard.on_session_finalize)
    ctx.register_hook("on_session_reset", consent.on_session_reset)
    ctx.register_hook("on_session_reset", offers.on_session_reset)
    ctx.register_hook("on_session_reset", guard.on_session_reset)
    ctx.register_hook("agent_loop_stopped", tools.on_agent_loop_stopped)
    # A stop must reach freerund while the agent's turn runs, so the command runs at once.
    ctx.register_command(
        NAME,
        FreerunCommand(tools, consent),
        description=DESCRIPTION,
        args_hint=ARGS_HINT,
        busy_policy="dispatch",
    )
    for skill_md in sorted(SKILLS_DIR.glob("*/SKILL.md")):
        ctx.register_skill(skill_md.parent.name, skill_md)
