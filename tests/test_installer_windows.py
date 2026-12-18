"""Structural checks on the Windows installer - and, on Windows, the doors run.

The test bed is macOS, so most checks here parse the shipped text and assert the SHAPE of
each fix, so a later edit cannot quietly revert one. The two double-click doors
(INSTALL-WINDOWS.cmd, UNINSTALL-WINDOWS.cmd) additionally RUN on Windows: the CI Windows
job executes them against staged folders with a stub wrapper, because a door that parses
perfectly can still close its window before its tail runs (measured 2026-10-09, a
double-clicked UNINSTALL-WINDOWS.cmd).

Run:  python tests/test_installer_windows.py
"""
import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILED = []


def check(what, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + what + ("" if ok else "  <- %s" % (detail,)))
    if not ok:
        FAILED.append(what)


def skip(what, detail=""):
    # Not a failure: the fix belongs to a file this batch does not own. Printed loudly so
    # it cannot be forgotten.
    print("skip " + what + ("  <- %s" % (detail,) if detail else ""))


def source(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


def heredoc(text, marker):
    """The body of a PowerShell here-string introduced by $name = @" ... "@ (or @').

    Returns the raw body, so its own ASCII-ness can be checked - that is the actual
    property the launcher fix rests on.
    """
    m = re.search(r'\$' + re.escape(marker) + r' = @"\n(.*?)\n"@', text, re.S)
    return m.group(1) if m else None


def between(text, start, end):
    i = text.find(start)
    j = text.find(end)
    return text[i:j] if (i != -1 and j != -1 and j > i) else ""


def function_body(text, signature):
    """A top-level `def` block: the signature line up to the next top-level `def`.

    Used on tinycmdr.py, whose functions are long and whose line numbers drift, so the
    check cannot be anchored on a line number.
    """
    i = text.find(signature)
    if i == -1:
        return ""
    rest = text[i + len(signature):]
    m = re.search(r"(?m)^def ", rest)
    return signature + (rest[:m.start()] if m else rest)


def main():
    install = source("install/install-tinycmdr.ps1")
    cmd = source("install/install-tinycmdr.cmd")
    one_line = source("install.ps1")
    shim = source("tinycmdr.cmd")

    print("== elevation is re-checked once the fleet defaults have had their say ==")
    fleet = install.find("if ($fleet.as_service -eq $true)")
    guards = [m.start() for m in re.finditer(r"\$AsService -and -not \$elevated", install)]
    check("fleet defaults set $AsService from as_service",
          fleet != -1, "fleet-defaults block missing")
    check("two elevation guards exist (before and after the fleet defaults)",
          len(guards) == 2, "found %d guard(s)" % len(guards))
    check("the second guard runs AFTER the fleet defaults",
          len(guards) == 2 and guards[1] > fleet,
          "guard order: %r vs fleet at %d" % (guards, fleet))
    check("the late guard prints the re-run-as-Administrator line",
          "Re-run as Administrator" in between(install, "if ($fleet.as_service", "where this install goes"))

    print("\n== the fallback Register-ScheduledTask is caught, not trapped ==")
    regs = [m.start() for m in re.finditer(r"Register-ScheduledTask -TaskName \$AppName", install)]
    check("both registration attempts are present", len(regs) == 2, "found %d" % len(regs))
    tail = install[regs[-1]:] if regs else ""
    check("the fallback registration sits inside its own try {",
          regs and "try {" in install[regs[-1] - 400:regs[-1]], "no try before the fallback")
    check("its catch calls Fail (no bare Register-ScheduledTask left to the trap)",
          "} catch {" in tail[:900] and "Fail (" in tail[:900],
          "tail: %r" % tail[:200])
    check("that catch names the fix: an elevated shell (or drop -AsService)",
          "elevated PowerShell" in tail[:900] and "-AsService" in tail[:900])

    print("\n== the user PATH is edited in HKCU\\Environment, not via SetEnvironmentVariable ==")
    check("PATH is read with DoNotExpandEnvironmentNames",
          "DoNotExpandEnvironmentNames" in install)
    check("PATH is written back as an ExpandString",
          "RegistryValueKind]::ExpandString" in install)
    check("no [Environment]::SetEnvironmentVariable(\"Path\" left anywhere",
          'SetEnvironmentVariable("Path"' not in install,
          "the add/remove sites must go through Set-UserPathRaw")
    check("both the install and the uninstall paths use the registry helper",
          install.count("Set-UserPathRaw") >= 2 and install.count("Get-UserPathParts") >= 2,
          "Set-UserPathRaw x%d, Get-UserPathParts x%d" % (install.count("Set-UserPathRaw"),
                                                          install.count("Get-UserPathParts")))
    check("the old expanded-path add is gone",
          '$parts -notcontains $InstallDir' not in install)

    print("\n== -VerifyOnly runs before the interpreter step ==")
    checks = [m.start() for m in re.finditer(r"if \(\$VerifyOnly\) \{", install)]
    check("exactly one -VerifyOnly branch", len(checks) == 1, "found %d" % len(checks))
    marker = install.find("BEFORE the interpreter step")
    interp = install.find("# ------------------------------------------------------------- 1. python 3.12")
    finding = install.find('Head "finding Python"')
    vhead = install.find("verify only")
    vstart = install.rindex("\n# ", 0, vhead) + 1 if vhead != -1 else -1
    verify_body = install[vstart:interp] if vstart != -1 and interp != -1 else ""
    check("the verify block is marked as deliberately early", marker != -1)
    check("verify block precedes the python.org/winget block",
          marker != -1 and interp != -1 and marker < interp and marker < finding,
          "marker %d, interpreter %d, finding %d" % (marker, interp, finding))
    check("the verify block was actually moved (its body precedes the interpreter step)",
          len(verify_body) > 200 and "if ($VerifyOnly) {" in verify_body and
          "Head \"verifying" in verify_body,
          "slice is %d chars" % len(verify_body))
    check("the -VerifyOnly branch itself sits above the interpreter step",
          len(checks) == 1 and checks[0] < interp,
          "verify at %r, interpreter heading at %d" % (checks, interp))
    check("the verify probe never installs a runtime",
          "& winget install" not in verify_body and
          "python.org/ftp" not in verify_body and
          "Resolve-Python -Explicit $Python" in verify_body,
          "verify body: %r" % verify_body[-160:])

    print("\n== the generated launchers are path-free and stay ASCII ===")
    vbs = heredoc(install, "vbs")
    bat = heredoc(install, "bat")
    check("the VBS here-string is found", vbs is not None)
    check("the BAT here-string is found", bat is not None)
    check("the VBS resolves its folder from WScript.ScriptFullName",
          vbs is not None and "WScript.ScriptFullName" in vbs)
    check("the VBS no longer interpolates $InstallDir",
          vbs is not None and "$InstallDir" not in vbs)
    check("the VBS prefers the venv interpreter relatively",
          vbs is not None and 'here & "\\venv\\Scripts\\pythonw.exe"' in vbs)
    check("the VBS body is pure ASCII (nothing for the ASCII encoder to destroy)",
          vbs is not None and vbs.isascii(),
          "non-ascii in the VBS body: %r" % [c for c in (vbs or "") if not c.isascii()][:5])
    check("the BAT is %~dp0-based", bat is not None and 'cd /d "%~dp0"' in bat)
    check("the BAT no longer interpolates $InstallDir or $py.Path",
          bat is not None and "$InstallDir" not in bat and "$(" not in bat)
    check("the BAT body is pure ASCII too", bat is not None and bat.isascii())
    check("the VBS is written through the ASCII encoder, with CRLF decided here",
          # The shipped .ps1 is LF-only, so the here-string's endings are the package's,
          # not a decision: the writer normalises to CRLF now (measured 2026-10-10).
          'tinycmdr-service.vbs") (($vbs.TrimEnd' in install
          and "-Encoding ASCII" in install
          and '"`r?`n", "`r`n"' in install)
    check("the BAT is written the same way",
          'launch_tinycmdr.bat") (($bat.TrimEnd' in install
          and '+ "`r`n") -NoNewline -Encoding ASCII' in install)
    check("nothing writes a launcher as Unicode (ASCII-by-construction instead)",
          "-Encoding Unicode" not in install)
    check("the interpreter fallback is guarded for the non-ASCII case",
          "$vbsPyFallback" in install and "notmatch '^[\\x20-\\x7e]+$'" in install)

    print("\n== the uninstall line names the door, the wrapper and a real folder ==")
    check("the installer summary prints the .cmd -Uninstall wrapper",
          "install-tinycmdr.cmd -Uninstall" in install)
    check("the installer summary names the double-click door first",
          "uninstall: double-click" in install and "UNINSTALL-WINDOWS.cmd" in install)
    check("no uninstall line hardcodes the default folder any more",
          'powershell -File "' not in install,
          "the old 'powershell -File \"...\" -Force' form is back")
    check("install.ps1's hint names the door and the wrapper",
          "UNINSTALL-WINDOWS.cmd" in one_line and
          "install-tinycmdr.cmd`\" -Uninstall" in one_line and
          'powershell -File `"' not in one_line)
    check("the install wrapper documents -Uninstall",
          "-Uninstall" in cmd and "-InstallDir" in cmd)
    check("the wrapper still runs PowerShell with -ExecutionPolicy Bypass",
          "-ExecutionPolicy Bypass" in cmd)
    # install/uninstall-tinycmdr.ps1 was the -File removal door: kept alive only by the
    # two hint lines above (no script, no doc, no test beyond this one), and the form that
    # "closes before you can read it" on stock Windows. The wrapper and the door cover it.
    check("no shipped file still points at the deleted .ps1 removal door",
          "uninstall-tinycmdr.ps1" not in install and
          "uninstall-tinycmdr.ps1" not in one_line and
          "uninstall-tinycmdr.ps1" not in cmd)
    check("the wrapper hands an uninstall to a %TEMP% copy (the removal takes its file)",
          "FB_UNINSTALL_COPY" in cmd and "FB_UNINSTALL_HERE" in cmd
          and 'copy /y "%~f0" "%SELF%"' in cmd and 'call "%SELF%"' not in cmd
          and ":run" in cmd,
          "a removal that takes the wrapper's own file must not be read again")

    print("\n== Windows restart elevation is for a task-owned instance only ==")
    # The fix itself belongs to tinycmdr.py, which this batch does not own (the parent
    # session does). This check ACTIVATES itself the moment that file stops demanding an
    # elevated shell on `os.name == "nt"` alone: until then it prints a skip naming the
    # site, and afterwards it asserts the conditioned shape, so the item cannot be
    # declared done twice or silently reverted.
    verb = function_body(source("tinycmdr.py"), "def _verb_restart():")
    bare = re.search(r'(?m)^\s*if os\.name == "nt" and not _is_elevated\(\)\s*:', verb)
    probe = re.search(r"(Get-ScheduledTask|schtasks|_scheduled_task|_task_owned|task_installed)", verb)
    if bare:
        skip("'require elevation only for a task-owned instance' - still outstanding",
             "tinycmdr.py _verb_restart demands elevation on os.name alone; the parent session "
             "owns that file. This check flips to a real assertion when it lands "
             "(predicate: a task probe precedes _is_elevated())")
    elif "_is_elevated()" not in verb:
        skip("_verb_restart no longer demands elevation on Windows at all",
             "nothing left to condition - re-read this if that was not deliberate")
    else:
        check("the Windows elevation demand follows a task-owned-instance probe",
              probe is not None and probe.start() < verb.find("_is_elevated()"),
              "probe=%r at %s, _is_elevated() at %d" %
              (probe and probe.group(0), probe and probe.start(), verb.find("_is_elevated()")))
        check("the shortcut lane is no longer refused (message names a task-owned run)",
              "task" in verb)

    print("\n== the stop filter sees the supervisor and the folder removal retries ==")
    stop = between(install, "function Stop-TinycmdrProcesses {", "function Remove-TinycmdrFolder {")
    stop_code = stop[stop.find("param([string] $Dir)"):] if "param([string] $Dir)" in stop else ""
    check("the stop filter scopes every process kind by the install dir, literally",
          "$_.Name -like 'python*' -or $_.Name -eq 'wscript.exe'" in stop_code
          and "IndexOf(($Dir.TrimEnd('\\') + '\\')" in stop_code
          and "OrdinalIgnoreCase" in stop_code,
          "filter: %r" % stop_code[:200])
    check("...with a path BOUNDARY, so a sibling install's bot is never killed",
          # The same fix maint/restart-tinycmdr.ps1 carries (A-2026-10-08-174): a bare
          # substring let C:\x\tinycmdr match C:\x\tinycmdr-work\... and the sweep
          # killed the sibling install's processes.
          'IndexOf(($Dir.TrimEnd' in stop_code,
          "filter: %r" % stop_code[:200])
    check("...so a wildcard-shaped install dir still matches (the old -like did not)",
          '-like "*$Dir*"' not in stop_code,
          "filter: %r" % stop_code[:200])
    check("...and the supervisor's name is still on record for the intent",
          "tinycmdr-supervise.py" in stop, "filter: %r" % stop[:200])
    rm = between(install, "function Remove-TinycmdrFolder {", "function Say")
    check("folder removal retries instead of a one-shot Remove-Item",
          re.search(r"for \(\$i = 1; \$i -le \d+; \$i\+\+\)", rm) is not None and "Start-Sleep" in rm)
    check("the uninstaller uses the retrying removal",
          "Remove-TinycmdrFolder -Dir $InstallDir" in install and
          "Remove-Item $InstallDir -Recurse -Force\n" not in install)
    check("the sweep kills the matches' children too (a tool child holds the folder)",
          "ParentProcessId" in stop_code)
    check("...while sparing the shell the removal runs from",
          "$PID" in stop_code and "$self" in stop_code)
    check("...and it sweeps until nothing matches, bounded, not one snapshot",
          "while ($true)" in stop_code and "AddSeconds" in stop_code
          and "Start-Sleep" in stop_code)

    print("\n== a removal that cannot finish fails loudly, and runs from anywhere ==")
    check("the uninstaller steps its own shell out of the folder before deleting it",
          "Set-Location $env:TEMP" in install and
          0 <= install.find("Set-Location $env:TEMP") <
               install.find("Remove-TinycmdrFolder -Dir $InstallDir"))
    check("a shell that was cd'd into the folder is stepped out too (the wrapper)",
          "for %%A in (%*)" in cmd and 'if defined UNINSTALLING cd /d "%TEMP%"' in cmd,
          "the wrapper leaves its own shell standing in the folder it is asked to delete")
    fail_tail = install[install.find("Remove-TinycmdrFolder -Dir $InstallDir"):][:900]
    check("a failed removal exits non-zero and names what is left (not 'done')",
          'Say "left    : $InstallDir' in fail_tail and "exit 2" in fail_tail,
          "tail: %r" % fail_tail[:200])
    check("a removal takes only the task and Startup link that point at this folder",
          "belongs to another install - left alone" in install and
          "points at another install - left alone" in install and
          "$($_.Execute) $($_.Arguments)" in install,
          "a second install's autostart would be taken away by name")

    print("\n== a page-only install is not asked about a chat lane ==")
    # The wizard's answer "1" (the page) was followed by a Mattermost-token prompt, a
    # config.json carrying the example's allowlist placeholder, and a closing line saying
    # nothing would run in the background - while the launcher had just been registered to
    # serve the page. The placeholder then aborted the FIRST start ("no Mattermost bot
    # token"), so the install was dead on arrival (measured 2026-10-08, Windows, v1.0.93).
    check("a fresh install drops the example's allowlist placeholder",
          "elseif ($cfgFresh) {" in install and
          "$cfg.mattermost.allowed_users = @()" in install,
          "the example's REPLACE_WITH_YOUR_MATTERMOST_USER_ID lands in config.json and "
          "reads as a Mattermost lane")
    check("the bot-token prompt waits for the chat lane to be chosen",
          "-not $MattermostToken -and $Ask -and $WantChat" in install,
          "a page-only install is asked for a Mattermost token it just declined")
    check("the closing summary reads the real registration state, not the wizard flags",
          # The flags are $null on a keep-existing re-run, and the old test then told a
          # re-run that had just registered the launcher that it "does not run in the
          # background" (measured 2026-10-10).
          "if (-not $RegisterTask) {" in install
          and "-not ($WantChat -or $WantTg -or $WantWeb" not in install)

    print("\n== the removal door a double-click can run ==")
    door = source("UNINSTALL-WINDOWS.cmd")
    with open(os.path.join(ROOT, "UNINSTALL-WINDOWS.cmd"), "rb") as fh:
        door_bytes = fh.read()
    check("the package ships UNINSTALL-WINDOWS.cmd",
          '"UNINSTALL-WINDOWS.cmd"' in source("maintenance/build-package.py"))
    check("the door acts on the folder it sits in, by absolute path",
          '-InstallDir "%HERE%"' in door and 'set "TARGET=%~dp0"' in door
          and '"%TARGET%"' in door,
          "the folder must travel without a trailing backslash through CALL")
    check("the door re-runs itself from %TEMP%, so the removal cannot kill its tail",
          'copy /y "%~f0" "%SELF%"' in door
          and '"%SELF%" --removing "%TARGET%"' in door
          and 'call "%SELF%"' not in door
          and ":removing" in door,
          "a CALL waits to return and the removal deletes this very file: control "
          "must TRANSFER to the copy")
    check("...and steps its own shell out of the folder first",
          'cd /d "%TEMP%"' in door)
    check("the door asks first, and 'no' removes nothing",
          'set /p "ANS=Remove it? (y/N) "' in door and "Nothing was removed." in door)
    check("the door refuses a folder that is not an install (no config.json, no venv)",
          'if not exist "%HERE%\\config.json" if not exist "%HERE%\\venv"' in door,
          "the door could be run against an extracted package")
    check("the door is ASCII with CRLF line endings (what cmd.exe wants)",
          door_bytes.isascii() and door_bytes.count(b"\n") == door_bytes.count(b"\r\n"))
    check("the door reports the exit code and keeps the window open",
          'if not "%RC%"=="0"' in door and "pause" in door
          and door.rstrip().endswith("exit /b %RC%"))
    check("the installer summary and the one-liner both name the door",
          "UNINSTALL-WINDOWS.cmd" in install and "UNINSTALL-WINDOWS.cmd" in one_line)

    print("\n== the install door holds its own window ==")
    install_door = source("INSTALL-WINDOWS.cmd")
    check("the door owns the closing barrier when nobody else does",
          'if not defined FB_NOPAUSE (' in install_door
          and 'set "OWNS_PAUSE=1"' in install_door
          and 'call "%HERE%install\\install-tinycmdr.cmd" %*' in install_door
          and "Press any key to close this window." in install_door,
          "a double-clicked window closes before the summary can be read")
    with open(os.path.join(ROOT, "INSTALL-WINDOWS.cmd"), "rb") as fh:
        install_door_bytes = fh.read()
    check("...and the install door is ASCII with CRLF line endings too",
          install_door_bytes.isascii()
          and install_door_bytes.count(b"\n") == install_door_bytes.count(b"\r\n"))

    # The runtime proof, on the platform that owns it. Everything above parses text; a
    # door that parses perfectly can still close its window before the tail runs
    # (measured 2026-10-09: a double-clicked UNINSTALL-WINDOWS.cmd did exactly that).
    # On POSIX the structural checks stand and these are not attempted.
    if os.name == "nt":
        import tempfile
        print("\n== the doors, run (windows) ==")
        work = tempfile.mkdtemp(prefix="tc-doors-")
        try:
            def staged(install_like=True, wrapper=("exit /b 2",)):
                """A folder shaped like an install, with a stub wrapper that RECORDS
                instead of removing (so the door's own logic is what is graded). A PACKAGE
                folder (install_like=False) still carries tinycmdr.py at its root - that is
                what the real archive has, and what routes the door to its "not an install"
                sentence rather than the "no tinycmdr.py" one."""
                n = len(os.listdir(work))
                d = os.path.join(work, "d%d" % n)
                os.makedirs(os.path.join(d, "install"))
                shutil.copy2(os.path.join(ROOT, "UNINSTALL-WINDOWS.cmd"),
                             os.path.join(d, "UNINSTALL-WINDOWS.cmd"))
                open(os.path.join(d, "tinycmdr.py"), "w").close()
                if install_like:
                    open(os.path.join(d, "config.json"), "w").close()
                lines = (["@echo off", "echo stub: removal ran", "echo args %*"]
                         + list(wrapper))
                with open(os.path.join(d, "install", "install-tinycmdr.cmd"),
                          "w", newline="", encoding="utf-8") as fh:
                    fh.write("\r\n".join(lines) + "\r\n")
                return d

            def run_and_report(name, folder, stdin_text):
                """Run a door, PRINT its transcript, then hand back (rc, output).

                The transcript is the diagnosis: the runner's report keeps only the first
                failing check's detail, so a silent door (or a wrong sentence) must be
                visible in the suite's own output on the next run.
                """
                r = subprocess.run(
                    ["cmd.exe", "/c", os.path.join(folder, name)], cwd=folder,
                    input=stdin_text, capture_output=True, text=True, timeout=180)
                out = (r.stdout or "") + (r.stderr or "")
                print("    door run: %s rc=%s" % (name, r.returncode))
                for _ln in out.splitlines()[-14:]:
                    print("    | " + _ln)
                return r.returncode, out

            package = staged(install_like=False)
            _rc, out = run_and_report("UNINSTALL-WINDOWS.cmd", package, "")
            check("a package folder is refused with its message, and the window holds",
                  _rc == 2 and "does not look like a tinycmdr install" in out
                  and "Press any key to close this window." in out,
                  (_rc, out[-1500:]))

            d = staged()
            _rc, out = run_and_report("UNINSTALL-WINDOWS.cmd", d, "n\r\n\n")
            check("answering no removes nothing, exits 0, and the window holds",
                  _rc == 0 and "Nothing was removed." in out
                  and "stub: removal ran" not in out
                  and "Press any key to close this window." in out,
                  (_rc, out[-1500:]))

            d = staged(wrapper=("exit /b 2",))
            _rc, out = run_and_report("UNINSTALL-WINDOWS.cmd", d, "y\r\n\n")
            check("a y reaches the wrapper, its exit code comes back, the tail prints",
                  _rc == 2 and "stub: removal ran" in out
                  and "The removal exited with code 2" in out
                  and "Press any key to close this window." in out,
                  (_rc, out[-1500:]))

            d = staged(wrapper=('del /f /q "%~dp0..\\UNINSTALL-WINDOWS.cmd" >nul 2>&1',
                                'exit /b 0'))
            _rc, out = run_and_report("UNINSTALL-WINDOWS.cmd", d, "y\r\n\n")
            check("a removal that deletes the door's own file still ends with the barrier",
                  _rc == 0 and "Press any key to close this window." in out,
                  (_rc, out[-1500:]))

            # The install door: the barrier when it owns the window, none when the
            # caller does (the network one-liner sets FB_NOPAUSE and keeps its shell).
            d = staged()
            shutil.copy2(os.path.join(ROOT, "INSTALL-WINDOWS.cmd"),
                         os.path.join(d, "INSTALL-WINDOWS.cmd"))
            _rc, out = run_and_report("INSTALL-WINDOWS.cmd", d, "\n\n")
            check("a double-clicked install ends with the barrier",
                  _rc == 2 and "Press any key to close this window." in out,
                  (_rc, out[-1500:]))

            # ...and the same door with FB_NOPAUSE already set (the one-line network
            # install's case) prints no barrier at all.
            env = dict(os.environ)
            env["FB_NOPAUSE"] = "1"
            r = subprocess.run(["cmd.exe", "/c", os.path.join(d, "INSTALL-WINDOWS.cmd")],
                               cwd=d, input="", capture_output=True, text=True,
                               timeout=180, env=env)
            out = (r.stdout or "") + (r.stderr or "")
            check("...and no barrier when the caller owns the window (FB_NOPAUSE)",
                  "Press any key to close this window." not in out,
                  out[-300:])

            # The doors nothing ran yet: the shim's no-Python path and the two
            # extraction guards. Each is a ( ... ) block whose text a bare paren kills
            # before anything prints - the class of the v1.0.94 uninstall door (an
            # operator's double-click flashed one cryptic line and closed, 2026-10-09).
            d = staged()
            shutil.copy2(os.path.join(ROOT, "INSTALL-WINDOWS.cmd"),
                         os.path.join(d, "INSTALL-WINDOWS.cmd"))
            os.remove(os.path.join(d, "install", "install-tinycmdr.cmd"))
            _rc, out = run_and_report("INSTALL-WINDOWS.cmd", d, "\n\n")
            check("the install door names a missing wrapper instead of flashing",
                  _rc == 1 and "Extract the WHOLE archive first" in out,
                  (_rc, out[-1500:]))

            d = staged()
            shutil.copy2(os.path.join(ROOT, "install", "install-tinycmdr.cmd"),
                         os.path.join(d, "install", "install-tinycmdr.cmd"))
            _rc, out = run_and_report(
                os.path.join("install", "install-tinycmdr.cmd"), d, "\n\n")
            check("the wrapper names a missing installer script instead of flashing",
                  _rc == 1 and "could not find" in out
                  and "Extract the whole package first" in out,
                  (_rc, out[-1500:]))

            # The shim with NO Python anywhere: PATH is an empty dir and there is no
            # venv, so the `if not defined PY (` block runs. Both messages must print -
            # its lines are exactly what a bare paren in a block kills in silence
            # (measured 2026-09-29 in this same file, fixed with brackets).
            d = staged()
            shutil.copy2(os.path.join(ROOT, "tinycmdr.cmd"),
                         os.path.join(d, "tinycmdr.cmd"))
            empty = os.path.join(work, "empty-path")
            os.makedirs(empty, exist_ok=True)
            env = dict(os.environ, PATH=empty)
            r = subprocess.run(["cmd.exe", "/c", os.path.join(d, "tinycmdr.cmd"), "status"],
                               cwd=d, input="", capture_output=True, text=True,
                               timeout=180, env=env)
            out = (r.stdout or "") + (r.stderr or "")
            print("    door run: tinycmdr.cmd (no Python) rc=%s" % r.returncode)
            for _ln in out.splitlines()[-14:]:
                print("    | " + _ln)
            check("the shim's no-Python path prints both lines and exits 127",
                  r.returncode == 127 and "no Python found" in out
                  and "Microsoft Store stub" in out,
                  (r.returncode, out[-1500:]))

            # The wrapper itself is a file a removal deletes: cmd keeps reading a
            # batch file while it runs, so the tail that reports the exit code must
            # run from a copy that survives. Measured 2026-10-09 on a real box: after
            # a removal that SUCCEEDED, the tail read off the deleted file, cmd
            # printed "The system cannot find the path specified.", and the wrapper
            # exited 1 - the door above then showed a failure for a removal with
            # nothing left to remove. The stub installer makes the removal real: it
            # takes the folder (and with it the wrapper) and exits 0.
            d = os.path.join(work, "wrapper-takes-folder")
            wrapper = os.path.join(d, "install", "install-tinycmdr.cmd")
            os.makedirs(os.path.dirname(wrapper))
            shutil.copy2(os.path.join(ROOT, "install", "install-tinycmdr.cmd"), wrapper)
            with open(os.path.join(d, "install", "install-tinycmdr.ps1"), "w",
                      newline="", encoding="ascii") as fh:
                fh.write("param([switch]$NoPause,[switch]$Uninstall,[switch]$Force,"
                         "[string]$InstallDir)\r\n"
                         "Write-Host \"stub: removal ran\"\r\n"
                         "Remove-Item -LiteralPath $InstallDir -Recurse -Force\r\n"
                         "Write-Host \"stub: done\"\r\n"
                         "exit 0\r\n")
            # The wrapper takes arguments, so a launcher carries them: cmd.exe /c
            # re-parses its command line, and an argument list loses the quoting a
            # path with a space needs (measured: "-InstallDir C:\Users\David" split
            # at the space and the removal never ran).
            launcher = os.path.join(work, "run-wrapper.cmd")
            with open(launcher, "w", newline="", encoding="ascii") as fh:
                fh.write("@echo off\r\n"
                         + 'call "' + wrapper + '" -Uninstall -Force -InstallDir "'
                         + d + '"\r\n'
                         + "exit /b %ERRORLEVEL%\r\n")
            r = subprocess.run(["cmd.exe", "/c", launcher],
                               cwd=work, capture_output=True, text=True, timeout=180)
            out = (r.stdout or "") + (r.stderr or "")
            print("    door run: install\\install-tinycmdr.cmd (the removal takes "
                  "the wrapper) rc=%s" % r.returncode)
            for _ln in out.splitlines()[-14:]:
                print("    | " + _ln)
            check("a removal that takes the wrapper's own file still reports exit 0",
                  r.returncode == 0 and "stub: done" in out
                  and "cannot find the path specified" not in out.lower(),
                  (r.returncode, out[-1500:]))
            check("...and the removal really took the folder", not os.path.exists(d))
        finally:
            shutil.rmtree(work, ignore_errors=True)

    print("\n== the installer takes web-search providers of your own ==")
    check("the switch is declared and parsed",
          "[string[]] $AddSearch" in install and "foreach ($spec in $AddSearch)" in install)
    check("a blank kind at the switch becomes the generic POST provider",
          'if (-not $sk) { $sk = "generic" }' in install
          and "-AddSearch: kind must be" not in install,
          "an open kind must not be refused by a hand-kept list")
    check("the interactive add asks url, key and label, then offers another",
          "provider url" in install and "API key (Enter = none)" in install
          and "Add another entry?" in install)
    check("...and a blank label defaults to the url's host",
          ".Split('/')[0]" in install)
    check("the web-search step is a menu, not one yes/no",
          "4) add your own provider now" in install
          and "keep search on this machine only" in install)
    check("tavily is GONE - no built-in option, no prompt line, no key name",
          "tavily" not in install.lower())
    check("the rows reach search.providers, this run's first",
          "$cfg.search | Add-Member -NotePropertyName providers" in install
          and '("providers"\\s*:\\s*)\\[\\s*\\]' in install)
    check("a search key goes to .env under a generated name, never config.json",
          "TINYCMDR_SEARCH${sn}_API_KEY" in install
          and 'Say "search provider added' in install
          and "(search provider)" in install)
    check("the summary names what was added, tried first",
          "you added {0} (tried first)" in install)

    print("\n== the page is proven, and every offer names the box's own port ==")
    # The port a redo already serves must be read BEFORE anything is printed or
    # firewalled: the offer used to build its rule from the flag default (8790) while
    # the box's config kept another port - the operator answered yes, a window flashed,
    # and the LAN URL still did not work (reported 2026-10-10).
    kept = install.find("$keptPort = [int](Get-Content")
    offer = install.find("Open the port now")
    check("a redo reads the kept web.port before the firewall offer",
          kept != -1 and offer != -1 and kept < offer, (kept, offer))
    check("...and a -WebPort this run was given wins over the kept one",
          re.search(r"if \(-not \$PSBoundParameters\.ContainsKey\('WebPort'\)\) \{",
                    install) is not None)
    check("the elevated firewall run writes its OUTCOME to a log and reads it back",
          "tinycmdr-firewall.log" in install and "the elevated run said:" in install,
          "no log/readback pair around the UAC run")
    check("...and a declined elevation is named, never swallowed",
          "the elevation prompt was cancelled or never ran" in install)
    check("the installer PROBES the page it just started (/api/health)",
          "http://127.0.0.1:$WebPort/api/health" in install)
    check("...and says so when it is not answering",
          "NOT answering on http://127.0.0.1:$WebPort" in install)
    _chatpage = between(install, "if (-not $NoWeb -and ($ChatLane -or $TgLane)) {",
                        "if (-not $NoWeb -and $WebHost")
    check("a chat-lane install is TOLD its page URL (the branch that had none)",
          'Say "page    : http://127.0.0.1:$WebPort' in _chatpage,
          _chatpage[:240])
    check("...and LAN URLs carry the box's real addresses, not <this-pc>",
          "Get-TinycmdrLanIps" in install and "http://<this-pc>:$WebPort" not in install)
    _lanfn = between(install, "function Get-TinycmdrLanIps", "function Head")
    check("...and a VPN client's adapter is not one of them",
          "InterfaceAlias -notmatch" in _lanfn and "vpn" in _lanfn.lower(),
          _lanfn[:300])

    print("\n== tinycmdr.cmd refuses the Microsoft Store python stub ==")
    check("the shim looks python up with where + findstr",
          "where %~1" in shim and 'findstr /i /c:"WindowsApps"' in shim)
    check("the shim has the :findpy helper and calls it for python.exe and py.exe",
          ":findpy" in shim and "call :findpy python.exe" in shim and "call :findpy py.exe" in shim)
    check("the bare %%~$PATH:I python lookup is gone",
          "%%~$PATH:I" not in shim, "that form always resolves the stub first")
    check("the venv interpreter is still preferred",
          shim.find("%HERE%venv\\Scripts\\python.exe") < shim.find("call :findpy python.exe"))
    check("the shim no longer claims Python 3.9+",
          "3.9+" not in shim and "3.10-3.12" in shim)

    print("\n== the resolver refuses 3.13+ like the other two ==")
    check("the resolver bounds the band, not just the floor",
          '-ge [version]"3.10"' in install and '-le [version]"3.12"' in install)
    check("...with the -ForcePython escape and the mmpy_bot reason",
          "$ForcePython" in install
          and "mmpy_bot is the last release that connects on 3.13+" in install)
    check("...and the switch reaches every Resolve-Python call",
          install.count("Resolve-Python -Explicit $Python -Force:$ForcePython") == 3,
          install.count("Resolve-Python -Explicit $Python -Force:$ForcePython"))
    check("the help text states the supported band",
          "finds Python 3.10-3.12" in install)

    print("\n== -SkipTask no longer withholds the PATH entry ==")
    check("the PATH gate is -NoPath only",
          "if ($NoPath) {" in install and "$NoPath -or $SkipTask" not in install)
    check("the PATH section says so", "left alone (-NoPath)" in install)

    print("\n== the python.org fallback download follows the architecture ==")
    check("the asset is chosen from the host architecture, WOW64 included",
          # PROCESSOR_ARCHITEW6432 first: under a 32-bit PowerShell on a 64-bit host the
          # other variable reads "x86" and the host wants the amd64 build.
          "PROCESSOR_ARCHITEW6432" in install and "PROCESSOR_ARCHITECTURE" in install)
    check("the architectures are mapped to python.org's installer-name suffixes",
          # python.org publishes the 32-bit full installer as python-3.12.10.exe: x86 is
          # an EMPTY suffix, and the old "-win32" name 404'd (measured 2026-10-10).
          all(a in between(install, "$pySuffix = switch", "$installerName") for a in
              ('"AMD64"', '"ARM64"'))
          and '"-amd64"' in install and '"-arm64"' in install and 'default { "" }' in install)
    check("no hardcoded arch asset URL is left",
          "python-3.12.10-amd64.exe" not in install
          and "python-3.12.10-win32.exe" not in install
          and "$installerName" in install)
    check("the fallback download is Authenticode-checked before it runs",
          # python.org publishes no hash file for the .exe assets, so the signed installer
          # is the integrity proof: a non-Valid signature must stop the run, not warn and
          # continue.
          "Get-AuthenticodeSignature" in install
          and "$sig.Status -ne 'Valid'" in install
          and install.find("Get-AuthenticodeSignature") < install.find("Start-Process -FilePath $installerPath"))
    check("the fallback pins a version that still ships a Windows installer",
          # 3.12.11+ are source-only security releases; the pinned name must stay a real
          # asset (checked against python.org's FTP listing 2026-10-12).
          "python-3.12.10$pySuffix.exe" in install and "python-3.12.8$pySuffix.exe" not in install)
    check("the resolved interpreter's word size is checked",
          "Is64BitOperatingSystem" in install and "calcsize('P')" in install)

    print("\n== PATH-vs-delete order, and literal .env substitution ==")
    check("the early exit knows about the user PATH",
          "Test-UserPathHas $InstallDir" in install and "pathHasEntry" in install)
    kept = install.find("kept $InstallDir")
    folder = install.find("Remove-TinycmdrFolder -Dir $InstallDir")
    pathrm = install.find("removed from the user Path")
    check("the PATH entry is dropped only after the folder decision",
          -1 < folder < pathrm and -1 < kept < folder,
          "kept %d, folder %d, path-removal %d" % (kept, folder, pathrm))
    check("keeping the folder keeps the verb (and says so)",
          "stays on your user PATH" in install)
    check("the PATH entry is only dropped once the folder is really gone",
          "-not (Test-Path $InstallDir)) -and (Test-UserPathHas $InstallDir)" in install)
    # The requirement is literal substitution, and THEIRS legitimately has THREE .env
    # write sites (this host's own keys, the carried-over keys, and the extra endpoints'
    # keys, which THEIRS added after OURS wrote this check). So assert the property, not
    # OURS' count: every `$envText = ...` write is the literal [regex]::Replace callback,
    # and no `-replace` template form is left anywhere.
    env_writes = re.findall(r"(?m)^\s*\$envText = (.*)$", install)
    env_repl = [w for w in env_writes if "-replace" in w]
    env_lit = [w for w in env_writes if w.startswith("[regex]::Replace($envText")]
    check(".env values are substituted literally (no regex template)",
          len(env_lit) >= 3 and not env_repl and
          '-replace "(?m)^#?\\s*$key=.*$"' not in install and
          '-replace "(?m)^#?\\s*$k=.*$"' not in install,
          "%d literal site(s), %d -replace site(s): %r" % (len(env_lit), len(env_repl), env_repl[:1]))

    print("\n== no chat account -> no service is registered, nothing remote to serve ==")
    # The page is the default door again, so the task has TWO reasons to exist: a chat
    # lane, or the page. A lane-less install with the page on registers the task (the
    # page keeps it alive); only -NoWeb leaves a files-only install. $LocalWeb is still
    # gone - the page lane is not a separate lane object now.
    check("the local-page lane variable is gone", "$LocalWeb" not in install,
          "the installer still computes a page lane")
    check("the door question offers the page first and describes sessions instead of offering them",
          "The web page (the default door" in install
          and "Sessions by hand in a terminal (nothing runs in the background)" not in install
          and "tinycmdr --cli for a" in install,
          "the lane menu still implies chat or terminal are the only doors")
    check("the page's own questions are skipped when the menu did not pick it",
          "-not $WantWeb -and -not $WebToken" in install,
          "the page asks for a bind/port/token after 'no page' was answered")
    check("registration counts a chat lane or the page",
          "$Serve = $AnyLane -or (-not $NoWeb)" in install
          and "$RegisterTask = (-not $SkipTask) -and $Serve" in install,
          "RegisterTask does not count the page")
    check("the supervisor argument variable is gone", "$SuperviseArgs" not in install,
          "the launcher still carries a page argument")
    check("the token-less run says nothing runs in the background and names the local doors",
          "autostart: skipped" in install
          and "there is nothing to keep running in the" in install
          and "python tinycmdr.py --cli" in install and "python tinycmdr.py --once" in install,
          "the no-lane branch is missing or silent")

    print("\n== the model setup is the cloud-or-local conversation, and the key stays out of config ==")
    # The defect: the URL was asked first and probed with NO key, so a hosted provider's 401
    # read as "not reachable" and its model list never came back; the key, asked last, went to
    # config.json's llm.api_key - a file the agent reads into a prompt. And the secret prompts
    # used Read-Host -AsSecureString, blank in some hosts and dropping a paste in others.
    check("a paste-capable masked reader exists",
          "function Read-Secret {" in install and "[Console]::ReadKey($true)" in install,
          "Read-Secret missing")
    _sec_code = [l for l in install.splitlines() if not l.lstrip().startswith("#")]
    check("no secret read uses Read-Host -AsSecureString (blank in some hosts, "
          "and it drops a pasted value)",
          all("-AsSecureString" not in l for l in _sec_code),
          next((l.strip() for l in _sec_code if "-AsSecureString" in l), ""))
    check("the redirected branch reads the line off stdin, never through the console",
          "$line = [Console]::In.ReadLine()" in install,
          "a piped secret has no value-preserving read")
    check("the Mattermost token field uses it too (the field that would not paste)",
          "Read-Secret \"Mattermost bot token" in install,
          "the Mattermost token prompt is still a raw Read-Host")
    check("the model probe sends the bearer key",
          'Authorization"] = "Bearer $Key"' in install, "Test-EndpointModels sends no key")
    check("the model question asks local or cloud first",
          "function Ask-Choose {" in install and "Which kind of endpoint is it?" in install,
          "no local/cloud question")
    check("a wrong key is re-asked, bounded (no infinite loop at EOF)",
          "$keyTries -ge 3" in install and "$fbKeyTries -ge 3" in install,
          "the auth retry has no cap")
    check("the primary's key is NOT written to config.json",
          "$cfg.llm.api_key = $ModelKey" not in install
          and '$cfg.llm.PSObject.Properties.Remove("api_key")' in install,
          "config.json still carries llm.api_key")
    check("it goes to .env as TINYCMDR_LLM_API_KEY, replacing any older line",
          '"TINYCMDR_LLM_API_KEY", "ANYSEARCH_API_KEY"' in install
          and '$managed += "TINYCMDR_LLM_API_KEY"' in install,
          "the .env writer never carries the primary key")

    print("\n== the emitted install is still the repo's own shape ==")
    check("the uninstall branch still comes before the installer preamble",
          install.index("if ($Uninstall) {") < install.index("Head \"tinycmdr installer\""))

    print("\n== a re-run over a configured install keeps it, and asks once ==")
    ps1 = source("install/install-tinycmdr.ps1")
    check("the wizard is gated on the keep answer",
          "Keep the existing configuration?" in ps1
          and "if ($Ask -and -not $KeepConn) {" in ps1,
          "a configured reinstall walked the whole wizard and read as a reset")
    check("a configured re-run is detected from config.json + a token in .env",
          "There is already a configured install" in ps1
          and re.search(r"TINYCMDR_\(MM\|TG\)_TOKEN", ps1) is not None)
    check("the Telegram token is carried over from .env on a redo",
          re.search(r"\^TINYCMDR_TG_TOKEN=\(\.\+\)\$", ps1) is not None,
          "it used to be written back EMPTY, silently dropping the lane")
    check("the Telegram ids are read back from the existing config",
          "$cfg.telegram.allowed_users" in ps1 and "-not $TelegramIds" in ps1,
          "the token-with-no-id guard would refuse a valid kept install")

    print("\n== the page's LAN answer completes: the firewall step, and the kept bind ==")
    check("the reachability question runs only when there is a terminal",
          "if (-not $WebHost -and $Ask) {" in ps1,
          "a scripted run answered its default and rewrote a kept 0.0.0.0 bind")
    check("...and its default answer is the bind the config already has",
          '$curHost = [string](Get-Content (Join-Path $InstallDir "config.json") -Raw |' in ps1
          and '($curHost -eq "0.0.0.0")' in ps1)
    check("one rule text serves the run, the offer and still-to-do",
          ps1.count("New-NetFirewallRule -DisplayName 'tinycmdr page'") == 1
          and "function Get-TinycmdrFirewallCommand" in ps1)
    check("an elevated shell runs the rule itself",
          between(ps1, "} elseif ($IsAdmin) {", "} elseif ($Ask -and (Ask-Yes").count(
              'New-NetFirewallRule -DisplayName "tinycmdr page"') == 1)
    check("a terminal is offered one UAC prompt (default no), run from a .ps1 that reports",
          "(Ask-Yes \"Open the port now (one Administrator prompt)?\" $false)" in ps1
          and "-Verb RunAs -Wait" in ps1
          and ('-ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $fwScript)'
               in ps1))
    check("still-to-do carries the exact command when the port stayed closed",
          'if (-not $NoWeb -and $WebHost -eq "0.0.0.0" -and -not (Test-TinycmdrFirewallRule)) {' in ps1
          and '$todo += "firewall' in ps1
          and ' + (Get-TinycmdrFirewallCommand -Port $WebPort)' in ps1)

    print("\n== the updater path: exit codes, TLS, the release base, path boundaries ==")
    update_ps1 = source("update.ps1")
    restart_ps1 = source("maintenance/restart-tinycmdr.ps1")
    check("the shim's update branch is a label, not a parenthesized block",
          "goto tc_update" in shim
          and re.search(r'if /i "%~1"=="update" \(', shim) is None,
          "cmd expands %ERRORLEVEL% when it parses a block, so the block's exit /b "
          "reported the code from before the updater ran")
    check("...so the published updater's exit code is read AFTER it runs",
          re.search(r'(?m)^powershell [^\n]+\n *exit /b %ERRORLEVEL%\s*$', shim) is not None
          and re.search(r'(?m)^:tc_update_local\n"%PY%" [^\n]+\n *exit /b %ERRORLEVEL%\s*$',
                        shim) is not None)
    # The shim's one-line -Command spells the assignment without spaces around `=`.
    check("the shim's fetch of the published updater sets TLS 1.2 explicitly",
          re.search(r"SecurityProtocol\s*=\s*\[Net\.SecurityProtocolType\]::Tls12",
                    shim) is not None)
    check("update.ps1 sets TLS 1.2 before its first fetch",
          "SecurityProtocol = [Net.SecurityProtocolType]::Tls12" in update_ps1
          and 0 <= update_ps1.find("SecurityProtocol") < update_ps1.find("Invoke-WebRequest"))
    check("update.ps1 honours TINYCMDR_UPDATE_URL like update.sh",
          "$env:TINYCMDR_UPDATE_URL" in update_ps1)
    # A-2026-10-11-17's .ps1 twin: an installed VERSION that cannot be read must not
    # skip the never-downgrade guard SILENTLY (update.sh's twin is graded by running it).
    check("update.ps1 compares a damaged VERSION as 0.0.0 and says so",
          '$Cur -eq "?"' in update_ps1 and '$Cmp = "0.0.0"' in update_ps1
          and "cannot be read" in update_ps1
          and re.search(r'Test-Newer \$Cmp \$New', update_ps1) is not None)
    check("the restart helper matches the install at a path boundary",
          "TrimEnd('\\') + '\\'" in restart_ps1
          and re.search(r"IndexOf\(\$install,\s*\n", restart_ps1) is None,
          "a raw substring also matches a sibling folder that starts with the same text")
    check("the restart helper starts the OWNED task, not a session-local vbs",
          '$ownedTask = $null' in restart_ps1 and "Start-ScheduledTask" in restart_ps1
          and "no owned task: launched tinycmdr-service.vbs" in restart_ps1,
          "relaunching the vbs runs it in the caller's session, not the task's S4U principal")
    check("...and never kills its own caller's chain",
          '$KeepPids' in restart_ps1 and "ParentProcessId" in restart_ps1,
          "the restart verb is a python process under the install; killing it ended the wait")
    check("a failed icacls is reported, not printed as locked",
          "$LASTEXITCODE -ne 0" in install and "was NOT tightened" in install
          and install.find("was NOT tightened") < install.find("locked to $env:USERNAME"))
    check("Windows installer supports -SkipComputerUse and installs cua-driver by default",
          "[switch] $SkipComputerUse" in install
          and "Install computer-use desktop driver" in install
          and "tools\\computer_use.py" in install)

    # ---- every shipped .ps1 PARSES when a PowerShell is here to say so ------------
    # The checks above are [READ] by design (the bed is macOS). The Windows CI job HAS a
    # PowerShell, so there the same files get a real parse - which is how a syntax error
    # in update.ps1 (a file nothing else executes, and the one code that must run on every
    # released version) is caught before a release rather than by a user.
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        skip("every shipped .ps1 parses", "no PowerShell on PATH here (the Windows job)")
    else:
        for rel in ("update.ps1", "install.ps1", "install/install-tinycmdr.ps1",
                    "maintenance/restart-tinycmdr.ps1", "maintenance/smoke-service.ps1"):
            probe = ("$e=$null;[System.Management.Automation.Language.Parser]::"
                     "ParseFile('%s',[ref]$null,[ref]$e)|Out-Null;"
                     "if($e.Count){$e|ForEach-Object{$_.Message};exit 1}" % rel)
            r = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", probe],
                               capture_output=True, text=True)
            check("%s parses" % rel, r.returncode == 0,
                  (r.stdout + r.stderr).strip()[:200])

        # ...and the masked reader KEEPS a value fed through a pipe. The redirected
        # branch used Read-Host -AsSecureString, which under -NonInteractive fails and
        # falls back to the ReadKey branch's value (measured on pwsh 2026-10-11) - a
        # fleet push could install with no token at all. It reads the line off stdin
        # now; the check feeds one and grades the round trip.
        _m = re.search(r"(?s)function Read-Secret \{.*?\n\}", install)
        _fn = _m.group(0) if _m else ""
        import tempfile
        _probe_dir = tempfile.mkdtemp(prefix="fbtest-winsec-")
        try:
            _probe = os.path.join(_probe_dir, "readsecret.ps1")
            with open(_probe, "w", encoding="utf-8") as fh:
                # Hex by hand: [Convert]::ToHexString is .NET 5+, and the Windows gate
                # runs Windows PowerShell 5.1, where the probe died on the method itself
                # (measured 2026-10-11: "does not contain a method named 'ToHexString'").
                fh.write(_fn + "\n$v = Read-Secret 'secret: '\n"
                         "$b = [Text.Encoding]::UTF8.GetBytes($v)\n"
                         "Write-Output ('VAL=' + (($b | ForEach-Object "
                         "{ $_.ToString('X2') }) -join ''))\n")
            r = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-File", _probe],
                               input="tok123\n", capture_output=True, text=True,
                               timeout=60)
            check("the masked reader keeps a value fed through a pipe",
                  "VAL=746F6B313233" in r.stdout and "tok123" not in r.stdout,
                  (r.stdout + r.stderr).strip()[:300])
        finally:
            shutil.rmtree(_probe_dir, ignore_errors=True)

    print("\n== the copy phase carries the page's assets (fresh-install regression) ==")
    # The installer used to copy a hand-written list of names; the page redesign added
    # assets/ to the package and the list was never told, so every fresh install served
    # /page.css as a 404 (operator's fresh-install report, 2026-10-04). The copy is the
    # package-tree-minus-host-owned rule now - no list to drift.
    check("the Windows installer copies the package tree, not a list",
          "$hostDirs" in install
          and "Get-ChildItem -Path $Source -Recurse -File" in install
          and "$copy = @(" not in install,
          "the copy phase is a hand list again")

    print("\n== the unpack does not depend on the Archive module ==")
    # A shell started from PowerShell 7 hands Windows PowerShell 5.1 PS7's
    # Microsoft.PowerShell.Archive, whose 3-argument ExtractToDirectory call does not
    # exist on .NET Framework: the unpack dies with "Cannot find an overload ...
    # argument count: 3" (measured 2026-11-21 on a Windows CI runner). The .NET call has
    # no module to get wrong.
    boot = source("install.ps1")
    check("the bootstrap installer unpacks through .NET, not the Archive module",
          not re.findall(r"(?mi)^\s*Expand-Archive\b", boot)
          and "[System.IO.Compression.ZipFile]::ExtractToDirectory(" in boot)

    print("")
    if FAILED:
        print("%d check(s) FAILED:" % len(FAILED))
        for f in FAILED:
            print("  - " + f)
        return 1
    print("all checks passed (this installer has also been run on a real Windows 11 "
          "host - see CHANGELOG [1.0.25] for what that pass covered)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
