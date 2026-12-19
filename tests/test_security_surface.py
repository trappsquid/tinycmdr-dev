"""test_security_surface - the controls a review asks for after the boundary itself.

Three cheap, falsifiable guards on the web service and the operator's evidence:

  * a refused request leaves ONE structured line and a per-peer counter, and the
    presented token never reaches the log;
  * a peer's SendMessage takes a token bucket and a process-wide run slot, so a
    compromised mesh member cannot spend the endpoint's budget for every other lane;
  * logs/ is owner-only, and its files are tightened with it.

The tool-provenance sha256 is graded where its record lives (test_tool_load_surface).

    python tests/test_security_surface.py
"""
import importlib.util
import io
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
SRC = BASE / os.environ.get("TINYCMDR_SRC", "tinycmdr.py")
STAGE = Path(tempfile.gettempdir()) / "tinycmdr-test-security-surface"
if STAGE.exists():
    shutil.rmtree(STAGE, ignore_errors=True)
STAGE.mkdir(parents=True, exist_ok=True)
shutil.copy2(SRC, STAGE / "tinycmdr.py")
shutil.copy2(Path(__file__).resolve().parent / "fixture-config.json",
             STAGE / "config.json")
# The installed tree carries the release key; a staged copy must too, or the default
# verification has nothing to check against.
shutil.copy2(BASE / "release-pubkey.pub", STAGE / "release-pubkey.pub")
spec = importlib.util.spec_from_file_location("tinycmdr_security_surface",
                                              STAGE / "tinycmdr.py")
fb = importlib.util.module_from_spec(spec)
sys.modules["tinycmdr_security_surface"] = fb
spec.loader.exec_module(fb)

# The falsification run stages a PRE-FIX build. Name the new doors with a harmless
# stand-in so the suite reports a failing check instead of crashing on an AttributeError.
if not hasattr(fb, "_protected_write_gate"):
    fb._protected_write_gate = lambda *a, **k: "DECLINED: pre-fix build has no gate"
if not hasattr(fb, "_tools_dir_write_gate"):
    fb._tools_dir_write_gate = lambda *a, **k: None
if not hasattr(fb, "_child_env"):
    fb._child_env = lambda: dict(fb.os.environ)
if not hasattr(fb, "_ScrubFormatter"):
    class _PreFixFormatter(logging.Formatter):
        def format(self, record):
            return super().format(record)
    fb._ScrubFormatter = _PreFixFormatter

PASSES = []
FAILURES = []


def check(what, cond, detail=""):
    if cond:
        PASSES.append(what)
        print(f"ok   {what}")
    else:
        FAILURES.append(what)
        print(f"FAIL {what}: {detail}")


# ---------------------------------------------------------------- auth refusals
seen = []
handler = logging.Handler()
handler.emit = lambda record: seen.append(record.getMessage())
fb.log.addHandler(handler)
try:
    fb._AUTH_FAILS.clear()
    for _ in range(10):
        count = fb._auth_refused("203.0.113.5", "/api/chat?token=SECRET-VALUE",
                                 "bad token")
    lines = [m for m in seen if "refused an unauthenticated request" in m]
    check("one line per refused request", len(lines) == 10, len(lines))
    check("the peer is named", all("203.0.113.5" in m for m in lines), lines[:1])
    check("the route is logged without its query string",
          all("SECRET-VALUE" not in m for m in seen), seen[:2])
    check("the burst counter fires at ten",
          any("possible token guessing" in m for m in seen), seen[-2:])
    check("the counter returns the window count", count == 10, count)
finally:
    fb.log.removeHandler(handler)
    fb._AUTH_FAILS.clear()

# Every 401 but the page's own GET /api/login probe goes through the recorder. A new
# route that answers 401 directly is a silent refusal again, which is the state this
# control exists to end.
_src = Path(fb.__file__).read_text(encoding="utf-8", errors="replace")
check("only the login probe answers 401 without the recorder",
      _src.count('{"error": "unauthorized"}, 401') == 2,
      _src.count('{"error": "unauthorized"}, 401'))

