"""Run the web UI's own page script and grade what it renders.

The HTTP suite (test_webui.py) only ever looked at the SERVER's line buffer.
Both defects were in the PAGE's renderer, so they sailed
through every "green" release:

  * the page keyed its DOM nodes by the bare line index, and every run numbers
    its lines from zero - so run 2's first line landed on run 1's first node at
    the TOP of the log ("my previous message got bumped away forever"), and
  * it only ever asked the server for lines at or after the last index it had
    final answer) was never re-read once its index was behind that cursor. The
    page kept the truncated snapshot and the real answer never appeared.

Here the real page script is extracted from tinycmdr.py and executed in Node
against a DOM shim and a fake server that mirrors WebRun's line semantics, so
the renderer is graded the way a browser really uses it. Exits 77 (SKIP, never a
green 0) when node is not installed.

    python tests/test_webui_page.py
"""
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# The ok/FAIL lines quote what the PAGE rendered, and the offer line carries the
# paperclip; a legacy console (cp1252) refused it and the suite died printing its own
# ok-line (measured 2026-10-09 on windows-latest). Same hardening as tinycmdr.py and
# run_all.py, so a standalone run on that console cannot crash either.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:                                       # not a TextIOWrapper, or closed
        pass

BASE = Path(__file__).resolve().parent.parent
# TINYCMDR_SRC points the page reader at a reverted build, so a fix can be watched
# going red (tests/run_all.py clears it for a normal run).
SRC = BASE / (os.environ.get("TINYCMDR_SRC") or "tinycmdr.py")
HARNESS = Path(__file__).resolve().parent / "webui_page_harness.js"
NODE = shutil.which("node") or shutil.which("node.exe")

FAILS = []

# No node, nothing graded - and that is not a pass. This suite used to print a SKIP
# line and return 0; tests/run_all.py counts 77 as red.
SKIP_EXIT = 77


def check(cond, what):
    if not cond:
        FAILS.append(what)
        print(f"FAIL {what}")
    else:
        print(f"ok   {what}")


def page_script():
    """The <script> body of WEB_PAGE, as the SERVER renders it.

    This used to slice the raw text of tinycmdr.py between the triple quotes,
    which is NOT the page: by the time the server sends it, Python has already
    interpreted the literal. A single backslash-n in there arrives in the
    browser as a REAL newline inside a JS string literal, which is a syntax
    error for the whole <script> - and the raw text still reads as valid
    JavaScript, so this suite stayed green while every browser got a dead page
    (Send did nothing, Enter inserted a newline, the token stayed in the URL
    because the early script never ran). Evaluate the literal instead, so what
    is graded here is the string the browser receives.
    """
    src = SRC.read_text(encoding="utf-8")
    page = None
    for node in ast.walk(ast.parse(src)):
        if (isinstance(node, ast.Assign) and node.targets
                and getattr(node.targets[0], "id", "") == "WEB_PAGE"):
            page = ast.literal_eval(node.value)
    if not isinstance(page, str):
        raise SystemExit("WEB_PAGE is not a plain string literal in tinycmdr.py")
    page = page.replace("{{VERSION}}", "harness")
    m = re.search(r"<script>(.*?)</script>", page, re.S)
    if not m:
        raise SystemExit("no <script> block in WEB_PAGE")
    return m.group(1)


def page_served_assets():
    """Every asset the page's routes actually serve, derived from the code.

    The derivation lives in maintenance/package_assets.py - ONE place, because the
    package check, this manifest check and the installer check must agree, and a second
    copy of the derivation is the next list that drifts (see that file's docstring).
    """
    sys.path.insert(0, str(BASE / "maintenance"))
    from package_assets import served_assets
    return served_assets(BASE)


def package_manifest_check():
    """(assets missing from SHIP, stylesheet font refs the server would 404).

    SHIP is read from the source, not imported: importing build-package.py pulls the
    fleet's private inventory (maintenance/private_rules.py), which is not on the
    suite's import path and must never be needed to grade a public package.
    """
    bp = (BASE / "maintenance" / "build-package.py").read_text(encoding="utf-8")
    ship = set()
    for node in ast.walk(ast.parse(bp)):
        if (isinstance(node, ast.Assign) and node.targets
                and getattr(node.targets[0], "id", "") == "SHIP"):
            ship = set(ast.literal_eval(node.value))
    assets, stray = page_served_assets()
    return sorted(a for a in assets if a not in ship), stray


def run_page(scenario, script):
    with tempfile.TemporaryDirectory() as d:
        sp = Path(d) / "scenario.json"
        pp = Path(d) / "page.js"
        sp.write_text(json.dumps(scenario), encoding="utf-8")
        pp.write_text(script, encoding="utf-8")
        p = subprocess.run([NODE, str(HARNESS), str(sp), str(pp)],
                           capture_output=True, encoding="utf-8",
                           errors="replace", timeout=120)
    if not (p.stdout or "").startswith("{"):
        raise SystemExit(f"harness failed: {p.returncode} {p.stderr[:400]}")
    return json.loads(p.stdout)


def drawn(res):
    """Every node on the page, in document order, as (kind, text).

    The kind is the node's own token among the classes - not the LAST one: a copyable
    answer is `msg final copyable`, and taking the last token read it as `copyable`
    .
    """
    out = []
    for r in res["rendered"]:
        toks = [c for c in r["cls"].split() if c not in ("msg", "copyable")]
        out.append((toks[-1] if toks else "", r["text"]))
    return out


def where(res, needle, cls=None):
    """Index of the first drawn node whose text contains needle, else -1."""
    for n, (c, t) in enumerate(drawn(res)):
        if needle in t and (cls is None or c == cls):
            return n
    return -1


def count(res, needle, cls=None):
    return sum(1 for c, t in drawn(res) if needle in t and (cls is None or c == cls))


def has(res, needle, cls=None):
    return where(res, needle, cls) >= 0


