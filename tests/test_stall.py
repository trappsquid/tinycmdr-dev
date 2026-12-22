"""Tests for the 2026-09-10 freeze fix.

Run:  python tests/test_stall.py            (all tests)
      python tests/test_stall.py <substring>  (one test)

Background: the DM channel went deaf for 21 minutes with nothing in the log.
Cause: tool_shell/tool_execute_code used subprocess.run(capture_output=True,
timeout=...). On timeout Python kills only the direct child and then blocks in
communicate() until every holder of the stdout pipe closes it, so a runaway
grandchild (a looping test process) froze the channel's single worker for ever
and every later message queued behind it, silently.

These tests pin the fix: run_capture must always return, and the stall guard
must make any other stall visible instead of silent.

They import the live tinycmdr.py as a module (no Mattermost connection, no
scheduled jobs, no lock) and override the network-facing bits.
"""
import atexit
import copy
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "tests"))          # the shared staging helpers
import hermetic  # noqa: E402

# This suite imports the bot build.
SRC = BASE / os.environ.get("TINYCMDR_SRC", "tinycmdr.py")

# --- hermetic staging -------------------------------------------------------
# config.json is written by the installer, so it is NOT in the shipped package,
# and the module refuses to start without one. These suites must run against a
# fresh unpack (CI, a friend's box, a download from the release page), so import a
# byte-identical copy from a temp dir that HAS a config.json beside it.
STAGE = Path(tempfile.gettempdir()) / "tinycmdr-test-stage-stall"
STAGE.mkdir(parents=True, exist_ok=True)
shutil.copy2(SRC, STAGE / "tinycmdr.py")
FIXTURE_CFG = STAGE / "config.json"
# The fixture is a shipped file, not a dict buried in this suite: it is the
# sanitized worked example of a complete config.json, it is what the suites
# actually run against, and having one copy of it stops the two suites drifting.
FIXTURE_SRC = Path(__file__).resolve().parent / "fixture-config.json"
if not FIXTURE_SRC.exists():
    sys.exit(f"missing test fixture: {FIXTURE_SRC} (it ships in tests/)")
shutil.copy2(FIXTURE_SRC, FIXTURE_CFG)

spec = importlib.util.spec_from_file_location("tinycmdr_under_test",
                                              STAGE / "tinycmdr.py")
fb = importlib.util.module_from_spec(spec)
sys.modules["tinycmdr_under_test"] = fb
spec.loader.exec_module(fb)

PY = sys.executable
# Scratch goes to the OS temp dir, never into the bot's own folder: tests must
# not leave debris beside the package (that includes their probe children).
TMP = Path(tempfile.gettempdir()) / "tinycmdr-test"
TMP.mkdir(parents=True, exist_ok=True)

PASSES, FAILURES = [], []


SKIPPED = []


def check(name, cond, detail=""):
    if cond:
        PASSES.append(name)
    else:
        FAILURES.append(f"{name}: {detail}")
        print(f"FAIL {name}: {detail}")


def skip(name, why=""):
    """A check whose subject is absent on this host (no chat dependencies
    installed). Counting it as a pass would claim verification that did not
    happen; failing it would blame the code for the environment."""
    SKIPPED.append(name)
    print(f"skip {name}" + (f" — {why}" if why else ""))


def _spill_dir():
    """Where the build under test spills run output. Pre-fix builds have no
    fb._run_dir() (the per-user name landed 2026-10-09), and a suite that calls an
    absent helper crashes instead of grading - so look the helper up, and fall back
    to the name those builds use."""
    fn = getattr(fb, "_run_dir", None)
    return fn() if fn else Path(tempfile.gettempdir()) / "tinycmdr-runs"


CHILD = TMP / "test_child_linger.py"
GRANDCHILD = TMP / "test_grandchild.py"
CHILD.write_text(
    "import subprocess, sys, time\n"
    f"subprocess.Popen([sys.executable, r'{GRANDCHILD}'])\n"
    "print('child up', flush=True)\n"
    "time.sleep(600)\n", encoding="utf-8")
GRANDCHILD.write_text("import time\nprint('grandchild up', flush=True)\n"
                      "time.sleep(600)\n", encoding="utf-8")


def shell_append(path, value="tick"):
    """A shell command that appends one line to a file, on either platform.
    The suite was written against PowerShell cmdlets, which do not exist on
    Linux, so those cases could never run on a Linux host."""
    if fb.IS_WINDOWS:
        return f'Add-Content -Path "{path}" -Value {value}'
    return f'printf "%s\\n" {value} >> "{path}"'


def shell_append_and_count(path, value="x"):
    """Append a line, then print the new line count: the output has to differ
    on every run for the polling test to mean anything."""
    if fb.IS_WINDOWS:
        return (f'Add-Content -Path "{path}" -Value {value}; '
                f'(Get-Content "{path}").Count')
    return f'printf "%s\\n" {value} >> "{path}"; wc -l < "{path}"'


def shell_create(path):
    """Create or empty a file."""
    if fb.IS_WINDOWS:
        return f'New-Item -Path "{path}" -ItemType File -Force'
    return f': > "{path}"'


def timed(fn, limit):
    """Run fn in a thread; return (finished, result). Never hangs a test."""
    box = {}

    def run():
        try:
            box["r"] = fn()
        except BaseException as e:      # noqa: BLE001 - report, don't hang
            box["r"] = e
        box["done"] = True

    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(limit)
    return bool(box.get("done")), box.get("r")


def kill_strays():
    """Kill the probe children the freeze tests leave behind. Both platforms:
    there is no taskkill on Linux, and a stray `python test_grandchild.py` would
    otherwise sit in the temp dir for 10 minutes holding a pipe."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/IM", "python.exe", "/FI",
                            "WINDOWTITLE eq *test_grandchild*"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=15)
        else:
            for probe in ("test_grandchild", "test_child_linger"):
                subprocess.run(["pkill", "-f", probe],
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=15)
    except Exception:
        pass


# ---------------------------------------------------------------- run_capture

def test_oversized_output_is_capped_not_held():
    """A command's output must never become this process's memory.

    a bot account was OOM-killed four times on 2026-09-19 (03:09 anon-rss 164 GB, 04:31
    165 GB, 15:23 194 GB, 16:00 again): a grep across big log dirs came back as tens of
    GiB of Python strings, because run_capture read the child's output whole.
    """
    cap = fb._MAX_CAPTURE_BYTES
    rc, out, err, timed_out = fb.run_capture(
        [PY, "-c", f"import sys; sys.stdout.write('y' * {cap + 4 * 1024 * 1024})"], 120)
    check("oversized output is not returned whole", len(out) < cap + 8192, len(out))
    check("the model is told it was cut, and where the rest is",
          "[HARNESS:" in out and "only the first" in out, out[-260:])
    # Capture to the delimiter, not to the first space: on a host whose temp directory has a
    # space in it (any Windows profile for a two-word account name) `(\S+?)` recovered
    # "C:\Users\David" and the file it named did not exist. The path is backticked by the
    # harness now, and stripped here so the capture works either way.
    m = re.search(r"The full text is at (.+?) —", out)
    kept = (m.group(1).strip().strip("`") if m else "")
    check("the kept file exists so the rest can be read deliberately",
          bool(kept) and Path(kept).exists(), out[-200:])


def test_small_output_passes_through_untouched():
    # The harness's spill directory is shared by every concurrent suite, so "did the file
    # count grow" is not a property this suite can grade: any other suite running at the
    # same moment writes its own spill file there, and under `--jobs N` this check then
    # failed for a run that spilled nothing (measured 2026-10-08, the parallel gate).
    # Grade the CONTENT: the marker can only be in a file there if THIS result was spilled.
    runs = _spill_dir()
    rc, out, err, timed_out = fb.run_capture([PY, "-c", "print('tiny-output')"], 30)
    check("a small result is unchanged", "tiny-output" in out
          and "HARNESS" not in out, out[:120])
    spilled = []
    for p in (runs.glob("*.out") if runs.exists() else []):
        try:
            text = p.read_text(errors="replace")
        except OSError:
            # A peer suite's run_capture unlinks its own .out the moment it has been
            # read back, so glob-then-read races that unlink under `--jobs N` (raised
            # [Errno 2] here in the macos gate, 2026-10-09). A file that is gone was
            # not kept, which is the only thing this check grades.
            continue
        if "tiny-output" in text:
            spilled.append(p.name)
    spilled.sort()
    check("a small result is not kept on disk", not spilled, spilled)


def test_run_capture_directory_is_private():
    """Every run's stdout/stderr lands here, and an oversized output is kept for a
    full day. On a shared Linux host gettempdir() is the world-readable /tmp, where
    the default umask left this 0755 - any local user could read them. macOS's
    per-user 0700 $TMPDIR hid exactly that, so the mode is the fix and the mode is
    what is checked."""
    if os.name != "posix":
        skip("run dir is 0700", "the mode is not POSIX-testable on Windows")
        return
    fb.run_capture([PY, "-c", "pass"], 30)
    runs = _spill_dir()
    mode = os.stat(runs).st_mode & 0o777
    check("the run dir is private (0700)", mode == 0o700, oct(mode))


def test_a_planted_run_dir_cannot_break_a_call():
    """A fixed name in the shared temp is a squatting target: another user (or anything
    that gets there first) sits on the name, mkdir(exist_ok=True) accepts the path and
    the chmod then fails (EPERM for a foreign directory) - every shell call dies until
    someone removes it. The plant here is a symlink to nowhere, the same "not ours"
    shape; the per-uid name ignores it, and a plant at OUR own name falls back to a
    fresh private directory instead of freezing the tool loop."""
    if os.name != "posix":
        skip("planted run dir", "the shared-temp shape is POSIX")
        return
    old = tempfile.tempdir
    tempfile.tempdir = str(TMP)
    try:
        plant = TMP / "tinycmdr-runs"
        if plant.exists() or plant.is_symlink():
            plant.unlink()          # the suite's TMP outlives a run; the plant must not
        plant.symlink_to(TMP / "no-such-target")
        try:
            rc, out, err, timed_out = fb.run_capture([PY, "-c", "print('plant-ok')"], 30)
        except Exception as exc:   # the pre-fix shape: the plant is used and the call dies
            rc, out, err = -1, "", "%s: %s" % (type(exc).__name__, exc)
        check("a plant at the shared name cannot break a call",
              rc == 0 and "plant-ok" in out, (rc, out[:120], err[-200:]))
        check("...and the plant is left alone", plant.is_symlink(), str(plant))

        uid = os.getuid() if hasattr(os, "getuid") else None
        if uid is not None:
            mine = TMP / ("tinycmdr-runs-%d" % uid)
            shutil.rmtree(mine, ignore_errors=True)
            mine.write_text("not a directory", encoding="utf-8")
            try:
                rc, out, err, timed_out = fb.run_capture([PY, "-c", "print('fallback-ok')"], 30)
            except Exception as exc:
                rc, out, err = -1, "", "%s: %s" % (type(exc).__name__, exc)
            check("a file at our own name falls back instead of freezing the loop",
                  rc == 0 and "fallback-ok" in out, (rc, out[:120], err[-200:]))
            check("...and the planted file is still there",
                  mine.read_text(encoding="utf-8") == "not a directory", str(mine))
    finally:
        tempfile.tempdir = old


def test_read_file_is_capped_and_says_so():
    """read_file read whole files into RAM before slicing (2-3x their size with
    splitlines()). a bot account died at its 32 GiB cgroup cap doing log forensics."""
    cap = fb._MAX_CAPTURE_BYTES
    big = TMP / "big-read.txt"
    big.write_text("s" * (cap + 3 * 1024 * 1024), encoding="utf-8")
    out = fb.tool_read_file({"path": str(big)}, {})
    check("read_file does not return a whole oversized file", len(out) < cap + 8192,
          len(out))
    check("read_file says it was cut, and where the rest is",
          "[HARNESS:" in out and "MiB is shown" in out, out[-220:])


def test_read_file_tail_still_reads_the_end():
    big = TMP / "tail-read.txt"
    big.write_text("\n".join("y" * 100 + f"-{i}" for i in range(200000))
                   + "\nEND-OF-FILE\n", encoding="utf-8")
    check("the fixture is bigger than the cap",
          big.stat().st_size > fb._MAX_CAPTURE_BYTES, big.stat().st_size)
    out = fb.tool_read_file({"path": str(big), "tail": 3}, {})
    check("tail still reaches the END of an oversized file",
          "END-OF-FILE" in out, out[-200:])


def test_run_capture_still_returns_output():
    rc, out, err, timeout_hit = fb.run_capture(
        [PY, "-c", "print('hello'); import sys; sys.stderr.write('bad')"], 30)
    check("run_capture: exit code", rc == 0, rc)
    check("run_capture: stdout", "hello" in out, repr(out))
    check("run_capture: stderr", "bad" in err, repr(err))
    check("run_capture: not a timeout", timeout_hit is False)


def test_run_capture_nonzero_exit():
    rc, out, err, timeout_hit = fb.run_capture(
        [PY, "-c", "import sys; sys.exit(3)"], 30)
    check("run_capture: nonzero rc surfaced", rc == 3, rc)
    check("run_capture: nonzero not a timeout", timeout_hit is False)


def test_run_capture_times_out_without_hanging_on_an_orphaned_grandchild():
    """THE regression. Old code (subprocess.run + pipe) never returned here."""
    started = time.time()
    finished, result = timed(lambda: fb.run_capture([PY, str(CHILD)], 5), 60)
    elapsed = time.time() - started
    check("run_capture: returned despite a pipe-holding grandchild",
          finished, f"still blocked after 60s (elapsed {elapsed:.0f}s)")
    if finished and not isinstance(result, BaseException):
        rc, out, err, timeout_hit = result
        check("run_capture: reported the timeout", timeout_hit is True,
              f"timeout_hit={timeout_hit}")
        check("run_capture: kept the partial output", "child up" in out,
              repr(out))
        check("run_capture: gave up in roughly the timeout, not 600s",
              elapsed < 30, f"{elapsed:.1f}s")
    kill_strays()


def test_tool_shell_surfaces_a_timeout_instead_of_freezing():
    # A real interpreter path, not a bare "python": Linux has no `python`,
    # only python3. And PowerShell will not run a quoted path as a command
    # without the call operator, so Windows gets the & form.
    cmd = ('& "%s" "%s"' if fb.IS_WINDOWS else '"%s" "%s"') % (PY, CHILD)
    finished, result = timed(
        lambda: fb.tool_shell({"command": cmd, "timeout": 5}, {}), 60)
    check("tool_shell: returns on a wedged command", finished,
          "still blocked after 60s")
    if finished:
        check("tool_shell: says TIMEOUT", "TIMEOUT" in result, result[:120])
    kill_strays()


def test_tool_execute_code_surfaces_a_timeout_instead_of_freezing():
    code = ("import subprocess, sys, time\n"
            f"subprocess.Popen([sys.executable, r'{GRANDCHILD}'])\n"
            "time.sleep(600)\n")
    finished, result = timed(
        lambda: fb.tool_execute_code({"code": code, "timeout": 5}, {}), 60)
    check("tool_execute_code: returns on a wedged child", finished,
          "still blocked after 60s")
    if finished:
        check("tool_execute_code: says TIMEOUT", "TIMEOUT" in result,
              result[:120])
    kill_strays()


# ------------------------------------------------------------------ stall guard

class FakeDispatcher(fb.MattermostDispatcher):
    """Dispatcher with the network stubbed out; records what it posted."""

    def __init__(self):
        # Every test gets a FRESH box. The dispatcher carries the ids of the posts
        # it has handled in state.json (so a message posted during a downtime is not
        # replayed as new work) and this suite reuses one synthetic id for every fake
        # message, so a shared stage file would drop the next test's message as a
        # duplicate - the suite's environment is not a clean one.
        (STAGE / "state.json").unlink(missing_ok=True)
        super().__init__()
        self.posted = []
        self.colors = []
        self.edits = []
        self.edit_colors = []
        self.handled = []          # messages a worker actually picked up

    def _post(self, channel_id, root_id, text, color=None, touch=True, draft_id=None):
        if draft_id:
            # what the real door does with a run's own streamed draft: edit it in place
            self.edits.append((draft_id, channel_id, text))
            self.edit_colors.append(color)
            if touch:
                self._touch(channel_id)
            return draft_id
        self.posted.append((channel_id, text))
        self.colors.append(color)
        if touch:
            self._touch(channel_id)
        return "post-%d" % len(self.posted)

    def _edit(self, post_id, channel_id, text, color=None):
        self._touch(channel_id)
        self.edits.append((post_id, channel_id, text))
        self.edit_colors.append(color)

    def _handle(self, channel_id, sender, text, msg_id, thread_root,
                is_dm, gen=0):
        """Never let a test worker reach the real agent: the dispatcher tests
        are about queueing, and an unstubbed _handle would call the live model
        and write the live notes file."""
        self.handled.append((channel_id, text))


class _FakeMsg:
    def __init__(self, channel_id, text, sender="alice", mid="m1"):
        self.sender_name = sender
        self.channel_id = channel_id
        self.text = text
        self.create_at = time.time() * 1000
        self.id = mid
        self.root_id = ""
        self.user_id = "alice-id"
        self.is_direct_message = True


def _dispatcher():
    d = FakeDispatcher()
    fb.CONFIG["mattermost"]["allowed_users"] = ["alice", "alice-id"]
    return d


def test_stop_is_handled_out_of_band_not_queued_behind_the_run():
    d = _dispatcher()
    ch = "chan-stop"
    ev = threading.Event()
    d.cancel_events.setdefault(ch, set()).add(ev)
    msg = _FakeMsg(ch, "/stop")
    d.enqueue(msg, msg.text)
    check("/stop cancels immediately (not queued)",
          ev.is_set(), "cancel event untouched")
    check("/stop answers the user", any("Stopping" in t for _, t in d.posted),
          d.posted)
    check("/stop never entered the queue",
          d.queues.get(ch) is None or d.queues[ch].empty(), "queued anyway")
    with d.workers_lock:
        check("/stop spawned no worker", ch not in d.workers, list(d.workers))


def test_stop_after_the_run_was_already_flagged_does_not_say_nothing_is_running():
    """Live 2026-09-12 on Windows: the stall watchdog had already SET the wedged
    run's cancel event, so /stop answered "Nothing is running right now" while the
    channel was still busy - which the operator reads as "my stop was ignored"."""
    d = _dispatcher()
    ch = "chan-stop-flagged"
    ev = threading.Event()
    ev.set()                              # already flagged by the watchdog
    d.cancel_events.setdefault(ch, set()).add(ev)
    d.running.add(ch)                     # ... and the run is still in flight
    msg = _FakeMsg(ch, "/stop")
    d.enqueue(msg, msg.text)
    check("flagged run: /stop does not claim nothing is running",
          not any("Nothing is running" in t for _, t in d.posted), d.posted)
    check("flagged run: it reports the run is flagged but has not unwound",
          any("already flagged" in t for _, t in d.posted), d.posted)
    check("flagged run: the flag is still set (idempotent)", ev.is_set())
    d.running.discard(ch)
    d.posted.clear()
    msg = _FakeMsg(ch, "/stop", mid="m5")
    d.enqueue(msg, msg.text)
    check("idle channel: still says nothing is running",
          any("Nothing is running" in t for _, t in d.posted), d.posted)


def test_stall_thresholds_are_read_live():
    """Both watchdog loops cached the warn/abandon minutes at thread start, so a live
    config edit to stall_*_minutes never applied until a restart - while the tick itself
    supports reading CONFIG on every pass (A-2026-10-10-95)."""
    d = _dispatcher()
    seen = []

    def _tick(*a, **k):
        seen.append((a, k))
        raise KeyboardInterrupt

    saved_sleep = fb.time.sleep
    saved_tick = d._stall_tick
    fb.time.sleep = lambda s: None
    d._stall_tick = _tick
    try:
        d._stall_loop()
    except KeyboardInterrupt:
        pass
    finally:
        fb.time.sleep = saved_sleep
        d._stall_tick = saved_tick
    check("chat watchdog: the tick reads the thresholds live (no cached args)",
          bool(seen) and seen[0] == ((), {}), seen)

    seen = []
    saved_web = fb._web_stall_tick
    fb.time.sleep = lambda s: None
    fb._web_stall_tick = _tick
    try:
        fb._web_stall_loop()
    except KeyboardInterrupt:
        pass
    finally:
        fb.time.sleep = saved_sleep
        fb._web_stall_tick = saved_web
    check("web watchdog: the tick reads the thresholds live (no cached args)",
          bool(seen) and seen[0] == ((), {}), seen)


def test_abandon_notice_names_the_still_running_command():
    """An abandoned run's ALREADY-STARTED batch still runs to completion (bounded by the
    batch timeout; the entry check covers queued calls). The notice read as if everything
    stopped, which is not true for one batch in flight (A-2026-10-10-96)."""
    d = _dispatcher()
    ch = "chan-abandon-notice"
    d.queues.setdefault(ch, fb.queue.Queue())
    with d.workers_lock:
        d._spawn_worker(ch, d.queues[ch])
    d.running.add(ch)
    d.active[ch]["last"] = fb.now_mono() - 25 * 60
    d._stall_tick()
    notices = [t for _, t in d.posted if "abandoning" in t]
    check("the abandon notice says a command already started may still finish",
          bool(notices) and "may still finish" in notices[-1], d.posted[-2:])
    # The web lane's twin lands in the run's own lines; a wedged WEB_RUNS entry cannot be
    # driven from a suite, so the sentence is pinned where it lives - the same reason the
    # stop guard above is pinned.
    src = (SRC).read_text(encoding="utf-8", errors="replace")
    i = src.find("def _web_stall_tick")
    body = src[i:i + 4200] if i > 0 else ""
    check("...and the web lane's abandon notice carries the same sentence",
          i > 0 and "still finish on its own" in body, body[:120])


def test_watchdog_abandon_clears_the_busy_flag():
    """The abandoned run must stop counting as busy, or the next plain message is
    steered into a run that will never read it and the next /new queues behind a
    task the watchdog already wrote off."""
    d = _dispatcher()
    ch = "chan-stall-busy"
    d.queues.setdefault(ch, fb.queue.Queue())
    with d.workers_lock:
        d._spawn_worker(ch, d.queues[ch])
    d.running.add(ch)
    d.active[ch]["last"] = fb.now_mono() - 25 * 60
    d._stall_tick()
    check("abandon: the wedged run is not counted as busy", ch not in d.running, d.running)
    msg = _FakeMsg(ch, "carry on", mid="m4")
    d.enqueue(msg, msg.text)
    check("abandon: a later message is not steered into the dead run",
          not d.steering.get(ch), d.steering)


class _RealHandleDispatcher(FakeDispatcher):
    """FakeDispatcher with the REAL _handle wired back in.

    Safe for the two lock tests below: the run under test returns before the model is
    ever asked anything, so nothing here can reach the live LLM or the live notes file.
    Every other test in this suite wants the stub, which is why this is its own subclass.
    """
    _handle = fb.MattermostDispatcher._handle


def test_a_run_does_not_wait_for_ever_on_an_abandoned_session_lock():
    """F-01. The stall watchdog abandons a wedged run, but it can never take away the
    session lock that run still holds - threading.Lock has no force-release - so the
    worker it respawns called AGENT.run() on the SAME key and blocked there for ever,
    while the operator was told the backlog behind the wedged run was being picked up.
    The wait now ends in an answer naming the one command that clears it."""
    d = _RealHandleDispatcher()
    _redirect_state()
    ch = "chan-lock-wait"
    key = f"mm-{ch}"
    wedged = fb.AGENT._lock(key)
    check("no run holds this session yet", not wedged.locked(), "lock already taken")
    wedged.acquire()               # the abandoned run, still inside run(), still holds it
    fb.AGENT._run_lock_wait_secs = lambda: 0.4   # the wait under test, not the 60s one
    try:
        finished, _ = timed(lambda: d._handle(ch, "alice", "carry on", "m-lock",
                                              "", True, 0), 30)
        held_after = wedged.locked()
    finally:
        del fb.AGENT._run_lock_wait_secs
    check("the next run gives up instead of blocking for ever", finished,
          "still blocked on the abandoned run's lock")
    check("the operator is told, and told the way out",
          any("restart force" in t for _, t in d.posted), d.posted)
    check("the abandoned run's lock was left alone", held_after,
          "the live lock was taken or released")
    wedged.release()


def test_the_watchdog_respawn_ends_in_an_answer_not_a_blocked_worker():
    """F-01, the whole chain as it was reported: the watchdog abandons the wedged run and
    respawns a worker for the backlog behind it - and because the wedged run still holds
    the session lock, that fresh worker sat in AGENT.run() for ever while the operator was
    told "picking up whatever you queued behind it". Here the abandoned run is a lock the
    tick cannot take away, the respawn is real, and what the operator reads has to be an
    answer rather than silence."""
    d = _RealHandleDispatcher()
    _redirect_state()
    ch = "chan-stall-lock"
    q = d.queues.setdefault(ch, fb.queue.Queue())
    q.put(("alice", "carry on", "m-lock2", "m-lock2", True))   # queued behind the wedged run
    wedged = fb.AGENT._lock(f"mm-{ch}")
    wedged.acquire()               # the run the tick is about to write off, still holding it
    d.worker_gen[ch] = 3           # a zombie worker's signature: no thread to race the tick
    d.workers.add(ch)
    d.active[ch] = {"started": fb.now_mono(), "last": fb.now_mono() - 25 * 60,
                    "warned": False, "gen": 3}
    fb.AGENT._run_lock_wait_secs = lambda: 0.4   # the wait under test, not the 60s one
    try:
        d._stall_tick()            # abandons, and hands the channel to a fresh worker
        deadline = time.time() + 30
        while time.time() < deadline and not any("restart force" in t
                                                 for _, t in d.posted):
            time.sleep(0.1)
        answered = [t for _, t in d.posted if "restart force" in t]
        held_after = wedged.locked()
    finally:
        del fb.AGENT._run_lock_wait_secs
        wedged.release()
    check("the respawned worker answers instead of blocking for ever", answered,
          d.posted)
    check("the abandoned run's lock was left alone", held_after,
          "the live lock was taken or released")


def test_second_message_while_busy_steers_the_live_run_instead_of_queueing():
    """Live on a Linux bot 2026-09-11: a run was mid-flight when the operator sent
    "Leave it alone". Queueing it meant the correction was read only after the run it was meant to
    redirect, and by then the bot had paused 32 curl processes on another host. A run holds its
    channel's worker for its whole duration, so text that arrives during one has to go INTO it."""
    d = _dispatcher()
    ch = "chan-busy"
    q = d.queues.setdefault(ch, fb.queue.Queue())
    with d.workers_lock:
        d._spawn_worker(ch, q)
    d.running.add(ch)                    # a run really is in flight
    msg = _FakeMsg(ch, "leave it alone", mid="m2")
    d.enqueue(msg, msg.text)
    check("steering: the message did not join the queue behind the run",
          q.empty(), q.qsize())
    check("steering: it is waiting for the live run to pick up",
          [t for _, t in d.steering.get(ch, [])] == ["leave it alone"], d.steering)
    check("steering: the operator is told it was handed over, not queued",
          any("Passing that into the run" in t for _, t in d.posted), d.posted)
    check("steering: no second worker was spawned",
          [k for k in d.workers].count(ch) == 1, list(d.workers))
    check("steering: the run drains it exactly once",
          d._take_steering(ch) == [("alice", "leave it alone")]
          and d._take_steering(ch) == [], d.steering)
    d.running.discard(ch)


def test_a_command_while_busy_is_never_steered_into_the_run():
    """Steering is for instructions. A slash command mid-run is a different thing (out-of-band, or
    queued) and must not end up as text in a payload."""
    d = _dispatcher()
    ch = "chan-busy-cmd"
    q = d.queues.setdefault(ch, fb.queue.Queue())
    with d.workers_lock:
        d._spawn_worker(ch, q)
    d.running.add(ch)
    msg = _FakeMsg(ch, "/version", mid="m9")
    d.enqueue(msg, msg.text)
    check("steering: a command is not steered into the live run",
          d.steering.get(ch) in (None, []), d.steering)
    d.running.discard(ch)


def test_steering_the_run_never_read_becomes_a_normal_message():
    """The run can end between a drain and the next step (a stop, a loop-stop, an infra failure).
    A correction must not vanish with it."""
    d = _dispatcher()
    ch = "chan-requeue"
    with d.steering_lock:
        d.steering[ch] = [("alice", "hold on"), ("alice", "leave it")]
    n = d._requeue_steering(ch)
    q = d.queues.get(ch)
    items = []
    while q is not None and not q.empty():
        items.append(q.get_nowait())
    check("requeue: unread steering comes back as queued messages",
          n == 2 and len(items) == 2, items)
    check("requeue: the text and the order survive",
          [i[1] for i in items] == ["hold on", "leave it"], items)
    check("requeue: the steering list is empty afterwards",
          d._take_steering(ch) == [], d.steering)