# ---------------------------------------------------------------- A2A rate + slots
fb._A2A_BUCKETS.clear()
burst = int(fb.A2A_RATE_BURST)
check("a peer may burst", all(fb._a2a_rate_ok("198.51.100.7")
                              for _ in range(burst)))
check("...and then waits", not fb._a2a_rate_ok("198.51.100.7"))
fb._A2A_BUCKETS["198.51.100.7"] = (0.0, time.monotonic() - 3600)
check("...and refills after the window", fb._a2a_rate_ok("198.51.100.7"))
check("another peer is unaffected", fb._a2a_rate_ok("198.51.100.8"))

# ---------------------------------------------------------------- A2A client hygiene
class _A2AResp:
    status_code = 200

    def json(self):
        return {"name": "peer", "version": fb.VERSION}


_a2a_calls = []
_saved_get, _saved_post = fb.requests.get, fb.requests.post
try:
    fb.requests.get = lambda url, **kw: (_a2a_calls.append(("get", url, kw)), _A2AResp())[1]
    fb.requests.post = lambda url, **kw: (_a2a_calls.append(("post", url, kw)), _A2AResp())[1]
    card, err = fb.a2a_fetch_card("https://peer.example", 5)
    check("a public card fetch succeeds", card and not err, (card, err))
    get_kw = _a2a_calls[-1][2]
    check("a public card fetch carries NO bearer: the well-known card is public",
          "Authorization" not in (get_kw.get("headers") or {}), get_kw)
    check("a card fetch does not follow redirects",
          get_kw.get("allow_redirects") is False, get_kw)
    fb.a2a_post("https://peer.example", "PEER-TOKEN",
                {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {}}, 5)
    post_kw = _a2a_calls[-1][2]
    check("an A2A POST does not follow redirects",
          post_kw.get("allow_redirects") is False, post_kw)
finally:
    fb.requests.get, fb.requests.post = _saved_get, _saved_post

# ---------------------------------------------------------------- sub-agent ceilings
read_ctx = {"capabilities": "read"}
write_ctx = {"capabilities": "write"}
full_ctx = {"capabilities": "full"}
check("a read-only child may read",
      fb._capability_refusal("read_file", read_ctx) == "")
check("a read-only child may browse",
      fb._capability_refusal("fetch_url", read_ctx) == "")
check("a read-only child may not write",
      fb._capability_refusal("write_file", read_ctx).startswith("REFUSED"))
check("a read-only child may not run a command",
      fb._capability_refusal("shell", read_ctx).startswith("REFUSED"))
check("a write child may write",
      fb._capability_refusal("write_file", write_ctx) == "")
check("a write child may not run a command",
      fb._capability_refusal("shell", write_ctx).startswith("REFUSED"))
check("a full child keeps the parent's surface",
      fb._capability_refusal("shell", full_ctx) == "")
check("an unknown ceiling fails closed to read",
      fb._capability_refusal("shell", {"capabilities": "whatever"}).startswith("REFUSED"))
check("the delegation tool rejects an unknown ceiling",
      fb.tool_delegate_task({"capabilities": "bogus"}, {"depth": 0})
      .startswith("ERROR: `capabilities` must be"))

# ---------------------------------------------------------------- release signatures
sigwork = Path(tempfile.mkdtemp(prefix="tinycmdr-sig-test-"))
sums = sigwork / "SHA256SUMS"
sig = sigwork / "SHA256SUMS.sig"
sums.write_text("a" * 64 + "  tinycmdr-macos.zip\n", encoding="utf-8")
sig.write_bytes(b"not-a-real-signature")
pub = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITESTKEY tinycmdr-test"

class _Proc:
    def __init__(self, code, out=b"", err=b""):
        self.returncode = code
        self.stdout = out
        self.stderr = err


