@echo off
REM tinycmdr - the door on Windows. On PATH:
REM     tinycmdr                     the PAGE (no arguments; opens in your browser), and
REM                                  the chat lanes when this box has any
REM     tinycmdr cli                 the console alone: the session, no page
REM     tinycmdr --app               the full-screen session alone, no page
REM     tinycmdr status | doctor | model | logs | restart | token | help | clean | ...
REM     tinycmdr --once "<task>" | --telegram          a bot lane in the foreground
REM A shim, not a second build: it runs tinycmdr.py from THIS folder, so the install
REM stays one folder with one config.json and one .env.
setlocal
set "HERE=%~dp0"
set "PY="
if exist "%HERE%venv\Scripts\python.exe" set "PY=%HERE%venv\Scripts\python.exe"
REM PATH is a trap on Windows: %LOCALAPPDATA%\Microsoft\WindowsApps sits early on it and
REM holds the Microsoft Store's python.exe STUB, which opens the Store instead of running
REM anything. The installer's own Python discovery excludes that path; this shim
REM did not, so after a failed venv build or a deleted venv\ `tinycmdr status` opened the
REM Store. The venv is preferred above; both PATH fallbacks below skip the stub.
if not defined PY call :findpy python.exe
if not defined PY call :findpy py.exe
if not defined PY (
    echo tinycmdr: no Python found - install Python 3.10-3.12, or re-run the installer. 1>&2
    REM Brackets, not parentheses: an unescaped close-paren in a line inside an if-block
    REM is read as the END of the block, so the line after it ran unconditionally and
    REM this shim exited 127 without printing anything. Measured on Windows 2026-09-29.
    echo           [the Microsoft Store stub on PATH is not a usable interpreter.] 1>&2
    exit /b 127
)
REM THE RULE: every user, on every released version, types `tinycmdr update` and it works.
REM An old install's own updater may predate the release package, so when the local code
REM cannot do the job this shim fetches the published updater and lets IT do the whole
REM thing (the probe is a marker in tinycmdr.py, not a version compare).
REM A LABEL, not an if-block: cmd expands %ERRORLEVEL% when it PARSES the whole block, so
REM the old `exit /b %ERRORLEVEL%` inside one exited with the code from BEFORE the
REM updater ran - 0 for every refusal (A-2026-10-08-171).
if /i "%~1"=="update" goto tc_update

