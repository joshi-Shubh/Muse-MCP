# muse-mcp updater for Windows. Run it from the muse-mcp folder, with Claude Desktop closed:
#   powershell -ExecutionPolicy Bypass -File .\update.ps1
# It updates the program in this folder (git pull if the folder is a git clone, otherwise it downloads the newest
# ZIP from GitHub and copies it over the folder), reinstalls the packages and shows the old and new version.
# Your Muse login and accounts file live outside this folder and are not touched.
# Close Claude Desktop first: right-click its icon near the clock and choose Quit. Windows cannot replace a program
# that is running. Open Claude Desktop again afterwards.
param(
    [string]$Repo = "joshi-Shubh/Muse-MCP",
    [string]$Branch = "main"
)

$ErrorActionPreference = "Continue"
$ProgressPreference = "SilentlyContinue"

function Get-MuseVersion([string]$Dir) {
    $file = Join-Path $Dir "muse_mcp\__init__.py"
    if (-not (Test-Path $file)) { return "unknown" }
    $line = Select-String -Path $file -Pattern '__version__\s*=\s*"([^"]+)"' | Select-Object -First 1
    if ($line) { return $line.Matches[0].Groups[1].Value }
    return "unknown"
}

function Test-ServerRunning([string]$Dir) {
    $prefix = (Join-Path $Dir ".venv") + "\"
    $found = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.ExecutablePath -and $_.ExecutablePath.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)
    }
    return (($found | Measure-Object).Count -gt 0)
}

# The whole update is one function, so PowerShell has read the whole script before it can be replaced.
function Update-MuseMcp {
    $dir = $PSScriptRoot
    if (-not $dir) { throw "Run this as a file: powershell -ExecutionPolicy Bypass -File .\update.ps1" }
    if (-not (Test-Path (Join-Path $dir "pyproject.toml"))) {
        throw "pyproject.toml was not found next to update.ps1. Keep update.ps1 inside the muse-mcp folder."
    }
    Set-Location $dir

    if (Test-ServerRunning $dir) {
        throw "muse-mcp is running (Claude Desktop started it). Quit Claude Desktop completely (right-click its icon near the clock, choose Quit), then run this again."
    }
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        throw "uv is not installed. Do Step 3 of docs\SETUP_GUIDE.md first, then run this again."
    }

    $old = Get-MuseVersion $dir
    Write-Host "Installed version: $old"

    if (Test-Path (Join-Path $dir ".git")) {
        if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
            throw "This folder is a git clone, but git is not installed."
        }
        $origin = "" + (git remote get-url origin 2>$null)
        if ($origin -notlike "*$Repo*") {
            Write-Host "Note: this folder pulls from '$origin', not from https://github.com/$Repo" -ForegroundColor Yellow
        }
        Write-Host "Updating with git pull ..."
        git pull --ff-only
        if ($LASTEXITCODE -ne 0) {
            throw "git pull failed. If you changed files in this folder, put those changes aside and try again."
        }
    } else {
        Write-Host "Downloading the newest version from GitHub ..."
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        $zip = Join-Path $env:TEMP "muse-mcp-update.zip"
        $tmp = Join-Path $env:TEMP "muse-mcp-update"
        if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
        Invoke-WebRequest -Uri "https://github.com/$Repo/archive/refs/heads/$Branch.zip" -OutFile $zip -UseBasicParsing -ErrorAction Stop
        Expand-Archive -Path $zip -DestinationPath $tmp -Force -ErrorAction Stop
        $src = Get-ChildItem $tmp -Directory | Select-Object -First 1
        if ((-not $src) -or (-not (Test-Path (Join-Path $src.FullName "pyproject.toml")))) {
            throw "The download did not look like muse-mcp, so nothing was changed."
        }
        robocopy $src.FullName $dir /E /XD ".venv" ".git" "__pycache__" "muse_mcp.egg-info" /XF "update.ps1" /NFL /NDL /NJH /NJS /NP | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "Copying the new files failed (robocopy exit code $LASTEXITCODE)." }
        Copy-Item (Join-Path $src.FullName "update.ps1") (Join-Path $dir "update.ps1") -Force -ErrorAction SilentlyContinue
        Remove-Item $zip -Force -ErrorAction SilentlyContinue
        Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }

    $venvPython = Join-Path $dir ".venv\Scripts\python.exe"
    if (-not (Test-Path $venvPython)) {
        Write-Host "Creating the virtual environment ..."
        uv venv --python 3.12
        if ($LASTEXITCODE -ne 0) { throw "uv venv failed." }
    }
    Write-Host "Reinstalling ..."
    uv pip install --python $venvPython -r requirements.txt
    if ($LASTEXITCODE -ne 0) { throw "Installing the dependencies failed (see the messages above)." }
    uv pip install --python $venvPython -e .
    if ($LASTEXITCODE -ne 0) { throw "Installing muse-mcp failed (see the messages above)." }

    $new = Get-MuseVersion $dir
    Write-Host ""
    if ($old -eq $new) {
        Write-Host "Done. muse-mcp is at version $new." -ForegroundColor Green
    } else {
        Write-Host "Done. muse-mcp updated from $old to $new." -ForegroundColor Green
    }
    Write-Host "Next: open Claude Desktop again."
    Write-Host "Check: .\.venv\Scripts\muse-mcp.exe doctor     (with several Muse accounts add: --account NAME)"
}

try {
    Update-MuseMcp
} catch {
    Write-Host ""
    Write-Host ("Update failed: " + $_.Exception.Message) -ForegroundColor Red
    exit 1
}
