# Changelog

## 0.3.6

CI on the 0.3.5 commit failed on one job (macOS, Python 3.12): `test_whole_ad_synthetic` found an extra `K14_2.mp4` in
`clips/`. That was a real weakness, not only a flaky test.

- **A take could save the previous take's file as its own.** The runner finds a take's file by scanning Muse's messages
  for `workspace/...` paths, and that includes the `Saved to: ...` line. When that line for take N landed after take N+1
  had already been sent (the chat slot is released as soon as N has its file), take N+1 saw it as one of its own files:
  it saved it as an extra `_2` copy, and when the stale line sorted first it could save it under its own name. Forced in
  the tests, `woman.png` came out with an extra `woman_2.png` beside it. A take now ignores a text line that only names
  a file an earlier request in the same chat already received. A media item (`delta.presentation`) with that path still
  counts, so a file Muse makes again under the same name is not lost.
- **Why CI caught it and nothing live did.** The simulated Muse in the tests sends its three messages 0.03 s apart and a
  take ends 0.1 s after its file; a starved thread on a slow runner is enough. Live, a take ends 25 seconds after its
  file, so the line would have to be that late. I have not seen it happen live; the guard is for when it does.
- Scope: only the shot runner uses the guard (`skip_earlier_mentions`). `muse_generate` and `muse_collect` behave as
  before. `muse_shot_recover` already ignored paths other takes use.
- Not covered: a take's own file that arrives after that take has ended (see `LATE_FILE_POSSIBLE` and
  `muse_shot_recover`); the next take in the chat can still see that file as a media item.
- Tests: 2 new (a late `Saved to` line is not taken as the next shot's file, which fails on 0.3.5 with the extra
  `woman_2.png`; a text line naming an earlier file is ignored but a media item is not). 275 in total.

## 0.3.5

Found by running the rest of the shot runner live: references made by Muse, a keyframe with two references, a clip that
inherits them, a late file after a timeout, the second-retake gate and a wake of a sleeping VM.

- **A half-written verdict was kept as it was.** Muse writes a long reply in place, so the verdict message can still be
  a few words long when the file lands. 0.3.4 looked at that message once and never read it again, so the stored text of
  four takes was cut off in the middle of a sentence (one also lost its size). The verdict word itself was intact. A
  reply that Muse has written further since the last look is now taken again; one that has not grown is not taken twice.
- **Wording.** The `RETAKE_LIMIT` message read "it is It is the user's call"; fixed. The 0.3.4 notes said Muse posts the
  verdict, then the file, then a separate `Saved to` line. Seen again: the verdict message always comes first, but the
  `Saved to` line is sometimes part of it. `docs/SHOT_RUNNER.md` now says so.
- Tests: 2 new (a reply written further after the first look is read again; one that does not grow is not taken twice);
  the simulated Muse can now rewrite a message in place (273 in total).