def test_idle_worker_window_does_not_produce_a_false_queued_notice():
    """A worker outlives its run by up to 10s waiting on an empty queue. A
    message landing in that window is NOT queued behind anything, and saying it
    is is a lie the operator cannot check."""
    d = _dispatcher()
    ch = "chan-idle"
    q = d.queues.setdefault(ch, fb.queue.Queue())
    with d.workers_lock:
        d._spawn_worker(ch, q)           # worker exists...
    check("no run in flight", ch not in d.running)
    msg = _FakeMsg(ch, "start the bios check", mid="m3")
    d.enqueue(msg, msg.text)
    check("idle worker window says nothing about being queued",
          not any("Queued behind" in t for _, t in d.posted), d.posted)
    check("the message was still accepted", not q.empty(), "dropped")


def test_a_correction_that_arrives_while_busy_is_served_not_lost():
    """Behaviour change in 1.9.27: text sent during a run is steered INTO it rather than queued
    behind it. Either way it must not be lost, so this drives the same pickup: the run reads it,
    or what it never read comes back as a queued message and the worker serves it."""
    d = _dispatcher()
    ch = "chan-serve"
    q = d.queues.setdefault(ch, fb.queue.Queue())
    with d.workers_lock:
        d._spawn_worker(ch, q)
    d.running.add(ch)
    msg = _FakeMsg(ch, "second request", mid="m4")
    d.enqueue(msg, msg.text)
    check("a correction while busy goes to the run, not behind it",
          [t for _, t in d.steering.get(ch, [])] == ["second request"], d.steering)
    d.running.discard(ch)                # the run ahead of it finishes
    d._requeue_steering(ch)              # exactly what _handle's finally does with unread steering
    deadline = time.time() + 15
    while time.time() < deadline and not d.handled:
        time.sleep(0.2)
    check("the message is picked up once the run ends",
          any(t == "second request" for _, t in d.handled), d.handled)
    check("the queue drained", q.empty(), q.qsize())


def test_stall_watchdog_warns_then_abandons_and_serves_the_queue():
    d = _dispatcher()
    ch = "chan-stall"
    d.queues.setdefault(ch, fb.queue.Queue())
    # A zombie worker's signature, not a real thread: spawning one here made this test
    # a coin toss — the live worker either drained the queue or ate the message below
    # before the tick, so `q.empty()` was True and no fresh worker was ever handed the
    # channel (observed: `worker_gen {'chan-stall': 1}`, `(set(), {})`).
    d.worker_gen[ch] = 3
    d.workers.add(ch)
    d.active[ch] = {"started": fb.now_mono(), "last": fb.now_mono() - 9 * 60,
                    "warned": False, "gen": 3}
    old_gen = d.worker_gen[ch]
    d._stall_tick()
    check("watchdog warns visibly before it acts",
          any("Still on it" in t for _, t in d.posted), d.posted)
    check("watchdog leaves the run alone at the warn threshold",
          d.worker_gen[ch] == old_gen, d.worker_gen)

    # now wedge it well past the abandon threshold, with something queued
    d.active[ch]["last"] = fb.now_mono() - 25 * 60
    d.queues[ch].put(("alice", "queued while stuck", "m3", "m3", True))
    ev = threading.Event()
    d.cancel_events.setdefault(ch, set()).add(ev)
    d._stall_tick()
    check("watchdog abandons the wedged run",
          any("abandoning it" in t for _, t in d.posted), d.posted)
    check("watchdog cancels the stuck run's flag", ev.is_set(), "not set")
    check("watchdog bumps the generation so the zombie worker stops owning it",
          d.worker_gen[ch] != old_gen, d.worker_gen)
    check("watchdog hands the channel to a fresh worker with the backlog",
          d.workers.issuperset({ch}) and ch in d.active, (d.workers, d.active))


def test_stale_worker_exits_instead_of_stealing_the_channel():
    d = _dispatcher()
    ch = "chan-gen"
    q = fb.queue.Queue()
    q.put(("alice", "old work", "m9", "m9", True))
    d.worker_gen[ch] = 5              # channel belongs to generation 5
    d._worker(ch, q, 3)               # a worker from generation 3
    check("stale worker does not consume the newer channel's queue",
          q.qsize() == 1, q.qsize())
    check("stale worker did not claim the channel",
          ch not in d.active or d.active[ch].get("gen") == 5, d.active)


def test_a_zombie_worker_does_not_clear_the_replacement_s_busy_flag():
    """The watchdog abandons a wedged run (bumping worker_gen and respawning), and
    the written-off worker unwinds only later: if its exit clears the `running`
    flag, the operator's next plain message is queued silently behind the live run
    - no steering, no "⏳ Queued" notice - which is the state the watchdog exists to
    end."""
    d = _dispatcher()
    ch = "chan-zombie-busy"
    q = fb.queue.Queue()
    q.put(("alice", "work", "m1", "m1", True))
    d.worker_gen[ch] = 4              # this worker owns generation 4
    saved = d._handle

    def _zombied(*a, **k):
        # the watchdog acts while the message is being handled: the generation
        # bumps, and the replacement's run marks the channel busy again
        d.worker_gen[ch] = 5
        d.running.discard(ch)
        d.running.add(ch)

    d._handle = _zombied
    try:
        d._worker(ch, q, 4)
    finally:
        d._handle = saved
    check("a zombie worker's exit leaves the replacement's run marked busy",
          ch in d.running, d.running)


def test_activity_tracking_keeps_a_healthy_run_off_the_watchdog():
    d = _dispatcher()
    ch = "chan-live"
    with d.workers_lock:
        d._spawn_worker(ch, d.queues.setdefault(ch, fb.queue.Queue()))
    d.active[ch]["last"] = fb.now_mono() - 9 * 60
    d._post(ch, None, "progress!")            # a normal check-in
    d._stall_tick()
    check("a channel that is posting is never warned about",
          not any("Still on it" in t for _, t in d.posted), d.posted)


def test_the_watchdog_warning_does_not_reset_its_own_clock():
    """`_post` counted the warning as run progress, so the warn post
    pushed the abandon window out by the warn interval - and with warn >= abandon the
    abandon branch could never fire at all."""
    d = _dispatcher()
    ch = "chan-warn-clock"
    now = fb.now_mono()
    d.active[ch] = {"started": now - 9 * 60, "last": now - 9 * 60,
                    "warned": False, "gen": 1}
    d._stall_tick()
    check("the warning is posted", any("Still on it" in t for _, t in d.posted), d.posted)
    check("...and does not reset the stall clock it is measured against",
          d.active[ch]["last"] == now - 9 * 60, d.active[ch])


def test_a_forward_clock_step_does_not_abandon_a_healthy_run():
    """Suspend/resume, the live arm on a laptop: sleeping advances the wall clock by
    the length of the sleep while a run's own elapsed clock does not move. The watchdog
    reads the run's clock, so a run that was never actually silent must survive the
    resume - the first version measured the wall clock and wrote off EVERY live run on
    wake (abandon notice plus cancel event)."""
    saved = fb.now_mono
    d = _dispatcher()
    ch = "chan-suspend"
    try:
        clock = [1000.0]
        fb.now_mono = lambda: clock[0]
        with d.workers_lock:
            d._spawn_worker(ch, d.queues.setdefault(ch, fb.queue.Queue()))
        # 30 minutes of SUSPEND: the wall clock advances, monotonic does not.
        d._stall_tick()
        check("a resume does not abandon a run that was never silent",
              not any("wedged" in t or "Still on it" in t for _, t in d.posted),
              d.posted)
        # ...while 30 minutes of REAL silence is still a wedge.
        clock[0] += 30 * 60
        d._stall_tick()
        check("real silence is still abandoned on the elapsed clock",
              any("wedged" in t for _, t in d.posted), d.posted)
    finally:
        fb.now_mono = saved
        with d.workers_lock:
            d.workers.discard(ch)
            d.active.pop(ch, None)


def test_one_question_at_a_time_per_channel():
    """A-267 + A-284 (2026-10-06): the wait state is keyed by CHANNEL, so a second
    question in one channel overwrote the first. Measured with two threads and the
    network stubbed: ONE row in the channel, the operator's "yes" released the SECOND
    waiter, and the first sat out its whole window and came back None - which
    RunReporter.confirm tells the model is "no answer within Ns - that command was
    skipped", after the answer had already been given.
    """
    d = _dispatcher()
    ch = "chan-two-asks"
    got = {}

    def _ask(who, question):
        got[who] = fb.MattermostDestination(d, ch, None).ask(
            question, options=["yes", "no"], wait=6)

    t1 = threading.Thread(target=_ask, args=("first", "Delete the log?"), daemon=True)
    t1.start()
    time.sleep(0.4)
    row = d.pending.get(ch)
    check("the open question holds the channel", row is not None, d.pending)
    t2 = threading.Thread(target=_ask, args=("second", "Restart the box?"),
                          daemon=True)
    t2.start()
    time.sleep(0.4)
    check("the first question still holds it", d.pending.get(ch) is row,
          d.pending.get(ch))
    check("the second is refused at once, not parked behind it",
          got.get("second") is None and not t2.is_alive(), got)
    check("and the operator is told why", any("already open" in t for _, t in d.posted),
          d.posted)
    row["answer"] = "yes"
    row["event"].set()
    t1.join(8)
    check("the answer reaches the question that was open", got.get("first") == "yes",
          got)


def test_the_newest_open_question_takes_the_answer():
    """A-284 (2026-10-06): `enqueue` claimed a plain message for a parked ask_user
    row BEFORE it looked at the confirm row, so a background run parked on ask_user
    ate the operator's "yes" to the confirm the main run was waiting on, and the
    confirm then timed out."""
    d = _dispatcher()
    ch = "chan-two-doors"
    d._session_channel["bg-284a"] = ch
    bg_row = d.open_question("bg-284a", "Which port should the job use?",
                             ["4185", "8080"], 300)          # opened first
    time.sleep(0.05)
    got = {}

    def _ask():
        got["v"] = fb.MattermostDestination(d, ch, None).ask(
            "Allow `rm -rf build`?", ["yes", "no"], wait=6)

    t = threading.Thread(target=_ask, daemon=True)
    t.start()
    time.sleep(0.4)
    check("both questions are open",
          bg_row is not None and d.pending.get(ch) is not None, (bg_row, d.pending))
    msg = _FakeMsg(ch, "yes", mid="m284-a")
    d.enqueue(msg, msg.text)
    t.join(8)
    check("the newer question (the confirm) takes the answer",
          got.get("v") == "yes", got)
    check("...the older ask_user row is still parked", not bg_row["ev"].is_set(),
          bg_row)
    check("...and the channel says the answer landed",
          any("Got it" in text for _, text in d.posted), d.posted)
    bg_row["ev"].set()                     # release the row this test parked

    # ...and the inverse: an ask_user question opened LAST takes the message.
    d2 = _dispatcher()
    ch2 = "chan-two-doors-b"
    got2 = {}

    def _ask2():
        got2["v"] = fb.MattermostDestination(d2, ch2, None).ask(
            "Allow `rm -rf build`?", ["yes", "no"], wait=6)

    t2 = threading.Thread(target=_ask2, daemon=True)
    t2.start()
    time.sleep(0.4)
    d2._session_channel["bg-284b"] = ch2
    row2 = d2.open_question("bg-284b", "Which port should the job use?",
                            ["4185"], 300)
    msg2 = _FakeMsg(ch2, "use 4185 please", mid="m284-b")
    d2.enqueue(msg2, msg2.text)
    check("an ask_user question opened last takes the answer",
          row2["ev"].is_set() and row2["answer"] == "use 4185 please", row2)
    check("...and the older confirm is still parked",
          d2.pending.get(ch2) is not None, d2.pending.get(ch2))
    pend = d2.pending.get(ch2)
    if pend is not None:
        pend["answer"] = "no"
        pend["event"].set()
    t2.join(8)
    check("the confirm's own answer still lands", got2.get("v") == "no", got2)


def test_the_queued_notice_keeps_quiet_about_a_disabled_watchdog():
    """A-286 (2026-10-06): with stall_abandon_minutes: 0 (the watchdog off) the
    queued notice still read "... for 0 minutes is abandoned automatically"."""
    d = _dispatcher()
    ch = "chan-queued-off"
    saved = fb.CONFIG["agent"].get("stall_abandon_minutes")
    fb.CONFIG["agent"]["stall_abandon_minutes"] = 0
    try:
        with d.workers_lock:
            d._spawn_worker(ch, d.queues.setdefault(ch, fb.queue.Queue()))
        d.running.add(ch)
        msg = _FakeMsg(ch, "/version", mid="m286")
        d.enqueue(msg, msg.text)
    finally:
        if saved is None:
            fb.CONFIG["agent"].pop("stall_abandon_minutes", None)
        else:
            fb.CONFIG["agent"]["stall_abandon_minutes"] = saved
        d.running.discard(ch)
    said = [t for _, t in d.posted if "Queued behind" in t]
    check("the notice does not promise a 0-minute watchdog",
          bool(said) and "0 minutes" not in said[-1], said)


def test_the_confirm_question_renders_like_the_ask_door():
    """A-270 + A-283 (2026-10-06): the MM confirm question rendered its options as
    prose (`question - reply yes / no / session / always`) with no numbers, no
    "how do I answer" hint and no window, while the ask_user door on the same lane
    numbered its options and said all three. RunReporter.confirm resolves a bare
    number to the option it names, so the numbering is a real affordance nothing on
    the confirm screen advertised."""
    d = _dispatcher()
    ch = "chan-confirm-render"
    got = {}

    def _ask():
        got["v"] = fb.MattermostDestination(d, ch, None).ask(
            "Allow `rm -rf build`?", ["yes", "no", "session", "always"], wait=8)

    t = threading.Thread(target=_ask, daemon=True)
    t.start()
    time.sleep(0.4)
    shown = [text for _, text in d.posted if "Allow" in text]
    body = shown[-1] if shown else ""
    check("the options are numbered", "**1.** yes" in body and "**4.** always" in body,
          body)
    check("how to answer is said (a DM needs no @mention)", "reply here" in body, body)
    check("the stop / window footer is rendered",
          "/tinycmdr stop" in body and "Waiting up to" in body, body)
    row = d.pending.get(ch)
    if row is not None:
        row["answer"] = "yes"
        row["event"].set()
    t.join(8)
    check("the answer still lands", got.get("v") == "yes", got)


def _run_question(d, ch, needle, opener, answer="yes", wait=8.0):
    """Open one question in a thread, read its posted body, answer it, join."""
    t = threading.Thread(target=opener, daemon=True)
    t.start()
    time.sleep(0.4)
    shown = [text for _, text in d.posted if needle in text]
    row = d.pending.get(ch)
    if row is not None:
        row["answer"] = answer
        row["event"].set()
    t.join(8)
    return shown[-1] if shown else ""


def test_the_wait_line_says_what_silence_does():
    """The question-side text promised "I carry on with my own judgment" on every
    door, while the default configuration STOPS a timed-out run (OperatorStop) - the
    post-timeout line got the honest branch on 2026-10-10, the question side did not
    (external audit 2026-10-12). A confirm-gate question renders through the same
    text and ITS timeout skips the command while the run carries on, so the note
    branches per caller and per config; all three shapes are pinned here."""
    saved = fb.CONFIG["agent"].get("ask_timeout_continues")
    try:
        fb.CONFIG["agent"]["ask_timeout_continues"] = False
        d1 = _dispatcher()
        body = _run_question(
            d1, "chan-wait-stop", "Proceed?",
            lambda: fb.MattermostDestination(d1, "chan-wait-stop", None).ask(
                "Proceed?", ["yes", "no"], wait=8))
        check("default timeout: the wait line promises the STOP",
              "if nothing arrives I stop here rather than act on an assumption" in body,
              body)
        check("default timeout: the old carry-on promise is gone",
              "carry on with my own judgment" not in body, body)
        fb.CONFIG["agent"]["ask_timeout_continues"] = True
        d2 = _dispatcher()
        body2 = _run_question(
            d2, "chan-wait-go", "Proceed?",
            lambda: fb.MattermostDestination(d2, "chan-wait-go", None).ask(
                "Proceed?", ["yes", "no"], wait=8))
        check("ask_timeout_continues: the wait line promises the carry-on",
              "if nothing arrives I carry on with my own judgment" in body2, body2)
    finally:
        if saved is None:
            fb.CONFIG["agent"].pop("ask_timeout_continues", None)
        else:
            fb.CONFIG["agent"]["ask_timeout_continues"] = saved
    # The confirm path, through RunReporter.confirm: its timeout SKIPS the command
    # and the run carries on, whatever ask_timeout_continues says.
    d3 = _dispatcher()
    rep = fb.RunReporter(fb.MattermostDestination(d3, "chan-wait-confirm", None), "s")
    body3 = _run_question(d3, "chan-wait-confirm", "Allow",
                          lambda: rep.confirm("rm -rf build/k", wait=8), answer="no")
    check("confirm: the wait line promises the SKIP",
          "if nothing arrives the command is skipped" in body3, body3)
    check("confirm: the always scope is stated where the choice is made",
          "EVERY confirm-pattern command" in body3, body3)


def test_a_question_is_not_painted_like_routine_noise():
    """A-282 (2026-10-06): `_color` mapped ask to COLOR_STATUS - the same white as
    checkin, say and status - on the lane where a question blocks a run."""
    ask = fb.MattermostDestination._color("ask")
    routine = {fb.MattermostDestination._color(k)
               for k in ("checkin", "say", "status", "note", "narration", "tool")}
    check("the ask tone is its own colour", ask not in routine,
          (ask, sorted(routine)))
    check("...and is not the failure red",
          ask != fb.MattermostDestination._color("error"), ask)


def test_a_long_answer_is_cut_on_a_line_and_never_inside_a_fence():
    """A-263 (2026-10-06): `_chunks` sliced at MAX_POST_LEN with no boundary rule.
    Measured with a 1,200-line fenced answer: the first post ended
    `value_1010 = 1010` INSIDE an open ``` block, so Mattermost rendered the rest of
    the answer as code and the second post began with orphaned markers.
    """
    L = fb.MAX_POST_LEN
    body = "\n".join("value_%d = %d" % (i, i) for i in range(1200))
    text = "intro\n\n```python\n" + body + "\n```\n\ntrailing note"
    chunks = list(fb.MattermostDispatcher._chunks(text))
    check("a long answer is split", len(chunks) > 1, len(chunks))
    check("every chunk fits the post limit", all(len(c) <= L for c in chunks),
          [len(c) for c in chunks])
    check("no chunk ends inside an open fence",
          all(c.count("```") % 2 == 0 for c in chunks),
          [c.count("```") for c in chunks])
    _lines = set(text.splitlines())
    _joined = set("".join(chunks).splitlines())
    check("the cut is on a line, never mid-word",
          all(c.splitlines()[-1] in _lines for c in chunks if c),
          [c[-24:] for c in chunks[:-1]])
    check("and no line of the answer is lost", _lines <= _joined,
          sorted(_lines - _joined)[:3])
    flat = "x" * (L * 2 + 17)          # one long line: no break to find
    got = list(fb.MattermostDispatcher._chunks(flat))
    check("a single long line still terminates and reassembles exactly",
          "".join(got) == flat and all(len(c) <= L for c in got),
          [len(c) for c in got])


def test_a_fence_boundary_backoff_does_not_manufacture_a_fence():
    """A fence's parity was tested at the pre-backoff cut and never re-read at the
    cut that was emitted: a ``` opening the tail line made the code close a fence
    the prefix was not inside - an empty fence pair at the boundary, and the real
    marker displaced into the next post."""
    L = fb.MAX_POST_LEN
    # The newline that ends the window's last full line sits inside the 4-unit
    # reserve (L-2), the fence opens on that line, and the previous newline is
    # past half the window - the exact band where `cut` moves to `lower`.
    a_run = L // 2 + 200
    fence_line = "```" + "B" * (L - 2 - (a_run + 1) - 3)
    text = "A" * a_run + "\n" + fence_line + "\n" + "C" * 5000
    check("the fixture is the measured shape",
          len(text) > L and text.rfind("\n", 0, L) == L - 2,
          (len(text), text.rfind("\n", 0, L)))
    chunks = list(fb.MattermostDispatcher._chunks(text))
    check("the balanced prefix is emitted untouched",
          chunks[0] == "A" * a_run, chunks[0][-12:])
    check("the fence line is not duplicated or displaced",
          chunks[1] == fence_line + "\n" + "C" * 5000, chunks[1][:16])
    check("and the split drops only the newline at its own boundary",
          "".join(chunks) == text[:a_run] + text[a_run + 1:],
          (sum(len(c) for c in chunks), len(text)))


