"""test_log_config_surface - one merged suite (test_file_log, test_config_guards).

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


def _suite_test_file_log():
    """A file log that cannot write a record says so - and keeps the record when a rollover is
blocked.

on a Windows install: a refused secret verb's line
appeared on the console and never in the file, three calls in a row, with nothing saying
why. Two Windows facts make that shape: a rollover RENAMES the log, and an open handle
(the running bot holds this very file) makes the rename fail - and the exception died in
the QueueListener's thread, which reports nothing. The handler answers both: a blocked
rollover falls back to a plain append (losing the rotation is fine, losing the record is
not), and one stderr line names the file and the error. A WRITE failure reports through
the same hook - StreamHandler.emit swallows its own exceptions and calls handleError(),
so an except around super().emit() would be dead code (A-2026-10-08-141).

    python tests/test_log_config_surface.py        [TINYCMDR_SRC=/path/to/old/tinycmdr.py]
"""
    import importlib.util
    import io
    import logging
    import logging.handlers
    import os
    import shutil
    import subprocess
    import sys
    import tempfile
    from pathlib import Path

    BASE = Path(__file__).resolve().parent.parent
    SRC = BASE / os.environ.get("TINYCMDR_SRC", "tinycmdr.py")
    STAGE = Path(tempfile.gettempdir()) / "tinycmdr-test-stage-filelog"

    FAILS = []


    def check(what, ok, detail=""):
        print(("ok   " if ok else "FAIL ") + what + ("" if ok else "  <- %s" % (detail,)))
        if not ok:
            FAILS.append(what)


    def main():
        if STAGE.exists():
            shutil.rmtree(STAGE, ignore_errors=True)
        STAGE.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SRC, STAGE / "tinycmdr.py")
        shutil.copy2(BASE / "tests" / "fixture-config.json", STAGE / "config.json")
        spec = importlib.util.spec_from_file_location("tinycmdr_filelog", STAGE / "tinycmdr.py")
        fb = importlib.util.module_from_spec(spec)
        sys.modules["tinycmdr_filelog"] = fb
        try:
            spec.loader.exec_module(fb)
        except Exception as e:                                    # noqa: BLE001
            print("FAIL the staged module loads: %s" % e)
            return 1

        work = Path(tempfile.mkdtemp(prefix="fbflog-"))
        try:
            log = work / "tinycmdr.log"
            handler = fb._LoudRotatingFileHandler(str(log), maxBytes=300, backupCount=1,
                                                  encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(message)s"))
            rec = logging.LogRecord("t", logging.INFO, __file__, 1, "first line", (), None)
            handler.handle(rec)
            check("a normal record lands", "first line" in log.read_text(encoding="utf-8"))

            # A rollover is what Windows refuses while the running bot holds the file.
            saved = logging.handlers.RotatingFileHandler.doRollover

            def blocked(self):
                raise PermissionError("the file is open elsewhere")

            logging.handlers.RotatingFileHandler.doRollover = blocked
            captured = io.StringIO()
            saved_stderr, sys.stderr = sys.stderr, captured
            try:
                big = logging.LogRecord("t", logging.INFO, __file__, 1, "R" * 400, (), None)
                handler.handle(big)
            finally:
                sys.stderr = saved_stderr
                logging.handlers.RotatingFileHandler.doRollover = saved
            text = log.read_text(encoding="utf-8")
            check("a blocked rollover still keeps the record (append fallback)",
                  ("R" * 400) in text, text[-80:])
            check("...and says why, once, on stderr",
                  "could not roll over" in captured.getvalue()
                  and "the file is open elsewhere" in captured.getvalue(),
                  captured.getvalue()[:200])
            handler.handle(logging.LogRecord("t", logging.INFO, __file__, 1, "second", (), None))
            check("...and only once (a per-record warning would be noise)",
                  captured.getvalue().count("WARNING") == 1, captured.getvalue())

            # A WRITE failure - the handle died under the running bot - must reach the same
            # fallback. StreamHandler.emit catches its own write errors and calls handleError,
            # so an except around super().emit() never ran: pre-fix this record is LOST and
            # stderr gets the stdlib's per-record traceback instead of the one line
            # (A-2026-10-08-141). A fresh handler, because the warn-once flag is per instance.
            log2 = work / "tinycmdr2.log"
            handler2 = fb._LoudRotatingFileHandler(str(log2), maxBytes=300, backupCount=1,
                                                   encoding="utf-8")
            handler2.setFormatter(logging.Formatter("%(message)s"))
            handler2.handle(logging.LogRecord("t", logging.INFO, __file__, 1, "alive", (), None))
            handler2.stream.close()                       # the handle dies mid-flight
            captured2 = io.StringIO()
            saved_stderr, sys.stderr = sys.stderr, captured2
            try:
                handler2.handle(logging.LogRecord("t", logging.INFO, __file__, 1,
                                                  "after the handle died", (), None))
            finally:
                sys.stderr = saved_stderr
            check("a write failure keeps the record (fresh handle, append fallback)",
                  "after the handle died" in log2.read_text(encoding="utf-8"),
                  log2.read_text(encoding="utf-8")[-80:])
            check("...and says why once, as the one line - not the stdlib traceback",
                  "could not be written" in captured2.getvalue()
                  and "--- Logging error ---" not in captured2.getvalue(),
                  captured2.getvalue()[:200])

            # -- a secret inside an exception or a traceback ---------------------------
            # The filter scrubbed str messages and str args only, so the two shapes that
            # carry a URL into the file - an exception OBJECT as an argument, and the
            # traceback logging formats from one - wrote a bot token to the log anyway
            # (audit 2026-12-06, 2.8). The agent reads that file back.
            secret = "bot-token-in-a-url-0123456789"
            fb._SECRETS.add(secret)
            sink = io.StringIO()
            probe = logging.StreamHandler(sink)
            probe.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
            probe.addFilter(fb._ScrubFilter())
            scrub_log = logging.getLogger("tinycmdr-scrub-probe")
            scrub_log.handlers = [probe]
            scrub_log.propagate = False
            scrub_log.setLevel(logging.DEBUG)
            try:
                try:
                    raise RuntimeError("POST https://chat/api/v4/x?token=" + secret)
                except RuntimeError as err:
                    scrub_log.warning("a failed call: %s", err)     # exception ARG
                    scrub_log.error(err)                            # exception as message
                    scrub_log.exception("while sending")            # formatted traceback
            finally:
                scrub_log.handlers = []
                fb._SECRETS.discard(secret)
            got = sink.getvalue()
            check("a secret inside an exception argument is scrubbed",
                  secret not in got, got[:200])
            check("...and inside a traceback the filter formats itself",
                  "Traceback (most recent call last)" in got and secret not in got,
                  got[-200:])
            check("...in every one of the three shapes",
                  got.count("«redacted»") == 3, got)

            # -- the spellings are precomputed, not rebuilt per call ----------------
            # scrub() rebuilt both URL-quoted forms of every secret on every call, and it
            # is on the path of every log record and every tool result (audit 2026-12-06,
            # 4.2). The forms are cached per change, longest first - a secret that
            # contains a shorter one must be replaced whole, not half-masked - and a
            # direct .add() (the doors and these suites) must still invalidate them.
            _before = fb._SECRETS.forms()
            check("scrub's forms are built once and reused",
                  _before is fb._SECRETS.forms(), type(_before).__name__)
            fb._SECRETS.add("abc123suite-secret")
            fb._SECRETS.add("123suite-secret")
            try:
                _after = fb._SECRETS.forms()
                check("a direct add invalidates the cache", _after is not _before)
                check("...longest first, so a shorter secret cannot half-mask a longer",
                      _after.index("abc123suite-secret")
                      < _after.index("123suite-secret"),
                      _after[:4])
                check("...and the longer secret is masked whole",
                      fb.scrub("x abc123suite-secret y") == "x «redacted» y",
                      fb.scrub("x abc123suite-secret y"))
            finally:
                fb._SECRETS.discard("abc123suite-secret")
                fb._SECRETS.discard("123suite-secret")
            check("...and a discard invalidates them too",
                  fb.scrub("123suite-secret") == "123suite-secret")

            # A short-lived door (a verb, a scheduled run, --once) exits with records still
            # in the queue, and the listener thread is a daemon: the interpreter used to
            # tear it down mid-write, so the tail never reached the file - measured
            # 2026-10-10 on the Windows box (a refused verb's line reached the console and
            # not the file, 5 of 23 calls silently; a 200-record burst before sys.exit lost
            # all of it). One exit hook drains the queue now (A-2026-10-05-78).
            child = work / "burst-child.py"
            burst_log = work / "burst.log"
            child.write_text(
                "import sys\n"
                "sys.path.insert(0, %r)\n"
                "import tinycmdr\n"
                "for i in range(200):\n"
                "    tinycmdr.log.info('burst %%04d', i)\n"
                "sys.exit(0)\n" % str(STAGE), encoding="utf-8")
            proc = subprocess.run([sys.executable, str(child)],
                                  env=dict(os.environ, TINYCMDR_LOG_FILE=str(burst_log)),
                                  capture_output=True, text=True, timeout=60)
            landed = (burst_log.read_text(encoding="utf-8").count("burst ")
                      if burst_log.exists() else 0)
            check("a burst logged just before exit is all in the file (the queue is drained)",
                  proc.returncode == 0 and landed == 200, (proc.returncode, landed))

            # -- the SERVICE's stderr sink: the chatter is muted and the file gets a bound --
            # Measured 2026-10-15 on the live install: launchd's stderr file (fd 2, nothing
            # rotates it) had 32 MB appended since 2026-09-26, mostly one `HTTP Request`
            # INFO line per minute of Mattermost polling - the same lines also cycling
            # through this rotating log. The libs are muted at WARNING, and a stderr that
            # IS a regular file over the cap is truncated at start.
            for lib in ("httpx", "httpcore", "urllib3", "mattermostautodriver"):
                check("the %s request chatter is muted (INFO off)" % lib,
                      not logging.getLogger(lib).isEnabledFor(logging.INFO),
                      logging.getLogger(lib).getEffectiveLevel())
            fat = work / "fat-stderr.log"
            # getattr, not the attribute: the pre-fix build has no _STDERR_CAP_BYTES, and
            # touching it there would CRASH the suite instead of failing the check below
            # (the falsification convention: pin the literal the old build carries).
            cap = getattr(fb, "_STDERR_CAP_BYTES", 8 * 1024 * 1024)
            fat.write_bytes(b"junk\n" * ((cap + 1024 * 1024) // 5))
            env = {k: v for k, v in os.environ.items() if not k.startswith("TINYCMDR_")}
            env["HOME"] = str(STAGE)
            with open(fat, "ab") as fh:
                ran = subprocess.run([sys.executable, str(STAGE / "tinycmdr.py"), "version"],
                                     cwd=str(STAGE), env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=fh, timeout=120)
            if os.name == "nt":
                # Windows never reaches the ftruncate: st_mode grades nothing there (the
                # guard reads S_ISREG), and its service bounds this sink elsewhere - the
                # supervisor merges stdout+stderr into logs/bot-stdout.log and rotates it
                # at every launch. What must hold here is that a fat stderr FILE does not
                # hurt the child; the size assertion is the launchd-side mechanism's.
                check("with a fat stderr FILE the child still exits 0 (the cap is POSIX-only)",
                      ran.returncode == 0, (ran.returncode, fat.stat().st_size))
            else:
                check("a stderr FILE over the cap is truncated at start, not left to grow",
                      ran.returncode == 0 and fat.stat().st_size < cap,
                      (ran.returncode, fat.stat().st_size))

            if FAILS:
                print("\n%d FAILED: %s" % (len(FAILS), "; ".join(FAILS)))
                return 1
            print("\nall file-log checks passed")
            return 0
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return main()


def _suite_test_config_guards():
    """A wrong TYPE in config.json cannot kill the load or blank a shipped default.

