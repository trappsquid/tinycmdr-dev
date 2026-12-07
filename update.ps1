<#
 tinycmdr update.ps1 - the ONE update path, version-independent.

   powershell -ExecutionPolicy Bypass -File update.ps1 [-Dir C:\path\to\install]

 The rule this file exists for: every user, on every released version, types
 `tinycmdr update` (or `/tinycmdr update` in chat) and it works. An installed copy is
 whatever version it is - possibly one whose own updater is old, broken, or predates the
 release package entirely - so the repair must not depend on it. This script is fetched
 from the LATEST release and does the whole job itself:

   1. fetch the release package for Windows and its SHA256SUMS
   2. verify the checksum before touching anything
   3. extract to a temp dir, then copy over the install - never overwriting a host-owned
      file (config.json, .env, soul.md, notes.md, tools\, skills\, sessions\, state, jobs,
      tasks, logs, spill, venv, theme.toml) and never deleting anything else
   4. say the version it moved from and to, and how to restart

 No git, ever. Exit code 0 when updated or already current, 1 when refused or failed (the
 install is left untouched).
#>
param(
    [string]$Dir = (Split-Path -Parent $MyInvocation.MyCommand.Path)
)
$ErrorActionPreference = "Stop"
# Windows PowerShell 5.1's default protocol set excludes TLS 1.2 where .NET's
# strong-crypto registry keys are unset, and GitHub requires it - the installer sets this
# and the updater runs in its own fresh 5.1 process (A-2026-10-08-172).
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$Repo = "trappsquid/tinycmdr"
$Dir = (Resolve-Path $Dir).Path
if (-not (Test-Path (Join-Path $Dir "tinycmdr.py"))) {
    Write-Error "update: $Dir is not a tinycmdr install (no tinycmdr.py)"; exit 1
}
function Get-Version([string]$file) {
    $t = Get-Content $file -Raw
    if ($t -match '(?m)^VERSION = "(.*?)"') { return $Matches[1] }
    return "?"
}
function Get-Sha256([string]$path) {
    # .NET, not Get-FileHash: the cmdlet lives in a module whose auto-loading an updater
    # on another box cannot assume - the Windows gate found a PowerShell that could not
    # resolve it, and the update stopped before it read a byte of the install.
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $fs = [System.IO.File]::OpenRead($path)
        try {
            $bytes = $sha.ComputeHash($fs)
        } finally {
            $fs.Dispose()
        }
        return [System.BitConverter]::ToString($bytes).Replace("-", "").ToLower()
    } finally {
        $sha.Dispose()
    }
}
$Cur = Get-Version (Join-Path $Dir "tinycmdr.py")
$Work = Join-Path $env:TEMP ("tinycmdr-update-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory -Force -Path $Work | Out-Null
$Asset = "tinycmdr-win.zip"
$Base = "https://github.com/$Repo/releases/latest/download"
# TINYCMDR_UPDATE_URL names a mirror or a staged release the way update.sh honours it -
# the .ps1 twin ignored it, so a staged update could not be driven on Windows
# (A-2026-10-08-173).
if ($env:TINYCMDR_UPDATE_URL) { $Base = $env:TINYCMDR_UPDATE_URL.TrimEnd('/') }
Write-Host "update: $Dir is $Cur; fetching the latest release ($Asset)"
try {
    Invoke-WebRequest -UseBasicParsing "$Base/$Asset" -OutFile (Join-Path $Work $Asset)
    Invoke-WebRequest -UseBasicParsing "$Base/SHA256SUMS" -OutFile (Join-Path $Work "SHA256SUMS")
    $Want = (Select-String -Path (Join-Path $Work "SHA256SUMS") -Pattern ([regex]::Escape(" " + $Asset) + '$') |
             Select-Object -First 1).Line.Split(" ")[0]
    $Got = Get-Sha256 (Join-Path $Work $Asset)
    if (-not $Want -or $Want.ToLower() -ne $Got) {
        Write-Error "update: checksum mismatch - nothing was changed"; exit 1
    }

    # The digest proves the transfer, not who wrote the release. The release key is the
    # host's agent.release_pubkey (a line or a file path) when set, else the public key
    # shipped with this install (release-pubkey.pub); either way it gets the same
    # signature check the in-app updater does. With no key at all the digest-only path
    # says exactly that. A keyed host with no sig, no ssh-keygen, a bad signature or an
    # unreadable config refuses - this is the repair door, not a bypass.
    $Pub = ""
    $CfgPath = Join-Path $Dir "config.json"
    if (Test-Path $CfgPath) {
        try {
            $Cfg = Get-Content $CfgPath -Raw -ErrorAction Stop | ConvertFrom-Json
            if ($Cfg.agent) { $Pub = [string]$Cfg.agent.release_pubkey }
        } catch {
            Write-Error "update: config.json could not be read, so the release key cannot be checked - nothing was changed"; exit 1
        }
    }
    $Pub = $Pub.Trim()
    if (-not $Pub) {
        $Shipped = Join-Path $Dir "release-pubkey.pub"
        if (Test-Path -LiteralPath $Shipped) { $Pub = (Get-Content -LiteralPath $Shipped -Raw).Trim() }
    }
    if ($Pub) {
        if ($Pub -notmatch '^(ssh-|ecdsa-|sk-)' -and (Test-Path -LiteralPath $Pub)) {
            $Pub = (Get-Content -LiteralPath $Pub -Raw).Trim()
        }
        if ($Pub -notmatch '^(ssh-|ecdsa-|sk-)') {
            Write-Error "update: the release key does not look like an SSH public key - nothing was changed"; exit 1
        }
        $Ssh = Get-Command ssh-keygen.exe -ErrorAction SilentlyContinue
        if (-not $Ssh) {
            Write-Error "update: a release key is configured, but ssh-keygen is not available - the release signature cannot be checked. Nothing was changed"; exit 1
        }
        try {
            Invoke-WebRequest -UseBasicParsing "$Base/SHA256SUMS.sig" -OutFile (Join-Path $Work "SHA256SUMS.sig")
        } catch {
            Write-Error "update: a release key is configured, but SHA256SUMS.sig could not be fetched - nothing was changed"; exit 1
        }
        $Allowed = Join-Path $Work "allowed_signers"
        Set-Content -Path $Allowed -Value "tinycmdr-release $Pub" -Encoding ASCII
        # cmd /c, not Start-Process -ArgumentList: Start-Process joins the list into ONE
        # string without quoting an element that has a space in it, so on
        # C:\Users\David Trapp\... the `-f` value split at the space and the rest of the
        # argument list shifted - ssh-keygen answered "missing namespace" and a GOOD
        # release was refused on every install whose path has a space (measured
        # 2026-12-07 on the Windows box). cmd takes the quoting as written here.
        $Q = [char]34
        $VerifyLine = $Q + $Ssh.Source + $Q + " -Y verify -f " + $Q + $Allowed + $Q +
            " -I tinycmdr-release -n tinycmdr-release -s " + $Q +
            (Join-Path $Work "SHA256SUMS.sig") + $Q + " < " + $Q +
            (Join-Path $Work "SHA256SUMS") + $Q
        & $env:ComSpec /c $VerifyLine
        if ($LASTEXITCODE -ne 0) {
            Write-Error "update: the release signature did not verify against the release key - nothing was changed"; exit 1
        }
        Write-Host "update: release signature verified"
    } else {
        Write-Host "update: no release key (agent.release_pubkey or release-pubkey.pub) - checking the digest only"
    }
    # Expand-Archive is a MODULE cmdlet, and Windows PowerShell 5.1 loads whichever
    # Microsoft.PowerShell.Archive comes first on PSModulePath: a shell started from
    # PowerShell 7 hands it PS7's copy, whose 3-argument ExtractToDirectory call does not
    # exist on .NET Framework, so the unpack dies with "Cannot find an overload ...
    # argument count: 3" on a machine whose own PowerShell is fine (measured 2026-11-21
    # on a Windows CI runner). The .NET call below is the same zip support without the
    # module, and it works on 5.1 and 7 alike.
    $Pkg = Join-Path $Work "pkg"
    if (Test-Path -LiteralPath $Pkg) { Remove-Item -LiteralPath $Pkg -Recurse -Force }
    try { Add-Type -AssemblyName System.IO.Compression.FileSystem -ErrorAction Stop } catch { }
    try {
        [System.IO.Compression.ZipFile]::ExtractToDirectory((Join-Path $Work $Asset), $Pkg)
    } catch {
        Write-Error ("update: the release archive could not be unpacked: " + $_.Exception.Message + " - nothing was changed")
        exit 1
    }
    $Src = (Get-ChildItem $Pkg -Recurse -Filter tinycmdr.py |
            Select-Object -First 1).DirectoryName
    if (-not $Src) { Write-Error "update: the package has no tinycmdr.py"; exit 1 }
    $New = Get-Version (Join-Path $Src "tinycmdr.py")

    # Never DOWNGRADE (update.sh and the in-app verb carry the same rule): a re-pointed
    # `latest` or a mirror at an older release must not replace a newer build silently
    # (measured 2026-10-10).
    function Test-Newer([string]$a, [string]$b) {
        $pa = $a.Split("."); $pb = $b.Split(".")
        for ($i = 0; $i -lt [Math]::Max($pa.Count, $pb.Count); $i++) {
            $xa = if ($i -lt $pa.Count) { [int]($pa[$i] -replace '\D', '0') } else { 0 }
            $xb = if ($i -lt $pb.Count) { [int]($pb[$i] -replace '\D', '0') } else { 0 }
            if ($xa -ne $xb) { return ($xa -gt $xb) }
        }
        return $false
    }
    # "?" compares as 0.0.0: an installed VERSION that cannot be read used to skip this
    # guard silently, on the one tree it exists to repair (A-2026-10-11-17) - any
    # parseable release is an upgrade from a build that cannot state its version, and the
    # substitution is said, so a re-pointed `latest` cannot win a comparison nobody made.
    $Cmp = $Cur
    if ($Cur -eq "?") {
        Write-Host "update: the installed VERSION cannot be read (a damaged build) - continuing as if it were 0.0.0; the downgrade check has nothing else to compare."
        $Cmp = "0.0.0"
    }
    if ($New -ne "?" -and (Test-Newer $Cmp $New)) {
        Write-Error "update: the published build is $New, OLDER than the $Cur installed here - refusing to replace a newer build with an older one. Nothing was changed."; exit 1
    }

    # Host-owned paths: never overwrite, never delete anything not in the package.
    $HostFiles = @("config.json", ".env", "soul.md", "notes.md", "notes-authored.json",
                   "field-notes.md", "atlas.md", "experiments.jsonl", "web-sessions.json",
                   "state.json", "jobs.json", "tasks.json", "tasks.journal.jsonl",
                   "tasks.md", "confirm-allow.json", "tools-provenance.json", "theme.toml",
                   "tinycmdr.log", "tinycmdr.lock")
    $HostDirs = @("tools", "skills", "sessions", "snapshots", "logs", "spill", "venv",
                  "dist", ".git", "tmp")
    $written = 0
    $refreshed = @()
    # A starter tool is the package's until the host edits it: a tools/ copy whose bytes
    # still match a version the package shipped was never edited, so the release fixes it
    # in place. tools-stock.sha256 lists every stock version; an edited copy matches none.
    $Stock = @{}
    $StockFile = Join-Path $Src "tools-stock.sha256"
    if (Test-Path $StockFile) {
        foreach ($line in Get-Content $StockFile) {
            if ($line -match '^([0-9a-fA-F]{64})\s+(\S.*)$') {
                $key = $Matches[2].Replace("\", "/")
                if (-not $Stock.ContainsKey($key)) {
                    $Stock[$key] = New-Object System.Collections.ArrayList
                }
                [void]$Stock[$key].Add($Matches[1].ToLower())
            }
        }
    }
    # What this host's requirements.txt held before the copy, so a release that moved
    # the dependency bounds can say so (the update.sh twin carries the same note).
    $oldReq = ""
    if (Test-Path (Join-Path $Dir "requirements.txt")) {
        $oldReq = Get-Content (Join-Path $Dir "requirements.txt") -Raw
    }
    Push-Location $Src
    try {
        Get-ChildItem -Recurse -File -Force | ForEach-Object {
            $rel = $_.FullName.Substring($Src.Length).TrimStart("\")
            $top = $rel.Split("\")[0]
            $dest = Join-Path $Dir $rel
            if ($HostFiles -contains $rel -or $HostDirs -contains $top) {
                if ($top -eq "tools") {
                    if (Test-Path $dest) {
                        $key = $rel.Replace("\", "/")
                        $have = Get-Sha256 $dest
                        if (-not ($Stock.ContainsKey($key) -and ($Stock[$key] -contains $have))) {
                            return
                        }
                        if ((Get-Sha256 $_.FullName) -ne $have) {
                            $refreshed += $key
                        }
                    }
                    # no destination: fall through and seed it
                } else {
                    return
                }
            }
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dest) | Out-Null
            # BESIDE the file and moved over it: a kill or a full disk mid-copy left a
            # torn tinycmdr.py the next start cannot even read, with no rollback
            # (measured 2026-10-10). Each file lands whole or not at all.
            $tmp = "$dest.update-new"
            Copy-Item $_.FullName $tmp -Force
            Move-Item -Force $tmp $dest
            $written++
        }
    } finally { Pop-Location }
    if ((Test-Path (Join-Path $Dir "requirements.txt")) -and
        ((Get-Content (Join-Path $Dir "requirements.txt") -Raw) -ne $oldReq)) {
        Write-Host "update: dependencies changed in this release - reconcile the venv:"
        Write-Host "    $Dir\venv\Scripts\python.exe -m pip install -r $Dir\requirements.txt"
        Write-Host "    (a missing venv: re-run INSTALL-WINDOWS.cmd in $Dir - this file needs no download)"
    }
    if ($refreshed.Count -gt 0) {
        Write-Host ("update: refreshed unedited starter tool(s): " + ($refreshed -join ", "))
    }
    Write-Host "update: $Cur -> $New ($written file(s); host-owned files left alone)"
    if ($Cur -eq $New) { Write-Host "update: already current" }
    # Single quotes: PowerShell eats a backtick in a double-quoted string (measured: the
    # message printed "inycmdr restart" - the backtick before "t" became a tab).
    else { Write-Host 'update: restart to run it - "tinycmdr restart" for the bot (a terminal session just relaunches)' }

    # ---- the page: an install that predates it has no token, and without one the server
    # stays off (never an open port - and also no door). This updater runs on any released
    # version, so the ask belongs here: in the operator's own console, with the mint as the
    # default and their own token always an option.
    $EnvFile = Join-Path $Dir ".env"
    if ((Test-Path $EnvFile) -and -not (Select-String -Path $EnvFile -Pattern '^TINYCMDR_WEB_TOKEN=' -Quiet)) {
        Write-Host ""
        Write-Host "This install has no page token yet (the browser page arrived in 1.0.67)."
        Write-Host "Without one the page does not start, and nothing opens on its own."
        $Tok = ""
        if ([Environment]::UserInteractive -and -not $env:TINYCMDR_NONINTERACTIVE) {
            $Tok = Read-Host "Page token (empty mints one, or paste your own)"
        }
        $Minted = $false
        if ([string]::IsNullOrWhiteSpace($Tok)) {
            $Bytes = New-Object byte[] 32
            [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($Bytes)
            $Tok = [Convert]::ToBase64String($Bytes).Replace('+', '-').Replace('/', '_').TrimEnd('=')
            $Minted = $true
        }
        # The file must END in a newline before the key is appended: Add-Content adds none
        # ahead of the value, so an editor-saved .env merged the key into the last line
        # (`TINYCMDR_MODEL_KEY=abcTINYCMDR_WEB_TOKEN=...`) - the model key corrupted, the
        # token invisible to the guard above and the page never starting. Read-modify-write,
        # the way tinycmdr.py's `_env_set` does it (run 23, A-2026-10-07-63). NOT run on this
        # box (no pwsh) - verified by reading, and by the twin in update.sh, which a suite
        # now executes.
        $EnvText = if (Test-Path $EnvFile) { [System.IO.File]::ReadAllText($EnvFile) } else { "" }
        if ($EnvText.Length -gt 0 -and -not $EnvText.EndsWith("`n")) { $EnvText += "`n" }
        [System.IO.File]::WriteAllText($EnvFile, $EnvText + "TINYCMDR_WEB_TOKEN=$Tok`n")
        $Port = 8790
        try {
            $cfg = Get-Content (Join-Path $Dir "config.json") -Raw | ConvertFrom-Json
            if ($cfg.web.port) { $Port = [int]$cfg.web.port }
        } catch { }
        $Suffix = ""
        if ($Minted) { $Suffix = " (minted for you)" }
        Write-Host "page token written to $EnvFile$Suffix"
        Write-Host "page link: http://127.0.0.1:$Port/#token=$Tok"
        Write-Host "  link again later:  tinycmdr web      (LAN/port wizard: tinycmdr setup)"
    }
} finally {
    Remove-Item $Work -Recurse -Force -ErrorAction SilentlyContinue
}
