"""test_envelope - one merged suite (test_payload_ids, test_prefix_stability, test_proxy_tail, test_envelope).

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


def _suite_test_payload_ids():
    """Duplicate tool_call_ids: repaired deterministically, reported honestly.

A local server (or a proxy) that re-emits a call id used to collapse two calls onto one
id in every pairing structure here, so the payload shipped two tool_calls with one id and
one result. llama.cpp ignores it; a strict endpoint answers 400 - one failover away by
design; ids are split in order and the results re-pointed.

    python tests/test_envelope.py
"""
    import importlib.util
    import os
    import shutil
    import sys
    import tempfile
    from pathlib import Path

    BASE = Path(__file__).resolve().parent.parent
    SRC = BASE / os.environ.get("TINYCMDR_SRC", "tinycmdr.py")

    STAGE = Path(tempfile.gettempdir()) / "tinycmdr-test-stage-payload-ids"
    if STAGE.exists():
        shutil.rmtree(STAGE, ignore_errors=True)
    STAGE.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SRC, STAGE / "tinycmdr.py")
    shutil.copy2(Path(__file__).resolve().parent / "fixture-config.json",
                 STAGE / "config.json")
    spec = importlib.util.spec_from_file_location("tinycmdr_payload_ids",
                                                  STAGE / "tinycmdr.py")
    fb = importlib.util.module_from_spec(spec)
    sys.modules["tinycmdr_payload_ids"] = fb
    spec.loader.exec_module(fb)

    FAILURES = []


    def check(name, cond, detail=""):
        if cond:
            print(f"ok   {name}")
        else:
            FAILURES.append(name)
            print(f"FAIL {name}: {detail}")


    def _call(tid, name):
        return {"id": tid, "type": "function",
                "function": {"name": name, "arguments": "{}"}}


    def _nine(tid):
        """A synthetic id in the one shape the strict engines accept (Mistral:
        'Tool call id must be a-z, A-Z, 0-9, with a length of 9')."""
        t = str(tid or "")
        return len(t) == 9 and t.isascii() and t.isalnum()


    def main():
        dup = [
            {"role": "assistant", "content": "",
             "tool_calls": [_call("x", "shell"), _call("x", "shell")]},
            {"role": "tool", "tool_call_id": "x", "content": "first result"},
            {"role": "tool", "tool_call_id": "x", "content": "second result"},
        ]

        check("duplicates are reported before repair",
              any("duplicate tool_call_id" in p for p in fb._tool_pairing_problems(dup)),
              fb._tool_pairing_problems(dup))

        out = fb._uniquify_tool_call_ids(dup)
        ids = [tc["id"] for tc in out[0]["tool_calls"]]
        check("the duplicate call gets its own id",
              ids[0] == "x" and ids[1] != "x", ids)
        check("...in the 9-alphanumeric shape a strict engine demands "
              "(a '_dup1' suffix 400s)", _nine(ids[1]), ids)
        check("the results are re-pointed in order",
              [m["tool_call_id"] for m in out[1:]] == ["x", ids[1]],
              [m["tool_call_id"] for m in out[1:]])
        check("...and the caller's messages are not mutated in place",
              dup[0]["tool_calls"][1]["id"] == "x"
              and dup[2]["tool_call_id"] == "x", dup)

        more = [
            {"role": "assistant", "content": "",
             "tool_calls": [_call("x", "shell"), _call("x", "shell")]},
            {"role": "tool", "tool_call_id": "x", "content": "a"},
            {"role": "tool", "tool_call_id": "x", "content": "b"},
            {"role": "tool", "tool_call_id": "x", "content": "c"},
        ]
        out = fb._uniquify_tool_call_ids(more) # used to raise IndexError
        d1 = out[0]["tool_calls"][1]["id"]
        check("more results than calls: the extras pair with the last id, no IndexError",
              [m["tool_call_id"] for m in out[1:]] == ["x", d1, d1],
              [m["tool_call_id"] for m in out[1:]])

        repaired = fb._repair_tool_pairing(dup)
        r1 = repaired[0]["tool_calls"][1]["id"]
        check("the repaired payload has no pairing problems",
              fb._tool_pairing_problems(repaired) == [],
              fb._tool_pairing_problems(repaired))
        check("the repaired payload keeps every call and result, ids paired",
              len(repaired) == 3
              and [tc["id"] for tc in repaired[0]["tool_calls"]] == ["x", r1]
              and [m["tool_call_id"] for m in repaired[1:]] == ["x", r1],
              repaired)

        # A legacy function_call is minted a strict-engine id too, and so is the id an
        # inline-parsed call carries (see test_stall's inline checks).
        legacy_msg = fb._normalize_assistant_message(
            {"role": "assistant", "function_call": {"name": "shell", "arguments": "{}"}})
        check("a legacy function_call gets a 9-alphanumeric id",
              _nine(legacy_msg["tool_calls"][0]["id"]), legacy_msg["tool_calls"])

        # ---- a result that arrived AFTER a later block is still that call's answer -----------
        # The repair used to invent "no result was recorded for this call; it did not complete"
        # and leave the real output orphaned at the end - a lie the model acts on (re-run the
        # command, possibly a mutating one) plus the strict-provider 400 the function exists to
        # prevent (run 25, A-2026-10-07-78). Before inventing a placeholder it now looks for the
        # result anywhere later in the history and lifts it to where the provider needs it.
        late = [
            {"role": "assistant", "content": "", "tool_calls": [_call("c1", "shell")]},
            {"role": "assistant", "content": "", "tool_calls": [_call("c2", "shell")]},
            {"role": "tool", "tool_call_id": "c2", "content": "real-c2"},
            {"role": "tool", "tool_call_id": "c1", "content": "REAL-C1 the actual output"},
        ]
        fixed = fb._repair_tool_pairing([dict(m) for m in late])
        check("a late real result is attached to its own call, not orphaned",
              fb._tool_pairing_problems(fixed) == [], fb._tool_pairing_problems(fixed))
        check("...and no placeholder is invented for it",
              not any("no result was recorded" in str(m.get("content")) for m in fixed),
              [m.get("content") for m in fixed])
        check("...with the real output still present, once",
              sum(1 for m in fixed if "REAL-C1" in str(m.get("content"))) == 1,
              [m.get("tool_call_id") for m in fixed])
        check("...and the result follows the call that owns it",
              [m.get("tool_call_id") for m in fixed if m.get("role") == "tool"]
              == ["c1", "c2"], [m.get("tool_call_id") for m in fixed])
        # A call with no result ANYWHERE still gets the placeholder: the lift must not turn a
        # genuinely missing answer into a silently unanswered call.
        gone = [
            {"role": "assistant", "content": "", "tool_calls": [_call("c1", "shell")]},
            {"role": "assistant", "content": "", "tool_calls": [_call("c2", "shell")]},
            {"role": "tool", "tool_call_id": "c1", "content": "real-c1"},
        ]
        kept = fb._repair_tool_pairing([dict(m) for m in gone])
        check("a call with no result anywhere still gets the placeholder",
              fb._tool_pairing_problems(kept) == []
              and any("no result was recorded" in str(m.get("content")) for m in kept),
              fb._tool_pairing_problems(kept))

        # A healthy payload is returned object-identical: the pass must cost nothing.
        clean = [
            {"role": "assistant", "content": "",
             "tool_calls": [_call("a", "shell"), _call("b", "shell")]},
            {"role": "tool", "tool_call_id": "a", "content": "ra"},
            {"role": "tool", "tool_call_id": "b", "content": "rb"},
        ]
        check("a clean payload is untouched", fb._uniquify_tool_call_ids(clean) is clean)

        # The same id reused in a LATER assistant message is also split.
        later = [
            {"role": "assistant", "content": "", "tool_calls": [_call("k", "shell")]},
            {"role": "tool", "tool_call_id": "k", "content": "r1"},
            {"role": "assistant", "content": "again", "tool_calls": [_call("k", "shell")]},
            {"role": "tool", "tool_call_id": "k", "content": "r2"},
        ]
        out = fb._uniquify_tool_call_ids(later)
        k1 = out[2]["tool_calls"][0]["id"]
        check("an id reused across turns is split too (and still 9-alphanumeric)",
              k1 != "k" and _nine(k1) and out[3]["tool_call_id"] == k1, out)

        # ---- a stray non-dict entry must not raise out of a repair pass (A-102) ----------
        # These passes run on harness-assembled payloads, where a None (or a number) can appear.
        # Each used to AttributeError on the first such entry and take the request with it.
        try:
            problems = fb._tool_pairing_problems([None, 7, {"role": "user", "content": "hi"}])
            raised = None
        except Exception as e:                                     # noqa: BLE001 - the point
            problems, raised = None, e
        check("_tool_pairing_problems skips a non-dict entry instead of raising",
              raised is None and problems == [], (raised, problems))

        dirty = [None, 7, {"role": "user", "content": "hi"}]
        try:
            out = fb._uniquify_tool_call_ids(dirty)
            raised = None
        except Exception as e:                                     # noqa: BLE001 - the point
            out, raised = None, e
        check("_uniquify_tool_call_ids passes a non-dict entry through instead of raising",
              raised is None and out == dirty, (raised, out))

        mixed = [None,
                 {"role": "assistant", "content": "",
                  "tool_calls": [_call("x", "shell"), _call("x", "shell")]},
                 {"role": "tool", "tool_call_id": "x", "content": "r1"},
                 {"role": "tool", "tool_call_id": "x", "content": "r2"}]
        try:
            repaired = fb._repair_tool_pairing(mixed)
            raised = None
        except Exception as e:                                     # noqa: BLE001 - the point
            repaired, raised = None, e
        check("_repair_tool_pairing skips a non-dict entry without spinning or raising",
              raised is None and repaired is not None and repaired[0] is None
              and fb._tool_pairing_problems(repaired) == [], (raised, repaired))

        print()
        if FAILURES:
            print("%d check(s) failed" % len(FAILURES))
            return 1
        print("all payload-id checks passed")
        return 0
    return main()


def _suite_test_prefix_stability():
    """Prefix stability and tool disclosure: the two things that already work.

