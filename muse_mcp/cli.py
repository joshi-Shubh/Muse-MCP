"""Console dispatch: no arguments runs MCP; legacy commands remain setup helpers.

`--account NAME` (anywhere on the line) picks the Muse account for a command when an accounts file is set up.
`muse-mcp accounts ...` manages the accounts themselves.
"""

import sys
from typing import List, Optional, Sequence, Tuple


def _pop_account(args: List[str]) -> Tuple[Optional[str], List[str]]:
    rest: List[str] = []
    account: Optional[str] = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--account" and i + 1 < len(args):
            account = args[i + 1]
            i += 2
            continue
        if arg.startswith("--account="):
            account = arg.split("=", 1)[1]
            i += 1
            continue
        rest.append(arg)
        i += 1
    return account, rest


def main(argv: Optional[Sequence[str]] = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    account, args = _pop_account(args)
    if args and args[0] == "accounts":
        from .accounts_cli import main as accounts_main
        sys.exit(accounts_main(args[1:]))
    if not args or args[0] == "server":
        if account:
            print("error: --account is not used by the server; every tool call names its account instead.", file=sys.stderr)
            sys.exit(2)
        from .server import main as server_main
        server_main()
        return
    if "-h" not in args and "--help" not in args:
        from . import accounts
        try:
            accounts.activate(accounts.select(account, required=True))
        except accounts.AccountError as exc:
            message = exc.message
            if exc.code == "ACCOUNT_REQUIRED":
                message = ("Several Muse accounts are set up, so say which one: add --account NAME. Names: "
                           + ", ".join(exc.accounts or []))
            print(f"error: {message}", file=sys.stderr)
            sys.exit(2)
    if args[0] == "doctor":
        args[0] = "status"
    original = sys.argv
    try:
        sys.argv = [original[0]] + args
        from cli import main as legacy_main
        legacy_main()
    finally:
        sys.argv = original


if __name__ == "__main__":
    main()
