"""The agent chat panel: the conversation, and the conversations kept.

The browser-agent plan's runs, tools, approvals and routines are not built;
this is the chat slice, and it is what the Avora chat panel talks to.

Every route is about the caller's own chats. There is no `employee_id`
parameter anywhere on purpose: a conversation has no second party, so there is
nothing to scope and nothing to guess at (CLAUDE.md 5.3). Someone else's
thread answers 404 rather than 403, so the endpoint cannot be used to find out
which threads exist.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator

from fastapi import APIRouter, HTTPException, Response, WebSocket, WebSocketDisconnect, status
from fastapi.responses import StreamingResponse

from app.core.config import get_settings
from app.core.deps import (
    AgentAdminServiceDep,
    AgentChatServiceDep,
    AgentDeviceServiceDep,
    AgentIntegrationServiceDep,
    AgentMemoryServiceDep,
    AgentRoutineServiceDep,
    AgentRunServiceDep,
    AgentThreadServiceDep,
    CurrentUserDep,
    SettingsDep,
)
from app.core.exceptions import NotFoundError
from app.core.security import hash_device_token
from app.db.session import SessionFactory
from app.models.agent_device import AgentDevice
from app.repositories.agent_device import AgentDeviceRepository
from app.schemas.agent_admin import (
    AgentAdminSettings,
    AgentUsageOverview,
    AgentUserLimitWrite,
)
from app.schemas.agent_chat import (
    AgentChatRequestWithThread,
    AgentThreadDetail,
    AgentThreadRead,
    AgentThreadRename,
)
from app.schemas.agent_device import (
    AgentDeviceEnrol,
    AgentDeviceEnrolled,
    AgentDeviceRead,
)
from app.schemas.agent_memory import (
    AgentMemoryRead,
    AgentMemoryWrite,
    AgentProposalDecide,
    AgentProposalRead,
)
from app.schemas.agent_routine import (
    AgentRoutineDetail,
    AgentRoutineRead,
    AgentRoutineSchedule,
    AgentRoutineWrite,
)
from app.schemas.agent_run import (
    AgentApprovalDecide,
    AgentApprovalRead,
    AgentHome,
    AgentIntegrationLink,
    AgentIntegrationRead,
    AgentIntegrationsRead,
    AgentLiveRun,
    AgentRunCreate,
    AgentRunDetail,
    AgentRunRead,
    AgentRunReply,
)
from app.schemas.auth import CurrentUser
from app.services.agent_chat_service import AgentChatError, AgentChatService
from app.services.agent_extension import ExtensionUnavailable, package
from app.services.agent_gateway import (
    BrowserConnection,
    GatewayError,
    RateLimiter,
    registry,
    signals_from,
    verify_frame,
)
from app.services.agent_integrations import IntegrationError

router = APIRouter(prefix="/agent", tags=["agent"])


def _frame(event: str, data: dict[str, str]) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


async def _frames(
    service: AgentChatService,
    caller: CurrentUser,
    payload: AgentChatRequestWithThread,
    thread_id: uuid.UUID,
    title: str,
) -> AsyncIterator[str]:
    """The reply as SSE frames: `thread` once, `delta` many times, then `done`
    or `error`.

    The stream always ends with one of those two, even when the provider dies
    mid-sentence, because a panel that is told nothing just spins. An error
    raised after the first byte cannot become an HTTP status - the status is
    long gone - so it is delivered as a frame instead.
    """
    yield _frame("thread", {"id": str(thread_id), "title": title})
    answer = ""
    try:
        async for delta in service.stream_reply(caller, payload.messages, act=payload.act):
            answer += delta
            yield _frame("delta", {"text": delta})
    except AgentChatError as exc:
        yield _frame("error", {"message": str(exc)})
        return
    if answer:
        await service.save_turn(
            caller, thread_id, asked=payload.messages[-1].content, answered=answer
        )
    yield _frame("done", {})


@router.post("/chat")
async def chat(
    payload: AgentChatRequestWithThread,
    caller: CurrentUserDep,
    service: AgentChatServiceDep,
) -> StreamingResponse:
    """Stream one reply, and keep the exchange.

    No `response_model`: the body is `text/event-stream`, not JSON.

    The thread is resolved before the response starts, so an unknown or
    someone else's `thread_id` is a real 404 rather than an error frame on a
    200 that has already begun.

    `X-Accel-Buffering: no` is load-bearing behind nginx and Coolify's proxy,
    which buffer `text/event-stream` by default and would deliver the whole
    answer at once when the connection closed - the exact hang the streaming
    exists to avoid (same reason as `/room/stream`).
    """
    thread = await service.open_thread(caller, payload.thread_id, payload.messages[-1].content)
    return StreamingResponse(
        _frames(service, caller, payload, thread.id, thread.title),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/threads", response_model=list[AgentThreadRead])
async def list_threads(
    caller: CurrentUserDep, service: AgentThreadServiceDep
) -> list[AgentThreadRead]:
    """This employee's conversations, newest first."""
    return await service.mine(caller)