REM No arguments means the PAGE (the build's no-argument start), so nothing is added; a
REM terminal session is the deliberate choice (`tinycmdr cli`). The bot keeps starting the
REM way it always has: the scheduled task runs tinycmdr.py itself.
REM Run the build as an IMPORT, not as a script: a script is compiled on every start
REM (measured 2026-12-07: 0.28s direct against 0.10s from the bytecode cache), and an
REM imported module reuses __pycache__. The install path rides in the command line so
REM `tinycmdr proc` still finds the process; "%HERE%." avoids a trailing backslash
REM before a quote (cmd's parser eats the quote after one).
set "LAUNCH=import os,runpy,sys; sys.path.insert(0,sys.argv[1]); sys.argv=[os.path.join(sys.argv[1],'tinycmdr.py')]+sys.argv[2:]; runpy.run_module('tinycmdr',run_name='__main__')"
if "%~1"=="" (
    "%PY%" -c "%LAUNCH%" "%HERE%."
) else (
    "%PY%" -c "%LAUNCH%" "%HERE%." %*
)
exit /b %ERRORLEVEL%

:tc_update
REM The CAPABILITY marker, not a verb name: 1.0.44 HAS an update verb - git pull
REM based, which dead-ends on the dirty checkout its installer leaves - and no
REM releases/latest/download anywhere - see the unix shim for the measurement.
findstr /c:"releases/latest/download" "%HERE%tinycmdr.py" >nul 2>&1
if not errorlevel 1 goto tc_update_local
echo tinycmdr: this install predates the packaged updater - using the published one
REM The download is CHECKED before it runs: this shim used to fetch update.ps1 to a
REM fixed %TEMP% name and run it with no check at all, so whoever could answer the URL
REM ran code as the operator (audit 2026-12-06, 2.8). The PowerShell below is the
REM packaged updater's own rule: the digest of the downloaded script against
REM SHA256SUMS, then the release signature (ssh-keygen -Y verify against the host's
REM agent.release_pubkey or the shipped release-pubkey.pub); with no key it is the
REM digest alone, and a failure refuses and prints the manual command. The address and
REM the install folder ride in ENVIRONMENT variables, so no path is interpolated into
REM the command text, and the script lands in a fresh GUID-named folder,
REM not a name another process can pre-plant.
REM TLS 1.2 explicitly: Windows PowerShell 5.1's default protocol set excludes it where
REM .NET's strong-crypto registry keys are unset, and GitHub requires it
REM (A-2026-10-08-172).
if defined TINYCMDR_UPDATE_URL (set "TC_BASE=%TINYCMDR_UPDATE_URL%") else (set "TC_BASE=https://github.com/trappsquid/tinycmdr/releases/latest/download")
set "TC_HERE=%HERE%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop';$q=[char]34;[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12;$d=$env:TC_HERE;$b=$env:TC_BASE;$w=Join-Path $env:TEMP ('tc-update-'+[guid]::NewGuid().ToString('N').Substring(0,8));New-Item -ItemType Directory -Force -Path $w|Out-Null;function Fail([string]$m){Write-Host ('tinycmdr: '+$m) -ForegroundColor Red;Write-Host '        nothing was run. Update by hand instead:';Write-Host ('          powershell -NoProfile -ExecutionPolicy Bypass -Command '+$q+'Invoke-WebRequest -UseBasicParsing '+$b+'/install.ps1 -OutFile $env:TEMP\tinycmdr-install.ps1; & $env:TEMP\tinycmdr-install.ps1'+$q);Remove-Item -LiteralPath $w -Recurse -Force -ErrorAction SilentlyContinue;exit 1};function Get-Sha([string]$p){$s=[Security.Cryptography.SHA256]::Create();try{$f=[IO.File]::OpenRead($p);try{$h=$s.ComputeHash($f)}finally{$f.Dispose()};return [BitConverter]::ToString($h).Replace('-','').ToLower()}finally{$s.Dispose()}};try{Invoke-WebRequest -UseBasicParsing ($b+'/update.ps1') -OutFile (Join-Path $w 'update.ps1');Invoke-WebRequest -UseBasicParsing ($b+'/SHA256SUMS') -OutFile (Join-Path $w 'SHA256SUMS');$want=(Select-String -Path (Join-Path $w 'SHA256SUMS') -Pattern ([regex]::Escape(' update.ps1')+'$')|Select-Object -First 1).Line.Split(' ')[0];$got=Get-Sha (Join-Path $w 'update.ps1');if(-not $want -or $want.ToLower() -ne $got){Fail 'the downloaded updater does not match the published SHA256SUMS.'};$pub='';$cfg=Join-Path $d 'config.json';if(Test-Path $cfg){try{$c=Get-Content $cfg -Raw|ConvertFrom-Json;if($c.agent){$pub=[string]$c.agent.release_pubkey}}catch{Fail 'config.json could not be read, so the release key cannot be checked.'}};$pub=$pub.Trim();if(-not $pub){$sh=Join-Path $d 'release-pubkey.pub';if(Test-Path -LiteralPath $sh){$pub=(Get-Content -LiteralPath $sh -Raw).Trim()}};if($pub){if($pub -notmatch '^(ssh-|ecdsa-|sk-)' -and (Test-Path -LiteralPath $pub)){$pub=(Get-Content -LiteralPath $pub -Raw).Trim()};if($pub -notmatch '^(ssh-|ecdsa-|sk-)'){Fail 'the release key does not look like an SSH public key.'};$ssh=Get-Command ssh-keygen.exe -ErrorAction SilentlyContinue;if(-not $ssh){Fail 'a release key is configured, but ssh-keygen is not available, so the release signature cannot be checked.'};Invoke-WebRequest -UseBasicParsing ($b+'/SHA256SUMS.sig') -OutFile (Join-Path $w 'SHA256SUMS.sig');$allowed=Join-Path $w 'allowed_signers';Set-Content -Path $allowed -Value ('tinycmdr-release '+$pub) -Encoding ASCII;$sig=Join-Path $w 'SHA256SUMS.sig';$sums=Join-Path $w 'SHA256SUMS';$line=$q+$ssh.Source+$q+' -Y verify -f '+$q+$allowed+$q+' -I tinycmdr-release -n tinycmdr-release -s '+$q+$sig+$q+' < '+$q+$sums+$q;& $env:ComSpec /c $line;if($LASTEXITCODE -ne 0){Fail 'the release signature did not verify against the release key.'};Write-Host 'tinycmdr: the release signature verified'}else{Write-Host 'tinycmdr: no release key on this install - checking the SHA-256 only'};& (Join-Path $w 'update.ps1') -Dir $d;$rc=$LASTEXITCODE;Remove-Item -LiteralPath $w -Recurse -Force -ErrorAction SilentlyContinue;exit $rc}catch{Remove-Item -LiteralPath $w -Recurse -Force -ErrorAction SilentlyContinue;Fail ('the updater could not be fetched or checked: '+$_.Exception.Message)}"
exit /b %ERRORLEVEL%

:tc_update_local
"%PY%" -c "%LAUNCH%" "%HERE%." %*
exit /b %ERRORLEVEL%

:findpy
for /f "delims=" %%I in ('where %~1 2^>nul') do (
    echo(%%I| findstr /i /c:"WindowsApps" >nul
    if errorlevel 1 if not defined PY set "PY=%%I"
)
exit /b 0
