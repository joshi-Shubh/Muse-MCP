# Using several Muse accounts with one connection

One `muse-mcp` entry in Claude Desktop can work with any number of Muse accounts. Every tool takes an `account`
argument, and each account keeps its own login, its own downloads and its own projects, so one account can never
read, overwrite or run another's files.

Without an accounts file nothing changes: the server uses one account, set up with `MUSE_CONFIG_DIR`,
`MUSE_DOWNLOAD_DIR` and `MUSE_PROJECTS_ROOT`, exactly as before.

## How it works

- A small file, `accounts.json`, lists the accounts. Default place: `~/.config/muse-mcp/accounts.json` (on Windows
  `C:\Users\<you>\.config\muse-mcp\accounts.json`). Set `MUSE_ACCOUNTS_FILE` to keep it elsewhere. It is read on every
  call, so adding an account needs no restart.
- Each account has three folders: its **login** (`cookies.txt`), its **downloads** (with its own download record and
  usage log) and its **projects root**.
- With two or more accounts, every call must say which one (`account="second"`). A call that forgets gets an error
  that lists the names, so nothing is ever sent to the wrong account by accident. There is no hidden default.
- `muse_accounts` lists the accounts; `muse_accounts(check=true)` logs in to every one and shows its Muse id, chat
  count and unread count, and warns when two names share one login.
- Background jobs (downloads, generate, shots) keep the account they were started for until they finish. Two accounts
  can work at the same time. `MUSE_MAX_JOBS` (default 3) applies to each account on its own.

## Set it up

Run these in PowerShell inside the `muse-mcp` folder (use `.venv\Scripts\muse-mcp.exe` if `muse-mcp` is not found).

**1. Add your existing account.** Point it at the folders you already use, so nothing moves:

```powershell
muse-mcp accounts add main --config-dir C:\Users\you\.config\muse-cli --download-dir D:\muse-downloads --projects-root D:\projects --legacy
```

`--legacy` says that projects made before accounts existed belong to `main`. (Leave `--config-dir` out for a new account;
a folder next to the accounts file is made for it.)

**2. Add the other accounts.** Names use letters, digits, `-` and `_`:

```powershell
muse-mcp accounts add second --download-dir D:\muse-downloads-second --projects-root D:\projects-second
muse-mcp accounts add third  --download-dir D:\muse-downloads-third  --projects-root D:\projects-third
```

Accounts must not share a login folder or a download folder (the command refuses). They may share a projects root:
a project is tied to the first account that imports it.

**3. Save each account's login.** Log in to *that* Muse account in Chrome, keep its muse.ai tab open and focused, then:

```powershell
muse-mcp auth export --account second
```

Always name the account. With several accounts, `auth export` and every other command refuse to run without
`--account NAME`, because an export writes whichever account Chrome is logged in to.

**4. Check and pin.**

```powershell
muse-mcp accounts check --pin
```

This logs in to every account, shows its Muse id and records it. From then on a login that turns out to belong to a
different Muse account is refused before anything is sent, and `auth export` puts the old login back.

**5. Claude Desktop.** Use one `muse` entry. You can drop `MUSE_CONFIG_DIR`: it is not used once the accounts file
exists (each account has its own `config_dir`). Quit and reopen Claude Desktop once.

```json
"muse": {
  "command": "C:\\Users\\you\\muse-mcp\\.venv\\Scripts\\muse-mcp.exe",
  "args": [],
  "env": { "MUSE_MAX_JOBS": "3" }
}
```

## Using it

Tell Claude which account to use, for example: "Use the `second` account and make a 5 second clip of ...". Every
tool result for an account says `"account": "<name>"`, so you can see where it ran. Ask "which Muse accounts are logged
in?" and Claude calls `muse_accounts(check=true)`.

Other commands: `muse-mcp accounts list` (names and folders), `muse-mcp accounts remove NAME` (takes it off the list;
its files stay), `muse-mcp doctor --account NAME`.

## The safety rules

| Rule | Why |
| --- | --- |
| A call names its account when there are several. | A forgotten name is an error, not a guess. |
| One download folder per account. | Muse file paths repeat between accounts; a shared download record would hand one account another's file. |
| A project belongs to one account. | Its takes live in that account's chats. Another account is refused with `ACCOUNT_MISMATCH`. |
| A pinned account refuses a swapped login. | Exporting while Chrome is on the wrong account cannot silently switch an account. |
| `MUSE_VM_ID` and `MUSE_NODE_ID` are ignored with an accounts file. | One shared value would point every account at the same Muse VM. |

## Errors

| Code | Meaning | Fix |
| --- | --- | --- |
| `ACCOUNT_REQUIRED` | Several accounts exist and the call named none. | Pass `account`. The message lists the names. |
| `UNKNOWN_ACCOUNT` | The name is not in the file. | Check `muse-mcp accounts list`. |
| `BAD_ACCOUNTS` | The accounts file is unreadable or two accounts share a folder. | Fix the file; the message says what. |
| `ACCOUNT_MISMATCH` | A project or job belongs to another account, or the saved login is a different Muse account than the pinned one. | Use the named account, or log in to the right one in Chrome and run `auth export --account NAME`. |
| `ACCOUNT_UNBOUND` | A project made before accounts existed has takes, and the file does not say whose it is. | Add `"legacy_account": "<name>"` to the accounts file (or `--legacy` when adding that account). |
| `AUTH_REQUIRED` | That account's login is missing or expired. | `muse-mcp auth export --account NAME`. |

A gateway `502` means that account's Muse VM is asleep (Muse closed) or warming up. Tools wake it by themselves and wait
about 45 seconds; if it is still not up you get `VM_NOT_READY`, and you repeat the call or run `muse_wake` for that
account. To warm several accounts at once, call `muse_wake` for each in the same step. The other accounts are not
affected. `muse-mcp accounts check` marks a sleeping account `ASLEEP` and does not wake it; `muse-mcp wake --account NAME`
does.

## Example file

```json
{
  "legacy_account": "main",
  "accounts": {
    "main":   { "config_dir": "C:\\Users\\you\\.config\\muse-cli", "download_dir": "D:\\muse-downloads", "projects_root": "D:\\projects" },
    "second": { "download_dir": "D:\\muse-downloads-second", "projects_root": "D:\\projects-second" }
  }
}
```

Optional keys: `default` (an account used when a call names none; not recommended), `expect_vm_id` per account (written
by `accounts check --pin`).