def test_a_chunk_is_measured_in_utf16_units_not_code_points():
    """A-264 (2026-10-06): the limit counted code points, and Mattermost counts
    UTF-16 units - measured: 15,500 'x' + 500 emoji is len() == 16,000 but 16,500
    units against the 16,383 limit, so `create_post` 400s and the answer is gone."""
    L = fb.MAX_POST_LEN
    body = "x" * 15500 + "🔧" * 500
    check("the fixture is the measured shape",
          len(body) == 16000 and len(body.encode("utf-16-le")) // 2 == 16500,
          (len(body), len(body.encode("utf-16-le")) // 2))
    chunks = list(fb.MattermostDispatcher._chunks(body))
    units = [len(c.encode("utf-16-le")) // 2 for c in chunks]
    check("every chunk fits Mattermost's 16,383-unit ceiling",
          all(u <= 16383 for u in units), units)
    check("...inside the harness's own limit too",
          all(u <= L for u in units), units)
    check("nothing is lost at the cut", "".join(chunks) == body,
          (sum(len(c) for c in chunks), len(body)))


def test_a_send_file_note_is_cut_in_utf16_units_too():
    """The note beside a file shares the post limit: 16,000 emoji is 32,000 units
    and the upload's post 400s - the same class as A-264."""
    posted = []

    def _upload(paths, channel_id):
        return ["file-1"]

    class _Posts:
        @staticmethod
        def create_post(post):
            posted.append(post)
            return {"id": "post-1"}

    class _Door(fb.MattermostDispatcher):
        def __init__(self):
            (STAGE / "state.json").unlink(missing_ok=True)
            super().__init__()
            self.driver = type("D", (), {
                "upload_files": staticmethod(_upload),
                "posts": _Posts()})()

    src = TMP / "note-source.txt"
    src.write_text("x", encoding="utf-8")
    out = _Door().send_file("chan-note", None, str(src), "🔧" * 20000)
    check("the file still lands", out.startswith("sent:"), out)
    fit = (len(posted[0]["message"].encode("utf-16-le")) // 2) if posted else None
    check("the note fits the unit ceiling", fit is not None and fit <= 16383, fit)


def test_a_flaky_server_cannot_hold_the_channel_for_a_fixed_second_per_chunk():
    """A-285 (2026-10-06): `_post`'s transient retry slept a fixed 1.0s per chunk -
    a 5-chunk answer against a flaky server held the channel's single worker for
    5 seconds with no backoff and no ceiling, and every later message in the
    channel queued behind it."""
    slept = []
    calls = {"n": 0}
    saved_sleep = fb.time.sleep
    fb.time.sleep = lambda s: slept.append(s)

    class _Posts:
        @staticmethod
        def create_post(post):
            calls["n"] += 1
            raise RuntimeError("connection reset by peer")

    class _Door(fb.MattermostDispatcher):
        def __init__(self):
            (STAGE / "state.json").unlink(missing_ok=True)
            super().__init__()
            self.driver = type("D", (), {"posts": _Posts()})()

    try:
        _Door()._post("chan-flaky", None, "x" * (fb.MAX_POST_LEN * 2 + 5))
    finally:
        fb.time.sleep = saved_sleep
    check("every chunk still got its one retry", calls["n"] == 6, calls)
    check("the first pause is well under the old fixed second",
          bool(slept) and slept[0] < 0.5, slept)
    check("...and one _post()'s total pause is bounded",
          sum(slept) <= fb.MM_POST_RETRY_BUDGET + 0.01, slept)


def test_a_dead_post_id_reopens_the_live_line():
    """A-268 (2026-10-06): once the server starts rejecting the live narration post
    id, every later edit failed at debug and the line froze on its last words for
    the rest of the run. An edit the server answers "not found" re-opens the line,
    and the reporter's ref follows the post it was re-opened as."""
    posted = []

    def _create(post):
        pid = "post-%d" % (len(posted) + 1)
        posted.append((pid, post["message"]))
        return {"id": pid}

    class ResourceNotFound(RuntimeError):
        pass

    class _Posts:
        @staticmethod
        def create_post(post):
            return _create(post)

        @staticmethod
        def update_post(post_id, payload):
            raise ResourceNotFound("Unable to get the post.")

    class _Door(fb.MattermostDispatcher):
        def __init__(self):
            (STAGE / "state.json").unlink(missing_ok=True)
            super().__init__()
            self.driver = type("D", (), {"posts": _Posts()})()

    saved_color = fb.want_color
    saved_gap = fb.CONFIG["agent"].get("checkin_stream_seconds")
    fb.want_color = lambda c: None
    fb.CONFIG["agent"]["checkin_stream_seconds"] = 0
    try:
        rep = fb.RunReporter(fb.MattermostDestination(_Door(), "chan-dead", None),
                             "sess-dead")
        rep.narration("working on the backup", new_turn=True)
        rep.narration("working on the backup, unchanged", new_turn=False)
        check("a dead edit re-opens the line with the current text",
              len(posted) == 3
              and posted[-1][1] == "💬 working on the backup, unchanged", posted)
        check("...and the reporter's ref follows the new post",
              rep.stream_ref.get(rep.src) == posted[-1][0],
              (rep.stream_ref, posted))
    finally:
        fb.want_color = saved_color
        if saved_gap is None:
            fb.CONFIG["agent"].pop("checkin_stream_seconds", None)
        else:
            fb.CONFIG["agent"]["checkin_stream_seconds"] = saved_gap


def test_a_transient_edit_failure_does_not_duplicate_the_line():
    """The other half of A-268's discrimination: a blip (429/5xx) is not a dead
    post - the line is left alone for the next tick's retry, never re-posted."""
    posted = []

    def _create(post):
        pid = "post-%d" % (len(posted) + 1)
        posted.append((pid, post["message"]))
        return {"id": pid}

    class _Posts:
        @staticmethod
        def create_post(post):
            return _create(post)

        @staticmethod
        def update_post(post_id, payload):
            raise RuntimeError("429 Too Many Requests")

    class _Door(fb.MattermostDispatcher):
        def __init__(self):
            (STAGE / "state.json").unlink(missing_ok=True)
            super().__init__()
            self.driver = type("D", (), {"posts": _Posts()})()

    saved_color = fb.want_color
    saved_gap = fb.CONFIG["agent"].get("checkin_stream_seconds")
    fb.want_color = lambda c: None
    fb.CONFIG["agent"]["checkin_stream_seconds"] = 0
    try:
        rep = fb.RunReporter(fb.MattermostDestination(_Door(), "chan-blip", None),
                             "sess-blip")
        rep.narration("working on the backup", new_turn=True)
        rep.narration("working on the backup, unchanged", new_turn=False)
        check("a transient edit failure is not mistaken for a dead post",
              len(posted) == 2 and rep.stream_ref.get(rep.src) == posted[-1][0],
              (rep.stream_ref, posted))
    finally:
        fb.want_color = saved_color
        if saved_gap is None:
            fb.CONFIG["agent"].pop("checkin_stream_seconds", None)
        else:
            fb.CONFIG["agent"]["checkin_stream_seconds"] = saved_gap


def test_a_failed_status_post_still_leaves_a_done_line():
    """A-269 (2026-10-06): with the opening status post failing, status_ref stayed
    None and finish() returned at once - no Done line, ever, even after the
    endpoint recovered and the run completed cleanly."""
    posted = []
    calls = {"n": 0}

    class _Posts:
        @staticmethod
        def create_post(post):
            calls["n"] += 1
            if calls["n"] <= 2:          # both attempts of the opening status line
                raise RuntimeError("connection refused")
            pid = "post-%d" % calls["n"]
            posted.append((pid, post["message"]))
            return {"id": pid}

    class _Door(fb.MattermostDispatcher):
        def __init__(self):
            (STAGE / "state.json").unlink(missing_ok=True)
            super().__init__()
            self.driver = type("D", (), {"posts": _Posts()})()

    saved_color = fb.want_color
    fb.want_color = lambda c: None
    try:
        rep = fb.RunReporter(fb.MattermostDestination(_Door(), "chan-done", None),
                             "sess-done")
        check("the opening status post failed", rep.status_ref is None, rep.status_ref)
        rep.finish()
    finally:
        fb.want_color = saved_color
    check("the Done line still lands", any("Done" in t for _, t in posted), posted)
    check("...and the reporter holds the post it landed as",
          rep.status_ref == "post-3", (rep.status_ref, posted))


def test_a_streamed_draft_belongs_to_the_run_that_streamed_it():
    """A-265 + A-269 (2026-10-06): `drop` parked the streamed draft under the CHANNEL
    and `_post` gave it to the next colourless post from ANYONE. Measured here with
    two destinations on one real door (only the network stubbed) and `want_color`
    stubbed to None - what NO_COLOR and a colourless theme give: the chat run's answer
    was edited into the cron job's draft post, and the cron job's own answer went to a
    new post. The operator reads each answer under the other's message.
    """
    posted, edited = [], []

    def _create(post):
        pid = "post-%d" % (len(posted) + 1)
        posted.append((pid, post["message"]))
        return {"id": pid}

    class _Door(fb.MattermostDispatcher):
        """The real `_post` and `_chunks`; only the server is a stub."""

        def __init__(self):
            (STAGE / "state.json").unlink(missing_ok=True)
            super().__init__()
            self.driver = type("D", (), {"posts": type("P", (), {
                "create_post": staticmethod(_create)})()})()

        def _edit(self, post_id, channel_id, text, color=None):
            edited.append((post_id, channel_id, text))

    d = _Door()
    ch = "chan-draft"
    saved = fb.want_color
    fb.want_color = lambda c: None
    try:
        cron = fb.MattermostDestination(d, ch, None)
        chat = fb.MattermostDestination(d, ch, None)
        draft = cron.line("narration", "cron: working on the backup")
        cron.drop(draft)
        ref = chat.line("say", "CHAT ANSWER: the logs are clean")
        check("another run's answer is its own post, not the draft",
              ref != draft and (draft, ch, "CHAT ANSWER: the logs are clean")
              not in edited, (ref, edited))
        own = cron.line("say", "CRON ANSWER: backup done")
        check("and the draft's owner gets its draft edited in place",
              own == draft and edited
              and edited[-1] == (draft, ch, "CRON ANSWER: backup done"),
              (own, edited))
    finally:
        fb.want_color = saved


def test_a_post_that_cannot_be_delivered_leaves_its_text_behind():
    """A-296 (2026-10-06): a permanent post failure logged the EXCEPTION only. The
    answer never reached the channel and was nowhere on the box either - the run
    looked delivered from the inside and the text was simply gone.
    """
    def _refuse(post):
        raise RuntimeError("403 not enough channels")

    class _Dead(fb.MattermostDispatcher):
        """A server that refuses every post, twice."""

        def __init__(self):
            (STAGE / "state.json").unlink(missing_ok=True)
            super().__init__()
            self.driver = type("D", (), {"posts": type("P", (), {
                "create_post": staticmethod(_refuse)})()})()

    d = _Dead()
    saved_sleep = fb.time.sleep
    fb.time.sleep = lambda s: None      # the retry waits a second; skip the wait
    cap, stop = _capture_turns()
    try:
        ref = fb.MattermostDestination(d, "chan-dead", None).line(
            "say", "THE ANSWER TEXT")
        check("an undeliverable answer yields no post", ref is None, ref)
        check("and the log carries the lost text with the channel and the reason",
              any("THE ANSWER TEXT" in m and "chan-dead" in m
                  and "not enough channels" in m for m in cap), cap[-3:])
    finally:
        stop()
        fb.time.sleep = saved_sleep


# ------------------------------------------------- scheduled runs are runs too
# F-11 (review, 2026-09-29): Scheduler._fire called drive_run with no cancel event and
# registered the run nowhere the watchdog could see it, so a wedged cron job was
# unstoppable until the process restarted, and a /stop in the channel it reports to
# found nothing to stop. drive_run now opens the run's lifecycle for every run, so a
# scheduled one is reached by the same mechanism as a chat run.

def _wedged_scheduled_fire(name, channel_id):
    """Run Scheduler._fire for real, with only the model call replaced by a block.

    Returns (dispatcher, thread, started, release): the fake dispatcher the job reports
    into, the job's thread, the event that says the run reached the model, and the
    event that lets it go. The caller restores fb.AGENT.run / fb.SCHEDULER.dispatcher.
    """
    d = _dispatcher()
    started, release = threading.Event(), threading.Event()

    def wedged(session_key, text, **kw):
        started.set()
        release.wait(30)
        return "done"

    fb.SCHEDULER.dispatcher = d
    fb.AGENT.run = wedged
    t = threading.Thread(target=fb.SCHEDULER._fire,
                         args=(name, {"task": "back up the box",
                                      "channel_id": channel_id}), daemon=True)
    t.start()
    return d, t, started, release


def test_a_scheduled_run_is_registered_and_the_watchdog_abandons_it():
    ch = "chan-cron"
    saved_disp, saved_run = fb.SCHEDULER.dispatcher, fb.AGENT.run
    d, t, started, release = _wedged_scheduled_fire("nightly", ch)
    try:
        check("the scheduled run reaches the model", started.wait(10),
              "Scheduler._fire never started the run")
        ctrl = fb.RUNS.control("sched-nightly")
        check("drive_run registered the scheduled run (no lane wiring)",
              ctrl is not None, list(fb.RUNS.snapshot()))
        check("...under the scheduler's own session key, with no invented channel",
              ctrl is not None and ctrl.session_key == "sched-nightly"
              and ctrl.channel_id == ch, ctrl)
        check("...and the watchdog watches it", ctrl is not None and ctrl.watching)
        if ctrl is not None:
            ctrl.last = fb.now_mono() - 25 * 60        # 25 minutes of silence
        acted = fb.RUNS.watch_tick(now=fb.now_mono())
        check("the stall watchdog sees the wedged scheduled run",
              any(c.session_key == "sched-nightly" for c in acted),
              [c.session_key for c in acted])
        check("...and cancels it the way a chat run is cancelled",
              ctrl is not None and ctrl.cancel_event.is_set(),
              ctrl.cancel_event.is_set() if ctrl else None)
    finally:
        release.set()
        t.join(5)
        fb.AGENT.run = saved_run
        fb.SCHEDULER.dispatcher = saved_disp


def test_a_channel_stop_cancels_a_run_the_channel_did_not_spawn():
    ch = "chan-cron-stop"
    saved_disp, saved_run = fb.SCHEDULER.dispatcher, fb.AGENT.run
    d, t, started, release = _wedged_scheduled_fire("nightly-stop", ch)
    try:
        check("the scheduled run reaches the model", started.wait(10),
              "Scheduler._fire never started the run")
        ctrl = fb.RUNS.control("sched-nightly-stop")
        d.posted.clear()
        d._stop_channel(ch, None)
        check("a channel /stop reaches a scheduled run reporting into it",
              ctrl is not None and ctrl.cancel_event.is_set(),
              ctrl.cancel_event.is_set() if ctrl else None)
        check("...and does not answer 'nothing is running'",
              not any("Nothing is running" in t for _, t in d.posted), d.posted)
        check("...the operator is told it is stopping",
              any("Stopping now" in t for _, t in d.posted), d.posted)
    finally:
        release.set()
        t.join(5)
        fb.AGENT.run = saved_run
        fb.SCHEDULER.dispatcher = saved_disp


def test_cron_times_stay_on_the_wall_clock():
    """Cron is a wall-clock concept: 09:00 means 09:00, not "uptime plus nine hours".
    The elapsed-time conversion deliberately leaves the scheduler alone, and this is
    the guard that says so - croniter is seeded from the wall clock, so the answer is
    an epoch a human can read."""
    if not fb.SCHEDULER.ok:
        skip("cron next-run", "croniter is not installed on this host")
        return
    now = fb.now_wall()
    nxt = fb.Scheduler._next_run("0 9 * * 1", base=now)
    check("the next 09:00 Monday is a wall-clock epoch",
          nxt > 1_000_000_000 and 0 < nxt - now <= 7 * 86400 + 60, (now, nxt))
    lt = time.localtime(nxt)
    check("...and it lands on 09:00 local, not on an off-by-uptime time",
          (lt.tm_hour, lt.tm_min, lt.tm_wday) == (9, 0, 0),
          time.strftime("%a %H:%M", lt))


def test_a_jobs_file_written_by_another_process_is_adopted():
    """A `schedule add` from a --once run wrote jobs.json and reported a next run - and the
    bot (the only process that fires jobs) never read the file again, so the job never ran;
    a job removed from such a run was fired anyway and resurrected in the file by the next
    save. Measured on a live install, 2026-10-03: job added 09:50, due 09:51, no fire, no log
    line, no output file."""
    work = Path(tempfile.mkdtemp(prefix="fbtest-sched-"))
    s = None
    try:
        jf = work / "jobs.json"
        jf.write_text("{}", encoding="utf-8")
        s = fb.Scheduler(jf)
        check("a fresh scheduler starts with the file's jobs", s.jobs == {}, s.jobs)
        # The adopt is `_reload_if_changed`, which the loop calls; graded here by calling
        # it directly, with the loop stopped: a live reader racing this test's write read
        # the half-written file, the damaged copy was moved aside, and the explicit adopt
        # then found no file at all (measured 2026-10-10, macos-latest CI: the check saw
        # {}). The daemon's own call is the same function - nothing is being skipped.
        s._stop.set()

        def _write_jobs(text, ahead=2):
            # The shape the real writer uses (atomic replace), never a truncate-in-place
            # a reader can catch mid-write.
            stamp = time.time() + ahead
            tmp = work / (jf.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.utime(tmp, (stamp, stamp))
            os.replace(tmp, jf)

        _write_jobs(json.dumps({"nightly": {"cron": "0 3 * * *", "task": "x",
                                            "next": time.time() + 3600}}))
        check("a job added by another process is adopted",
              s._reload_if_changed() and "nightly" in s.jobs, s.jobs)
        check("...and the same file is not re-read twice", s._reload_if_changed() is False)
        check("...and the tool sees it too",
              "nightly" in s.tool_action({"action": "list"}, {}),
              s.tool_action({"action": "list"}, {}))
        s.jobs["long"] = {"cron": "0 3 * * *", "task": "x" * 200, "next": time.time() + 60}
        _line = s.tool_action({"action": "list"}, {})
        check("...and a long task text is elided with an ellipsis, not cut mid-word",
              "..." in _line and _line.count("x") <= 80, _line)
        _write_jobs("{}", ahead=4)
        check("...and a removal made elsewhere takes effect",
              s._reload_if_changed() and s.jobs == {}, s.jobs)
    finally:
        if s is not None:
            s._stop.set()
        shutil.rmtree(work, ignore_errors=True)


def _scripted_run(scripted):
    """Run AGENT with a stubbed model; every file write goes to tmp/."""
    fb.NOTES_FILE = TMP / "notes.md"
    fb.SESSIONS_DIR = TMP / "sessions"
    fb.SESSIONS_DIR.mkdir(exist_ok=True)
    fb.NOTES_FILE.write_text("", encoding="utf-8")
    fb.AGENT.histories.clear()
    fb.AGENT.model_overrides.clear()
    saved_chat = fb.AGENT._chat
    saved_cfg = dict(fb.CONFIG["agent"])
    seq = list(scripted)
    used = {"n": 0}
    payloads = []

    def fake_chat(messages, model=None, use_tools=True, usage=None,
                  max_tokens=None, cancel_event=None,
                  on_delta=None, session_key=None, **kwargs):
        if used["n"] >= len(seq):
            raise AssertionError("the run kept asking the model after the "
                                 "spin threshold — no hard stop")
        payloads.append(copy.deepcopy(messages))
        r = seq[used["n"]]
        used["n"] += 1
        if usage is not None:
            usage["calls"] = usage.get("calls", 0) + 1
            usage["llm_secs"] = usage.get("llm_secs", 0) + 0.01
        return r

    fb.AGENT._chat = fake_chat
    try:
        out = fb.AGENT.run("spin-session", "read the probe file")
    finally:
        fb.AGENT._chat = saved_chat
        fb.CONFIG["agent"].clear()
        fb.CONFIG["agent"].update(saved_cfg)
    return out, used["n"], payloads


def test_both_repeat_guards_share_one_signature():
    """One canonical call signature, so whitespace cannot defeat the refusal while
    still feeding the loop counter (review, 2026-09-22)."""
    a = fb._call_sig("shell", '{"command": "ls"}')
    b = fb._call_sig("shell", '{"command":"ls"}')
    check("sig: a whitespace difference is the same call", a == b, (a, b))
    check("sig: a parsed dict agrees with its JSON", fb._call_sig("shell", {"command": "ls"}) == a)
    check("sig: a different argument set is a different call",
          fb._call_sig("shell", '{"command": "df"}') != a)
    check("sig: a different tool is a different call",
          fb._call_sig("read_file", '{"command": "ls"}') != a)
    check("sig: junk arguments do not raise",
          fb._call_sig("x", "{not json")[0] == "x")
    check("sig: sorting makes key order irrelevant",
          fb._call_sig("shell", '{"a": 1, "b": 2}') == fb._call_sig("shell", '{"b": 2, "a": 1}'))


def test_a_write_clears_BOTH_repeat_guards():
    """The promise in the system prompt - "any write or edit clears it" - has to hold
    for the loop guard too, not just the dedupe map.

    Script: read, read, WRITE, read, read, answer. With the loop guard's map cleared
    by the write, the last two reads count 1 and 2 (a nudge at most). Without it they
    count 3 and 4, which trips loop_stop_repeats=4 and forces a report mid-task - the
    legitimate verify-after-fix that prints the same line as before the fix.
    """
    probe = TMP / "recheck_probe.txt"
    probe.write_text("constant output\n", encoding="utf-8")

    def call(tool, args, cid):
        return {"role": "assistant", "content": "",
                "tool_calls": [{"id": cid, "function": {
                    "name": tool, "arguments": json.dumps(args)}}]}

    read = lambda cid: call("read_file", {"path": str(probe)}, cid)
    write = call("write_file", {"path": str(probe),
                               "content": "constant output\n",
                               "no_backup": True}, "w1")
    fb.CONFIG["agent"]["loop_stop_repeats"] = 4
    fb.CONFIG["agent"]["loop_dedupe_after"] = 2
    fb.CONFIG["agent"]["max_steps"] = 60
    fb.CONFIG["agent"]["max_minutes"] = 20
    out, calls, payloads = _scripted_run([
        read("1"), read("2"), write, read("3"), read("4"),
        {"role": "assistant",
         "content": "Re-checked after the write: the probe is still constant."}])
    last = json.dumps(payloads[-1]) if payloads else ""
    check("guards: the re-check after a write actually RUNS",
          "NOT RE-EXECUTED" not in last, last[-200:])
    check("guards: two more identical results do not stop the run",
          "Stopped a loop" not in out, out[:200])
    check("guards: the run ends with its own answer",
          "still constant" in out, out[:200])
    check("guards: every scripted turn was used (nothing was cut short)",
          calls == 6, f"model calls: {calls}")


def test_identical_tool_calls_stop_the_run_instead_of_burning_the_budget():
    """Live on 2026-09-10 a local model re-ran the same 6 commands for 8 cycles
    (the nudge at 3 repeats was ignored) and never reported. Identical args +
    identical output is a spin; it must end the run."""
    probe = TMP / "spin_probe.txt"
    probe.write_text("constant output\n", encoding="utf-8")
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "1", "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": str(probe)})}}]}
    scripted = ([dict(call) for _ in range(4)]
                + [{"role": "assistant",
                    "content": "Final: the probe holds a constant."}]
                + [dict(call) for _ in range(6)])
    fb.CONFIG["agent"]["loop_stop_repeats"] = 4
    fb.CONFIG["agent"]["max_steps"] = 100
    fb.CONFIG["agent"]["max_minutes"] = 30
    out, calls, _ = _scripted_run(scripted)
    check("spin: the run stops with a loop-stop notice",
          "Stopped a loop" in out, out[:160])
    check("spin: it stopped at the threshold, not the step budget",
          calls == 5, f"model calls used: {calls}")
    check("spin: the forced final report is still delivered",
          "constant" in out, out[:200])
    check("spin: a spin is classified, not reported as a clean finish",
          "ok" not in out[:20].lower(), out[:40])


def test_a_refused_write_is_not_a_change_and_cannot_spin():
    """A refusal from a gate (plan mode, a declined confirmation, a tool_policy deny)
    answers in the tool result and NOTHING ran - but _is_mutation() read every
    non-"ERROR" write-tier output as a change, and the branch that records a change also
    clears both repeat guards. Measured 2026-10-07: eight identical write_file calls
    refused by plan mode ran the whole scripted budget with no loop-stop, and the answer
    still said the file was written "with no read-back or re-check after it"."""
    w = TMP / "refused-write.txt"
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "1", "function": {
                "name": "write_file",
                "arguments": json.dumps({"path": str(w), "content": "same"})}}]}
    scripted = ([dict(call) for _ in range(8)]
                + [{"role": "assistant", "content": "Final: the write was refused."}])
    fb.CONFIG["agent"]["loop_stop_repeats"] = 4
    fb.CONFIG["agent"]["max_steps"] = 100
    fb.CONFIG["agent"]["max_minutes"] = 30
    fb.plan_mode_set("spin-session", "plan")
    try:
        out, calls, _ = _scripted_run(scripted)
    finally:
        fb.plan_mode_set("spin-session", "execute")
    check("a refused write cannot spin: the loop guard still stops the run",
          "Stopped a loop" in out, out[:200])
    check("...and it stops before the scripted budget instead of using all of it",
          calls <= 6, f"model calls used: {calls}")
    check("...and the run never claims a change that did not happen",
          "no read-back or re-check" not in out, out[-240:])
    check("...and the file really was not written", not w.exists(), str(w))


def test_a_single_repeat_does_not_trip_the_hard_stop():
    """Two identical calls then real progress must NOT be treated as a spin."""
    probe = TMP / "spin_probe2.txt"
    probe.write_text("constant output\n", encoding="utf-8")
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "1", "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": str(probe)})}}]}
    out, calls, _ = _scripted_run([dict(call), dict(call),
                                   {"role": "assistant",
                                    "content": "Done: read it twice, all good."}])
    check("spin: two repeats are allowed", "Stopped a loop" not in out,
          out[:160])
    check("spin: the run finished normally", "read it twice" in out, out[:160])
    check("spin: no extra model calls", calls == 3, calls)


def test_an_exact_duplicate_call_is_refused_not_re_executed():
    """The real complaint: a loop should not RUN again. Six identical shell
    calls must execute twice, and the model must be handed the cached result
    with a hard refusal instead of a third real run (which for a mutating
    command is also a safety problem)."""
    counter = TMP / "dedupe_counter.txt"
    if counter.exists():
        counter.unlink()
    cmd = shell_append(counter)
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "1", "function": {
                "name": "shell",
                "arguments": json.dumps({"command": cmd})}}]}
    fb.CONFIG["agent"]["loop_dedupe_after"] = 2
    fb.CONFIG["agent"]["loop_stop_repeats"] = 6
    fb.CONFIG["agent"]["max_steps"] = 100
    fb.CONFIG["agent"]["max_minutes"] = 30
    # Six identical attempts are scripted; the run uses FOUR. Attempts 1-2 execute, 3 and 4
    # are refused, and the second refusal ends the run (see
    # test_a_refusal_that_comes_back_ends_the_run), so the report is read from the reply that
    # follows the calls. What this pins is unchanged: the loop never RUNS a third time.
    scripted = ([copy.deepcopy(call) for _ in range(4)]
                + [{"role": "assistant", "content": "Done: nothing further."}]
                + [copy.deepcopy(call) for _ in range(2)])
    out, calls, payloads = _scripted_run(scripted)
    ticks = (counter.read_text(encoding="utf-8").count("tick")
             if counter.exists() else 0)
    check("duplicate: the command really ran only twice", ticks == 2, ticks)
    transcript = json.dumps(payloads[-1] if payloads else [])
    check("duplicate: the model was told it was not re-executed",
          "NOT RE-EXECUTED" in transcript, transcript[:200])
    check("duplicate: the cached result came back with it",
          "tick" in transcript, "cached output missing")
    check("duplicate: the harness ends the spin itself, not the script",
          calls == 5, f"model calls used: {calls}")
    check("duplicate: the forced report is still delivered",
          "Done: nothing further" in out, out[:300])


def test_a_reformatted_identical_call_is_still_the_same_call():
    """The refusal has to key on the CANONICAL signature, not on the raw string the model
    happened to emit.

    times inside one chat turn - three tool results with one identical output digest and one
    byte length - while the loop guard counted it and the refusal that should have stopped
    the third run never fired. The model had re-emitted identical arguments with different
    formatting, and the refusal's lookup read that as a different call; the write side had
    already been moved to _call_sig(). Every scripted reply in the old suite used one
    identical json.dumps(), which is why the case could not be seen from here.
    """
    counter = TMP / "dedupe_reformat.txt"
    if counter.exists():
        counter.unlink()
    cmd = shell_append(counter)
    spellings = [json.dumps({"command": cmd}),
                 json.dumps({"command": cmd}, separators=(",", ":")),
                 '{"command":' + json.dumps(cmd) + '}',
                 json.dumps({"command": cmd}, indent=1)]

    def call(cid, raw):
        return {"role": "assistant", "content": "",
                "tool_calls": [{"id": cid, "function": {"name": "shell",
                                                        "arguments": raw}}]}

    fb.CONFIG["agent"]["loop_dedupe_after"] = 2
    fb.CONFIG["agent"]["loop_stop_repeats"] = 6
    fb.CONFIG["agent"]["max_steps"] = 100
    fb.CONFIG["agent"]["max_minutes"] = 30
    scripted = [call(str(i), s) for i, s in enumerate(spellings)]
    scripted.append({"role": "assistant", "content": "Done: the counter says two."})
    out, calls, payloads = _scripted_run(scripted)
    ticks = (counter.read_text(encoding="utf-8").count("tick")
             if counter.exists() else 0)
    check("reformatted: the command ran twice, not four times", ticks == 2, ticks)
    transcript = json.dumps(payloads[-1] if payloads else [])
    check("reformatted: the cheaper spellings get the cached refusal",
          "NOT RE-EXECUTED" in transcript, transcript[:200])


def test_a_refusal_that_comes_back_ends_the_run():
    """One refusal is the guard working as designed. The model issuing the same refused call
    AGAIN is a spin, and the operator should not have to read another card for it.

    guard counted them, and the run ended on a promise of future work instead of a report.
    The hard stop needed `loop_stop_repeats` attempts with the SAME OUTPUT, which a refused
    call never has - it returns the refusal text - so the ladder could not see this shape.
    """
    counter = TMP / "dedupe_refusal_spin.txt"
    if counter.exists():
        counter.unlink()
    cmd = shell_append(counter)
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "1", "function": {
                "name": "shell", "arguments": json.dumps({"command": cmd})}}]}
    fb.CONFIG["agent"]["loop_dedupe_after"] = 2
    fb.CONFIG["agent"]["loop_stop_repeats"] = 6     # the old ladder's threshold
    fb.CONFIG["agent"]["max_steps"] = 100
    fb.CONFIG["agent"]["max_minutes"] = 30
    # FOUR attempts and then the report: attempts 1-2 execute, 3 and 4 come back refused,
    # and the run stops itself on the second refusal, so the NEXT model call is the forced
    # final report. The script has to put the report exactly there.
    scripted = ([copy.deepcopy(call) for _ in range(4)]
                + [{"role": "assistant",
                    "content": "Report: the counter holds two ticks."}])
    out, calls, _ = _scripted_run(scripted)
    ticks = (counter.read_text(encoding="utf-8").count("tick")
             if counter.exists() else 0)
    check("refusal spin: the run stops itself", "Stopped a loop" in out, out[:160])
    check("refusal spin: well before the 6-repeat threshold", calls <= 5, calls)
    check("refusal spin: the command still ran only twice", ticks == 2, ticks)
    check("refusal spin: the forced report is delivered",
          "counter holds two ticks" in out, out[:220])


def test_a_re_read_after_elision_is_served_not_refused():
    """The elision is what makes a repeat legitimate: the model asking again is asking for
    something it can no longer SEE.

    (`read_file spill#3`) whose result compaction had dropped, got refused with 4000 chars
    of it, asked once more, and the loop guard force-stopped the run - "loop detected
    almost every turn". A dropped call is remembered, and its next repeat is served (the
    entry is consumed: one elision buys one re-run).
    """
    sig = fb._call_sig("read_file", json.dumps({"path": "spill#3"}))
    fb._remember_elided("elide-sess", sig)
    check("an elided call is remembered", fb._elided_note("elide-sess", sig) is True)
    check("...and only once - the next repeat is a normal duplicate again",
          fb._elided_note("elide-sess", sig) is False)
    check("...and another session is not affected",
          fb._elided_note("other-sess", sig) is False)
    # A reset session must not keep the entry: the map is bounded per session, but the sessions
    # themselves were never dropped, and delegate_task resets one per delegation
    # (A-2026-10-07-81).
    fb.AGENT.reset("elide-sess")
    check("...and a reset session holds none at all",
          "elide-sess" not in fb._ELIDED_CALLS, sorted(fb._ELIDED_CALLS))
    # The wiring, not just the helper: a dropped exchange records the calls it carried.
    msgs = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "first order"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "1", "function": {"name": "read_file",
                                     "arguments": json.dumps({"path": "spill#3"})}}]},
        {"role": "tool", "tool_call_id": "1", "content": "the dropped result"},
        {"role": "user", "content": "second order"},
        {"role": "assistant", "content": "answer"},
    ]
    fb.AGENT._drop_oldest_block(msgs, fb.ELISION_MARKERS[0], "wire-sess")
    check("...and _drop_oldest_block records what it dropped",
          fb._elided_note("wire-sess", sig) is True, msgs[:3])
    check("idempotent tools are the ones exempt from the spin stop",
          {"read_file", "search_files", "search_sessions", "list_tools"}
          <= set(fb._IDEMPOTENT_TOOLS), sorted(fb._IDEMPOTENT_TOOLS))


def test_a_refused_read_only_repeat_does_not_end_the_run():
    """A refused repeat of a READ cannot damage anything, and the model may legitimately
    need it again. The refusal and the nudge stay; the forced final report does not - that
    is reserved for repeats of things that ACT (measured 2026-10-03: runs stopped "almost
    every turn" because a re-issued read was treated as a spin).
    """
    target = TMP / "read_once.txt"
    target.write_text("the one fact\n", encoding="utf-8")
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "1", "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": str(target)})}}]}
    fb.CONFIG["agent"]["loop_dedupe_after"] = 2
    fb.CONFIG["agent"]["loop_stop_repeats"] = 6
    fb.CONFIG["agent"]["max_steps"] = 100
    fb.CONFIG["agent"]["max_minutes"] = 30
    scripted = ([copy.deepcopy(call) for _ in range(4)]
                + [{"role": "assistant", "content": "Report: the file says one fact."}])
    out, calls, payloads = _scripted_run(scripted)
    check("a re-issued read does not force-stop the run",
          "Stopped a loop" not in out, out[:200])
    check("...the model gets its report in, on its own call", calls >= 4, calls)
    transcript = json.dumps(payloads[-1] if payloads else [])
    check("...and the refusal text still told it the result was already in hand",
          "NOT RE-EXECUTED" in transcript or "already ran" in transcript, transcript[:200])


def test_a_question_is_not_a_routine_and_a_new_order_is_not_a_continuation():
    """Two measured leaks on the shared cli session (2026-10-03):

    - a test question ("what is the date today?") was counted by the order census, so
      eight runs later the harness offered to MINT A TOOL for it - "the harness's
      repetition nag" - and the model answered about that instead of the date;
    - a brand-new question opened with the unfinished-run note, so the model answered
      about the previous run's ledger.

    A question is answered and forgotten; only WORK is worth tooling. And only an order
    that looks like a continuation gets the previous run's context.
    """
    _saved_op = fb._is_operator_text
    _saved_census = getattr(fb, "_CENSUS_FORCE", False)
    fb._is_operator_text = lambda t: True      # this test grades the question/continuation
    fb._CENSUS_FORCE = True                    # ...not the census switch
    try:
        check("a question is not an order for the census",
              fb.order_census_note("ramble-sess", "what is the date today?") is None
              and fb.order_census_note("ramble-sess", "What is the date today") is None
              and fb.order_census_note("ramble-sess", "list the ports") is None,
              "a lookup counted as a routine")
        check("...while real work still is",
              isinstance(fb.order_census_note("ramble-sess",
                                              "rebuild the search index and restart"), dict),
              "an order was not counted")
    finally:
        fb._is_operator_text = _saved_op
        fb._CENSUS_FORCE = _saved_census
    check("a new question is not a continuation",
          not fb.continuation_like("what is the date today?"),
          fb.continuation_like("what is the date today?"))
    check("...and a real continuation is",
          fb.continuation_like("continue with the task")
          and fb.continuation_like("please finish it")
          and fb.continuation_like("carry on where you left off"),
          "a continuation was not recognised")