saved_which, saved_run = fb.shutil.which, fb.subprocess.run
saved_pub = fb.CONFIG["agent"].get("release_pubkey")
try:
    fb.shutil.which = lambda name: "/usr/bin/ssh-keygen"
    fb.subprocess.run = lambda *a, **k: _Proc(0, b"Good \"tinycmdr-release\" "
                                                 b"signature for ED25519 key\\n")
    ok, why = fb._verify_release_signature(sums, sig, pub)
    check("a good release signature passes", ok, why)
    fb.subprocess.run = lambda *a, **k: _Proc(1, b"", b"Bad signature")
    ok, why = fb._verify_release_signature(sums, sig, pub)
    check("a bad release signature is refused",
          not ok and "does not verify" in why, why)
    fb.subprocess.run = lambda *a, **k: _Proc(0, b"Good")
    ok, why = fb._verify_release_signature(sums, sigwork / "missing.sig", pub)
    check("a missing signature is refused", not ok and "no SHA256SUMS.sig" in why, why)
    ok, why = fb._verify_release_signature(sums, sig, "not a public key")
    check("a non-key config is refused", not ok and "does not look like" in why, why)
    fb.shutil.which = lambda name: None
    ok, why = fb._verify_release_signature(sums, sig, pub)
    check("a host without ssh-keygen fails closed",
          not ok and "no ssh-keygen" in why, why)

    fb.CONFIG["agent"]["release_pubkey"] = ""
    _shipped = fb._release_pubkey()
    check("an empty config uses the release key shipped with the install",
          _shipped.startswith("ssh-ed25519") and "release signing" in _shipped, _shipped)
    fb.CONFIG["agent"]["release_pubkey"] = pub
    check("a configured release key overrides the shipped one",
          fb._release_pubkey() == pub)
finally:
    fb.shutil.which, fb.subprocess.run = saved_which, saved_run
    fb.CONFIG["agent"]["release_pubkey"] = saved_pub
    shutil.rmtree(sigwork, ignore_errors=True)
check("the shipped default is the key file, not a config pin",
      fb.CONFIG["agent"].get("release_pubkey") == ""
      and (fb.BASE_DIR / "release-pubkey.pub").is_file())
check("children are read-only by default",
      fb.CONFIG["agent"].get("subagent_capabilities") == "read")

# ---------------------------------------------------------------- MCP environment
saved_env = dict(fb.os.environ)
try:
    fb.os.environ.clear()
    fb.os.environ.update({
        "PATH": "/usr/bin", "LANG": "C.UTF-8",
        "TINYCMDR_WEB_TOKEN": "web-secret", "TINYCMDR_MM_TOKEN": "mm-secret",
        "AWS_SECRET_ACCESS_KEY": "aws-secret", "SUDO_PASSWORD": "sudo-secret",
    })
    mcp_env = fb._mcp_env({"env": {"MCP_SETTING": "yes"}})
    check("an MCP child keeps PATH and LANG", mcp_env.get("PATH") == "/usr/bin"
          and mcp_env.get("LANG") == "C.UTF-8")
    check("an MCP child gets its explicit config env",
          mcp_env.get("MCP_SETTING") == "yes")
    check("an MCP child does not inherit harness tokens",
          "TINYCMDR_WEB_TOKEN" not in mcp_env
          and "TINYCMDR_MM_TOKEN" not in mcp_env, mcp_env)
    check("an MCP child does not inherit other credentials",
          "AWS_SECRET_ACCESS_KEY" not in mcp_env
          and "SUDO_PASSWORD" not in mcp_env, mcp_env)
finally:
    fb.os.environ.clear()
    fb.os.environ.update(saved_env)

# ---------------------------------------------------------- secret read guards
check("a .env path is a secret", fb._secret_path(".env"))
check("a key path is a secret", fb._secret_path("/Users/x/.ssh/id_ed25519"))
check("a credentials file is a secret", fb._secret_path("credentials.json"))
check("config.json is not a secret file", not fb._secret_path("config.json"))
check("an ordinary note is not a secret file", not fb._secret_path("notes.md"))
check("a shell read of .env is refused",
      fb._secret_command_refusal("cat .env") is not None)
check("an environment dump is refused",
      fb._secret_command_refusal("printenv") is not None)
check("a code read of os.environ is refused",
      fb._secret_command_refusal("import os; print(os.environ)") is not None)
check("an ordinary shell command is not refused",
      fb._secret_command_refusal("ls -la") is None)
check("reading config.json is not refused",
      fb._secret_command_refusal("cat config.json") is None)
