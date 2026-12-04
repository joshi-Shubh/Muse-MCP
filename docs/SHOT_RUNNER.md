# Shot runner

The shot runner turns a prompt file for a video ad into a record of shots and takes, runs one take at a time in the
project's own Muse chat, and keeps the human in charge of the approvals. It lives in `muse_mcp/shots.py`; the tools are
`muse_project_import`, `muse_shot_run`, `muse_shot_recover`, `muse_shot_review`, `muse_stage_approve` and
`muse_shots_status`.

## Pipeline

```text
muse_project_import  ->  shots.json   (reads the prompt file; sends nothing to Muse)

Step 0  references   muse_shot_run kind='ref'       review + select
          GATE: muse_stage_approve('refs', <the user's words>)
Step 1  keyframes    muse_shot_run kind='keyframe'  review + select
          GATE: muse_stage_approve('keyframes', <the user's words>)
Step 2  clips        muse_shot_run kind='clip'      review + select + usable seconds

muse_shots_status    every take, both verdicts, selected takes, usable seconds, stale clips, the next step
```

## Prompt file

A Markdown file (names and wording below are examples):

````markdown
# Demo v9 — launch ad — ALL PROMPTS FOR MUSE

## STEP 0 — Character references (image, 9:16)
### `refs\man.png`
```
A man in his fifties, warm smile, plain shirt ...
```

## STEP 1 — Keyframes (image, 9:16)
### K01 — kitchen (attach `refs\man.png` and `refs\jar.png`)
```
SCENE: the man holds the jar at the kitchen table ...
```

## STEP 2 — Clips (image to video, 9:16, 2 takes each). Attach the same refs.
Every clip: handheld phone look, NO zoom, NO speech, NO music.
### K01
```
ACTION: he sets the jar down with a small tap ...
```

## STEP 3 — Music (optional)
```
Calm koto ...
```
````

- A shot is a `### ID` heading under a `## STEP n` section; its prompt is the next fenced code block. The title before
  the first spaced dash of the `#` line becomes the project label used in messages to Muse (override with `label`).
- `(attach refs\a.png and refs\b.png)` in a heading lists reference images. Paths need a folder name; backticks are
  optional, case is ignored, and `and`, commas or `&` may join them. A heading that is itself a path under a
  references step is an image Muse makes.
- `(start frame keyframes\K01.png)` names a clip's keyframe; otherwise a clip starts from the keyframe with the same ID.
- An intro line beginning `Every clip:` (or `For every clip:`) is a shared rule placed in front of every shot of that step.
- `attach the same refs` in a clips step makes each clip attach its keyframe's references.
- `2 takes each` in a step title sets the planned takes for that step. Other intro lines (such as `Save as ...`) are
  not sent to Muse; the import reports them, together with missing reference files.
- Step 3 (music) is read but not run (`NOT_SUPPORTED`).

## Gates and rules

