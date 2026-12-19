"""test_console_window - no shell or tool helper may flash a console window.

The bot runs under pythonw.exe, which has no console attached. Windows gives every
console program started from a console-less process a NEW, VISIBLE console window
unless the spawn asks for none, and powershell.exe is every Windows shell command -
so a bare Popen there pops a blue window on top of everything for as long as the
command lives. CREATE_NO_WINDOW (0x08000000) plus STARTF_USESHOWWINDOW/SW_HIDE is the
ask; the harness's run_capture has carried it for a while, and the job wrapper that
every auto-background probe and every process start runs through did not.

Checks, all run against the artifact under test:
  * the wrapper (tools/process.py) hides its child when the parent says to, and
    passes neither flag when it does not (the POSIX parent);
  * tools/computer_use.py::_spawn_group() keeps CREATE_NO_WINDOW alongside its
    process group, so the PowerShell helper cannot flash either;
  * tinycmdr.py installs a Popen default that hides a bare console child (the
    class a dropped-in tool uses), keeps an explicit console request, and is in
    place before tools/ loads;
  * execute_code runs its Python child under the console interpreter, because a
    pythonw child has no console for its own children to inherit;
  * on Windows, end to end: pythonw runs the wrapper, the wrapper spawns a console
    child, and the child's GetConsoleWindow() is 0 - no console was allocated; a
    bare Popen under the installed default is 0 too.

Run: python tests/test_console_window.py     [TINYCMDR_SRC=<pre-fix tools/process.py>]
"""
import ast
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
# The job wrapper under test. TINYCMDR_SRC points the suite at a snapshot (the
# pre-fix tools/process.py) so the wrapper check can be watched going red.
SRC = BASE / os.environ.get("TINYCMDR_SRC", "tools/process.py")
FAILS = []


def check(cond, what, detail=""):
    if not cond:
        FAILS.append(what)
        print("FAIL %s: %s" % (what, detail))
    else:
        print("ok   %s" % what)


def wrapper_source():
    """The literal _WRAPPER the file under test carries. A string by design, so it is
    read as data and executed - never graded as text."""
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                getattr(t, "id", "") == "_WRAPPER" for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError("_WRAPPER is not a literal in %s" % SRC)


# The wrapper's own subprocess, shadowed: it records the kwargs Popen was given and
# exits, so the check reads what the wrapper actually built instead of what its source
# says. Imported in preference to the stdlib because `-c` puts the cwd first on sys.path.
_SHADOW = '''
import json, os
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
STARTF_USESHOWWINDOW = 0x00000001
SW_HIDE = 0
STDOUT = -2
PIPE = -1
DEVNULL = -3
class TimeoutExpired(Exception):
    pass
class STARTUPINFO:
    def __init__(self):
        self.dwFlags = 0
        self.wShowWindow = None
def Popen(*a, **kw):
    rec = os.environ.get("TINYCMDR_CONSOLE_RECORD")
    if rec:
        si = kw.get("startupinfo")
        with open(rec, "w", encoding="utf-8") as fh:
            json.dump({"creationflags": int(kw.get("creationflags") or 0),
                       "dwFlags": int(getattr(si, "dwFlags", 0)),
                       "wShowWindow": getattr(si, "wShowWindow", None),
                       "has_startupinfo": si is not None}, fh)
    raise SystemExit(0)
'''