@router.get("/threads/{thread_id}", response_model=AgentThreadDetail)
async def read_thread(
    thread_id: uuid.UUID, caller: CurrentUserDep, service: AgentThreadServiceDep
) -> AgentThreadDetail:
    """One conversation with its messages, for reopening it in the panel."""
    return await service.detail(caller, thread_id)


@router.patch("/threads/{thread_id}", response_model=AgentThreadRead)
async def rename_thread(
    thread_id: uuid.UUID,
    payload: AgentThreadRename,
    caller: CurrentUserDep,
    service: AgentThreadServiceDep,
) -> AgentThreadRead:
    """Retitle a conversation. The automatic title is the first line, which is
    often not what the conversation turned out to be about."""
    return await service.rename(caller, thread_id, payload.title)


@router.delete("/threads/{thread_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_thread(
    thread_id: uuid.UUID, caller: CurrentUserDep, service: AgentThreadServiceDep
) -> None:
    """Delete a conversation and its messages, for good.

    A real delete rather than a flag: this is the employee's own chat, nobody
    else can read it, and no audit depends on it - so "deleted" should mean
    the rows are gone.
    """
    await service.delete(caller, thread_id)


# --------------------------------------------------------------------------- #
# Runs
# --------------------------------------------------------------------------- #
@router.post("/runs", response_model=AgentRunDetail, status_code=status.HTTP_201_CREATED)
async def start_run(
    payload: AgentRunCreate, caller: CurrentUserDep, service: AgentRunServiceDep
) -> AgentRunDetail:
    """Start a run and drive it to its first pause or its end.

    409 when the agent is switched off for the workspace. Repeating the same
    `idempotency_key` returns the run it already made rather than starting a
    second attempt at the same irreversible work.
    """
    return await service.start(caller, payload)


@router.get("/runs", response_model=list[AgentRunRead])
async def list_runs(caller: CurrentUserDep, service: AgentRunServiceDep) -> list[AgentRunRead]:
    """This employee's runs, newest first."""
    return await service.mine(caller)


@router.get("/home", response_model=AgentHome)
async def agent_home(caller: CurrentUserDep, service: AgentRunServiceDep) -> AgentHome:
    """The caller's own open tasks and repeated asks, for the opening screen."""
    return await service.home(caller)


@router.get("/runs/live", response_model=AgentLiveRun | None)
async def live_run(caller: CurrentUserDep, service: AgentRunServiceDep) -> AgentLiveRun | None:
    """What the caller's own run is doing right now, or null.

    Declared before `/runs/{run_id}` so "live" is not read as a run id. Keyed
    by the caller's verified identity, so there is no id to guess.
    """
    live = service.live(caller)
    return AgentLiveRun.model_validate(live) if live is not None else None


@router.get("/runs/{run_id}", response_model=AgentRunDetail)
async def read_run(
    run_id: uuid.UUID, caller: CurrentUserDep, service: AgentRunServiceDep
) -> AgentRunDetail:
    """One run with its step trail and whatever it is waiting on.

    Only the employee's own. Someone else's answers 404 rather than 403: a
    chat and a run have no second party, and a different code would confirm
    the run exists.
    """
    return await service.detail(caller, run_id)


@router.get("/approvals", response_model=list[AgentApprovalRead])
async def list_approvals(
    caller: CurrentUserDep, service: AgentRunServiceDep
) -> list[AgentApprovalRead]:
    """Everything waiting on this person to say yes or no."""
    return await service.pending_approvals(caller)