- Checked live on the 0.3.4 code, in a second scratch project: references made by Muse, a keyframe with two attached
  references, a clip that starts from its keyframe and inherits the references, the second-retake gate (refused, then
  accepted with the user's words), a late file fetched with `muse_shot_recover` 7.5 seconds after a deliberate timeout,
  and an ordinary tool call waking a sleeping VM. The 0.3.5 fix itself has so far only run against the tests.

## 0.3.4

Two bugs that a real ad (7 keyframes, 12 clip takes) found in the shot runner. The tests with a simulated Muse had not
caught either one, because the simulation was not like the real Muse in these two places.

- **Attached images over about 48 KB failed.** Every request is encrypted in one piece and the Noise protocol allows at
  most 65 535 bytes per message, so any take that attached an image (a keyframe PNG is a few MB) ended with
  `GATEWAY_ERROR ... less or equal 65535 bytes`. The error came from the client itself; nothing reached Muse. A request
  that does not fit is now split into numbered pieces (`chunk_index` / `total_chunks` of the transport frame that was
  already there). A request that fits still goes out as one unchanged message. Checked live: a 2.3 MB attachment was
  accepted by Muse and the keyframe was made.
- **Muse's verdict was thrown away and every take waited two extra minutes.** Muse writes its reply in this order: the
  verdict line (`Y04 take 2 - PASS ...`), then the file, then a `Saved to: ...` line. The runner kept only the latest
  reply, so it stored `UNKNOWN` and then waited out the whole 120 second verdict grace period for a verdict that had
  already arrived. It now keeps the verdict reply and ends the take as soon as the file has landed. Checked live: a
  keyframe retake in an idle chat took 55 seconds (the same kind of take took about 160 seconds before), and
  `muse_shots_status` showed `muse: PASS`. That is one sample.
- Takes recorded by 0.3.3 keep `muse: UNKNOWN`. Muse did grade them; the real verdicts are in `muse_history`. Nothing is
  rewritten.
- Tests: the simulated Muse now answers in the real order (verdict, file, `Saved to`). New tests cover splitting a large
  request (size limit, order, distinct chunk ids, a real Noise round trip of 1.5 MB) and keeping the verdict when the
  `Saved to` line comes last.
- `docs/SHOT_RUNNER.md`: batching timings from the live run, the real order of Muse's reply, and a note that a clip can
  come back longer than asked (one 5 second request came back as 10.0 seconds; the runner records the measured length).

## 0.3.3

A way to update for people who already installed an older version, and the outdated PDF guides are gone.

- **`update.ps1` (Windows) and `update.sh` (macOS/Linux).** One command updates an existing install: `git pull` for a
  Git clone, or the newest version from GitHub copied over the folder for a ZIP install. It then reinstalls the
  packages, prints the old and the new version, and reminds you to restart Claude Desktop. The Windows script refuses to
  run while Claude Desktop has the server running, because Windows cannot replace a running program. Your Muse login
  and `accounts.json` live outside the folder and are not touched.
- `docs/SETUP_GUIDE.md` ("How to update later", Troubleshooting, macOS) and the README describe the new command, and
  how to fetch the script once if your folder predates it.
- The outdated 0.2.3 PDF guides and their README links were removed. `docs/SETUP_GUIDE.md` is the guide.

## 0.3.2

The command-line commands now cope with a sleeping Muse VM too.

- `muse-mcp doctor`, `status`, `threads`, `send`, `history`, `raw` and the other command-line commands used to open their
  own connection and crashed with a traceback on a 502. They now go through the same door as the tools: the VM is woken
  and waited for (progress goes to stderr, e.g. "The Muse VM is asleep or warming up ..."), and if it is still not up they
  end with `not ready: ...` and exit code 5.
- They also refuse, before sending anything, a login that has turned into a different Muse account than the pinned one
  (`account mismatch: ...`, exit code 2). Before, only the MCP tools did.
- Any other connection problem (no network, DNS) is one `error: ...` line instead of a traceback; `MUSE_DEBUG=1` brings
  the full trace back.

## 0.3.1

A sleeping Muse VM no longer ends a call with a vague `GATEWAY_ERROR`.

- **Auto-wake.** When the gateway refuses a connection with a 502/503/504 (the VM is asleep or warming up), the client
  asks Muse to wake it (`POST /api/hatch/vm/wake`, as the Muse web app does) and retries every 5 seconds for up to
  `MUSE_WAKE_WAIT_SECONDS` (default 45, `0` turns waking off, at most 120). It covers every tool, including background
  jobs and reconnects in the middle of a job. A bad login or a bad request is never retried or mistaken for sleep.
- **`VM_NOT_READY`** replaces `GATEWAY_ERROR` when the VM is still not up after the wait: it says so, includes
  `retry_after_seconds` and what Muse answered to the wake request (`wake_response`, redacted), and the same call can
  simply be repeated.
- **`muse_wake(wait_seconds=45, account=None)`**: wake an account and wait until it is connected; tells whether it had
  been asleep. `muse-mcp wake [--wait SECONDS] --account NAME` does the same from the command line (and now waits;
  it used to send one request and print the answer).
- `muse_accounts(check=true)` and `muse-mcp accounts check` only look: a sleeping account shows as `asleep` / `ASLEEP`
  with the command that wakes it, instead of a failed login.
- Checked once against a live sleeping VM: the wake request answers HTTP 200 `{"status": "wake_requested"}` and the VM
  accepted connections about 18 seconds later. That is one sample, so the 45 second default is a margin, not a measured limit.

## 0.3.0

One connection can now serve any number of Muse accounts. Without an accounts file nothing changes.

- **`accounts.json`** (default `~/.config/muse-mcp/accounts.json`, or `MUSE_ACCOUNTS_FILE`) lists the accounts. Each has its
  own login folder, download folder and projects root. It is read on every call, so adding an account needs no restart.
- **Every tool takes `account`** (all but the new `muse_accounts`). With two or more accounts a call must name one, or it
  returns `ACCOUNT_REQUIRED` with the names; there is no hidden default. Dictionary results say which account answered.
  The six core tools are now `async` and run in worker threads, so a long `muse_send` on one account no longer holds up
  calls for another.
- **New tool `muse_accounts(check=false)`**: lists the accounts; `check=true` logs in to each in parallel and reports its
  Muse id, chat count and unread count, and flags two names that share one login.
- **Accounts cannot mix.** Each account has its own download record (`.muse_manifest.json`; Muse file paths repeat between
  accounts, so a shared one could hand back another account's file) and usage log. Background jobs keep the account they
  started for. `MUSE_MAX_JOBS` counts each account on its own. A shot project is tied to the account that imported it
  (`ACCOUNT_MISMATCH` for any other); projects from before accounts are claimed by `legacy_account`, or by first use when
  they have no takes (`ACCOUNT_UNBOUND` otherwise). `muse_job_status` lists and guards by account.
- **A swapped login is refused.** `muse-mcp accounts check --pin` records each account's Muse id. After that a login that
  belongs to a different Muse account fails with `ACCOUNT_MISMATCH` before anything is sent, and `auth export` restores the
  previous login instead of keeping the wrong one. (An `auth export` without naming the account used to overwrite the
  single login with whatever account Chrome was on.)
- **Command line.** `--account NAME` works on every command (anywhere on the line); with several accounts a command
  without it refuses to run. New `muse-mcp accounts add | list | check [--pin] | remove`. Messages that ask you to log in
  again name the account.
- With an accounts file `MUSE_VM_ID` and `MUSE_NODE_ID` are ignored (one shared value would point every account at the same
  VM), and a `cookies_file` entry inside an account's `config.json` cannot point at another account's login.
- New `docs/MULTI_ACCOUNT.md`, a section in `docs/SETUP_GUIDE.md`, runbook and README updates.
- 64 new tests (218 in total), including a real stdio run with two accounts. The older tests are now immune to an
  accounts file on the machine running them.

## 0.2.3

- **Windows login export: decoding fixed.** After the 0.2.2 fix, `muse-mcp auth export` stopped with
  `UnicodeDecodeError: 'charmap' codec can't decode byte 0x9d` and then `TypeError: the JSON object must be str, bytes or
  bytearray, not NoneType`. `agent-browser` prints UTF-8 but Windows decoded its output with the cp1252 code page. The
  output is now read as UTF-8 (a bad byte is replaced, not fatal), empty output gives a clear error, and `cookies.txt` is
  written as UTF-8.
- 4 new tests (154 in total).

## 0.2.2

- **Windows login export fixed.** `muse-mcp auth export` stopped with `FileNotFoundError: [WinError 2]` when
  `agent-browser` was installed with npm: Windows cannot start the `agent-browser.cmd` shim by its bare name. The command
  now runs the full path that `shutil.which` finds, and a program that cannot start gives a clear
  `cookie export failed: could not start ...` message instead of a traceback.
- 4 new tests (150 in total).
- `docs/SETUP_GUIDE.md`: step-by-step setup for people who have never used a command line (uv, the program, Node.js and
  agent-browser for the login export, Chrome remote debugging, Claude Desktop config, a safe first test, updating,
  troubleshooting). Linked from the README.

## 0.2.1

- **`muse_status` is compact.** Muse's `vm.health` payload is about 90 KB; the tool now returns every plain field, each
  component's state, the components that are not alive and a few resource figures (about 4 KB). `muse_status(raw=true)`
  returns the full payload.
- **Interrupted takes are handled.** A take left `running` by a server stop used to refuse every run (`TAKE_EXISTS`) and
  every recover (`NOT_RECOVERABLE`). It is now marked `timeout` (`orphaned`, shown as `interrupted`) after 60 seconds when
  no live job owns it, and the chat position is saved at send time so `muse_shot_recover` can fetch its file.
- Tests that need symlinks are skipped where Windows refuses to create them.
- `muse_mcp.__version__` was still `0.1.0`; it now matches `pyproject.toml`.
- 17 new tests (146 in total).

## 0.2.0

Adds two layers on top of the core tools and a test suite for them.

- **Media layer** (`muse_mcp/download.py`): `muse_download`, `muse_generate`, `muse_collect`, `muse_job_status`,
  `muse_new_chat`, `muse_usage_log`. Read-only downloads with retries and a disk check, manifest, lossless PNG for
  images, up to 6 reference attachments, one generate job per chat, `MUSE_MAX_JOBS`, usage log.
- **Shot runner** (`muse_mcp/shots.py`): `muse_project_import`, `muse_shot_run`, `muse_shot_recover`,
  `muse_shot_review`, `muse_stage_approve`, `muse_shots_status`. Prompt-file parser, `shots.json` record, approval gates,
  retake rules, recovery of late files, late-file guard (`LATE_FILE_POSSIBLE`), clip measurement.
- 112 added tests (129 in total), including whole-ad load tests against a simulated Muse.
- `muse-mcp doctor` and the other command-line commands now explain a missing cookies file (`auth error`, exit 2) instead of printing a Python traceback.
- Messages from the shot runner say "the user" instead of naming a person.
- Pillow added to the dependencies. `install.sh` now installs from the checkout it lives in.
- GitHub Actions workflow running the tests on Linux, Windows and macOS.

Known issue in 0.2.0, fixed in 0.2.1: a take left `running` by a server restart needed `force=true` to be run again.

## 0.1.0

Core stdio server: status, threads, send, history, feed and the optional raw route tool.