def wrapper_kwargs(wrapper, hide):
    """Run the wrapper with the shadow subprocess and return the Popen kwargs it built."""
    work = Path(tempfile.mkdtemp(prefix="fbconsole-"))
    try:
        (work / "subprocess.py").write_text(_SHADOW, encoding="utf-8")
        rec = work / "record.json"
        env = dict(os.environ, TINYCMDR_CONSOLE_RECORD=str(rec))
        proc = subprocess.run(
            [sys.executable, "-c", wrapper, json.dumps(["unused"]), "0", "", hide],
            cwd=str(work), env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        data = json.loads(rec.read_text(encoding="utf-8")) if rec.exists() else {}
        return proc.returncode, data, (proc.stderr or b"")[-300:]
    finally:
        shutil.rmtree(work, ignore_errors=True)


def spawn_group_kwargs():
    """computer_use's _spawn_group() as Windows returns it, graded on any platform."""
    spec = importlib.util.spec_from_file_location(
        "fb_console_cu", BASE / "tools" / "computer_use.py")
    mod = importlib.util.module_from_spec(spec)
    saved_dwb = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = saved_dwb
    names = ("CREATE_NO_WINDOW", "CREATE_NEW_PROCESS_GROUP",
             "STARTUPINFO", "STARTF_USESHOWWINDOW", "SW_HIDE")
    sentinel = object()
    saved = {n: getattr(subprocess, n, sentinel) for n in names}
    saved_win = mod.IS_WIN

    class _StartupInfo:
        def __init__(self):
            self.dwFlags = 0
            self.wShowWindow = None

    mod.IS_WIN = True
    subprocess.CREATE_NO_WINDOW = 0x08000000
    subprocess.CREATE_NEW_PROCESS_GROUP = 0x00000200
    subprocess.STARTUPINFO = _StartupInfo
    subprocess.STARTF_USESHOWWINDOW = 0x00000001
    subprocess.SW_HIDE = 0
    try:
        return mod._spawn_group()
    finally:
        mod.IS_WIN = saved_win
        for name, value in saved.items():
            if value is sentinel:
                delattr(subprocess, name)
            else:
                setattr(subprocess, name, value)


def windows_child_probe(wrapper):
    """The reported symptom, measured: pythonw -> wrapper -> console child, and the
    child's own GetConsoleWindow() must be 0 (no console window was allocated)."""
    if os.name != "nt":
        print("note: POSIX allocates no console window; the kwargs checks are the verdict")
        return
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    check(pythonw.exists(), "pythonw.exe sits beside the interpreter", str(pythonw))
    if not pythonw.exists():
        return
    work = Path(tempfile.mkdtemp(prefix="fbconsole-win-"))
    try:
        out = work / "hwnd.txt"
        child = ("import ctypes, sys\n"
                 "open(sys.argv[1], 'w').write("
                 "str(ctypes.windll.kernel32.GetConsoleWindow()))\n")
        argv = [sys.executable, "-c", child, str(out)]
        # The wrapper itself runs under pythonw, exactly like the bot: console-free.
        proc = subprocess.run(
            [str(pythonw), "-c", wrapper, json.dumps(argv), "0", "", "1"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=120)
        hwnd = out.read_text(encoding="utf-8").strip() if out.exists() else "(no output)"
        check(hwnd == "0",
              "a console child spawned through the wrapper has no console window",
              "rc=%s hwnd=%s stderr=%r"
              % (proc.returncode, hwnd, (proc.stderr or b"")[-300:]))
    finally:
        shutil.rmtree(work, ignore_errors=True)


# The hidden-console default lives in tinycmdr.py. The test reads its source and
# runs it in isolation: importing the harness here would load tools/, write state
# and (on Windows) patch this test process before the checks can compare.
_GUARD_CONSTANTS = ("_CREATE_NEW_CONSOLE", "_DETACHED_PROCESS",
                    "_STARTF_USESHOWWINDOW", "_SW_HIDE")


def _top_level_source(name):
    text = (BASE / "tinycmdr.py").read_text(encoding="utf-8")
    tree = ast.parse(text)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(text, node)
    raise AssertionError("%s is not a top-level function in tinycmdr.py" % name)


def _guard_source():
    """The hidden-console default and its flag constants, from the product."""
    text = (BASE / "tinycmdr.py").read_text(encoding="utf-8")
    tree = ast.parse(text)
    chunks = []
    for node in tree.body:
        if (isinstance(node, ast.Assign)
                and any(getattr(t, "id", "") in _GUARD_CONSTANTS
                        for t in node.targets)):
            chunks.append(ast.get_source_segment(text, node))
        elif (isinstance(node, ast.FunctionDef)
              and node.name in ("_hidden_console_popen_kwargs",
                                "_install_hidden_console_default")):
            chunks.append(ast.get_source_segment(text, node))
    if len(chunks) != 6:
        raise AssertionError("the console guard moved or changed shape")
    return "\n\n".join(chunks)


class _FakeStartupInfo:
    def __init__(self):
        self.dwFlags = 0
        self.wShowWindow = None


class _FakePopen:
    def __init__(self, *args, **kwargs):
        self.spawn_args = args
        self.spawn_kwargs = kwargs


def _fake_subprocess():
    return types.SimpleNamespace(CREATE_NO_WINDOW=0x08000000,
                                 STARTUPINFO=_FakeStartupInfo,
                                 Popen=_FakePopen)


def _guard_namespace(nt, fake):
    ns = {"os": types.SimpleNamespace(name="nt" if nt else "posix"),
          "subprocess": fake}
    exec(compile(_guard_source(), str(BASE / "tinycmdr.py"), "exec"), ns)
    return ns


def popen_default_checks():
    fake = _fake_subprocess()
    add = _guard_namespace(True, fake)["_hidden_console_popen_kwargs"]

    kw = add({})
    check(kw.get("creationflags", 0) & 0x08000000,
          "a bare Popen asks for a hidden console", kw)
    check(kw.get("startupinfo") is not None
          and kw["startupinfo"].dwFlags & 0x00000001
          and kw["startupinfo"].wShowWindow == 0,
          "...and for the hidden show state", kw.get("startupinfo"))

    kw = add({"creationflags": 0x00000200})
    check(kw["creationflags"] == 0x08000200,
          "...keeping a caller's process-group flag", kw)

    for label, flags in (("CREATE_NEW_CONSOLE", 0x00000010),
                         ("DETACHED_PROCESS", 0x00000008)):
        kw = add({"creationflags": flags})
        check(kw["creationflags"] == flags,
              "an explicit %s is not overridden" % label, kw)

    shown = _FakeStartupInfo()
    shown.dwFlags = 0x00000001
    shown.wShowWindow = 1
    kw = add({"startupinfo": shown})
    check(not kw.get("creationflags"),
          "a caller asking for a shown window is not overridden", kw)

    hidden = _FakeStartupInfo()
    hidden.dwFlags = 0x00000001
    hidden.wShowWindow = 0
    kw = add({"startupinfo": hidden})
    check(kw.get("creationflags", 0) & 0x08000000
          and kw["startupinfo"] is hidden,
          "...while an already-hidden caller keeps its startupinfo", kw)

    kw = _guard_namespace(False, fake)["_hidden_console_popen_kwargs"]({})
    check(not kw, "a POSIX spawn gets no Windows flags", kw)


def install_checks():
    fake = _fake_subprocess()
    install = _guard_namespace(True, fake)["_install_hidden_console_default"]
    check(install(fake) is not None, "the hidden-console default is installed")
    check(getattr(fake.Popen, "_tinycmdr_hidden", False),
          "...on the Popen the process will use", fake.Popen)
    proc = fake.Popen(["unused"])
    check(proc.spawn_kwargs.get("creationflags", 0) & 0x08000000,
          "...so a bare Popen gets the hidden console", proc.spawn_kwargs)
    check(install(fake) is None, "...and installing it twice is a no-op")


def install_order_checks():
    text = (BASE / "tinycmdr.py").read_text(encoding="utf-8")
    tree = ast.parse(text)
    install_line = registry_line = None
    for node in tree.body:
        if (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                and getattr(node.value.func, "id", "") ==
                "_install_hidden_console_default"):
            install_line = node.lineno
        if (isinstance(node, ast.Assign)
                and any(getattr(t, "id", "") == "REGISTRY"
                        for t in node.targets)):
            registry_line = node.lineno
    check(install_line is not None,
          "tinycmdr installs the default at import")
    check(registry_line is not None and install_line < registry_line,
          "...before tools/ is loaded", (install_line, registry_line))


def console_python_checks():
    work = Path(tempfile.mkdtemp(prefix="fbconsole-py-"))
    try:
        (work / "python.exe").write_text("", encoding="utf-8")
        (work / "pythonw.exe").write_text("", encoding="utf-8")

        def which(nt, exe):
            ns = {"os": types.SimpleNamespace(name="nt" if nt else "posix"),
                  "sys": types.SimpleNamespace(executable=str(exe)),
                  "Path": Path}
            exec(compile(_top_level_source("_console_python"),
                         str(BASE / "tinycmdr.py"), "exec"), ns)
            return ns["_console_python"]()

        check(which(True, work / "pythonw.exe") == str(work / "python.exe"),
              "a pythonw host runs spawned code under python.exe")
        check(which(True, work / "python.exe") == str(work / "python.exe"),
              "...and a console host keeps its own interpreter")
        check(which(False, "/usr/bin/python3") == "/usr/bin/python3",
              "POSIX keeps sys.executable")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def execute_code_checks():
    tree = ast.parse((BASE / "tinycmdr.py").read_text(encoding="utf-8"))
    for name in ("tool_execute_code", "_exercise_tool_load"):
        node = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
                     and n.name == name), None)
        calls = set()
        if node is not None:
            calls = {c.func.id for c in ast.walk(node)
                     if isinstance(c, ast.Call)
                     and isinstance(c.func, ast.Name)}
        check(node is not None and "_console_python" in calls,
              "%s runs its Python child under the console interpreter" % name,
              sorted(calls)[:8])