@router.post("/approvals/{approval_id}", response_model=AgentRunDetail)
async def decide_approval(
    approval_id: uuid.UUID,
    payload: AgentApprovalDecide,
    caller: CurrentUserDep,
    service: AgentRunServiceDep,
) -> AgentRunDetail:
    """Allow or refuse one action, then carry the run on.

    The action hash is re-checked here. An approval binds to one exact
    action, so if what is about to happen is no longer what the person was
    shown, the grant is void (409) and nothing runs.

    A refusal is not the end: the model is told it was declined, and why if a
    note was given, so it can choose differently within what it is allowed.
    """
    return await service.decide(caller, approval_id, granted=payload.granted, note=payload.note)


# --------------------------------------------------------------------------- #
# Memory
# --------------------------------------------------------------------------- #
@router.get("/memory", response_model=list[AgentMemoryRead])
async def list_memory(
    caller: CurrentUserDep, service: AgentMemoryServiceDep
) -> list[AgentMemoryRead]:
    """The files that shape this person's runs: the org's, their team's and
    their own, each saying whether this caller may edit it."""
    return await service.mine(caller)


@router.put("/memory", response_model=AgentMemoryRead)
async def write_memory(
    payload: AgentMemoryWrite, caller: CurrentUserDep, service: AgentMemoryServiceDep
) -> AgentMemoryRead:
    """Rewrite one file.

    The subject is derived from the caller, never sent - otherwise anyone
    could write another team's file by naming it, and the permission check
    would be checking the name they supplied. 404 when they may not edit it,
    422 when the file is over its size limit.
    """
    return await service.write(caller, payload.scope, payload.content)


@router.get("/memory/proposals", response_model=list[AgentProposalRead])
async def list_proposals(
    caller: CurrentUserDep, service: AgentMemoryServiceDep
) -> list[AgentProposalRead]:
    """What the agent has suggested remembering, for files this caller owns."""
    return await service.proposals(caller)


@router.post("/memory/proposals/{proposal_id}", response_model=AgentMemoryRead | None)
async def decide_proposal(
    proposal_id: uuid.UUID,
    payload: AgentProposalDecide,
    caller: CurrentUserDep,
    service: AgentMemoryServiceDep,
) -> AgentMemoryRead | None:
    """Accept a suggestion into the file, or reject it.

    Accepting APPENDS: the agent is offering one more thing worth knowing,
    not rewriting what its owner wrote. Rejecting leaves no trace in the file.
    """
    return await service.decide(caller, proposal_id, accept=payload.accept)


# --------------------------------------------------------------------------- #
# Browser extensions
# --------------------------------------------------------------------------- #
@router.post("/devices", response_model=AgentDeviceEnrolled, status_code=status.HTTP_201_CREATED)
async def enrol_device(
    payload: AgentDeviceEnrol, caller: CurrentUserDep, service: AgentDeviceServiceDep
) -> AgentDeviceEnrolled:
    """Issue a token for one browser, through the employee's own session.

    That session IS the trust chain: the extension never holds a password,
    and the token it gets is bound to one person and one browser.

    The raw token is in this response and nowhere else, ever. Re-enrolling
    the same install replaces its token rather than adding a second row, so
    a reinstall cannot leave a live credential nobody thinks to revoke.
    """
    return await service.enrol(caller, payload)


@router.get("/devices", response_model=list[AgentDeviceRead])
async def list_devices(
    caller: CurrentUserDep, service: AgentDeviceServiceDep
) -> list[AgentDeviceRead]:
    """This employee's enrolled browsers, and which is connected right now."""
    return await service.mine(caller)


@router.delete("/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_device(
    device_id: uuid.UUID, caller: CurrentUserDep, service: AgentDeviceServiceDep
) -> None:
    """Take a browser away, immediately.

    The socket closes in the same breath as the row is marked. A revocation
    that only applies at the next connection is not one: the dangerous
    window is exactly the one somebody is reaching for this button in.
    """
    await service.revoke(caller, device_id)


