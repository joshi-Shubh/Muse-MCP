# Repository Guidelines

## Project overview

`muse-mcp` is a local stdio MCP server (FastMCP, Python 3.10+) that drives a personal muse.ai agent. It talks to Muse's
internal, unversioned gateway directly. Protocol drift is expected: handle it by re-deriving behaviour from a current
web bundle (see `docs/PROTOCOL.md`), never by inventing payloads or crypto modes.

Three layers: core tools (`server.py`, `client.py`), the media layer (`download.py`) and the shot runner (`shots.py`).
Several Muse accounts are supported through `accounts.py` (see below).
The command-line client (`cli.py`) and transport (`muse.py`) sit at the repository root and are also reachable as
`muse-mcp <command>` through `muse_mcp/cli.py`.

## Architecture and data flow

1. `muse_mcp/server.py` registers the tools. `download.register_download` adds the six media tools and loads
   `shots.register_shots` inside a try/except, so a shot-runner import problem never takes the download tools down.
2. Every tool opens its own `Gateway` (from `muse.py`): HTTPS login with a Chrome TLS fingerprint, then a Noise
   (`Noise_XX_25519_AESGCM_SHA256`) WebSocket to the shared gateway host. Requests use protobuf descriptors
   (`desc0.bin`, `desc1.bin`) and `routes.json`.
3. Genuine replies are found by polling scoped chat history: an assistant event with a new sequence number and an
   empty `reply_to_message_id`. Do not rely on the live stream shape.
4. Files are read with `fs.stat` / `fs.read` only. The media layer never writes to the Muse VM except by sending chat
   messages.

## Conventions

- Keep one logical frame consumer per Noise connection and never share a `Gateway` across concurrent calls.
- Tools are `async` and run blocking work with `asyncio.to_thread`. Background work uses threads guarded by
  `_JOBS_LOCK`; one generate job per chat (`_claim_slot`), at most `MUSE_MAX_JOBS` overall.
- Accounts: `accounts.py` reads `accounts.json` (absent = single-account mode, behaviour unchanged). Every tool takes
  `account` and runs through `accounts.call(account, fn)`, which picks the account and runs `fn` in a worker thread with it
  in a context variable (`accounts.current()`). Everything per-account reads that variable: `config.load_config`,
  `download.download_dir/projects_root` (so the manifest and usage log too), `_new_job`, `_claim_slot`, `shots._check_account`.
  Threads you start must copy the context (`download._spawn` does). Never read `MUSE_DOWNLOAD_DIR`, `MUSE_PROJECTS_ROOT` or
  `MUSE_CONFIG_DIR` directly in new code: go through those helpers. Muse file paths repeat between accounts, so a download
  record shared by two accounts would be a data bug.
- Every connection goes through `MuseClient._open_gateway` (via `_gateway`), which is where a sleeping VM (HTTP 502/503/504,
  `muse.vm_not_ready`) is woken and waited for (`MUSE_WAKE_WAIT_SECONDS`). Do not open a `Gateway` anywhere else (the old command line's `cli.connect` uses it too), and do not
  retry `VMNotReady` in a loop: it has already waited. A read-only look (`accounts._probe`) passes `wake_wait=0`.
- `shots.json` is changed only through `shots._mutate` (re-entrant lock, temp file plus `os.replace`).
- Output stays inside `MUSE_PROJECTS_ROOT` or the download folder; paths that escape are refused. Never overwrite a
  file and never delete one (a re-made take moves its old file to `_superseded/`).
- Approvals (`muse_stage_approve`, `user_ok`) must carry the user's own words. Code and agents never invent them.
- Errors are structured (`code`, `message`). Add a code rather than raising raw exceptions out of a tool.
- Fetch access and gateway tokens on every connection; only cookies persist. Never log or commit secrets.
- Writes to Muse (`muse_send`, `muse_generate`, `muse_shot_run`) act as the user. Do not loop them.

## Commands

```bash
uv venv && uv pip install --python .venv/bin/python -r requirements.txt -e .
python -m unittest discover -s tests          # 218 tests, mocked Muse, about 70-80 s
python tests/test_shots.py FullProjectTests   # one class (run the file by path)
muse-mcp doctor                               # needs auth: muse-mcp auth export
python scripts/smoke_test.py                  # read-only live check
```

On Windows the interpreter is `.venv\Scripts\python.exe`.

## Testing

`tests/test_accounts.py` covers several accounts (isolation, binding, the login guard, the command line, the stdio tool
layer); tests that call tools must not see a real accounts file, so `Base.setUp` points `MUSE_ACCOUNTS_FILE` at a missing file.
`tests/test_mcp.py`, `tests/test_muse.py` and `tests/test_cli.py` cover the core and the command-line client; `tests/test_v2.py` the media layer; `tests/test_shots.py`
the shot runner, including whole-ad load tests against a simulated Muse. There is no automated live integration
test, so do not claim live coverage. Tests that need a real prompt file use the `MUSE_TEST_V9B_FILE` environment
variable and are skipped without it. The `Fast` test base class caps `time.sleep` at 0.03 s for the whole process:
use `threading.Event().wait(seconds)` when a test needs a real delay.

## Important files

- `muse_mcp/shots.py`: prompt parser, message builder, verdict parser, MP4 probe, take runner, recovery, review.
- `muse_mcp/download.py`: paths and settings, downloader with retries, job machinery, chat guard and queue, attachments.
- `muse.py`, `cli.py`, `routes.json`, `desc*.bin`: transport and protocol inputs. Keep close to their original
  behaviour; `routes.json` and the descriptors are runtime inputs, not build output.
- `docs/PROTOCOL.md`: update it when a route or wire behaviour changes.
- `docs/SHOT_RUNNER.md`: prompt-file format, gates, recovery.
- `update.ps1`, `update.sh`: updaters for people who installed an older version (Git clone or ZIP). They repeat the install commands of `install.sh` and Step 4 of `docs/SETUP_GUIDE.md`: change them together. Neither has an automated test; after a change, run `bash update.sh` in a stale checkout (a stub `uv` on the PATH is enough).
