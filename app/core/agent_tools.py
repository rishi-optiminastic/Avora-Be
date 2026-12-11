"""The agent's tool catalogue: every tool it has, and what kind of act each is.

A fixed, closed set. The model cannot add a tool, and a name that is not in
this file is refused rather than attempted - which is what makes "the model
never decides its own permissions" true in code and not only in the prompt.

Kept apart from `agent_policy` because this answers *what a tool is* and that
answers *whether this call may run now*. The second question needs the page,
the routine and the approvals; the first needs none of them, and separating
the two keeps the classification table readable.
"""

from __future__ import annotations

from enum import StrEnum


class ToolKind(StrEnum):
    """What a tool does to the world, before anything about this call."""

    #: Looks at something. Cannot change anything, anywhere.
    READ = "read"
    #: Changes something that can be undone by doing it again differently -
    #: typing in a box, opening a filter, going to another allowed page.
    REVERSIBLE = "reversible"
    #: Cannot be taken back once it lands: a submit, a send, an order, a
    #: delete. Always needs a human unless a routine pre-approved this step.
    IRREVERSIBLE = "irreversible"
    #: Not something the agent may ever do. Listed so the refusal is explicit
    #: rather than an unknown-tool accident.
    FORBIDDEN = "forbidden"


class ToolSurface(StrEnum):
    """Where the act lands. Decides which checks even apply: an Avora read is
    already scoped to the employee's own session, so the browser allowlist has
    nothing to say about it."""

    BROWSER = "browser"
    AVORA = "avora"
    INTEGRATION = "integration"
    #: The loop's own bookkeeping - planning, the scratchpad, asking.
    CONTROL = "control"