| Rule | Error code |
| --- | --- |
| Keyframes need the references approved when the project makes Step 0 references | `STOP_REFS` |
| Clips need the keyframes approved | `STOP_KEYFRAMES` |
| A clip starts from its keyframe's selected take | `NO_KEYFRAME` |
| Attached files must exist in the project folder and not escape it | `ATTACH_MISSING`, `ATTACH_BAD_PATH` |
| A take that is `done`, `running` or `starting` is not run again (`force=true` overrides) | `TAKE_EXISTS` |
| A rerun within 180 s of a take that ended with no file, before recovery looked | `LATE_FILE_POSSIBLE` |
| A take beyond the planned ones is a retake and needs `fix=` (max 600 characters) | `FIX_REQUIRED`, `FIX_ONLY_FOR_RETAKES` |
| After one retake the next needs `user_ok=` (the user's own words, max 400 characters) | `RETAKE_LIMIT` |
| Approval needs the user's words (2 to 300 characters) and a selected take for every shot of the stage | `QUOTE_REQUIRED`, `NOT_READY` |
| A take reviewed `FAIL` cannot be selected | `CANNOT_SELECT_FAIL` |

Changing the selected take of an approved stage closes that stage again, and clips made from the old keyframe show as
`stale` in the status.

## Take states and recovery

`starting` and `running` hold the take number. `done` means a file was saved and recorded. `no_files`, `timeout` and
`failed` have no file, never use up a planned take or retake, and are recoverable.

Muse handles one request per chat at a time. If a take ended with no file and is run again at once, the new request
queues behind the first one and the first one's file can arrive during the rerun's window, so the rerun would save the
wrong file as its own. Therefore a rerun inside 180 seconds is refused (`LATE_FILE_POSSIBLE`) unless
`muse_shot_recover` has already watched the chat (`recover_checked_at` is set) or `force=true` is passed.
`muse_shot_recover` reads the project's chat from where the take was sent, saves the first matching new file under the
take's normal name, takes the verdict from Muse's reply, measures a clip and marks the take `done`.

Treat a take whose Muse verdict is `UNKNOWN` as a red flag and check that the file is the right shot.

**Interrupted takes.** If the server stops or restarts while a take is `running`, no job is left to finish it. A take
marked `running` or `starting` that no live job in the server owns, and that is older than 60 seconds, is marked `timeout`
with `orphaned: true` (shown as `interrupted: true` in `muse_shots_status`) the next time the project is read, run or
recovered. The chat position of a take is saved just before its message is sent, so `muse_shot_recover` can look for the
file Muse may have made while the server was down; the 180-second rule above then asks for a recover before a rerun. A
take from an older version has no saved position: `muse_shot_recover` says `NO_RECOVERY_INFO`, and it can simply be run
again. Run one server per project folder: a second server cannot see the first one's live jobs and would call its takes
interrupted after a minute.

## Batching

Images can be fired together; the per-chat guard lines them up. In an idle chat a keyframe took about 55 seconds with
0.3.4 (about 160 seconds with 0.3.3, which also waited out a verdict grace period that is gone now). Muse works one
request per chat at a time, so a batch is a queue: in a live run of 12 clip takes fired together the takes reported 190
to 1580 seconds each, almost all of it waiting for the chat slot, and the 12 were finished in about 35 minutes, one
after the other. That run still had the grace wait, so expect somewhat less now (not measured). `queue_minutes` is a
waiting limit, not a fair line: a call waits for the chat slot for at most that long and is then refused (its take is
dropped, nothing is sent), and waiting calls get the slot in no guaranteed order. Fire clips in batches of about 6 or
pass `queue_minutes=45`, and call again for any shot that returns `CHAT_BUSY` or `QUEUE_FULL`.
The timings and Muse's reply order come from one live run (7 keyframes, 12 clip takes); the slot order is read from the
code and tested against a simulated Muse.

**What Muse's reply looks like.** For each take Muse posts the verdict message first (`Y04 take 2 - PASS ...`, with its
reasons and the size it checked) and the file follows within a second. A `Saved to: ...` line is either the end of the
verdict message or, in some chats, a message of its own after the file. The runner keeps the verdict message. Since 0.3.5
it reads that message again if it was still being written when the file landed (Muse writes a long reply in place).
A clip can also come back longer than asked: a 5 second request once returned 10.0 seconds; `muse_shots_status` shows
the measured length.

**One chat, one take at a time.** The chat slot is free again as soon as a take has its file, so the next take in a
batch starts at once. Since 0.3.6 a take ignores a text line (usually `Saved to: ...`) that only names a file an
earlier take in the same chat already received; before that, a line that landed late could be saved as an extra
`_2` copy beside the next take's own file.

**Grading clips.** Muse grades the whole video; a handful of stills misses motion (a hand that returns at the end, a
head that bows, a face that turns). In the live run a stills check graded two clips PASS that Muse graded
CONDITIONAL, and missed a visible face and an early cut-off on two others. Use Muse's "safe to use" window as the upper
limit for `usable_to` unless you have watched the clip.

## Files on disk

```text
<MUSE_DOWNLOAD_DIR>/                    byte-exact Muse originals (webp, mp4 ...)
    .muse_manifest.json
    muse_usage_log.jsonl
<MUSE_PROJECTS_ROOT>/<project>/
    shots.json                          the record of every shot and take
    refs/ keyframes/ clips/ voice/      references, lossless PNG keyframes, clips (take 1 plain name, later _takeN)
    _superseded/                        files replaced by a re-made take
```