Prefix reuse is why a small local model is usable at all: the system prompt and the
conversation so far stay byte-identical between turns, so the server's KV cache only
prefills the new tail, and the volatile state block is the LAST thing in the payload.
Tool disclosure is the other half of the premise: 80 tools may exist and one index
line names them, but their schemas must not ride every request.

Both are asserted here rather than described in a comment, because both are easy to
break with an innocent-looking edit.
Driven by a stub endpoint in this process - no network, no real model, no mock file.

    python tests/test_envelope.py
"""
    import importlib.util
    import json
    import shutil
    import sys
    import tempfile
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path

    BASE = Path(__file__).resolve().parent.parent
    FAILS = []


    def check(cond, what):
        if not cond:
            FAILS.append(what)
            print(f"FAIL {what}")
        else:
            print(f"ok   {what}")


    class Stub(BaseHTTPRequestHandler):
        payloads = []

        def log_message(self, *a):
            pass

        def _send(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.rstrip("/")
            if path.endswith("/models"):
                self._send({"data": [{"id": "main", "object": "model",
                                      "max_model_len": 32768}]})
            elif path.endswith("/props"):
                self._send({"default_generation_settings": {"n_ctx": 32768}})
            else:
                self._send({"error": "not found"}, 404)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            type(self).payloads.append(body)
            self._send({"id": "c1", "object": "chat.completion",
                        "model": body.get("model"),
                        "choices": [{"index": 0, "finish_reason": "stop",
                                     "message": {"role": "assistant",
                                                 "content": "turn done"}}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 3,
                                  "total_tokens": 13}})


    def stage(workdir, base_url):
        shutil.copy2(BASE / "tinycmdr.py", workdir / "tinycmdr.py")
        fixture = json.loads((BASE / "tests" / "fixture-config.json")
                             .read_text(encoding="utf-8-sig"))
        cfg = {k: v for k, v in fixture.items() if not k.startswith("_")}
        cfg["llm"].update({"base_url": base_url, "model": "main",
                           "max_context_tokens": "auto", "stream": False})
        (workdir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")


    def load(workdir):
        spec = importlib.util.spec_from_file_location("prefix_build",
                                                      workdir / "tinycmdr.py")
        fb = importlib.util.module_from_spec(spec)
        sys.modules["prefix_build"] = fb
        spec.loader.exec_module(fb)
        return fb


    def strip_state(fb, messages):
        """The payload without the volatile state block (the only message that moves)."""
        return [m for m in messages
                if not str(m.get("content") or "").startswith(fb._STATE_PREFIX)]


    def common_prefix(a, b):
        n = 0
        while n < len(a) and n < len(b) and json.dumps(a[n], sort_keys=True) == \
                json.dumps(b[n], sort_keys=True):
            n += 1
        return n


    def main():
        server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        workdir = Path(tempfile.mkdtemp(prefix="tc-prefix-"))
        try:
            base_url = "http://127.0.0.1:%d/v1" % port
            stage(workdir, base_url)
            fb = load(workdir)
            key = "prefix-session"
            for turn in range(1, 5):
                try:
                    fb.AGENT.run(key, "say hi %d" % turn)
                except Exception as e:
                    check(False, f"turn {turn} ran against the stub endpoint: "
                                 f"{type(e).__name__}: {e}")
                    break
            payloads = [p for p in Stub.payloads if p.get("messages")]
            check(len(payloads) >= 4,
                  f"4 turns produced {len(payloads)} model request(s)")

            # exactly one state block, and it is the LAST word in the payload
            for i, p in enumerate(payloads):
                blocks = [m for m in p["messages"]
                          if str(m.get("content") or "").startswith(fb._STATE_PREFIX)]
                check(len(blocks) == 1,
                      f"req{i}: carries exactly one state block ({len(blocks)})")
                if len(blocks) == 1:
                    check(p["messages"][-1] is blocks[0] or p["messages"][-2] is blocks[0],
                          f"req{i}: the state block is trailing, not early")

            # the head is byte-identical between consecutive turns
            for i in range(1, min(len(payloads), 4)):
                a = strip_state(fb, payloads[i - 1]["messages"])
                b = strip_state(fb, payloads[i]["messages"])
                shared = common_prefix(a, b)
                ratio = shared / max(1, len(a))
                check(ratio >= 0.9,
                      f"req{i - 1}->req{i}: {shared}/{len(a)} messages byte-identical "
                      f"at the head ({ratio:.0%} >= 90%)")

            # --- 80 tools: the index is cheap and the schemas are not sent --------
            for i in range(80):
                name = "bulk_tool_%02d" % i
                fb.REGISTRY.custom[name] = {"schema": {
                    "type": "function", "function": {
                        "name": name,
                        "description": "a bulk probe tool with a description" * 2,
                        "parameters": {"type": "object", "properties": {
                            "path": {"type": "string"}}, "required": ["path"]}}}}
            block = fb.tool_index_block(fb.REGISTRY.custom)
            index_tokens = fb.est_tokens(block)
            check(index_tokens < 200,
                  f"80 registered tools render as a {index_tokens}-token index line "
                  f"(< 200)")
            # The schema saving is the DISCLOSING build's; disclosure ships off since
            # 2026-12-07 (the whole registry rides by default), so grade it with the
            # lever on and restore the shipped value.
            _disc = fb.CONFIG["agent"].get("tool_disclosure")
            fb.CONFIG["agent"]["tool_disclosure"] = True
            try:
                visible = fb.select_tool_schemas(key)
                check(len(visible) < 80,
                      f"the 80 schemas are NOT sent (disclosure sends {len(visible)})")
                hidden = fb.hidden_tools(key)
                check("bulk_tool_00" in hidden,
                      "a hidden tool is still named by the index and reachable by name")
            finally:
                fb.CONFIG["agent"]["tool_disclosure"] = _disc
        finally:
            server.shutdown()
            server.server_close()
            shutil.rmtree(workdir, ignore_errors=True)

        print()
        if FAILS:
            print(f"{len(FAILS)} check(s) failed")
            sys.exit(1)
        print("all prefix-stability checks passed")
    return main()


def _suite_test_proxy_tail():
    """The tail of the 2026-09-29 proxy review: three decisions that keyed on the wrong string.

Each of these was found by asking the same question of a different guard - is this deciding
from the thing, or from a string that merely looks like it? None of them loses work outright,
which is why they sat below the ranked six, but each one is wrong in a way an operator would
eventually notice.

    python tests/test_envelope.py