@router.websocket("/socket")
async def browser_socket(websocket: WebSocket) -> None:
    """The extension's connection. One per employee, authenticated by device
    token, every frame signed.

    Not a `CurrentUserDep` route: a WebSocket cannot carry a Bearer header
    from every browser, and the identity here is the DEVICE, not a web
    session. The token is accepted once, at the handshake, and the socket
    inherits that employee for its lifetime - so a later frame cannot claim
    to be somebody else.

    **No database connection is held open.** A short session authenticates,
    another records the sequence on the way out. Thirty-seven extensions each
    pinning a pooled connection for a working day would starve the API, and
    the socket needs the database for almost nothing.

    Everything after the handshake is checked in `agent_gateway`: the HMAC,
    the monotonic sequence, the frame kinds, the rate limit. This function is
    plumbing, which is why those rules are testable without a socket at all.
    """
    settings = get_settings()
    token = ""
    await websocket.accept()
    try:
        token = _token_of(await websocket.receive_text())
    except WebSocketDisconnect:
        return
    if not token:
        await websocket.close(code=4401)
        return

    # The shared secret is the RAW token, which both sides have: the extension
    # because it was given it, and this request because the extension just
    # sent it. The database still stores only the hash, which is what the
    # lookup below uses - signing with the hash would be signing with
    # something the extension has never seen.
    secret = token
    async with SessionFactory() as session:
        devices = AgentDeviceRepository(session)
        device = await devices.by_token_hash(hash_device_token(settings, token))
        if device is None or device.is_revoked:
            # The same answer either way: telling an unknown token apart from
            # a revoked one confirms that a token was once real.
            await websocket.close(code=4401)
            return
        device_id, employee_id = device.id, device.employee_id
        sequence = device.last_sequence
        # Recorded on CONNECT, not only on the way out: a browser that is
        # connected right now and has never sent a frame would otherwise read
        # as "never connected", which is what it looked like.
        await devices.note_seen(device, sequence)
        await session.commit()

    # Tell the extension where its sequence stands before it sends anything.
    #
    # An MV3 service worker is killed after about thirty seconds idle and
    # starts again from zero, while this server remembers every frame it has
    # accepted. Without this the extension's first frame after each restart
    # looked like a replay, was refused, and the socket closed - a reconnect
    # loop in which the browser was never usable for more than a moment.
    await websocket.send_text(json.dumps({"kind": "ready", "sequence": sequence}))

    connection = BrowserConnection(
        employee_id=employee_id, device_id=device_id, send=websocket.send_text
    )
    registry.attach(connection)
    limiter = RateLimiter()
    try:
        while True:
            raw = await websocket.receive_text()
            if not limiter.allow(device_id):
                await websocket.close(code=4429)
                return
            try:
                frame = verify_frame(raw, secret=secret, last_sequence=sequence)
            except GatewayError:
                # Never say which check failed. "Bad signature" versus
                # "replayed" tells an attacker which half to work on.
                await websocket.close(code=4403)
                return
            sequence = frame.sequence
            if frame.kind == "result":
                connection.deliver(frame.body)
            elif frame.kind in ("hello", "page"):
                connection.note_page(signals_from(frame.body.get("page")))
    except WebSocketDisconnect:
        pass
    finally:
        registry.detach(connection)
        await _remember_sequence(device_id, sequence)


async def _remember_sequence(device_id: uuid.UUID, sequence: int) -> None:
    """Persist the high-water mark when the socket ends.

    Held in memory while connected - a database write per frame would be
    absurd for a counter. The window this leaves is small and uninteresting:
    a replay after an unclean shutdown can only carry results for requests
    that died with the process, and `deliver` drops an answer nobody is
    waiting for.
    """
    async with SessionFactory() as session:
        devices = AgentDeviceRepository(session)
        device = await session.get(AgentDevice, device_id)
        if device is not None and sequence > device.last_sequence:
            await devices.note_seen(device, sequence)
            await session.commit()


def _token_of(hello: str) -> str:
    """The device token from the opening frame.

    In the body, never the URL: a query string lands in access logs, proxy
    logs and any Referer, and this one is a credential. (`envsync` uses
    `?token=` for the same job; that is the older pattern and worth moving.)
    """
    try:
        parsed = json.loads(hello)
    except ValueError:
        return ""
    return str(parsed.get("token", "")) if isinstance(parsed, dict) else ""


