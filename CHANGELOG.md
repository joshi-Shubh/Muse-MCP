# Changelog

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
