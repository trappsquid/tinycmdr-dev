"""test_process_surface - one merged suite (test_shim, test_root_safety, test_supervise).

They grade the same surface and ran as separate gate processes before; each
member keeps its body, its check() and its summary, and the runner below
restores the environment, the cwd and sys.path between members. Zero checks
were deleted: no member needed a namespace rewrite.
"""
import os
import sys


def _run(name, fn):
    """One member, its own snapshot: env, cwd and sys.path restored afterwards."""
    saved_env = dict(os.environ)
    saved_cwd = os.getcwd()
    saved_path = list(sys.path)
    print("== member %s: start" % name)
    try:
        rc = fn()
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        try:
            os.chdir(saved_cwd)
        except OSError:
            pass
        sys.path[:] = saved_path
    rc = int(rc or 0)
    print("== member %s: exit %d" % (name, rc))
    return rc


def _suite_test_shim():
    """`tinycmdr` with nothing after it opens the PAGE, and `tinycmdr cli` the console - in both
shims, without breaking anything else.

Operator, 2026-09-22: "type tinycmdr and it will open a cli instance?" - the shims then added
`--cli` for the bare case, and as of 2026-09-30 the full-screen app instead. That made the
bare door open BOTH the page and the app: the build starts the page beside every long-lived
mode, and `--app` counted as one.

Operator, 2026-10-04: "typing tinycmdr now opens the webui and the TUI/CLI at once; I want it
default to web-ui and for a user to deliberately have to type `tinycmdr cli` for it to open
the cli only". So the shims add NOTHING for the bare case (the build's no-argument start is
the page), `cli` passes through as the deliberate terminal door, and `--cli`/`--app` are the
terminal doors under their flag spellings. These checks hold that mapping to the letter:

  * no arguments -> [], in `tinycmdr.cmd` (Windows) and `tinycmdr` (POSIX)
  * `cli`, a verb, `--once "<task>"` and a multi-word verb pass through untouched
  * the BOT keeps starting the way it always has: `python tinycmdr.py` with no flags still
    runs the supervised lanes, because the scheduled task, the systemd unit and the VBS
    launcher name the file directly and never go through a shim

Each shim is copied into a temp folder beside a stub `tinycmdr.py` that prints its argv
as JSON - so the check reads what the shim decided, not what the app does with it, and
no config, model or network is involved. Run: python tests/test_process_surface.py
"""
    import json
    import os
    import re
    import shutil
    import subprocess
    import sys
    import tempfile

    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    FAILED = []


    def check(what, ok, detail=""):
        print(("ok   " if ok else "FAIL ") + what + ("" if ok else "  <- %s" % (detail,)))
        if not ok:
            FAILED.append(what)


    STUB = '''import json, sys
print(json.dumps({"argv": sys.argv[1:]}))
'''


    def stage(name):
        """A temp folder holding one shim and a stub app that reports its own argv."""
        d = tempfile.mkdtemp(prefix="tinycmdr-shim-")
        shutil.copyfile(os.path.join(ROOT, name), os.path.join(d, name))
        with open(os.path.join(d, "tinycmdr.py"), "w", encoding="utf-8") as f:
            f.write(STUB)
        return d


    def run_posix(args):
        """The POSIX shim, driven directly - only where `sh` and the paths agree.

    On Windows this shim is not the door anyone uses (`tinycmdr.cmd` is), and driving it
    through MSYS rewrites $0's path: `pwd` answers `/c/tmp/...` for a `C:/tmp/...` folder,
    and the native python then cannot open it. So on Windows the mapping is checked
    statically below, and the behaviour is exercised on a real POSIX host instead
    (`bash tests/test_process_surface.py` on Linux, or by hand).
    """
        d = stage("tinycmdr")
        env = dict(os.environ, TINYCMDR_PYTHON=sys.executable)
        env.pop("PYTHONPATH", None)
        shim = os.path.join(d, "tinycmdr")
        p = subprocess.run(["sh", shim] + args,
                           capture_output=True, text=True, timeout=120, env=env, cwd=d)
        return p


    def run_windows(args):
        d = stage("tinycmdr.cmd")
        env = dict(os.environ)
        python_dir = os.path.dirname(sys.executable)
        env["PATH"] = python_dir + os.pathsep + env.get("PATH", "")
        env.pop("PYTHONPATH", None)
        # cmd.exe's documented two-quote special case: when the command line after /c carries more
        # than one quoted token, the OUTER quotes are stripped, so
        #     cmd /c "C:\Users\Example User\tinycmdr.cmd" --once "a b"
        # is read as the command `C:\Users\David` with junk after it, and cmd answers
        # "'C:\Users\David' is not recognized as an internal or external command". A Windows profile
        # with a space - the normal case for a two-word name - hits this every time. One extra pair
        # of quotes around the whole command is the form `cmd /?` documents.
        line = subprocess.list2cmdline([os.path.join(d, "tinycmdr.cmd")] + args)
        p = subprocess.run('cmd /c "%s"' % line,
                           capture_output=True, text=True, timeout=120, env=env, cwd=d)
        return p


    def argv_of(p):
        for line in reversed((p.stdout or "").strip().splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    return json.loads(line)["argv"]
                except (ValueError, KeyError):
                    return None
        return None


    def check_pass_through(runner, label, args, want):
        p = runner(args)
        got = argv_of(p)
        check("%s: %s -> %s" % (label, args or "(nothing)", want),
              got == want,
              "rc=%s out=%r err=%r" % (p.returncode, (p.stdout or "")[-160:], (p.stderr or "")[-160:]))


    def main():
        print("== the decision each shim makes ==")
        for runner, label in (((run_windows, "windows"),) if os.name == "nt" else ()):
            check_pass_through(runner, label, [], [])
            check_pass_through(runner, label, ["cli"], ["cli"])
            check_pass_through(runner, label, ["status"], ["status"])
            check_pass_through(runner, label, ["--once", "reply with READY"], ["--once", "reply with READY"])
            check_pass_through(runner, label, ["model", "use", "main"], ["model", "use", "main"])
            check_pass_through(runner, label, ["help"], ["help"])

        if os.name == "posix":
            for args, want in (([], []), (["cli"], ["cli"]), (["status"], ["status"]),
                               (["--once", "reply with READY"], ["--once", "reply with READY"]),
                               (["model", "use", "main"], ["model", "use", "main"])):
                check_pass_through(run_posix, "posix", args, want)

            # The import launcher is what makes a short verb cheap: a script run is
            # compiled every time, an imported module reuses its bytecode cache. The
            # stub is tiny, but the pyc appears (or does not) for the same reason.
            _pdir = stage("tinycmdr")
            _env2 = dict(os.environ, TINYCMDR_PYTHON=sys.executable)
            _env2.pop("PYTHONPATH", None)
            _env2.pop("PYTHONDONTWRITEBYTECODE", None)
            subprocess.run(["sh", os.path.join(_pdir, "tinycmdr"), "version"],
                           capture_output=True, text=True, timeout=120, env=_env2,
                           cwd=_pdir)
            _pyc_dir = os.path.join(_pdir, "__pycache__")
            _pyc = os.listdir(_pyc_dir) if os.path.isdir(_pyc_dir) else []
            check("posix: the launcher runs the build as an import, so bytecode is cached",
                  any(_n.startswith("tinycmdr") and _n.endswith(".pyc") for _n in _pyc),
                  _pyc)
        else:
            sh = open(os.path.join(ROOT, "tinycmdr"), encoding="utf-8").read()
            check("posix: nothing is added for the bare case (checked as text on Windows; "
                  "MSYS rewrites $0)",
                  'if [ "$#" -eq 0 ]' not in sh
                  and 'runpy.run_module("tinycmdr"' in sh, sh[-260:])
            check("posix: real arguments still pass through",
                  '"$HERE/tinycmdr.py" "$@"' in sh, sh[-260:])

        print("\n== the bot lane still starts without a shim ==")
        app = os.path.join(ROOT, "tinycmdr.py")
        if not os.path.exists(app):
            print("skip the source checks: no %s in this tree" % app)
            return 1 if FAILED else 0
        src = open(app, encoding="utf-8").read()
        body = src[src.index("def main():"):]
        body = body[:body.index("\nif __name__ ==")]
        check("no flags reaches the startup validation and the bot",
              "validate_startup_config()" in body and "run_bot" in body,
              "main() lost its bot fallthrough")
        check("no flags does NOT silently become a session",
              not re.search(r"else:\s*\n\s+run_cli\(\)", body),
              "main()'s no-flag branch now runs a session - the service path would follow it")
        check("`tinycmdr cli` is a real door, normalised before the verb dispatch",
              'sys.argv[1].lower() == "cli"' in body and 'sys.argv.append("--cli")' in body,
              "main() lost the cli subcommand")
        check("a terminal session does not raise the page (--cli/--app skip it)",
              'if _terminal_mode and "--web" not in sys.argv:' in body,
              "main() starts the page beside --cli/--app again")
        for name in ("tinycmdr", "tinycmdr.cmd"):
            raw = open(os.path.join(ROOT, name), "rb").read()
            if name.endswith(".cmd"):
                check("%s is CRLF" % name, raw.count(b"\r\n") == raw.count(b"\n"), "LF-only .cmd")
                check("...and runs the build through the import launcher",
                      b"runpy.run_module('tinycmdr'" in raw, raw[-220:])
            check("%s does not invent flags for real arguments" % name,
                  b'%*' in raw if name.endswith(".cmd") else b'"$@"' in raw,
                  "the pass-through is gone")

        print("\n%s" % ("all shim checks passed" if not FAILED else "FAILED: %d" % len(FAILED)))
        return 1 if FAILED else 0
    return main()


def _suite_test_root_safety():
    """Running tinycmdr under sudo must not wreck a user-owned install.


  * `sudo tinycmdr config set search.allow_cloud_egress true` - `_write_config` REPLACES
    config.json, and a replacement takes the AUTHOR of the write, so the file came back
    root:staff 0600. The launchd agent runs as the install's own user, could not read it,
    and exited 1 on every respawn. The same root run also left
    sessions/cli.json owned by root, so the agent could not write its session and the CLI
    lane could not load its session.
  * `sudo tinycmdr restart` - the macOS helper's `launchctl bootstrap` cannot enter the
    console user's GUI domain as root ("Bootstrap failed: 125"), and the agent had already
    been booted OUT, so the bot stayed down.

This suite must pass on every platform the gate runs (macOS, Linux; Windows runs a
different subset), so the owner/mode checks only assert on POSIX and the helper check
expects the platform's OWN refusal off macOS.

    python tests/test_process_surface.py
"""
    import importlib.util
    import json
    import os
    import shutil
    import stat as stat_mod
    import subprocess
    import sys
    import tempfile
    import unittest.mock as mock
    from pathlib import Path

    REPO = Path(__file__).resolve().parent.parent
    SRC = REPO / "tinycmdr.py"
    HELPER = REPO / "maintenance" / "restart-tinycmdr-macos.sh"

    PASSES, FAILS = [], []


    def check(cond, what, extra=""):
        if cond:
            PASSES.append(what)
            print(f"ok   {what}")
        else:
            FAILS.append(what)
            print(f"FAIL {what}\n     {extra}")


    def load(dirpath):
        spec = importlib.util.spec_from_file_location("root_" + dirpath.name,
                                                     dirpath / "tinycmdr.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod


    def stage(dirpath):
        dirpath.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SRC, dirpath / "tinycmdr.py")
        (dirpath / "config.json").write_text('{"llm": {}}', encoding="utf-8")
        return dirpath


    def shim(bindir, name, body):
        f = bindir / name
        f.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        f.chmod(f.stat().st_mode | stat_mod.S_IXUSR)
        return f


    def owner_is_restored(work):
        """A write that comes back root-owned must be put back to the pre-write owner."""
        d = stage(work / "owner")
        mod = load(d)
        if os.name == "nt" or not hasattr(os, "chown"):
            mod._write_config({"llm": {"model": "x"}})
            check(json.loads((d / "config.json").read_text())["llm"]["model"] == "x",
                  "a config write lands (owner restoration is POSIX-only)")
            return
        real_stat = os.stat
        ours = real_stat(str(d / "config.json"))
        me = (ours.st_uid, ours.st_gid)                 # whatever uid this runner has
        root_owned = os.stat_result(tuple(ours)[:4] + (0, 0) + tuple(ours)[6:])
        seen = {"n": 0}

        def fake_stat(p, *a, **k):
            if str(p).endswith("config.json"):
                seen["n"] += 1
                # before the write the file is ours; a sudo write REPLACES it as root
                return ours if seen["n"] == 1 else root_owned
            return real_stat(p, *a, **k)

        chowns = []
        with mock.patch.object(os, "stat", side_effect=fake_stat), \
                mock.patch.object(os, "chown",
                                  side_effect=lambda p, u, g: chowns.append((u, g))):
            mod._write_config({"llm": {"model": "x"}})
        if seen["n"] == 0:
            # The patch never saw a stat of config.json, so nothing was captured and there is no
            # restore to grade. Measured 2026-09-29: macOS routes CONFIG_PATH.stat() through
            # os.stat (5 calls seen, the chown happens and logs), while Ubuntu 22.04 on Python
            # 3.10 reaches the same code without the patched os.stat seeing any of it (0 calls).
            # Reporting a product failure for that would be a lie about the product - the write
            # itself is what this platform can still grade.
            check(json.loads((d / "config.json").read_text())["llm"]["model"] == "x",
                  "a config write lands (owner restoration is not interceptable on this platform)")
            return
        check(chowns == [me],
              "a config write restores the pre-write owner, so a sudo write cannot make the "
              "agent unable to read its own config", f"chowns={chowns} expected={[me]}")


    def mode_is_restored(work):
        """A write must not widen 0600 to the umask's 0644 (config.json can hold llm.api_key)."""
        d = stage(work / "mode")
        (d / "config.json").chmod(0o600)
        mod = load(d)
        mod._write_config({"llm": {"model": "z"}})
        check(json.loads((d / "config.json").read_text())["llm"]["model"] == "z",
              "and the write itself landed")
        if os.name == "nt":
            return
        got = (d / "config.json").stat().st_mode & 0o777
        check(got == 0o600,
              "a config write keeps 0600 instead of the umask's 0644", oct(got))


    def helper_refuses_root(work):
        """The macOS restart helper must not run as root (it would leave the agent stopped)."""
        if os.name == "nt":
            # Git for Windows ships a bash, so `which bash` succeeds here and this function used to
            # run a macOS-only helper under it: the helper exits non-zero for its own reasons and
            # never says "macOS-only", so the check failed on a platform the helper never targets.
            # The neighbouring mode_is_restored() already returns early for the same reason.
            print("     (Windows: the macOS restart helper is not the door here - not exercised)")
            return
        if not shutil.which("bash"):
            print("     (no bash on this host: the restart helper cannot be exercised)")
            return
        home = work / "home"
        plist_dir = home / "Library" / "LaunchAgents"
        plist_dir.mkdir(parents=True)
        (plist_dir / "com.tinycmdr.agent.plist").write_text("<plist/>", encoding="utf-8")
        bindir = work / "bin"
        bindir.mkdir()
        marker = work / "launchctl-called"
        shim(bindir, "launchctl", "echo called >> %s; exit 0" % marker)
        env = dict(os.environ, HOME=str(home),
                   PATH="%s:%s" % (bindir, os.environ.get("PATH", "")),
                   TINYCMDR_DIR=str(work))

        shim(bindir, "id", 'case "$1" in -u) echo 0;; *) echo root;; esac')
        r = subprocess.run(["bash", str(HELPER), "restart"], env=env,
                           capture_output=True, text=True, timeout=60)
        said = r.stdout + r.stderr
        check(r.returncode != 0, f"the helper refuses to run as root ({r.returncode})")
        if sys.platform == "darwin":
            check("sudo" in said and "LaunchAgent" in said,
                  "and says why, and what to do instead", said[-300:])
        else:
            check("macOS-only" in said,
                  "and off macOS it refuses on the platform check", said[-200:])
        check(not marker.exists(),
              "and it never touched the agent (launchctl was not called)")

        if sys.platform == "darwin":
            # as the user it proceeds, so the refusal is root-specific rather than blanket
            shim(bindir, "id", 'case "$1" in -u) echo %d;; *) echo user;; esac' % os.getuid())
            r = subprocess.run(["bash", str(HELPER), "status"], env=env,
                               capture_output=True, text=True, timeout=60)
            check(marker.exists(), "as the user it does call launchctl",
                  (r.stdout + r.stderr)[-200:])


    def root_warning_names_it(work):
        """Running as root over another user's install says exactly what will happen."""
        d = work / "warn"
        d.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SRC, d / "tinycmdr.py")
        (d / "config.json").write_text('{"llm": {}}', encoding="utf-8")
        m = load(d)
        if os.name == "nt" or not hasattr(os, "geteuid"):
            print("     (no POSIX uid here: the root warning is POSIX-only)")
            return
        check(m._root_warning() == "", "no root warning when NOT running as root")
        real = os.geteuid
        try:
            os.geteuid = lambda: 0
            w = m._root_warning()
        finally:
            os.geteuid = real
        check(w.startswith("running as root") and "root-owned" in w and "without sudo" in w,
              "as root over another user's install it names the damage and the fix", w[:240])


    def main():
        work = Path(tempfile.mkdtemp(prefix="fbrootsafe-"))
        try:
            owner_is_restored(work)
            mode_is_restored(work)
            root_warning_names_it(work)
            helper_refuses_root(work)
        finally:
            shutil.rmtree(work, ignore_errors=True)

        print(f"\n{len(PASSES)} passed, {len(FAILS)} failed")
        return 1 if FAILS else 0
    return main()