@router.get("/extension")
async def download_extension(caller: CurrentUserDep, settings: SettingsDep) -> Response:
    """The browser extension, as a zip.

    Served from Avora on purpose. The alternative is a file share and a Slack
    message, which is how somebody ends up installing a thing that is not the
    extension - and this one asks for `tabs` and `scripting` across every
    site, so where it came from matters.

    Signed-in employees only: not a secret, but there is no reason to hand
    the agent's client to the open internet either.
    """
    try:
        archive = package(settings.agent_extension_path)
    except ExtensionUnavailable as exc:
        raise NotFoundError(str(exc)) from exc
    return Response(
        content=archive,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="avora-agent-extension.zip"'},
    )


# --------------------------------------------------------------------------- #
# Routines
# --------------------------------------------------------------------------- #
@router.get("/routines", response_model=list[AgentRoutineRead])
async def list_routines(
    caller: CurrentUserDep, service: AgentRoutineServiceDep
) -> list[AgentRoutineRead]:
    """The library: every published routine.

    Everyone sees the same list. A routine is shared know-how, and hiding one
    from the person it would help is the problem routines exist to solve.
    """
    return await service.library(caller)


@router.post("/routines", response_model=AgentRoutineDetail, status_code=status.HTTP_201_CREATED)
async def create_routine(
    payload: AgentRoutineWrite, caller: CurrentUserDep, service: AgentRoutineServiceDep
) -> AgentRoutineDetail:
    """Write a new routine. Starts as a draft and runs nothing until published."""
    return await service.create(caller, payload)


@router.get("/routines/mine", response_model=list[AgentRoutineRead])
async def my_routines(
    caller: CurrentUserDep, service: AgentRoutineServiceDep
) -> list[AgentRoutineRead]:
    """The caller's own routines, drafts included; an admin sees them all.
    Declared before `/routines/{routine_id}` so "mine" is not read as an id."""
    return await service.mine(caller)


@router.put("/routines/{routine_id}/schedule", response_model=AgentRoutineDetail)
async def schedule_routine(
    routine_id: uuid.UUID,
    payload: AgentRoutineSchedule,
    caller: CurrentUserDep,
    service: AgentRoutineServiceDep,
) -> AgentRoutineDetail:
    """Put a routine on a clock, or take it off. It runs as its owner."""
    return await service.set_schedule(caller, routine_id, payload)


@router.post("/routines/{routine_id}/run", response_model=AgentRunDetail)
async def run_routine_now(
    routine_id: uuid.UUID, caller: CurrentUserDep, service: AgentRunServiceDep
) -> AgentRunDetail:
    """Run a routine once, now, as the caller."""
    return await service.run_routine(caller, routine_id)


@router.get("/routines/{routine_id}/runs", response_model=list[AgentRunRead])
async def routine_runs(
    routine_id: uuid.UUID, caller: CurrentUserDep, service: AgentRunServiceDep
) -> list[AgentRunRead]:
    """A routine's recent runs: your own, or everyone's for an admin."""
    return await service.routine_runs(caller, routine_id)


@router.get("/routines/{routine_id}", response_model=AgentRoutineDetail)
async def read_routine(
    routine_id: uuid.UUID, caller: CurrentUserDep, service: AgentRoutineServiceDep
) -> AgentRoutineDetail:
    return await service.detail(caller, routine_id)


@router.put("/routines/{routine_id}", response_model=AgentRoutineDetail)
async def update_routine(
    routine_id: uuid.UUID,
    payload: AgentRoutineWrite,
    caller: CurrentUserDep,
    service: AgentRoutineServiceDep,
) -> AgentRoutineDetail:
    """Edit a draft.

    409 on a published one: a run pins the version it followed, so letting
    the text change underneath would make its trail a lie. Changing the
    allowlist, the steps or the pre-approved list clears both sign-offs -
    a signature covers what its signer read.
    """
    return await service.update(caller, routine_id, payload)


@router.post(
    "/routines/{routine_id}/versions",
    response_model=AgentRoutineDetail,
    status_code=status.HTTP_201_CREATED,
)
async def new_routine_version(
    routine_id: uuid.UUID, caller: CurrentUserDep, service: AgentRoutineServiceDep
) -> AgentRoutineDetail:
    """A draft copy, so a published routine can change. Sign-offs are not
    carried over: the new version has not been read by anybody yet."""
    return await service.new_version(caller, routine_id)