`.get(key, default)` supplies the default only for a MISSING key, never for one that is
present and null - so `"agent": {"max_minutes": null}` reached `None * 60` and raised
TypeError from inside the run loop, naming neither the key nor the file (measured
2026-10-07). A null is an easy thing to ship: a config.json written by a script, a key
commented out by setting it to null, an installer template with an unfilled placeholder.
The section-level guard already stops a non-dict SECTION (`"agent": null` killed startup
on 2026-10-05); this grades the same class one level down.

Three wrong-type shapes, each graded here because each one KILLED the import before a
warning could be printed: a null for a key the run loop does arithmetic on, a non-object
`search` section read by the legacy-key sweep, and a non-dict `llm.fallbacks` entry read
by the api_key_env sweep (the last two, A-2026-10-08-135/-136, evidence: reproduced).

    python tests/test_log_config_surface.py

Falsification: with TINYCMDR_SRC=<pre-fix build> the merged value IS None and the keys the
run loop does arithmetic on are the ones that crash it; a pre-fix build fails the two
wrong-type cases with AttributeError at load.
"""
    import importlib.util
    import json
    import logging
    import os
    import shutil
    import sys
    import tempfile
    from pathlib import Path

    BASE = Path(__file__).resolve().parent.parent
    SRC = BASE / os.environ.get("TINYCMDR_SRC", "tinycmdr.py")
    FAILS = []

    # The keys the run loop does ARITHMETIC on, and what the shipped default is: the value a
    # null must fall back to (DEFAULT_CONFIG, not a number written here).
    GUARD_KEYS = (("agent", "max_minutes"), ("agent", "max_steps"), ("agent", "stall_warn_minutes"))


    def check(name, cond, detail=""):
        print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  <- %s" % (detail,)))
        if not cond:
            FAILS.append(name)


    def main():
        work = Path(tempfile.mkdtemp(prefix="tc-config-guards-"))
        try:
            shutil.copy2(SRC, work / "tinycmdr.py")
            shutil.copy2(BASE / "tests" / "fixture-config.json", work / "config.json")
            cfg = json.loads((work / "config.json").read_text(encoding="utf-8"))
            for section, key in GUARD_KEYS:
                cfg.setdefault(section, {})[key] = None
            cfg["agent"]["not_a_shipped_key"] = None      # a null must not become a default
            cfg["search"] = "off"                         # a non-object section (A-135)
            cfg["llm"]["fallbacks"] = ["http://x",        # non-dict entries (A-136)...
                                       {"base_url": "http://127.0.0.1:2/v1", "model": "fb"}]
            (work / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

            spec = importlib.util.spec_from_file_location("tc_config_guards",
                                                          work / "tinycmdr.py")
            fb = importlib.util.module_from_spec(spec)
            sys.modules["tc_config_guards"] = fb
            try:
                spec.loader.exec_module(fb)
            except Exception as e:                        # noqa: BLE001
                print("FAIL the staged module loads: %s: %s" % (type(e).__name__, e))
                return 1

            said = []

            class _Grab(logging.Handler):
                def emit(self, record):
                    try:
                        said.append(record.getMessage())
                    except Exception:
                        pass

            grab = _Grab()
            fb.log.addHandler(grab)
            try:
                merged = fb.load_config()
            finally:
                fb.log.removeHandler(grab)

            for section, key in GUARD_KEYS:
                shipped = fb.DEFAULT_CONFIG[section].get(key)
                got = merged[section].get(key)
                check("%s.%s falls back to the shipped default" % (section, key),
                      got == shipped and got is not None, (got, shipped))
                check("...and said so, naming the key",
                      any("%s.%s is null" % (section, key) in m for m in said),
                      [m for m in said if "null" in m][:3])
            check("a null for a key nothing ships is dropped, not invented",
                  "not_a_shipped_key" not in merged["agent"], merged["agent"].get("not_a_shipped_key"))
            check("a non-object search section keeps the shipped default, named",
                  isinstance(merged["search"], dict)
                  and any("section 'search' is str" in m for m in said),
                  (type(merged["search"]).__name__, [m for m in said if "search" in m][:2]))
            check("non-dict fallback entries are dropped, the dict entry is kept",
                  len(merged["llm"]["fallbacks"]) == 1
                  and merged["llm"]["fallbacks"][0].get("model") == "fb",
                  merged["llm"]["fallbacks"])
            check("...and the drop is named, once per entry kind",
                  any("llm.fallbacks: 1 non-object entry ignored" in m for m in said),
                  [m for m in said if "fallbacks" in m][:2])
            check("the load still answers a dict for every shipped section",
                  all(isinstance(merged.get(s), dict) for s in fb.DEFAULT_CONFIG), sorted(merged))
        finally:
            shutil.rmtree(work, ignore_errors=True)

        print()
        if FAILS:
            print("%d check(s) failed: %s" % (len(FAILS), ", ".join(FAILS)))
            return 1
        print("all config-guard checks passed")
        return 0
    return main()


def main():
    rc = 0
    for name, fn in (("test_file_log", _suite_test_file_log), ("test_config_guards", _suite_test_config_guards)):
        rc |= _run(name, fn)
    return 1 if rc else 0


if __name__ == "__main__":
    sys.exit(main())
