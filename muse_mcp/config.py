"""Local configuration shared by the legacy CLI and muse-mcp."""

import json
import os
import secrets
from typing import Any, Dict

from . import accounts


CONFIG_DIR = os.path.expanduser(os.environ.get("MUSE_CONFIG_DIR", "~/.config/muse-cli"))
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
COOKIES_FILE = os.path.join(CONFIG_DIR, "cookies.txt")


def load_config(account: Any = None) -> Dict[str, Any]:
    """Load compatible muse-cli state and persist a device id if needed.

    With an accounts file the login folder is the chosen account's own (`account`, or the one the running call
    belongs to) and nothing is taken from MUSE_VM_ID / MUSE_NODE_ID, which would otherwise be shared by every
    account. Without one this is the single-account behaviour it always was.
    """
    acct = account if account is not None else accounts.current()
    if acct is None:
        config_dir, config_file, cookies_file = CONFIG_DIR, CONFIG_FILE, COOKIES_FILE
    else:
        config_dir = acct.config_dir
        config_file = os.path.join(config_dir, "config.json")
        cookies_file = os.path.join(config_dir, "cookies.txt")

    cfg: Dict[str, Any] = {}
    if os.path.exists(config_file):
        with open(config_file, encoding="utf-8") as fh:
            loaded = json.load(fh)
        if not isinstance(loaded, dict):
            raise ValueError("Muse config must contain a JSON object")
        cfg = loaded

    changed = False
    if acct is None:
        cfg.setdefault("cookies_file", cookies_file)
        if "vm_id" not in cfg and os.environ.get("MUSE_VM_ID"):
            cfg["vm_id"] = os.environ["MUSE_VM_ID"]
        if "node_id" not in cfg:
            cfg["node_id"] = os.environ.get("MUSE_NODE_ID") or secrets.token_hex(8)
            changed = True
    else:
        cfg["cookies_file"] = cookies_file          # always this account's own login, whatever the file says
        cfg["account"] = acct.name
        if acct.expect_vm_id:
            cfg["expect_vm_id"] = acct.expect_vm_id
        if "node_id" not in cfg:
            cfg["node_id"] = secrets.token_hex(8)
            changed = True
    if changed:
        os.makedirs(config_dir, exist_ok=True)
        derived = () if acct is None else ("account", "expect_vm_id", "cookies_file")
        with open(config_file, "w", encoding="utf-8") as fh:
            json.dump({k: v for k, v in cfg.items() if k not in derived}, fh, indent=2)
    return cfg


def resolve_thread(config: Dict[str, Any], thread: Any) -> Any:
    """Resolve an optional configured alias without requiring aliases."""
    if thread is None:
        return None
    if not isinstance(thread, str) or not thread.strip():
        raise ValueError("thread must be a non-empty session ID or alias")
    aliases = config.get("aliases", {})
    if isinstance(aliases, dict) and thread in aliases:
        resolved = aliases[thread]
        if not isinstance(resolved, str) or not resolved.strip():
            raise ValueError("configured thread alias does not contain a session ID")
        return resolved
    return thread