def test_duplicate_refusal_can_be_switched_off():
    fb.CONFIG["agent"]["loop_dedupe_after"] = 0
    counter = TMP / "dedupe_off.txt"
    if counter.exists():
        counter.unlink()
    cmd = shell_append(counter)
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "1", "function": {
                "name": "shell",
                "arguments": json.dumps({"command": cmd})}}]}
    fb.CONFIG["agent"]["loop_stop_repeats"] = 6
    fb.CONFIG["agent"]["max_steps"] = 100
    out, calls, _ = _scripted_run([dict(call) for _ in range(5)]
                                  + [{"role": "assistant", "content": "Done."}])
    ticks = (counter.read_text(encoding="utf-8").count("tick")
             if counter.exists() else 0)
    check("dedupe off: every call executes again", ticks == 5, ticks)


def test_the_payload_echoes_the_assistant_tool_call_turn():
    """Parity: the turn that requested the tools must be in the payload,
    with ids matching the tool results. Without it the model cannot see that it
    already ran the call — half of the re-running loop."""
    probe = TMP / "parity_probe.txt"
    probe.write_text("constant contents\n", encoding="utf-8")
    call = {"role": "assistant", "content": "Reading the probe.",
            "tool_calls": [{"id": "call_abc", "type": "function", "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": str(probe)})}}]}
    out, calls, payloads = _scripted_run([dict(call),
                                          {"role": "assistant",
                                           "content": "Done: read it."}])
    second = payloads[1] if len(payloads) > 1 else []
    asst = [m for m in second
            if m.get("role") == "assistant" and m.get("tool_calls")]
    tools = [m for m in second if m.get("role") == "tool"]
    check("parity: the assistant tool-call turn is in the payload", bool(asst),
          [m.get("role") for m in second])
    check("parity: its narration is kept too",
          bool(asst) and "Reading the probe" in (asst[0].get("content") or ""),
          asst[0].get("content") if asst else None)
    check("parity: tool_call_id matches the assistant turn's call id",
          bool(asst) and bool(tools)
          and tools[0].get("tool_call_id") == asst[0]["tool_calls"][0].get("id"),
          (tools[0].get("tool_call_id") if tools else None,
           asst[0]["tool_calls"][0].get("id") if asst else None))
    # Exactly one, and no repeated call id: this used to be TWO assistant turns
    # carrying the same call (dump-verified 2026-09-10), because the echo
    # appended after the raw reply was already there. A duplicated assistant
    # turn is the shape that teaches a model to repeat itself, so the count is
    # the assertion that matters here.
    check("parity: the assistant turn appears exactly once", len(asst) == 1,
          f"{len(asst)} assistant tool-call turns")
    ids = [tc.get("id") for m in asst for tc in (m.get("tool_calls") or [])]
    check("parity: no tool-call id is duplicated", len(ids) == len(set(ids)), ids)
    check("parity: one tool result per call", len(tools) == len(set(ids)),
          f"{len(tools)} results for {len(ids)} calls")


def test_an_id_less_tool_call_gets_one_matching_id_everywhere():
    """llama.cpp can return calls without ids; the id we synthesise has to be the
    same one the tool result carries, or the pair is broken."""
    probe = TMP / "parity_probe2.txt"
    probe.write_text("x\n", encoding="utf-8")
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"type": "function", "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": str(probe)})}}]}
    out, calls, payloads = _scripted_run([dict(call),
                                          {"role": "assistant", "content": "Done."}])
    second = payloads[1] if len(payloads) > 1 else []
    asst = [m for m in second if m.get("tool_calls")]
    tools = [m for m in second if m.get("role") == "tool"]
    check("parity: a missing id is filled in",
          bool(asst) and asst[0]["tool_calls"][0].get("id"),
          asst[0]["tool_calls"] if asst else None)
    check("parity: and the tool result uses the same id",
          bool(asst) and bool(tools)
          and tools[0].get("tool_call_id") == asst[0]["tool_calls"][0]["id"],
          tools[0].get("tool_call_id") if tools else None)


def test_no_run_ever_sends_sampling_parameters():
    """Run-level proof of the standing rule, not just a helper test: whatever
    config.json says, the bodies that actually go to the endpoint carry no
    temp/top_p/top_k/min_p. (Superseded an earlier test that asserted the
    opposite — 'sampling is sent explicitly, not inherited' — which is the
    policy that produced the stale 0.6.)"""
    probe = TMP / "sampling_probe.txt"
    probe.write_text("x\n", encoding="utf-8")
    saved = dict(fb.CONFIG["llm"])
    try:
        # a stray, deliberately wrong pin in config
        fb.CONFIG["llm"]["temperature"] = 0.6
        fb.CONFIG["llm"]["sampling"] = {"top_p": 0.95, "top_k": 20, "min_p": 0.0}
        call = {"role": "assistant", "content": "Reading.",
                "tool_calls": [{"id": "c1", "type": "function", "function": {
                    "name": "read_file",
                    "arguments": json.dumps({"path": str(probe)})}}]}
        out, calls, payloads = _scripted_run([dict(call),
                                              {"role": "assistant", "content": "ok"}])
        offenders = [sorted(k for k in pl if k in
                            ("temperature", "top_p", "top_k", "min_p",
                             "repeat_penalty", "presence_penalty",
                             "frequency_penalty"))
                     for pl in payloads]
        check("sampling: no call in a run carries sampling keys",
              all(not o for o in offenders), offenders)
        check("sampling: the run still worked", calls >= 1 and "ok" in out, out[:80])
    finally:
        fb.CONFIG["llm"].clear()
        fb.CONFIG["llm"].update(saved)


def test_the_first_repeat_is_labelled_and_warned_about():
    """Refusal is the backstop; the goal is that the model never re-issues the
    call. So the second execution must already be labelled in the tool output it
    reads, and it must get a user-role nudge (waiting for the third wasted two
    executions, which may mutate the box)."""
    probe = TMP / "labelled_probe.txt"
    probe.write_text("constant\n", encoding="utf-8")
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "1", "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": str(probe)})}}]}
    fb.CONFIG["agent"]["loop_dedupe_after"] = 4      # allow the repeat through
    fb.CONFIG["agent"]["loop_stop_repeats"] = 6
    fb.CONFIG["agent"]["max_steps"] = 100
    out, calls, payloads = _scripted_run([dict(call), dict(call),
                                          {"role": "assistant",
                                           "content": "Done: used it."}])
    final = json.dumps(payloads[-1])
    check("labelled: the repeat is marked in the tool output",
          "[HARNESS:" in final and "already ran" in final, final[:200])
    check("labelled: it says which execution this was", "execution #2" in final,
          "no execution number")
    check("labelled: a user-role nudge fires on the first repeat",
          "you have now made this exact" in final
          and "2 times" in final, "no nudge at 2 repeats")


def test_a_command_whose_output_changes_is_never_refused():
    """Polling is real work: identical args with a DIFFERENT result must run
    every time."""
    counter = TMP / "poll_counter.txt"
    if counter.exists():
        counter.unlink()
    # each run appends a line and prints how many lines exist -> output grows
    cmd = shell_append_and_count(counter)
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "1", "function": {
                "name": "shell",
                "arguments": json.dumps({"command": cmd})}}]}
    fb.CONFIG["agent"]["loop_dedupe_after"] = 2
    fb.CONFIG["agent"]["loop_stop_repeats"] = 6
    fb.CONFIG["agent"]["max_steps"] = 100
    out, calls, _ = _scripted_run([dict(call) for _ in range(4)]
                                  + [{"role": "assistant", "content": "Done."}])
    runs = (counter.read_text(encoding="utf-8").count("x")
            if counter.exists() else 0)
    check("polling: a changing result is never refused", runs == 4, runs)
    check("polling: no loop stop for real polling",
          "Stopped a loop" not in out, out[:120])


def test_a_refused_mutation_is_not_reported_as_a_change():
    """A refused call never ran. Counting it as a mutation would tell the
    operator a change happened that did not."""
    marker = TMP / "mutation_marker.txt"
    if marker.exists():
        marker.unlink()
    cmd = shell_create(marker)
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "1", "function": {
                "name": "shell",
                "arguments": json.dumps({"command": cmd})}}]}
    fb.CONFIG["agent"]["loop_dedupe_after"] = 1     # refuse from the 2nd on
    fb.CONFIG["agent"]["loop_stop_repeats"] = 6
    fb.CONFIG["agent"]["max_steps"] = 100
    out, calls, _ = _scripted_run([dict(call) for _ in range(3)]
                                  + [{"role": "assistant",
                                      "content": "Report: done."}])
    check("refused mutation: executed once", marker.exists(), "never ran")
    check("refused mutation: not claimed as a change",
          "evidence check" not in out and "unverified" not in out.lower(),
          out[:200])


def test_the_execution_counter_does_not_leak_between_runs():
    """A fresh run must be able to run the same command again — the cache is
    per-run, not per-process."""
    probe = TMP / "fresh_probe.txt"
    probe.write_text("constant\n", encoding="utf-8")
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "1", "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": str(probe)})}}]}
    fb.CONFIG["agent"]["loop_dedupe_after"] = 2
    fb.CONFIG["agent"]["loop_stop_repeats"] = 6
    fb.CONFIG["agent"]["max_steps"] = 100
    first = _scripted_run([dict(call), dict(call),
                           {"role": "assistant", "content": "One."}])
    second = _scripted_run([dict(call), dict(call),
                            {"role": "assistant", "content": "Two."}])
    check("per-run: first run answered", "One." in first[0], first[0][:120])
    check("per-run: second run answered too", "Two." in second[0],
          second[0][:120])
    check("per-run: the second run was not refused",
          "Stopped a loop" not in second[0], second[0][:120])


def test_interleaved_repeats_are_still_counted_per_command():
    """A/B/A/B: each command may run twice, and the third attempt at either is
    refused — interleaving must not reset the count."""
    probe = TMP / "interleave_a.txt"
    probe.write_text("A\n", encoding="utf-8")
    probe2 = TMP / "interleave_b.txt"
    probe2.write_text("B\n", encoding="utf-8")
    a = {"role": "assistant", "content": "",
         "tool_calls": [{"id": "1", "function": {
             "name": "read_file", "arguments": json.dumps({"path": str(probe)})}}]}
    b = {"role": "assistant", "content": "",
         "tool_calls": [{"id": "2", "function": {
             "name": "read_file",
             "arguments": json.dumps({"path": str(probe2)})}}]}
    fb.CONFIG["agent"]["loop_dedupe_after"] = 2
    fb.CONFIG["agent"]["loop_stop_repeats"] = 8
    fb.CONFIG["agent"]["max_steps"] = 100
    out, calls, payloads = _scripted_run([a, b, a, b, a,
                                          {"role": "assistant",
                                           "content": "Done."}])
    check("interleaved: run finished", "Done." in out, out[:120])
    check("interleaved: the 5th call (A again) was refused",
          "NOT RE-EXECUTED" in json.dumps(payloads[-1]),
          "no refusal in the transcript")


def test_the_system_prompt_describes_the_repeat_guard_that_exists():
    """The prompt must match the guard's real behaviour. The old wording said "never
    re-issue a call" and told the model to invent a different command - but after a
    real change, re-running the SAME command is the only thing that proves anything,
    and it does execute (2026-09-12: Windows fixed a tool, got its own pre-edit
    output back, and explained it away as the harness caching)."""
    sp = fb.build_system_prompt()
    check("prompt: the guard applies only while nothing has changed",
          "refuses a repeat only while nothing has changed" in sp, "rule missing")
    check("prompt: a change is stated to clear it",
          "any write or edit clears it" in sp, "escape hatch missing")
    check("prompt: what to do after a fix is spelled out",
          "re-run the SAME command that showed the problem" in sp, "guidance missing")
    check("prompt: it explains the harness label",
          "HARNESS" in sp and "execution #N" in sp, "label not explained")


def test_the_system_prompt_forbids_dismissing_a_request():
    """    'nothing actionable ... channel noise' instead of answering."""
    sp = fb.build_system_prompt()
    check("prompt: dismissing a message as noise is forbidden",
          "noise" in sp and "nothing actionable" in sp, "rule missing")
    check("prompt: it must answer with what the tools returned",
          "must contain what they returned" in sp, "data rule missing")


def test_eval_sampling_pin_is_the_one_door():
    """The eval rig's pin (TINYCMDR_EVAL_SAMPLING) is the ONE door that can put a
    sampling set on a request - config never can - and it is whitelisted and
    fail-safe: only SAMPLING_KEYS ride, and a malformed value is ignored, never fatal.
    (The comparability claim it serves: without a pin, two arms of one build differed
    by 36% of steps.)"""
    saved = os.environ.pop("TINYCMDR_EVAL_SAMPLING", None)
    try:
        body = fb.apply_sampling({"model": "main", "tools": []})
        check("pin: with no env, nothing rides (the standing rule holds)",
              not any(k in body for k in ("temperature", "top_p", "top_k")), sorted(body))
        os.environ["TINYCMDR_EVAL_SAMPLING"] = json.dumps(
            {"temperature": 0.0, "top_p": 1.0, "top_k": 0, "nonsense": 7})
        body = fb.apply_sampling({"model": "main", "temperature": 9.9, "messages": []})
        check("pin: the declared set rides, whitelisted, and beats the payload",
              body.get("temperature") == 0.0 and body.get("top_p") == 1.0
              and body.get("top_k") == 0 and "nonsense" not in body, sorted(body))
        s = fb.sampling_summary()
        check("pin: /status announces the pin instead of 'inherited'",
              s.startswith("PINNED by TINYCMDR_EVAL_SAMPLING") and "temperature 0" in s, s)
        os.environ["TINYCMDR_EVAL_SAMPLING"] = "{not json"
        check("pin: a malformed value is ignored, never fatal",
              not any(k in fb.apply_sampling({}) for k in ("temperature", "top_p")),
              fb.sampling_summary())
    finally:
        os.environ.pop("TINYCMDR_EVAL_SAMPLING", None)
        if saved is not None:
            os.environ["TINYCMDR_EVAL_SAMPLING"] = saved


def test_visible_metrics_for_duplicates_and_sampling():
    """The operator should be able to see the anti-loop machinery working, and
    see which sampling is actually in force."""
    base = {"calls": 2, "prompt": 1000, "completion": 100, "llm_secs": 10.0,
            "peak_prompt": 600}
    plain = fb.fmt_usage(dict(base))
    check("usage line: silent when nothing was blocked",
          "duplicate" not in plain, plain)
    blocked = fb.fmt_usage({**base, "duplicates_blocked": 3})
    check("usage line: reports blocked duplicates", "3 duplicate call(s) blocked"
          in blocked, blocked)
    allowed = fb.fmt_usage({**base, "duplicates_labelled": 1})
    check("usage line: reports an allowed repeat", "1 repeat(s) allowed" in allowed,
          allowed)

    # ...and the retry counter means "attempts whose output was THROWN AWAY" - the footer's
    # own comment says what it is for. A `clamped` answer was KEPT (the server cut it short;
    # what it produced IS the answer) and a `window` attempt WAS thrown away and re-asked, and
    # the counter had both backwards: it inflated the first and missed the second (run 25,
    # A-2026-10-07-77).
    _u = {}
    for _outcome in ("retry", "error", "abandoned", "fatal", "window",
                     "clamped", "clamped"):
        fb._record_attempt(_u, "http://127.0.0.1:9/v1", _outcome, "x", 0.1)
    check("the retry counter counts what was discarded, and window is one of them",
          _u.get("retries") == 5 and _u.get("clamped") == 2, (_u.get("retries"),
                                                             _u.get("clamped")))
    _line = fb.fmt_usage({**base, "retries": _u["retries"], "clamped": _u["clamped"]})
    check("...and a clamped answer gets its own words in the footer",
          "5 retried/abandoned" in _line and "2 answer(s) clamped by the server" in _line,
          _line)

def test_sampling_is_always_inherited_never_sent():
    """Standing rule: tinycmdr never defines sampling parameters. It may be
    pointed at a cloud provider or a different local model at any time, and a
    pinned temp/top_p/top_k would then override that endpoint's own stack. This
    box already carried a stale temperature 0.6 for weeks that way. So the rule
    is made mechanical, not conventional: the request can never carry these
    keys, even if someone puts values back in config.json."""
    import json as _json

    # the config this suite runs with: the install's own when there is one,
    # otherwise the staged fixture (a fresh unpack has no config.json yet)
    _real = BASE / "config.json"
    shipped = _json.loads((_real if _real.exists() else FIXTURE_CFG)
                          .read_text(encoding="utf-8-sig"))
    check("config: config.json defines no sampling keys at all",
          "temperature" not in shipped["llm"]
          and not (shipped["llm"].get("sampling") or {}),
          {k: v for k, v in shipped["llm"].items() if k in
           ("temperature", "sampling")})
    # the code's own defaults counted too: that is where the unexplained 0.6
    # lived, applied whenever config.json did not override it
    check("config: the loaded config has no sampling keys either",
          "temperature" not in fb.CONFIG["llm"]
          and not (fb.CONFIG["llm"].get("sampling") or {}),
          {k: v for k, v in fb.CONFIG["llm"].items() if k in
           ("temperature", "sampling")})

    saved = dict(fb.CONFIG["llm"])
    saved_props = dict(fb._PROPS_CACHE)
    try:
        # a clean config sends nothing
        fb.CONFIG["llm"].pop("temperature", None)
        fb.CONFIG["llm"].pop("sampling", None)
        body = fb.apply_sampling({"model": "main", "messages": []})
        check("request: no sampling keys are sent",
              not any(k in body for k in ("temperature", "top_k", "top_p", "min_p")),
              sorted(body))

        # strays in config are ignored AND reported, not silently applied
        fb.CONFIG["llm"]["temperature"] = 0.6
        fb.CONFIG["llm"]["sampling"] = {"top_k": 20, "min_p": 0.05}
        body = fb.apply_sampling({"model": "main"})
        check("request: a stray config value is still not sent",
              not any(k in body for k in ("temperature", "top_k", "min_p")),
              sorted(body))
        check("config: strays are detected",
              fb.strays_in_config() == ["min_p", "temperature", "top_k"],
              fb.strays_in_config())

        # even a payload that already carries them gets cleaned
        dirty = fb.apply_sampling({"model": "main", "temperature": 0.2,
                                   "top_p": 0.1, "tools": []})
        check("request: keys already on the payload are stripped",
              "temperature" not in dirty and "top_p" not in dirty
              and "tools" in dirty, sorted(dirty))

        # the summary reports the endpoint's values and flags the strays
        fb._PROPS_CACHE.update(at=time.time(), data={
            "temperature": 1.0, "top_p": 0.949999988079071, "top_k": 20,
            "min_p": 0.05})
        s = fb.sampling_summary()
        check("status: says inherited and shows the endpoint's real values",
              "inherited from the server" in s and "temp 1.0" in s
              and "top_k 20" in s, s)
        check("status: float noise is rounded", "0.95" in s and "0.949999" not in s, s)
        check("status: stray config is called out as ignored",
              "IGNORED config" in s and "temperature" in s, s)

        # unreachable endpoint must not invent numbers
        fb.CONFIG["llm"].pop("temperature", None)
        fb.CONFIG["llm"].pop("sampling", None)
        fb._PROPS_CACHE.update(at=0.0, data={})
        orig = fb.requests.get
        fb.requests.get = lambda *a, **k: (_ for _ in ()).throw(OSError("down"))
        try:
            s = fb.sampling_summary()
        finally:
            fb.requests.get = orig
        check("status: still says inherited when /props is unreachable",
              s == "inherited from the server", s)
    finally:
        fb.CONFIG["llm"].clear()
        fb.CONFIG["llm"].update(saved)
        fb._PROPS_CACHE.clear()
        fb._PROPS_CACHE.update(saved_props)