@router.post("/routines/{routine_id}/sign-off", response_model=AgentRoutineDetail)
async def sign_off_routine(
    routine_id: uuid.UUID, caller: CurrentUserDep, service: AgentRoutineServiceDep
) -> AgentRoutineDetail:
    """Add your signature to the pre-approved steps.

    Two are needed, from two different people: a pre-approved step runs
    without asking a human, and one person deciding that alone is the thing
    the second signature exists to prevent.
    """
    return await service.sign_off(caller, routine_id)


@router.post("/routines/{routine_id}/publish", response_model=AgentRoutineDetail)
async def publish_routine(
    routine_id: uuid.UUID, caller: CurrentUserDep, service: AgentRoutineServiceDep
) -> AgentRoutineDetail:
    """Make it runnable. Refused without an allowlist, and refused if it
    pre-approves steps nobody has countersigned."""
    return await service.publish(caller, routine_id)


@router.post("/routines/{routine_id}/pause", response_model=AgentRoutineDetail)
async def pause_routine(
    routine_id: uuid.UUID, caller: CurrentUserDep, service: AgentRoutineServiceDep
) -> AgentRoutineDetail:
    """Stop offering it, keeping its runs readable."""
    return await service.pause(caller, routine_id)


@router.post("/runs/{run_id}/reply", response_model=AgentRunDetail)
async def reply_to_run(
    run_id: uuid.UUID,
    payload: AgentRunReply,
    caller: CurrentUserDep,
    service: AgentRunServiceDep,
) -> AgentRunDetail:
    """Answer a question the run stopped to ask, and let it carry on.

    Only the run's owner, and only while it is actually waiting: an answer to
    a run that has moved on would be appended to a conversation nobody is
    reading.
    """
    return await service.reply(caller, run_id, payload.answer)


# --------------------------------------------------------------------------- #
# Integrations
# --------------------------------------------------------------------------- #
@router.get("/integrations", response_model=AgentIntegrationsRead)
async def list_integrations(
    caller: CurrentUserDep, service: AgentIntegrationServiceDep
) -> AgentIntegrationsRead:
    """The products the agent can use, and which the caller has connected."""
    try:
        cards = await service.cards(caller.employee_id)
    except IntegrationError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    return AgentIntegrationsRead(
        available=service.available,
        items=[AgentIntegrationRead.model_validate(card) for card in cards],
    )


@router.post("/integrations/{toolkit}/connect", response_model=AgentIntegrationLink)
async def connect_integration(
    toolkit: str, caller: CurrentUserDep, service: AgentIntegrationServiceDep
) -> AgentIntegrationLink:
    """A sign-in link for one product. The connection it creates belongs to
    the caller: the account id is derived from who they are, not sent."""
    try:
        return AgentIntegrationLink(redirect_url=await service.connect(caller.employee_id, toolkit))
    except IntegrationError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc


@router.delete("/integrations/{toolkit}", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect_integration(
    toolkit: str, caller: CurrentUserDep, service: AgentIntegrationServiceDep
) -> None:
    """Disconnect the caller's own account for one product."""
    try:
        await service.disconnect(caller.employee_id, toolkit)
    except IntegrationError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc


# --------------------------------------------------------------------------- #
# Spending and limits (admin)
# --------------------------------------------------------------------------- #
@router.get("/admin/usage", response_model=AgentUsageOverview)
async def agent_usage(
    caller: CurrentUserDep, service: AgentAdminServiceDep, month: str | None = None
) -> AgentUsageOverview:
    """One month of assistant spending: totals, per day, and per person."""
    return await service.overview(caller, month)


@router.put("/admin/settings", response_model=AgentAdminSettings)
async def agent_admin_settings(
    payload: AgentAdminSettings, caller: CurrentUserDep, service: AgentAdminServiceDep
) -> AgentAdminSettings:
    """The workspace switch and default caps."""
    return await service.update_settings(caller, payload)


@router.put("/admin/limits/{employee_id}", status_code=status.HTTP_204_NO_CONTENT)
async def agent_user_limit(
    employee_id: uuid.UUID,
    payload: AgentUserLimitWrite,
    caller: CurrentUserDep,
    service: AgentAdminServiceDep,
) -> None:
    """Switch one person off, or give them their own monthly cap."""
    await service.set_limit(caller, employee_id, payload)
