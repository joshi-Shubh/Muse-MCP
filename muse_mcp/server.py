"""Official MCP stdio server exposing a small Muse primitive surface."""

from typing import Any, Dict, Optional

from mcp.server.fastmcp import FastMCP

from . import accounts
from .client import MuseClient


mcp = FastMCP("muse-mcp")
_client = MuseClient()


def get_client() -> MuseClient:
    """Return the client; each invocation uses an independent Gateway.

    One client serves every account: it reads the login of whichever account the running call belongs to
    (see accounts.call), so two accounts never share cookies, device ids or folders.
    """
    return _client


@mcp.tool()
async def muse_accounts(check: bool = False) -> Dict[str, Any]:
    """List the Muse accounts this server can use, and whether each has a saved login.

    check=true also logs in to every account (in parallel) and reports its Muse id, chat count and unread count, so
    you can tell which logins work and spot two names sharing one login. Other tools take `account=<name>`; with
    several accounts set up it is required, so a call can never land on the wrong one by accident.
    """
    return await accounts.call(None, lambda: accounts.describe(check=check), required=False)


@mcp.tool()
async def muse_status(raw: bool = False, account: Optional[str] = None) -> Dict[str, Any]:
    """Return Muse authentication, VM reachability, a compact health summary, identity, session count and unread state.

    raw=true returns Muse's complete vm.health payload instead of the summary; it is very large (about 90 KB).
    account: which Muse account to use; needed when several are set up (see muse_accounts).
    """
    return await accounts.call(account, lambda: get_client().status(raw=raw))


@mcp.tool()
async def muse_wake(wait_seconds: float = 45, account: Optional[str] = None) -> Dict[str, Any]:
    """Wake a sleeping Muse VM and wait until it accepts connections.

    A Muse VM goes to sleep when Muse is closed; while it sleeps every call fails with a 502. Every other tool already
    wakes the VM by itself and waits about 45 seconds, so this is for warming an account up before work (call it for
    each account at the same time), or for an account that is still warming up after VM_NOT_READY.
    wait_seconds: how long to wait for it to come up (1 to 120).
    Returns state "connected" (was_asleep tells whether it had been sleeping) or the VM_NOT_READY error.
    account: which Muse account to use; needed when several are set up (see muse_accounts).
    """
    return await accounts.call(account, lambda: get_client().wake(wait_seconds=wait_seconds))


@mcp.tool()
async def muse_threads(include_archived: bool = False, account: Optional[str] = None) -> Any:
    """List persistent Muse side chats; archived chats are excluded by default.

    account: which Muse account to use; needed when several are set up (see muse_accounts).
    """
    return await accounts.call(account, lambda: get_client().threads(include_archived=include_archived))


@mcp.tool()
async def muse_send(
    message: str,
    thread: Optional[str] = None,
    wait_seconds: Optional[float] = 90,
    fire_and_forget: bool = False,
    account: Optional[str] = None,
) -> Any:
    """Send natural-language work to Muse and optionally wait for its genuine reply.

    Thread may be a session ID or a configured alias. A wait timeout is not a
    workflow limit; long browser tasks may use several minutes or more. Set
    fire_and_forget to return after the gateway accepts the message.
    account: which Muse account to use; needed when several are set up (see muse_accounts).
    """
    return await accounts.call(account, lambda: get_client().send(
        message=message,
        thread=thread,
        wait_seconds=wait_seconds,
        fire_and_forget=fire_and_forget,
    ))


@mcp.tool()
async def muse_history(
    thread: Optional[str] = None,
    limit: int = 20,
    raw: bool = False,
    account: Optional[str] = None,
) -> Any:
    """Read scoped Muse history with event, reply, sequence, and proactive metadata.

    account: which Muse account to use; needed when several are set up (see muse_accounts).
    """
    return await accounts.call(account, lambda: get_client().history(thread=thread, limit=limit, raw=raw))


@mcp.tool()
async def muse_feed(limit: Optional[int] = None, raw: bool = False, account: Optional[str] = None) -> Any:
    """Read Muse feed items with IDs, content, dates, editions, and source metadata.

    account: which Muse account to use; needed when several are set up (see muse_accounts).
    """
    return await accounts.call(account, lambda: get_client().feed(limit=limit, raw=raw))


@mcp.tool()
async def muse_raw(
    method: str,
    body: Any = None,
    path_params: Optional[Dict[str, Any]] = None,
    query_params: Optional[Dict[str, Any]] = None,
    timeout: float = 30,
    account: Optional[str] = None,
) -> Any:
    """Call one validated routes.json gateway method (advanced, unstable API).

    Muse's internal routes are unversioned and may change. Credential-shaped
    fields in route responses are redacted and raw payloads are not logged.
    account: which Muse account to use; needed when several are set up (see muse_accounts).
    """
    return await accounts.call(account, lambda: get_client().raw(
        method=method,
        body=body,
        path_params=path_params,
        query_params=query_params,
        timeout=timeout,
    ))


from .download import register_download  # noqa: E402

register_download(mcp, get_client)


def main() -> None:
    """Run the server over local stdio."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
