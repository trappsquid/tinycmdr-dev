"""test_search_surface - one merged suite (test_search_scope, test_search_providers).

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


def _suite_test_search_scope():
    """A directory search answers a bounded, reproducible PAGE about all the files asked.

The walk is path-ordered so the same query returns the same page on every host (a
capped result is
reproducible and has a stable next slice), a per-file cap keeps one hot log from eating the
whole max_results budget before the other files are reached, and both a capped file and a
cap-terminated walk SAY SO - a silent skip reads as an exhaustive answer.

    python tests/test_search_surface.py
"""
    import importlib.util
    import os
    import shutil
    import sys
    import tempfile
    from pathlib import Path

    BASE = Path(__file__).resolve().parent.parent
    SRC = BASE / os.environ.get("TINYCMDR_SRC", "tinycmdr.py")

    STAGE = Path(tempfile.gettempdir()) / "tinycmdr-test-stage-search-scope"
    if STAGE.exists():
        shutil.rmtree(STAGE, ignore_errors=True)
    STAGE.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SRC, STAGE / "tinycmdr.py")
    shutil.copy2(Path(__file__).resolve().parent / "fixture-config.json",
                 STAGE / "config.json")
    spec = importlib.util.spec_from_file_location("tinycmdr_search_scope",
                                                  STAGE / "tinycmdr.py")
    fb = importlib.util.module_from_spec(spec)
    sys.modules["tinycmdr_search_scope"] = fb
    spec.loader.exec_module(fb)

    FAILURES = []


    def check(name, cond, detail=""):
        if cond:
            print(f"ok   {name}")
        else:
            FAILURES.append(name)
            print(f"FAIL {name}: {detail}")


    def search(work, **args):
        return fb.tool_search_files(dict(args, path=str(work)), {"session_key": "search-s1"})


    def main():
        work = Path(tempfile.mkdtemp(prefix="fbtest-search-scope-"))
        try:
            hot = work / "a.log"
            hot.write_text("".join("hit line %d\n" % i for i in range(12)), encoding="utf-8")
            (work / "b.log").write_text("one hit here\n", encoding="utf-8")

            # ---- per-file cap: the quiet file is still reached and shown
            out = search(work, content="hit", max_results=50)
            check("the hot file is capped at the per-file limit",
                  out.count("a.log:") == 5, out)
            check("the other file is still searched and shown",
                  "b.log:1:" in out, out)
            check("the capped file is named in the note",
                  "per-file cap of 5" in out and "a.log" in out, out)

            # ---- the cap is per call, not a wall: a named file greps deep
            out = search(hot, content="hit", max_results=50)
            check("a directly named file is not per-file capped",
                  out.count("a.log:") == 12, out.count("a.log:"))

            # ---- a cap-terminated walk says the rest was not searched
            for name in ("c.log", "d.log"):
                (work / name).write_text("".join("hit\n" for _ in range(12)), encoding="utf-8")
            out = search(work, content="hit", max_results=6)
            check("a max_results-terminated walk says so",
                  "NOT searched" in out and "max_results cap of 6" in out, out)

            # ---- deterministic order: same tree, same page, every run
            tree = Path(tempfile.mkdtemp(prefix="fbtest-search-order-"))
            for sub in ("z-sub", "a-sub"):
                (tree / sub).mkdir()
                (tree / sub / "one.txt").write_text("needle\n", encoding="utf-8")
            first = search(tree, content="needle", max_results=50)
            second = search(tree, content="needle", max_results=50)
            check("the same search returns the same page twice", first == second, first)
            check("directories are walked in path order",
                  first.index("a-sub") < first.index("z-sub"), first)

            # ---- BUG-23: a relative path resolves like the other file tools ------------
            # The shell runs in BASE_DIR and read_file/write_file/edit_file resolve
            # relative paths there; search_files resolved against the PROCESS cwd, so
            # `search_files {"path": "src"}` listed files the follow-up read_file could
            # not open ("does not exist").
            rel = fb.BASE_DIR / "search-rel-probe"
            rel.mkdir(exist_ok=True)
            (rel / "rel.txt").write_text("rel-sentinel\n", encoding="utf-8")
            _cwd = os.getcwd()
            try:
                os.chdir(work)          # anywhere but BASE_DIR
                got = fb.tool_search_files(
                    {"path": "search-rel-probe", "pattern": "rel-sentinel"}, {})
            finally:
                os.chdir(_cwd)
                shutil.rmtree(rel, ignore_errors=True)
            check("a relative path resolves against BASE_DIR, not the process cwd",
                  "rel-sentinel" in got, got)

            # ---- A-2026-10-08-98: only REGULAR files are read ---------------------------------
            # A device/FIFO/socket used to be read with read_bytes() like any file: its
            # st_size is 0, so the 2 MB guard never saw it, /dev/zero grows until the kernel
            # OOM-kills the bot, and a FIFO's open() never returns. Each one is skipped BY
            # NAME now - a silent skip reads as an exhaustive answer.
            import socket as _socket
            special = []
            sock_path = work / "a-socket-name.txt"
            if os.name != "nt" and hasattr(_socket, "AF_UNIX"):
                _s = _socket.socket(_socket.AF_UNIX)
                _s.bind(str(sock_path))
                special.append(sock_path.name)
            fifo_path = work / "a-fifo-name.txt"
            if hasattr(os, "mkfifo"):
                os.mkfifo(fifo_path)
                special.append(fifo_path.name)
                # Hold a writer just long enough that a PRE-FIX read returns at all: without
                # one, the old open()-for-read blocks for ever and this suite would hang
                # instead of failing. The fixed walk never opens it, so the thread may stay
                # parked in open() - daemon, never joined.
                import threading
                import time
                def _brief_writer():
                    try:
                        with open(fifo_path, "w", encoding="utf-8"):
                            time.sleep(0.5)
                    except OSError:
                        pass
                threading.Thread(target=_brief_writer, daemon=True).start()
            if special:
                out = search(work, content="needle-that-is-not-there")
                check("a socket and a FIFO in the tree are skipped, not read",
                      "No matches." in out, out)
                check("...and each one is named in the note",
                      all(n in out for n in special) and "not regular files" in out, out)
                out = search(sock_path, content="x")
                check("naming a socket directly is refused, not a silent 'No matches.'",
                      out.startswith("ERROR:") and "not a regular file" in out, out[:140])
            else:
                print("note  no socket/FIFO check on this platform (no AF_UNIX file sockets)")

            # A single named file goes through the SAME 8 MiB cap the shell's output wears.
            # The walk's own skip note sends the over-2-MB files here, so this read was the
            # unbounded half of the same bug.
            fat = work / "fat.log"
            with open(fat, "w", encoding="utf-8") as f:
                f.write("x" * (9 * 1024 * 1024))
                f.write("needle-after-the-cap\n")
            out = search(fat, content="needle-after-the-cap")
            check("a single file over the cap is read bounded, and says so",
                  "only the first" in out and "MiB" in out, out[:220])

            # ---- an exhaustive miss is still exactly "No matches."
            empty = Path(tempfile.mkdtemp(prefix="fbtest-search-empty-"))
            (empty / "x.txt").write_text("nothing here\n", encoding="utf-8")
            check("a real miss is unchanged", search(empty, content="absent") == "No matches.")

            # A-2026-10-05-73: max_results=0 fell through `or 50` and searched anyway.
            out = search(work, content="hit", max_results=0)
            check("max_results=0 is refused, not silently defaulted",
                  out.startswith("ERROR: max_results=0") and "positive number" in out, out[:120])
            out = search(work, content="hit", max_results="lots")
            check("...and a non-numeric cap is named, not crashed on",
                  out.startswith("ERROR: max_results must be a whole number"), out[:120])
        finally:
            shutil.rmtree(work, ignore_errors=True)

        print()
        if FAILURES:
            print("%d check(s) failed" % len(FAILURES))
            return 1
        print("all search-scope checks passed")
        return 0
    return main()


def _suite_test_search_providers():
    """Web search: the provider chain, and the egress consent that gates it.

