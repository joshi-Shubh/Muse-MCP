"""Several Muse accounts behind one MCP server.

An accounts file (accounts.json) names each account and says where its login, downloads and projects live.
With no accounts file the server behaves exactly as before: one account, set up with MUSE_CONFIG_DIR,
MUSE_DOWNLOAD_DIR and MUSE_PROJECTS_ROOT.

With an accounts file every tool takes `account=<name>`. The chosen account is carried in a context variable, so the
login, the download folder, the download manifest, the usage log and the project folders are all that account's own
and one account can never read or overwrite another's. Background jobs copy the context, so a job started for one
account keeps using that account until it ends.
"""

import asyncio
import contextvars
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

DEFAULT_REGISTRY = "~/.config/muse-mcp/accounts.json"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")


class AccountError(Exception):
    """A problem choosing or reading an account. Returned to the caller as structured data."""

    def __init__(self, code: str, message: str, accounts: Optional[List[str]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.accounts = accounts

    def result(self) -> Dict[str, Any]:
        error: Dict[str, Any] = {"code": self.code, "message": self.message}
        if self.accounts is not None:
            error["accounts"] = self.accounts
        return {"ok": False, "error": error}


class AccountMismatch(Exception):
    """The login in an account's folder now belongs to a different Muse account than the one recorded for it."""


@dataclass(frozen=True)
class Account:
    name: str
    config_dir: str
    download_dir: str
    projects_root: str
    projects_root_explicit: bool = False
    expect_vm_id: Optional[str] = None

    @property
    def cookies_file(self) -> str:
        return os.path.join(self.config_dir, "cookies.txt")


@dataclass(frozen=True)
class Registry:
    path: str
    accounts: Dict[str, Account] = field(default_factory=dict)
    default: Optional[str] = None
    legacy_account: Optional[str] = None

    @property
    def configured(self) -> bool:
        return bool(self.accounts)


_CURRENT: "contextvars.ContextVar[Optional[Account]]" = contextvars.ContextVar("muse_account", default=None)


def current() -> Optional[Account]:
    """The account the running tool call (or background job) belongs to; None in single-account mode."""
    return _CURRENT.get()


def activate(account: Optional[Account]) -> None:
    """Make `account` current for the rest of this process (command-line use)."""
    _CURRENT.set(account)


# --------------------------------------------------------------------------
# the accounts file
# --------------------------------------------------------------------------

def registry_path() -> str:
    raw = os.environ.get("MUSE_ACCOUNTS_FILE", "").strip()
    return os.path.expanduser(raw or DEFAULT_REGISTRY)


def read_raw(path: Optional[str] = None) -> Dict[str, Any]:
    path = path or registry_path()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise AccountError("BAD_ACCOUNTS", f"The accounts file cannot be read ({path}): {exc}")
    if not isinstance(data, dict):
        raise AccountError("BAD_ACCOUNTS", f"The accounts file must contain a JSON object ({path}).")
    return data


def write_raw(data: Dict[str, Any], path: Optional[str] = None) -> str:
    path = path or registry_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def _expand(value: str) -> str:
    return os.path.expanduser(value)


def _same(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def load_registry() -> Registry:
    """Read the accounts file fresh (it is small), so a change needs no restart. No file means single-account mode."""
    path = registry_path()
    raw = read_raw(path)
    entries = raw.get("accounts")
    if not entries:
        return Registry(path=path)
    if not isinstance(entries, dict):
        raise AccountError("BAD_ACCOUNTS", '"accounts" in the accounts file must be an object of name: settings.')

    base_downloads = _expand(os.environ.get("MUSE_DOWNLOAD_DIR", "~/muse-downloads"))
    env_root = os.environ.get("MUSE_PROJECTS_ROOT", "").strip()
    home = os.path.dirname(os.path.abspath(path))

    accounts: Dict[str, Account] = {}
    for name, entry in entries.items():
        if not isinstance(name, str) or not NAME_RE.match(name):
            raise AccountError("BAD_ACCOUNTS", f"Account name {name!r} is not allowed: use letters, digits, - or _ "
                               "(up to 32 characters, starting with a letter or digit).")
        if any(name.lower() == other.lower() for other in accounts):
            raise AccountError("BAD_ACCOUNTS", f"Account name {name!r} is used twice (names are not case sensitive).")
        if entry is None:
            entry = {}
        if not isinstance(entry, dict):
            raise AccountError("BAD_ACCOUNTS", f"Account {name!r} must be an object.")
        for key in ("config_dir", "download_dir", "projects_root", "expect_vm_id"):
            if entry.get(key) is not None and not (isinstance(entry[key], str) and entry[key].strip()):
                raise AccountError("BAD_ACCOUNTS", f"Account {name!r}: {key} must be text.")
        config_dir = _expand(entry.get("config_dir") or os.path.join(home, "accounts", name))
        download_dir = _expand(entry.get("download_dir") or os.path.join(base_downloads, name))
        if entry.get("projects_root"):
            projects_root, explicit = _expand(entry["projects_root"]), True
        elif env_root:
            projects_root, explicit = _expand(env_root), True
        else:
            projects_root, explicit = download_dir, False
        accounts[name] = Account(name=name, config_dir=config_dir, download_dir=download_dir,
                                 projects_root=projects_root, projects_root_explicit=explicit,
                                 expect_vm_id=(entry.get("expect_vm_id") or None))

    names = sorted(accounts)
    for i, first in enumerate(names):
        for second in names[i + 1:]:
            a, b = accounts[first], accounts[second]
            if _same(a.config_dir, b.config_dir):
                raise AccountError("BAD_ACCOUNTS", f"Accounts {first!r} and {second!r} use the same config_dir; "
                                   "each account needs its own login folder.")
            if _same(a.download_dir, b.download_dir):
                raise AccountError("BAD_ACCOUNTS", f"Accounts {first!r} and {second!r} use the same download_dir; "
                                   "each account needs its own download folder (its download record is kept there).")
    default = raw.get("default")
    legacy = raw.get("legacy_account")
    for label, value in (("default", default), ("legacy_account", legacy)):
        if value is not None and value not in accounts:
            raise AccountError("BAD_ACCOUNTS", f'"{label}" names {value!r}, which is not one of the accounts: '
                               + ", ".join(names))
    return Registry(path=path, accounts=accounts, default=default, legacy_account=legacy)


# --------------------------------------------------------------------------
# choosing an account
# --------------------------------------------------------------------------

def select(name: Any = None, required: bool = True) -> Optional[Account]:
    """The account a call is for. None means single-account mode (no accounts file) or, when `required` is false,
    that no account was named. With several accounts and no default, a call must name one."""
    registry = load_registry()
    named = name.strip() if isinstance(name, str) else name
    if not registry.configured:
        if named not in (None, "", "default"):
            raise AccountError("UNKNOWN_ACCOUNT", f"No accounts file is set up ({registry.path}), so there is only the "
                               "one default account. Create the file with `muse-mcp accounts add NAME`.", accounts=[])
        return None
    names = sorted(registry.accounts)
    if named in (None, ""):
        if registry.default:
            return registry.accounts[registry.default]
        if len(names) == 1:
            return registry.accounts[names[0]]
        if required:
            raise AccountError("ACCOUNT_REQUIRED", "Several Muse accounts are set up, so say which one: pass "
                               "account=<name>. Names: " + ", ".join(names), accounts=names)
        return None
    if not isinstance(named, str):
        raise AccountError("INVALID_ARGUMENT", "account must be a name as text.", accounts=names)
    for known in names:
        if known.lower() == named.lower():
            return registry.accounts[known]
    raise AccountError("UNKNOWN_ACCOUNT", f"No account called {named!r}. Names: " + ", ".join(names), accounts=names)


def tag(result: Any, account: Optional[Account]) -> Any:
    """Say which account answered, on dictionary results (lists keep their shape)."""
    if account is not None and isinstance(result, dict):
        result.setdefault("account", account.name)
    return result


async def call(account: Any, fn: Callable[[], Any], required: bool = True) -> Any:
    """Run one tool call for an account in a worker thread. fn takes no arguments and runs with that account current."""
    try:
        chosen = select(account, required=required)
    except AccountError as exc:
        return exc.result()

    def run() -> Any:
        token = _CURRENT.set(chosen)
        try:
            return tag(fn(), chosen)
        finally:
            _CURRENT.reset(token)

    return await asyncio.to_thread(run)


# --------------------------------------------------------------------------
# listing and checking
# --------------------------------------------------------------------------

def _probe(account: Optional[Account]) -> Dict[str, Any]:
    from .client import MuseClient
    from .config import load_config

    token = _CURRENT.set(account)
    try:
        # wake_wait=0: a check only looks. A sleeping VM is reported as asleep, not woken (and not waited for).
        result = MuseClient(config_loader=lambda: load_config(account), wake_wait=0).status()
    finally:
        _CURRENT.reset(token)
    row: Dict[str, Any] = {"reachable": bool(result.get("ok"))}
    if result.get("ok"):
        row.update(vm_id=result.get("vm_id"), sessions=result.get("session_count"), unread=result.get("unread_count"))
    else:
        row["error"] = result.get("error")
        if isinstance(row["error"], dict) and row["error"].get("code") == "VM_NOT_READY":
            row["asleep"] = True
            row["hint"] = "its Muse VM is asleep or warming up: call muse_wake for this account (any other call wakes it too)"
    return row


def describe(check: bool = False) -> Dict[str, Any]:
    """Every account this server can use. check=True also logs in to each one (in parallel) and reports its Muse id."""
    registry = load_registry()
    rows: List[Dict[str, Any]] = []
    if registry.configured:
        accounts: List[Optional[Account]] = [registry.accounts[n] for n in sorted(registry.accounts)]
    else:
        accounts = [None]
    for account in accounts:
        if account is None:
            from .config import CONFIG_DIR, COOKIES_FILE
            download = _expand(os.environ.get("MUSE_DOWNLOAD_DIR", "~/muse-downloads"))
            row = {"name": "default", "has_login": os.path.isfile(COOKIES_FILE), "config_dir": CONFIG_DIR,
                   "download_dir": download}
        else:
            row = {"name": account.name, "has_login": os.path.isfile(account.cookies_file),
                   "config_dir": account.config_dir, "download_dir": account.download_dir,
                   "projects_root": account.projects_root, "pinned_vm_id": account.expect_vm_id,
                   "is_default": account.name == registry.default}
        rows.append(row)
    if check:
        def one(index: int) -> Dict[str, Any]:
            account = accounts[index]
            return _probe(account)
        with ThreadPoolExecutor(max_workers=min(8, len(accounts))) as pool:
            futures = [pool.submit(one, i) for i in range(len(accounts))]
            for row, future in zip(rows, futures):
                try:
                    row.update(future.result())
                except Exception as exc:                                   # pragma: no cover
                    row.update(reachable=False, error={"code": "GATEWAY_ERROR", "message": str(exc)[:200]})
        seen: Dict[str, str] = {}
        for row in rows:
            vm = row.get("vm_id")
            if not vm:
                continue
            if vm in seen:
                row["warning"] = f"same Muse account as {seen[vm]!r}: two names are using one login"
            else:
                seen[vm] = row["name"]
            pinned = row.get("pinned_vm_id")
            if pinned and pinned != vm:
                row["warning"] = f"this login is a different Muse account than the one pinned ({pinned})"
    reachable = sum(1 for r in rows if r.get("reachable"))
    out: Dict[str, Any] = {
        "ok": True,
        "mode": "accounts file" if registry.configured else "single account (no accounts file)",
        "accounts_file": registry.path,
        "default": registry.default,
        "count": len(rows),
        "accounts": rows,
    }
    if registry.legacy_account:
        out["legacy_account"] = registry.legacy_account
    if check:
        out["reachable"] = reachable
    return out