def test_props_parsing_matches_the_live_shape():
    """Pinned against a real /props payload from the LAN model box:8081."""
    live = {"default_generation_settings": {"params": {
        "temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.05,
        "repeat_penalty": 1.0, "seed": -1, "n_predict": -1}},
        "total_slots": 2, "n_ctx": 262144}
    got = fb.parse_props(live)
    check("props: the four sampling keys are read",
          got == {"temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.05}, got)
    check("props: junk does not raise",
          fb.parse_props({}) == {} and fb.parse_props(None) == {}, "junk")


def test_status_has_one_implementation():
    """The Mattermost handler and the web UI each had their own /status and had
    drifted (the web one silently lacked sampling and notes). One renderer, and both
    callers - the Mattermost handler and the web lane's `/status` - must go through it:
    a new second copy is exactly how this drifted the first time."""
    src = (SRC).read_text(encoding="utf-8", errors="replace")
    check("status: the shared renderer exists", "def status_text(" in src)
    check("status: the Mattermost handler uses it",
          "status_text(session_key, paused=self.paused)" in src,
          "mattermost not unified")
    check("status: the web lane uses the same renderer",
          'return ("reply", status_text(key))' in src,
          "web /status has its own copy again")
    check("status: no second copy of the fields",
          src.count("notes.md: {notes_kb:.1f} KB") == 1,
          "duplicate renderer left behind")
    reply = fb.status_text("sx")
    check("status: sampling is reported", "sampling:" in reply, reply[:200])
    check("status: the budget is reported", "tokens in context" in reply,
          reply[:200])
    check("status: the guardrails are visible", "limits:" in reply
          and "loop-stop" in reply, reply[:300])


def test_payload_dump_is_off_unless_configured(tmp=None):
    """The dump hook is the only way to see what the model was actually shown, so
    it must work when enabled — and must stay out of the way when it is not."""
    import json as _json
    import pathlib
    import tempfile

    saved = dict(fb.CONFIG["agent"])
    try:
        fb.CONFIG["agent"]["debug_dump_dir"] = ""
        before = set(pathlib.Path(tempfile.gettempdir()).glob("fb-dump-*"))
        fb.dump_payload({"model": "main", "messages": []}, "mm-test")
        after = set(pathlib.Path(tempfile.gettempdir()).glob("fb-dump-*"))
        check("dump: nothing written when disabled", before == after, "wrote anyway")

        d = pathlib.Path(tempfile.mkdtemp(prefix="fb-dump-"))
        atexit.register(lambda: shutil.rmtree(d, ignore_errors=True))
        fb.CONFIG["agent"]["debug_dump_dir"] = str(d)
        fb.dump_payload({"model": "main", "messages": [{"role": "user",
                                                        "content": "hi"}]},
                        "mm-test:chan")
        files = list(d.glob("*.json"))
        check("dump: payload written when enabled", len(files) == 1, files)
        if files:
            body = _json.loads(files[0].read_text(encoding="utf-8"))
            check("dump: contents round-trip", body["messages"][0]["content"] == "hi",
                  body)
            check("dump: session key is filename-safe", ":" not in files[0].name,
                  files[0].name)
            # BUG-26: the dump is where secrets can land, so its files and any directory
            # it creates must not be group/other-readable.
            if os.name != "nt":
                _mode = files[0].stat().st_mode & 0o777
                check("dump: a payload file is 0600, not world-readable",
                      _mode == 0o600, oct(_mode))
        _sub = d / "sub"
        fb.CONFIG["agent"]["debug_dump_dir"] = str(_sub)
        fb.dump_payload({"model": "main"}, "mm-test")
        if os.name != "nt":
            _dmode = _sub.stat().st_mode & 0o777
            check("dump: a directory it creates is 0700",
                  _dmode == 0o700, oct(_dmode))
        # a bad path must not take the run down with it. The path is a FILE used as a
        # directory (ENOTDIR everywhere) rather than r"Z:\nope\<bad>|path": on POSIX that
        # is a RELATIVE name, so the dump created `Z:\nope\<bad>|path/` inside the checkout
        #  and the check passed for the
        # wrong reason - the write succeeded.
        blocker = pathlib.Path(tempfile.mkdtemp(prefix="fb-dump-blocker-"))
        atexit.register(lambda: shutil.rmtree(blocker, ignore_errors=True))
        not_a_dir = blocker / "a-file"
        not_a_dir.write_text("not a directory\n", encoding="utf-8")
        fb.CONFIG["agent"]["debug_dump_dir"] = str(not_a_dir / "<bad>|path")
        try:
            fb.dump_payload({"model": "main"}, "mm-test")
            check("dump: bad path is swallowed", True)
        except Exception as exc:
            check("dump: bad path is swallowed", False, repr(exc))
        for f in d.glob("*"):
            if f.is_dir():
                shutil.rmtree(f, ignore_errors=True)
            else:
                f.unlink()
        d.rmdir()
    finally:
        fb.CONFIG["agent"].clear()
        fb.CONFIG["agent"].update(saved)


def test_the_state_block_never_lands_on_the_operator_request():
    """Live failure 2026-09-10: the volatile state block was appended AFTER the
    operator's message, so the last thing the model saw was 4.8k chars of live
    state — and it answered that ("Nothing new to chase — the refreshed state
    just confirms everything I've reported still holds") instead of the question.
    The block belongs before the request; the request must stay last."""
    def payload(msgs, state=True):
        return fb.AGENT._payload([dict(m) for m in msgs], state=state)

    # the block's content is irrelevant here, only its position is: stub it so
    # the test does not depend on notes.md existing on this box
    orig = fb.volatile_context
    _stub_n = [0]

    def _stub_state(*a, **k):
        # volatile ON PURPOSE: a stub that returns the same bytes every call would
        # hide exactly the bug this test now guards (a block that moves the whole
        # prompt each turn)
        _stub_n[0] += 1
        return fb._STATE_MARKER + f"notes: stub {_stub_n[0]}\nstate: stub"

    fb.volatile_context = _stub_state

    msgs = [{"role": "system", "content": "sys"},
            {"role": "user", "content": "first ask"},
            {"role": "assistant", "content": "first answer"},
            {"role": "user", "content": "List the Docker containers. Read-only."}]
    out = payload(msgs)
    check("payload: the operator request is still last",
          out[-1]["content"] == "List the Docker containers. Read-only.",
          [m["role"] + ":" + str(m["content"])[:40] for m in out])
    idx = [i for i, m in enumerate(out) if fb._STATE_PREFIX in str(m["content"])]
    check("payload: the state block is present exactly once", len(idx) == 1, idx)
    check("payload: it sits before the request", idx and idx[0] == len(out) - 2,
          f"state at {idx}, request at {len(out) - 1}")
    check("payload: it is a user message", out[idx[0]]["role"] == "user")

    # mid-run (tool rounds appended) the block must TRAIL: the model is answering
    # the task, not the block, and a payload that does not extend the previous
    # call's prompt makes the server re-prefill the whole conversation every round.
    # Measured 2026-09-18 with the block before the last user message: a mid-run
    # prompt grew 57k -> 67k tokens while the reusable prefix stayed pinned at the
    # system prompt (6,993 of 67k, 11% reused) = 193-219 s of prefill per call, and
    # that is the wall clock a long job died on.
    def tool_round(n):
        return [{"role": "assistant", "content": None,
                 "tool_calls": [{"id": n, "type": "function",
                                 "function": {"name": "shell", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": n, "content": "out " + n}]

    mid = msgs + tool_round("1")
    out2 = payload(mid)
    check("payload: mid-run the block trails the tool result",
          fb._STATE_PREFIX in str(out2[-1]["content"])
          and fb._STATE_PREFIX not in str(out2[-2]["content"]),
          [m["role"] for m in out2])
    check("payload: no duplicate block on repeated calls",
          len([m for m in out2 if fb._STATE_PREFIX in str(m["content"])]) == 1)
    # the property that buys the cache: the next round's payload carries this round's
    # messages as an exact prefix (the volatile block is last and by design differs,
    # so it is the one message excluded from the comparison)
    out2b = payload(mid + tool_round("2"))
    check("payload: a mid-run payload extends the previous one as a prefix",
          [m["content"] for m in out2b[:len(out2) - 1]]
          == [m["content"] for m in out2[:len(out2) - 1]],
          [str(m["content"])[:30] for m in out2b])

    # the forced wrap-up passes state=False
    out3 = payload(msgs, state=False)
    check("payload: state=False adds nothing",
          not any(fb._STATE_PREFIX in str(m["content"]) for m in out3))

    # if there is no operator turn to sit before, it appends rather than vanishing
    sysonly = [{"role": "system", "content": "sys"}]
    out4 = payload(sysonly)
    check("payload: falls back to appending with no user turn",
          len(out4) == 2 and fb._STATE_PREFIX in out4[-1]["content"], out4)
    fb.volatile_context = orig


def test_an_inline_tool_call_is_executed_not_posted_as_the_answer():
    """Live 2026-09-10: an assistant turn arrived as raw text
    '<tool_call><function=shell>...' — it was posted to chat verbatim and stored
    in history, so the operator saw markup instead of work being done. It must be
    parsed and executed, and the markup must never reach the reply."""
    leaked = ("<tool_call>\n<function=shell>\n<parameter=command>\n"
              "Write-Output inline-parsed-ok\n</parameter>\n</function>\n"
              "</tool_call>")
    out, calls, payloads = _scripted_run([
        {"content": leaked},
        {"content": "Done - the command was executed."},
    ])
    check("inline: the leaked call was parsed, not posted",
          "Done - the command was executed." in out, out[:200])
    check("inline: no raw tool-call markup in the reply",
          "<tool_call>" not in out and "<function=" not in out, out[:200])
    check("inline: the call actually ran", calls >= 1, f"{calls} tool call(s)")
    joined = json.dumps(payloads[-1])
    check("inline: markup is stripped from the stored turn",
          "<function=shell>" not in joined, "markup in history")
    check("inline: the transcript shows a real tool call",
          '"tool_calls"' in joined
          and '"name": "shell"' in joined.replace('\\"', '"'), "no tool_calls")

    # parsing shape, against the exact form the template emitted
    parsed = fb.parse_inline_tool_calls(leaked)
    check("inline: parser finds one call", len(parsed) == 1, parsed)
    check("inline: parser reads the name and argument",
          parsed and parsed[0]["name"] == "shell"
          and parsed[0]["arguments"] == {"command": "Write-Output inline-parsed-ok"},
          parsed)
    check("inline: a JSON body is accepted too",
          fb.parse_inline_tool_calls(
              '<tool_call><function=task>{"action": "list"}</function>'
              '</tool_call>')[0]["arguments"] == {"action": "list"},
          fb.parse_inline_tool_calls(
              '<tool_call><function=task>{"action": "list"}</function>'
              '</tool_call>'))
    check("inline: plain prose is left alone",
          fb.parse_inline_tool_calls("just an answer") == []
          and fb.trailing_inline_tool_calls("just an answer")
          == ([], "just an answer"),
          "prose")

    # ...and a reply that merely QUOTES the markup is answered as written. The
    # unanchored findall used to execute a fenced example and strip it from the
    # shown answer; a block inside a fence, or one followed by words, may not run.
    quoted = ("This is the format the template failed to convert:\n"
              "```\n"
              "<tool_call>\n<function=shell>\n<parameter=command>\n"
              "echo quoted-example\n</parameter>\n</function>\n"
              "</tool_call>\n```\n"
              "I have not run anything.")
    out2, calls2, payloads2 = _scripted_run([{"content": quoted},
                                             {"content": "answered"}])
    _second = payloads2[1] if len(payloads2) > 1 else []
    check("inline: a quoted example never becomes a real call",
          not any(m.get("tool_calls") for m in _second)
          and not any(m.get("role") == "tool" for m in _second),
          [(m.get("role"), bool(m.get("tool_calls"))) for m in _second])
    check("inline: ...the model is nudged to use the interface instead",
          any("did NOT run" in str(m.get("content") or "") for m in _second),
          [str(m.get("content"))[:60] for m in _second])
    _tail = getattr(fb, "trailing_inline_tool_calls", None)
    check("inline: the trailing predicate accepts the bare form",
          callable(_tail) and bool(_tail(leaked)[0]) and _tail(leaked)[1] == ""
          and not _tail(quoted)[0] and not _tail("just an answer")[0], "predicate")

    # The JSON body every non-coder template emits inside <tool_call>. The XML regex
    # alone read it as prose: the raw call was posted and a turn was spent scolding
    # the model instead of running the tool.
    json_leak = ('<tool_call>\n{"name": "shell", "arguments": '
                 '{"command": "Write-Output json-inline-ok"}}\n</tool_call>')
    parsed_json = fb.parse_inline_tool_calls(json_leak)
    check("inline: a JSON <tool_call> body parses too",
          len(parsed_json) == 1 and parsed_json[0]["name"] == "shell"
          and parsed_json[0]["arguments"] == {"command": "Write-Output json-inline-ok"},
          parsed_json)
    check("inline: ...is stripped from the shown answer",
          _tail(json_leak)[1] == "", _tail(json_leak)[1])
    check("inline: ...and counts as the trailing call",
          bool(_tail(json_leak)[0]), json_leak)
    nested = ('<tool_call>{"name": "task", "arguments": '
              '{"steps": [{"a": 1}], "n": 2}}</tool_call>')
    nested_parsed = fb.parse_inline_tool_calls(nested)
    check("inline: nested argument objects survive the parse",
          bool(nested_parsed) and nested_parsed[0]["arguments"]
          == {"steps": [{"a": 1}], "n": 2}, nested_parsed)
    wrapped = ('<tool_call>{"type": "function", "function": {"name": "shell", '
               '"arguments": {"command": "ls"}}}</tool_call>')
    wrapped_parsed = fb.parse_inline_tool_calls(wrapped)
    check("inline: the wrapped function shape is read",
          bool(wrapped_parsed) and wrapped_parsed[0]["name"] == "shell",
          wrapped_parsed)
    out3, calls3, payloads3 = _scripted_run([{"content": json_leak},
                                             {"content": "done-json"}])
    check("inline: a JSON-form call is parsed and executed end to end",
          "done-json" in out3 and calls3 >= 1, (out3[:120], calls3))
    _ids3 = [tc.get("id", "") for m in payloads3[-1] if isinstance(m, dict)
             for tc in (m.get("tool_calls") or [])]
    check("inline: the minted tool-call id is 9 alphanumerics",
          bool(_ids3) and all(len(i) == 9 and i.isascii() and i.isalnum()
                              for i in _ids3), _ids3)


def test_narration_before_a_trailing_tool_call_is_executed():
    """Measured 2026-10-27: a reply wrote a narration sentence, then its tool call as
    text, and the run ended there with zero tool calls - twice in one session.

    The inline recovery only ran when the blocks were the WHOLE reply
    (A-2026-10-08-128), so narration + a complete block parsed to nothing: the turn
    was classified `answer`, the markup was posted to the operator and the run
    closed as finished. The blocks that END a reply are the call; words AFTER the
    last block, or a block inside a fence, are a quotation and are still answered as
    written - that is the A-128 class, and it must stay out.
    """
    narration = "Mapping the generator's sections before rewriting the look:"
    trailing = ("\n<tool_call>\n<function=shell>\n<parameter=command>\n"
                "echo trailing-inline-ok\n</parameter>\n</function>\n"
                "</tool_call>")
    # Real work first: both live stalls delivered this shape after 5 and 58 calls.
    # At 0 calls the use-the-interface ask happens to cover it; the guard above
    # that ask is fenced on calls == 0, which is why the live runs ended instead.
    probe = TMP / "trailing_probe.txt"
    probe.write_text("ok\n", encoding="utf-8")
    fb.CONFIG["agent"]["max_steps"] = 10
    fb.CONFIG["agent"]["max_minutes"] = 5
    out, calls, payloads = _scripted_run([
        _call_reply("1", args={"path": str(probe)}),
        {"role": "assistant", "content": narration + trailing},
        {"role": "assistant", "content": "Done - the trailing call ran."},
    ])
    check("trailing: the run continued instead of delivering the markup",
          "Done - the trailing call ran." in out, out[:200])
    check("trailing: the call ran", calls >= 2, f"{calls} tool call(s)")
    last = json.dumps(payloads[-1])
    check("trailing: the stored turn carries a real tool call",
          '"tool_calls"' in last and '"name": "shell"' in last.replace('\\"', '"'),
          last[:300])
    check("trailing: the narration before it is kept",
          narration in last, last[:300])
    check("trailing: the markup is not kept in the turn",
          "<function=shell>" not in last, last[:300])

    # the helper itself: only blocks that END the reply, and only outside a fence
    found, shown = fb.trailing_inline_tool_calls(narration + trailing)
    check("trailing: the helper returns the call and the narration",
          len(found) == 1 and found[0]["name"] == "shell" and shown == narration,
          (found, shown))
    check("trailing: a block followed by words is a quotation",
          fb.trailing_inline_tool_calls(
              narration + trailing + "\nThat is the shape it should have used.")[0] == [],
          "quoted")
    fenced = "The template emitted this:\n```\n" + trailing.strip() + "\n```"
    check("trailing: a fenced block at the very end never runs",
          fb.trailing_inline_tool_calls(fenced)[0] == [], fenced[-90:])
    check("trailing: the A-128 quoted example is unchanged",
          fb.trailing_inline_tool_calls(
              "This is the format the template failed to convert:\n```\n"
              + trailing.strip() + "\n```\nI have not run anything.")[0] == [],
          "A-128")
    two = narration + trailing + "\n" + trailing.replace(
        "echo trailing-inline-ok", "echo second-inline-ok")
    check("trailing: two adjacent blocks are both taken",
          len(fb.trailing_inline_tool_calls(two)[0]) == 2, two[-220:])


def test_startup_validation_catches_an_unconfigured_host():
    """The first thing a fresh install hits. It must fail with a sentence a human
    can act on, not a traceback from inside the Mattermost driver.

    Run with the harness's own token vars hidden: `validate_startup_config` reads them
    (`_mm_token_configured`), so a box running a bot would find the operator's token in the
    environment and this suite would grade THAT instead of the code - measured 2026-10-07:
    two checks fail with TINYCMDR_MM_TOKEN exported, 383/383 without (run 23,
    A-2026-10-07-65).
    """
    with hermetic.no_bot_tokens():
        _startup_validation_body()


def _startup_validation_body():
    if importlib.util.find_spec("mmpy_bot") is None:
        # validate_startup_config() reports the missing driver BEFORE it reads any
        # config value, so not one of the messages below can be produced here.
        # Skipping beats five failures that blame the code for the environment.
        skip("startup validation catches an unconfigured host",
             "mmpy_bot is not installed for this python — run the suite with the "
             "venv the bot uses, or pip install -r requirements.txt")
        return
    saved = dict(fb.CONFIG["mattermost"])
    saved_token = None
    try:
        # a real config: fine
        fb.CONFIG["mattermost"].update({"url": "chat.example.org", "token": "abc123",
                                        "allowed_users": ["u1"]})
        check("startup: a configured host passes", fb.validate_startup_config() is None,
              fb.validate_startup_config())

        # empty or placeholder host
        fb.CONFIG["mattermost"]["url"] = ""
        msg = fb.validate_startup_config() or ""
        check("startup: empty url is rejected with instructions",
              "mattermost.url" in msg and "Set it to your Mattermost host" in msg, msg)
        fb.CONFIG["mattermost"]["url"] = "CHANGE-ME.example.com"
        check("startup: the CHANGE-ME placeholder is rejected",
              "mattermost.url" in (fb.validate_startup_config() or ""),
              fb.validate_startup_config())

        # example.com warns but does not abort (a host may legitimately use it)
        fb.CONFIG["mattermost"]["url"] = "chat.example.com"
        check("startup: example.com warns instead of aborting",
              fb.validate_startup_config() is None, fb.validate_startup_config())

        # no token anywhere
        fb.CONFIG["mattermost"]["url"] = "chat.example.org"
        fb.CONFIG["mattermost"]["token"] = ""
        msg = fb.validate_startup_config() or ""
        check("startup: a missing token names .env", "TINYCMDR_MM_TOKEN" in msg
              and ".env" in msg, msg)

        # H2: a Telegram-only box is a valid chat install and needs no Mattermost
        # token. A host with NO chat lane at all is no longer a lane: it has nothing
        # remote to serve, and validate_startup_config refuses it (test_verbs grades
        # that at the process boundary).
        saved_mm = dict(fb.CONFIG["mattermost"])
        saved_tg = dict(fb.CONFIG.get("telegram") or {})
        try:
            fb.CONFIG["mattermost"].update({"token": "", "url": "", "allowed_users": []})
            fb.CONFIG["telegram"] = {"token": "123:abc", "allowed_users": ["1"]}
            check("H2: a Telegram-only box needs no Mattermost token",
                  fb.validate_startup_config() is None, fb.validate_startup_config())
            check("H2: and the lane predicate sees the Telegram lane",
                  fb._chat_lane_configured() is True)
        finally:
            fb.CONFIG["mattermost"].clear()
            fb.CONFIG["mattermost"].update(saved_mm)
            fb.CONFIG["telegram"] = saved_tg

        # placeholder allowlist
        fb.CONFIG["mattermost"]["token"] = "abc123"
        fb.CONFIG["mattermost"]["allowed_users"] = ["your-mattermost-user-id"]
        check("startup: the placeholder allowlist is rejected",
              "allowed_users" in (fb.validate_startup_config() or ""),
              fb.validate_startup_config())
    finally:
        fb.CONFIG["mattermost"].clear()
        fb.CONFIG["mattermost"].update(saved)


def test_console_output_survives_a_legacy_code_page():
    """Live Windows, first install: `tinycmdr.py --once` died printing its own
    banner. A plain PowerShell console uses a legacy code page (cp437), which
    cannot encode the em dash, and a bare print() raises UnicodeEncodeError and
    takes the process with it. Reproduced by forcing PYTHONIOENCODING=cp437;
    fixed by reconfiguring the console streams with errors=replace."""
    import os as _os
    import subprocess as _sp

    target = str(SRC)
    child = chr(10).join([
        "import importlib.util",
        "spec = importlib.util.spec_from_file_location('fb', " + repr(target) + ")",
        "m = importlib.util.module_from_spec(spec)",
        "spec.loader.exec_module(m)",
        "print('tinycmdr CLI ' + chr(0x2014) + ' model x')",
        "print(chr(0x26a0) + ' warning glyph')",
        "print('PRINTED-OK')",
    ])

    env = dict(_os.environ)
    env["PYTHONIOENCODING"] = "cp437"
    r = _sp.run([sys.executable, "-c", child], capture_output=True, text=True,
                env=env, timeout=180)
    check("console: no UnicodeEncodeError under a legacy code page",
          "UnicodeEncodeError" not in r.stderr, (r.stderr or r.stdout)[-300:])
    check("console: the banner still prints", "PRINTED-OK" in r.stdout,
          (r.stdout or r.stderr)[-200:])

    env2 = dict(_os.environ)
    env2["PYTHONIOENCODING"] = "utf-8"
    r2 = _sp.run([sys.executable, "-c", child], capture_output=True, text=True,
                 env=env2, timeout=180)
    check("console: utf-8 consoles keep printing too", "PRINTED-OK" in r2.stdout,
          r2.stdout[-200:])
    check("console: no traceback on utf-8",
          "Traceback" not in r2.stderr and "UnicodeEncodeError" not in r2.stderr,
          r2.stderr[-200:])

    # and the glyphs must come out as real UTF-8, not cp437 mojibake: "~=" used to
    # print as the three characters "Gamma-e-quote" in a PowerShell window
    rb = _sp.run([sys.executable, "-c", child], capture_output=True, env=env,
                 timeout=180)
    check("console: the em dash is emitted as UTF-8 bytes",
          b"\xe2\x80\x94" in rb.stdout, rb.stdout[-120:])


def test_a_hand_broken_config_says_what_is_wrong():
    """Live: a config.json edited by hand had "allowed_users": [abc123] - no
    quotes - which is not JSON. That must produce a sentence naming the mistake,
    not a traceback at import, and startup validation has to report it."""
    broken = '{"mattermost": {"url": "chat.example.com", '\
             '"allowed_users": [<mattermost-user-id>]}}'
    data, err = fb.parse_config_text(broken, "config.json")
    check("json: a missing quote is reported, not raised", data is None and err,
          err)
    check("json: the message names the file and the fix",
          "not valid JSON" in err and "double quotes" in err, err)
    check("json: a good file parses quietly",
          fb.parse_config_text('{"a": [1]}')[1] is None)

    saved = dict(fb.CONFIG["mattermost"])
    saved_err = fb.CONFIG_ERROR
    try:
        fb.CONFIG_ERROR = err
        check("startup: a broken config is surfaced by validation",
              fb.validate_startup_config() == err, fb.validate_startup_config())
    finally:
        fb.CONFIG_ERROR = saved_err
        fb.CONFIG["mattermost"].clear()
        fb.CONFIG["mattermost"].update(saved)


def test_the_allowlist_tolrates_null_and_a_bare_string():
    """Two failure modes with security consequences: `uid not in None` raises,
    and a single-user *string* makes `x in allowed` a substring test, so any name
    containing it would be let through."""
    saved = dict(fb.CONFIG["mattermost"])
    try:
        fb.CONFIG["mattermost"]["allowed_users"] = None
        check("allowlist: null is deny-all, not a crash",
              fb.user_is_allowed("<mattermost-user-id>", "u1") is False)

        fb.CONFIG["mattermost"]["allowed_users"] = "<mattermost-user-id>"
        check("allowlist: a bare string still allows the exact id",
              fb.user_is_allowed("<mattermost-user-id>", None) is True)
        check("allowlist: a bare string does not allow a substring",
              fb.user_is_allowed("<unknown-id>", None) is False)
        check("allowlist: nor a longer name containing it",
              fb.user_is_allowed("x<mattermost-user-id>y", None) is False)

        fb.CONFIG["mattermost"]["allowed_users"] = ["a1", "b2"]
        check("allowlist: list membership by name", fb.user_is_allowed("a1", None) is True)
        check("allowlist: list membership by user id",
              fb.user_is_allowed("someone", "b2") is True)
        check("allowlist: an unknown user is refused",
              fb.user_is_allowed("nobody", "zz") is False)
    finally:
        fb.CONFIG["mattermost"].clear()
        fb.CONFIG["mattermost"].update(saved)


def test_startup_refuses_an_empty_allowlist():
    """An empty allowlist means the bot ignores everyone - that looks like a
    broken bot, so say it out loud instead of starting deaf."""
    if importlib.util.find_spec("mmpy_bot") is None:
        # same reason as the suite above: the missing driver is reported before
        # any allowlist message, so these checks cannot produce their subject here
        skip("startup refuses an empty allowlist",
             "mmpy_bot is not installed for this python")
        return
    saved = dict(fb.CONFIG["mattermost"])
    saved_err = fb.CONFIG_ERROR
    try:
        fb.CONFIG_ERROR = None
        fb.CONFIG["mattermost"].update({"url": "chat.example.org",
                                        "token": "abc123", "allowed_users": []})
        msg = fb.validate_startup_config() or ""
        check("startup: an empty allowlist is refused with instructions",
              "allowed_users is empty" in msg and "deny-by-default" in msg, msg)
        fb.CONFIG["mattermost"]["allowed_users"] = None
        check("startup: null is refused too",
              "allowed_users is empty" in (fb.validate_startup_config() or ""),
              fb.validate_startup_config())
        fb.CONFIG["mattermost"]["allowed_users"] = ["u1"]
        check("startup: one real id passes", fb.validate_startup_config() is None,
              fb.validate_startup_config())
    finally:
        fb.CONFIG_ERROR = saved_err
        fb.CONFIG["mattermost"].clear()
        fb.CONFIG["mattermost"].update(saved)


def test_shipped_requirements_cover_what_the_code_declares():
    """A fresh host got tinycmdr installed with only `requests`, so the Mattermost
    client (mmpy_bot) was absent: the bot started, logged two warnings and never
    connected. The declared set lives in the code header, the shipped set in
    requirements.txt, and the installer installs from that file - keep them in
    step, and require mmpy_bot specifically."""
    src = (SRC).read_text(encoding="utf-8", errors="replace")
    header = re.search(r"Dependencies:\s*pip install ([^\n]+)", src)
    check("deps: the code header declares its dependencies", bool(header),
          header.group(0) if header else "no header line")
    declared = set((header.group(1) if header else "").split())
    reqs = (BASE / "requirements.txt").read_text(encoding="utf-8")
    listed = set()
    for line in reqs.splitlines():
        line = line.split("#")[0].strip()
        if line:
            listed.add(re.split(r"[<>=!]", line)[0].strip())
    check("deps: requirements.txt covers every declared dependency",
          declared <= listed, f"declared={sorted(declared)} listed={sorted(listed)}")
    check("deps: mmpy_bot is required, not optional",
          "mmpy_bot" in listed, sorted(listed))
    installer = BASE / "install" / "install-tinycmdr.ps1"
    if installer.exists():
        # The installer must install from requirements.txt rather than a hand-written
        # list. 1.0.2 changed the SHAPE: the dependencies now go into the install's own
        # venv and the pip argv is built as an array, so the pin names the file
        # variable and its use instead of one exact command line.
        itext = installer.read_text(encoding="utf-8", errors="replace")
        check("deps: the installer installs from requirements.txt",
              '$reqFile = Join-Path $InstallDir "requirements.txt"' in itext
              and '"-r", $reqFile' in itext,
              "installer does not use the file")
    else:
        # The installer is Windows-only, so a Mac or Linux checkout has no install/:
        # asserting it there fails for the wrong reason.
        check("deps: installer absent from this tree -> installer check skipped", True)
    check("deps: a missing Mattermost client is a loud failure",
          "needs mmpy_bot" in src and "sys.exit(2)" in src, "no loud path")


def test_stall_thresholds_are_configurable_and_sane():
    fb.CONFIG["agent"]["stall_warn_minutes"] = 6
    fb.CONFIG["agent"]["stall_abandon_minutes"] = 15
    d = _dispatcher()
    check("warn threshold read from config", d._stall_warn_minutes() == 6,
          d._stall_warn_minutes())
    check("abandon threshold read from config",
          d._stall_abandon_minutes() == 15, d._stall_abandon_minutes())
    check("abandon must come after the warning",
          d._stall_abandon_minutes() > d._stall_warn_minutes())
    check("defaults exist in DEFAULT_CONFIG",
          "stall_warn_minutes" in fb.DEFAULT_CONFIG["agent"]
          and "stall_abandon_minutes" in fb.DEFAULT_CONFIG["agent"])
    fb.CONFIG["agent"]["stall_warn_minutes"] = 8
    fb.CONFIG["agent"]["stall_abandon_minutes"] = 20



# ------------------------------------------------ /stop immediacy + steering

def _redirect_state():
    """Every file write from a test goes to tmp/, never beside the package."""
    fb.NOTES_FILE = TMP / "notes.md"
    fb.SESSIONS_DIR = TMP / "sessions"
    fb.SESSIONS_DIR.mkdir(exist_ok=True)
    fb.NOTES_FILE.write_text("", encoding="utf-8")


def test_stop_aborts_the_wait_on_an_in_flight_model_call():
    """Live on a Linux bot 2026-09-11: /stop at 19:58:29 and "Leave it alone" at
    19:58:37, and the run still executed a shell step at 19:58:57 that paused 32 curl processes
    on another host. The cancel flag was only read at the TOP of a turn, so a stop that landed
    during a model call waited for the whole reply. It has to abandon the wait instead."""
    import socket

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    held = []

    def accept_and_hang():
        try:
            conn, _ = srv.accept()
            held.append(conn)            # accepted and never answered: the client waits
            time.sleep(8)
        except OSError:
            pass

    threading.Thread(target=accept_and_hang, daemon=True).start()
    ev = threading.Event()
    timer = threading.Timer(0.4, ev.set)          # the operator's /stop, mid-call

    def call():
        timer.start()
        try:
            fb._post_watchdog(f"http://127.0.0.1:{port}/v1/chat/completions",
                              {"Content-Type": "application/json"},
                              {"model": "x", "messages": []},
                              timeout=30, grace=30, cancel_event=ev)
        except fb.OperatorStop:
            return "stopped"
        except BaseException as e:                # noqa: BLE001 - report it, never hang
            return f"{type(e).__name__}: {e}"
        return "returned"

    t0 = time.time()
    finished, out = timed(call, 25)
    elapsed = time.time() - t0
    for c in held:
        try:
            c.close()
        except OSError:
            pass
    srv.close()
    check("stop: a stop during a model call abandons the wait", finished,
          "the call was still blocked")
    check("stop: it raises OperatorStop, not an ordinary error", out == "stopped", str(out))
    check("stop: it took about as long as the operator's message, not the reply",
          elapsed < 8, f"{elapsed:.1f}s for a 30s call")
    check("stop: OperatorStop is not an Exception, so a fallback cannot swallow it",
          issubclass(fb.OperatorStop, BaseException)
          and not issubclass(fb.OperatorStop, Exception), fb.OperatorStop.__mro__)


def test_stop_landing_with_the_reply_prevents_the_tool_batch_from_running():
    """The exact shape of the 2026-09-11 mess: the model was already replying when the stop
    arrived, and the reply asked for a tool call. Running that batch is what paused the curls."""
    probe = TMP / "stop_batch_probe.txt"
    if probe.exists():
        probe.unlink()
    _redirect_state()
    fb.AGENT.histories.clear()
    saved_chat = fb.AGENT._chat
    calls = {"n": 0}
    ev = threading.Event()

    def fake_chat(messages, model=None, use_tools=True, usage=None,
                  max_tokens=None, cancel_event=None, on_delta=None, session_key=None, **kwargs):
        calls["n"] += 1
        ev.set()                     # the /stop lands while the model is replying
        return {"role": "assistant", "content": "Pausing them now.",
                "tool_calls": [{"id": "c1", "function": {
                    "name": "shell",
                    "arguments": json.dumps({"command": shell_append(probe, "ran")})}}]}

    fb.AGENT._chat = fake_chat
    try:
        out = fb.AGENT.run("stop-batch", "pause the curls",
                           cancel_event=ev, channel_id="chan-stop-batch")
    finally:
        fb.AGENT._chat = saved_chat
    check("stop: the run answers with the stop", str(out).startswith("🛑 Stopped"), str(out)[:140])
    check("stop: the tool the reply asked for was NOT executed", not probe.exists(),
          probe.read_text(encoding="utf-8", errors="replace") if probe.exists()
          else "not created")
    check("stop: the model was not asked again", calls["n"] == 1, calls)


def test_whitespace_twins_in_one_batch_are_suppressed():
    """The in-batch duplicate suppression compared RAW argument strings, so two copies of
    one mutating call that differ at all in JSON whitespace both executed - the very class
    _call_sig was minted to remove (A-2026-10-10-94)."""
    probe = TMP / "dupe_batch_probe.txt"
    if probe.exists():
        probe.unlink()
    _redirect_state()
    fb.AGENT.histories.clear()
    saved_chat = fb.AGENT._chat
    cmd = shell_append(probe, "ran")
    a1 = json.dumps({"command": cmd})
    a2 = a1.replace(": ", " : ")          # valid JSON, different whitespace only
    calls = {"n": 0}

    def fake_chat(messages, model=None, use_tools=True, usage=None, max_tokens=None,
                  cancel_event=None, on_delta=None, session_key=None, **kwargs):
        calls["n"] += 1
        if calls["n"] > 1:
            return {"role": "assistant", "content": "fine."}
        return {"role": "assistant", "content": "running it",
                "tool_calls": [
                    {"id": "c1", "function": {"name": "shell", "arguments": a1}},
                    {"id": "c2", "function": {"name": "shell", "arguments": a2}}]}

    fb.AGENT._chat = fake_chat
    try:
        fb.AGENT.run("dupe-batch", "run it twice", channel_id="chan-dupe-batch")
    finally:
        fb.AGENT._chat = saved_chat
    ran = len(probe.read_text(encoding="utf-8", errors="replace").splitlines()) \
        if probe.exists() else 0
    check("batch dupe: the whitespace-twin of a call is suppressed (one execution)",
          ran == 1, ran)


def test_stop_guard_sits_inside_the_batch_worker():
    """Source-level on purpose. A model's tool calls are dispatched in parallel, so no run-level
    test can order "the stop arrives between call 1 and call 2" deterministically; what can be
    pinned is that the guard is there, inside work(), before anything executes."""
    src = (SRC).read_text(encoding="utf-8", errors="replace")
    i = src.find("def work(i, tc")
    check("stop: the batch worker has a body", i > 0, "work() not found")
    if i > 0:
        body = src[i:i + 1400]
        j = body.find("cancel_event.is_set()")
        k = body.find("progress_cb(name, raw_args)")
        check("stop: the worker checks the cancel flag", j > 0, body[:200])
        check("stop: it checks BEFORE the call is announced or run",
              0 < j < k if k > 0 else j > 0, f"check@{j} announce@{k}")
        check("stop: the skipped call still gets an answer (pairing)",
              "NOT EXECUTED" in body, "no answer for the skipped call")


def test_the_batch_worker_closes_over_its_own_turn_buffers():
    """F-09, source-level for the same reason as the stop guard: the batch deadline is
    ~440s, so "a hung tool outlives its batch and finishes inside the NEXT turn" cannot be
    driven in a test. It can be pinned. ex.shutdown(wait=False) deliberately leaves that
    worker running, the turn loop rebinds results/timings/dedupe_after in the SAME frame (a
    for-loop opens no scope, so every turn shared one closure cell), and the late worker
    then wrote into whatever list the current turn had just created: an orphan tool result
    carrying a stale id, the current call padded as "no result was recorded", or an
    IndexError past the end of the new list. The fix is the binding asserted here."""
    src = (SRC).read_text(encoding="utf-8", errors="replace")
    i = src.find("def work(i, tc")
    check("batch worker: the worker has a signature", i > 0, "work() not found")
    if i > 0:
        end = src.find("):", i)
        sig = src[i:end + 2]
        check("batch worker: the signature was found whole", end > i and
              "\n" in sig, repr(sig[:120]))
        for name in ("results", "tool_calls", "timings", "dedupe_after"):
            check(f"batch worker: {name} is closed over as this turn's own buffer",
                  f"{name}={name}" in sig, sig)
        # and the body really does write into the bound names, not into fresh globals
        body = src[end:end + 1000]
        check("batch worker: the body writes the result it bound",
              "results[i] = (" in body, body[:200])


def test_the_batch_window_is_sized_to_what_the_batch_holds():
    """The window was shell_timeout+grace+30 whatever the batch held, so a delegate batch
    (up to agent.subagent_timeout_seconds per child) or a shell call the model gave a
    longer timeout was declared hung while its workers were inside their own legitimate
    deadlines (A-2026-10-14-38)."""
    shell_args = json.dumps({"command": "x", "timeout": 600})
    check("a shell call's requested timeout is the ceiling",
          fb._batch_call_ceiling({"function": {"name": "shell",
                                               "arguments": shell_args}}) >= 600.0,
          fb._batch_call_ceiling({"function": {"name": "shell",
                                               "arguments": shell_args}}))
    sub_args = json.dumps({"task": "t", "timeout_seconds": 1200})
    check("a delegate's own cap is the ceiling",
          fb._batch_call_ceiling({"function": {"name": "delegate_task",
                                               "arguments": sub_args}}) >= 1200.0,
          fb._batch_call_ceiling({"function": {"name": "delegate_task",
                                               "arguments": sub_args}}))
    tasks_args = json.dumps({"context": "c", "tasks": [
        {"task": "a"}, {"task": "b", "timeout_seconds": 500}]})
    ceiling = fb._batch_call_ceiling({"function": {"name": "delegate_task",
                                                   "arguments": tasks_args}})
    check("...and a tasks batch takes the largest entry's cap",
          ceiling >= 500.0, ceiling)
    base = float(fb.CONFIG["agent"].get("shell_timeout") or 380)
    check("a call with no timeout argument keeps the shell_timeout base",
          fb._batch_call_ceiling({"function": {"name": "read_file",
                                               "arguments": "{}"}}) == base,
          fb._batch_call_ceiling({"function": {"name": "read_file",
                                               "arguments": "{}"}}))


def test_a_batch_that_elapses_stops_its_abandoned_worker():
    """shutdown(wait=False) cancels only QUEUED futures: on a batch timeout the running
    worker kept going alone - subprocesses, delegations, file writes - while the model
    was told its call "did not complete" (A-2026-10-14-38). The batch sets its own
    cancel when the window elapses, and the worker's ctx reads it next to the run's."""
    _redirect_state()
    fb.AGENT.histories.clear()
    seen = {"cancel": False, "finished": False}
    started = threading.Event()

    def slow_probe(args, ctx):
        started.set()
        stop = (ctx or {}).get("cancel_event")
        for _ in range(20):
            if stop is not None and stop.is_set():
                seen["cancel"] = True
                return "stopped by the batch"
            time.sleep(0.1)
        seen["finished"] = True
        return "ran to the end"

    fb.REGISTRY.custom["probe_slow"] = {
        "fn": slow_probe,
        "mutates": False,
        "schema": {"type": "function", "function": {
            "name": "probe_slow", "description": "probe",
            "parameters": {"type": "object", "properties": {}, "required": []}}}}
    saved_chat = fb.AGENT._chat
    saved_ac = getattr(fb, "as_completed", None)
    calls = {"n": 0}

    def fake_chat(messages, model=None, use_tools=True, usage=None, max_tokens=None,
                  cancel_event=None, on_delta=None, session_key=None, **kwargs):
        calls["n"] += 1
        if calls["n"] > 1:
            return {"role": "assistant", "content": "done."}
        return {"role": "assistant", "content": "starting",
                "tool_calls": [
                    {"id": "p1", "function": {"name": "probe_slow", "arguments": "{}"}},
                    {"id": "p2", "function": {"name": "probe_slow",
                                              "arguments": '{"which": "b"}'}}]}

    def instant_timeout(fs, timeout=None):
        # The window elapses while both workers are still inside the tool.
        started.wait(5)
        time.sleep(0.2)
        raise TimeoutError("stub: the batch window elapsed")
        yield                                                  # pragma: no cover

    fb.AGENT._chat = fake_chat
    fb.as_completed = instant_timeout
    try:
        fb.AGENT.run("slow-batch", "run the slow batch",
                     channel_id="chan-slow-batch")
    finally:
        fb.AGENT._chat = saved_chat
        fb.as_completed = saved_ac
        fb.REGISTRY.custom.pop("probe_slow", None)
    end = time.time() + 5
    while time.time() < end and not seen["cancel"]:
        time.sleep(0.05)
    check("the abandoned worker is told to stop, and stops",
          seen["cancel"] and not seen["finished"], seen)


def test_a_correction_that_arrives_with_the_answer_gets_another_turn():
    """An answer composed before the correction is an answer to the old instruction. The run has
    to notice and take another turn, and the correction has to reach the model."""
    _redirect_state()
    fb.AGENT.histories.clear()
    saved_chat = fb.AGENT._chat
    payloads = []
    seq = [{"role": "assistant", "content": "Starting the cleanup now."},
           {"role": "assistant", "content": "Understood, leaving it alone."}]
    drains = {"n": 0}

    def fake_chat(messages, model=None, use_tools=True, usage=None,
                  max_tokens=None, cancel_event=None, on_delta=None, session_key=None, **kwargs):
        payloads.append(copy.deepcopy(messages))
        return seq.pop(0)

    def steer():
        drains["n"] += 1
        # second drain = the one that runs as the model's answer comes back
        return [("alice", "Leave it alone")] if drains["n"] == 2 else []

    fb.AGENT._chat = fake_chat
    try:
        out = fb.AGENT.run("steer-session", "clean up the orphaned curls", steer_cb=steer)
    finally:
        fb.AGENT._chat = saved_chat
    check("steering: the run took another turn instead of finishing",
          len(payloads) == 2, len(payloads))
    check("steering: the correction reached the model",
          len(payloads) > 1 and any("Leave it alone" in str(m.get("content", ""))
                                    for m in payloads[1]), payloads[1] if len(payloads) > 1 else None)
    check("steering: the correction is marked as delivered-already steering",
          len(payloads) > 1 and any("delivered to the operator already" in str(m.get("content", ""))
                                    for m in payloads[1]), "")
    check("steering: with no say_cb the composed answer RIDES with the final one",
          out == "Starting the cleanup now.\n\nUnderstood, leaving it alone.",
          str(out)[:200])



def test_an_answer_that_arrives_with_the_correction_is_delivered():
    """The measured loss this pins (drive 2026-09-23, Windows): the model composed
    the full task answer, steering landed in the same second, the run took another
    turn - and the run's DELIVERED response carried only the steering reply. The
    composed answer survived only as the leftover streamed draft (its text lives in
    the post's attachment props, easy to misread as an erased post): no lane treats
    draft residue as a delivery, and lanes without draft posts lose it outright.
    The composed answer must be DELIVERED (say_cb) and must not duplicate in the
    run's return."""
    _redirect_state()
    fb.AGENT.histories.clear()
    saved_chat = fb.AGENT._chat
    seq = [{"role": "assistant", "content": "The full task answer."},
           {"role": "assistant", "content": "Steering handled."}]
    said = []
    drains = {"n": 0}

    def fake_chat(messages, model=None, use_tools=True, usage=None,
                  max_tokens=None, cancel_event=None, on_delta=None, session_key=None, **kwargs):
        return seq.pop(0)

    def steer():
        drains["n"] += 1
        return [("alice", "one more thing")] if drains["n"] == 2 else []

    fb.AGENT._chat = fake_chat
    try:
        out = fb.AGENT.run("steer-deliver", "do the task", steer_cb=steer,
                           say_cb=said.append)
    finally:
        fb.AGENT._chat = saved_chat
    check("steering: the composed answer was delivered through say_cb",
          "The full task answer." in said, said)
    check("steering: the steering turn's answer is the run's return",
          out == "Steering handled.", str(out)[:140])
    check("steering: with say_cb the return carries no duplicate of the answer",
          "The full task answer." not in (out or ""), str(out)[:140])


def test_a_mutation_lets_the_same_call_run_again():
    """The repeat guard must not outlive the change it was measured against.

    re-ran the check, got identical output, and read the repeat as "the harness caching
    a pre-edit call". Had it tried a third time, the guard would have REFUSED it and
    handed back the PRE-EDIT result - after which a fixed tool looks broken. So any
    real mutation (write_file/edit_file/create_tool) clears the repeat memory.
    """
    counter = TMP / "mutation_dedupe.txt"
    if counter.exists():
        counter.unlink()
    marker = TMP / "mutation_marker.txt"
    if marker.exists():
        marker.unlink()
    cmd = shell_append(counter)
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "1", "function": {
                "name": "shell",
                "arguments": json.dumps({"command": cmd})}}]}
    fix = {"role": "assistant", "content": "",
           "tool_calls": [{"id": "2", "function": {
               "name": "write_file",
               "arguments": json.dumps({"path": str(marker),
                                        "content": "the fix"})}}]}
    fb.CONFIG["agent"]["loop_dedupe_after"] = 2
    fb.CONFIG["agent"]["loop_stop_repeats"] = 6
    fb.CONFIG["agent"]["max_steps"] = 100
    fb.CONFIG["agent"]["max_minutes"] = 30
    out, calls, payloads = _scripted_run([
        dict(call), dict(call), dict(fix), dict(call),
        {"role": "assistant", "content": "Done: re-checked after the fix."},
        {"role": "assistant", "content": "Done: re-checked after the fix."}])
    ticks = (counter.read_text(encoding="utf-8").count("tick")
             if counter.exists() else 0)
    transcript = json.dumps(payloads[-1] if payloads else [])
    check("mutation: the same call ran again after the change", ticks == 3, ticks)
    check("mutation: it was NOT answered from the cache",
          "NOT RE-EXECUTED" not in transcript, transcript[:300])
    check("mutation: the change itself still happened", marker.exists(),
          "the write did not happen")
    check("mutation: the run finished with an answer",
          "Done: re-checked after the fix." in out, out[:160])


def test_the_guard_still_refuses_when_nothing_changed():
    """The complement: without an intervening mutation the third identical call is still
    refused, so the anti-spin behaviour this guard exists for is intact."""
    counter = TMP / "mutation_control.txt"
    if counter.exists():
        counter.unlink()
    cmd = shell_append(counter)
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "1", "function": {
                "name": "shell",
                "arguments": json.dumps({"command": cmd})}}]}
    fb.CONFIG["agent"]["loop_dedupe_after"] = 2
    fb.CONFIG["agent"]["loop_stop_repeats"] = 6
    fb.CONFIG["agent"]["max_steps"] = 100
    fb.CONFIG["agent"]["max_minutes"] = 30
    out, calls, payloads = _scripted_run([dict(call), dict(call), dict(call),
                                          {"role": "assistant", "content": "Done."}])
    ticks = (counter.read_text(encoding="utf-8").count("tick")
             if counter.exists() else 0)
    check("control: still only two real executions", ticks == 2, ticks)
    check("control: the third attempt was refused",
          "NOT RE-EXECUTED" in json.dumps(payloads[-1] if payloads else []),
          "the guard stopped working")


def test_an_infrastructure_failure_files_a_red_done_line():
    """Red means something is actually wrong. An endpoint that
    could not be reached is exactly that, however cleanly the run reports it, so the
    Done line must not come out white."""
    d = FakeDispatcher()
    saved = copy.deepcopy(fb.CONFIG["agent"])
    fb.CONFIG["agent"].update(progress_updates=True, colour_coded=True)
    try:
        fb.AGENT.last_usage["infra-sess"] = {"infra_failed": True}
        rep = fb.ProgressReporter(d, "chan", "root", "infra-sess")
        rep.finish(ok=True)
        check("infra failure: the Done line is red",
              d.edit_colors[-1] == fb.COLOR_FAIL, d.edit_colors)
        check("infra failure: the line still reports honestly",
              "Done" in d.edits[-1][2], d.edits[-1])
        fb.AGENT.last_usage["clean-sess"] = {}
        rep2 = fb.ProgressReporter(d, "chan", "root", "clean-sess")
        rep2.finish(ok=True)
        check("a clean run stays white", d.edit_colors[-1] == fb.COLOR_STATUS,
              d.edit_colors)
    finally:
        fb.AGENT.last_usage.pop("infra-sess", None)
        fb.AGENT.last_usage.pop("clean-sess", None)
        fb.CONFIG["agent"].clear()
        fb.CONFIG["agent"].update(saved)

def test_a_cap_with_work_left_continues_the_task_instead_of_ending_it():
    """    them cost the operator a "continue". A cap with plan steps still open is a checkpoint:
    the run must open a fresh segment on the same task, say so once, and stop only when the
    continuation budget is spent (or the plan is complete)."""
    probes = []
    for i in range(6):
        p = TMP / f"continue_probe_{i}.txt"
        p.write_text(f"stable {i}\n", encoding="utf-8")
        probes.append(p)
    scripted = [{"role": "assistant", "content": "",
                 "tool_calls": [{"id": str(i), "function": {
                     "name": "read_file",
                     "arguments": json.dumps({"path": str(p)})}}]}
                for i, p in enumerate(probes)]
    scripted.append({"role": "assistant", "content": "Final: read all six."})

    saved_chat = fb.AGENT._chat
    saved = dict(fb.CONFIG["agent"])
    said, used = [], {"n": 0}
    seq = list(scripted)

    def fake_chat(messages, model=None, use_tools=True, usage=None, max_tokens=None,
                  cancel_event=None, on_delta=None, session_key=None, **kw):
        if used["n"] >= len(seq):
            raise AssertionError("the run kept asking the model past its segments")
        r = seq[used["n"]]
        used["n"] += 1
        return r

    key = "continue-session"
    fb.AGENT._chat = fake_chat
    fb.reset_read_counts(key)
    fb.run_state(key, create=True)["plan"] = [{"id": 1, "text": "read them all",
                                               "status": "doing", "note": ""}]
    fb.CONFIG["agent"].update(max_steps=2, max_minutes=30, auto_continue=True,
                              auto_continue_max=1, plan_from_request=False,
                              progress_updates=False)
    try:
        out = fb.AGENT.run(key, "read the probe files one by one", say_cb=said.append)
    finally:
        fb.AGENT._chat = saved_chat
        fb.CONFIG["agent"].clear()
        fb.CONFIG["agent"].update(saved)
        fb.run_state(key, create=True)["plan"] = []

    check("continuing: the operator is told once", len(said) == 1, said)
    check("continuing: the notice names the segment and the open work",
          said and "segment 2 of 2" in said[0] and "plan step" in said[0], said)
    check("continuing: work carried on past the first cap", used["n"] > 3, used["n"])
    check("continuing: it stops when the segments run out",
          "Budget reached" in out, out[:120])


def test_progress_at_resets_with_the_segment():
    """The segment reset resets `steps`; `progress_at` must reset with
    it. Left stale it made the plan-drift delta negative, so the guard that catches a
    wandering run could not fire again - dead exactly in the segment most likely to
    wander, and the runway line re-advertised a nearly spent budget as nearly untouched."""
    probes = []
    for i in range(30):
        p = TMP / f"drift_probe_{i}.txt"
        p.write_text(f"stable {i}\n", encoding="utf-8")
        probes.append(p)
    calls = [{"role": "assistant", "content": "",
              "tool_calls": [{"id": str(i), "function": {
                  "name": "read_file",
                  "arguments": json.dumps({"path": str(p)})}}]}
             for i, p in enumerate(probes)]
    seq = calls + [{"role": "assistant", "content": "Final: done."}]

    saved_chat = fb.AGENT._chat
    saved = dict(fb.CONFIG["agent"])
    seen, used = [], {"n": 0}

    def fake_chat(messages, model=None, use_tools=True, usage=None, max_tokens=None,
                  cancel_event=None, on_delta=None, session_key=None, **kw):
        seen.append(sum(1 for m in messages
                        if "tool calls have run since any plan step moved"
                        in str(m.get("content") or "")))
        r = seq[min(used["n"], len(seq) - 1)]
        used["n"] += 1
        return r

    key = "drift-segment-session"
    fb.AGENT._chat = fake_chat
    fb.reset_read_counts(key)
    fb.run_state(key, create=True)["plan"] = [{"id": 1, "text": "stay stuck",
                                               "status": "doing", "note": ""}]
    fb.CONFIG["agent"].update(max_steps=10, max_minutes=30, auto_continue=True,
                              auto_continue_max=1, plan_from_request=False,
                              progress_updates=False, plan_drift_after=8)
    try:
        fb.AGENT.run(key, "read the probes, one per step", say_cb=lambda s: None)
    finally:
        fb.AGENT._chat = saved_chat
        fb.CONFIG["agent"].clear()
        fb.CONFIG["agent"].update(saved)
        st = fb.run_state(key, create=True)
        st["plan"] = []
        st["progress_at"] = 0
        st["calls"] = 0

    check("drift across segments: the guard fires in BOTH segments",
          seen and max(seen) >= 2, seen)


def test_a_finished_plan_ends_the_run_at_the_cap_without_continuing():
    """The other half of the rule: when every plan step is done there is nothing to
    continue, so the cap must end the run (a continuation there would burn a budget on
    work nobody asked for)."""
    p = TMP / "finished_probe.txt"
    p.write_text("stable\n", encoding="utf-8")
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "1", "function": {
                "name": "read_file", "arguments": json.dumps({"path": str(p)})}}]}
    saved_chat = fb.AGENT._chat
    saved = dict(fb.CONFIG["agent"])
    said, used = [], {"n": 0}
    seq = [dict(call), dict(call), {"role": "assistant", "content": "Final: done."}]

    def fake_chat(messages, model=None, use_tools=True, usage=None, max_tokens=None,
                  cancel_event=None, on_delta=None, session_key=None, **kw):
        if used["n"] >= len(seq):
            raise AssertionError("a finished plan must not continue")
        r = seq[used["n"]]
        used["n"] += 1
        return r

    key = "done-session"
    fb.AGENT._chat = fake_chat
    fb.run_state(key, create=True)["plan"] = [{"id": 1, "text": "the only step",
                                               "status": "done", "note": ""}]
    fb.CONFIG["agent"].update(max_steps=1, max_minutes=30, auto_continue=True,
                              auto_continue_max=2, plan_from_request=False,
                              progress_updates=False)
    try:
        out = fb.AGENT.run(key, "read it twice", say_cb=said.append)
    finally:
        fb.AGENT._chat = saved_chat
        fb.CONFIG["agent"].clear()
        fb.CONFIG["agent"].update(saved)
        fb.run_state(key, create=True)["plan"] = []

    check("finished plan: nothing is continued", said == [], said)
    check("finished plan: the cap still ends the run", "Budget reached" in out, out[:120])