# The benign spellings the old patterns refused (audit 2026-12-06, 1.5): the public
# half of a key pair, a variable a build step legitimately reads, a command run with one
# variable set, a world-readable /etc/passwd, and prose that merely says the word.
check("a private key read through its path is refused",
      fb._secret_command_refusal("cat ~/.ssh/id_ed25519") is not None)
check("a PUBLIC key is not a credential",
      fb._secret_command_refusal("cat ~/.ssh/id_ed25519.pub") is None)
check("...the same through a bare name",
      fb._secret_command_refusal("cat id_ed25519.pub") is None)
check("...and read_file opens it",
      not fb._secret_path("~/.ssh/id_ed25519.pub"))
check("a build step reading one benign variable is not refused",
      fb._secret_command_refusal('import os; print(os.environ.get("PATH"))') is None)
check("...but any other variable still refuses",
      fb._secret_command_refusal('import os; print(os.environ.get("OPENAI_API_KEY"))')
      is not None)
check("a command run with one variable set is not refused",
      fb._secret_command_refusal("env PATH=/usr/local/bin:/usr/bin make build") is None)
check("...while env alone is still the dump it always was",
      fb._secret_command_refusal("env") is not None)
check("/etc/passwd is not a secret file",
      fb._secret_command_refusal("cat /etc/passwd") is None)
check("...while /etc/shadow still is",
      fb._secret_command_refusal("cat /etc/shadow") is not None)
check("prose saying credentials is not a credential read",
      fb._secret_command_refusal("echo the credentials file is here") is None)
check("a credentials.json path still refuses",
      fb._secret_command_refusal("cat creds/credentials.json") is not None)
secret_file = fb.BASE_DIR / ".env"
secret_file.write_text("TINYCMDR_TEST_SECRET=do-not-read\n", encoding="utf-8")
note_file = fb.BASE_DIR / "notes.md"
note_file.write_text("an ordinary note\n", encoding="utf-8")
check("read_file refuses .env",
      fb.tool_read_file({"path": ".env"}, {}).startswith("REFUSED"))
check("read_file still reads an ordinary note",
      "ordinary note" in fb.tool_read_file({"path": "notes.md"}, {}))
check("search_files skips the secret file",
      "TINYCMDR_TEST_SECRET" not in fb.tool_search_files(
          {"path": ".", "content": "TINYCMDR_TEST_SECRET"}, {}))
link = fb.BASE_DIR / "innocent.txt"
try:
    if not link.exists():
        os.symlink(".env", link)
except OSError:
    link = None
if link is not None:
    check("a symlink to .env is a secret", fb._secret_path(link))
    check("read_file refuses a symlink to .env",
          fb.tool_read_file({"path": "innocent.txt"}, {}).startswith("REFUSED"))
check("edit_file refuses a credential file",
      fb.tool_edit_file({"path": ".env", "old_string": "a", "new_string": "b"},
                        {}).startswith("REFUSED"))
check("send_file refuses a credential file",
      fb.tool_send_file({"path": ".env"},
                        {"send_file": lambda p, n: "sent"}).startswith("REFUSED"))
asked = []
out = fb._protected_write_gate(
    str(Path.home() / ".ssh" / "authorized_keys"), "test",
    {"confirm_cb": lambda q: (asked.append(q), False)[1]})
check("a write to an outside persistence path asks the operator", asked and out, out)
check("an ordinary file is not a protected write",
      fb._protected_write_gate(str(fb.BASE_DIR / "notes.md"), "test", {}) is None)
check("tool_shell refuses an environment dump",
      fb.tool_shell({"command": "printenv TINYCMDR_WEB_TOKEN"}, {}).startswith("REFUSED"))
saved_token = fb.os.environ.get("TINYCMDR_WEB_TOKEN")
fb.os.environ["TINYCMDR_WEB_TOKEN"] = "suite-secret-value"
fb.os.environ["TINYCMDR_SUITE_ORDINARY"] = "kept"
try:
    env = fb._child_env()
    check("the child environment drops the web token",
          "TINYCMDR_WEB_TOKEN" not in env)
    check("the child environment keeps ordinary variables",
          env.get("TINYCMDR_SUITE_ORDINARY") == "kept")
    _rc, _out, _err, _to = fb.run_capture(
        [sys.executable, "-c",
         "import os; print(os.environ.get('TINYCMDR_WEB_TOKEN', 'absent'))"],
        10)
    check("a child process cannot read the web token", "suite-secret-value" not in _out)