Two claims are asserted here, because both are easy to state in a comment and get wrong in
the code:

  * the chain is CONFIGURED (`search.providers`) - a host can insert its own provider, a
    SearxNG on the LAN or a paid key for a built-in, at install or later, with no code
    change;
  * an off-LAN provider is NOT called unless the operator allowed it. The model lane has
    carried this rule since the failover pin (`llm.allow_cloud_fallback`); search shipped
    with a third-party default and no gate at all, so a keyless install sent the model's
    query to api.anysearch.com with nobody asked and nothing on screen saying so
    (review, 2026-09-27).

Hermetic: the providers are served by a stub on 127.0.0.1, so this grades with no network.
"Off-LAN" here means a name that resolves nowhere, which `_is_local_url` classifies as
REMOTE deliberately - the pessimistic branch that never invents an off-LAN send out of a
failure to answer.

    python tests/test_search_surface.py
"""
    import importlib.util
    import json
    import logging
    import os
    import shutil
    import sys
    import tempfile
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from pathlib import Path
    from urllib.parse import parse_qs, urlparse

    BASE = Path(__file__).resolve().parent.parent
    SRC = BASE / os.environ.get("TINYCMDR_SRC", "tinycmdr.py")
    STAGE = Path(tempfile.gettempdir()) / "tinycmdr-test-stage-search"
    if STAGE.exists():
        shutil.rmtree(STAGE, ignore_errors=True)
    STAGE.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SRC, STAGE / "tinycmdr.py")
    (STAGE / "config.json").write_text(json.dumps({"search": {}}), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("tinycmdr_search", STAGE / "tinycmdr.py")
    fb = importlib.util.module_from_spec(spec)
    sys.modules["tinycmdr_search"] = fb
    spec.loader.exec_module(fb)

    FAILURES = []


    def check(name, cond, detail=""):
        if cond:
            print("ok   %s" % name)
        else:
            FAILURES.append(name)
            print("FAIL %s: %s" % (name, detail))


    # --------------------------------------------------------------- the stub provider
    class _Stub(BaseHTTPRequestHandler):
        calls = []

        def log_message(self, *a):        # the runner's log stays readable
            pass

        def _send(self, obj, code=200):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_raw(self, body, ctype="text/html"):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(n) or b"{}")
            _Stub.calls.append(("POST", self.path, payload,
                                self.headers.get("Authorization")))
            if "/post405" in self.path:
                self.send_response(405)
                self.end_headers()
                return
            if "/fail" in self.path:
                self._send({"detail": "bad key", "message": "quota exhausted"}, 500)
                return
            if "/empty" in self.path:
                self._send({"results": []})
                return
            self._send({"code": 0, "message": "success", "data": {"results": [
                {"title": "Stub AnySearch hit", "url": "https://example.invalid/a",
                 "snippet": "anysearch snippet"}]}})

        def do_GET(self):
            _Stub.calls.append(("GET", self.path, parse_qs(urlparse(self.path).query), None))
            if self.path.startswith("/goto-page"):
                # A RELATIVE Location: the follower must urljoin it, not hand it to the client.
                self.send_response(302)
                self.send_header("Location", "/page")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path.startswith("/goto-off"):
                self.send_response(302)
                self.send_header("Location", "http://no-such-host.invalid/x")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if "/fail" in self.path:
                self._send({"detail": "bad key", "message": "quota exhausted"}, 500)
                return
            if "/empty" in self.path:
                self._send({"results": []})
                return
            if self.path.startswith("/bigscript"):
                # iter_content reads in 64 KiB chunks and the loop breaks AFTER the chunk
                # that crosses the budget, so the cut lands at 65536 bytes: the script must
                # OPEN before it and CLOSE after it for the defect to be reachable.
                self._send_raw("<!doctype html><html><body><p>HELLO PAGE</p>"
                               + ("<!-- pad -->" * 4500)
                               + "<script>var marker='JS_SOURCE_MARKER';"
                               + ("x" * 50000)
                               + "</script><p>TAIL AFTER THE SCRIPT</p></body></html>")
                return
            self._send({"results": [{"title": "Stub SearxNG hit",
                                     "url": "https://example.invalid/s",
                                     "content": "searxng snippet"}]})


    _srv = HTTPServer(("127.0.0.1", 0), _Stub)
    threading.Thread(target=_srv.serve_forever, daemon=True).start()
    BASE_URL = "http://127.0.0.1:%d" % _srv.server_address[1]
    REMOTE = "https://api.anysearch.com/v1/search"


    def search_config(providers, egress):
        fb.CONFIG["search"]["providers"] = providers
        fb.CONFIG["search"]["allow_cloud_egress"] = egress
        # The config.json reloads above can leave the section without the defaults the
        # loader had merged at import; the tool reads max_results unconditionally.
        fb.CONFIG["search"].setdefault("max_results",
                                       fb.DEFAULT_CONFIG["search"]["max_results"])
        _Stub.calls.clear()


    class _Capture(logging.Handler):
        def __init__(self):
            super().__init__()
            self.text = []

        def emit(self, record):
            self.text.append(record.getMessage())


    def capturing(fn):
        """Run fn with the module log captured -> (result, everything it said)."""
        h = _Capture()
        fb.log.addHandler(h)
        old, fb.log.level = fb.log.level, logging.DEBUG
        try:
            out = fn()
        finally:
            fb.log.removeHandler(h)
            fb.log.level = old
        return out, "\n".join(h.text)


    # ------------------------------------------------------------------- the defaults
    check("the shipped chain is ONE built-in (anysearch) - nothing ships that needs a key",
          [p["kind"] for p in fb.DEFAULT_CONFIG["search"]["providers"]] == ["anysearch"],
          fb.DEFAULT_CONFIG["search"]["providers"])
    check("egress is ON by default - a configured chain that refuses every lookup reads as broken",
          fb.DEFAULT_CONFIG["search"]["allow_cloud_egress"] is True,
          fb.DEFAULT_CONFIG["search"]["allow_cloud_egress"])
    check("the default chain names each key's .env variable",
          [p.get("api_key_env") for p in fb.DEFAULT_CONFIG["search"]["providers"]]
          == ["ANYSEARCH_API_KEY"])

    # ------------------------------------------------------------ what is on this LAN
    check("a name that resolves nowhere is REMOTE (the pessimistic branch)",
          fb._is_local_url(REMOTE) is False)
    check("loopback is LOCAL", fb._is_local_url(BASE_URL + "/") is True)

    # F-07: the locality verdict expires. A hostname that first resolved private and later
    # points off-LAN (DNS moved) must be re-classified, or every gate - failover, search and
    # fetch egress - keeps saying "local" and traffic leaves with allow_cloud_egress: false.
    _local_calls = []
    _state = {"local": True}
    _real_host_is_local = fb._host_is_local
    try:
        fb._LOCAL_URL_CACHE.clear()
        fb._host_is_local = lambda h: (_local_calls.append(h), _state["local"])[1]
        check("a fresh hostname is classified and cached",
              fb._is_local_url("http://lan-box:8080/") is True and len(_local_calls) == 1,
              _local_calls)
        _state["local"] = False
        check("...the cached verdict is reused inside the TTL",
              fb._is_local_url("http://lan-box:8080/") is True and len(_local_calls) == 1,
              _local_calls)
        _verdict, _at = fb._LOCAL_URL_CACHE["lan-box"]
        fb._LOCAL_URL_CACHE["lan-box"] = (_verdict, _at - fb.WINDOW_TTL - 1)
        check("...but past the TTL the verdict is re-derived",
              fb._is_local_url("http://lan-box:8080/") is False and len(_local_calls) == 2,
              _local_calls)
    finally:
        fb._host_is_local = _real_host_is_local
        fb._LOCAL_URL_CACHE.clear()

    # --------------------------------------------------------------- resolving the chain
    search_config([{"kind": "searxng", "url": BASE_URL}], False)
    chain, problems = fb._search_providers()
    check("a configured searxng entry resolves with no key env",
          len(chain) == 1 and chain[0]["kind"] == "searxng" and chain[0]["api_key_env"] == "",
          chain)
    check("...and it produces no complaints", problems == [], problems)

    search_config([{"kind": "nope"}, {"kind": "searxng"}], False)
    chain, problems = fb._search_providers()
    check("a kind with no url and no adapter is a reported problem, never a silent drop",
          chain == [] and len(problems) == 2
          and all("needs its own url" in p for p in problems), problems)
    check("...and the report names the entry and what it is missing",
          "entry 1" in problems[0] and "nope" in problems[0], problems)

    search_config(["anysearch"], False)
    chain, problems = fb._search_providers()
    check("a bare kind string is accepted and takes the built-in url",
          chain and chain[0]["kind"] == "anysearch"
          and chain[0]["url"] == fb._SEARCH_DEFAULT_URL["anysearch"], chain)

    # ------------------------------------------------------------------- the egress gate
    search_config([{"kind": "anysearch", "url": REMOTE}], False)
    out = fb.tool_web_search({"query": "anything"}, {})
    check("with egress off, an off-LAN provider is REFUSED",
          out.startswith("BLOCKED:"), out[:120])
    check("...and nothing was sent to it", _Stub.calls == [], _Stub.calls)
    check("...and the refusal names the door that would allow it",
          "tinycmdr search allow true" in out, out[:400])
    usable, withheld, problems = fb._search_chain_in_use()
    check("...the chain in use is empty and the withheld list is not",
          usable == [] and len(withheld) == 1 and problems == [], (usable, withheld))

    search_config([{"kind": "anysearch", "url": REMOTE}], True)
    usable, withheld, problems = fb._search_chain_in_use()
    check("the same entry is usable once the operator allows egress",
          len(usable) == 1 and withheld == [], (usable, withheld))

    # --------------------------------------------- a LAN provider needs no permission
    search_config([{"kind": "searxng", "url": BASE_URL}], False)
    out = fb.tool_web_search({"query": "lan query"}, {})
    check("a LAN provider answers with egress off",
          "Stub SearxNG hit" in out and not out.startswith("BLOCKED"), out[:200])
    check("...and it was asked in the shape a SearxNG expects",
          any(c[0] == "GET" and c[2].get("format") == ["json"] and c[2].get("q") == ["lan query"]
              for c in _Stub.calls), _Stub.calls)

    search_config([{"kind": "searxng", "url": BASE_URL},
                   {"kind": "anysearch", "url": REMOTE}], False)
    fs = fb.tool_web_search({"query": "mixed"}, {})
    check("a LAN answer says the off-LAN entries were withheld",
          "Stub SearxNG hit" in fs and "withheld" in fs and "allow_cloud_egress" in fs, fs[:300])

    # ---------------------------------------------------- order, payloads and fallbacks
    search_config([{"kind": "anysearch", "url": BASE_URL + "/v1/search"},
                   {"kind": "searxng", "url": BASE_URL}], False)
    out = fb.tool_web_search({"query": "first wins"}, {})
    check("the first provider that answers wins",
          "Stub AnySearch hit" in out, out[:200])
    check("...and the call carried the query and max_results",
          _Stub.calls and _Stub.calls[0][2] == {"query": "first wins", "max_results": 5},
          _Stub.calls[:1])

    search_config([{"kind": "searxng", "url": "http://127.0.0.1:9"},
                   {"kind": "searxng", "url": BASE_URL}], False)
    out = fb.tool_web_search({"query": "fall through"}, {})
    check("a provider that cannot answer falls through to the next",
          "Stub SearxNG hit" in out, out[:200])

    # A LOCAL url on purpose: an off-LAN one is refused by the gate before the failure is
    # ever seen, so this would grade the gate instead of the fallback.
    search_config([{"kind": "searxng", "url": "http://127.0.0.1:9"}], False)
    out = fb.tool_web_search({"query": "all fail"}, {})
    check("when every provider fails the error names them",
          out.startswith("ERROR:") and "searxng" in out, out[:200])

    search_config([{"kind": "nope"}, {"kind": "searxng"}], False)
    out = fb.tool_web_search({"query": "typo"}, {})
    check("a typo'd providers list is named in the refusal",
          out.startswith("BLOCKED:") and "needs its own url" in out, out[:300])

    # ------------------------------------------------------------------ fetch_url's gate
    search_config([{"kind": "anysearch", "url": REMOTE}], False)
    out = fb.tool_fetch_url({"url": "https://example.invalid/page"}, {})
    check("fetch_url refuses an off-LAN url while egress is off",
          out.startswith("BLOCKED:"), out[:150])
    check("...and says a LAN url is still allowed", "on this LAN is always allowed" in out, out[:300])
    _Stub.calls.clear()
    out = fb.tool_fetch_url({"url": BASE_URL + "/page"}, {})
    check("...while a LAN url is fetched normally",
          not out.startswith("BLOCKED") and _Stub.calls != [], (out[:80], _Stub.calls))
    search_config([{"kind": "anysearch", "url": REMOTE}], True)
    out = fb.tool_fetch_url({"url": BASE_URL + "/page"}, {})
    check("and the flag does not break a LAN fetch", not out.startswith("BLOCKED"), out[:80])

    # ---------------------------------------------- a redirect stays under the same gate
    # A private hop is a confirm-tier action; this suite has no human, so it records the
    # operator's standing approval for the one address, exactly as an "always" answer does.
    fb.confirm_allow("always", subject="lan:127.0.0.1")
    search_config([{"kind": "anysearch", "url": REMOTE}], False)
    _Stub.calls.clear()
    out = fb.tool_fetch_url({"url": BASE_URL + "/goto-page"}, {})
    check("a LAN redirect is followed by hand, one hop at a time",
          "Stub SearxNG hit" in out and not out.startswith("BLOCKED"), out[:200])
    check("...with both hops really requested", ["/goto-page", "/page"] ==
          [c[1] for c in _Stub.calls if c[0] == "GET"], _Stub.calls)
    _Stub.calls.clear()
    out = fb.tool_fetch_url({"url": BASE_URL + "/goto-off"}, {})
    check("a LAN url that redirects off-LAN is refused before the second hop",
          out.startswith("BLOCKED:") and "no-such-host.invalid" in out, out[:300])
    check("...and the off-LAN hop was never requested",
          [c[1] for c in _Stub.calls if c[0] == "GET"] == ["/goto-off"], _Stub.calls)
    search_config([{"kind": "anysearch", "url": REMOTE}], True)
    _Stub.calls.clear()
    out = fb.tool_fetch_url({"url": BASE_URL + "/goto-page"}, {})
    check("the flag lets a redirect run as usual", "Stub SearxNG hit" in out, out[:120])
    fb.confirm_allow("clear")

    # ---------------------------------------- a local fetch goes direct, not via a proxy
    # With http_proxy set, requests sent even http://127.0.0.1/ through the proxy (measured
    # 2026-10-09): the "local" fetch left the box and nothing in the gate saw it. The proxy
    # stub here IS this suite's server, so what it receives would be the absolute-form
    # "GET http://127.0.0.1:PORT/page" instead of the path-only form a direct request has.
    search_config([{"kind": "anysearch", "url": REMOTE}], False)
    _Stub.calls.clear()
    _saved_proxy = {k: os.environ.get(k) for k in ("http_proxy", "no_proxy", "NO_PROXY")}
    os.environ["http_proxy"] = BASE_URL
    os.environ["no_proxy"] = ""
    os.environ.pop("NO_PROXY", None)
    try:
        out = fb.tool_fetch_url({"url": BASE_URL + "/page"}, {})
    finally:
        for _k, _v in _saved_proxy.items():
            if _v is None:
                os.environ.pop(_k, None)
            else:
                os.environ[_k] = _v
    _got = [c[1] for c in _Stub.calls if c[0] == "GET"]
    check("a local fetch ignores an environment proxy (it is reached directly)",
          "Stub SearxNG hit" in out and _got == ["/page"], (out[:80], _got))

    # ------------------------------------------------- a key in config.json is a copy
    (STAGE / "config.json").write_text(json.dumps(
        {"search": {"anysearch_api_key": "leftover-key"}}), encoding="utf-8")
    cfg, said = capturing(fb.load_config)
    check("a search key left in config.json is IGNORED, with a warning that names .env",
          "IGNORED" in said and "ANYSEARCH_API_KEY" in said, said[:300])
    check("...and the loaded config carries no such field",
          "anysearch_api_key" not in (cfg.get("search") or {}), cfg.get("search"))

    # ------------------------------------------- an entry's state: would it answer?
    # Every supported kind answers without a key (anysearch's anonymous tier; a searxng box),
    # so the only thing that makes an entry unable is the off-LAN consent.
    _anon = {"kind": "anysearch", "url": REMOTE, "label": "anysearch",
             "api_key_env": "ANYSEARCH_API_KEY"}
    check("anysearch with no key IS ready (the anonymous tier)",
          fb._search_entry_ready(_anon, True) is True
          and "anonymous" in fb._search_entry_state(_anon, True),
          fb._search_entry_state(_anon, True))
    check("a LAN provider is ready with egress off",
          fb._search_entry_ready({"kind": "searxng", "url": BASE_URL, "label": "x",
                                  "api_key_env": ""}, False) is True)
    check("an off-LAN provider is not ready with egress off",
          fb._search_entry_ready(_anon, False) is False
          and fb._search_entry_state(_anon, False) == "off-LAN, refused",
          fb._search_entry_state(_anon, False))

    # tavily was a built-in alongside anysearch; it is GONE as a kind and an adapter (its API
    # refused keyless calls, so it shipped as dead weight). A config that still names it is
    # accepted like any other url: the OPEN contract is a JSON POST, so a provider this file
    # has never heard of needs a url, not a code change.
    check("tavily is no longer a kind or an adapter",
          "tavily" not in fb._SEARCH_DEFAULT_URL
          and "tavily" not in fb._SEARCH_PROVIDERS_BY_KIND
          and "tavily" not in fb._SEARCH_DEFAULT_KEY_ENV,
          sorted(fb._SEARCH_PROVIDERS_BY_KIND))
    search_config([{"kind": "tavily", "url": REMOTE}], False)
    _chain, _problems = fb._search_providers()
    check("a config naming an unknown kind is accepted as a generic provider",
          _problems == [] and len(_chain) == 1 and _chain[0]["kind"] == "generic"
          and _chain[0]["label"] == "tavily", (_chain, _problems))
    search_config([{"kind": "nope"}], False)
    _chain, _problems = fb._search_providers()
    check("...while a kind with no url of its own is still a named problem",
          _chain == [] and _problems and "needs its own url" in _problems[0],
          (_chain, _problems))

    # The open contract itself: a POST of {query, max_results}, the key as Bearer, answered
    # with results - and a 405 retried as searxng's GET.
    _generic = {"kind": "generic", "url": BASE_URL + "/generic", "label": "custom",
                "api_key_env": ""}
    search_config([_generic], True)
    idx = len(_Stub.calls)
    out = fb.tool_web_search({"query": "open contract"}, {})
    shot = _Stub.calls[idx] if len(_Stub.calls) > idx else None
    check("a url alone is a JSON POST of {query, max_results}",
          shot and shot[0] == "POST" and shot[2] == {"query": "open contract",
                                                     "max_results": 5},
          shot)
    check("...and the answer's results list is read", "Stub AnySearch hit" in out, out[:200])
    os.environ["MY_PROVIDER_KEY"] = "sekret-bearer"
    try:
        _keyed = dict(_generic, api_key_env="MY_PROVIDER_KEY")
        search_config([_keyed], True)
        idx = len(_Stub.calls)
        out = fb.tool_web_search({"query": "keyed"}, {})
        shot = _Stub.calls[idx] if len(_Stub.calls) > idx else None
        check("...with its key as Authorization: Bearer",
              shot and shot[3] == "Bearer sekret-bearer", shot)
    finally:
        os.environ.pop("MY_PROVIDER_KEY", None)
    search_config([{"kind": "generic", "url": BASE_URL + "/post405", "label": "getonly"}],
                  True)
    idx = len(_Stub.calls)
    out = fb.tool_web_search({"query": "fallback"}, {})
    verbs = [c[0] for c in _Stub.calls[idx:]]
    check("a 405 on the POST retries as GET ?q=&format=json (the searxng shape)",
          verbs[:2] == ["POST", "GET"] and "Stub SearxNG hit" in out, (verbs, out[:200]))

    # The BLOCKED line is what the MODEL relays, so it must name doors the operator can
    # actually type - "web search is disabled" and nothing else is not an answer.
    search_config([{"kind": "anysearch", "url": REMOTE}], False)
    out = fb.tool_web_search({"query": "doors"}, {})
    check("the refusal names the allow door by its verb",
          "tinycmdr search allow true" in out, out[:400])
    check("...and the add-your-own door",
          "tinycmdr search add <url>" in out, out[:400])

    # ------------------------------------------- building an entry: the key's home is .env
    envp = STAGE / ".env"
    envp.unlink(missing_ok=True)
    entry, err = fb._search_entry_build("brave", REMOTE, "my-brave", "", "")
    check("a kind the file never heard of is kept as its name (the generic POST calls it)",
          err == "" and entry == {"kind": "brave", "url": REMOTE, "label": "my-brave"},
          (entry, err))
    entry, err = fb._search_entry_build("", BASE_URL + "/", "", "", "")
    check("no kind at all means generic, and the label defaults to the url's host",
          err == "" and entry["kind"] == "generic"
          and entry["label"] == BASE_URL.split("//", 1)[1], entry)
    _bad, _berr = fb._search_entry_build("bad kind!", BASE_URL, "", "", "")
    check("a kind with junk in it is refused, with the shape spelled out",
          _bad is None and "short name" in _berr, _berr)
    entry, err = fb._search_entry_build("searxng", BASE_URL + "/", "mybox", "", "")
    check("a searxng entry needs no key and its url is trimmed",
          err == "" and entry == {"kind": "searxng", "url": BASE_URL, "label": "mybox"},
          entry)
    entry2, err2 = fb._search_entry_build("anysearch", REMOTE, "", "", "sekret-key")
    check("a typed key lands in .env under a GENERATED name, and only NAMED in the entry",
          err2 == "" and entry2["api_key_env"] == "TINYCMDR_SEARCH1_API_KEY"
          and "sekret-key" not in json.dumps(entry2)
          and "TINYCMDR_SEARCH1_API_KEY=sekret-key" in envp.read_text(encoding="utf-8"),
          (entry2, envp.read_text(encoding="utf-8")[-120:] if envp.exists() else ""))
    entry3, _err3 = fb._search_entry_build("anysearch", REMOTE, "", "", "second-key")
    check("...and a second keyed provider gets its own name",
          entry3["api_key_env"] == "TINYCMDR_SEARCH2_API_KEY", entry3)

    # ------------------------------------------------------------------ the .env doors
    os.environ["TINYCMDR_SEARCH_PROVIDERS"] = '[{"kind": "searxng", "url": "http://127.0.0.1:9"}]'
    os.environ["TINYCMDR_SEARCH_EGRESS"] = "yes"
    cfg, said = capturing(fb.load_config)
    check("TINYCMDR_SEARCH_PROVIDERS lands typed, not as a string",
          (cfg["search"]["providers"][0].get("kind") == "searxng"), cfg["search"]["providers"])
    check("TINYCMDR_SEARCH_EGRESS accepts yes/on/true", cfg["search"]["allow_cloud_egress"] is True)

    os.environ["TINYCMDR_SEARCH_EGRESS"] = "banana"
    cfg, said = capturing(fb.load_config)
    check("a typo in the egress value is refused, not read as False",
          cfg["search"]["allow_cloud_egress"] is fb.DEFAULT_CONFIG["search"]["allow_cloud_egress"]
          and "could not be parsed" in said, said[:200])
    for _n in ("TINYCMDR_SEARCH_PROVIDERS", "TINYCMDR_SEARCH_EGRESS"):
        os.environ.pop(_n, None)

    # ------------------------------------------------------------- the doors on top
    import contextlib
    import io


    def _verb(*args):
        """Run the real `config` verb against the stage's config.json, quietly."""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = fb._verb_config(list(args))
        return rc, buf.getvalue()


    rc, said = _verb("set", "search.providers", '[{"kind": "searxng", "url": "http://127.0.0.1:9"}]')
    check("config set search.providers accepts a chain (the post-install door)",
          rc == 0 and "searxng" in said, (rc, said[:120]))
    rc, said = _verb("get", "search.providers")
    check("...and reads it back", rc == 0 and "searxng" in said, (rc, said[:120]))
    rc, said = _verb("set", "search.anysearch_api_key", "secret")
    check("config set refuses a provider KEY and points at .env",
          rc == 2 and "token set" in said, (rc, said[:160]))
    rc, said = _verb("set", "agent.max_steps", "7")
    check("...while an ordinary setting is still accepted", rc == 0, (rc, said[:120]))

    # --------------------------- A-2026-10-08-146: an HTTP error is not an empty result
    search_config([{"kind": "searxng", "url": BASE_URL + "/fail"},
                   {"kind": "searxng", "url": BASE_URL}], False)
    out = fb.tool_web_search({"query": "error falls through"}, {})
    check("a provider's HTTP error falls through to the next provider",
          "Stub SearxNG hit" in out, out[:200])
    search_config([{"kind": "searxng", "url": BASE_URL + "/empty"},
                   {"kind": "searxng", "url": BASE_URL}], False)
    out = fb.tool_web_search({"query": "empty falls through"}, {})
    check("...and an empty result set does too (another index may hold the query)",
          "Stub SearxNG hit" in out, out[:200])
    search_config([{"kind": "searxng", "url": BASE_URL + "/fail"}], False)
    out = fb.tool_web_search({"query": "the only one fails"}, {})
    check("the failure is NAMED, never answered as 'No results'",
          out.startswith("ERROR:") and "500" in out, out[:200])

    # ---------------------- A-2026-10-08-150: a byte cut inside a <script> is not page text
    _script_page, _script_meta = fb._fetch_page(BASE_URL + "/bigscript", 1000)
    check("a cut landing inside an inline <script> does not return the script source",
          "JS_SOURCE_MARKER" not in _script_page, _script_page[:200])
    check("...and the text before the block is kept",
          "HELLO PAGE" in _script_page, _script_page[:120])

    _srv.shutdown()
    print()
    if FAILURES:
        print("%d check(s) failed: %s" % (len(FAILURES), ", ".join(FAILURES)))
        sys.exit(1)
    print("web search: the configured chain, and the consent that gates it")