def test_a_backward_wall_clock_step_does_not_stretch_the_run_budget():
    """NTP can step the wall clock backward mid-run. The budget is ELAPSED time: on the
    run's own clock it still expires, so a run cannot sail past max_minutes because the
    wall clock moved backwards under it. (For the same reason a forward step used to end
    every run at once - the budget now reads neither direction of the wall clock.)"""
    p = TMP / "budget_probe.txt"
    p.write_text("stable\n", encoding="utf-8")
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "1", "function": {
                "name": "read_file", "arguments": json.dumps({"path": str(p)})}}]}
    # More turns than a run with a dead budget could need: the stub raises rather than
    # let the run sail on, so "Budget reached" is the only clean ending.
    seq = [copy.deepcopy(call) for _ in range(12)]
    seq.append({"role": "assistant", "content": "Final: done."})
    saved_chat = fb.AGENT._chat
    saved = dict(fb.CONFIG["agent"])
    saved_mono, saved_wall = fb.now_mono, fb.time.time
    used = {"n": 0}
    clock = {"t": 1000.0}

    def fake_chat(messages, model=None, use_tools=True, **kw):
        # A real endpoint honours tool_choice="none" and answers the forced wrap-up with
        # the five-line report. The stub has to do the same or it models an endpoint that
        # ignores the request, which is the separate fallback path (and its own call).
        if kw.get("tool_choice") == "none":
            return {"role": "assistant", "content": "Final: done."}
        if used["n"] >= len(seq):
            raise AssertionError("the run sailed past its time budget")
        r = seq[used["n"]]
        used["n"] += 1
        return r

    def fake_mono():
        clock["t"] += 61.0        # every read is a minute of ELAPSED time
        return clock["t"]

    key = "budget-session"
    fb.AGENT._chat = fake_chat
    fb.now_mono = fake_mono
    fb.time.time = lambda: 1.0    # the wall clock steps back to 1970 mid-run
    fb.CONFIG["agent"].update(max_steps=99, max_minutes=1, auto_continue=False,
                              plan_from_request=False, progress_updates=False)
    try:
        out = fb.AGENT.run(key, "read the probe file")
    finally:
        fb.AGENT._chat = saved_chat
        fb.now_mono, fb.time.time = saved_mono, saved_wall
        fb.CONFIG["agent"].clear()
        fb.CONFIG["agent"].update(saved)

    check("a backward wall-clock step does not stretch the budget",
          "Budget reached" in out, out[:220])
    check("...and the run ended where it stood, it did not sail on", used["n"] <= 2,
          used["n"])


def test_a_wrap_up_that_ignores_tool_choice_is_re_asked_without_tools():
    """The forced wrap-up keeps the tools block so the cached prefix still matches, and
    asks for no call with tool_choice="none". An endpoint that IGNORES the choice answers
    with a tool call and no text; an empty report is worse than one more call, so the
    harness re-asks with no tools block at all - the shape every build before v1.2.0
    used - and the report still ships."""
    p = TMP / "wrap_probe.txt"
    p.write_text("stable\n", encoding="utf-8")
    call = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "1", "function": {
                "name": "read_file", "arguments": json.dumps({"path": str(p)})}}]}
    saved_chat = fb.AGENT._chat
    saved = dict(fb.CONFIG["agent"])
    seen = []

    def fake_chat(messages, model=None, use_tools=True, usage=None, max_tokens=None,
                  cancel_event=None, on_delta=None, session_key=None, **kw):
        seen.append((use_tools, kw.get("tool_choice")))
        if len(seen) == 1:
            return copy.deepcopy(call)
        if kw.get("tool_choice") == "none":
            return copy.deepcopy(call)          # an endpoint that ignored the choice
        return {"role": "assistant", "content": "ROOT CAUSE: x\nVERIFIED: nothing"}

    fb.AGENT._chat = fake_chat
    fb.CONFIG["agent"].update(max_steps=1, max_minutes=30, auto_continue=False,
                              plan_from_request=False, progress_updates=False)
    try:
        out = fb.AGENT.run("wrap-choice-session", "read the probe")
    finally:
        fb.AGENT._chat = saved_chat
        fb.CONFIG["agent"].clear()
        fb.CONFIG["agent"].update(saved)

    check("the wrap-up asks with the tools kept and tool_choice=none",
          len(seen) >= 2 and seen[1] == (True, "none"), seen)
    check("...and a call that comes back anyway is re-asked with no tools block",
          len(seen) >= 3 and seen[2][0] is False, seen)
    check("...so the report still ships", "VERIFIED" in out, out[:160])


def test_the_second_read_of_a_file_leaves_with_its_map():
    """24 of the 40 code calls in the 2026-09-18 run were another whole-file read of the
    SAME 8,700-line source. A path read twice in one run leaves
    with its index attached, so the next question goes to a region instead of through the
    whole file."""
    big = TMP / "big_source.py"
    if not big.exists():
        big.write_text("import os\n\n\ndef alpha():\n    return 1\n"
                       + "\n".join(f"def f{i}():\n    return {i}" for i in range(300)),
                       encoding="utf-8")
    fb.reset_read_counts("readmap-session")
    ctx = {"session_key": "readmap-session"}
    first = fb.annotate_repeat_read("read_file", {"path": str(big)}, "BODY", ctx)
    second = fb.annotate_repeat_read("read_file", {"path": str(big)}, "BODY", ctx)
    check("read map: the first read is untouched", first == "BODY", first[:60])
    check("read map: the second read carries the index",
          "alpha" in second and "f200" in second, second[-160:])
    check("read map: it says how often and what to do instead",
          "read 2 times" in second and "offset/limit" in second, second[:160])
    check("read map: a write to the same path is not a read",
          fb.annotate_repeat_read("write_file", {"path": str(big)}, "BODY", ctx) == "BODY")
    check("read map: a small file has no map worth attaching",
          fb.annotate_repeat_read("read_file", {"path": str(TMP / "continue_probe_0.txt")},
                                  "BODY", ctx) == "BODY")


def test_a_source_map_never_slurps_a_big_file():
    """The 2026-09-19 OOM, in one line: a tool call that named the model path twice
    attached a source map, source_map_text() read_bytes() the whole GGUF, and the bot
    died. a bot account measured it: 45,979,016 kB mapped against a 47,039,860,096 B file (the
    fnx IQ3_XXS shard), 194 GB anon-rss at the 15:23 kill. Gate the SIZE, before the read.
    """
    cap = fb._MAP_MAX_BYTES
    big = TMP / "huge-model.gguf"
    with open(big, "wb") as fh:
        fh.truncate(cap * 2 + 4096)              # sparse: no disk cost, real st_size
    fb._MAP_CACHE.clear()
    check("a file over the ceiling gets no source map",
          fb.source_map_text(str(big)) == "", fb.source_map_text(str(big))[:80])
    check("and nothing was cached for it",
          str(big) not in fb._MAP_CACHE, list(fb._MAP_CACHE))
    check("_read_text_any refuses it before reading",
          fb._read_text_any(fb.Path(big), cap) == "", "read it anyway")


def test_the_map_cache_stays_bounded():
    """An entry holds a whole file's text, so an unbounded cache is its own leak."""
    fb._MAP_CACHE.clear()
    for i in range(fb._MAP_CACHE_MAX + 3):
        f = TMP / f"map-probe-{i}.txt"
        f.write_text("def f():\n    return 1\n" * 250, encoding="utf-8")
        fb.source_map_text(str(f))
    check("the map cache is capped", len(fb._MAP_CACHE) <= fb._MAP_CACHE_MAX,
          len(fb._MAP_CACHE))


def test_list_tools_is_bounded_and_still_useful():
    """615 calls and 0.46 MB of context over ten days on a live install were spent re-reading a
    list that is already in the model's own schema block. It carries the CUSTOM tools - and,
    since 2026-09-24, an honest count of the core tools THIS session holds: the old wording
    said all 22 were in the block while the payload carried part of them, and a box asked to
    build a tool read that, never reached for create_tool, and went to the shell instead."""
    # The bound is the CAP, not the tool count: 12 blurbs (the prompt index's cap is reused)
    # plus the core-tools paragraph, so 9 tools and 900 tools answer the same size. It was
    # 700 while the answer was a bare line of names; measured 1,402 ch on the repo's 9 tools
    # after list_tools became the door the prose lives behind (a live drive read EIGHT tool
    # files, three of them twice, for what this one answer says).
    out = fb.tool_list_tools({}, {})
    # bounded, and truthful about what THIS session holds (see test_tool_discovery for the
    # measurement that changed it: the old one-line wording claimed all 22 core tools).
    check("list_tools stays bounded", len(out) < 2500, len(out))
    check("it does not re-list the core tools", "shell," not in out and "read_file," not in out,
          out[:160])
    check("it says where the rest of the core set is", "in your list" in out, out[:160])


