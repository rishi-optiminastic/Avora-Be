"""Integrations: other people's products, through one provider.

The plan's rule is that a system with an API is reached through its API, not
by driving its website - one call instead of thirty clicks, and nothing to
break when a button moves. Composio is the provider: it holds each person's
OAuth connection and exposes every product's actions behind one shape.

Three things are decided here rather than trusted to the model:

**Whose account.** Every call carries the caller's own Composio user id,
derived from their verified employee id. There is no argument through which a
run could name somebody else's connection.

**Read or write.** Composio tags each action. An action counts as a read only
when the provider itself marks it read-only; everything else is treated as a
write and goes through approval. The model chooses which tool to call, but
the tag is looked up server-side, so a write cannot be passed off as a read.

**What comes back.** Results are cut to a size before the model sees them,
like every other tool result.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

logger = logging.getLogger(__name__)

_BASE = "https://backend.composio.dev/api/v3"
_TIMEOUT = httpx.Timeout(45.0, connect=10.0)

#: A tool or toolkit slug as Composio writes them. Checked before a value is
#: put in a URL path, so nothing the model wrote can change which endpoint
#: is called.
_SLUG = re.compile(r"^[A-Za-z0-9_\-]{1,120}$")

#: What the Integrations screen offers. A short list on purpose: a wall of
#: eight hundred logos is not a choice anyone can make.
FEATURED: tuple[tuple[str, str], ...] = (
    ("gmail", "Gmail"),
    ("googlecalendar", "Google Calendar"),
    ("googlesheets", "Google Sheets"),
    ("googledrive", "Google Drive"),
    ("googledocs", "Google Docs"),
    ("metaads", "Meta Ads"),
    ("slack", "Slack"),
    ("shopify", "Shopify"),
    ("github", "GitHub"),
    ("notion", "Notion"),
    ("linear", "Linear"),
    ("hubspot", "HubSpot"),
    ("jira", "Jira"),
)

_LIVE = "ACTIVE"

#: Composio serves every toolkit's logo at a fixed address by slug.
_LOGOS = "https://logos.composio.dev/api"


class IntegrationError(Exception):
    """A provider failure, already worded for a person."""


@dataclass(frozen=True)
class Connection:
    id: str
    toolkit: str
    status: str

    @property
    def live(self) -> bool:
        return self.status == _LIVE


@dataclass(frozen=True)
class ToolInfo:
    slug: str
    name: str
    description: str
    toolkit: str
    read_only: bool
    parameters: dict[str, Any]


def user_id_for(employee_id: uuid.UUID) -> str:
    """The id Composio knows this person by: opaque, and never their email."""
    return f"avora-{employee_id}"


def valid_slug(value: object) -> str | None:
    text = str(value or "").strip()
    return text if _SLUG.match(text) else None


class IntegrationProvider(Protocol):
    async def connections(self, user_id: str) -> list[Connection]: ...

    async def tools(self, toolkit: str, query: str) -> list[ToolInfo]: ...

    async def tool(self, slug: str) -> ToolInfo | None: ...

    async def execute(self, slug: str, user_id: str, arguments: dict[str, Any]) -> Any: ...

    async def connect_link(self, toolkit: str, user_id: str, callback_url: str) -> str: ...

    async def disconnect(self, connection_id: str) -> None: ...


def _tool_of(raw: dict[str, Any]) -> ToolInfo:
    toolkit = raw.get("toolkit") or {}
    tags = raw.get("tags") or []
    return ToolInfo(
        slug=str(raw.get("slug", "")),
        name=str(raw.get("name", "")),
        description=str(raw.get("description", ""))[:400],
        toolkit=str(toolkit.get("slug", "")) if isinstance(toolkit, dict) else "",
        # Read-only ONLY when the provider says so. No tag, an unknown tag or
        # a destructive one all mean "treat as a write".
        read_only="readOnlyHint" in tags and "destructiveHint" not in tags,
        parameters=raw.get("input_parameters") or {},
    )


class ComposioProvider:
    def __init__(self, api_key: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._key = api_key
        # Injected only by tests, so no test reaches Composio.
        self._transport = transport

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        async with httpx.AsyncClient(
            base_url=_BASE,
            timeout=_TIMEOUT,
            transport=self._transport,
            headers={"x-api-key": self._key},
        ) as client:
            try:
                response = await client.request(method, path, **kwargs)
            except httpx.HTTPError as exc:
                raise IntegrationError("The integration service could not be reached.") from exc
        if response.status_code >= 400:
            # The body can echo arguments back, so only the status is logged.
            logger.warning("composio %s %s -> %s", method, path, response.status_code)
            raise IntegrationError(_message_of(response))
        return response.json() if response.content else {}

    async def connections(self, user_id: str) -> list[Connection]:
        data = await self._request(
            "GET", "/connected_accounts", params={"user_ids": user_id, "limit": 100}
        )
        return [
            Connection(
                id=str(item.get("id", "")),
                toolkit=str((item.get("toolkit") or {}).get("slug", "")).lower(),
                status=str(item.get("status", "")),
            )
            for item in data.get("items", [])
        ]

    async def tools(self, toolkit: str, query: str) -> list[ToolInfo]:
        params: dict[str, Any] = {"toolkit_slug": toolkit, "limit": 60}
        if query:
            params["search"] = query
        data = await self._request("GET", "/tools", params=params)
        return [_tool_of(item) for item in data.get("items", [])]

    async def tool(self, slug: str) -> ToolInfo | None:
        try:
            return _tool_of(await self._request("GET", f"/tools/{slug}"))
        except IntegrationError:
            return None

    async def execute(self, slug: str, user_id: str, arguments: dict[str, Any]) -> Any:
        data = await self._request(
            "POST", f"/tools/execute/{slug}", json={"user_id": user_id, "arguments": arguments}
        )
        if data.get("successful") is False:
            raise IntegrationError(str(data.get("error") or "The action did not succeed.")[:500])
        return data.get("data", data)

    async def connect_link(self, toolkit: str, user_id: str, callback_url: str) -> str:
        config_id = await self._auth_config(toolkit)
        data = await self._request(
            "POST",
            "/connected_accounts/link",
            json={"auth_config_id": config_id, "user_id": user_id, "callback_url": callback_url},
        )
        url = str(data.get("redirect_url") or data.get("redirect_uri") or "")
        if not url.startswith("https://"):
            raise IntegrationError("The integration service did not return a sign-in link.")
        return url

    async def disconnect(self, connection_id: str) -> None:
        await self._request("DELETE", f"/connected_accounts/{connection_id}")

    async def _auth_config(self, toolkit: str) -> str:
        """The toolkit's auth config, made on first use with Composio's own
        managed OAuth app so nobody has to register one per product."""
        found = await self._request("GET", "/auth_configs", params={"toolkit_slug": toolkit})
        for item in found.get("items", []):
            if item.get("status") == "ENABLED":
                return str(item["id"])
        made = await self._request(
            "POST",
            "/auth_configs",
            json={
                "toolkit": {"slug": toolkit},
                "auth_config": {"type": "use_composio_managed_auth"},
            },
        )
        config = made.get("auth_config") or made
        return str(config["id"])


def _message_of(response: httpx.Response) -> str:
    try:
        error = response.json().get("error") or {}
        text = str(error.get("message") or "")
    except ValueError:
        text = ""
    return (text or "The integration service refused that.")[:300]


def provider_from(api_key: str) -> IntegrationProvider | None:
    """The configured provider, or None when integrations are not set up."""
    return ComposioProvider(api_key) if api_key else None


@dataclass(frozen=True)
class IntegrationCard:
    slug: str
    name: str
    connected: bool
    #: `ACTIVE`, or the provider's word for why it is not (expired, pending).
    status: str | None
    #: The product's own mark, served by the provider's logo host.
    logo_url: str = ""


class AgentIntegrationService:
    """What the Integrations screen does: list, connect, disconnect.

    Always the caller's own connections. The Composio user id is derived
    from their verified employee id here, never read from a request.
    """

    def __init__(self, provider: IntegrationProvider | None, return_url: str) -> None:
        self._provider = provider
        self._return_url = return_url

    @property
    def available(self) -> bool:
        return self._provider is not None

    def _require(self) -> IntegrationProvider:
        if self._provider is None:
            raise IntegrationError("Integrations are not set up for this workspace.")
        return self._provider

    async def cards(self, employee_id: uuid.UUID) -> list[IntegrationCard]:
        if self._provider is None:
            return []
        mine = await self._provider.connections(user_id_for(employee_id))
        best: dict[str, Connection] = {}
        for connection in mine:
            current = best.get(connection.toolkit)
            if current is None or (connection.live and not current.live):
                best[connection.toolkit] = connection
        names = dict(FEATURED)
        slugs = [slug for slug, _name in FEATURED] + sorted(set(best) - set(names))
        return [
            IntegrationCard(
                slug=slug,
                name=names.get(slug, slug.title()),
                connected=slug in best and best[slug].live,
                status=best[slug].status if slug in best else None,
                logo_url=f"{_LOGOS}/{slug}",
            )
            for slug in slugs
        ]

    async def connect(self, employee_id: uuid.UUID, toolkit: str) -> str:
        slug = valid_slug(toolkit)
        if slug is None:
            raise IntegrationError("That is not a product name.")
        try:
            return await self._require().connect_link(
                slug.lower(), user_id_for(employee_id), self._return_url
            )
        except IntegrationError as exc:
            if "managed credentials" in str(exc) or "auth config not found" in str(exc):
                # Some products have no shared sign-in at the provider and
                # need their own app credentials registered there first.
                raise IntegrationError(
                    f"{slug} has no ready-made sign-in at Composio. An admin needs to "
                    "add an auth config for it in the Composio dashboard first."
                ) from exc
            raise

    async def disconnect(self, employee_id: uuid.UUID, toolkit: str) -> None:
        """Remove the caller's own connections to one product. Looked up by
        their user id first, so an id from somebody else's account can never
        be passed in and deleted."""
        provider = self._require()
        for connection in await provider.connections(user_id_for(employee_id)):
            if connection.toolkit == toolkit.lower():
                await provider.disconnect(connection.id)