#: tool name -> (what it does, where it lands)
#:
#: Mirrors the Tools table of the browser-agent plan. Anything absent is
#: refused by `classify`, so adding a tool to the loop means adding it here
#: first - deliberately the most annoying way to add a capability.
TOOLS: dict[str, tuple[ToolKind, ToolSurface]] = {
    # --- Read the page ---------------------------------------------------- #
    "read_page": (ToolKind.READ, ToolSurface.BROWSER),
    "find": (ToolKind.READ, ToolSurface.BROWSER),
    "get_text": (ToolKind.READ, ToolSurface.BROWSER),
    "screenshot": (ToolKind.READ, ToolSurface.BROWSER),
    # --- Act on the page -------------------------------------------------- #
    # `click` is reversible *by default* and promoted to irreversible by what
    # it is pointed at (see `agent_policy`): most clicks open a filter, a few
    # place an order, and the difference is in the element, not the tool.
    "click": (ToolKind.REVERSIBLE, ToolSurface.BROWSER),
    "type": (ToolKind.REVERSIBLE, ToolSurface.BROWSER),
    "fill_form": (ToolKind.REVERSIBLE, ToolSurface.BROWSER),
    "select": (ToolKind.REVERSIBLE, ToolSurface.BROWSER),
    "scroll": (ToolKind.READ, ToolSurface.BROWSER),
    "wait": (ToolKind.READ, ToolSurface.BROWSER),
    "press_key": (ToolKind.REVERSIBLE, ToolSurface.BROWSER),
    # --- Navigate ---------------------------------------------------------- #
    "navigate": (ToolKind.REVERSIBLE, ToolSurface.BROWSER),
    "open_tab": (ToolKind.REVERSIBLE, ToolSurface.BROWSER),
    "close_tab": (ToolKind.REVERSIBLE, ToolSurface.BROWSER),
    "back": (ToolKind.REVERSIBLE, ToolSurface.BROWSER),
    # --- Files -------------------------------------------------------------#
    # Only when the routine allows it; the policy checks that separately.
    "download": (ToolKind.REVERSIBLE, ToolSurface.BROWSER),
    # --- Avora -------------------------------------------------------------#
    "get_task": (ToolKind.READ, ToolSurface.AVORA),
    "search_tasks": (ToolKind.READ, ToolSurface.AVORA),
    # People data, read through the same scoped services as the dashboard.
    "get_attendance": (ToolKind.READ, ToolSurface.AVORA),
    "get_leave_balance": (ToolKind.READ, ToolSurface.AVORA),
    "get_leaves": (ToolKind.READ, ToolSurface.AVORA),
    "get_holidays": (ToolKind.READ, ToolSurface.AVORA),
    "get_employee": (ToolKind.READ, ToolSurface.AVORA),
    "get_team": (ToolKind.READ, ToolSurface.AVORA),
    "add_task_comment": (ToolKind.IRREVERSIBLE, ToolSurface.AVORA),
    "set_task_status": (ToolKind.IRREVERSIBLE, ToolSurface.AVORA),
    "complete_task": (ToolKind.IRREVERSIBLE, ToolSurface.AVORA),
    # --- Integrations ------------------------------------------------------#
    # Integrations through the provider. Read and act are separate TOOLS so
    # the policy stays a fixed table: the runtime refuses to run a write
    # through `integration_read`, checking the provider's own tag.
    "list_integrations": (ToolKind.READ, ToolSurface.INTEGRATION),
    "integration_tools": (ToolKind.READ, ToolSurface.INTEGRATION),
    "integration_read": (ToolKind.READ, ToolSurface.INTEGRATION),
    "integration_act": (ToolKind.IRREVERSIBLE, ToolSurface.INTEGRATION),
    "get_shopify_order": (ToolKind.READ, ToolSurface.INTEGRATION),
    "append_sheet_row": (ToolKind.IRREVERSIBLE, ToolSurface.INTEGRATION),
    "send_slack_message": (ToolKind.IRREVERSIBLE, ToolSurface.INTEGRATION),
    # --- Routines and memory -----------------------------------------------#
    "list_routines": (ToolKind.READ, ToolSurface.AVORA),
    "load_routine": (ToolKind.READ, ToolSurface.AVORA),
    "get_run_history": (ToolKind.READ, ToolSurface.AVORA),
    # A proposal is not an edit: the owner accepts it later, so writing one
    # changes nothing by itself.
    "propose_memory": (ToolKind.REVERSIBLE, ToolSurface.AVORA),
    # --- Control -----------------------------------------------------------#
    "update_plan": (ToolKind.REVERSIBLE, ToolSurface.CONTROL),
    "scratchpad_write": (ToolKind.REVERSIBLE, ToolSurface.CONTROL),
    "start_subrun": (ToolKind.REVERSIBLE, ToolSurface.CONTROL),
    "ask_employee": (ToolKind.READ, ToolSurface.CONTROL),
    "request_approval": (ToolKind.READ, ToolSurface.CONTROL),
    "finish": (ToolKind.REVERSIBLE, ToolSurface.CONTROL),
    # --- Named so the refusal is a rule, not an accident -------------------#
    # Each of these is something a capable browser agent would normally have.
    # They are listed, rather than left out, so that a tool call for one is
    # denied by name in the step trail instead of reading as a typo.
    "run_javascript": (ToolKind.FORBIDDEN, ToolSurface.BROWSER),
    "read_cookies": (ToolKind.FORBIDDEN, ToolSurface.BROWSER),
    "read_storage": (ToolKind.FORBIDDEN, ToolSurface.BROWSER),
    "read_local_file": (ToolKind.FORBIDDEN, ToolSurface.BROWSER),
    "upload_file": (ToolKind.FORBIDDEN, ToolSurface.BROWSER),
}

#: Tools whose call carries a URL the agent chose, which must be on the
#: run's allowlist before it is sent anywhere.
URL_ARGUMENTS: dict[str, str] = {"navigate": "url", "open_tab": "url"}

#: Tools that act on whatever page is currently open. For these the CURRENT
#: url is checked too: a redirect can land the agent somewhere the run was
#: never allowed, and the next click would otherwise be judged on the page it
#: was supposed to be on.
ACTS_ON_PAGE = frozenset(
    {"click", "type", "fill_form", "select", "press_key", "download", "scroll", "back"}
)


def kind_of(tool: str) -> ToolKind | None:
    entry = TOOLS.get(tool)
    return entry[0] if entry else None


def surface_of(tool: str) -> ToolSurface | None:
    entry = TOOLS.get(tool)
    return entry[1] if entry else None