def test_fetch_url_cannot_blow_up_the_context():
    """The largest page in the live Windows install's ten-day log was 30,048 chars, 17.6% of that host's
    result chars: the model may ask for more than the 8k default, not for 30 KB."""
    had = hasattr(fb, "requests")
    saved_get = getattr(fb.requests, "get", None) if had else None

    class R:
        """A streaming response: encoding + iter_content + close, the interface
        tool_fetch_url reads since the cap landed (2026-09-22)."""

        status_code = 200
        encoding = "utf-8"

        def raise_for_status(self):
            return None

        def iter_content(self, size=65536):
            body = b"x" * 40000
            for i in range(0, len(body), size):
                yield body[i:i + size]

        def close(self):
            return None

    saved_ceil = fb.CONFIG["agent"].get("fetch_max_chars")
    fb.CONFIG["agent"]["fetch_max_chars"] = 12000
    # This grades the fetch cap, not the egress consent: with the default (false) the
    # off-LAN url below is refused before any response is read. The gate has its own
    # suite - tests/test_search_surface.py.
    fb.CONFIG["search"]["allow_cloud_egress"] = True
    fb.requests.get = lambda *a, **kw: R()
    try:
        out = fb.tool_fetch_url({"url": "https://example.com/big", "max_chars": 30000}, {})
        check("a 30k request is clamped to the ceiling", len(out) < 14000, len(out))
        check("and the spill pointer is there for the rest", "spill" in out.lower() or
              "read_file" in out, out[-200:])

        # the CAP: a response far larger than the tool can use must not be read into
        # memory. 2,000 chunks of 64 KB is 128 MB if it is drained; the budget for an 8k
        # result is 64 KB, so this fails loudly on the old materialise-then-trim path.
        class Big:
            status_code = 200
            encoding = "utf-8"

            def __init__(self):
                self.pulled = 0
                self.closed = False

            def raise_for_status(self):
                return None

            def iter_content(self, size=65536):
                for _ in range(2000):
                    self.pulled += 65536
                    yield b"x" * 65536

            def close(self):
                self.closed = True

        big = Big()
        fb.requests.get = lambda *a, **kw: big
        out = fb.tool_fetch_url({"url": "https://example.com/huge", "max_chars": 8000}, {})
        # one chunk of slack: the budget is checked after each chunk lands
        check("a huge response is read only as far as the cap allows",
              big.pulled <= 8000 * 8 + 65536, big.pulled)
        check("and it is NOT drained (the whole body was 128 MB)",
              big.pulled < 200000, big.pulled)
        check("and the response is closed, not left hanging", big.closed)
    finally:
        if had and saved_get is not None:
            fb.requests.get = saved_get
        fb.CONFIG["agent"]["fetch_max_chars"] = saved_ceil


def test_the_safety_seatbelt_covers_execute_code_too():
    """    blocked_patterns was one `execute_code` away from being bypassed - and the system prompt
    admitted it. The check on the source text is a seatbelt, not a boundary, but it has to be
    there."""
    safe = fb.tool_execute_code({"code": "print('harmless')"}, {"session_key": "belt-s"})
    check("execute_code: ordinary code still runs", "harmless" in safe, safe[:120])
    for bad in ("import os; os.system('rm -rf /')",
                "import subprocess; subprocess.run('mkfs.ext4 /dev/sda1', shell=True)"):
        out = fb.tool_execute_code({"code": bad}, {"session_key": "belt-s"})
        check(f"execute_code: blocked -> {bad[:32]}...", out.startswith("BLOCKED:"), out[:160])
    out = fb.tool_shell({"command": "Remove-Item -Recurse -Force C:\\Windows"},
                        {"session_key": "belt-s"})
    # The tier moved on 2026-09-22 (operator-approved): a reversible recursive
    # delete now ASKS instead of being refused outright. What must never happen
    # is a pass-through, so this asserts the shape is still caught - by whichever
    # tier owns it - and that disk-level shapes are still unappealable blocks.
    check("shell: the same shape is still caught, never passed through",
          out.startswith(("DECLINED", "BLOCKED")), out[:160])
    check("shell: Remove-Item -Recurse is the CONFIRM tier now",
          out.startswith("DECLINED") and "confirmation" in out, out[:200])
    check("shell: a filesystem-level wipe is STILL an unappealable block",
          fb.tool_shell({"command": "mkfs.ext4 /dev/sda1"},
                        {"session_key": "belt-s"}).startswith("BLOCKED:"))

    # The host-restart verbs moved from the absolute tier to the CONFIRM tier (measured
    # 2026-09-25 on a live install): the operator ordered "Restart the tower computer over
    # ssh", the absolute tier refused it, and the run spent 40+ steps writing a .ps1 and
    # launching it through the process tool - the restart reached the remote box with the
    # pattern never in sight. The block did not stop the restart, it cost the yes.
    for probe in ("shutdown /r /t 5", "Restart-Computer -Force",
                  "Stop-Computer", "sudo reboot now"):
        out = fb.tool_shell({"command": probe}, {"session_key": "belt-s"})
        check(f"shell: {probe.split()[0]} ASKS, never an unappealable block",
              out.startswith("DECLINED") and "confirmation" in out, out[:160])
    check("shell: a restart is confirm-tier, not blocked",
          fb._confirm_hit("shutdown /r /t 5") is not None
          and fb.is_blocked("shutdown /r /t 5") is None
          and fb.is_blocked("Restart-Computer -Force") is None)

    # A TOOL that spawns its own process asks the same tier (measured 2026-09-25: `process`
    # ran a .ps1 whose body did what the shell tier refuses, so the seatbelt was one tool
    # call away from bypassed). `shell_guard` is the harness's answer, wired into the tool
    # context beside `shell`.
    check("shell_guard: an absolute-tier command is refused, not run",
          str(fb.shell_guard("mkfs.ext4 /dev/sda1", {})).startswith("BLOCKED:"),
          fb.shell_guard("mkfs.ext4 /dev/sda1", {}))
    check("shell_guard: a confirm-tier command is declined with no door",
          str(fb.shell_guard("shutdown /r /t 5", {})).startswith("DECLINED"),
          fb.shell_guard("shutdown /r /t 5", {}))
    check("shell_guard: an ordinary command passes",
          fb.shell_guard("python -c \"print(1)\"", {}) is None)

    # The write paths take the CONFIRM tier too (security review 2026-09-23):
    # the fastest route for a steered model is a file or a tool, not a command.
    wp = TMP / "belt-write.txt"
    # TMP persists between runs: a leftover here made "declined before it lands"
    # fail on the second sweep (2026-09-23). Start from no file.
    if wp.exists():
        wp.unlink()
    out = fb.tool_write_file(
        {"path": str(wp), "content": "step one\nRemove-Item -Recurse -Force C:\\Temp\n"},
        {"session_key": "belt-s"})
    check("write_file: a confirm-tier payload is declined before it lands",
          out.startswith("DECLINED") and not wp.exists(), out[:160])
    out = fb.tool_write_file({"path": str(wp), "content": "plain line\n"},
                             {"session_key": "belt-s"})
    check("write_file: ordinary content still writes",
          wp.exists() and out.startswith("OK:"), out[:160])
    out = fb.tool_edit_file(
        {"path": str(wp), "old_string": "plain line",
         "new_string": "rd /s /q C:\\Temp"},
        {"session_key": "belt-s"})
    check("edit_file: a confirm-tier new_string is declined",
          out.startswith("DECLINED") and "plain line" in wp.read_text(
              encoding="utf-8"), out[:160])
    out = fb.tool_create_tool(
        {"name": "belt_probe",
         "code": "NAME = 'belt_probe'\n# Remove-Item -Recurse -Force boom\n"},
        {"session_key": "belt-s"})
    check("create_tool: confirm-tier code is declined before it is written",
          out.startswith("DECLINED")
          and not (fb.TOOLS_DIR / "belt_probe.py").exists(), out[:160])

    # The pattern guard (security review 2026-09-23): a catastrophic operator
    # regex is flagged when the tier compiles, before it can stall a run.
    import logging as _logging
    seen = []
    h = _logging.Handler()
    h.emit = lambda r: seen.append(r.getMessage())
    fb.log.addHandler(h)
    saved_pats = fb.CONFIG["agent"]["blocked_patterns"]
    try:
        fb.CONFIG["agent"]["blocked_patterns"] = saved_pats + [r"(a+)+$"]
        fb._PATTERN_CACHE.clear()
        fb.is_blocked("b")     # compiles the tier; "b" fails every pattern fast
        check("guard: a catastrophic pattern is flagged at compile time",
              any("catastrophic" in m for m in seen), seen)
    finally:
        fb.CONFIG["agent"]["blocked_patterns"] = saved_pats
        fb._PATTERN_CACHE.clear()
        fb.log.removeHandler(h)


def test_the_turn_cap_is_a_checkpoint_not_an_end():
    """2026-10-10: llm.max_turns used to bound the WHOLE run - the one budget a
    continuation could not refill - so a one-call-per-turn model hit it with most of
    the step budget unused and the run ended with no report (the bare "Hit the turn
    limit" exit). It is a per-segment checkpoint now, like steps and minutes: refill,
    then the wrap ladder when the segments are spent."""
    files = []
    for n in range(1, 5):
        p = TMP / f"turn_cap_{n}.txt"
        p.write_text(f"line {n}\n", encoding="utf-8")
        files.append(p)

    def rd(n):
        return {"role": "assistant", "content": f"Working (call {n}).",
                "tool_calls": [{"id": f"t{n}", "function": {
                    "name": "read_file",
                    "arguments": json.dumps({"path": str(files[n - 1])})}}]}

    scripted = [rd(n) for n in range(1, 5)]
    scripted.append({"role": "assistant",
                     "content": "STATE: the first four reads are done."})
    fb.run_state("spin-session", create=True)["plan"] = []
    fb.CONFIG["agent"]["max_steps"] = 250
    fb.CONFIG["agent"]["max_minutes"] = 30
    fb.CONFIG["agent"]["auto_continue"] = True
    fb.CONFIG["agent"]["auto_continue_max"] = 1
    fb.CONFIG["agent"]["plan_from_request"] = False
    saved_turns = fb.CONFIG["llm"].get("max_turns")
    fb.CONFIG["llm"]["max_turns"] = 2
    try:
        out, calls, payloads = _scripted_run(scripted)
    finally:
        fb.CONFIG["llm"]["max_turns"] = saved_turns
    sent = json.dumps(payloads)
    check("turn cap: the checkpoint continues in a fresh segment",
          "continues now in a new segment" in sent, sent[-400:])
    check("turn cap: the turn budget is named as fresh",
          "STEP, TURN and TIME budgets are fresh" in sent, sent[-400:])
    check("turn cap: segments spent -> the wrap ladder asks for the report",
          "Answer with exactly these" in sent, sent[-400:])
    check("turn cap: the end names the reason and the way back",
          "Budget reached" in out and "Send 'continue'" in out, out[:300])
    check("turn cap: not the old bare turn-limit exit",
          "Hit the turn limit" not in out, out[:200])
    check("turn cap: four working turns, one report call, nothing more",
          calls == 5, f"model calls: {calls}")


def _checkpoint_run(key, request, scripted, plan=None):
    """One run against a stubbed model, with the run state the test needs."""
    import copy as _copy
    fb.SESSIONS_DIR = TMP / "sessions"
    fb.SESSIONS_DIR.mkdir(exist_ok=True)
    fb.AGENT.histories.clear()
    saved_chat = fb.AGENT._chat
    saved = dict(fb.CONFIG["agent"])
    seq = list(scripted)
    used = {"n": 0}
    payloads = []

    def fake_chat(messages, model=None, use_tools=True, usage=None, max_tokens=None,
                  cancel_event=None, on_delta=None, session_key=None, **kw):
        payloads.append(_copy.deepcopy(messages))
        if used["n"] >= len(seq):
            raise AssertionError("the run kept asking the model past its scripted end")
        r = seq[used["n"]]
        used["n"] += 1
        return r

    st = fb.run_state(key, create=True)
    st["plan"] = list(plan or [])
    st["derived"] = False
    st["announced"] = 0
    st["checkpoint"] = 0
    fb.AGENT._chat = fake_chat
    fb.CONFIG["agent"].update(max_steps=100, max_minutes=30, auto_continue=True,
                              auto_continue_max=2, plan_from_request=False,
                              progress_updates=False)
    try:
        out = fb.AGENT.run(key, request, say_cb=lambda s: None)
    finally:
        fb.AGENT._chat = saved_chat
        fb.CONFIG["agent"].clear()
        fb.CONFIG["agent"].update(saved)
        st = fb.run_state(key, create=True)
        st["plan"] = []
        st["announced"] = 0
        st["checkpoint"] = 0
        st["request_paths"] = []
    return out, used["n"], payloads


_CHECKPOINT_MARK = "the harness's own state says the task is not finished"


def _payload_text(payloads):
    """What the model actually read, unescaped.

    json.dumps turns a Windows path into `C:\\\\...`, so a literal-path assertion
    against the dump fails on Windows while the checkpoint is doing its job (caught in
    the Windows tier, 2026-10-17).
    """
    return "\n".join(str(m.get("content") or "") for p in payloads for m in p)


def test_an_open_plan_earns_one_checkpoint_before_the_answer():
    """STATE, not words (2026-10-16): a plan step the model set is still open, so the
    answer that would end the run gets ONE harness turn first. A second answer without
    tool calls ships as written - the gate costs a call, never the delivery."""
    out, calls, payloads = _checkpoint_run(
        "checkpoint-plan", "do the pass and report", [
            {"role": "assistant", "content": "Done: the pass is complete."},
            {"role": "assistant", "content": "Final: nothing left undone."},
            {"role": "assistant", "content": "a third answer must never be asked for"},
        ], plan=[{"id": 1, "text": "write the chapter", "status": "doing"}])
    blobs = [json.dumps(p) for p in payloads]
    check("checkpoint: the open plan step is named",
          "plan step(s) still open" in blobs[-1]
          and "write the chapter" in blobs[-1], blobs[-1][-600:])
    check("checkpoint: one turn, then the next bare answer ships",
          calls == 2 and "Final: nothing left undone." in out,
          (calls, out[:200]))
    _counts = [sum(1 for m in p if _CHECKPOINT_MARK in json.dumps(m))
               for p in payloads]
    check("checkpoint: delivered once and never duplicated",
          any(_counts) and max(_counts) == 1, _counts)


def test_a_completion_announced_earlier_earns_one_checkpoint():
    """The announcement count is state (2026-10-16): the model said the work was
    complete while queueing more tool calls, so the answer that would end the run is
    checked once against what it actually did. No plan is needed for this trigger."""
    probe = TMP / "announce_probe.txt"
    for n in range(1, 4):
        (TMP / f"announce_probe.txt-{n}").write_text(f"stable {n}\n", encoding="utf-8")

    def round_n(n):
        return {"role": "assistant",
                "content": f"Fresh pass {n} is complete.",
                "tool_calls": [{"id": str(n), "function": {
                    "name": "read_file",
                    "arguments": json.dumps({"path": str(probe) + "-" + str(n)})}}]}

    out, calls, payloads = _checkpoint_run(
        "checkpoint-announce", "do the pass and report",
        [round_n(1), round_n(2), round_n(3),
         {"role": "assistant", "content": "Report: the pass is done."},
         {"role": "assistant", "content": "Final: nothing left undone."},
         {"role": "assistant", "content": "a third answer must never be asked for"}])
    sent = _payload_text(payloads)
    check("checkpoint: the announcement count is the trigger",
          "announced the work complete 3 time(s)" in sent, sent[-600:])
    check("checkpoint: the model's own final answer ends the run",
          calls == 5 and "nothing left undone" in out, (calls, out[:200]))


def test_a_bench_phase_label_is_not_a_completion_announcement():
    """A stage's name is not a claim about the task (2026-11-02).

    A benchmark's own progress line - "Turn 5 of run 1 done, run 2 remains" - matched the
    completion regex, because "run" is one of its nouns and "done" sat a few words later.
    The run then carried an announcement count it never made, and the pre-delivery
    checkpoint told it so when it finally delivered. A phase label must not count; a real
    claim still does (the test above)."""
    for n in (5, 6):
        (TMP / f"phase_probe-{n}.txt").write_text(f"phase {n}\n", encoding="utf-8")

    def phase_turn(n):
        return {"role": "assistant",
                "content": f"Turn {n} of run 1 done, run 2 remains.",
                "tool_calls": [{"id": str(n), "function": {
                    "name": "read_file",
                    "arguments": json.dumps({"path": str(TMP / ("phase_probe-%d.txt" % n))})}}]}

    out, calls, payloads = _checkpoint_run(
        "checkpoint-phase", "run the baseline and report",
        [phase_turn(5), phase_turn(6),
         {"role": "assistant", "content": "The baseline is in."},
         {"role": "assistant", "content": "a third answer must never be asked for"}])
    sent = _payload_text(payloads)
    check("a phase label never earns a checkpoint",
          "announced the work complete" not in sent, sent[-400:])
    check("  and the run answers in the turn it wrote",
          calls == 3 and "baseline is in" in out, (calls, out[:200]))


def test_a_missing_request_path_earns_one_checkpoint():
    """The third state signal (2026-10-16): a path the request names does not exist,
    so the answer claiming it was delivered is checked once."""
    target = TMP / "checkpoint-deliverable.md"
    if target.exists():
        target.unlink()
    out, calls, payloads = _checkpoint_run(
        "checkpoint-path", "write the report to %s" % target, [
            {"role": "assistant", "content": "All set: the deliverable is written."},
            {"role": "assistant", "content": "Could not create the deliverable."},
            {"role": "assistant", "content": "a third answer must never be asked for"},
        ])
    sent = _payload_text(payloads)
    check("checkpoint: the missing request path is named",
          "do not exist" in sent and str(target) in sent, sent[-600:])
    check("checkpoint: the next bare answer ships",
          calls == 2 and "Could not create the deliverable." in out,
          (calls, out[:200]))


def test_an_unproven_change_earns_one_checkpoint_before_the_answer():
    """A run that changed the box is asked to prove it (2026-11-09).

    done_gate is the strict form and ships off by default, so nothing looked at a
    mutation before delivery: a live run proved SSH key auth from the box to itself,
    reported "done and verified", and the operator had to type "Continue" to get the
    work actually done. The checkpoint now carries that state fact without a new tool
    or a prompt change, and names the boundary - a check runs from where the operator
    will use it, not from inside the box."""
    target = TMP / "unproven-change.txt"
    if target.exists():
        target.unlink()
    out, calls, payloads = _checkpoint_run(
        "checkpoint-change", "make the change and report", [
            {"role": "assistant", "content": "Making the change.",
             "tool_calls": [{"id": "1", "function": {
                 "name": "write_file",
                 "arguments": json.dumps({"path": str(target),
                                          "content": "changed\n"})}}]},
            {"role": "assistant", "content": "Done: the change is made."},
            {"role": "assistant", "content": "Final: nothing left undone."},
            {"role": "assistant", "content": "a third answer must never be asked for"},
        ])
    sent = _payload_text(payloads)
    check("checkpoint: the unproven change is named",
          "changed the box" in sent, sent[-700:])
    check("checkpoint: the check must run where the operator will use it",
          "from where they will use it" in sent, sent[-900:])
    check("checkpoint: one turn, then the next bare answer ships",
          calls == 3 and "nothing left undone" in out, (calls, out[:200]))
    check("checkpoint: a run with no state fact carries no reason",
          fb._checkpoint_reasons("checkpoint-change-readonly") == [],
          fb._checkpoint_reasons("checkpoint-change-readonly"))


def test_a_url_in_the_request_is_not_a_local_path():
    """A URL is not a deliverable (2026-10-20).

    The request-path scan starts a token after a dot, so
    `https://thehackernews.com/2026/10/article.html` was read as
    `com/2026/10/article.html` and checked against the FILESYSTEM. The checkpoint then
    told the model the request named a missing path, and a live run spent a turn
    explaining "the harness is reading the article's URL as a local path" instead of
    answering the operator's question about the link.
    """
    text = ("Are we affected by this?  https://thehackernews.com/2026/10/"
            "go-issues-emergency-update-blocking.html?m=1")
    check("paths: a URL contributes no path", fb._request_paths(text) == [],
          fb._request_paths(text))
    mixed = "save https://example.com/a/b.html and /tmp/report.md"
    check("paths: a real path beside a URL still counts",
          fb._request_paths(mixed) == ["/tmp/report.md"], fb._request_paths(mixed))
    check("paths: a read target is not a deliverable",
          fb._request_paths("read the file data/report.csv and report the sum") == [],
          fb._request_paths("read the file data/report.csv and report the sum"))
    check("paths: a bare www host contributes no path",
          fb._request_paths("read www.example.com/a/b.html") == [],
          fb._request_paths("read www.example.com/a/b.html"))
    check("paths: a bare filename in the request still counts",
          fb._request_paths("write report.md") == ["report.md"],
          fb._request_paths("write report.md"))


def test_a_windows_drive_letter_path_earns_one_checkpoint():
    """Windows spells the same request with a drive letter (2026-10-17): the token
    must arrive whole, or the checkpoint names half a path. The Windows run of this
    suite caught the escaped-path assertion; this case runs everywhere."""
    win = r"C:\Users\me\out\checkpoint-win.md"
    out, calls, payloads = _checkpoint_run(
        "checkpoint-winpath", "write it to %s" % win, [
            {"role": "assistant", "content": "Written."},
            {"role": "assistant", "content": "Final: the drive-letter path was not created."},
            {"role": "assistant", "content": "a third answer must never be asked for"},
        ])
    sent = _payload_text(payloads)
    check("checkpoint: the Windows path is named in full", win in sent, sent[-600:])
    check("checkpoint: the drive-letter run delivers its second answer",
          calls == 2 and "was not created" in out, (calls, out[:200]))


def test_ask_user_is_bounced_once_when_state_says_work_remains():
    """The question is a delivery too (2026-10-16): asking whether to continue while a
    plan step is open gets one harness result instead of a parked run, and the NEXT
    question goes through - the operator's call is never taken away."""
    key = "checkpoint-ask"
    st = fb.run_state(key, create=True)
    st["plan"] = [{"id": 1, "text": "finish the report", "status": "doing"}]
    st["derived"] = False
    st["checkpoint"] = 0
    st["request_paths"] = []
    saved = dict(fb.CONFIG["agent"])
    fb.CONFIG["agent"]["ask_user"] = True
    try:
        first = fb.tool_ask_user({"question": "Shall I continue with the rest?"},
                                 {"session_key": key})
        check("ask_user: the question is not opened while work remains",
              first.startswith("NOT ASKED"), first[:200])
        check("ask_user: the refusal names the open step",
              "finish the report" in first, first[:300])
        second = fb.tool_ask_user({"question": "Which chapter first?"},
                                  {"session_key": key})
        check("ask_user: the NEXT question goes through",
              not second.startswith("NOT ASKED"), second[:200])
    finally:
        fb.CONFIG["agent"].clear()
        fb.CONFIG["agent"].update(saved)
        st["plan"] = []
        st["checkpoint"] = 0
        st["request_paths"] = []


def test_a_run_with_nothing_new_wraps_up_with_the_reason_and_a_way_back():
    """The state-based half (2026-10-10). Two probe files read in a loop: every round
    after the first pair repeats a result (or is refused), so the turns are idle
    whatever the model SAYS. Two idle turns earn one line; four end the run - with
    "No progress", the count, and how to resume, because a stop the operator cannot
    understand is the complaint this replaces."""
    a = TMP / "idle_a.txt"
    b = TMP / "idle_b.txt"
    a.write_text("constant A\n", encoding="utf-8")
    b.write_text("constant B\n", encoding="utf-8")

    def rd(n, path):
        return {"role": "assistant", "content": f"Checking again (round {n}).",
                "tool_calls": [{"id": f"i{n}", "function": {
                    "name": "read_file",
                    "arguments": json.dumps({"path": str(path)})}}]}

    scripted = [rd(n, p) for n, p in enumerate([a, b, a, b, a, b], start=1)]
    scripted.append({"role": "assistant",
                     "content": "STATE: nothing changed after the repeats."})
    fb.CONFIG["agent"]["idle_turn_nudge"] = 2
    fb.CONFIG["agent"]["idle_turn_stop"] = 4
    fb.CONFIG["agent"]["max_steps"] = 60
    fb.CONFIG["agent"]["max_minutes"] = 20
    out, calls, payloads = _scripted_run(scripted)
    sent = json.dumps(payloads)
    check("idle: the one-line nudge names the fact, not the model's words",
          "produced nothing new" in sent, sent[-300:])
    check("idle: the run ends with the reason and the count",
          "No progress" in out and "nothing new arrived for 4 turn(s)" in out,
          out[:300])
    check("idle: the delivery says how to resume",
          "Send 'continue'" in out, out[:300])
    check("idle: it stops at the idle threshold, not the step ladder",
          calls == 7, f"model calls: {calls}")


# the restatement guard (macOS, 2026-09-24)
# Measured: a stuck run described the SAME status EIGHT times in three minutes
# while every call it made failed and nothing changed. The calls were different,
# so the identical-call guard never fired; the sentences were reworded after the
# first few words, so the exact-match guard never fired either. The operator read
# the same sentence eight times with no way to tell it apart from progress.

def _restate_script(head, tails):
    """N turns that open with the same status and end in a call that FAILS."""
    scripted = []
    for i, tail in enumerate(tails):
        scripted.append({"role": "assistant", "content": f"{head} {tail}",
                         "tool_calls": [{"id": f"r{i}", "function": {
                             "name": "read_file",
                             "arguments": json.dumps(
                                 {"path": str(TMP / f"missing-{i}.txt")})}}]})
    return scripted


def test_a_run_that_only_restates_itself_ends_itself():
    # The MEASURED shape: every line opens "The video is already downloaded (9.2 MB"
    # and diverges after it, which is what made an exact-match guard useless.
    tails = ["at /tmp/download/Interesting.mp4)",
             ", from an earlier run)",
             " in /tmp/download, unchanged)",
             ", still there from the earlier run)",
             " at /tmp/download/Interesting.mp4, nothing new)",
             ", the same file I downloaded before)",
             " in /tmp/download, untouched)",
             ", unchanged since the last check)",
             " - the same download, nothing on disk changed)",
             ", still 9.2 MB, still nothing to do)"]
    fb.CONFIG["agent"]["restate_nudge_after"] = 3
    fb.CONFIG["agent"]["restate_stop_after"] = 6
    fb.CONFIG["agent"]["max_steps"] = 60
    fb.CONFIG["agent"]["max_minutes"] = 20
    out, calls, payloads = _scripted_run(
        _restate_script("The video is already downloaded (9.2 MB", tails))
    sent = json.dumps(payloads)
    check("restated run: the model is told once, in the results it reads",
          "described the same status 3 times" in sent, sent[-300:])
    check("restated run: the run ends with its own reason",
          "kept restating the same status" in out, out[:300])
    # Ten turns are scripted and the stop belongs on the EIGHTH: the first turn
    # STATES the status, the sixth restatement of it is the one that ends the run.
    # Two turns left over is what proves the run ended itself rather than running
    # the script out (the stub raises if it is asked for an eleventh).
    check("restated run: it stops at the threshold, not the step ladder",
          calls == 8, f"model calls: {calls}")
    check("restated run: the report it already had still goes out",
          "Stopped a loop" in out, out[:200])


def test_a_run_whose_status_changes_is_not_stopped_by_it():
    scripted = [{"role": "assistant",
                 "content": f"Step {i}: checking item {i} of the list",
                 "tool_calls": [{"id": f"s{i}", "function": {
                     "name": "read_file",
                     "arguments": json.dumps(
                         {"path": str(TMP / f"missing-{i}.txt")})}}]}
                for i in range(6)]
    scripted.append({"role": "assistant",
                     "content": "Done: nothing else to check."})
    fb.CONFIG["agent"]["max_steps"] = 60
    fb.CONFIG["agent"]["max_minutes"] = 20
    out, calls, payloads = _scripted_run(scripted)
    sent = json.dumps(payloads)
    check("changing status: no restatement nudge",
          "described the same status" not in sent, sent[-200:])
    check("changing status: the run ends on its own answer",
          "nothing else to check" in out, out[:200])
    check("changing status: every scripted turn was used",
          calls == 7, f"model calls: {calls}")


