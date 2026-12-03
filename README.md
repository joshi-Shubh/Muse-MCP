# muse-mcp

`muse-mcp` is a local, stdio [Model Context Protocol](https://modelcontextprotocol.io/) server that lets an AI
client such as Claude Desktop drive a personal [Muse](https://muse.ai/) agent. It runs on your own computer, opens
no network port, and uses your own Muse login.

It has three layers:

| Layer | What it does |
| --- | --- |
| **Core tools** (6) | Send messages, read chats and the feed, list side chats, call one validated gateway route (off by default). |
| **Media layer** (6) | When Muse makes an image or video, find the file in the chat and save it to your PC: lossless PNG for images, nothing overwritten, a manifest and a usage log. |
| **Shot runner** (6) | Reads a prompt file for a video ad (references, keyframes, clips), runs one shot at a time in the project's own Muse chat, records every take, enforces approval gates and recovers late files. |

Muse's gateway is an internal, unversioned API and can change without notice. If calls suddenly fail across the
board, re-derive behaviour from a current Muse web bundle (see `docs/PROTOCOL.md`) instead of guessing.

## Status

- 154 automated tests pass on Linux (2 more need a real prompt file and are skipped without one), using mocked
  gateways and a simulated Muse. `.github/workflows/tests.yml` runs them on Linux, Windows and macOS for every push.
- **Not yet proven against the real Muse:** generated reference images, a keyframe with two references, clips that
  inherit references, a whole ad through the queue, late-file recovery after a real timeout, the `user_ok` retake path.
- A shot take that was running when the server stopped is marked `timeout` (interrupted) after a minute, and
  `muse_shot_recover` can fetch its file from Muse's chat. It is not yet proven against a real restart.
- Muse often returns a 10-second clip when 5 seconds were asked, and every clip carries an audio track. The record
  stores the measured length; removing the track is not built.

## Install

**New to the command line? Follow [docs/SETUP_GUIDE.md](docs/SETUP_GUIDE.md).** It explains every step for Windows (and
macOS in short), from installing `uv` to connecting Claude Desktop, with the check to make after each step and fixes
for common errors. The section below is the short version for developers.

Requires Python 3.10+ and Chrome. Node.js is needed once, for the cookie export.

**macOS / Linux**

```bash
git clone https://github.com/joshi-Shubh/Muse-MCP.git muse-mcp
cd muse-mcp
./install.sh            # uv + virtualenv + package + ~/bin/muse-mcp launcher + agent skill
```

**Windows (PowerShell)** (or any platform, without the script)

```powershell
git clone https://github.com/joshi-Shubh/Muse-MCP.git muse-mcp
cd muse-mcp
uv venv
uv pip install --python .venv\Scripts\python.exe -r requirements.txt
uv pip install --python .venv\Scripts\python.exe -e .
```

On macOS/Linux the interpreter is `.venv/bin/python`. Without `uv`, create a virtualenv with `python -m venv .venv`
and use `.venv\Scripts\pip` (Windows) or `.venv/bin/pip` for the same two installs. This installs the `muse-mcp`
command. Pillow is included; it is what saves generated images as lossless PNG.

## Authenticate

1. Log in to <https://muse.ai/> in Chrome and keep a Muse tab open and focused.
2. `npm i -g agent-browser` (once; reads the logged-in Chrome session).
3. `muse-mcp auth export`, then `muse-mcp doctor`.

`doctor` only checks authentication and Muse status; it never exports cookies. When authentication expires, repeat
step 3. Cookies are stored in `~/.config/muse-cli/cookies.txt` (mode 0600; on Windows
`C:\Users\<you>\.config\muse-cli\cookies.txt`). That folder name is kept for compatibility with earlier setups; set
`MUSE_CONFIG_DIR` to use another folder. Access and gateway tokens are fetched per connection and never stored. A
manual Netscape or `name=value; ...` cookie file also works if it contains `hatch_sess`.

## Connect an MCP client

The client starts the server as a child process. For Claude Desktop add this to `claude_desktop_config.json`
(adjust the paths, restart the app after any change; the server loads its code once at start):

```json
{
  "mcpServers": {
    "muse": {
      "command": "C:\\Users\\you\\muse-mcp\\.venv\\Scripts\\muse-mcp.exe",
      "args": [],
      "env": {
        "MUSE_DOWNLOAD_DIR": "D:\\muse-downloads",
        "MUSE_PROJECTS_ROOT": "D:\\projects",
        "MUSE_MAX_JOBS": "3"
      }
    }
  }
}
```

On macOS/Linux the command is `/path/to/muse-mcp/.venv/bin/muse-mcp`. `mcp-config.example.json` has the minimal
form. All `env` keys are optional (see Configuration).

## Tools

**Core**

| Tool | Purpose |
| --- | --- |
| `muse_status(raw=false)` | Authentication, a compact VM health summary, identity, session count, unread state. `raw=true` returns Muse's full health payload (about 90 KB). |
| `muse_threads(include_archived=false)` | Side chats with `session_id`, title, pinned/archived flags. |
| `muse_send(message, thread=None, wait_seconds=90, fire_and_forget=false)` | Send to the main chat or a side chat (session ID or alias) and wait for the genuine reply. A timeout confirms the message was sent; it never cancels Muse's task. |
| `muse_history(thread=None, limit=20, raw=false)` | Chat events with sequence, role, text and timestamps. |
| `muse_feed(limit=None, raw=false)` | Feed units with titles, content and source metadata. |
| `muse_raw(method, body=None, path_params=None, query_params=None, timeout=30)` | One route from `routes.json`. Disabled unless `MUSE_MCP_ENABLE_RAW=1`. |

**Media**

| Tool | Purpose |
| --- | --- |
| `muse_download(path, wait_seconds=60, force=false, dest=None, save_as=None)` | Save one Muse file to the PC (read-only on Muse). |
| `muse_generate(prompt, thread=None, ..., attach=None, queue_minutes=0)` | Send a prompt, watch the chat, save every announced file. Up to 6 reference attachments. |
| `muse_collect(thread=None, since_seq=0, ...)` | Save announced media not yet on disk, for example after a timeout. |
| `muse_job_status(job_id=None, wait_seconds=0)` | One background job, or all of them. |
| `muse_new_chat(title)` | Reuse or create a chat with that exact title. |
| `muse_usage_log(limit=20)` | Timing summary from `muse_usage_log.jsonl`. |

**Shot runner**

| Tool | Purpose |
| --- | --- |
| `muse_project_import(project, prompt_file, label=None, chat=None, replace=false)` | Parse a prompt file into `shots.json`. Local only, sends nothing. |
| `muse_shot_run(project, kind, shot, take=None, fix=None, user_ok=None, ...)` | Make one take of a `ref`, `keyframe` or `clip`. |
| `muse_shot_recover(project, kind, shot, take=None, watch_minutes=3)` | Fetch the file of a take that timed out or came back empty. |
| `muse_shot_review(project, kind, shot, take, verdict=None, ...)` | Record a PASS / CONDITIONAL / FAIL review, usable seconds and the selected take. |
| `muse_stage_approve(project, stage, user_quote="", approved=true)` | Open a gate with the user's own words. |
| `muse_shots_status(project)` | The whole project, with the next step. |

Every failure returns a structured `code` and message, for example `AUTH_REQUIRED`, `VM_UNAVAILABLE`, `TIMEOUT`,
`CHAT_BUSY`, `STOP_REFS`, `TAKE_EXISTS`. The full list is in `docs/DEVELOPER_GUIDE.pdf` (section 12).

## Making an ad

1. Put a prompt file in `<MUSE_PROJECTS_ROOT>/<project>/` and import it: `muse_project_import`.
2. Run the references (Step 0), review them, get the user's approval, `muse_stage_approve("refs", ...)`.
3. Run the keyframes (Step 1), review, approve with `"keyframes"`.
4. Run the clips (Step 2, two takes each), review, select one take per clip.
5. `muse_shots_status` shows every take, stale clips and the usable seconds.

Nothing is deleted or overwritten: a re-made take moves its old file to `_superseded/`. After one retake the next
needs `user_ok=`, the user's own words. The prompt-file format, gates and recovery rules are in
[`docs/SHOT_RUNNER.md`](docs/SHOT_RUNNER.md).

## Configuration

| Variable | Default | Effect |
| --- | --- | --- |
| `MUSE_CONFIG_DIR` | `~/.config/muse-cli` | Folder of `cookies.txt` and `config.json`. |
| `MUSE_VM_ID`, `MUSE_NODE_ID` | auto | Use a specific VM or device id. |
| `MUSE_MCP_ENABLE_RAW` | off | `1` enables `muse_raw`. |
| `MUSE_DOWNLOAD_DIR` | `~/muse-downloads` | Byte-exact originals, `.muse_manifest.json`, `muse_usage_log.jsonl`. |
| `MUSE_DOWNLOAD_MAX_BYTES` | `0` (no limit) | Refuse larger files. |
| `MUSE_PROJECTS_ROOT` | the download folder | Root for project folders, `dest` and `attach` paths. |
| `MUSE_MAX_JOBS` | `3` | Most generate jobs at once. |

`config.json` in the config folder may hold `node_id`, `vm_id`, `enable_raw` and `aliases`
(`{"aliases": {"name": "session-id"}}`) so a side chat can be addressed by name.

## Safety

- stdio only: no listening socket. Your login stays on your machine, and credential-shaped fields are redacted
  from results. `muse_raw` is off by default.
- The media layer only reads Muse files. Output goes only inside `MUSE_PROJECTS_ROOT` (or the download folder),
  and escaping paths are refused. Existing files are never overwritten.
- The shot runner's gates open only with the user's own words, recorded with a timestamp.
- Sends act as you in your own Muse agent. Do not loop them, and respect Muse's rate limits.
- Never commit `cookies.txt`, `config.json` or HAR captures (see `.gitignore`).

## Development

```bash
python -m unittest discover -s tests          # 154 tests, no Muse account needed (about 70-80 s)
muse-mcp doctor                               # after authenticating
python scripts/smoke_test.py                  # read-only live check
```

There is no automated live integration test. The smoke script only connects, reads identity and status, lists
sessions and reads a small history window.

Two of the tests create symlinks to prove that links leading outside the projects folder are refused. On Windows
without Developer Mode or administrator rights Windows will not create symlinks, so those two tests are reported as
skipped (the rest of each test still runs). Turn on Developer Mode to run them.

## Layout

```text
muse_mcp/server.py     FastMCP app and the six core tools
muse_mcp/client.py     core client: status, threads, send, history, feed, raw, redaction
muse_mcp/config.py     config folder, node id, chat aliases
muse_mcp/download.py   media layer: downloader, jobs, chat guard, attachments, usage log
muse_mcp/shots.py      shot runner: prompt parser, shots.json, messages, review, approval, recovery
muse.py, cli.py        gateway transport and the command-line client (also behind `muse-mcp <command>`)
routes.json, desc*.bin gateway route table and protobuf descriptors
docs/                  developer guide, overview, shot runner notes, protocol notes
skills/muse-mcp/       agent-facing runbook
tests/                 unit tests with mocked gateways
```

## Documentation

- [`docs/DEVELOPER_GUIDE.pdf`](docs/DEVELOPER_GUIDE.pdf): clone to first ad, architecture, every tool, errors, testing, troubleshooting.
- [`docs/GENERAL_OVERVIEW.pdf`](docs/GENERAL_OVERVIEW.pdf): plain-language overview for non-developers.
- [`docs/SHOT_RUNNER.md`](docs/SHOT_RUNNER.md): prompt-file format, gates, recovery.
- [`docs/PROTOCOL.md`](docs/PROTOCOL.md): reverse-engineered gateway notes.

## Credits and licence

MIT licensed; see `LICENSE`. The gateway transport, route table, command-line client and the original six tools are
open-source code written by other people, and their copyright and permission notice is part of `LICENSE` and must
stay with any copy. The media layer, the shot runner and their tests were added by Shubh.