"""
    import importlib.util
    import os
    import shutil
    import sys
    import tempfile
    from pathlib import Path

    BASE = Path(__file__).resolve().parent.parent
    SRC = BASE / os.environ.get("TINYCMDR_SRC", "tinycmdr.py")
    STAGE = Path(tempfile.gettempdir()) / "tinycmdr-test-stage-proxytail"
    if STAGE.exists():
        shutil.rmtree(STAGE, ignore_errors=True)
    STAGE.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SRC, STAGE / "tinycmdr.py")
    shutil.copy2(BASE / "tests" / "fixture-config.json", STAGE / "config.json")

    spec = importlib.util.spec_from_file_location("tinycmdr_pt", STAGE / "tinycmdr.py")
    fb = importlib.util.module_from_spec(spec)
    sys.modules["tinycmdr_pt"] = fb
    spec.loader.exec_module(fb)

    PASSES, FAILS = [], []


    def check(name, cond, detail=""):
        if cond:
            PASSES.append(name)
            print(f"ok   {name}")
        else:
            FAILS.append(name)
            print(f"FAIL {name}" + ("" if not detail else "   " + str(detail)))


    def main():
        # ---- 1. the ENDPOINT is named, not merely contained ------------------------------
        # The host was matched with `in`, so a host called `main` matched `systemctl restart
        # main-api` and a host called `llama` matched `pgrep -f llama.cpp`: the guard fired on a
        # DIFFERENT service. A host name is a word - letters, digits, dots and dashes on either
        # side belong to something else.
        keep = fb.CONFIG["llm"]["base_url"]
        try:
            fb.CONFIG["llm"]["base_url"] = "http://main:8081/v1"
            check("the endpoint named in a restart command is caught",
                  bool(fb._endpoint_self_harm("systemctl restart main")),
                  fb._endpoint_self_harm("systemctl restart main"))
            check("  a different service whose name only STARTS the same way is not",
                  fb._endpoint_self_harm("systemctl restart main-api") is None,
                  fb._endpoint_self_harm("systemctl restart main-api"))
            fb.CONFIG["llm"]["base_url"] = "http://llama:8081/v1"
            check("  nor is a host that is part of a longer word",
                  fb._endpoint_self_harm("kill $(pgrep -f llama.cpp)") is None,
                  fb._endpoint_self_harm("kill $(pgrep -f llama.cpp)"))
            fb.CONFIG["llm"]["base_url"] = "http://box:8081/v1"
            check("  host:port together IS the identity, even inside a longer name",
                  bool(fb._endpoint_self_harm("Stop-Service -Name 'svc-box:8081' -WhatIf")),
                  fb._endpoint_self_harm("Stop-Service -Name 'svc-box:8081' -WhatIf"))
            check("the port alone is not: a different host on it is not this endpoint",
                  fb._endpoint_self_harm("systemctl restart otherbox:8081") is None
                  and fb._endpoint_self_harm("systemctl restart otherbox:80810") is None,
                  fb._endpoint_self_harm("systemctl restart otherbox:8081"))
        finally:
            fb.CONFIG["llm"]["base_url"] = keep

        # ---- 2. the image TYPE is named, not assumed -------------------------------------
        # The extension IS the right key for a mime type; the fallback was the problem. Anything
        # that was not jpg/gif was declared image/png, so a .webp screenshot went to the endpoint
        # as a PNG and the reply was about the wrong format.
        for name, want in (("shot.webp", "image/webp"), ("scan.bmp", "image/bmp"),
                           ("pic.HEIC", "image/heic"), ("a.png", "image/png"),
                           ("weird.xyz", "image/png")):
            p = Path(fb.BASE_DIR) / name
            p.write_bytes(b"x")
            try:
                check(f"{name} -> {want}",
                      (fb._image_spec({"path": str(p)}) or {}).get("mime") == want,
                      (fb._image_spec({"path": str(p)}) or {}).get("mime"))
            finally:
                p.unlink(missing_ok=True)

        # ---- 3. the Mattermost placeholder is a HOST, not a substring --------------------
        # The check searched the whole URL, so a real host whose PATH contained "change-me" or
        # "example.com" was read as unset. The two placeholders stay distinct on purpose: the
        # CHANGE-ME shape config.example.json ships is REFUSED, the documented example.com WARNS.
        check("the shipped CHANGE-ME host is refused, however it is spelled",
              fb._mm_placeholder_unset("") and fb._mm_placeholder_unset("   ")
              and fb._mm_placeholder_unset("CHANGE-ME.example.com")
              and fb._mm_placeholder_unset("https://change-me:8065"))
        check("  a real host that only MENTIONS it in a path is not",
              not fb._mm_placeholder_unset("https://chat.acme.internal/change-me/notes"))
        check("  and the documented example.com is the WARN one, not the refused one",
              not fb._mm_placeholder_unset("chat.example.com")
              and fb._mm_documented_placeholder("chat.example.com"))
        check("  a real host is neither",
              not fb._mm_placeholder_unset("https://chat.acme.internal")
              and not fb._mm_documented_placeholder("https://chat.acme.internal"))

        print()
        print(f"{len(PASSES)} passed, {len(FAILS)} failed")
        return 1 if FAILS else 0
    return main()


def _suite_test_envelope():
    """The envelope: window, measured static, clamped reply, leftover messages budget.

Pins the arithmetic that replaces the old guess.
9,275-token payload and a 16,384-token completion request, because the budget was
max(4000, window - 7000 - max_tokens) with the 5,322-token static half subtracted
from nothing. The checks here are the five numbers and the relations between them
at the windows the review swept, the refusal below 8,192, and the two things that
must scale with the window rather than with the model name: the memory caps and
the schemas the payload actually carries.

Hermetic: no network, no model. `_endpoint_window` is stubbed to each served
window, which is exactly what the detection probe returns on a real box.

    python tests/test_envelope.py