def windows_default_probe():
    """The default measured where it matters: pythonw starts a bare console child."""
    if os.name != "nt":
        print("note: POSIX allocates no console; the kwargs checks are the verdict")
        return
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    python = Path(sys.executable).with_name("python.exe")
    check(python.exists(), "python.exe sits beside the interpreter", str(python))
    if not (pythonw.exists() and python.exists()):
        return
    work = Path(tempfile.mkdtemp(prefix="fbconsole-default-"))
    try:
        out = work / "hwnd.txt"
        child = ("import ctypes, sys\n"
                 "open(sys.argv[1], 'w').write("
                 "str(ctypes.windll.kernel32.GetConsoleWindow()))\n")
        src = "\n".join([
            "import os, subprocess, sys",
            _guard_source(),
            "_install_hidden_console_default()",
            "subprocess.run([%r, '-c', %r, %r])"
            % (str(python), child, str(out)),
        ])
        proc = subprocess.run(
            [str(pythonw), "-c", src], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        hwnd = (out.read_text(encoding="utf-8").strip()
                if out.exists() else "(no output)")
        check(hwnd == "0",
              "a bare Popen under the default gets no console window",
              "rc=%s hwnd=%s stderr=%r"
              % (proc.returncode, hwnd, (proc.stderr or b"")[-300:]))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    wrapper = wrapper_source()

    rc, hidden, err = wrapper_kwargs(wrapper, "1")
    check(rc == 0 and hidden, "the wrapper runs with the hide flag", "rc=%s err=%r"
          % (rc, err))
    check(hidden.get("creationflags", 0) & 0x08000000,
          "the wrapper spawns its child with CREATE_NO_WINDOW", hidden)
    check(hidden.get("has_startupinfo") and hidden.get("dwFlags", 0) & 0x00000001
          and hidden.get("wShowWindow") == 0,
          "the wrapper also asks for a hidden show state", hidden)

    rc, plain, err = wrapper_kwargs(wrapper, "0")
    check(rc == 0 and plain, "the wrapper runs without the hide flag", "rc=%s err=%r"
          % (rc, err))
    check(not plain.get("creationflags") and not plain.get("has_startupinfo"),
          "a POSIX parent passes no Windows spawn flags", plain)

    kw = spawn_group_kwargs()
    check(kw.get("creationflags", 0) & 0x08000000,
          "computer_use helpers carry CREATE_NO_WINDOW", kw)
    check(kw.get("creationflags", 0) & 0x00000200,
          "...alongside their own process group", kw)
    check(kw.get("startupinfo") is not None
          and kw["startupinfo"].wShowWindow == 0,
          "...and the hidden show state", kw.get("startupinfo"))

    popen_default_checks()
    install_checks()
    install_order_checks()
    console_python_checks()
    execute_code_checks()

    # Every Windows spawn path that runs console children or restarts the bot must prefer
    # sibling python.exe (hidden console inheritance) and pass STARTUPINFO(SW_HIDE) alongside
    # CREATE_NO_WINDOW (never DETACHED_PROCESS or bare creationflags without STARTUPINFO).
    proc_src = SRC.read_text(encoding="utf-8")
    check("tools/process.py spawns _WRAPPER with _console_python(), not bare sys.executable",
          "def _console_python" in proc_src
          and "[_console_python(), \"-c\", _WRAPPER" in proc_src
          and "[sys.executable, \"-c\", _WRAPPER" not in proc_src)
    ts_src = (BASE / "tools" / "toolsmith.py").read_text(encoding="utf-8")
    check("tools/toolsmith.py runs _load_check under _console_python()",
          "def _console_python" in ts_src
          and "[_console_python(), tmp" in ts_src)
    sup_src = (BASE / "tinycmdr-supervise.py").read_text(encoding="utf-8")
    check("tinycmdr-supervise.py launches the bot with _console_python() and _hidden_kwargs()",
          "def _console_python" in sup_src and "def _hidden_kwargs" in sup_src
          and "[_console_python(), str(BOT)]" in sup_src
          and "**_hidden_kwargs()" in sup_src)
    cu_src = (BASE / "tools" / "computer_use.py").read_text(encoding="utf-8")
    check("tools/computer_use.py uses _windows_hide_kwargs() with STARTUPINFO SW_HIDE",
          "def _windows_hide_kwargs" in cu_src
          and "**_windows_hide_kwargs()" in cu_src
          and "creationflags=_windows_hide_flags()" not in cu_src)
    app_src = (BASE / "tinycmdr.py").read_text(encoding="utf-8")
    m_spawn = app_src.find("def _spawn_replacement():")
    spawn_body = app_src[m_spawn:m_spawn + 1400] if m_spawn >= 0 else ""
    check("_spawn_replacement uses _console_python() and hidden_proc_kwargs(), not DETACHED_PROCESS",
          "_console_python()" in spawn_body
          and "hidden_proc_kwargs()" in spawn_body
          and "DETACHED_PROCESS" not in spawn_body, spawn_body[:260])

    windows_child_probe(wrapper)
    windows_default_probe()

    print()
    if FAILS:
        print("%d check(s) failed" % len(FAILS))
        return 1
    print("all console-window checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