def main():
    # -- 0. the package ships what the page asks for ---------------------------
    # 1.0.68/1.0.69 shipped /page.css as a 404 (see page_served_assets). This runs
    # before the node gate: it needs no browser and must not skip on a box that
    # cannot render the page.
    missing, stray = package_manifest_check()
    check(not missing,
          f"every asset the page's routes serve is in the package manifest ({missing})")
    check(not stray,
          f"every font the stylesheet asks for is one WEB_FONTS serves ({stray})")

    if not NODE:
        print("SKIP node is not installed; cannot run the page renderer")
        return SKIP_EXIT
    script = page_script()
    print(f"node {NODE}")
    print(f"page script: {len(script)} chars")

    # The token is never persisted: the login is the HttpOnly cookie POST /api/login
    # answers with, and localStorage - readable by any script on the page - is not a
    # place for it (audit 2026-12-06, 2.8). Every scenario below also reads the store
    # back (`res.token`); this catches a write on a path no scenario walks.
    _writes = [l.strip() for l in script.splitlines()
               if "localStorage.fb_token" in l and "removeItem" not in l]
    check(not _writes,
          f"the page never writes its token to localStorage ({_writes[:1]})")

    # -- 1. two runs in one page: the second must not overwrite the first -----
    sc = {
        "runs": [
            [["say", "part one"],
             ["say", "part one part two"], ["final", "part one part two three"]],
            [["final", "answer two"]],
        ],
        "steps": [
            {"kind": "message", "text": "first question", "polls": 14},
            {"kind": "message", "text": "second question", "polls": 14},
        ],
    }
    res = run_page(sc, script)
    check(not res["errors"], f"the page script runs clean ({res['errors'][:1]})")
    check(has(res, "first question"), "the first run's message is still on the page")
    check(has(res, "second question"), "the second run's message is on the page too")
    check(has(res, "answer two"), "the second run's answer is shown")
    check(has(res, "part one part two three"),
          "the first run's answer survived the second run")
    check(count(res, "first question") == 1 and count(res, "second question") == 1,
          "each message is drawn exactly once")
    check(-1 < where(res, "first question") < where(res, "second question"),
          "run 2 is drawn below run 1, not over the top of it")
    check(len(res["rendered"]) == 4,
          f"the transcript holds two messages and two answers, nothing else "
          f"(got {len(res['rendered'])})")
    check(not any(not t for _c, t in drawn(res)),
          "no empty container is left behind in the transcript")
    check(not res.get("token"),
          f"the handed-over token is dropped from localStorage ({res.get('token')!r})")

    # the ONE status chip: a finished run must leave it at ready, with the dot's state
    # agreeing - the chip used to stay "working" after a run while a second pill in the
    # app bar said otherwise (2026-10-04)
    check(res.get("stage") == "ready" and res.get("stageS") == "ready",
          f"a finished run leaves the status chip ready "
          f"({res.get('stage')!r}/{res.get('stageS')!r})")

    # -- 1b. the token prompt: a good cookie is not a reason to ask ------------
    # The page cannot read the HttpOnly cookie, so it probes GET /api/login first: 200
    # means the cookie authenticates and no prompt appears; 401 means a fresh browser
    # that must be asked. The old boot prompted on every visit regardless - the
    # operator's re-entry (2026-10-04).
    sc = {"runs": [[["final", "hi"]]],
          "steps": [{"kind": "message", "text": "hello", "polls": 6}],
          "no_token": True, "login_ok": True}
    res = run_page(sc, script)
    check(res["prompts"] == 0,
          f"a browser whose cookie already authenticates is not asked for the token "
          f"({res['prompts']} prompt(s))")
    sc.pop("login_ok")
    res = run_page(sc, script)
    check(res["prompts"] == 1 and res.get("token") is None,
          f"and a browser the server refuses IS asked, and the handover drops it again "
          f"({res['prompts']} prompt(s), token {res.get('token')!r})")

    # -- 1c. a stale login on any GET: one prompt, a handover POST, one retry --------
    # The bare "unauthorized" note with no way back was reported
    # (2026-10-04: "why do all my pages to tinycmdr webui say unauthorized now"). The
    # page clears the token, asks once with the way back named, hands the answer over
    # through POST /api/login (the HttpOnly cookie; the token is never persisted), and
    # retries the GET on the cookie.
    sc = {"runs": [], "steps": [{"kind": "polls", "n": 3}], "auth_401_once": True}
    res = run_page(sc, script)
    check(res["prompts"] == 1 and not res["errors"],
          f"a refused GET prompts once and is retried ({res['prompts']} prompt(s))")
    check("POST:hdr" in res["logins"],
          f"...through the /api/login handover, not a stored token ({res['logins']})")
    check(res.get("token") is None,
          f"...and the answer never reaches localStorage ({res.get('token')!r})")

    # -- 1d. a model's markdown renders (Mattermost always did; the page printed it
    # raw - "tried to use a markdown table but in the webui it looks all stupid") -----
    sc = {"runs": [[["say", "| item | count |\n| --- | --- |\n| **bolt** | 12 |"],
                    ["final", "Done.\n\n- first\n- second\n\n`code` and "
                              "https://example.com/x"]]],
          "steps": [{"kind": "message", "text": "a table please", "polls": 10}]}
    res = run_page(sc, script)
    txt = " ".join(t for _c, t in drawn(res))
    check("bolt" in txt and "12" in txt,
          f"a markdown table's cells render ({txt[-80:]!r})")
    check("| ---" not in txt and "**" not in txt,
          "and no markdown punctuation reaches the page as literal text")
    check("first" in txt and "second" in txt and "example.com" in txt,
          "lists and bare URLs render too")

    # -- 1e. the rail toggle re-tracks the layout (the click used to strand the stage
    # in the sidebar's 292px column) --------------------------------------------
    sc = {"runs": [], "steps": [{"kind": "click", "id": "menu", "polls": 2}]}
    res = run_page(sc, script)
    check("rail-hidden" in res.get("bodyCls", ""),
          f"clicking the menu hides the rail via the body class ({res.get('bodyCls')!r})")
    sc = {"runs": [], "steps": [{"kind": "click", "id": "menu", "polls": 2},
                               {"kind": "click", "id": "menu", "polls": 2}]}
    res = run_page(sc, script)
    check("rail-hidden" not in res.get("bodyCls", ""),
          "and clicking it again brings the rail back")

    # -- 1f. search INSIDE conversations (the rail's box only filtered titles) ----------
    sc = {"runs": [], "search_hits": [
              {"key": "web-x", "title": "token rotation", "role": "assistant",
               "snippet": "run tinycmdr token set TINYCMDR_WEB_TOKEN"}],
          "steps": [{"kind": "input", "id": "filter", "text": "rotate token",
                     "polls": 4}]}
    res = run_page(sc, script)
    check(res.get("hitsShown") and "token rotation" in res.get("hits", ""),
          f"the rail's search shows matches found inside conversations "
          f"({(res.get('hits') or '')[:60]!r})")
    check("TINYCMDR_WEB_TOKEN" in res.get("hits", ""), "with the matching snippet")

    # -- 1g. the header's model control: the roster fills the select, picking one
    # switches it (the page could change the model only by typing a command) --------
    sc = {"runs": [],
          "models": {"current": "main",
                     "models": [{"name": "main", "url": "http://127.0.0.1:1/v1",
                                 "local": True, "alias": False, "send_as": "main"},
                                {"name": "cloud-b", "url": "https://api.example.com/v1",
                                 "local": False, "alias": False, "send_as": "cloud-b"}]},
          "steps": [{"kind": "polls", "n": 3},
                    {"kind": "change", "id": "model", "value": "cloud-b", "polls": 6}]}
    res = run_page(sc, script)
    check(not res["errors"], f"the page script runs clean ({res['errors'][:1]})")
    check(res["modelValues"] == ["main", "cloud-b"],
          f"the catalog fills the header control ({res['modelValues']})")
    key = (res.get("state") or {}).get("sessionKey")
    check(res["modelPosts"] == [{"name": "cloud-b", "global": True, "session": key}],
          f"picking a model switches it for every conversation ({res['modelPosts']})")
    check(has(res, "Global model for ALL conversations"),
          "and the server's reply is drawn in the transcript")
    check(res.get("modelValue") == "cloud-b",
          f"the control follows the switch ({res.get('modelValue')!r})")

    # -- 2. a line that grows in place must reach its final text --------------
    full = "The sky is blue because of Rayleigh scattering."
    sc = {
        "runs": [[["say", "The sky is blue"],
                  ["say", "The sky is blue because of Rayleigh"],
                  ["final", full]]],
        "steps": [{"kind": "message", "text": "why is the sky blue", "polls": 16}],
    }
    res = run_page(sc, script)
    check(has(res, full), "a growing line ends up showing its full text")
    check(has(res, full, "final"), "and it is drawn as the final answer")
    check(count(res, "The sky is blue") == 1,
          f"the line is replaced in place, not appended ({count(res, 'The sky is blue')})")
    check(not has(res, "because of Rayleigh scattering", "thinking"),
          "the finished text is not left behind as a 'thinking' line")

    # -- 3. mid-run steers: echoed after the run's own message, nothing lost --
    sc = {
        "runs": [
            [["say", "thinking out loud"], ["say", "thinking out loud about disks"],
             ["final", "all done"]],
        ],
        "busy_reply": True,
        "steps": [
            {"kind": "message", "text": "check the disk", "polls": 1},
            {"kind": "type", "text": "also check free space", "polls": 10},
        ],
    }
    res = run_page(sc, script)
    check(not res["errors"], f"the steer path runs clean ({res['errors'][:1]})")
    check(has(res, "check the disk"), "the original message survives a steer")
    check(has(res, "also check free space"), "the steering message is shown")
    check(-1 < where(res, "check the disk") < where(res, "also check free space"),
          "the steer is drawn BELOW the message it steers")
    check(has(res, "all done"), "the answer still arrives after the steer")
    check(count(res, "thinking out loud") == 1,
          "the growing 'thinking' line is not duplicated")
    check(where(res, "thinking out loud") < where(res, "all done"),
          "thinking stays above the answer it preceded")

    # -- 4. tool calls interleaved with thinking, in order --------------------
    sc = {
        "runs": [[["thinking", "I should check the disk"], ["tool", "shell(Get-PSDrive)"],
                  ["tool_done", "✓ shell · 0.4s"], ["thinking", "the disk is fine"],
                  ["final", "C: is 40% free"]]],
        "steps": [{"kind": "message", "text": "check the disk", "polls": 16}],
    }
    res = run_page(sc, script)
    seq = [c for c, _ in drawn(res) if c in ("you", "thinking", "tool", "tool_done", "final")]
    check(seq == ["you", "thinking", "tool", "tool_done", "thinking", "final"],
          f"thinking, tool, result, thinking, answer are in order (got {seq})")
    check(count(res, "I should check the disk") == 1
          and count(res, "the disk is fine") == 1,
          "two separate thinking turns stay separate lines")
    check(where(res, "I should check the disk") < where(res, "shell(Get-PSDrive)")
          < where(res, "✓ shell") < where(res, "the disk is fine")
          < where(res, "C: is 40% free"),
          "each turn sits below the one before it, with no text under a tool result")

    # -- 5. one answer per run, even polled to the end ------------------------
    sc = {
        "runs": [[["final", "one answer"]]],
        "steps": [{"kind": "message", "text": "after reload", "polls": 12},
                  {"kind": "polls", "n": 8}],
    }
    res = run_page(sc, script)
    check(count(res, "one answer") == 1,
          f"an answer is drawn once, not once per poll ({count(res, 'one answer')})")
    check(count(res, "after reload") == 1, "the message is drawn once too")

    # -- 6. reload mid-run: re-attach, never re-post (the reported defect) ----
    # A page that just loaded has no run id. It used to post its message, the
    # server turned that into a steer of the run already going, and the operator
    # watched their own message appear a second time while the first was shoved
    # away. It now asks /api/live and re-attaches.
    sc = {
        "runs": [[["say", "working on it"], ["say", "working on it still"],
                  ["final", "the answer"]]],
        "steps": [
            {"kind": "message", "text": "check the disk", "polls": 1},
            {"kind": "reload"},
            {"kind": "polls", "n": 12},
        ],
    }
    res = run_page(sc, script)
    check(res["pages"] == 2, f"the page really was reloaded ({res['pages']} loads)")
    check(not res["errors"], f"the reloaded page runs clean ({res['errors'][:1]})")
    check(len(res["runs"]) == 1, "a reload does not start a second run")
    check(count(res, "check the disk") == 1,
          f"the reloaded page does not repeat the operator's message "
          f"({count(res, 'check the disk')})")
    check(count(res, "working on it still") == 1,
          f"and does not redraw the line the model is still growing "
          f"({count(res, 'working on it still')})")
    check(has(res, "the answer"), "the re-attached page still receives the answer")
    check(-1 < where(res, "check the disk") < where(res, "the answer"),
          "and draws it below the message, in order")

    # -- 5. the rail: a new conversation must not inherit the old transcript --
    # The lane used to have exactly one conversation, so "new" was the same as
    # wiped-and-forgotten. Now the page keeps two apart, and a reload of the new
    # one paints only the new one - from the server, not from this browser.
    sc = {
        "runs": [[["final", "old answer"]], [["final", "fresh answer"]]],
        "steps": [
            {"kind": "message", "text": "old question", "polls": 14},
            {"kind": "call", "fn": "newConversation", "polls": 6,
             "args": []},
            {"kind": "message", "text": "fresh question", "polls": 14},
        ],
    }
    res = run_page(sc, script)
    check(not res["errors"], f"the rail scenario runs clean ({res['errors'][:1]})")
    check(res["state"].get("sessionKey") == "web-new1",
          f"the page switched to the conversation the server made "
          f"({res['state'].get('sessionKey')})")
    check(res["state"].get("sessions") and
          any(s["key"] == "web-new1" for s in res["state"]["sessions"]),
          "and that conversation is in the rail")
    check(has(res, "fresh question") and has(res, "fresh answer"),
          "the new conversation holds its own message and its own answer")
    check(not has(res, "old question"),
          "the old conversation's message is not in it")
    check(not has(res, "old answer"), "nor is its answer")
    check(len(res["runs"]) == 2,
          f"the host ran two tasks in two conversations ({len(res['runs'])})")

    # ...and a reload of the new conversation paints it from the server
    sc = {
        "runs": [[["final", "old answer"]], [["final", "fresh answer"]]],
        "steps": [
            {"kind": "message", "text": "old question", "polls": 14},
            {"kind": "call", "fn": "newConversation", "polls": 6, "args": []},
            {"kind": "message", "text": "fresh question", "polls": 14},
            {"kind": "reload", "polls": 6},
        ],
    }
    res = run_page(sc, script)
    check(not res["errors"], f"the reloaded rail is clean ({res['errors'][:1]})")
    check(res["state"].get("sessionKey") == "web-new1",
          f"a reload comes back to the conversation it was in "
          f"({res['state'].get('sessionKey')})")
    check(count(res, "fresh question") == 1,
          f"the message is painted once from the server ({count(res, 'fresh question')})")
    check(not has(res, "old question"),
          "and the other conversation's lines do not bleed into it")

    # -- the copy button: on the answer and on command output, not on chatter --
    # The operator asked for a quick click-to-copy on the agent's boxes, upper right.
    # The clipboard is the thing that has to be right: the timestamp on an answer is
    # chrome and the button's own label is not content, so neither may be copied.
    answer = "here is how:\n\ndocker ps\n\nthat is the list"
    tool_out = "Get-ChildItem C:/temp" + chr(10) + "C:\\temp\\notes.txt"
    sc = {
        "runs": [[["thinking", "thinking about the disk"],
                  ["tool", "shell(Get-ChildItem C:/temp)"],
                  ["tool_done", tool_out],
                  ["final", answer]]],
        "steps": [
            {"kind": "message", "text": "look at the disk", "polls": 14},
            {"kind": "copy", "text": "docker ps", "cls": "final"},
            {"kind": "copy", "text": "Get-ChildItem", "cls": "tool_done"},
            {"kind": "polls", "n": 2},
        ],
    }
    res = run_page(sc, script)
    check(not res["errors"], f"the copy path runs clean ({res['errors'][:1]})")
    fin = [r for r in res["rendered"] if "final" in r["cls"].split()]
    tool = [r for r in res["rendered"] if "tool_done" in r["cls"].split()]
    think = [r for r in res["rendered"] if "thinking" in r["cls"].split()]
    check(fin and fin[0]["hasCopy"], "the answer box carries a copy button")
    check(tool and tool[0]["hasCopy"], "a command-output box carries one too")
    check(think and not think[0]["hasCopy"],
          "narration does not: the transcript stays quiet to read")
    copied = res.get("copied") or []
    check(len(copied) == 2, f"both clicks put text on the clipboard ({len(copied)})")
    check(bool(copied) and copied[0] == answer,
          f"an answer is copied EXACTLY - no timer, no button label "
          f"({copied[:1]!r})")
    check(len(copied) > 1 and copied[1] == tool_out,
          "...and a tool box copies its own output, line breaks and all")

    # -- the token handover: the link carries it, the page uses it and hides it --
    # The installer prints http://127.0.0.1:8787/?token=... and the page is meant
    # to take the token from that link, remember it and leave the address bar
    # clean. Nothing graded this, and the two strings it prints at the prompt
    # were written with a single backslash-n in the Python literal: the browser
    # got a REAL newline inside a JS string, the whole <script> was a syntax
    # error, and the page was dead (Send did nothing, Enter inserted a newline,
    # the token stayed in the URL because the early script never ran at all).
    sc = {
        "query": "?token=from-the-link",
        "runs": [[["final", "the link worked"]]],
        "steps": [{"kind": "message", "text": "hello from the link", "polls": 14}],
    }
    res = run_page(sc, script)
    check(not res["errors"], f"the link page runs clean ({res['errors'][:1]})")
    check(res["prompts"] == 0,
          f"a link that carries the token does not ask for one ({res['prompts']})")
    check(res["auth"] and res["auth"][0] == "from-the-link"
          and all(not t for t in res["auth"][1:]),
          f"the link's token rides the handover POST alone; the cookie takes over "
          f"({res['auth'][:3]})")
    check(has(res, "the link worked"), "and the task it sent came back answered")
    check(res["replaced"] == ["/"],
          f"the token is scrubbed out of the address bar ({res['replaced'][:2]})")

    # ...and with nothing to go on, the page asks - in words that survive the
    # trip through the Python string (the installer's whole handover is in there)
    sc = {
        "no_token": True,
        "runs": [[["final", "typed token worked"]]],
        "steps": [{"kind": "message", "text": "hello with a typed token", "polls": 14}],
    }
    res = run_page(sc, script)
    check(not res["errors"], f"the token prompt page runs clean ({res['errors'][:1]})")
    check(res["prompts"] == 1,
          f"a page with no token anywhere asks once ({res['prompts']})")
    moved = res.get("promptMsg") or ""
    # The token is a secret and lives in .env with the others, on all three platforms
    # (it used to be web-token.txt, which only the Windows installer wrote). The prompt
    # has to name the file the reader actually has.
    check("TINYCMDR_WEB_TOKEN" in moved and ".env" in moved,
          "the prompt names .env / TINYCMDR_WEB_TOKEN, where the token is")
    check("\n\n" in moved and len(moved.splitlines()) > 3,
          f"and it still reads as paragraphs, not one long line ({moved[:40]!r})")
    check(has(res, "typed token worked"), "the token it was given is used")
    check(res["auth"] and res["auth"][0] == "test-token"
          and all(not t for t in res["auth"][1:]),
          f"...on the handover POST alone (the cookie carries the rest) "
          f"({res['auth'][:3]})")

    # -- 14. a dead chat lane must be visible ON THE PAGE -----------------------
    # The incident (a live install, 2026-09-28): the process was up, /api/health said ok, the
    # page looked like a normal chat box - and the bot could not hear anybody. The page
    # already fetches /api/health for the version, so the answer it was ignoring is the
    # one that matters.
    dead = {"health": {"ok": False, "version": "harness", "pid": 1,
                       "lanes": {"mattermost": {"state": "failed", "failed_starts": 511,
                                                "detail": "401 Invalid or expired session"},
                                 "web": {"state": "up"}}},
            "runs": [[["final", "still answering on the page"]]],
            "steps": [{"kind": "message", "text": "hi", "polls": 4}]}
    res = run_page(dead, script)
    check("bad" in (res.get("ver") or {}).get("cls", ""),
          f"a dead lane marks the header ({res.get('ver')})")
    check("brand-version" in (res.get("ver") or {}).get("cls", ""),
          f"...and the marker keeps its own class ({res.get('ver')})")
    check((res.get("title") or "").startswith("CHAT LANE DOWN"),
          f"...and the tab title says it ({res.get('title')!r})")
    _warn = res.get("warn") or {}
    check("show" in (_warn.get("cls") or ""),
          f"...and the banner is actually displayed ({_warn.get('cls')!r})")
    check("connection-banner" in (_warn.get("cls") or ""),
          f"...carrying the design's own class, not just 'show' ({_warn.get('cls')!r})")
    check("mattermost" in (_warn.get("detail") or "") and "401" in (_warn.get("detail") or ""),
          f"...and the detail names the lane and the reason ({( _warn.get('detail') or '')[:80]!r})")
    check("401" in ((res.get("ver") or {}).get("title") or ""),
          f"...and the marker explains itself on hover ({(res.get('ver') or {}).get('title')!r})")

    alive = {"runs": [[["final", "hi"]]], "steps": [{"kind": "message", "text": "hi", "polls": 4}]}
    res = run_page(alive, script)
    check("bad" not in (res.get("ver") or {}).get("cls", "")
          and not (res.get("note") or {}).get("text"),
          f"a healthy bot shows NO banner ({(res.get('ver'), res.get('note'))})")
    check((res.get("title") or "").endswith("tinycmdr")
          and "harness" in (res.get("title") or "")
          and "DOWN" not in (res.get("title") or ""),
          f"...and its tab names the box, with no alert ({res.get('title')!r})")

    # -- the lane banner is a notification, not a fixture -----------------------
    # Operator, 2026-10-04: "make that a closeable notification, not a permanent banner".
    # Dismissing mutes THAT wording; the header marker and the tab title stay, because
    # "I have read this" is not "stop telling me the bot is deaf".
    dead = {"health": {"ok": False, "version": "harness", "pid": 1,
                       "lanes": {"mattermost": {"state": "failed",
                                                "detail": "401 Invalid or expired session"},
                                 "web": {"state": "up"}}},
            "runs": [], "steps": [{"kind": "polls", "n": 3}]}
    res = run_page(dead, script)
    check("show" in (res.get("warn") or {}).get("cls", ""),
          f"a dead lane shows the banner ({res.get('warn')})")
    check("dispatched" in (res.get("warn") or {}).get("text", ""),
          "the banner says what it MEANS (messages may not be dispatched)")
    check("401" in (res.get("warn") or {}).get("detail", ""),
          "and the technical reason is one click away")

    sc = dict(dead, steps=[{"kind": "polls", "n": 3},
                           {"kind": "click", "id": "lanedismiss", "polls": 3},
                           {"kind": "polls", "n": 3}])
    res = run_page(sc, script)
    check(not res["errors"], f"the dismiss path runs clean ({res['errors'][:1]})")
    check("show" not in (res.get("warn") or {}).get("cls", ""),
          f"the x dismisses the banner ({res.get('warn')})")
    check("bad" in (res.get("ver") or {}).get("cls", "")
          and (res.get("title") or "").startswith("CHAT LANE DOWN"),
          "while the header marker and the tab title still say it")

    sc = dict(dead, steps=[{"kind": "polls", "n": 3},
                           {"kind": "click", "id": "lanedismiss", "polls": 3},
                           {"kind": "health", "polls": 1,
                            "value": {"ok": False, "version": "harness", "pid": 1,
                                      "lanes": {"mattermost": {
                                          "state": "failed", "detail": "502 Bad Gateway"},
                                          "web": {"state": "up"}}}},
                           {"kind": "call", "fn": "versionCheck", "polls": 3}])
    res = run_page(sc, script)
    check("show" in (res.get("warn") or {}).get("cls", ""),
          f"a DIFFERENT failure speaks again ({res.get('warn')})")
    check("502" in (res.get("warn") or {}).get("detail", ""), "with the new reason")

    # -- the new page: empty state, details, retry, the amber notice, a failed load -----
    # The "modern imperial command" design (2026-10-04): the empty area is an
    # empty STATE with a way in, the lane banner's technical reason is one click away, a
    # config edit that has not applied is a separate amber notice, and a conversation that
    # will not load is a card with a way out - not a blank pane.
    res = run_page({"runs": [], "steps": [{"kind": "polls", "n": 3}]}, script)
    check(not (res.get("empty") or {}).get("hidden", True),
          f"an empty transcript shows the empty state ({res.get('empty')})")
    check(str((res.get("empty") or {}).get("img", "")).endswith(".png"),
          f"and the empty state carries the character ({(res.get('empty') or {}).get('img')!r})")
    res = run_page({"runs": [[["final", "an answer"]]],
                    "steps": [{"kind": "message", "text": "a question", "polls": 12}]},
                   script)
    check((res.get("empty") or {}).get("hidden") is True,
          "and it gets out of the way once there is a transcript")

    res = run_page(dict(dead, steps=[{"kind": "polls", "n": 3},
                                     {"kind": "click", "id": "lanemore", "polls": 2}]),
                   script)
    check((res.get("warn") or {}).get("detailShown") is True,
          "Details reveals the technical reason")
    before = res.get("healthFetches")
    res = run_page(dict(dead, steps=[{"kind": "polls", "n": 3},
                                     {"kind": "click", "id": "laneretry", "polls": 4}]),
                   script)
    after = res.get("healthFetches")
    check(after > before, f"Retry asks the server again ({before} -> {after})")
    check(res.get("retryLabel") == "Retry", "and the button never sticks on 'checking...'")

    # -- the page recovers on its own after a restart (UX review, 2026-10-12) -----
    # The server's restart replies end "reload this page after that"; the page used to
    # print that instruction and hope. Now the next /api/health that answers reloads
    # the page - and a server running a different version than this page's code (a
    # shell-driven update) reloads it once, then falls back to the manual note so a
    # cached page cannot loop.
    sc = {"command_reply": "♻️ Restarting — the bot replaces itself in a few "
                           "seconds; reload this page after that.",
          "runs": [],
          "steps": [{"kind": "message", "text": "/tinycmdr restart", "polls": 3},
                    {"kind": "call", "fn": "versionCheck", "polls": 2}]}
    res = run_page(sc, script)
    check(not res["errors"], f"the restart-reload page runs clean ({res['errors'][:1]})")
    check(res.get("reloads", 0) == 1,
          f"the restart reply makes the page reload itself ({res.get('reloads')})")

    sc = {"health": {"ok": True, "version": "9.9.9", "lanes": {"web": {"state": "up"}}},
          "runs": [], "steps": [{"kind": "call", "fn": "versionCheck", "polls": 2},
                                {"kind": "call", "fn": "versionCheck", "polls": 2}]}
    res = run_page(sc, script)
    check(res.get("reloads", 0) == 1
          and "stale client code" in ((res.get("note") or {}).get("text") or ""),
          f"a persistent version mismatch reloads once, then shows the manual note "
          f"({res.get('reloads')}, {(res.get('note') or {}).get('text')!r})")

    sc = {"health": {"ok": True, "version": "harness",
                     "config_changed": "port changed in config.json; restart to apply"},
          "runs": [], "steps": [{"kind": "polls", "n": 3}]}
    res = run_page(sc, script)
    check("show" in (res.get("config") or {}).get("cls", "")
          and "restart to apply" in (res.get("config") or {}).get("text", ""),
          f"a pending config edit is its own amber notice ({res.get('config')})")
    check("connection-banner-amber" in (res.get("config") or {}).get("cls", "")
          and "connection-banner" in (res.get("config") or {}).get("cls", ""),
          f"...on the amber variant, base class and all ({res.get('config')})")
    check("show" not in (res.get("warn") or {}).get("cls", ""),
          "and NOT the error banner (different problems, different banners)")
    sc = dict(sc, steps=[{"kind": "polls", "n": 3},
                         {"kind": "click", "id": "configdismiss", "polls": 3}])
    res = run_page(sc, script)
    check("show" not in (res.get("config") or {}).get("cls", ""),
          "the config notice is dismissible too")

    res = run_page({"runs": [], "session_status": 500, "steps": [{"kind": "polls", "n": 4}]},
                   script)
    check(not res.get("errors"), f"the failed-load path runs clean ({res.get('errors')[:1]})")
    check(has(res, "Could not load this campaign"),
          "a failed load is a card, not a blank pane")
    check(has(res, "Retry") and has(res, "Start a new campaign"),
          "with both ways out")

    # -- the fragment carry: #token= never reaches the server, the page uses it ---
    # The installer prints the link with the token in the URL FRAGMENT (it is not
    # sent in the request line, so it cannot land in the server's log or a Referer).
    # The ?query form still works for links from older installs.
    sc = {
        "hash": "#token=from-the-fragment",
        "no_token": True,
        "runs": [[["final", "the fragment worked"]]],
        "steps": [{"kind": "message", "text": "hello", "polls": 14}],
    }
    res = run_page(sc, script)
    check(not res["errors"], f"the fragment page runs clean ({res['errors'][:1]})")
    check(res["prompts"] == 0,
          f"a fragment link does not ask for a token ({res['prompts']})")
    check(res.get("token") is None,
          f"the fragment token is handed over for a cookie, then dropped from "
          f"localStorage ({res.get('token')!r})")
    check(res["auth"] and res["auth"][0] == "from-the-fragment"
          and all(not t for t in res["auth"][1:]),
          f"the fragment token rides the handover POST alone; the cookie takes over "
          f"({res['auth'][:3]})")
    check(res["replaced"] == ["/"],
          f"and the address bar is scrubbed ({res['replaced'][:2]})")
    check(has(res, "the fragment worked"), "the task it sent came back answered")

    # -- the rail's handover: another box sends a ONE-TIME CODE, never its token ---
    # A legion hub asks the cohort for a code and redirects with #code=. The page
    # claims it in a HEADER, so the code is in no request line and no localStorage,
    # and the login burns it. The address bar is scrubbed like the token link above.
    sc = {
        "hash": "#code=code-from-the-hub&from=http%3A%2F%2F127.0.0.1%3A90&fromhost=hub",
        "no_token": True,
        "runs": [[["final", "the handover worked"]]],
        "steps": [{"kind": "message", "text": "hello from the rail", "polls": 14}],
    }
    res = run_page(sc, script)
    check(not res["errors"], f"the code page runs clean ({res['errors'][:1]})")
    check(res["prompts"] == 0,
          f"a one-time code link does not ask for a token ({res['prompts']})")
    check(res.get("handoffs") == ["code-from-the-hub"],
          f"the code rides the login POST as a header ({res.get('handoffs')!r})")
    check(res.get("token") is None,
          f"and no token is stored from a code link ({res.get('token')!r})")
    check(not any(res["auth"]),
          f"the login sends no token at all ({res['auth'][:3]})")
    check(res["replaced"] == ["/"],
          f"and the address bar is scrubbed of the code ({res['replaced'][:2]})")
    check(has(res, "the handover worked"), "the task it sent came back answered")
    # A used or expired code must not strand the page: it falls through to the prompt.
    sc = {"hash": "#code=used-code", "no_token": True, "handoff_bad": True,
          "runs": [], "steps": [{"kind": "polls", "n": 3}]}
    res = run_page(sc, script)
    check(res["prompts"] == 1,
          f"a used or expired code falls through to the token prompt ({res['prompts']})")
    check(not res["errors"], f"and the page runs clean ({res['errors'][:1]})")

    # -- a 'file' line is a download link, not prose ------------------------------
    sc = {
        "runs": [[["file", "uploads/123_report final.txt"], ["final", "sent"]]],
        "steps": [{"kind": "message", "text": "send me the report", "polls": 14}],
    }
    res = run_page(sc, script)
    check(not res["errors"], f"the file-line page runs clean ({res['errors'][:1]})")
    fin = [r for r in res["rendered"] if "file" in r["cls"].split()]
    check(bool(fin), f"an offered file draws its own line ({res['rendered']})")
    check(fin and "report final.txt" in fin[0]["text"] and "\U0001F4CE" in fin[0]["text"],
          f"the line names the file ({fin[:1]})")
    check(fin and fin[0]["hasFileLink"],
          "and carries the download anchor that fetches it with the token")

    # -- the upload path: the file button POSTs, the path lands in the composer --
    sc = {
        "runs": [],
        "steps": [{"kind": "call", "fn": "uploadFiles", "polls": 4,
                   "args": [[{"name": "report final.txt"}]]}],
    }
    res = run_page(sc, script)
    check(not res["errors"], f"the upload page runs clean ({res['errors'][:1]})")
    ups = res.get("uploads") or []
    check(ups and ups[0]["name"] == "report final.txt",
          f"the file reaches /api/upload under its own name ({ups[:1]})")
    check(ups and ups[0]["token"] == "",
          f"the handover has landed, so the upload leans on the cookie, not the token "
          f"({ups[:1]})")
    check("uploads/123_report final.txt" in (res.get("composer") or ""),
          f"and the saved path lands in the composer ({res.get('composer')!r})")

    # -- the address, not the token: a login probe answered 403 is the Host/Origin
    # check; the page must say so instead of failing every call mysteriously ----------
    sc = {"runs": [], "steps": [{"kind": "polls", "n": 3}], "no_token": True,
          "login_status": 403}
    res = run_page(sc, script)
    check(res["prompts"] == 0,
          f"a refused page does not raise the token prompt ({res['prompts']})")
    check("web.host" in ((res.get("note") or {}).get("text") or "")
          and "not the token" in ((res.get("note") or {}).get("text") or ""),
          f"...and the note blames the address and the binding ({res.get('note')!r})")

    # -- after the handover the cookie authenticates: no call sends a token header -----
    sc = {"runs": [[["final", "hi"]]],
          "steps": [{"kind": "message", "text": "hello", "polls": 6}]}
    res = run_page(sc, script)
    check(res.get("token") is None and not any(res["auth"]),
          f"a browser whose cookie authenticates sends no token at all "
          f"({res['auth'][:3]})")

    # -- the download name: filename* carries the real (non-ASCII) one -------------------
    sc = {"runs": [],
          "steps": [{"kind": "call", "fn": "fetchFile", "args": ["u1#0"], "polls": 4}],
          "download_name": "caf\u00e9.pdf", "download_ascii": "caf_.pdf"}
    res = run_page(sc, script)
    check(res.get("downloads") == ["caf\u00e9.pdf"],
          f"a non-ASCII download keeps its real name ({res.get('downloads')})")

    # -- an oversized upload is refused in the page, before the body goes up -------------
    sc = {"runs": [],
          "steps": [{"kind": "call", "fn": "uploadFiles", "polls": 4,
                     "args": [[{"name": "big.bin", "size": 62914560}]]}]}
    res = run_page(sc, script)
    check(not (res.get("uploads") or []),
          f"an oversized file is not uploaded ({res.get('uploads')})")
    check("50 MiB" in ((res.get("note") or {}).get("text") or ""),
          f"...and the note says why ({res.get('note')!r})")

    # -- a switch mid-flight: the reply of the conversation that was left must not paint -
    sc = {
        "runs": [[["final", "answer A"]], [["final", "answer B"]]],
        "session_delay": 2,          # the first open's reply must land after the second
        "steps": [
            {"kind": "call", "fn": "openSession", "args": ["conv-a"], "polls": 4},
            {"kind": "message", "text": "ask A", "polls": 10},
            {"kind": "call", "fn": "openSession", "args": ["conv-b"], "polls": 4},
            {"kind": "message", "text": "ask B", "polls": 10},
            {"kind": "call", "fn": "openSession", "args": ["conv-a"], "fire": True,
             "polls": 1},
            {"kind": "call", "fn": "openSession", "args": ["conv-b"], "fire": True,
             "polls": 8},
        ],
    }
    res = run_page(sc, script)
    check(not res["errors"], f"the switching page runs clean ({res['errors'][:1]})")
    check(count(res, "ask A") == 0 and count(res, "answer A") == 0,
          "the left conversation's transcript did not leak into the open one")
    check(count(res, "ask B") == 1,
          "the open conversation is the one drawn")

    # -- a malformed card must not brick the conversation --------------------------------
    # The renderer recurses, so a self-referencing card threw RangeError out of the paint,
    # the poll counted it as a server failure ("trouble" forever) and the run's done was
    # never handled; the page guards its own recursion now (the server refuses the payload
    # too - tests/test_a2_surface.py).
    cyc = {"version": "v1.0", "createSurface": {
        "surfaceId": "s", "components": [
            {"id": "root", "component": "Column", "children": ["root"]}]}}
    sc = {"runs": [[["ui", "the card", cyc], ["final", "answer after the card"]]],
          "steps": [{"kind": "message", "text": "draw it", "polls": 14}]}
    res = run_page(sc, script)
    check(not res["errors"], f"the cyclic-card page runs clean ({res['errors'][:1]})")
    check(res.get("stage") == "ready",
          f"a self-referencing card leaves the page ready, not in trouble "
          f"({res.get('stage')!r})")
    check(has(res, "answer after the card"),
          "and the rest of the run still renders")

    # -- the legion: the rail IS the selector ----------------------------------------
    # His report (2026-10-21): whatever row he picked, the centre stayed on the box
    # that served the page - a cohort row only ever opened a new tab, PRAETORIUM did
    # nothing, and the HUB row could point back at the page it was drawn on. A plain
    # click now selects that box in THIS tab (its own page, token in the fragment),
    # the stage header names what is opening, and a modified click keeps the tab door.
    cohorts = [
        {"name": "storage", "numeral": 2, "host": "storage:8790",
         "url": "http://storage:8790", "state": "ready",
         "error": "", "version": "1.0.88"},
        {"name": "office", "numeral": 3, "host": "office:8790",
         "url": "http://office:8790", "state": "silent",
         "error": "connection refused", "version": ""},
    ]
    # before a pick: the rail names the box this page is, and the stage header does too
    res = run_page({"runs": [], "legion_cohorts": cohorts,
                    "steps": [{"kind": "polls", "n": 3}]}, script)
    names = [c["text"] for c in (res.get("cohorts") or [])]
    check(not res["errors"], f"the legion page runs clean ({res['errors'][:1]})")
    check(res.get("legionHidden") is False,
          "a box with cohorts shows the legion rail section")
    check(len(names) == 4 and "PRAETORIUM" in names[0] and "storage" in names[1]
          and "office" in names[2] and "ADD COHORT" in names[3],
          f"the rail pins the praetorium, one row per linked box, then ADD COHORT "
          f"({names})")
    check("Cohort III" in (names[2] or "") and (res["cohorts"][2] or {}).get("bad"),
          f"the silent box wears the bad dot, numbered ({names[2]!r})")
    check("connection refused" in ((res["cohorts"][2] or {}).get("title") or ""),
          f"...and its error is one hover away ({(res['cohorts'][2] or {}).get('title')!r})")
    check(res.get("chan") == "COMMAND CHANNEL \u00b7 harness",
          f"the stage header names the box this page is talking to "
          f"({res.get('chan')!r})")
    check("harness" in (res.get("title") or "")
          and (res.get("title") or "").endswith("tinycmdr")
          and "active" in ((res["cohorts"][0] or {}).get("cls") or "")
          and "harness" in (names[0] or ""),
          f"the tab and the active row name the box THIS page is "
          f"({res.get('title')!r}, {res['cohorts'][0].get('cls')!r}, {names[0]!r})")

    # a PLAIN click selects storage: this tab moves to its page, nothing is relayed
    sc = {"runs": [], "legion_cohorts": cohorts,
          "steps": [{"kind": "polls", "n": 3},
                    {"kind": "clickrow", "id": "cohorts", "text": "storage",
                     "polls": 3}]}
    res = run_page(sc, script)
    check(res.get("navigations", [])[-1:] == ["/api/legion/open?remote=storage"],
          f"clicking a linked box follows the SELECT door ({res.get('navigations')!r})")
    check(res.get("opened") == [],
          f"...in THIS tab, not a new window ({res.get('opened')})")
    check(res.get("href") == "/api/legion/open?remote=storage",
          f"...so the chosen tab changes on the click itself ({res.get('href')!r})")
    check("active" in ((res["cohorts"][0] or {}).get("cls") or ""),
          f"...the row is a link, so the current box is not repainted on the way out "
          f"({(res['cohorts'][0] or {}).get('cls')!r})")

    # a MODIFIED click keeps the old door: that page in a new tab, this one untouched
    sc = {"runs": [], "legion_cohorts": cohorts,
          "steps": [{"kind": "polls", "n": 3},
                    {"kind": "clickrow", "id": "cohorts", "text": "storage",
                     "meta": True, "polls": 3}]}
    res = run_page(sc, script)
    check(res.get("openedLinks") == ["/api/legion/open?remote=storage"],
          f"cmd/ctrl-click opens the same door in a new tab ({res.get('openedLinks')})")
    check(res.get("href") == "http://127.0.0.1:8790/"
          and res.get("chan") == "COMMAND CHANNEL \u00b7 harness",
          f"and this page neither moves nor changes its centre "
          f"({res.get('href')!r}, {res.get('chan')!r})")

    # -- the way back: the box whose rail opened this page ----------------------------
    # His report (2026-10-20): a linked box's page had no way back - its praetorium IS
    # itself and the hub is not one of its cohorts. The hub hands the page this page's
    # address as `from` in the same fragment as the token, and that page draws it above
    # PRAETORIUM. Only a bare http(s) origin is accepted, so a fragment cannot put a
    # javascript: URL in the rail. His report (2026-10-21): the HUB row was drawn when
    # it led nowhere (the page itself, or a box already in the rail) and clicking it
    # changed nothing - so it is drawn only when it leads somewhere else, and using it
    # consumes the address instead of leaving the destination with one.
    sc = {"runs": [], "legion_cohorts": [],
          "hash": "#from=http%3A%2F%2Fhub.test%3A8790&fromhost=hub.test",
          "steps": [{"kind": "polls", "n": 2},
                    {"kind": "clickrow", "id": "cohorts", "text": "hub.test"}]}
    res = run_page(sc, script)
    names = [c["text"] for c in (res.get("cohorts") or [])]
    check(not res["errors"], f"the linked page runs clean ({res['errors'][:1]})")
    check(len(names) == 3 and "hub.test" in names[0]
          and "the box you came from" in names[0]
          and "PRAETORIUM" in names[1] and "ADD COHORT" in names[2],
          f"a page opened from a hub names that box on the way back ({names})")
    check(res.get("href") == "http://hub.test:8790/#from="
          and res.get("navigations", [])[-1:] == ["http://hub.test:8790/#from="],
          f"...and clicking it returns to that hub ({res.get('href')!r})")
    # the destination clears the stored address from the explicit empty `from` (the
    # scenario below); the link itself only has to lead there
    # A reload of that box: the fragment is scrubbed on purpose and this page reloads
    # itself on a version change, so the address has to come back from the browser's
    # storage or the box is stranded after one reload (his report, second shape).
    sc = {"runs": [], "store": {"fb_hub": "http://hub.test:8790",
                                "fb_hub_name": "hub.test"},
          "steps": [{"kind": "polls", "n": 2},
                    {"kind": "clickrow", "id": "cohorts", "text": "hub.test"}]}
    res = run_page(sc, script)
    names = [c["text"] for c in (res.get("cohorts") or [])]
    check(not res["errors"] and "hub.test" in (names[0] or ""),
          f"a reload of that box still draws the way back ({names})")
    check(res.get("href") == "http://hub.test:8790/#from=",
          f"...and it still returns to the hub ({res.get('href')!r})")
    # ...but a page that WOULD return to itself or to a box already in the rail draws
    # no return row: a row that changes nothing is not a way back.
    res = run_page({"runs": [], "hash": "#from=http%3A%2F%2F127.0.0.1%3A8790",
                    "steps": [{"kind": "polls", "n": 2}]}, script)
    names = [c["text"] for c in (res.get("cohorts") or [])]
    check(len(names) == 2 and not any("the box you came from" in (n or "") for n in names),
          f"a return address naming THIS page draws no return row ({names})")
    res = run_page({"runs": [], "legion_cohorts": [
                        {"name": "hub", "numeral": 2, "host": "hub.test:8790",
                         "url": "http://hub.test:8790", "state": "ready",
                         "error": "", "version": "1.0.88", "self": False,
                         "host_name": "hub.test", "sessions": []}],
                    "hash": "#from=http%3A%2F%2Fhub.test%3A8790&fromhost=hub.test",
                    "steps": [{"kind": "polls", "n": 2}]}, script)
    names = [c["text"] for c in (res.get("cohorts") or [])]
    check(len(names) == 3 and not any("the box you came from" in (n or "") for n in names)
          and "hub" in names[1],
          f"a return address that is already a row in this rail draws no second one "
          f"({names})")
    # ...and an EXPLICIT empty `from` (the return link) clears a stored address, so the
    # box you return to does not grow a row back to the page you just left.
    res = run_page({"runs": [], "hash": "#from=",
                    "store": {"fb_hub": "http://hub.test:8790",
                              "fb_hub_name": "hub.test"},
                    "steps": [{"kind": "polls", "n": 2}]}, script)
    names = [c["text"] for c in (res.get("cohorts") or [])]
    check(len(names) == 2 and not any("the box you came from" in (n or "") for n in names)
          and "fb_hub" not in (res.get("local") or {}),
          f"an explicit empty from clears the stored way back ({names}, "
          f"{res.get('local')!r})")
    # ...and what is read back is held to the same rule as the fragment: a stored value
    # is a URL this page will navigate to, so it is re-validated on every load.
    res = run_page({"runs": [], "store": {"fb_hub": "javascript:alert(1)"},
                    "steps": [{"kind": "polls", "n": 2}]}, script)
    names = [c["text"] for c in (res.get("cohorts") or [])]
    check(len(names) == 2 and not any("the box you came from" in (n or "") for n in names),
          f"a stored return address that is not an http(s) origin is ignored too "
          f"({names})")
    res = run_page({"runs": [], "hash": "#from=javascript%3Aalert(1)",
                    "steps": [{"kind": "polls", "n": 2}]}, script)
    names = [c["text"] for c in (res.get("cohorts") or [])]
    check(len(names) == 2 and not any("the box you came from" in (n or "") for n in names),
          f"a return address that is not an http(s) origin is ignored ({names})")

    # -- a cohort that points at THIS page is not a box to open ------------------------
    # His report (2026-10-21): a row named like the box he was on ("wtf is the hub, it
    # does nothing") opened a second copy of the page and its way back pointed at
    # itself. The server marks such a row `self`; it says so, does not navigate, and
    # keeps the x that unlinks it.
    self_cohorts = [{"name": "workstation", "numeral": 2, "host": "workstation:8790",
                     "url": "http://workstation:8790", "state": "ready",
                     "error": "", "version": "1.1.41", "self": True}]
    res = run_page({"runs": [], "legion_cohorts": self_cohorts,
                    "steps": [{"kind": "polls", "n": 3},
                              {"kind": "clickrow", "id": "cohorts",
                               "text": "workstation", "polls": 2}]}, script)
    names = [c["text"] for c in (res.get("cohorts") or [])]
    check(len(names) == 3 and "this box" in names[1]
          and "remove this row" in names[1] and "self" in res["cohorts"][1]["cls"],
          f"a row naming this page reads as this box, not a cohort ({names[1]!r})")
    check(res.get("legionOpens") == [] and res.get("href") == "http://127.0.0.1:8790/",
          f"...clicking it opens nothing ({res.get('legionOpens')!r}, "
          f"{res.get('href')!r})")
    check("workstation is this box" in (res.get("note") or {}).get("text", ""),
          f"...and says why ({res.get('note')!r})")
    check(res["cohorts"][1]["del"] is True and res["cohorts"][1]["edit"] is False,
          f"...keeping the x that removes it and no pencil "
          f"({res['cohorts'][1]!r})")

    # -- the archive groups conversations by host ------------------------------------
    # His report (2026-10-21): the rail never said which machine a conversation belonged
    # to. The census reads each linked box's campaign list; the archive draws one group
    # per host (this box first), and a row in another group selects that box and opens
    # that conversation there (#session=).
    fleet = [dict(cohorts[0], host_name="STORAGE", sessions=[
        {"key": "s1", "title": "a storage conversation", "last_active": 0,
         "exchanges": 2, "model": "main", "live": None}])]
    res = run_page({"runs": [], "legion_cohorts": fleet,
                    "conversations": [{"key": "mine", "title": "a local conversation",
                                       "last_active": 0, "exchanges": 1,
                                       "owner": "mine", "model": "main"}],
                    "steps": [{"kind": "polls", "n": 3}]}, script)
    groups = res.get("groups") or []
    archive = res.get("archive") or []
    check(len(groups) == 2 and "harness \u00b7 this host" in groups[0]
          and "STORAGE \u00b7 storage:8790" in groups[1],
          f"the archive heads this box's conversations with its name, then each linked "
          f"box's ({groups})")
    local_row = [r for r in archive if r["key"] == "mine"]
    fleet_row = [r for r in archive if r["key"] == "s1"]
    check(local_row and fleet_row
          and "a local conversation" in local_row[0]["text"]
          and "other" not in (local_row[0]["cls"] or "")
          and "a storage conversation" in fleet_row[0]["text"]
          and "other" in (fleet_row[0]["cls"] or ""),
          f"...and every conversation sits under its own host "
          f"({[(r['key'], r['cls']) for r in archive]})")
    # a pick in the other host's group takes this tab there, on that conversation
    res = run_page({"runs": [], "legion_cohorts": fleet,
                    "steps": [{"kind": "polls", "n": 3},
                              {"kind": "clickrow", "id": "sessions",
                               "text": "a storage conversation", "polls": 3}]}, script)
    check(res.get("navigations", [])[-1:]
          == ["/api/legion/open?remote=storage&session=s1"],
          f"a linked box's conversation opens that box AT that conversation "
          f"({res.get('navigations')!r})")
    # the host heading does the same without a conversation
    res = run_page({"runs": [], "legion_cohorts": fleet,
                    "steps": [{"kind": "polls", "n": 3},
                              {"kind": "clickrow", "id": "sessions",
                               "text": "STORAGE", "polls": 3}]}, script)
    check(res.get("navigations", [])[-1:] == ["/api/legion/open?remote=storage"],
          f"a linked box's heading selects that box, no conversation "
          f"({res.get('navigations')!r})")
    # ...and the destination opens the conversation it was handed
    res = run_page({"runs": [], "conversations": [
                        {"key": "conv2", "title": "the hinted conversation",
                         "last_active": 0, "exchanges": 0, "owner": "mine",
                         "model": "main"}],
                    "store": {"fb_session": "web"},
                    "hash": "#session=conv2",
                    "steps": [{"kind": "polls", "n": 3}]}, script)
    check(res.get("sessionOpens", [])[-1:] == ["conv2"]
          and res.get("stitle") == "the hinted conversation",
          f"a session hint opens that conversation, not the tab's last one "
          f"({res.get('sessionOpens')!r}, {res.get('stitle')!r})")

    # ...and a box with NO cohorts: the rail still shows - praetorium and the ADD
    # COHORT invitation - and no /api/legion read is paid
    res = run_page({"runs": [], "steps": [{"kind": "polls", "n": 2}]}, script)
    names = [c["text"] for c in (res.get("cohorts") or [])]
    check(res.get("legionHidden") is False and res.get("legionFetches") == 0
          and len(names) == 2 and "PRAETORIUM" in names[0]
          and "ADD COHORT" in names[1],
          f"a box with no cohorts shows the rail (praetorium + ADD COHORT) and "
          f"fetches nothing extra ({names}, {res.get('legionFetches')} fetch(es))")
    check("none yet" in (res.get("legionStat") or ""),
          f"...and the tally says so ({res.get('legionStat')!r})")

    # ...and the invitation WORKS: the click opens the dialog, confirming POSTs
    # add-remote with what was typed, the hub's overview lands, and the new cohort's
    # channel opens
    _add_steps = [
        {"kind": "polls", "n": 2},
        {"kind": "clickrow", "id": "cohorts", "text": "ADD COHORT", "polls": 3},
        {"kind": "input", "id": "addcohort-name", "text": "storage"},
        {"kind": "input", "id": "addcohort-url", "text": "http://127.0.0.1:8790"},
        {"kind": "input", "id": "addcohort-token", "text": "tok-storage-0123456789"},
        {"kind": "click", "id": "addcohort-go", "polls": 8},
    ]
    res = run_page({"runs": [], "steps": _add_steps}, script)
    check(not res["errors"], f"the ADD COHORT page runs clean ({res['errors'][:1]})")
    _adds = res.get("legionAdds") or []
    check(len(_adds) == 1 and _adds[0] == {"name": "storage",
                                           "url": "http://127.0.0.1:8790",
                                           "token": "tok-storage-0123456789"},
          f"confirming the dialog POSTs exactly what was typed ({_adds})")
    check(res.get("addcohort") == [],
          f"...and the dialog closes on success ({res.get('addcohort')})")
    names = [c["text"] for c in (res.get("cohorts") or [])]
    check(len(names) == 3 and "storage" in names[1] and "ADD COHORT" in names[2],
          f"the new cohort takes its row before the invitation ({names})")
    check("storage" in ((res.get("note") or {}).get("text") or "")
          and "linked" in ((res.get("note") or {}).get("text") or ""),
          f"...with the note naming it ({res.get('note')!r})")

    # ...and a refused add keeps the dialog open with the hub's words in it, and
    # changes nothing
    res = run_page({"runs": [], "legion_add_error": "a cohort named 'storage' is "
                    "already configured (agent.a2a_remotes)", "steps": _add_steps},
                   script)
    check(not res["errors"], f"the refused ADD COHORT page runs clean ({res['errors'][:1]})")
    _dlg = res.get("addcohort") or []
    check(len(_dlg) == 1 and "already configured" in (_dlg[0] or ""),
          f"a refused add keeps the dialog open showing the hub's words ({_dlg})")
    names = [c["text"] for c in (res.get("cohorts") or [])]
    check(len(names) == 2 and "storage" not in (names[1] or ""),
          f"...and no cohort row is added ({names})")

    # ...and the pencil reconfigures an existing cohort: the dialog opens with the
    # name locked, the stored URL filled and the token blank (a secret is never
    # echoed), a typed token posts update-remote, and a blank one keeps the stored
    # value. The address is what moves in these scenarios.
    res = run_page({"runs": [], "legion_cohorts": cohorts, "legion_tabs": [],
                    "steps": [{"kind": "polls", "n": 3},
                              {"kind": "click", "id": "cohort-edit-storage",
                               "polls": 3}]}, script)
    check(not res["errors"], f"the reconfigure dialog runs clean ({res['errors'][:1]})")
    _f = res.get("addcohortFields") or {}
    check(_f.get("name") == "storage" and _f.get("url") == "http://storage:8790"
          and _f.get("token") == "" and _f.get("readOnly") is True
          and _f.get("go") == "SAVE",
          f"the pencil opens on the cohort: name locked, URL filled, token blank, "
          f"SAVE in place ({_f})")
    _rows = res.get("cohorts") or []
    check(not _rows[0].get("edit") and _rows[1].get("edit") and _rows[2].get("edit")
          and not _rows[3].get("edit"),
          f"the reconfigure control rides a linked box, not the praetorium or ADD "
          f"COHORT ({[r.get('edit') for r in _rows]})")

    res = run_page({"runs": [], "legion_cohorts": cohorts, "legion_tabs": ["storage"],
                    "steps": [
                        {"kind": "polls", "n": 3},
                        {"kind": "click", "id": "cohort-edit-storage", "polls": 3},
                        {"kind": "input", "id": "addcohort-url",
                         "text": "http://storage:8800"},
                        {"kind": "input", "id": "addcohort-token",
                         "text": "tok-rotated-0123456789"},
                        {"kind": "click", "id": "addcohort-go", "polls": 8},
                    ]}, script)
    check(not res["errors"], f"the reconfigure page runs clean ({res['errors'][:1]})")
    check(res.get("legionUpdates") == [{"name": "storage",
                                        "url": "http://storage:8800",
                                        "token": "tok-rotated-0123456789"}],
          f"SAVE posts update-remote with the typed values "
          f"({res.get('legionUpdates')})")
    names = [c["text"] for c in (res.get("cohorts") or [])]
    check("storage" in names[1] and "storage:8800" in names[1],
          f"the row shows the new address ({names[1]!r})")
    check("cohort storage updated" in ((res.get("note") or {}).get("text") or "")
          and "new token" in ((res.get("note") or {}).get("text") or ""),
          f"...and the note names the update and the token ({res.get('note')!r})")
    check(res.get("addcohort") == [],
          f"...and the dialog closes ({res.get('addcohort')})")

    # ...a blank token keeps the stored one: the address alone moves
    res = run_page({"runs": [], "legion_cohorts": cohorts, "legion_tabs": [],
                    "steps": [
                        {"kind": "polls", "n": 3},
                        {"kind": "click", "id": "cohort-edit-storage", "polls": 3},
                        {"kind": "input", "id": "addcohort-url",
                         "text": "http://storage:8801"},
                        {"kind": "click", "id": "addcohort-go", "polls": 8},
                    ]}, script)
    check(not res["errors"], f"the address-only edit runs clean ({res['errors'][:1]})")
    check(res.get("legionUpdates") == [{"name": "storage",
                                        "url": "http://storage:8801", "token": ""}],
          f"an empty token is sent empty, not invented ({res.get('legionUpdates')})")
    check("new token" not in ((res.get("note") or {}).get("text") or ""),
          f"...and the note does not claim one ({res.get('note')!r})")

    # ...a refused reconfigure (the cohort has an order in flight) keeps the dialog
    # open with the hub's words, exactly like a refused add
    res = run_page({"runs": [], "legion_cohorts": cohorts, "legion_tabs": [],
                    "legion_update_error": "this cohort is on campaign (task L42) - "
                    "wait for its report or stop it before changing it",
                    "steps": [
                        {"kind": "polls", "n": 3},
                        {"kind": "click", "id": "cohort-edit-storage", "polls": 3},
                        {"kind": "input", "id": "addcohort-token",
                         "text": "tok-still-wrong-0123456789"},
                        {"kind": "click", "id": "addcohort-go", "polls": 8},
                    ]}, script)
    check(not res["errors"],
          f"the refused reconfigure page runs clean ({res['errors'][:1]})")
    _dlg = res.get("addcohort") or []
    check(len(_dlg) == 1 and "on campaign" in (_dlg[0] or ""),
          f"a refused reconfigure keeps the dialog open with the hub's words ({_dlg})")

    # ...and the × on a cohort row is the other half: one confirm, this box's own
    # remove-remote, the row gone, every other row and the praetorium kept
    _remove_steps = [{"kind": "polls", "n": 3},
                     {"kind": "click", "id": "cohort-del-storage", "polls": 2},
                     {"kind": "click", "id": "noteact", "polls": 8}]
    res = run_page({"runs": [], "legion_cohorts": cohorts,
                    "steps": _remove_steps}, script)
    check(not res["errors"], f"the REMOVE COHORT page runs clean ({res['errors'][:1]})")
    check(res.get("legionRemovals") == [{"name": "storage"}],
          f"the × asks the hub to remove exactly that cohort "
          f"({res.get('legionRemovals')})")
    names = [c["text"] for c in (res.get("cohorts") or [])]
    check(len(names) == 3 and "PRAETORIUM" in names[0] and "office" in names[1]
          and "ADD COHORT" in names[2],
          f"the unlinked box leaves the rail, the rest stay ({names})")
    check("cohort storage unlinked" in ((res.get("note") or {}).get("text") or ""),
          f"...and the note says so ({res.get('note')!r})")
    _rows = res.get("cohorts") or []
    check(not _rows[0].get("del") and _rows[1].get("del")
          and not any(r.get("del") for r in _rows[2:]),
          f"only a linked box carries the remove control, never the praetorium or "
          f"the rail's own actions ({[r.get('del') for r in _rows]})")

    # ...a refused removal keeps the row and shows the hub's words
    res = run_page({"runs": [], "legion_cohorts": cohorts,
                    "legion_remove_error": "the hub could not write its config",
                    "steps": _remove_steps}, script)
    check(not res["errors"], f"the refused removal page runs clean ({res['errors'][:1]})")
    check("could not write" in ((res.get("note") or {}).get("text") or ""),
          f"a refused removal shows the hub's words ({res.get('note')!r})")
    names = [c["text"] for c in (res.get("cohorts") or [])]
    check("storage" in (names[1] or ""),
          f"...and the row stays put ({names})")

    # Opening a cohort/other-browser idle campaign and clicking DISPATCH claims it
    # automatically and sends the message instead of failing with 403 and losing text.
    res = run_page({
        "conversations": [{"key": "web-other1", "title": "other box campaign",
                           "owner": "other", "live": None}],
        "runs": [[["final", "continued ok"]]],
        "steps": [
            {"kind": "polls", "n": 3},
            {"kind": "call", "fn": "openSession", "args": ["web-other1"], "polls": 3},
            {"kind": "message", "text": "continue from hub", "polls": 6},
        ],
    }, script)
    check(not res["errors"],
          f"auto-claim send on idle other-browser campaign runs clean ({res['errors'][:1]})")
    check(res.get("sessionClaims") == ["web-other1"],
          f"sending in an idle other-browser campaign claims it first ({res.get('sessionClaims')})")
    check(any("continued ok" in (r.get("text") or "") for r in (res.get("rendered") or [])),
          f"...and dispatches the message cleanly ({res.get('rendered')})")

    # When send fails (e.g. 409 active run in another browser), the typed draft is
    # restored in the composer instead of silently disappearing.
    res = run_page({
        "conversations": [{"key": "web-other2", "title": "busy other campaign",
                           "owner": "other", "live": None}],
        "claim_busy": True,
        "runs": [],
        "steps": [
            {"kind": "polls", "n": 3},
            {"kind": "call", "fn": "openSession", "args": ["web-other2"], "polls": 3},
            {"kind": "message", "text": "do not lose my message", "polls": 4},
        ],
    }, script)
    check(not res["errors"],
          f"failed send draft-restore scenario runs clean ({res['errors'][:1]})")
    check(res.get("composer") == "do not lose my message",
          f"a failed send restores the typed text in the composer ({res.get('composer')!r})")
    check("another browser" in ((res.get("note") or {}).get("text") or ""),
          f"...and shows why it could not send ({res.get('note')!r})")

    print(f"\n{'FAILED: ' + str(len(FAILS)) if FAILS else 'all page renderer checks passed'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