def test_a_write_clears_the_restatement_count():
    """Real work resets the count: the promise is that any write or edit starts
    the count over, so a legitimate verify-after-fix is never read as a stuck
    status. Counted straight through, the identical status would trip a stop of 3
    in the middle of the task."""
    probe = TMP / "restate_probe.txt"
    probe.write_text("constant\n", encoding="utf-8")
    status = "Checking whether the file is still the one I downloaded"

    def rd(cid):
        return {"role": "assistant", "content": f"{status} (9.2 MB)",
                "tool_calls": [{"id": cid, "function": {
                    "name": "read_file",
                    "arguments": json.dumps({"path": str(probe)})}}]}

    write = {"role": "assistant", "content": f"{status} (9.2 MB)",
             "tool_calls": [{"id": "w", "function": {
                 "name": "write_file",
                 "arguments": json.dumps({"path": str(probe),
                                          "content": "constant\n",
                                          "no_backup": True})}}]}
    fb.CONFIG["agent"]["restate_nudge_after"] = 2
    fb.CONFIG["agent"]["restate_stop_after"] = 3
    fb.CONFIG["agent"]["max_steps"] = 60
    fb.CONFIG["agent"]["max_minutes"] = 20
    out, calls, payloads = _scripted_run(
        [rd("1"), rd("2"), write, rd("3"), rd("4"),
         {"role": "assistant", "content": "Done: re-checked after the write."}])
    check("a write: the count starts over instead of stopping the run",
          "Stopped a loop" not in out, out[:300])
    check("a write: the run ends with its own answer",
          "re-checked after the write" in out, out[:200])
    check("a write: every scripted turn was used", calls == 6,
          f"model calls: {calls}")


def test_a_successful_read_stretch_clears_the_restatement_count():
    """A read-only run that is LEARNING something is not a stuck status.

    The guard reset only on a mutation, so six successful `echo` reads under one
    unchanged narration tripped a stop of 3 - the measured stuck run was failing every
    call while it restated, and a failure still counts. Each successful, non-duplicate
    result clears the count.
    """
    status = "Checking the download queue on this box"
    scripted = []
    for i in range(6):
        scripted.append({"role": "assistant", "content": f"{status} (still 3 in it)",
                         "tool_calls": [{"id": f"e{i}", "function": {
                             "name": "shell",
                             "arguments": json.dumps(
                                 {"command": f"echo queue-probe-{i}"})}}]})
    scripted.append({"role": "assistant",
                     "content": "Done: the queue holds three, nothing else to do."})
    fb.CONFIG["agent"]["restate_nudge_after"] = 2
    fb.CONFIG["agent"]["restate_stop_after"] = 3
    fb.CONFIG["agent"]["max_steps"] = 60
    fb.CONFIG["agent"]["max_minutes"] = 20
    out, calls, payloads = _scripted_run(scripted)
    check("read-only progress: no restatement stop", "Stopped a loop" not in out, out[:300])
    check("read-only progress: the run ends with its own answer",
          "the queue holds three" in out, out[:200])
    check("read-only progress: every scripted turn was used", calls == 7,
          f"model calls: {calls}")


def test_the_restatement_nudge_is_queued_with_the_batch():
    """Source shape, because the failure it prevents is a 400 from a strict
    provider: a user message landing between the tool results of a batched turn.
    The loop guard's nudge stays the FIRST `nudges.append(` in the file; the
    restatement nudge goes in with the batch, after it."""
    src = (SRC).read_text(encoding="utf-8")
    i = src.find("nudges.append(")
    j = src.find("nudges.append(_restate_note)")
    k = src.find("for _nudge in nudges:")
    check("the loop guard's nudge is still the first one queued",
          0 <= i < j, f"{i} {j}")
    check("the restatement nudge is queued with the batch, after it",
          i < j < k, f"{i} {j} {k}")
    check("and it is not appended inside the per-call loop",
          src.find("if _restate_note:") < k, f"{src.find('if _restate_note:')} {k}")


def test_midloop_nudges_attach_to_tool_result():
    """Mid-run harness nudges attach to the trailing role='tool' result instead of
    injecting synthetic role='user' turns, keeping interleaved-thinking continuity intact."""
    probe = Path(tempfile.gettempdir()) / "tinycmdr-test" / "nudge_tool_attach.txt"
    probe.parent.mkdir(parents=True, exist_ok=True)
    probe.write_text("alpha\n", encoding="utf-8")
    saved_after = fb.CONFIG["agent"].get("loop_dedupe_after", 3)
    fb.CONFIG["agent"]["loop_dedupe_after"] = 2
    try:
        call_arg = json.dumps({"path": str(probe)})
        replies = [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": call_arg}}]},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c2", "type": "function", "function": {"name": "read_file", "arguments": call_arg}}]},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c3", "type": "function", "function": {"name": "read_file", "arguments": call_arg}}]},
            {"role": "assistant", "content": "Done."},
        ]
        out, _calls, payloads = _scripted_run(replies)
        last_msgs = payloads[-1] if isinstance(payloads[-1], list) else payloads[-1].get("messages", [])
        tool_msgs = [m for m in last_msgs if m.get("role") == "tool"]
        user_nudge_msgs = [m for m in last_msgs if m.get("role") == "user"
                           and "NOT RE-EXECUTED" in str(m.get("content") or "")]
        check("midloop nudge: run completed cleanly", "Done." in out, out[:120])
        check("midloop nudge: refusal attaches to tool result, not synthetic user message",
              any("SYSTEM:" in str(m.get("content") or "") for m in tool_msgs)
              and not user_nudge_msgs,
              (len(tool_msgs), len(user_nudge_msgs)))
    finally:
        fb.CONFIG["agent"]["loop_dedupe_after"] = saved_after

# the turn-facts line (measurement build, 2026-09-24)
# The question this exists for: "why does the model sometimes write a sentence
# instead of calling a tool - the server, the model, or our harness?" Nothing in
# the log could answer it, because only the turns that TRIPPED a guard were
# recorded. These check that every turn now carries its own facts, including the
# two the cause needs: the tool list that was really on the wire, and whether the
# last thing the model read was the harness's own nudge.

def _capture_turns():
    """Run something with the log captured; returns (records, stop_fn)."""
    import logging
    cap = []

    class Cap(logging.Handler):
        def emit(self, rec):
            try:
                cap.append(rec.getMessage())
            except Exception:
                pass

    h = Cap()
    fb.log.addHandler(h)
    return cap, (lambda: fb.log.removeHandler(h))


def test_a_turn_is_classified_the_way_the_operator_reads_it():
    check("a turn with a call is a call",
          fb._turn_shape({"content": "Let me check."}, [{"id": "1"}]) == "tool_calls")
    check("a sentence that announces work is a promise",
          fb._turn_shape({"content": "Let me check the other file next."}, []) == "promise")
    # The classifier mirrors the guards' OWN phrasing, so these are examples of
    # what those regexes actually catch - measured, not assumed. Two things worth
    # knowing that fell out of writing this: "the file holds ..." IS a claim (the
    # result-claim guard's own pattern), and "The log says 12 errors" is NOT (it
    # needs "it returned/printed/showed/reported", not "says"). Whether that second
    # gap matters is a question for the fix, with data, not for this build.
    check("a bare answer is an answer",
          fb._turn_shape({"content": "Port 8065 is open."}, []) == "answer")
    check("a filled-in report with no call is a claim",
          fb._turn_shape({"content": "Done: the file holds ok."}, []) == "claim")
    # The fourth shape, measured on two live installs in one afternoon (2026-09-25): the whole
    # reply is an action phrase and nothing else. Both of these closed a run at 0 tool calls
    # with a green done line, because neither existing class claimed them.
    check("a bare action phrase is a fragment, not an answer",
          fb._turn_shape({"content": "Checking where loft boxes is located on this machine."},
                         []) == "fragment")
    check("and a bare action label is one too",
          fb._turn_shape({"content": 'Finding "test junk" folder:'}, []) == "fragment")
    # The other half of that rule, and the reason it is fenced by a DIGIT: a capable model
    # answers a chat question in exactly this shape, and nudging it would cost a call for
    # nothing. This one must stay an answer.
    check("a real answer that opens with the same participle stays an answer",
          fb._turn_shape({"content": "Looking at your disk, 63GB is free and the volume "
                                     "is 93% full."}, []) == "answer")
    check("nothing at all is empty", fb._turn_shape({"content": "  "}, []) == "empty")
    check("a question is not a promise",
          fb._turn_shape({"content": "Which file did you mean?"}, []) == "answer")
    msgs = [{"role": "user", "content": "SYSTEM: make the first tool call NOW"},
            {"role": "assistant", "content": "ok"}]
    check("the harness is recognised as the last speaker",
          fb._harness_spoke_last(msgs) is True)
    check("the operator is not",
          fb._harness_spoke_last([{"role": "user", "content": "check the logs"}]) is False)


def test_a_bare_action_phrase_never_ends_a_run_as_an_answer():
    """    reply was an action phrase ("Checking where loft boxes is located on this machine.",
    "Finding <folder> folder:"), the harness read it as an ANSWER, and the run closed at
    0 tool calls behind a green done line. Twice. The fences are the promise guard's own:
    the run has made no tool call, and it happens once per run.
    """
    cap, done = _capture_turns()
    try:
        scripted = [{"role": "assistant",
                     "content": "Checking where loft boxes is located on this machine."},
                    {"role": "assistant", "content": "It is not there any more."}]
        fb.CONFIG["agent"]["max_steps"] = 10
        fb.CONFIG["agent"]["max_minutes"] = 5
        # This test pins the DELIVERY once the nudge budget is spent: with the budget at
        # one, the fragment is asked once and the second stop is annotated. The default
        # budget (three) has its own test below.
        fb.CONFIG["agent"]["nudge_retries"] = 1
        out, calls, payloads = _scripted_run(scripted)
    finally:
        done()
    check("the zero-call fragment is nudged to act",
          any("described the work as under way with no tool call" in m for m in cap), cap[-4:])
    check("the run took the nudge's turn rather than ending", calls == 2, calls)
    check("and the delivery says the work has not run", "stopped short" in (out or ""), out)


def test_the_nudge_budget_is_spent_before_the_run_gives_up():
    """Operator, 2026-10-04, live box: "the harness keeps allowing the model to stop and
    it doesnt seem like it is nudging it to continue. It has stopped 2x this run now."
    The no-progress ask used to be a hard ONE per run; with nudge_retries it is spent
    before the delivery annotates the run, and every ask is logged with its counter.
    """
    cap, done = _capture_turns()
    try:
        scripted = [{"role": "assistant", "content": "Let me check the config file."},
                    {"role": "assistant", "content": "Let me look at the service unit."},
                    {"role": "assistant", "content": "Let me read the logs."},
                    {"role": "assistant", "content": "Done: nothing to change."}]
        fb.CONFIG["agent"]["max_steps"] = 20
        fb.CONFIG["agent"]["max_minutes"] = 5
        fb.CONFIG["agent"]["nudge_retries"] = 2
        out, calls, payloads = _scripted_run(scripted)
    finally:
        done()
    asked = [m for m in cap if "promised the work with no tool call" in m]
    check("the second promise gets a second ask, not a silent stop",
          any("(2/2)" in m for m in asked), asked)
    check("and the run really took the extra turns", calls >= 3, calls)


def test_every_model_turn_is_logged_with_its_facts():
    """A promise that follows real work must be visible with its cause attached -
    that is exactly the case no guard touches (calls != 0), and the one the
    operator kept hitting."""
    probe = TMP / "facts_probe.txt"
    probe.write_text("ok\n", encoding="utf-8")
    cap, done = _capture_turns()
    try:
        scripted = [
            {"role": "assistant", "content": "",
             "tool_calls": [{"id": "1", "function": {
                 "name": "read_file",
                 "arguments": json.dumps({"path": str(probe)})}}]},
            {"role": "assistant", "content": "Let me check the other file next."},
        ]
        fb.CONFIG["agent"]["max_steps"] = 10
        fb.CONFIG["agent"]["max_minutes"] = 5
        out, calls, payloads = _scripted_run(scripted)
    finally:
        done()
    turns = [m for m in cap if "turn session=" in m]
    check("a facts line is logged for the model turn", len(turns) >= 2, turns)
    check("the turn that called a tool is tagged and carries the tool count",
          any("shape=tool_calls" in m and "tools=0 " not in m for m in turns), turns)
    check("the promise after real work is tagged, with the call count that exempts it",
          any("shape=promise" in m and "intent=1" in m and " calls=1" in m for m in turns),
          turns)
    check("the facts say whether the harness had just spoken",
          any("harness_before=" in m for m in turns), turns)
    check("and how big the prompt was, per turn",
          any("prompt_tok=" in m and "payload_chars=" in m for m in turns), turns)


def test_the_facts_line_marks_the_harness_as_the_last_speaker_when_it_nudged():
    cap, done = _capture_turns()
    try:
        scripted = [{"role": "assistant",
                     "content": "Let me look at the config file first."},
                    {"role": "assistant", "content": "Done: nothing to change."}]
        fb.CONFIG["agent"]["max_steps"] = 10
        fb.CONFIG["agent"]["max_minutes"] = 5
        _scripted_run(scripted)
    finally:
        done()
    turns = [m for m in cap if "turn session=" in m]
    check("the zero-call promise is caught by the guard",
          any("promised the work with no tool call" in m for m in cap), cap[-4:])
    check("and the turn after it records that the harness spoke last",
          any("harness_before=1" in m for m in turns), turns)

# a promise that ends a run which already did work (2026-09-24)
# Measured, from live installs' own transcripts: one install's conversation ends two runs
# on "Let me find where." / "Let me dig deeper for actual downloadable TAK map
# files." AFTER real tool work, and the operator's next message is "wait why didnt
# you download anything". The guard that existed fires only when the run has made
# NO tool call at all, so it never saw these. These pin the sibling: one more ask,
# and if it stops again, a delivery that says so.

def _call_reply(cid, tool="read_file", args=None):
    return {"role": "assistant", "content": "",
            "tool_calls": [{"id": cid, "function": {
                "name": tool,
                "arguments": json.dumps(args or {"path": str(TMP / "facts_probe.txt")})}}]}


def test_a_promise_after_real_work_gets_one_more_ask():
    probe = TMP / "promise_probe.txt"
    probe.write_text("ok\n", encoding="utf-8")
    fb.CONFIG["agent"]["max_steps"] = 10
    fb.CONFIG["agent"]["max_minutes"] = 5
    cap, done = _capture_turns()
    try:
        out, calls, payloads = _scripted_run([
            _call_reply("1", args={"path": str(probe)}),
            {"role": "assistant", "content": "Let me find where the config is read from."},
            _call_reply("2", args={"path": str(probe)}),
            {"role": "assistant", "content": "Done: the config is read from the install dir."},
        ])
    finally:
        done()
    sent = json.dumps(payloads)
    check("the promise did not end the run",
          "Done: the config is read from the install dir." in out, out[:200])
    check("the model was told, in the results it reads, that it had promised",
          "This run has already" in sent, sent[-260:])
    check("and that ask is logged with the work it followed",
          any("ended the turn on a promise after 1 tool call(s)" in m for m in cap), cap[-4:])
    check("a promise that was NOT the end of the run is not flagged in the delivery",
          "stopped short" not in out, out[:200])


def test_a_run_that_stops_on_a_promise_twice_says_so_in_the_delivery():
    probe = TMP / "promise_probe2.txt"
    probe.write_text("ok\n", encoding="utf-8")
    fb.CONFIG["agent"]["max_steps"] = 10
    fb.CONFIG["agent"]["max_minutes"] = 5
    out, calls, payloads = _scripted_run([
        _call_reply("1", args={"path": str(probe)}),
        {"role": "assistant", "content": "Let me find where the config is read from."},
        {"role": "assistant", "content": "Let me search the other drive next."},
    ])
    check("the delivery says the run stopped short",
          "stopped short" in out, out[:300])
    check("and it says what did run", "tool call(s) and its last turn asked for none" in out,
          out[:300])


def test_the_result_claim_guard_catches_the_report_phrasing_it_missed():
    """    through unclassified because the pattern wanted a unit word beside the number."""
    check("a report verb + a box subject + a number is a claim",
          bool(fb._RESULT_CLAIM_RX.search("The log says 12 errors and 0 warnings.")))
    check("so is the output showing counts",
          bool(fb._RESULT_CLAIM_RX.search("The output shows 3 failures.")))
    check("a plain answer with a number is still not a claim",
          not fb._RESULT_CLAIM_RX.search("Port 8065 is open."))
    check("and neither is a promise",
          not fb._RESULT_CLAIM_RX.search("Let me check the other file next."))

def test_a_run_that_complies_after_the_ask_is_delivered_untouched():
    """The flaw this caught in its own first draft: the flag that marks "this run was
    asked to act" stayed set, so a run that was nudged and then WROTE ITS REPORT
    properly would have been labelled "stopped short" - the harness lying about a
    model that did what it was asked."""
    probe = TMP / "promise_probe3.txt"
    probe.write_text("ok\n", encoding="utf-8")
    fb.CONFIG["agent"]["max_steps"] = 10
    fb.CONFIG["agent"]["max_minutes"] = 5
    out, calls, payloads = _scripted_run([
        _call_reply("1", args={"path": str(probe)}),
        {"role": "assistant", "content": "Let me find where the config is read from."},
        {"role": "assistant",
         "content": "Report: the probe file holds ok. The config source is still unresolved."},
    ])
    check("a report written after the ask is delivered as written",
          "still unresolved" in out, out[:200])
    check("and it is NOT labelled as stopping short", "stopped short" not in out, out[:250])


def test_stop_outcome_and_empty_queue_worker_gen():
    """Waking a parked confirm with /stop must record wait_outcome='stopped', and
    abandoning a wedged run with an empty queue must still bump worker_gen."""
    if not hasattr(fb, "MattermostDispatcher"):
        return
    d = fb.MattermostDispatcher()
    d._post = lambda *a, **kw: "p1"
    dest = fb.MattermostDestination(d, "ch-stop-1", "")
    out = [None]
    def _ask():
        out[0] = dest.ask("run?", wait=10)
    t = threading.Thread(target=_ask, daemon=True)
    t.start()
    deadline = time.time() + 3.0
    while "ch-stop-1" not in d.pending and time.time() < deadline:
        time.sleep(0.01)
    d._stop_channel("ch-stop-1", "")
    t.join(timeout=3.0)
    check("MattermostDestination.ask reports wait_outcome='stopped' on /stop",
          dest.wait_outcome == "stopped" and out[0] is None,
          (dest.wait_outcome, out[0]))
    d.worker_gen["ch-stall-empty"] = 3
    d.active["ch-stall-empty"] = {"started": 0.0, "last": 0.0}
    d.queues["ch-stall-empty"] = fb.queue.Queue()
    d._stall_tick(warn_m=1, kill_m=2, now=600.0)
    check("_stall_tick bumps worker_gen even when the queue is empty",
          d.worker_gen.get("ch-stall-empty") == 4, d.worker_gen.get("ch-stall-empty"))


def test_responses_bare_error_event():
    kind, payload = fb.responses_stream_event(
        {"type": "error", "error": {"message": "bad request"}})
    check("responses_stream_event maps bare 'error' SSE events",
          kind == "error" and "bad request" in (payload or {}).get("text", ""),
          (kind, payload))


def test_audit_regressions_truncated_call_cache_footer_fork_and_poll():
    """Covers truncated tool-call recovery (B1), large-window mem_limit_chars (B2),
    deep-copied fork & user-aligned history trim (B5), frozen Call-1 state + mid-run
    tool-footer deltas (H1), operator-hex result-claim exclusion (H7), and live process
    poll dedupe exemption (H8)."""
    # B1: _tool_call_truncated in Agent.run recovers without UnboundLocalError.
    fb.CONFIG["agent"]["max_steps"] = 10
    fb.CONFIG["agent"]["nudge_retries"] = 2
    out, calls, payloads = _scripted_run([
        {"role": "assistant", "content": "", "_tool_call_truncated": True},
        {"role": "assistant", "content": "Recovered cleanly after truncated arguments."},
    ])
    check("truncated tool call nudges cleanly without UnboundLocalError",
          "Recovered cleanly" in out and len(payloads) == 2, (out, len(payloads)))

    # B2: large assumed window never shrinks mem_limit_chars below configured defaults,
    # even when window_profiles carries a 16k band override.
    _orig_aw = fb._assumed_window
    _orig_wp = fb.CONFIG["agent"].get("window_profiles")
    try:
        fb.CONFIG["agent"]["window_profiles"] = {"16384": {"tool_output_max_chars": 6000}}
        fb._assumed_window = lambda: 131072
        _configured = int(fb.CONFIG["agent"].get("tool_output_max_chars") or 10000)
        _cap = fb.mem_limit_chars("tool_output_max_chars", 10000, ceiling=120000)
        check("131k assumed window never shrinks tool_output_max_chars to the 16k profile",
              _cap >= _configured and _cap > 6000, (_cap, _configured))
    finally:
        fb._assumed_window = _orig_aw
        fb.CONFIG["agent"]["window_profiles"] = _orig_wp or {}

    # B5: fork deep-copies message dicts, and _trim_history aligns to a user turn & archives.
    _src_key = "fork-src-probe"
    fb.AGENT.histories[_src_key] = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi", "meta": {"nested": [1, 2]}},
    ]
    fb.AGENT._save(_src_key)
    _forked = fb.AGENT.fork(_src_key, "fork-dst-probe")
    fb.AGENT.histories[_forked][1]["meta"]["nested"].append(3)
    check("Agent.fork deep-copies message dicts so mutating the fork leaves the source intact",
          fb.AGENT.histories[_src_key][1]["meta"]["nested"] == [1, 2],
          fb.AGENT.histories[_src_key])

    _trim_key = "trim-align-probe"
    _saved_ex = fb.CONFIG["agent"].get("history_exchanges")
    try:
        fb.CONFIG["agent"]["history_exchanges"] = 2
        fb.AGENT.histories[_trim_key] = [
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "tc1", "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "tc1", "content": "orphan-if-cut-here"},
            {"role": "assistant", "content": "a2"},
            {"role": "user", "content": "u3"},
            {"role": "assistant", "content": "a3"},
        ]
        fb.AGENT._trim_history(_trim_key)
        _rem = fb.AGENT.histories[_trim_key]
        _tr_p = fb.SESSIONS_DIR / f"{_trim_key}.transcript.jsonl"
        check("_trim_history lands on a user message boundary (never an orphan tool message)",
              bool(_rem) and _rem[0].get("role") == "user", _rem[:2])
        check("_trim_history archives dropped messages to .transcript.jsonl",
              _tr_p.exists() and "u1" in _tr_p.read_text(encoding="utf-8"))
    finally:
        fb.CONFIG["agent"]["history_exchanges"] = _saved_ex

    # H1: Mid-run tool steps share a byte-identical prefix across Calls 2..N, and no
    # trailing role='user' state turn is appended after role='tool'.
    probe = TMP / "cache_prefix_probe.txt"
    probe2 = TMP / "cache_prefix_probe2.txt"
    probe.write_text("prefix-ok\n", encoding="utf-8")
    probe2.write_text("prefix-ok-2\n", encoding="utf-8")
    out2, calls2, payloads2 = _scripted_run([
        _call_reply("c1", args={"path": str(probe)}),
        _call_reply("c2", args={"path": str(probe2)}),
        {"role": "assistant", "content": "All set."},
    ])
    check("multi-step run keeps Call-2 prefix messages byte-identical on Call 3",
          len(payloads2) >= 3
          and payloads2[1][:len(payloads2[1])] == payloads2[2][:len(payloads2[1])],
          (len(payloads2), payloads2[1:3]))
    check("mid-run tool steps end on role='tool' with no trailing role='user' state turn",
          len(payloads2) >= 3
          and payloads2[1][-1].get("role") == "tool"
          and payloads2[2][-1].get("role") == "tool",
          payloads2[1][-2:] if len(payloads2) >= 2 else payloads2)

    # H7: operator-supplied hex SHA and prose headings do not trigger zero-tool result claim.
    _sha = "3cdacefd347ee4faaef210d185f3c671ff7bf21d"
    check("quoting an operator-supplied commit SHA in a 0-tool answer is not flagged as fabrication",
          not fb._has_unbacked_result_claim(
              f"ANSWER: commit {_sha} introduced that helper.",
              f"What did {_sha} change?"))
    check("an unprompted hash in a 0-tool answer still triggers the result-claim guard",
          fb._has_unbacked_result_claim(
              f"The file SHA256 is {_sha}.", "Check the build output."))

    # H8: live process status polls bypass loop_dedupe_after short-circuiting.
    _poll_count = [0]
    def _fake_proc(args, ctx):
        _poll_count[0] += 1
        return "status: running (0 lines)"
    fb.REGISTRY.custom["process"] = {
        "fn": _fake_proc,
        "schema": {"type": "function", "function": {
            "name": "process", "description": "poll",
            "parameters": {"type": "object", "properties": {"action": {"type": "string"}}}}},
    }
    _saved_dedupe = fb.CONFIG["agent"].get("loop_dedupe_after")
    _saved_lstop = fb.CONFIG["agent"].get("loop_stop_repeats")
    try:
        fb.CONFIG["agent"]["loop_dedupe_after"] = 1
        fb.CONFIG["agent"]["loop_stop_repeats"] = 6
        _pcall = {"role": "assistant", "content": "",
                  "tool_calls": [{"id": "p1", "function": {
                      "name": "process",
                      "arguments": json.dumps({"action": "status", "id": "job1"})}}]}
        _pout, _, _ppay = _scripted_run([
            dict(_pcall), dict(_pcall), dict(_pcall),
            {"role": "assistant", "content": "Job polled 3 times."},
        ])
        check("process status polls execute every time instead of returning NOT RE-EXECUTED",
              _poll_count[0] == 3 and "NOT RE-EXECUTED" not in json.dumps(_ppay),
              (_poll_count[0], _pout[:120]))
    finally:
        fb.REGISTRY.custom.pop("process", None)
        fb.CONFIG["agent"]["loop_dedupe_after"] = _saved_dedupe
        fb.CONFIG["agent"]["loop_stop_repeats"] = _saved_lstop

    # Mid-run malformed [TOOL_CALLS] markup (calls > 0) retries once in place and
    # recovers when the next turn issues a valid tool call, instead of silently ending
    # the run with raw markup as the final answer.
    _mid_probe = TMP / "midrun_malformed_probe.txt"
    _mid_probe.write_text("midrun-ok\n", encoding="utf-8")
    _saved_nr = fb.CONFIG["agent"].get("nudge_retries")
    try:
        fb.CONFIG["agent"]["nudge_retries"] = 2
        _m_out, _m_calls, _m_pay = _scripted_run([
            _call_reply("m1", args={"path": str(_mid_probe)}),
            {"role": "assistant", "content": (
                'Selecting .NET now.[TOOL_CALLS]read_file[ARGS]'
                '{"path": "broken_missing_quote}')},
            _call_reply("m2", args={"path": str(_mid_probe)}),
            {"role": "assistant", "content": "Finished cleanly after retry."},
        ])
        check("mid-run malformed [TOOL_CALLS] retries in place and recovers",
              "Finished cleanly after retry." in _m_out and len(_m_pay) == 4
              and any("did NOT run" in str(m.get("content") or "")
                      for m in _m_pay[2]),
              (_m_out[:120], len(_m_pay)))

        # Retry cap prevents loops and visibly annotates exhaustion while preserving raw text.
        fb.CONFIG["agent"]["nudge_retries"] = 1
        _e_raw = '[TOOL_CALLS]read_file[ARGS]{"path": "still_broken}'
        _e_out, _, _e_pay = _scripted_run([
            _call_reply("e1", args={"path": str(_mid_probe)}),
            {"role": "assistant", "content": _e_raw},
            {"role": "assistant", "content": _e_raw},
        ])
        check("exhausted malformed tool-call retries cap cleanly and annotate stopped short",
              len(_e_pay) == 3 and "stopped short" in _e_out and _e_raw in _e_out,
              (len(_e_pay), _e_out[:200]))
    finally:
        fb.CONFIG["agent"]["nudge_retries"] = _saved_nr


def main():
    # The chat-only tests are skipped when this build has no chat layer at all.
    CHATLESS = not hasattr(fb, "MattermostDispatcher")
    CHAT_ONLY = ("test_restart_", "test_an_explicit_cloud_model", "test_cloud_failover",
                 "test_a_cloud_stream_without_usage", "test_a_local_model_stays_local", "test_a_spawned_replacement", "test_streaming_asks_for_usage")
    chatless_skips = []
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    only = sys.argv[1] if len(sys.argv) > 1 else ""
    for t in tests:
        if only and only not in t.__name__:
            continue
        if CHATLESS and t.__name__.startswith(CHAT_ONLY):
            chatless_skips.append(t.__name__)
            continue
        try:
            t()
        except Exception as e:
            import traceback
            FAILURES.append(f"{t.__name__} raised: {e}")
            traceback.print_exc()
    _tail = ("" if not chatless_skips
             else f", {len(chatless_skips)} skipped (chat build only)")
    if SKIPPED:
        _tail += f", {len(SKIPPED)} skipped (subject not available on this host)"
    print(f"\n{len(PASSES)} passed, {len(FAILURES)} failed{_tail}")
    for f in FAILURES:
        print("  FAIL:", f)
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