finally:
    fb.os.environ.pop("TINYCMDR_SUITE_ORDINARY", None)
    if saved_token is None:
        fb.os.environ.pop("TINYCMDR_WEB_TOKEN", None)
    else:
        fb.os.environ["TINYCMDR_WEB_TOKEN"] = saved_token
if link is not None:
    link.unlink(missing_ok=True)

# ---------------------------------------------------------- exec tier for ./tools/
saved_mode = fb.CONFIG["agent"].get("approval_mode")
tools_py = Path(fb.REGISTRY.tools_dir) / "gate_tier_probe.py"
try:
    fb.CONFIG["agent"]["approval_mode"] = "write"
    asked = []
    out = fb._tools_dir_write_gate(
        str(tools_py), {"confirm_cb": lambda q: (asked.append(q), False)[1]})
    check("a tools write asks the exec question in write mode",
          bool(asked) and out and out.startswith("DECLINED"), out)
    tools_py.unlink(missing_ok=True)
    out = fb.tool_write_file({"path": str(tools_py), "content": "NAME = 'x'\n"},
                             {"confirm_cb": lambda q: False})
    check("...and the file does not land without the answer",
          isinstance(out, str) and out.startswith("DECLINED")
          and not tools_py.exists(), out)
    out = fb._tools_dir_write_gate(str(tools_py), {"capabilities": "write"})
    check("a write-only child may not write executable tools",
          isinstance(out, str) and out.startswith("REFUSED"), out)
    fb.CONFIG["agent"]["approval_mode"] = "auto"
    check("auto mode still allows a tool write",
          fb._tools_dir_write_gate(str(tools_py), {}) is None)
    fb.CONFIG["agent"]["approval_mode"] = "write"
    check("an ordinary write is not the exec tier",
          fb._tools_dir_write_gate(str(fb.BASE_DIR / "notes.txt"), {}) is None)
    out = fb.resolve_approval("create_tool", {"name": "x", "code": "NAME = 'x'"},
                              {"confirm_cb": lambda q: False})
    check("create_tool is exec-tier under write mode",
          isinstance(out, str) and out.startswith("DECLINED"), out)
finally:
    tools_py.unlink(missing_ok=True)
    fb.CONFIG["agent"]["approval_mode"] = saved_mode

# ---------------------------------------------------------- approval trust root and skills
if fb._volume_folds_case(str(fb.BASE_DIR)):
    out = fb._surface_write_gate(str(fb.BASE_DIR / "CONFIRM-ALLOW.JSON"), "test", {})
    check("a case-variant write to the approval trust root is refused",
          out and "trust root" in out, out)
else:
    check("a case-variant trust root is a different file on a case-sensitive volume", True)
skills_calls = []
fb._surface_write_gate(str(fb.BASE_DIR / "skills" / "new.md"), "test",
                       {"confirm_cb": lambda q: (skills_calls.append(q), False)[1]})
check("a skills write goes through the confirm door", bool(skills_calls))

got = [fb._A2A_RUN_SLOTS.acquire(blocking=False)
       for _ in range(fb.A2A_MAX_CONCURRENT)]
check("every run slot can be taken", all(got), got)
check("the next run is refused, not queued",
      not fb._A2A_RUN_SLOTS.acquire(blocking=False))
for _ in got:
    fb._A2A_RUN_SLOTS.release()

# ---------------------------------------------------------------- log scrubbing
saved_secrets = fb._SECRETS
fb._SECRETS = list(saved_secrets) + ["SUITE-LOG-SECRET-9"]
try:
    try:
        raise RuntimeError("GET https://api.example/botSUITE-LOG-SECRET-9/sendMessage")
    except RuntimeError:
        _exc = sys.exc_info()
    record = logging.LogRecord("suite", logging.ERROR, __file__, 0,
                               "transport failed", (), _exc)
    text = fb._ScrubFormatter("%(message)s").format(record)
    check("a formatted traceback is scrubbed",
          "SUITE-LOG-SECRET-9" not in text and "redacted" in text, text[:200])