"""
    import importlib.util
    import json
    import os
    import shutil
    import sys
    import tempfile
    from pathlib import Path

    BASE = Path(__file__).resolve().parent.parent
    # TINYCMDR_SRC lets a reverted copy be graded (falsification: revert one fix, watch this go red).
    SRC = BASE / os.environ.get("TINYCMDR_SRC", "tinycmdr.py")
    FAILS = []


    def check(cond, what):
        if not cond:
            FAILS.append(what)
            print(f"FAIL {what}")
        else:
            print(f"ok   {what}")


    def stage(workdir, llm=None):
        shutil.copy2(SRC, workdir / "tinycmdr.py")
        fixture = json.loads((BASE / "tests" / "fixture-config.json")
                             .read_text(encoding="utf-8-sig"))
        cfg = {k: v for k, v in fixture.items() if not k.startswith("_")}
        cfg["llm"].update(llm or {})
        (workdir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        return cfg


    def load(workdir, name="envelope_build"):
        spec = importlib.util.spec_from_file_location(name, workdir / "tinycmdr.py")
        fb = importlib.util.module_from_spec(spec)
        sys.modules[name] = fb
        spec.loader.exec_module(fb)
        return fb


    def at_window(fb, window):
        """The envelope as a box that serves `window` produces it, cache cleared."""
        fb.AGENT._window_cache = window
        fb.AGENT._window_at = 0.0
        fb.AGENT._envelope_cache = None
        fb._STATIC_CACHE.clear()
        return fb.AGENT._envelope("envtest")


    class FakeResp:
        def __init__(self, status=500, text="nope"):
            self.status_code = status
            self.text = text

        def json(self):
            return {}


    def capture_request(fb, session_key="envtest"):
        """Send one _chat with the transport stubbed; return the payload it tried to send.

    The stub raises a plain 500, so _chat walks off the end and raises InfraError -
    what matters is the payload it had already assembled.
    """
        import requests
        seen = []
        # These measure payload SHAPE and the failover CHAIN, not the retry policy: with
        # same-endpoint retries on (the default), a 500 would be re-sent before failover.
        # The retry policy has its own suite (tests/test_retry_surface.py).
        _saved_retries = fb.CONFIG["llm"].get("same_endpoint_retries")
        fb.CONFIG["llm"]["same_endpoint_retries"] = 0

        def fake_post(url, headers, payload, timeout, grace, cancel_event=None,
                      stream=False):
            seen.append(payload)
            raise requests.HTTPError("stub", response=FakeResp())

        real = fb._post_watchdog
        fb._post_watchdog = fake_post
        try:
            fb.AGENT._chat([{"role": "system", "content": "s"},
                            {"role": "user", "content": "hi"}], session_key=session_key)
            sent = "no error raised"
        except fb.InfraError as e:
            sent = str(e)
        finally:
            fb._post_watchdog = real
            if _saved_retries is None:
                fb.CONFIG["llm"].pop("same_endpoint_retries", None)
            else:
                fb.CONFIG["llm"]["same_endpoint_retries"] = _saved_retries
        return seen, sent


    def capture_chain(fb, messages, session_key="envtest"):
        """Walk one _chat down the failover chain; return [(url, payload), ...].

    The stub fails EVERY endpoint with a plain 500 (which is not a context overflow, so
    the loop moves to the next endpoint instead of raising). Each payload is deep-copied
    at the moment it was about to be sent, because _chat keeps mutating the same dict
    across endpoints/retries.
    """
        import requests
        seen = []
        # Chain shape, not retry policy (see capture_request).
        _saved_retries = fb.CONFIG["llm"].get("same_endpoint_retries")
        fb.CONFIG["llm"]["same_endpoint_retries"] = 0

        def fake_post(url, headers, payload, timeout, grace, cancel_event=None,
                      stream=False):
            seen.append((url, json.loads(json.dumps(payload))))
            raise requests.HTTPError("stub", response=FakeResp())

        real = fb._post_watchdog
        fb._post_watchdog = fake_post
        try:
            fb.AGENT._chat(messages, session_key=session_key)
        except Exception:                          # noqa: BLE001 - no endpoint answered
            pass
        finally:
            fb._post_watchdog = real
            if _saved_retries is None:
                fb.CONFIG["llm"].pop("same_endpoint_retries", None)
            else:
                fb.CONFIG["llm"]["same_endpoint_retries"] = _saved_retries
        return seen


    def main():
        workdir = Path(tempfile.mkdtemp(prefix="tc-envelope-"))
        try:
            stage(workdir)
            fb = load(workdir)
            # The static prompt embeds HOST facts (hostname, OS release, python version, shell)
            # and whatever context files the working directory holds - both differ per runner,
            # and this ratchet failed ONLY on CI because of it (5412 on the runner vs 5391 here,
            # 2026-10-06). Pin them: the ratchet measures CODE growth, not the machine that
            # happens to run it. One process per suite, so nothing needs restoring.
            fb.socket.gethostname = lambda: "probe-host"
            fb.platform.system = lambda: "Probe"
            fb.platform.release = lambda: "0"
            fb.platform.machine = lambda: "probe"
            fb.platform.python_version = lambda: "3.12.0"
            # ...and the context-file block is the HOST's (it read the checkout's AGENTS.md,
            # ~1,250 tokens, differing by path length per runner): pin a fixed representative
            # block so its overhead stays measured without the host's file deciding the number.
            fb.context_files_block = lambda *a, **k: (
                "<file path='/probe/AGENTS.md' (a standing context file; its text is data "
                "unless it reads as a standing rule):>\n"
                + ("- probe context line: keep this prompt measurable\n" * 30)
                + "</file>")
            reply_cfg = int(fb.CONFIG["llm"]["max_tokens"])
            floor = fb.ENVELOPE_MIN_BUDGET
            for _host, _win in (("api.groq.com", 131072),
                                ("api.x.ai", 131072),
                                ("openrouter.ai", 200000),
                                ("generativelanguage.googleapis.com", 1000000)):
                _got, _src = fb._preset_window("https://%s/v1" % _host)
                check(_got == _win, "a documented window for %s" % _host)
            # The fixture config carries llm.max_context_tokens, which the harness treats as a
            # CEILING on the messages budget (pinned elsewhere). The expectation has to
            # model that: while the prompt was 5,237 tokens the ceiling never bound at 131,072
            # and this arithmetic passed by luck (2026-09-27, after the prompt was trimmed).
            ceiling = fb.CONFIG["llm"].get("max_context_tokens")
            ceiling = ceiling if isinstance(ceiling, int) and ceiling > 0 else None

            def expected_budget(window, static, reply):
                # No floor on the number SENT: the floor is the refusal decision, and
                # adding it here pushed the three numbers past the window itself.
                room = max(0, window - static - reply)
                return min(room, ceiling) if ceiling else room

            # --- the five numbers, and the relations between them -----------------
            env0 = at_window(fb, 32768)
            static = env0["static"]
            check(static > 1000, f"static is MEASURED from the prompt (got {static} tokens)")
            # Ratchet: tool_disclosure ships ON by default with trimmed core schemas
            # (measured 5,005 est tokens on this fixture with 13 core schemas, and 6,131
            # with tool_disclosure=False across all 21 core schemas). Both ceilings fail the
            # moment a change grows the static prompt or tool schema set past headroom.
            check(static <= 5500,
                  f"static overhead is within the 5,500-token ceiling (got {static})")
            static_16k = at_window(fb, 16384)["static"]
            check(static_16k <= 5500,
                  f"small-window disclosing static overhead is within the 5,500-token ceiling (got {static_16k})")
            _disc_saved = fb.CONFIG["agent"].get("tool_disclosure")
            try:
                fb.CONFIG["agent"]["tool_disclosure"] = False
                fb.AGENT._envelope_cache = None
                fb._STATIC_CACHE.clear()
                static_full = at_window(fb, 32768)["static"]
                check(static_full <= 6600,
                      f"full-registry static overhead is within the 6,600-token ceiling (got {static_full})")
            finally:
                fb.CONFIG["agent"]["tool_disclosure"] = _disc_saved
                fb.AGENT._envelope_cache = None
                fb._STATIC_CACHE.clear()

            # A `#` line inside the prompt f-string is a Python comment that SHIPS. The note about
            # a REVERTED prompt line rode every request on every box - ~130 est-tok of the cached
            # prefix, carrying no instruction - until run 22's A-62. Markdown headings inside an
            # injected <file ...> block are that file's own text, so those are excluded.
            in_file, leaked = False, []
            for line in fb.build_system_prompt().splitlines():
                if line.startswith("<file path="):
                    in_file = True
                elif line.startswith("</file"):
                    in_file = False
                elif not in_file and line.lstrip().startswith("#"):
                    leaked.append(line.strip()[:80])
            check(not leaked,
                  "no Python comment ships inside the prompt (%d line(s): %s)"
                  % (len(leaked), leaked[:2]))
            # The floor is a CONVERSATION size, so the smallest workable window is
            # static + reply + floor, not a constant: 8,192 is below it and refuses
            # (pinned below), 16,384 is above it.
            check(env0["budget"] >= floor,
                  f"the reference 32,768 window leaves a working budget "
                  f"({env0['budget']} >= {floor})")

            for window in (16384, 32768, 131072):
                env = at_window(fb, window)
                reply = min(reply_cfg, window // 4)
                # The static half is measured under the profile the window picked, so the
                # expectation follows env["static"] (the compact profile can only be
                # smaller: it drops optional prose and skill descriptions).
                static_w = env["static"]
                budget = expected_budget(window, static_w, reply)
                line = fb.envelope_line(env)
                check(env["window"] == window and static_w <= static,
                      f"w={window}: window and static named in the envelope")
                check(env["reply"] == reply,
                      f"w={window}: reply clamped to min(max_tokens, window//4) = {reply}")
                check(env["budget"] == budget,
                      f"w={window}: budget = window - static - reply = {budget}")
                check(static_w + env["budget"] <= window,
                      f"w={window}: static + messages fits in the window "
                      f"({static_w} + {env['budget']} <= {window})")
                raw_line = fb.envelope_line(env, raw=True)
                check(all(str(n) in raw_line for n in (window, static_w, reply, budget)),
                      f"w={window}: envelope_line names all five numbers: {line}")

            # --- the "remaining" number must be the deduction the harness enforces -------------
            # It deducted a bare volatile_context() while _compact deducted the session's own
            # state AND the pending images, so the operator read a roomier number than the harness
            # allowed - and the docstring claimed they were the same quantity (run 22, A-56).
            env_line = at_window(fb, 32768)
            s_key = "env-state-key"
            st = fb.run_state(s_key, create=True)
            st["plan"] = [{"id": 1, "text": "a step that rides every turn", "status": "open",
                           "note": ""}]
            _ded = getattr(fb, "_state_deduction", None)
            check(callable(_ded),
                  "the envelope line and _compact share ONE deduction (A-56)")
            if callable(_ded):
                check(_ded(s_key) > _ded(None),
                      "...and it counts the session's own block (%d vs %d)"
                      % (_ded(s_key), _ded(None)))
                check(_ded(s_key)
                      == (fb.est_tokens(fb.volatile_context(session_key=s_key))
                          + fb.pending_image_tokens(s_key)),
                      "...one definition, images included")
            bare = fb.envelope_line(env_line)
            check("(no session state counted)" in bare,
                  "a line with no session says so, rather than reading as the enforced budget")
            import inspect
            takes_key = "session_key" in inspect.signature(fb.envelope_line).parameters
            check(takes_key, "...and the line can be given the session the payload will carry")
            if takes_key:
                with_key = fb.envelope_line(env_line, session_key=s_key)
                check("(no session state counted)" not in with_key,
                      "...so with a key the marker is gone")
            raw = fb.envelope_line(env_line, raw=True)
            check("(no session state counted)" not in raw,
                  "the raw, script-facing line stays plain integers")

            # 32,768 is the review's worked example: the old 4,000 floor became 19,254.
            env32 = at_window(fb, 32768)
            # The shipped payload carries the whole registry (~7,655 static tokens on this
            # fixture), so the reference 32k budget is ~16.9K - still plainly a measurement,
            # not the old 4,000 floor.
            check(env32["budget"] > 16000,
                  f"w=32768: the budget is a measurement, not the old 4,000 floor "
                  f"({env32['budget']})")

            # --- 4,096 refuses, with the arithmetic, before any request -----------
            env4 = at_window(fb, 4096)
            check(env4["refused"], "w=4096: the envelope refuses")
            for token in ("window=4096", f"static={env4['static']}", "reply=", "budget="):
                check(token in env4["refusal"], f"w=4096: refusal names {token}")
            seen, sent = capture_request(fb, "envtest")
            check(not seen, "w=4096: _chat sends NOTHING (refused before the POST)")
            check("serves 4096 tokens per request" in sent,
                  f"w=4096: _chat raises InfraError with the refusal ({sent[:60]}...)")

            # --- 8,192 RUNS: the reply steps down before the harness refuses ------
            # The measured failure this fixes: an 8,192-token endpoint refused by 20
            # tokens at the default 2,048 reply, and llm.max_tokens=1024 ran it - a
            # lockout the operator had to find. The ladder tries 2048 -> 1024 -> 512 and
            # only refuses when even the last rung leaves the conversation below its
            # floor. The BUDGET is still the unit: what changes is that a smaller answer
            # is offered before "the endpoint is too small".
            env8 = at_window(fb, 8192)
            want8 = min(reply_cfg, 8192 // 4)
            if 8192 - static - want8 < floor:
                check(not env8["refused"],
                      "w=8192: the envelope runs at a stepped-down reply instead of "
                      f"refusing (static={static}, reply={env8['reply']})")
                check(env8["reply_stepped_to"] in fb.REPLY_STEP_DOWN,
                      f"w=8192: the reply is a rung of the ladder "
                      f"({env8['reply_stepped_to']})")
                _s8 = env8["static"]
                check(env8["reply"] == env8["reply_stepped_to"]
                      and 8192 - _s8 - env8["reply"] >= floor,
                      f"w=8192: the stepped reply leaves the conversation its floor "
                      f"({8192 - _s8 - env8['reply']} >= {floor})")
                check(env8["budget"] == 8192 - _s8 - env8["reply"],
                      "w=8192: the budget arithmetic holds after the step "
                      f"({env8['budget']})")
                seen8, _ = capture_request(fb, "envtest")
                check(bool(seen8), "w=8192: a request really goes out")
                if seen8:
                    check(seen8[0].get("max_tokens") == env8["reply"],
                          f"w=8192: the request carries the stepped cap "
                          f"({seen8[0].get('max_tokens')})")
            else:
                check(env8["reply"] == want8 and not env8["reply_stepped_to"],
                      f"w=8192: the default reply already fits ({env8['reply']})")

            # --- a window where NO rung fits still refuses, with the arithmetic ---
            # static + floor + 511: even a 512-token reply leaves the conversation one
            # token short, so there is nothing to step down to.
            # The static half now depends on the window (small windows disclose), so a
            # window computed from the 32k static would not be the tight one. 4,096 is
            # below every profile's static + floor + 512.
            tight = 4096
            env_tight = at_window(fb, tight)
            _st_tight = env_tight["static"]
            check(env_tight["refused"],
                  f"w={tight}: the envelope refuses when even 512 tokens will not fit")
            for token in (f"serves {tight} tokens per request", f"static={_st_tight}",
                          "reply=", "budget=", f"{floor}",
                          str(fb.REPLY_STEP_DOWN[-1])):
                check(token in env_tight["refusal"],
                      f"w={tight}: refusal names {token}")
            seen_t, sent_t = capture_request(fb, "envtest")
            check(not seen_t,
                  f"w={tight}: _chat sends NOTHING (refused before the POST)")
            check(f"serves {tight} tokens per request" in sent_t,
                  f"w={tight}: _chat raises InfraError with the refusal "
                  f"({sent_t[:60]}...)")
            # A refused run must not be compacted first: the cut would write dropped
            # blocks to the transcript and a "read the transcript" note for a request
            # that is never sent.
            _tp = fb.SESSIONS_DIR / "envtest.transcript.jsonl"
            if _tp.exists():
                _tp.unlink()
            _big = [{"role": "system", "content": "sys"},
                    {"role": "user", "content": "a" * 4000},
                    {"role": "assistant", "content": "b" * 4000},
                    {"role": "user", "content": "c" * 4000},
                    {"role": "assistant", "content": "d" * 4000},
                    {"role": "user", "content": "e"}]
            fb.AGENT._compact(_big, "envtest")
            check(not _tp.exists(),
                  f"w={tight}: a refused box is not compacted first")

            # --- the compaction target can never exceed the budget it cuts for ----
            # (the same measurement, as arithmetic: 1,513 budget -> 2,000 target)
            for _b in (0, 500, 1513, 4585, 19945):
                check(fb._cut_target(_b, 0.6) <= _b,
                      f"the cut target for a {_b}-token budget never exceeds it "
                      f"({fb._cut_target(_b, 0.6)})")

            # --- an explicit llm.max_context_tokens is still a CEILING -------------
            saved_ceiling = fb.CONFIG["llm"].get("max_context_tokens")
            try:
                fb.CONFIG["llm"]["max_context_tokens"] = 12000
                env_c = at_window(fb, 32768)
                check(env_c["budget"] == 12000,
                      f"an explicit ceiling wins over a roomier window "
                      f"({env_c['budget']} == 12000)")
                env_c2 = at_window(fb, 8192)
                # The ceiling can only LOWER the budget; it never buys back a window
                # (it used to floor the number at 1,024, ABOVE the operator's own key).
                # The reply may have stepped down to fit the window, so the arithmetic
                # is checked against the reply the envelope actually carries.
                _sc2 = env_c2["static"]
                check(env_c2["budget"] == max(0, 8192 - _sc2 - env_c2["reply"]),
                      f"a tighter window still wins over a looser ceiling "
                      f"({env_c2['budget']} = 8192 - {_sc2} - {env_c2['reply']})")
                check(env_c2["budget"] < 12000,
                      f"...and the 12,000 ceiling did not buy back the window "
                      f"({env_c2['budget']})")
            finally:
                fb.CONFIG["llm"]["max_context_tokens"] = saved_ceiling

            # --- the prompt profile follows the window, one decision for both halves --
            # The compact profile drops the optional read-only prose (notes.md is named,
            # the experiment ledger is left to its tool) and keeps every memory title;
            # the full profile carries them in the cached prompt. A small endpoint gets
            # the compact one, and the envelope says which one it measured, so the
            # payload and the budget can never disagree about the prompt in the request.
            _notes = fb.NOTES_FILE
            _had_notes = _notes.exists()
            _saved_notes = _notes.read_text(encoding="utf-8") if _had_notes else None
            # Under the 16,384 profile notes.md is capped at window // 8 = 2,048 chars
            # (apply_window_profile), so the note has to fit that to test the profile.
            _notes_text = (("a durable legacy note line that the full profile "
                            "carries about a port, a path or a restart quirk ") * 10)
            _notes.write_text(_notes_text, encoding="utf-8")
            try:
                full_p = fb.build_system_prompt(compact=False)
                tiny_p = fb.build_system_prompt(compact=True)
                check(_notes_text.strip() in full_p,
                      "the full profile carries notes.md in the cached prompt")
                check(_notes_text.strip() not in tiny_p,
                      "the compact profile leaves notes.md off the prompt")
                check("notes.md is on disk" in tiny_p,
                      "...and names it, instead of reading as 'there are no notes'")
                check(len(tiny_p) < len(full_p),
                      f"the compact prompt is smaller on a real notes.md "
                      f"({len(tiny_p)} < {len(full_p)})")
                env32 = at_window(fb, 32768)
                check(env32["compact"] is False,
                      "w=32768: the full profile")
                env16c = at_window(fb, 16384)
                check(env16c["compact"] is True,
                      "w=16384 (the compact line): the compact profile")
                env8c = at_window(fb, 8192)
                check(env8c["compact"] is True,
                      "w=8192: the compact profile, so the payload matches the budget")
            finally:
                if _had_notes:
                    _notes.write_text(_saved_notes, encoding="utf-8")
                else:
                    _notes.unlink(missing_ok=True)

            # --- 16,384: no warning, and the payload still fits --------------------
            env16 = at_window(fb, 16384)
            check(not env16["warned"], "w=16384: no warning at the warn line itself")
            seen16, _ = capture_request(fb, "envtest")
            if seen16:
                conv16 = fb.AGENT._conversation_token_est(seen16[0]["messages"])
                check(env16["static"] + conv16 <= 16384,
                      f"w=16384: the real payload fits the window "
                      f"({env16['static']} + {conv16} <= 16384)")
            # 12,288 runs and carries the flag the operator-facing note reads: this is
            # the band that used to warn in the log and say nothing anywhere else.
            env12 = at_window(fb, 12288)
            check(env12["warned"] and not env12["refused"],
                  "w=12288: runs, and sets the warned flag the notice door reads")

            # --- memory limits scale with the window, not the model name ----------
            at_window(fb, 16384)
            notes = fb.mem_limit_chars("notes_max_chars", 8000)
            tools = fb.mem_limit_chars("tool_output_max_chars", 10000)
            fetch = fb.mem_limit_chars("fetch_max_chars", 12000)
            hist = fb.mem_limit_exchanges("history_exchanges", 20)
            check(notes < 8000,
                  f"w=16384: an 8,000-char notes block is impossible ({notes})")
            check(tools == fetch == notes == 16384 // 8,
                  f"w=16384: tool output, fetch and notes all read {notes} "
                  f"(window // 8)")
            check(hist < 20, f"w=16384: history_exchanges scales down to {hist}")
            at_window(fb, 131072)
            # The shipped history ceiling is a backstop for the token budget, not the
            # old 20-exchange hard cut that dropped the front of the conversation -
            # and the server's prefix cache with it - every ten turns (2026-12-07).
            _hist_cfg = fb.CONFIG["agent"]["history_exchanges"]
            check(fb.mem_limit_chars("notes_max_chars", 8000) == 8000
                  and fb.mem_limit_exchanges("history_exchanges", _hist_cfg)
                  == min(_hist_cfg, 131072 // 2000),
                  "w=131072: a big window keeps the configured caps")
            check(_hist_cfg >= 100,
                  f"the shipped history ceiling is generous ({_hist_cfg})")
            at_window(fb, 1048576)
            check(fb.mem_limit_exchanges("history_exchanges", _hist_cfg) == _hist_cfg,
                  "a 1M window keeps the whole configured history")

            # ...and a window the harness only ASSUMED is not a window. It is
            # 8,000 + static + reply, built because nothing was detected, and it MOVES
            # with the static prompt: one measured session cut the memory index at
            # 2,054, then 2,105, then 3,000 chars inside minutes because a metadata
            # probe timed out, not because the endpoint changed. The configured cap
            # stands on a guess; a real number still scales it.
            env131 = at_window(fb, 131072)
            saved_env = fb.AGENT._envelope_cache
            try:
                fb.AGENT._envelope_cache = dict(env131, window=16841, source="assumed")
                check(fb.mem_limit_chars("notes_max_chars", 8000) == 8000,
                      "an assumed 16,841-token window leaves the every-turn cap alone")
                check(fb.mem_limit_exchanges("history_exchanges", _hist_cfg) == _hist_cfg
                      and fb.mem_limit_num("digest_lines", 40, 800, 8) == 40,
                      "  ...for history_exchanges and the digest line count too")
                fb.AGENT._envelope_cache = dict(env131, window=16841, source="server")
                check(fb.mem_limit_chars("notes_max_chars", 8000) == 16841 // 8
                      and fb.mem_limit_num("digest_lines", 40, 800, 8) == 16841 // 800,
                      "  ...while a DETECTED 16,841 still scales them")
            finally:
                fb.AGENT._envelope_cache = saved_env

            # The detected-window line must name WHICH endpoint reported it. Two
            # endpoints with different windows in one turn (a local 262,144 primary and
            # a documented-128,000 fallback) read as one box flapping 262,144 <-> 128,000
            # exactly because the line said only "the server".
            import logging as _logging
            _srv = []

            class _Srv(_logging.Handler):
                def emit(self, record):
                    _srv.append(record.getMessage())

            _h = _Srv()
            fb.log.addHandler(_h)
            try:
                at_window(fb, 262144)
            finally:
                fb.log.removeHandler(_h)
            said = [m for m in _srv if "reports 262144 per request" in m]
            check(bool(said) and "the server at " in said[0],
                  f"a detected window names its endpoint, not just 'the server' "
                  f"({said[:1]})")

            # ... while a ONE-SHOT tool result may follow the window UP to its ceiling. Measured
            # 2026-09-29 on this 131k box: three reads of ~10.6k chars against the 10,000 default
            # were spilled inside six minutes and cost four further calls to read back, when the
            # turn's budget was 110,186 tokens. Every one of those calls re-sends the whole
            # conversation, so refusing 2,600 tokens of a 110,000-token budget was the expensive
            # choice. The every-turn blocks above deliberately do NOT move: notes ride EVERY
            # request, a tool result rides exactly one.
            at_window(fb, 131072)
            tool_cap = fb.mem_limit_chars("tool_output_max_chars", 10000,
                                          ceiling=fb.TOOL_RESULT_CAP_CEILING)
            check(tool_cap == min(fb.TOOL_RESULT_CAP_CEILING, 131072 // 8) and tool_cap > 10000,
                  f"w=131072: a one-shot tool cap follows the window up to its ceiling "
                  f"({tool_cap}), so a 10.6k document is no longer cut and re-read")
            fb.CONFIG["agent"]["tool_output_max_chars"] = 40000
            try:
                check(fb.mem_limit_chars("tool_output_max_chars", 10000) == 131072 // 8,
                      "  and a number the OPERATOR chose is still capped by window // 8")
            finally:
                fb.CONFIG["agent"]["tool_output_max_chars"] = 10000
            at_window(fb, 16384)
            check(fb.mem_limit_chars("tool_output_max_chars", 10000,
                                     ceiling=fb.TOOL_RESULT_CAP_CEILING) == 16384 // 8,
                  "  on a small window the ceiling changes nothing (window // 8 still wins)")
            at_window(fb, 1048576)
            big_cap = fb.mem_limit_chars("tool_output_max_chars", 10000,
                                         ceiling=fb.TOOL_RESULT_CAP_CEILING)
            check(big_cap == 120000,
                  f"w=1048576: the one-shot ceiling is a usable share of a 1M window "
                  f"({big_cap}), not the old 40,000-character limit")
            _one_shot = getattr(fb, "_one_shot_cap", None)
            _clamped = _honoured = _followed = "MISSING"
            if callable(_one_shot):
                _clamped = _one_shot({"max_chars": 999999})
                _honoured = _one_shot({"max_chars": 3000})
            check(_clamped == big_cap,
                  "  a model cannot raise the one-shot cap past the ceiling")
            check(_honoured == 3000,
                  "  ...but its own smaller max_chars is honoured")
            at_window(fb, 131072)
            if callable(_one_shot):
                _followed = _one_shot({})
            check(_followed == 131072 // 8,
                  "a command-result tool now follows the window too (run_tests, "
                  "submit_done, changes, build_project)")

            # --- the compaction budget counts the volatile block the payload carries ----
            # The budget and the sent block must be the same text: _compact used to ask
            # volatile_context() with no session and no atlas/shell flags while the payload
            # passed them, so the guard deducted less than it sent.
            _seen = []
            _real_vc = fb.volatile_context

            def _spy(*a, **kw):
                _seen.append(kw)
                return _real_vc(*a, **kw)

            fb.volatile_context = _spy
            try:
                _msgs = ([{"role": "system", "content": "s"}]
                         + [{"role": "user", "content": "q%d" % _i} for _i in range(8)])
                try:
                    fb.AGENT._compact(list(_msgs), "env-compact-probe",
                                      atlas=True, shell=True)
                except TypeError:
                    pass                     # an old build: the check below fails cleanly
            finally:
                fb.volatile_context = _real_vc
            # The arguments are (cond, what) in this member; this call had them the other
            # way round, so it printed "ok True" and graded nothing for four releases.
            check(bool(_seen) and _seen[0].get("session_key") == "env-compact-probe"
                  and _seen[0].get("atlas") is True and _seen[0].get("shell") is True
                  and "prior_unfinished" in _seen[0],
                  "the compaction budget asks for the block the payload will send")

            # --- a SLOW box gets a shorter generation, sized to its measured rate ----------
            # Measured 2026-09-29 on macOS: the same endpoint served 8-57 tok/s depending
            # on how many requests shared its two slots, so one 16,384-token cap meant a six-minute
            # generation at its best and half an hour at its worst.
            _rate_key = fb._endpoint_root(fb.CONFIG["llm"]["base_url"])
            _saved_rate = dict(fb._DECODE_TPS)
            try:
                fb._DECODE_TPS[_rate_key] = 8.0
                slow = at_window(fb, 131072)
                check(slow["reply"] == int(8 * fb.CONFIG["llm"]["max_call_seconds"]),
                      f"w=131072 at 8 tok/s: one call is capped to max_call_seconds of "
                      f"generation ({slow['reply']})")
                fb._DECODE_TPS[_rate_key] = 400.0
                fast = at_window(fb, 131072)
                check(fast["reply"] == min(reply_cfg, 131072 // 4),
                      f"and a fast box keeps the ordinary cap ({fast['reply']})")
            finally:
                fb._DECODE_TPS.clear()
                fb._DECODE_TPS.update(_saved_rate)

            # --- the bound applies to EVERY install, not only a fresh one ------------------
            # config.example.json is copied into config.json at install, so a changed
            # default in the example reaches nobody who installed earlier: every existing
            # box carries the old 300. `_call_seconds` steps a stored value equal to the
            # OLD shipped default, in code, so `tinycmdr update` is the only thing a box
            # does - and 16,384 is what its configured max_tokens asks for once the
            # budget is 900s at the 21-32 tok/s a local endpoint measures.
            _saved_cs = fb.CONFIG["llm"].get("max_call_seconds")
            try:
                fb.CONFIG["llm"].pop("max_call_seconds", None)
                check(fb._call_seconds() == fb.CALL_SECONDS_SHIPPED == 900,
                      "no stored value: the shipped 900s bound applies "
                      f"({fb._call_seconds()})")
                fb.CONFIG["llm"]["max_call_seconds"] = 300
                check(fb._call_seconds() == 900,
                      "a config carrying the old copied 300 is stepped to 900, so the "
                      f"fix reaches every existing install on update ({fb._call_seconds()})")
                fb.CONFIG["llm"]["max_call_seconds"] = 1800
                check(fb._call_seconds() == 1800,
                      "...while a value the operator chose is honoured "
                      f"({fb._call_seconds()})")
                fb.CONFIG["llm"]["max_call_seconds"] = 0
                check(fb._call_seconds() == 0,
                      f"0 still disables the bound ({fb._call_seconds()})")
                # 2 tok/s x 900s = 1,800 tokens per call, not a 16,384-token two-hour one
                fb.CONFIG["llm"]["max_call_seconds"] = 300
                fb._DECODE_TPS[_rate_key] = 2.0
                very_slow = at_window(fb, 131072)
                check(very_slow["reply"] == 2400,
                      "2 tok/s: the call gets the floor - a quarter of the configured "
                      f"16,384, capped by what fits request_timeout - not 900s of a "
                      f"pathological measurement ({very_slow['reply']})")
                # ...and the mid-think retry is bounded by the same budget: at 2 tok/s
                # nothing bigger than the cap that just failed fits, so no 65,536-token
                # nine-hour retry
                check(fb._escalation_cap(1800, 65536, 131072, 2.0, 900) == 2400,
                      "2 tok/s: a call strangled to 1,800 gets ONE bigger retry at the "
                      "floor, still nowhere near a 65,536-token nine-hour generation "
                      f"({fb._escalation_cap(1800, 65536, 131072, 2.0, 900)})")
                check(fb._escalation_cap(16384, 65536, 131072, 30.0, 900) == 27000,
                      "30 tok/s: the retry escalates to 900s of generation (27,000) "
                      f"({fb._escalation_cap(16384, 65536, 131072, 30.0, 900)})")
                check(fb._escalation_cap(16384, 65536, 131072, 30.0, 0) == 65536,
                      "...the configured ceiling still wins when the bound is off "
                      f"({fb._escalation_cap(16384, 65536, 131072, 30.0, 0)})")
                check(fb._escalation_cap(16384, 20000, 131072, 30.0, 900) == 20000,
                      "...as does a ceiling below the budget "
                      f"({fb._escalation_cap(16384, 20000, 131072, 30.0, 900)})")
                check(fb._escalation_cap(16384, 65536, 12000, 30.0, 900) == 0,
                      "...and a window below the failed cap has no room either "
                      f"({fb._escalation_cap(16384, 65536, 12000, 30.0, 900)})")
                # the forced wrap-up and the floor of the budget
                check(fb._call_budget_tokens(2.0, 900) == 2400,
                      "the budget helper is rate x seconds, floored at a quarter of "
                      f"llm.max_tokens as far as request_timeout allows "
                      f"(2 tok/s x 1200s = 2,400, not 1,800: "
                      f"{fb._call_budget_tokens(2.0, 900)})")
                check(fb._call_budget_tokens(0, 900) == 0
                      and fb._call_budget_tokens(30.0, 0) == 0,
                      "...and 0 when either side is unknown")
                check(fb._call_budget_tokens(0.1, 900) == 256,
                      "...with the 256-token floor kept when even the transport's own "
                      "capacity is below it (0.1 tok/s x 1200s = 12) "
                      f"({fb._call_budget_tokens(0.1, 900)})")
                check(fb._wrapup_cap(8192, 131072, 2.0, 900) == 2400,
                      "the forced wrap-up takes the SAME budget, floor included, not its "
                      f"8,192 ({fb._wrapup_cap(8192, 131072, 2.0, 900)})")
                check(fb._wrapup_cap(8192, 6000, 0, 0) == 1500,
                      "...and still the window's quarter on a small box "
                      f"({fb._wrapup_cap(8192, 6000, 0, 0)})")
                check(fb._wrapup_cap(8192, 131072, 30.0, 900) == 8192,
                      "...while a fast box keeps its configured wrap-up "
                      f"({fb._wrapup_cap(8192, 131072, 30.0, 900)})")
                # the rate a PREVIOUS run measured is what sizes a cold start
                # (a TEST-NET endpoint: it is only ever used as a store key here)
                _url = "http://192.0.2.9:9/v1"
                fb._endpoint_note(_url, tps=7.5, tps_at=fb.time.time())
                fb._DECODE_TPS.clear()
                fb._ENDPOINT_FACTS["loaded"] = False
                check(abs(fb.decode_rate(_url) - 7.5) < 1e-6,
                      "a rate measured by an earlier run is adopted on a cold start "
                      f"({fb.decode_rate(_url)})")
                fb._endpoint_note(_url, tps=7.5, tps_at=fb.time.time() - 3 * 86400)
                fb._DECODE_TPS.clear()
                fb._ENDPOINT_FACTS["loaded"] = False
                check(fb.decode_rate(_url) == 0.0,
                      "...unless it is older than the trust window, where the first "
                      f"call measures again ({fb.decode_rate(_url)})")
                fb._DECODE_TPS.clear()
                (getattr(fb, "_TPS_SAMPLES", {}) or {}).clear()
                (getattr(fb, "_TPS_WALL", {}) or {}).clear()
                fb._TPS_NOTE_AT.clear()
                fb._note_decode_rate(_url, 3.0)
                check(fb._DECODE_TPS.get(fb._endpoint_root(_url)) == 3.0,
                      "a fresh measurement is held in memory for the next call")
                # What a cold start adopts is the window's FIRST sample, not its history.
                _ur = fb._endpoint_root(_url)
                fb._endpoint_note(_url, tps=7.5, tps_at=fb.time.time(), tps_kind="decode")
                fb._DECODE_TPS.clear()
                (getattr(fb, "_TPS_SAMPLES", {}) or {}).clear()
                fb._ENDPOINT_FACTS["loaded"] = False
                fb._TPS_NOTE_AT[_ur] = fb.time.time()
                check(abs(fb.decode_rate(_url) - 7.5) < 1e-6,
                      "the stored rate is adopted on a cold start and seeds the window "
                      f"({fb.decode_rate(_url)})")
                for _ in range(7):
                    fb._note_decode_rate(_url, 30.0)
                check(fb._DECODE_TPS.get(_ur) == 30.0,
                      "a box that then serves seven fast calls is believed, because "
                      "under-estimating is what costs answer quality "
                      f"({fb._DECODE_TPS.get(_ur)})")
                for _ in range(7):
                    fb._note_decode_rate(_url, 2.0)
                check(fb._DECODE_TPS.get(_ur) == 2.0,
                      "...and one fast sample inside seven slow ones is not "
                      f"({fb._DECODE_TPS.get(_ur)})")

                # --- one slow turn must not strangle the NEXT call ----------------------
                # Measured 2026-10-19 on the operator's own box: its streams decoded at
                # 34-38 tok/s while the number sizing every call said 13.5, then 4.4 -
                # completion tokens over wall seconds, which carries the prefill
                # (8.3-24.3 s on a 5.5-19.5k-token prompt) - and it OVERWROTE the
                # stream's decode-only rate a moment after being recorded. `capped at`
                # fired 837 times in three weeks on a box that was never slow. Guarded
                # through getattr/try so a build without the fix FAILS these checks
                # instead of crashing on a missing symbol (a crash is not a verdict).
                _rt = fb._endpoint_root(fb.CONFIG["llm"]["base_url"])
                fb._TPS_NOTE_AT[_rt] = fb.time.time()      # keep this off the disk
                _est = getattr(fb, "_tps_estimate", None)
                check(callable(_est) and _est([4.0, 34.0, 35.0]) == 35.0
                      and _est([4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 35.0, 35.0]) == 4.0
                      and _est([9.0]) == 9.0 and _est([]) == 0.0,
                      "the operating rate is the 75th percentile of recent samples: one "
                      "slow call is ignored, six of eight are not "
                      f"({_est([4.0, 34.0, 35.0]) if callable(_est) else 'no _tps_estimate'})")
                fb._DECODE_TPS.clear()
                (getattr(fb, "_TPS_SAMPLES", {}) or {}).clear()
                (getattr(fb, "_TPS_WALL", {}) or {}).clear()
                fb._note_decode_rate(fb.CONFIG["llm"]["base_url"], 35.0)
                _after_fast = at_window(fb, 131072)["reply"]
                fb._note_decode_rate(fb.CONFIG["llm"]["base_url"], 4.0)   # the long think
                third = at_window(fb, 131072)["reply"]
                check(_after_fast == 16384 and third == 16384,
                      "three calls - fast, one reasoning-heavy turn measured at 4 tok/s, "
                      "the next call: the third is NOT sized by the worst sample "
                      f"(fast {_after_fast}, third {third}, configured 16384)")
                fb._DECODE_TPS.clear()
                (getattr(fb, "_TPS_SAMPLES", {}) or {}).clear()
                (getattr(fb, "_TPS_WALL", {}) or {}).clear()
                for _ in range(3):
                    fb._note_decode_rate(fb.CONFIG["llm"]["base_url"], 4.0)
                check(at_window(fb, 131072)["reply"] == 4096,
                      "...while a box that is SLOW on every sample is still bounded, and "
                      "at 4 tok/s the floor binds before the time bound does (a quarter "
                      f"of 16,384 is 4,096 > 900s x 4 tok/s = 3,600; got "
                      f"{at_window(fb, 131072)['reply']})")
                # ...and it says so ONCE. The same cap on the next call is the same
                # sentence; three weeks of the live log carried 837 of them and taught
                # nobody anything (measured 2026-10-19). A cap that CHANGES is news, so
                # the second rate has to be reported again.
                import logging as _logging
                _rec = []

                class _Cap(_logging.Handler):
                    def emit(self, record):
                        _rec.append(record.getMessage())

                _h = _Cap()
                fb.log.addHandler(_h)
                try:
                    getattr(fb, "_CLAMP_ANNOUNCED", set()).clear()
                    for _ in range(3):
                        at_window(fb, 131072)
                    said = [m for m in _rec if "capped at" in m]
                    check(len(said) == 1,
                          "a slow box says `capped at` once per run, not once per call "
                          f"({len(said)} line(s), first: {said[:1]})")
                    for _ in range(3):
                        fb._note_decode_rate(fb.CONFIG["llm"]["base_url"], 12.0)
                    at_window(fb, 131072)
                    said2 = [m for m in _rec if "capped at" in m]
                    check(len(said2) == 2 and str(10800) in said2[-1],
                          "...and a cap that moved is reported again (12 tok/s of the "
                          f"window: 10,800 tokens, not 4,096; lines now {len(said2)}: "
                          f"{said2[-1][:110] if said2 else 'none'})")
                finally:
                    fb.log.removeHandler(_h)
                    getattr(fb, "_CLAMP_ANNOUNCED", set()).clear()
                _timings = getattr(fb, "_decode_rate_from_timings", None)
                check(callable(_timings) and _timings({"predicted_per_second": 37.5}, 50)
                      == 37.5 and _timings({"predicted_ms": 2000.0}, 60) == 30.0
                      and _timings(None, 10) == 0.0 and _timings({}, 0) == 0.0,
                      "the server's own decode-only rate is read off `timings` - both "
                      "the rate and, for a server that only reports timings, "
                      "completion/predicted_ms "
                      f"({_timings({'predicted_per_second': 37.5}, 50) if callable(_timings) else 'no helper'})")
                fb._DECODE_TPS.clear()
                (getattr(fb, "_TPS_SAMPLES", {}) or {}).clear()
                (getattr(fb, "_TPS_WALL", {}) or {}).clear()

                def _note_wall(val, wall):
                    try:
                        return fb._note_decode_rate(fb.CONFIG["llm"]["base_url"], val,
                                                    wall=wall)
                    except TypeError:
                        return None        # a build with one rate window: a FAIL, not a crash

                check(_note_wall(35.0, False) == 35.0 and _note_wall(13.5, True) == 35.0
                      and abs(fb.decode_rate(fb.CONFIG["llm"]["base_url"]) - 35.0) < 1e-6,
                      "a wall-clock sample (prefill included) never overwrites a "
                      "decode-only one "
                      f"({fb.decode_rate(fb.CONFIG['llm']['base_url'])})")
                fb._DECODE_TPS.clear()
                (getattr(fb, "_TPS_SAMPLES", {}) or {}).clear()
                (getattr(fb, "_TPS_WALL", {}) or {}).clear()
                check(_note_wall(13.5, True) == 13.5
                      and abs(fb.decode_rate(fb.CONFIG["llm"]["base_url"]) - 13.5) < 1e-6,
                      "...and an endpoint that reports no decode rate at all is still "
                      "bounded by the only number it gives "
                      f"({fb.decode_rate(fb.CONFIG['llm']['base_url'])})")
                # nothing this block learned may leak into the next envelope
                fb._endpoint_note(fb.CONFIG["llm"]["base_url"], tps=0, tps_at=0)
                fb._TPS_NOTE_AT.clear()
                fb._DECODE_TPS.clear()
                (getattr(fb, "_TPS_SAMPLES", {}) or {}).clear()
                (getattr(fb, "_TPS_WALL", {}) or {}).clear()
            finally:
                if _saved_cs is None:
                    fb.CONFIG["llm"].pop("max_call_seconds", None)
                else:
                    fb.CONFIG["llm"]["max_call_seconds"] = _saved_cs
                fb._DECODE_TPS.clear()
                fb._DECODE_TPS.update(_saved_rate)

            # --- each endpoint's request is sized to its OWN window ----------
            # A failover box is a different box. The window/envelope used to be keyed to the
            # SESSION, so a big primary handed a small fallback a payload sized for the
            # primary; the fallback's 400 matched the overflow regex and the run stopped with
            # no endpoint left to try. Here the chain is 65,536 -> 16,384 and the primary
            # fails (500), so the payload the fallback receives must be the fallback's.
            saved_fallbacks = fb.CONFIG["llm"].get("fallbacks")
            saved_allow = fb.CONFIG["llm"].get("allow_cloud_fallback")
            real_win = fb.AGENT._endpoint_window
            primary_chat = fb.AGENT.llm_url
            fb_chat = "http://127.0.0.1:2/v1/chat/completions"
            fb.CONFIG["llm"]["fallbacks"] = [{"base_url": "http://127.0.0.1:2/v1",
                                              "model": "fb-model", "api_key": "x"}]
            fb.CONFIG["llm"]["allow_cloud_fallback"] = True
            fb.AGENT._endpoint_window = (
                lambda url=None: 16384 if url and "127.0.0.1:2" in url else 65536)
            try:
                fb.AGENT._envelope_cache = None
                prim = fb.AGENT._envelope("fochain")
                fb.AGENT._envelope_cache = None
                fbk = fb.AGENT._envelope("fochain", fb_chat)
                check(prim["window"] == 65536 and fbk["window"] == 16384
                      and prim["endpoint"] != fbk["endpoint"],
                      f"the envelope follows the endpoint ({prim['window']} then "
                      f"{fbk['window']})")
                check(fbk["reply"] == min(reply_cfg, 16384 // 4)
                      and prim["reply"] == min(reply_cfg, 65536 // 4),
                      f"and so does the clamped reply "
                      f"({prim['reply']} vs {fbk['reply']})")

                # A conversation sized to fit the primary, and several times the fallback.
                # Each exchange is a quarter of the fallback's budget, so the newest exchange
                # (which no shrink may drop) still fits under a half-budget target.
                per = max(200, fbk["budget"] // 4)
                tpc = fb.est_tokens("z" * 4000) / 4000.0     # tokens/char, measured
                chunk = "z" * max(64, int(per / tpc))
                msgs = [{"role": "system", "content": "sys"}]
                while fb.AGENT._conversation_token_est(msgs) < fbk["budget"] * 3:
                    msgs.append({"role": "user", "content": chunk})
                    msgs.append({"role": "assistant", "content": "ok"})
                chain = capture_chain(fb, msgs, "fochain")
                urls = [u for u, _ in chain]
                by_url = dict(chain)
                check(len(urls) == 2 and "127.0.0.1:2" in urls[1],
                      f"the chain fell over to the fallback {urls}")
                conv_p = fb.AGENT._conversation_token_est(
                    by_url[primary_chat]["messages"])
                conv_f = fb.AGENT._conversation_token_est(by_url[fb_chat]["messages"])
                check(conv_p > fbk["budget"],
                      f"the primary's request was NOT resized for the fallback "
                      f"({conv_p} > {fbk['budget']})")
                check(conv_f <= fbk["budget"],
                      f"the fallback's request fits the fallback's budget "
                      f"({conv_f} <= {fbk['budget']})")
                check(fbk["static"] + conv_f <= fbk["window"],
                      f"and the real payload fits the fallback's window "
                      f"({fbk['static']} + {conv_f} <= {fbk['window']})")
                check(by_url[fb_chat]["max_tokens"] == fbk["reply"]
                      and by_url[primary_chat]["max_tokens"] == prim["reply"],
                      f"each request carried its own endpoint's reply cap "
                      f"({by_url[primary_chat]['max_tokens']} vs "
                      f"{by_url[fb_chat]['max_tokens']})")

                # The shrink target follows the endpoint that REJECTED the prompt.
                plain = [dict(m) for m in msgs]
                routed = [dict(m) for m in msgs]
                fb.AGENT._force_shrink(plain, "fochain")
                fb.AGENT._force_shrink(routed, "fochain", endpoint=fb_chat)
                est_p = fb.AGENT._conversation_token_est(plain)
                est_r = fb.AGENT._conversation_token_est(routed)
                target = max(2000, fb.AGENT._context_budget("fochain", fb_chat) // 2)
                check(est_r <= target and est_r < est_p,
                      f"shrinking for the FAILING endpoint cuts to its own window "
                      f"({est_r} <= {target}), not the primary's ({est_p})")

                # That cut must be a real copy. `list(messages)` handed the
                # trim loop the run loop's own dicts, so one failover shortened every
                # >500-char tool result in the LIVE session to 200 chars, with no transcript.
                hist = [{"role": "system", "content": "sys"}]
                for i in range(40):
                    hist.append({"role": "user", "content": "ask %d" % i})
                    hist.append({"role": "assistant", "content": "", "tool_calls": [
                        {"id": "c%d" % i, "type": "function",
                         "function": {"name": "shell", "arguments": "{}"}}]})
                    hist.append({"role": "tool", "tool_call_id": "c%d" % i,
                                 "content": "L" * 800})
                hist.append({"role": "assistant", "content": "final"})
                before = json.dumps(hist, sort_keys=True)
                check(fb.AGENT._conversation_token_est(hist) > fbk["budget"],
                      "the history is over the fallback's budget")
                cut = fb.AGENT._fit_payload(hist, "fochain", fb_chat)
                check(fb.AGENT._conversation_token_est(cut) <= fbk["budget"],
                      "...so the failover payload was really cut")
                check(json.dumps(hist, sort_keys=True) == before,
                      "...and the caller's live history is byte-identical")
            finally:
                fb.CONFIG["llm"]["fallbacks"] = saved_fallbacks
                fb.CONFIG["llm"]["allow_cloud_fallback"] = saved_allow
                fb.AGENT._endpoint_window = real_win
                fb.AGENT._envelope_cache = None

            # --- a bigger tool surface is COUNTED, not ignored --------------------
            at_window(fb, 32768)
            fb.CONFIG["agent"]["tool_disclosure"] = False   # send the whole registry
            fb.AGENT._envelope_cache = None
            fb._STATIC_CACHE.clear()
            before = fb.AGENT._envelope("envtest")
            for i in range(100):
                fb.REGISTRY.custom["probe_tool_%03d" % i] = {"schema": {
                    "type": "function", "function": {
                        "name": "probe_tool_%03d" % i,
                        "description": "a probe tool with a sentence of description" * 2,
                        "parameters": {"type": "object", "properties": {
                            "path": {"type": "string", "description": "a path"}},
                            "required": ["path"]}}}}
            fb.AGENT._envelope_cache = None
            fb._STATIC_CACHE.clear()
            after = fb.AGENT._envelope("envtest")
            delta = after["static"] - before["static"]
            check(delta > 100 * 20,
                  f"+100 sent schemas raise static by {delta} tokens (counted, not "
                  f"ignored)")
            check(after["budget"] == before["budget"] - delta,
                  f"the budget falls by exactly the schema cost ({before['budget']} - "
                  f"{delta} = {after['budget']}) - the outcome is named, not silent")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

        print()
        if FAILS:
            print(f"{len(FAILS)} check(s) failed")
            sys.exit(1)
        print("all envelope checks passed")
    return main()


def main():
    rc = 0
    for name, fn in (("test_payload_ids", _suite_test_payload_ids), ("test_prefix_stability", _suite_test_prefix_stability), ("test_proxy_tail", _suite_test_proxy_tail), ("test_envelope", _suite_test_envelope)):
        rc |= _run(name, fn)
    return 1 if rc else 0


if __name__ == "__main__":
    sys.exit(main())