def _suite_test_search_steering():
    """Multi-query web_search, search.mode posture/nudges/gates, and /websearch chat toggle."""
    import contextlib
    import importlib.util
    import io
    import json
    import os
    import shutil
    import sys
    import tempfile
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from pathlib import Path

    BASE = Path(__file__).resolve().parent.parent
    SRC = BASE / os.environ.get("TINYCMDR_SRC", "tinycmdr.py")
    STAGE = Path(tempfile.gettempdir()) / "tinycmdr-test-stage-search-steering"
    if STAGE.exists():
        shutil.rmtree(STAGE, ignore_errors=True)
    STAGE.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SRC, STAGE / "tinycmdr.py")
    shutil.copy2(Path(__file__).resolve().parent / "fixture-config.json",
                 STAGE / "config.json")
    spec = importlib.util.spec_from_file_location("tinycmdr_search_steering",
                                                  STAGE / "tinycmdr.py")
    fb = importlib.util.module_from_spec(spec)
    sys.modules["tinycmdr_search_steering"] = fb
    spec.loader.exec_module(fb)

    FAILURES = []

    def check(name, cond, detail=""):
        if cond:
            print("ok   %s" % name)
        else:
            FAILURES.append(name)
            print("FAIL %s: %s" % (name, detail))

    class _MultiStub(BaseHTTPRequestHandler):
        queries = []

        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(n) or b"{}")
            q = str(payload.get("query") or "")
            _MultiStub.queries.append(q)
            if "fail-now" in q:
                body = json.dumps({"code": 1, "message": "upstream boom"}).encode("utf-8")
                self.send_response(500)
            else:
                # Deliberately return one shared URL + one query-specific URL to test dedupe.
                body = json.dumps({
                    "code": 0, "message": "success",
                    "data": {"results": [
                        {"title": "Shared hit", "url": "https://example.invalid/shared",
                         "snippet": "shared snippet"},
                        {"title": "Hit for " + q,
                         "url": "https://example.invalid/" + q.replace(" ", "-"),
                         "snippet": "detail for " + q},
                    ]},
                }).encode("utf-8")
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), _MultiStub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_url = "http://127.0.0.1:%d/v1/search" % srv.server_address[1]
    fb.CONFIG["search"]["providers"] = [
        {"kind": "anysearch", "url": base_url, "api_key_env": "", "label": "stub"}]
    fb.CONFIG["search"]["allow_cloud_egress"] = True
    fb.CONFIG["search"]["max_results"] = 5
    fb.CONFIG["search"]["mode"] = "proactive"

    try:
        # ---- 1. multi-query concurrent web_search + dedupe + cap --------------------
        _MultiStub.queries.clear()
        out = fb.tool_web_search(
            {"query": ["q alpha", "q beta", "q alpha", "q gamma", "q delta", "q eps", "q extra"]},
            {"session_key": "mq-1"})
        check("multi-query caps at 5 unique queries",
              len(_MultiStub.queries) == 5, _MultiStub.queries)
        check("multi-query returns headings for each query in order",
              out.index("=== Query: q alpha ===") < out.index("=== Query: q beta ==="),
              out[:300])
        check("multi-query deduplicates identical URLs across queries",
              out.count("https://example.invalid/shared") == 1, out)
        check("multi-query records web_searches on run_state",
              (fb.run_state("mq-1") or {}).get("web_searches", 0) >= 1,
              fb.run_state("mq-1"))

        _MultiStub.queries.clear()
        out_json = fb.tool_web_search({"query": '["j one", "j two"]'}, {"session_key": "mq-2"})
        check("JSON-encoded list string is accepted as multi-query",
              len(_MultiStub.queries) == 2 and "=== Query: j one ===" in out_json,
              (_MultiStub.queries, out_json[:200]))

        # ---- 2. system prompt posture tracks search.mode ----------------------------
        fb.CONFIG["search"]["mode"] = "proactive"
        sp_pro = fb.build_system_prompt()
        fb.CONFIG["search"]["mode"] = "strict"
        sp_strict = fb.build_system_prompt()
        fb.CONFIG["search"]["mode"] = "manual"
        sp_man = fb.build_system_prompt()
        fb.CONFIG["search"]["mode"] = "off"
        sp_off = fb.build_system_prompt()
        check("proactive mode puts search-first guidance in system prompt",
              "Use `web_search` freely and early" in sp_pro, sp_pro[:400])
        check("strict mode puts research-first guidance in system prompt",
              "Research first: call `web_search`" in sp_strict, sp_strict[:400])
        check("manual mode omits proactive search guidance from system prompt",
              "Use `web_search` freely" not in sp_man
              and "Research first:" not in sp_man
              and "Web search is OFF" not in sp_man, sp_man[:400])
        check("off mode explicitly disables web search in system prompt",
              "Web search is OFF" in sp_off
              and "Use `web_search` freely" not in sp_off, sp_off[:400])

        # ---- 3. mid-run nudges (failure + edit drift + cooldown + off) --------------
        fb.CONFIG["search"]["mode"] = "proactive"
        fb.run_start_marks("nudge-s1")
        n_fail = fb._search_mid_run_nudge("nudge-s1", calls=1, had_failure=True)
        check("proactive mode emits failure-driven search nudge",
              "web_search" in n_fail and "failed" in n_fail, n_fail)
        n_cool = fb._search_mid_run_nudge("nudge-s1", calls=2, had_failure=True)
        check("search nudge respects cooldown so it does not spam", n_cool == "", n_cool)

        fb.run_start_marks("nudge-s2")
        st2 = fb.run_state("nudge-s2")
        st2["code_mutations_since_search"] = 3
        n_drift = fb._search_mid_run_nudge("nudge-s2", calls=5, had_failure=False)
        check("proactive mode emits edit-drift nudge after 3 unresearched edits",
              "implementation edits" in n_drift and "web_search" in n_drift, n_drift)

        fb.CONFIG["search"]["mode"] = "off"
        fb.run_start_marks("nudge-off")
        check("off mode suppresses mid-run nudges",
              fb._search_mid_run_nudge("nudge-off", calls=5, had_failure=True) == "")

        # ---- 4. strict mode pre-mutation gate ---------------------------------------
        fb.CONFIG["search"]["mode"] = "strict"
        fb.run_start_marks("strict-mut")
        ctx_m = {"session_key": "strict-mut"}
        check("strict gate allows read-only tools before web_search",
              fb.search_first_refusal("read_file", {"path": "x.py"}, ctx_m) == "")
        ref = fb.search_first_refusal("write_file", {"path": "x.py", "content": "hi"}, ctx_m)
        check("strict gate refuses first mutation before web_search",
              ref.startswith("REFUSED (search-first gate):") and "web_search" in ref, ref)
        fb.tool_web_search({"query": "docs check"}, ctx_m)
        check("strict gate lifts once web_search runs",
              fb.search_first_refusal("write_file", {"path": "x.py", "content": "hi"}, ctx_m) == "")

        # Outage safety valve: a failed web_search still lifts the gate so edits are not deadlocked.
        fb.run_start_marks("strict-outage")
        ctx_o = {"session_key": "strict-outage"}
        err_out = fb.tool_web_search({"query": "fail-now"}, ctx_o)
        check("outage search returns ERROR", err_out.startswith("ERROR:"), err_out)
        check("failed web_search attempt still lifts strict gate (no deadlock)",
              fb.search_first_refusal("write_file", {"path": "x.py", "content": "hi"}, ctx_o) == "")

        # ---- 5. strict mode pre-answer gate (end-to-end scripted Agent.run) ---------
        fb.CONFIG["search"]["mode"] = "strict"
        check("trivial ack is not challenged by strict pre-answer gate",
              fb._search_gate_needed("ga-triv", "thanks!", 0, {}) is False)
        check("substantive memory-only answer is challenged",
              fb._search_gate_needed("ga-real", "What is the best Python HTTP library?", 0, {}) is True)

        class _FakeResp:
            def __init__(self, data):
                self._data = data
                self.status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return self._data

        seen_payloads = []
        scripts = [
            {"choices": [{"message": {"role": "assistant", "content": "Use requests from memory."},
                          "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
            {"choices": [{"message": {
                "role": "assistant", "content": "",
                "tool_calls": [{"id": "c_ws", "type": "function",
                                "function": {"name": "web_search",
                                             "arguments": json.dumps({"query": ["python http client 2026"]})}}]},
                "finish_reason": "tool_calls"}],
             "usage": {"prompt_tokens": 20, "completion_tokens": 5}},
            {"choices": [{"message": {"role": "assistant", "content": "Checked docs: use httpx."},
                          "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 30, "completion_tokens": 6}},
        ]
        saved_pw_mod = fb._post_watchdog
        saved_stream = fb.CONFIG["llm"].get("stream")
        fb.CONFIG["llm"]["stream"] = False
        try:
            def _fake_post(url, headers, payload, timeout, grace, cancel_event=None, stream=False):
                idx = len(seen_payloads)
                seen_payloads.append(json.loads(json.dumps(payload)))
                return _FakeResp(scripts[min(idx, len(scripts) - 1)])

            fb._post_watchdog = _fake_post
            ans = fb.AGENT.run("strict-e2e", "What is the latest best Python HTTP library?")
            check("strict pre-answer gate challenges once and delivers verified answer",
                  "Checked docs: use httpx." in ans and len(seen_payloads) == 3,
                  (ans, len(seen_payloads)))
            check("the challenge turn named search-first gate",
                  any("search-first gate" in str(m.get("content") or "")
                      for m in seen_payloads[1]["messages"]),
                  seen_payloads[1]["messages"][-2:])
        finally:
            fb._post_watchdog = saved_pw_mod
            fb.CONFIG["llm"]["stream"] = saved_stream

        # ---- 6. /websearch chat toggle + hard block + Mattermost dispatch + CLI ----
        fb.CONFIG["search"]["mode"] = "proactive"
        r_off = fb.websearch_command("mm-chan1", "off")
        check("/websearch off sets per-session override to off",
              "OFF" in r_off and fb._search_mode("mm-chan1") == "off", r_off)
        check("other sessions keep config default",
              fb._search_mode("mm-chan2") == "proactive", fb._search_mode("mm-chan2"))
        check("off override tells that session web search is OFF in prompt",
              "Web search is OFF" in fb.build_system_prompt(session_key="mm-chan1"))
        _MultiStub.queries.clear()
        blk_off = fb.tool_web_search({"query": "should not leave"}, {"session_key": "mm-chan1"})
        check("/websearch off hard-blocks tool_web_search with zero HTTP calls",
              blk_off.startswith("BLOCKED:") and _MultiStub.queries == [],
              (blk_off[:140], _MultiStub.queries))
        ok_other = fb.tool_web_search({"query": "other session ok"}, {"session_key": "mm-chan2"})
        check("other sessions can still search while mm-chan1 is off",
              not ok_other.startswith("BLOCKED:") and len(_MultiStub.queries) == 1,
              (ok_other[:120], _MultiStub.queries))
        r_man = fb.websearch_command("mm-chan1", "manual")
        check("/websearch manual disables steering while allowing manual web_search",
              "MANUAL" in r_man and fb._search_mode("mm-chan1") == "manual", r_man)
        _MultiStub.queries.clear()
        ok_man = fb.tool_web_search({"query": "manual ok"}, {"session_key": "mm-chan1"})
        check("manual mode allows tool_web_search to execute",
              not ok_man.startswith("BLOCKED:") and len(_MultiStub.queries) == 1,
              (ok_man[:120], _MultiStub.queries))
        r_strict = fb.websearch_command("mm-chan1", "strict")
        check("/websearch strict activates strict mode for that session",
              "STRICT" in r_strict and fb._search_mode("mm-chan1") == "strict", r_strict)
        r_on = fb.websearch_command("mm-chan1", "on")
        check("/websearch on re-enables proactive mode",
              "ON" in r_on and fb._search_mode("mm-chan1") == "proactive", r_on)
        r_def = fb.websearch_command("mm-chan1", "default")
        check("/websearch default clears per-session override",
              "config default" in r_def and "mm-chan1" not in fb.AGENT.search_mode_overrides, r_def)

        # Mattermost lane handles both `/websearch off` and `/tinycmdr websearch on` directly.
        posted = []
        mm = object.__new__(fb.MattermostDispatcher)
        mm._post = lambda cid, root, body: posted.append(body)
        mm._handle("chan42", "u1", "/websearch off", "m1", "m1", True)
        check("Mattermost /websearch off toggles session off and replies",
              fb._search_mode("mm-chan42") == "off" and posted and "OFF" in posted[-1],
              (fb._search_mode("mm-chan42"), posted[-1:] if posted else []))
        mm._handle("chan42", "u1", "/tinycmdr websearch on", "m2", "m2", True)
        check("Mattermost /tinycmdr websearch on toggles session back on",
              fb._search_mode("mm-chan42") == "proactive" and "ON" in posted[-1],
              (fb._search_mode("mm-chan42"), posted[-1:] if posted else []))

        # CLI `search mode` + env var + config validation
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = fb._verb_search(["mode", "strict"])
        check("CLI `search mode strict` writes config.json and reloads live",
              rc == 0 and fb._search_mode() == "strict"
              and json.loads((STAGE / "config.json").read_text(encoding="utf-8"))["search"]["mode"] == "strict",
              (rc, buf.getvalue()))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc_bad = fb._verb_config(["set", "search.mode", "banana"])
        check("config set rejects invalid search.mode values",
              rc_bad == 2 and "off, manual, proactive, strict" in buf.getvalue(),
              (rc_bad, buf.getvalue()))
        os.environ["TINYCMDR_SEARCH_MODE"] = "off"
        try:
            loaded = fb.load_config()
            check("TINYCMDR_SEARCH_MODE overrides search.mode",
                  loaded["search"]["mode"] == "off", loaded["search"])
        finally:
            os.environ.pop("TINYCMDR_SEARCH_MODE", None)
    finally:
        srv.shutdown()

    print()
    if FAILURES:
        print("%d check(s) failed: %s" % (len(FAILURES), ", ".join(FAILURES)))
        sys.exit(1)
    print("all search-steering checks passed")


def main():
    rc = 0
    for name, fn in (
        ("test_search_scope", _suite_test_search_scope),
        ("test_search_providers", _suite_test_search_providers),
        ("test_search_steering", _suite_test_search_steering),
    ):
        rc |= _run(name, fn)
    return 1 if rc else 0


if __name__ == "__main__":
    sys.exit(main())