finally:
    fb._SECRETS = saved_secrets

saved_update = fb.CONFIG["agent"].get("update_url")
try:
    fb.CONFIG["agent"]["update_url"] = "javascript:alert(1)"
    url = fb._release_page_url()
    check("a non-http update_url cannot reach the page",
          url.startswith("https://") and "javascript" not in url, url)
    fb.CONFIG["agent"]["update_url"] = "https://example.invalid/releases/latest/download"
    url = fb._release_page_url()
    check("a normal update_url builds the release link",
          url == "https://example.invalid/releases/tag/v%s" % fb.VERSION, url)
finally:
    if saved_update is None:
        fb.CONFIG["agent"].pop("update_url", None)
    else:
        fb.CONFIG["agent"]["update_url"] = saved_update

# ---------------------------------------------------------------- log permissions
work = Path(tempfile.mkdtemp(prefix="tinycmdr-security-"))
try:
    logs = work / "logs"
    logs.mkdir()
    proc = logs / "proc-b1.log"
    proc.write_text("a job's output\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(logs, 0o755)
        os.chmod(proc, 0o644)
    saved_base = fb.BASE_DIR
    fb.BASE_DIR = work
    try:
        fb._tighten_log_perms()
    finally:
        fb.BASE_DIR = saved_base
    if os.name != "nt":
        check("logs/ is owner-only",
              stat.S_IMODE(logs.stat().st_mode) == 0o700,
              oct(stat.S_IMODE(logs.stat().st_mode)))
        check("a log file inside it is owner-only",
              stat.S_IMODE(proc.stat().st_mode) == 0o600,
              oct(stat.S_IMODE(proc.stat().st_mode)))
    else:
        check("the log folder still exists under Windows ACLs", logs.is_dir())

    # The handler tightens the file at the one place it is opened, including the
    # reopen after a failed write.
    hpath = work / "tinycmdr.log"
    fh = fb._LoudRotatingFileHandler(hpath, maxBytes=4096, backupCount=0)
    try:
        fh.emit(logging.makeLogRecord({"msg": "a line", "levelno": logging.INFO,
                                        "levelname": "INFO"}))
    finally:
        fh.close()
    check("the handler created its file", hpath.exists())
    if os.name != "nt":
        check("the handler's file is owner-only",
              stat.S_IMODE(hpath.stat().st_mode) == 0o600,
              oct(stat.S_IMODE(hpath.stat().st_mode)))

    # Quoted unbalanced parens and nested substitutions must not blind is_blocked.
    check("quoted '(' inside $(...) does not blind is_blocked",
          fb.is_blocked('echo "$(echo "(" ; sudo wipefs -a /dev/sda)"') is not None)
    check("nested $(echo $(...)) is scanned by is_blocked",
          fb.is_blocked("echo $(echo $(sudo wipefs -a /dev/sda))") is not None)

    # Multi-segment script invocations must scan every script, not stop at the first.
    ok_sh = work / "ok_multi.sh"
    bad_sh = work / "bad_multi.sh"
    ok_sh.write_text("echo ok\n", encoding="utf-8")
    bad_sh.write_text("sudo wipefs -a /dev/sda\n", encoding="utf-8")
    ref_multi = fb._script_run_refusal(
        f"bash {ok_sh} && bash {bad_sh}", "shell", {"session_key": "sec-multi"})
    check("multi-segment script run scans past the first benign script",
          bool(ref_multi) and "BLOCKED" in ref_multi, ref_multi)

    # _SecretSet.replace keeps scrubbing atomic and _env_set masks newly written secrets
    # without polluting os.environ for unrelated subprocesses.
    _tmp_env = fb.ENV_FILE
    fb.ENV_FILE = work / ".env"
    try:
        fb._env_set("TINYCMDR_SUITE_TEMP_TOKEN", "topsecret-v124-tok")
        check("_env_set masks the secret immediately without mutating os.environ",
              "TINYCMDR_SUITE_TEMP_TOKEN" not in fb.os.environ
              and "topsecret-v124-tok" not in fb.scrub("leaked topsecret-v124-tok"))
    finally:
        fb.ENV_FILE = _tmp_env
        fb._refresh_secrets()

    # Stock patch.py must honor file_path_gate / file_write_gate from ctx.
    import importlib.util as _ilu
    _pspec = _ilu.spec_from_file_location("patch_sec_probe", BASE / "tools" / "patch.py")
    _pmod = _ilu.module_from_spec(_pspec)
    _pspec.loader.exec_module(_pmod)
    _pctx = {"file_path_gate": lambda p, subj="tool": fb._file_path_gate(p, subj, {}),
             "file_write_gate": lambda p, body, subj="tool": fb._file_write_gate(p, body, subj, {})}
    _env_p = work / ".env"
    _env_p.write_text("K=1\n", encoding="utf-8")
    _pout = _pmod.run({"path": str(_env_p), "old_string": "K=1", "new_string": "K=2"}, _pctx)
    check("tools/patch.py refuses editing .env under file_path_gate",
          _pout.startswith("REFUSED"), _pout)

    # S1: reasoning_content and archived transcripts must scrub secrets before persistence.
    _tmp_env2 = fb.ENV_FILE
    fb.ENV_FILE = work / ".env"
    try:
        fb._env_set("CUSTOM_CLOUD_SECRET", "sk-secret-reasoning-998877")
        _hmsg = fb._history_assistant({
            "role": "assistant",
            "content": "clean reply",
            "reasoning_content": "checked token sk-secret-reasoning-998877 in memory",
        }, "clean reply")
        check("_history_assistant scrubs secrets inside reasoning_content",
              "sk-secret-reasoning-998877" not in (_hmsg.get("reasoning_content") or ""),
              _hmsg)
        fb.AGENT._save_transcript("scrub-sess", [{
            "role": "assistant",
            "content": "body sk-secret-reasoning-998877",
            "reasoning_content": "think sk-secret-reasoning-998877",
            "tool_calls": [{"id": "t1", "function": {
                "name": "shell", "arguments": '{"command":"echo sk-secret-reasoning-998877"}'}}],
        }], "unit_test")
        _tr_file = fb.SESSIONS_DIR / "scrub-sess.transcript.jsonl"
        _tr_raw = _tr_file.read_text(encoding="utf-8") if _tr_file.exists() else ""
        check("_save_transcript scrubs content, reasoning_content, and tool_calls",
              bool(_tr_raw) and "sk-secret-reasoning-998877" not in _tr_raw, _tr_raw[:240])

        # S2: _child_env strips .env-loaded keys, SUDO_PASSWORD, and configured api_key_env,
        # while honoring agent.expose_env and extra_keep (manifest requires_env).
        _saved_os = {k: fb.os.environ.get(k) for k in (
            "CUSTOM_CLOUD_SECRET", "SUDO_PASSWORD", "ALT_PROVIDER_KEY",
            "EXPOSED_WORK_VAR", "MANIFEST_NEEDED_KEY")}
        _saved_expose = fb.CONFIG["agent"].get("expose_env")
        _saved_fbs = list(fb.CONFIG["llm"].get("fallbacks") or [])
        try:
            (work / ".env").write_text(
                "CUSTOM_CLOUD_SECRET=sk-secret-reasoning-998877\n"
                "EXPOSED_WORK_VAR=allowed-val\n"
                "MANIFEST_NEEDED_KEY=manifest-val\n", encoding="utf-8")
            fb._load_env_file()
            fb.os.environ["SUDO_PASSWORD"] = "root-pass-xyz"
            fb.os.environ["ALT_PROVIDER_KEY"] = "alt-key-xyz"
            fb.CONFIG["llm"]["fallbacks"] = [
                {"base_url": "https://api.example.com/v1", "model": "m",
                 "api_key_env": "ALT_PROVIDER_KEY"}]
            fb.CONFIG["agent"]["expose_env"] = ["EXPOSED_WORK_VAR"]
            _cenv = fb._child_env(extra_keep=("MANIFEST_NEEDED_KEY",))
            check("_child_env strips .env keys, SUDO_PASSWORD, and configured api_key_env",
                  "CUSTOM_CLOUD_SECRET" not in _cenv
                  and "SUDO_PASSWORD" not in _cenv
                  and "ALT_PROVIDER_KEY" not in _cenv, sorted(_cenv.keys()))
            check("_child_env preserves PATH, agent.expose_env, and manifest requires_env",
                  "PATH" in _cenv
                  and _cenv.get("EXPOSED_WORK_VAR") == "allowed-val"
                  and _cenv.get("MANIFEST_NEEDED_KEY") == "manifest-val")
        finally:
            for _k, _v in _saved_os.items():
                if _v is None:
                    fb.os.environ.pop(_k, None)
                else:
                    fb.os.environ[_k] = _v
            fb.CONFIG["agent"]["expose_env"] = _saved_expose or []
            fb.CONFIG["llm"]["fallbacks"] = _saved_fbs
    finally:
        fb.ENV_FILE = _tmp_env2
        fb._refresh_secrets()

    # ---- write_file refuses _secret_path, active reasoning_content & memory update tags scrub,
    #      and _script_run_refusal checks every script for block before returning confirm ----
    _env_target = work / "sub-secret" / ".env"
    _env_res = fb.tool_write_file({"path": str(_env_target), "content": "KEY=1\n"},
                                  {"session_key": "sec-wf"})
    check("tool_write_file hard-refuses _secret_path (.env)",
          isinstance(_env_res, str) and _env_res.startswith("REFUSED")
          and not _env_target.exists(), _env_res)

    _ok_sh = work / "confirm_only.sh"
    _bad_sh = work / "blocked_second.sh"
    _ok_sh.write_text("reboot\n", encoding="utf-8")
    _bad_sh.write_text("rm -rf /\n", encoding="utf-8")
    _sctx = {"session_key": "sec-script-order", "confirm_cb": lambda *a, **kw: True}
    fb._note_written(_ok_sh, _sctx)
    fb._note_written(_bad_sh, _sctx)
    _sref = fb._script_run_refusal(f"bash {_ok_sh} && bash {_bad_sh}", "shell", _sctx)
    check("_script_run_refusal blocks when a later script holds a block-tier command",
          isinstance(_sref, str) and "BLOCKED" in _sref.upper(), _sref)

    _saved_sec = fb._SECRETS
    try:
        fb._SECRETS = fb._SecretSet(["SUPER_SECRET_TOKEN_98765"])
        _nmsg = fb._normalize_assistant_message(
            {"role": "assistant", "content": "ok",
             "reasoning_content": "saw SUPER_SECRET_TOKEN_98765 here"})
        check("_normalize_assistant_message scrubs active-turn reasoning_content",
              "SUPER_SECRET_TOKEN_98765" not in (_nmsg.get("reasoning_content") or ""),
              _nmsg.get("reasoning_content"))

        _saved_mem = (fb.MEMORY_DIR, fb.MEMORY_INDEX, fb.MEMORY_LOG, fb.MEMORY_LOCK_FILE)
        _mdir = work / "mem-tags"
        try:
            fb.MEMORY_DIR = _mdir
            fb.MEMORY_INDEX = _mdir / "index.md"
            fb.MEMORY_LOG = _mdir / "log.md"
            fb.MEMORY_LOCK_FILE = _mdir / ".lock"
            fb.tool_memory({"action": "add", "title": "Tag Scrub Fact",
                            "body": "Body line", "tags": ["safe"]}, {})
            _rows = fb.memory_scan()
            _cid = _rows[0]["id"]
            fb.tool_memory({"action": "update", "id": _cid,
                            "tags": ["SUPER_SECRET_TOKEN_98765"]}, {})
            _txt = (_mdir / f"{_cid}.md").read_text(encoding="utf-8")
            check("tool_memory update scrubs secrets from tags",
                  "SUPER_SECRET_TOKEN_98765" not in _txt, _txt)
        finally:
            fb.MEMORY_DIR, fb.MEMORY_INDEX, fb.MEMORY_LOG, fb.MEMORY_LOCK_FILE = _saved_mem
    finally:
        fb._SECRETS = _saved_sec
finally:
    shutil.rmtree(work, ignore_errors=True)

print()
if FAILURES:
    print(f"{len(FAILURES)} check(s) failed: " + ", ".join(FAILURES))
    sys.exit(1)
print(f"{len(PASSES)} security checks passed")
