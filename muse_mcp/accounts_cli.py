"""`muse-mcp accounts ...`: set up, list and check several Muse accounts."""

import argparse
import os
import sys
from typing import Any, Dict, List, Optional

from . import accounts


def _fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 2


def _line(row: Dict[str, Any]) -> str:
    login = "login saved" if row.get("has_login") else "NO LOGIN YET"
    extra = ""
    if "reachable" in row:
        if row["reachable"]:
            extra = f"  OK  vm {row.get('vm_id')}  chats {row.get('sessions')}  unread {row.get('unread')}"
        elif row.get("asleep"):
            extra = (f"  ASLEEP  its Muse VM is asleep or warming up (not an error with the login). "
                     f"Wake it: muse-mcp wake --account {row['name']}")
        else:
            error = row.get("error") or {}
            extra = f"  NOT OK  {error.get('code', 'error')}: {error.get('message', '')}"
    flags = " (default)" if row.get("is_default") else ""
    text = f"  {row['name']}{flags}: {login}{extra}"
    if row.get("warning"):
        text += f"\n      WARNING: {row['warning']}"
    return text


def _show(info: Dict[str, Any], paths: bool) -> None:
    print(f"mode: {info['mode']}   accounts file: {info['accounts_file']}")
    if info.get("legacy_account"):
        print(f"legacy_account: {info['legacy_account']}")
    for row in info["accounts"]:
        print(_line(row))
        if paths:
            print(f"      login folder:    {row['config_dir']}")
            print(f"      download folder: {row['download_dir']}")
            if row.get("projects_root"):
                print(f"      projects root:   {row['projects_root']}")
            if row.get("pinned_vm_id"):
                print(f"      pinned to:       {row['pinned_vm_id']}")


def cmd_list(_args: argparse.Namespace) -> int:
    try:
        _show(accounts.describe(check=False), paths=True)
    except accounts.AccountError as exc:
        return _fail(exc.message)
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    try:
        info = accounts.describe(check=True)
    except accounts.AccountError as exc:
        return _fail(exc.message)
    _show(info, paths=False)
    print(f"{info.get('reachable', 0)} of {info['count']} account(s) logged in and reachable.")
    if not args.pin:
        return 0
    raw = accounts.read_raw()
    entries = raw.get("accounts")
    if not entries:
        print("nothing to pin: no accounts file is set up (create one with `muse-mcp accounts add NAME`).")
        return 0
    changed: List[str] = []
    for row in info["accounts"]:
        name, vm = row["name"], row.get("vm_id")
        if not vm or row.get("warning") or row.get("pinned_vm_id"):
            continue
        entries[name] = dict(entries.get(name) or {}, expect_vm_id=vm)
        changed.append(name)
    if changed:
        accounts.write_raw(raw)
        print("pinned: " + ", ".join(changed) + ". A login that later turns out to be a different Muse account is now refused.")
    else:
        print("nothing new to pin.")
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    name = args.name
    if not accounts.NAME_RE.match(name):
        return _fail(f"{name!r} is not a usable account name: use letters, digits, - or _ (up to 32 characters).")
    try:
        raw = accounts.read_raw()
    except accounts.AccountError as exc:
        return _fail(exc.message)
    registry_file = accounts.registry_path()
    original: Optional[str] = None
    if os.path.isfile(registry_file):
        with open(registry_file, encoding="utf-8") as fh:
            original = fh.read()
    entries = raw.setdefault("accounts", {})
    if any(known.lower() == name.lower() for known in entries):
        return _fail(f"an account called {name!r} already exists.")
    entry: Dict[str, Any] = {}
    for key, value in (("config_dir", args.config_dir), ("download_dir", args.download_dir),
                       ("projects_root", args.projects_root)):
        if value:
            entry[key] = os.path.abspath(os.path.expanduser(value))
    entries[name] = entry
    if args.default:
        raw["default"] = name
    if args.legacy:
        raw["legacy_account"] = name
    path = accounts.write_raw(raw)
    try:
        registry = accounts.load_registry()
    except accounts.AccountError as exc:
        if original is not None:
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(original)
        else:
            os.remove(path)
        return _fail(exc.message)
    account = registry.accounts[name]
    os.makedirs(account.config_dir, exist_ok=True)
    print(f"added account {name!r} to {path}")
    print(f"  login folder:    {account.config_dir}")
    print(f"  download folder: {account.download_dir}")
    print(f"  projects root:   {account.projects_root}")
    if os.path.isfile(account.cookies_file):
        print(f"  a login is already saved there. Next: muse-mcp accounts check --pin")
    else:
        print(f"Next: log in to this account in Chrome, then run: muse-mcp auth export --account {name}")
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    try:
        raw = accounts.read_raw()
    except accounts.AccountError as exc:
        return _fail(exc.message)
    entries = raw.get("accounts") or {}
    match = [n for n in entries if n.lower() == args.name.lower()]
    if not match:
        return _fail(f"no account called {args.name!r}.")
    name = match[0]
    entries.pop(name)
    for key in ("default", "legacy_account"):
        if raw.get(key) == name:
            raw.pop(key)
    accounts.write_raw(raw)
    print(f"removed {name!r} from the accounts file. Its login, downloads and projects were left where they are.")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="muse-mcp accounts", description="Set up and check several Muse accounts.")
    sub = parser.add_subparsers(dest="op", required=True)
    sub.add_parser("list", help="show the accounts and where each keeps its files").set_defaults(fn=cmd_list)
    p = sub.add_parser("check", help="log in to every account and show its Muse id")
    p.add_argument("--pin", action="store_true", help="remember each account's Muse id so a wrong login is refused later")
    p.set_defaults(fn=cmd_check)
    p = sub.add_parser("add", help="add an account")
    p.add_argument("name")
    p.add_argument("--config-dir", help="folder for this account's login (default: next to the accounts file)")
    p.add_argument("--download-dir", help="folder for this account's downloads")
    p.add_argument("--projects-root", help="folder holding this account's projects")
    p.add_argument("--default", action="store_true", help="use this account when a call names none (not recommended)")
    p.add_argument("--legacy", action="store_true",
                   help="projects made before accounts existed belong to this account")
    p.set_defaults(fn=cmd_add)
    p = sub.add_parser("remove", help="remove an account from the list (files are kept)")
    p.add_argument("name")
    p.set_defaults(fn=cmd_remove)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
