# Setup guide for beginners (Windows)

Use this guide if you have never used a command line. It takes about 30 minutes. You do not need to know programming.
Type each command exactly as shown. Do the steps in order.

## What you are installing

`muse-mcp` is a small program that runs on your own PC. It lets Claude Desktop send work to your Muse agent
(for example "make this image") and save the files Muse makes onto your PC. It uses your own Muse login. It does not
open any network port.

## What you need first

- A Windows 10 or Windows 11 PC.
- Google Chrome.
- A Muse account (<https://muse.ai/>) that you can log in to.
- Claude Desktop (<https://claude.ai/download>).
- Access to this repository on GitHub. If you cannot open it, ask the person who owns it to add you.

You do **not** need to install Python by hand. Step 4 does it for you.

## Words used in this guide

- **PowerShell**: the window where you type commands. You open it in Step 2.
- **Folder path**: the address of a folder, for example `C:\muse-mcp`.
- **Command**: one line you type in PowerShell, then press **Enter**.

## Step 1. Put the program in a folder

**Option A (easiest, no extra program needed)**

1. Open this repository page on GitHub. Click the green **Code** button, then **Download ZIP**.
2. Open your **Downloads** folder. Right-click the ZIP file and choose **Extract All...**
3. You need one folder named `C:\muse-mcp` that has the file `pyproject.toml` directly inside it. The ZIP often gives
   a folder inside a folder. Open the folders until you see `pyproject.toml`, then move or rename that folder to
   `C:\muse-mcp`.

Do not use Desktop, Documents or OneDrive for this folder. Use a short path with no spaces.

**Option B (if you already use Git)**

```powershell
git clone https://github.com/joshi-Shubh/Muse-MCP.git C:\muse-mcp
```

If Git asks you to sign in, use a GitHub account that has been given access to the repository.

## Step 2. Open PowerShell in that folder

1. Open `C:\muse-mcp` in File Explorer.
2. Click in the address bar at the top (where the path is shown), type `powershell` and press **Enter**.
3. A window opens. Its last line starts with `PS C:\muse-mcp>`.

Type every command in this guide into that window. Whenever the guide says "open a new PowerShell", repeat Step 2.

## Step 3. Install uv

`uv` is a tool that installs Python and the program's parts. Type:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Close the PowerShell window, then open a new one (Step 2). Check it worked:

```powershell
uv --version
```

You should see a line like `uv 0.x.x`. If PowerShell says `uv is not recognized`, you are still in the old window:
close it and open a new one. If it still fails, restart the PC. Another way to install uv:
`winget install --id=astral-sh.uv -e`.

## Step 4. Install muse-mcp

Type these three commands, one at a time:

```powershell
uv venv --python 3.12
uv pip install --python .venv\Scripts\python.exe -r requirements.txt
uv pip install --python .venv\Scripts\python.exe -e .
```

The first time this takes 1 to 3 minutes. uv downloads Python 3.12 if your PC does not have it. You should see lines
that say `Installed`. A red `error` means something went wrong: see **Troubleshooting** at the end.

Check that the program exists:

```powershell
dir .venv\Scripts\muse-mcp.exe
```

You should see one file named `muse-mcp.exe`.

> **Never type `muse-mcp.exe` on its own.** With no word after it, it starts the server and waits forever.
> If that happens, press **Ctrl + C** to stop it.

## Step 5. Install Node.js and agent-browser

These two are needed only once, to copy your Muse login from Chrome (Step 6).

1. Go to <https://nodejs.org/>, download the **LTS** version and install it. Accept the default choices.
2. Open a new PowerShell (Step 2) and check:

```powershell
node --version
```

You should see a version number such as `v24.x.x`.

3. Install agent-browser:

```powershell
npm i -g agent-browser
```

If PowerShell says `running scripts is disabled on this system`, use this command instead:

```powershell
npm.cmd i -g agent-browser
```

4. Check it is installed:

```powershell
where.exe agent-browser
```

You should see a path. If you see `Could not find files`, open a new PowerShell and try again.

## Step 6. Log in to Muse and save your login

1. In Chrome, open <https://muse.ai/> and log in. Leave this tab open and click it so it is the tab you are looking at.
2. In Chrome, type `chrome://inspect/#remote-debugging` in the address bar and press **Enter**. Turn on the remote
   debugging option on that page. This lets the tool read your Muse login from Chrome. (This is how agent-browser
   attaches to a running Chrome. You can turn the option off again after Step 6.)
3. In PowerShell type:

```powershell
.venv\Scripts\muse-mcp.exe auth export
```

4. Chrome may show a question about remote debugging. Click **Allow** within 20 seconds.
5. You should see a line like `saved 5 muse.ai cookies to C:\Users\<your-name>\.config\muse-cli\cookies.txt`.
6. Check that the login works:

```powershell
.venv\Scripts\muse-mcp.exe doctor
```

You should see text with `vm_id`, `sessions`, `unread` and `identity`. If you see an error, go to **Troubleshooting**.

> **`cookies.txt` is the key to your Muse account.** Never send it to anyone, never put it in an email, chat or
> GitHub. The repository is set up to ignore this file, but it is safest to leave it where it is.

Your Muse login stops working after some time. When `doctor` says you are not logged in, repeat Step 6.

## Step 7. Connect Claude Desktop

1. Make two folders for your files: `C:\muse-downloads` and `C:\muse-projects`. (You can use other names. Muse files
   are saved into these folders.)
2. Open Claude Desktop. Open the Claude menu, choose **Settings**, then **Developer**, then click **Edit Config**.
   A file named `claude_desktop_config.json` appears (it lives in `%APPDATA%\Claude`). Open it with Notepad.
3. If the file is empty or contains only `{}`, replace everything with the text below. If the file already has a
   part called `"mcpServers"`, do not delete it: add only the `"muse": { ... }` block inside it, and put a comma
   between servers.

```json
{
  "mcpServers": {
    "muse": {
      "command": "C:\\muse-mcp\\.venv\\Scripts\\muse-mcp.exe",
      "args": [],
      "env": {
        "MUSE_DOWNLOAD_DIR": "C:\\muse-downloads",
        "MUSE_PROJECTS_ROOT": "C:\\muse-projects",
        "MUSE_MAX_JOBS": "3"
      }
    }
  }
}
```

Rules for this text:
- Every `\` is written twice: `\\`.
- Use plain straight quotes `"`.
- If your folder is not `C:\muse-mcp`, change the path in `command`.

4. Save the file. **Quit Claude Desktop completely**: right-click its icon near the clock and choose **Quit**
   (closing the window is not enough). Then open Claude Desktop again.
5. Start a new chat. Click the **+** (or "Add files, connectors, and more") button, then **Connectors**. You should see
   **muse** in the list.

## Step 8. First test (safe)

Type this into Claude:

> Use the muse_status tool and tell me if I am logged in to Muse.

Then:

> Use the muse_threads tool and list my Muse chats.

These two only read information. Claude may ask for permission to use the tool: read it and click **Allow**.

When both work, you are ready. A good next step is to ask Claude to make one simple image with `muse_generate`.
That one sends a real request to your Muse agent.

## Things to know when you use it

- The tools act as **you** in Muse. When Claude sends a message or asks for an image, it is a real request from your
  account and it uses your Muse limits. Do not ask Claude to repeat these in a loop.
- After you change the config file or update the program, quit Claude Desktop completely and open it again.
- Files Muse makes are saved into your downloads folder (`C:\muse-downloads`) and nothing is overwritten.

## Using more than one Muse account (optional)

Skip this if you have one Muse account. If you have several, one connection can use all of them: you tell Claude which
account to use for each request, and each account keeps its own login, downloads and projects.

In PowerShell, in the `muse-mcp` folder (use the same `.venv\Scripts\muse-mcp.exe` you used before if `muse-mcp` is not
found):

1. Add the account you already use. Give it the folders you use now, so nothing moves:
   `muse-mcp accounts add main --config-dir C:\Users\YOU\.config\muse-cli --download-dir C:\muse-downloads --projects-root C:\muse-projects --legacy`
2. Add each other account (any name you like, no spaces): `muse-mcp accounts add second`
3. Log in to that other Muse account in Chrome, keep its muse.ai tab open, then save its login:
   `muse-mcp auth export --account second`
4. Check them all: `muse-mcp accounts check --pin`. Every account should say **OK**, and each shows a different `vm`
   number. If two accounts show the same number, one of them is logged in to the wrong Muse account: repeat step 3 for it.
5. Quit Claude Desktop completely and open it again.

Then ask Claude things like "use the second account and ...". If you do not say which, Claude is told which names exist
and must ask or choose; nothing is sent by guesswork. The full guide is in `docs/MULTI_ACCOUNT.md`.

## How to update later

Quit Claude Desktop completely first (right-click its icon near the clock, then **Quit**). Windows cannot replace a
program that is running. Then open PowerShell in your muse-mcp folder (Step 2) and type:

```powershell
powershell -ExecutionPolicy Bypass -File .\update.ps1
```

The script works for both ways of installing (Git or ZIP). It downloads the newest version, reinstalls it and prints the
old and the new version number. When it says `Done`, open Claude Desktop again. Your Muse login and your accounts file
are stored in your user folder, so you do not need Step 6 again.

**There is no `update.ps1` in your folder?** Your version is older than 0.3.3. Get the script once, then run the
command above:

```powershell
Invoke-WebRequest https://raw.githubusercontent.com/joshi-Shubh/Muse-MCP/main/update.ps1 -OutFile update.ps1
```

**The script failed?** Update by hand instead:

- **Git (Option B):** in the muse-mcp folder type `git pull`, then the last two commands of Step 4.
- **ZIP (Option A):** download the new ZIP, extract it to a new folder such as `C:\muse-mcp-new`, repeat Steps 2 and 4
  in that folder, and change the path in Step 7. Delete the old folder when everything works.

Then open Claude Desktop again. On macOS use `bash update.sh` (see the macOS section).

## Troubleshooting

| What you see | What it means | What to do |
| --- | --- | --- |
| `uv is not recognized` | This PowerShell window was opened before uv was installed | Close it and open a new one (Step 2). If it still fails, restart the PC. |
| `running scripts is disabled on this system` (when installing agent-browser) | Windows blocks the npm script | Use `npm.cmd i -g agent-browser`. |
| `update.ps1 cannot be loaded because running scripts is disabled on this system` | Windows blocks scripts you did not type yourself | Use the full command from **How to update later**: it already contains `-ExecutionPolicy Bypass`. |
| `muse-mcp is running (Claude Desktop started it)` when you run `update.ps1` | Claude Desktop still has the program open, and Windows cannot replace a running program | Quit Claude Desktop completely (tray icon, then Quit), then run the update again. |
| `auth export requires agent-browser` | Step 5 is missing or this window is old | Do Step 5, then open a new PowerShell. |
| `no muse.ai tab open in Chrome` | Chrome has no muse.ai tab | Open <https://muse.ai/> in Chrome, click that tab, run the command again. |
| `error: Several Muse accounts are set up, so say which one: add --account NAME` | You set up more than one account and ran a command without naming one | Add `--account NAME` to the command, for example `muse-mcp doctor --account main`. |
| `UnicodeDecodeError: 'charmap' codec can't decode byte` or `TypeError: the JSON object must be str` when you run `auth export` | You have a version older than 0.2.3. Chrome's tab list holds a character that older versions could not read on Windows | Download the latest version (see **How to update later**) and run `auth export` again. |
| `FileNotFoundError: [WinError 2]` when you run `auth export` | You have a version older than 0.2.2, which could not start the npm program `agent-browser` on Windows | Download the latest version (see **How to update later**), redo Step 4, and run `auth export` again. |
| `cookie export failed` | Remote debugging is off, or the Chrome question was not answered in time | Do Step 6, part 2 again, run the command, and click **Allow** quickly. |
| `refusing to overwrite cookies: no hatch_sess` | You are not logged in to Muse in this Chrome | Log in at <https://muse.ai/>, then run `auth export` again. Your old login file was not touched. |
| `doctor` shows an authentication error, or says the cookies file is empty | The saved login is missing or expired | Repeat Step 6. |
| Claude Desktop does not list **muse** | The config file has a typo, a wrong path, or Claude was not fully restarted | Check the `\\` and commas, check the `command` path exists, then quit Claude from the tray icon and open it again. |
| Claude says a muse tool failed | The reason is in the log | In PowerShell: `notepad "$env:APPDATA\Claude\logs\mcp-server-muse.log"` |
| `VM_UNAVAILABLE` | Muse could not say which agent is yours right now (it is restarting) | Wait a minute and try again. |
| `VM_NOT_READY`, `not ready:` or a `502` | Your Muse agent is asleep, or still warming up. The tools and `doctor` already asked it to wake and waited about 45 seconds | Ask Claude to try the same thing again, or to wake it first (the `muse_wake` tool). If it never comes up, open <https://muse.ai/> in your browser once. |

## macOS (short version)

1. Install Chrome, Claude Desktop and Node.js (<https://nodejs.org/>, LTS).
2. Open Terminal. Download this repository (Code, then Download ZIP, then unzip), then in Terminal:

```bash
cd ~/muse-mcp
./install.sh
npm i -g agent-browser
```

3. Do Step 6 with `muse-mcp auth export` and `muse-mcp doctor` (the installer puts a `muse-mcp` command in `~/bin`).
4. Open Claude Desktop, then Settings, Developer, Edit Config, and add the `muse` block from Step 7 with the command
   `/Users/<your-name>/muse-mcp/.venv/bin/muse-mcp` and your own folders. The config file is
   `~/Library/Application Support/Claude/claude_desktop_config.json`. Quit Claude Desktop (Cmd + Q) and open it again.

To update later: quit Claude Desktop, run `bash update.sh` in the muse-mcp folder, then open Claude Desktop again. If your folder has no `update.sh` yet, get it once with `curl -fsSLO https://raw.githubusercontent.com/joshi-Shubh/Muse-MCP/main/update.sh`.

## About this guide

It is written from the program's code and the official instructions for uv, Claude Desktop and agent-browser. The
Windows steps for Node.js, agent-browser and the first Chrome remote-debugging question have not been run on a clean
PC yet. If a step does not match what you see, tell the person who maintains this repository so the guide can be fixed.