def _suite_test_supervise():
    """The Windows launch helper: it starts the bot, waits, and starts it again.

Linux and macOS do not use this file at all - systemd `Restart=always` and launchd
`KeepAlive` are the watchdog there, and the Linux installer stopped copying it - so
what is graded here is the whole of what it still does on Windows: spawn, wait,
relaunch, and the ONE pure decision about what an exit means.

    python tests/test_process_surface.py
"""
    import importlib.util
    import json
    import os
    import shutil
    import sys
    import tempfile
    import time
    from pathlib import Path

    BASE = Path(__file__).resolve().parent.parent
    SUPERVISOR = BASE / "tinycmdr-supervise.py"

    PASSES, FAILS = [], []

    STUB = '''import json, os, sys, time
from pathlib import Path
here = Path(__file__).resolve().parent
(here / "argv.json").write_text(json.dumps(sys.argv[1:]))
(here / "env.json").write_text(json.dumps(
    {"supervised": os.environ.get("TINYCMDR_SUPERVISED")}))
if os.environ.get("STUB_MODE") == "sleep":
    time.sleep(1)
sys.exit(int(os.environ.get("STUB_EXIT", "0")))
'''


    def check(cond, what):
        if not cond:
            FAILS.append(what)
            print(f"FAIL {what}")
        else:
            PASSES.append(what)
            print(f"ok   {what}")


    def stage(dirpath):
        """A throwaway install: the shipped helper plus a stub bot in its place."""
        dirpath.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SUPERVISOR, dirpath / "tinycmdr-supervise.py")
        (dirpath / "tinycmdr.py").write_text(STUB, encoding="utf-8")
        (dirpath / "logs").mkdir(exist_ok=True)
        spec = importlib.util.spec_from_file_location(
            "sup_" + dirpath.name, dirpath / "tinycmdr-supervise.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


    def main():
        work = Path(tempfile.mkdtemp(prefix="fbsup-"))
        try:
            # ---- what an exit MEANS: one pure decision, graded in every direction ----
            d = stage(work / "decide")
            R = d.respond_to_exit

            def fields(out):
                """A verdict as (failures, self_restarts, window_start, delay).

            The fix adds the middle two fields; the pre-fix 2-tuple has neither, so
            the checks that need them read None there and FAIL rather than raise.
            """
                if isinstance(out, tuple) and len(out) == 4:
                    return out
                if isinstance(out, tuple) and len(out) == 2:
                    return out[0], None, None, out[-1]
                return None, None, None, None

            def verdict(out):
                """Just (failures, delay) - the shape both builds share."""
                f = fields(out)
                return f[0], f[3]

            def R5(*args):
                """respond_to_exit with the state the fix threads; None when absent."""
                try:
                    return R(*args)
                except TypeError:
                    return None

            def mark(age=0):
                """Drop the bot's handover marker, as a fresh /restart would.

            The path is resolved defensively so the pre-fix helper (which has no
            RESTART_MARKER_FILE and no reader) still gets the file written; it just
            ignores it, and the checks below FAIL rather than raise.
            """
                MARKER.parent.mkdir(parents=True, exist_ok=True)
                MARKER.write_text(json.dumps({"at": int(time.time()) - age, "by": "operator"}),
                                  encoding="utf-8")

            MARKER = getattr(d, "RESTART_MARKER_FILE", d.LOGS / "restart-requested.json")
            FRESH = getattr(d, "RESTART_MARKER_FRESH_S", 120)
            CEIL = getattr(d, "SELF_RESTARTS_BEFORE_STOP", 5)
            WINDOW = getattr(d, "SELF_RESTART_WINDOW_S", 30 * 60)

            check(hasattr(d, "SELF_RESTARTS_BEFORE_STOP") and
                  hasattr(d, "SELF_RESTART_WINDOW_S") and
                  (d.SELF_RESTARTS_BEFORE_STOP, d.SELF_RESTART_WINDOW_S) == (5, 30 * 60),
                  f"the self-restart ceiling is named as {CEIL} per {WINDOW}s "
                  "(pre-fix: absent)")

            # a /restart handover is exempt while its marker is FRESH - and consumed once
            mark()
            out = R(75, 2, 3)
            check(verdict(out) == (0, 1),
                  f"a /restart handover is not a failure and relaunches at once ({out})")
            check(not MARKER.exists(),
                  "the handover marker is consumed, so a later cycle cannot read it twice")

            check(verdict(R(3, 2, 2)) == (2, 30),
                  f"another instance holding the bot lock is not our failure ({R(3, 2, 2)})")
            check(verdict(R(1, 1, 0)) == (1, 5),
                  f"a crash counts and backs off from {d.BACKOFF_START}s ({R(1, 1, 0)})")
            check(verdict(R(1, 1, 3)) == (4, 40),
                  f"the backoff grows with consecutive failures ({R(1, 1, 3)})")
            check(verdict(R(0, d.RAPID_EXIT_S + 1, 4)) == (0, d.BACKOFF_START),
                  f"a lifetime past {d.RAPID_EXIT_S}s was healthy and resets the count "
                  f"({R(0, d.RAPID_EXIT_S + 1, 4)})")
            # A-2026-10-08-170: the reset required code == 0, so a crash after days counted
            # as a failed START; crashes spread over weeks added up until one quick exit at
            # boot tripped the give-up and the bot stayed down.
            check(verdict(R(1, d.RAPID_EXIT_S + 1, 4)) == (0, d.BACKOFF_START),
                  f"a CRASH after a long healthy run resets the count too "
                  f"({R(1, d.RAPID_EXIT_S + 1, 4)})")
            check(verdict(R(1, d.RAPID_EXIT_S + 1, d.FAILED_STARTS_BEFORE_STOP - 1))
                  == (0, d.BACKOFF_START),
                  f"a crash after days is not one of the {d.FAILED_STARTS_BEFORE_STOP} "
                  f"rapid failed starts ({R(1, d.RAPID_EXIT_S + 1, d.FAILED_STARTS_BEFORE_STOP - 1)})")
            check(d.next_backoff(20) == d.BACKOFF_MAX,
                  f"the backoff is capped at {d.BACKOFF_MAX}s ({d.next_backoff(20)})")
            check(verdict(R(2, 0, d.FAILED_STARTS_BEFORE_STOP - 2))[1] > 0,
                  f"a rapid failed start retries while under the give-up count "
                  f"({R(2, 0, d.FAILED_STARTS_BEFORE_STOP - 2)})")
            check(verdict(R(2, 0, d.FAILED_STARTS_BEFORE_STOP - 1)) ==
                  (d.FAILED_STARTS_BEFORE_STOP, 0),
                  f"the {d.FAILED_STARTS_BEFORE_STOP}th rapid failed start gives up instead of "
                  f"retrying for ever ({R(2, 0, d.FAILED_STARTS_BEFORE_STOP - 1)})")
            check(verdict(R(1, 300, 12))[1] > 0,
                  f"a bot that RAN before each crash still retries - no give-up ({R(1, 300, 12)})")

            # ---- a 75 with NO marker is the bot restarting itself, and is counted ----
            check(fields(R(75, 2, 0))[1] == 1,
                  f"a 75 with no marker counts as a self-restart ({R(75, 2, 0)})")
            mark(age=FRESH + 30)
            out = R(75, 2, 0)
            check(fields(out)[1] == 1,
                  f"a STALE marker does not exempt the exit - counted too ({out})")
            check(not MARKER.exists(), "the stale marker is consumed as well")

            # the ladder itself: N self-restarts inside the window, then delay 0 (stop)
            failures, selfn, window = 0, 0.0, 0.0   # window start 0 doubles as "unset"
            now = time.time()
            delays = []
            for _ in range(CEIL):
                f = fields(R5(75, 2, failures, selfn, window, now))
                failures, selfn, window = f[0], f[1], f[2]
                delays.append(f[3])
            check(delays == [1] * (CEIL - 1) + [0],
                  f"{CEIL} unrequested 75s inside "
                  f"{WINDOW // 60} min stop the loop, delays {delays}")

            # ...and a human /restart resets that ladder, because a human is watching
            mark()
            out = R5(75, 2, failures, selfn, window, now)
            check(fields(out) == (0, 0, 0.0, 1),
                  f"a requested handover resets the self-restart counter ({out})")

            # the window is a real bound: 30 quiet minutes and the count starts over
            f = fields(R5(75, 2, 0, CEIL - 1, now,
                          now + WINDOW + 1))
            check(f[1] == 1,
                  f"the {WINDOW // 60} min window expires, it starts over ({f})")

            # ---- it really does start the bot, pass args, and mark it supervised -----
            d = stage(work / "run")
            os.environ["STUB_MODE"] = "exit"
            os.environ["STUB_EXIT"] = "7"
            d.CHILD_ARGS = ["--telegram", "extra"]
            code, uptime = d.run_once()
            check(code == 7, f"run_once returns the bot's exit code ({code})")
            check(uptime < d.RAPID_EXIT_S, f"...with the lifetime it measured ({uptime}s)")
            check(json.loads((work / "run" / "argv.json").read_text()) == ["--telegram", "extra"],
                  "the child gets the supervisor's arguments")
            check(json.loads((work / "run" / "env.json").read_text())["supervised"] == "1",
                  "the child is told it is supervised (so /restart hands over, not doubles)")
            log = (work / "run" / "logs" / "supervisor.log").read_text(encoding="utf-8")
            check("started bot: pid" in log, "each start is written to supervisor.log")

            # a lifetime that actually runs is timed, not assumed
            os.environ["STUB_MODE"] = "sleep"
            os.environ["STUB_EXIT"] = "0"
            d.CHILD_ARGS = []
            code, uptime = d.run_once()
            check(code == 0 and uptime >= 1,
                  f"a 1s lifetime is measured as such ({code}, {uptime}s)")

            # ---- --once runs exactly one lifetime (the test/ops door) ---------------
            os.environ["STUB_MODE"] = "exit"
            os.environ["STUB_EXIT"] = "7"
            check(d.main(["--once"]) == 7, "--once returns one lifetime's exit code")

            # ---- the helper's OWN logs are bounded like the bot's -------------------
            # The supervisor outlives every bot crash, so logs/supervisor.log and the
            # child's captured stdout grew without bound while the bot's own log rotates
            # (A-2026-10-10-98). Size-based rotation, one predecessor, the same 5 MB cap.
            d = stage(work / "cap")
            cap = getattr(d, "LOG_CAP_BYTES", 5 * 1024 * 1024)
            try:
                d.LOG_CAP_BYTES = 64
                d.LOG_FILE.write_text("old\n" * 40, encoding="utf-8")
                d.log("the next line")
                oh = d.LOG_FILE.with_name(d.LOG_FILE.name + ".1")
                check(oh.exists() and "old" in oh.read_text(encoding="utf-8")
                      and "old" not in d.LOG_FILE.read_text(encoding="utf-8")
                      and "the next line" in d.LOG_FILE.read_text(encoding="utf-8"),
                      "supervisor.log rotates to one predecessor past the cap (%s)"
                      % sorted(p.name for p in d.LOG_FILE.parent.iterdir()))
                d.BOT_STDOUT.write_text("noise\n" * 40, encoding="utf-8")
                saved_popen = d.subprocess.Popen
                d.subprocess.Popen = lambda *a, **k: type("P", (), {"pid": 4242})()
                try:
                    _proc, fh = d.start_bot()
                    fh.close()
                finally:
                    d.subprocess.Popen = saved_popen
                oh2 = d.BOT_STDOUT.with_name(d.BOT_STDOUT.name + ".1")
                check(oh2.exists() and "noise" not in d.BOT_STDOUT.read_text(encoding="utf-8")
                      and "supervised start" in d.BOT_STDOUT.read_text(encoding="utf-8"),
                      "...and the child's stdout capture rotates on the next start (%s)"
                      % sorted(p.name for p in d.BOT_STDOUT.parent.iterdir()))
            finally:
                d.LOG_CAP_BYTES = cap
        finally:
            os.environ.pop("STUB_MODE", None)
            os.environ.pop("STUB_EXIT", None)
            shutil.rmtree(work, ignore_errors=True)

        print(f"\n{len(PASSES)} passed, {len(FAILS)} failed")
        return 1 if FAILS else 0
    return main()


def _suite_test_jobs_race():
    """The process tool's state save under a batch: one temp name, two writers.

    A batch's tool calls run in a thread pool, and `_save` used a FIXED
    `process-jobs.json.tmp`: the first `os.replace` moves the shared tmp away and the
    second dies ENOENT on its own path (measured 2026-10-10 driving the stage - a
    status+output batch gave the operator `ERROR in tool 'process'` for a job that had
    finished cleanly). The same defect `_census_save` fixed for itself; this member
    hammers the save from four threads and grades that none of them lose.

    Its last two checks grade the WINDOWS half of the same file (measured 2026-10-16 on
    the Windows tier: one start of twelve lost, once in-process and once across six
    processes): a replace dies when a reader holds the file open there, so the replace
    is retried, and a read takes the writer's lock instead of racing it.
    """
    import importlib.util
    import json as _json
    import os
    import subprocess
    import sys
    import tempfile as _tempfile
    import threading
    import time
    from pathlib import Path

    PASSES, FAILS = [], []

    def check(name, cond, detail=""):
        (PASSES if cond else FAILS).append(name)
        print(("ok   " if cond else "FAIL ") + name + ("" if cond else "   " + str(detail)))

    BASE = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("hunt_process_tool",
                                                  BASE / "tools" / "process.py")
    proc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(proc)
    work = Path(_tempfile.mkdtemp(prefix="fbproc-race-"))
    proc.BASE = work
    proc.JOBS_FILE = work / "logs" / "process-jobs.json"
    # The lock file is derived at import, so the redirect must carry it too - otherwise
    # this member locks the checkout's own logs/ while the checks below stage a child
    # against the temp copy.
    proc._JOBS_LOCK_FILE = proc.JOBS_FILE.with_name(proc.JOBS_FILE.name + ".lock")
    errs = []

    def hammer(n):
        for i in range(n):
            try:
                proc._save({"j%d" % i: {"pid": i, "command": "x", "log": "l",
                                        "in": "s", "started": "t"}})
            except BaseException as e:                        # noqa: BLE001 - graded
                errs.append("%s: %s" % (type(e).__name__, e))

    threads = [threading.Thread(target=hammer, args=(60,)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("two saves racing lose nothing", not errs, errs[:2])
    try:
        loaded = _json.loads(proc.JOBS_FILE.read_text(encoding="utf-8"))
    except Exception as e:                                    # noqa: BLE001 - graded
        loaded = {"__error__": str(e)}
    check("and the state file is valid JSON after the storm",
          isinstance(loaded, dict) and "__error__" not in loaded, str(loaded)[:120])

    # ---- the Windows half: a sharing violation is retried, and a read takes the lock --
    # Windows refuses the replace while any handle holds the destination open (POSIX
    # swaps the name), and the table's readers were lock-free by design; measured
    # 2026-10-16 on the Windows tier, one start of twelve died this way in each
    # direction. The reader's handle is simulated (a real one is POSIX-legal).
    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError(13, "simulated sharing violation")
        return real_replace(src, dst)

    os.replace = flaky_replace
    try:
        raised = None
        try:
            proc._save({"jretry": {"pid": 1, "command": "x", "log": "l", "in": "s",
                                   "started": "t"}})
        except BaseException as e:                            # noqa: BLE001 - graded
            raised = e
    finally:
        os.replace = real_replace
    if raised is not None:
        check("a save survives one sharing violation on the replace", False,
              "%s: %s" % (type(raised).__name__, raised))
    else:
        try:
            back = _json.loads(proc.JOBS_FILE.read_text(encoding="utf-8"))
        except Exception as e:                                # noqa: BLE001 - graded
            back = {"__error__": str(e)}
        check("a save survives one sharing violation on the replace",
              "jretry" in back and "__error__" not in back, str(back)[:120])

    # ...and a READ takes the writer's lock: held from another process, _load() must
    # wait for it rather than read into the window a replace would carve up.
    jobs_path = proc.JOBS_FILE
    lock_path = jobs_path.with_name(jobs_path.name + ".lock")
    marker, release = work / "lock-held", work / "lock-release"
    child = (
        "import importlib.util, sys, time\n"
        "from pathlib import Path\n"
        "spec = importlib.util.spec_from_file_location('proc_lock_child', sys.argv[1])\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "mod.JOBS_FILE = Path(sys.argv[2])\n"
        "mod._JOBS_LOCK_FILE = Path(sys.argv[3])\n"
        "with mod._table_lock():\n"
        "    Path(sys.argv[4]).write_text('held', encoding='utf-8')\n"
        "    until = time.time() + 20\n"
        "    while not Path(sys.argv[5]).exists() and time.time() < until:\n"
        "        time.sleep(0.02)\n")
    kid = subprocess.Popen(
        [sys.executable, "-c", child, str(BASE / "tools" / "process.py"),
         str(jobs_path), str(lock_path), str(marker), str(release)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    deadline = time.time() + 15
    while not marker.exists() and time.time() < deadline:
        time.sleep(0.02)
    held = marker.exists()
    threading.Timer(0.8, lambda: release.write_text("go", encoding="utf-8")).start()
    t0 = time.time()
    proc._load()
    waited = time.time() - t0
    try:
        kid.wait(timeout=15)
    except Exception:                                         # noqa: BLE001 - graded
        kid.kill()
    check("a read waits for the lock another process holds", held and waited >= 0.4,
          "held=%s waited=%.2fs out=%s"
          % (held, waited, (kid.stdout.read() if kid.stdout else "")[:120]))

    # promote_probe must flush chunks buffered while log_path was written, and
    # spawn_detached must scrub TINYCMDR_* secrets by default.
    _s = {"buf": bytearray(b"head-"), "lock": threading.Lock(), "sink": None,
          "done": threading.Event(), "spool": ""}
    _orig_write = Path.write_bytes
    _injected = [False]
    def _mid_write(self, data):
        rc = _orig_write(self, data)
        if not _injected[0] and self.name.startswith("proc-"):
            _injected[0] = True
            with _s["lock"]:
                _s["buf"].extend(b"mid-window-tail")
                _s["done"].set()
        return rc
    class _FakeProc:
        pid = 999999
    Path.write_bytes = _mid_write
    try:
        _lp, _sp = proc.promote_probe("b9999", _FakeProc(), _s, "probe")
    finally:
        Path.write_bytes = _orig_write
    check("promote_probe drains bytes buffered during initial file write",
          _lp.read_bytes() == b"head-mid-window-tail", repr(_lp.read_bytes()))
    _saved_tok = os.environ.get("TINYCMDR_WEB_TOKEN")
    os.environ["TINYCMDR_WEB_TOKEN"] = "detached-secret-xyz"
    try:
        _env = proc._scrubbed_env()
        check("tools/process.py _scrubbed_env strips TINYCMDR_WEB_TOKEN",
              "TINYCMDR_WEB_TOKEN" not in _env)
    finally:
        if _saved_tok is None:
            os.environ.pop("TINYCMDR_WEB_TOKEN", None)
        else:
            os.environ["TINYCMDR_WEB_TOKEN"] = _saved_tok

    print()
    print("%d passed, %d failed" % (len(PASSES), len(FAILS)))
    return 1 if FAILS else 0


def main():
    rc = 0
    for name, fn in (("test_shim", _suite_test_shim), ("test_root_safety", _suite_test_root_safety), ("test_supervise", _suite_test_supervise), ("test_jobs_race", _suite_test_jobs_race)):
        rc |= _run(name, fn)
    return 1 if rc else 0


if __name__ == "__main__":
    sys.exit(main())
