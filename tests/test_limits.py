"""Concurrency limits: the endpoint's own number is the harness's, and one door enforces it.

Measured 2026-12-12: a 2-slot llama.cpp lane reported 2 active + 9 queued requests from one
install. Only delegated children were gated; every chat turn, scheduled job and retry
opened its own connection, the server did the queueing, and a 45-minute generation outlived
the harness's own 20-minute request timeout, so abandoned calls were retried on top.

What this suite guards:

  1. DETECTION is the default. A self-hosted endpoint is asked what it serves - llama.cpp
     /props total_slots, SGLang /get_server_info max_running_requests, TGI /info
     max_concurrent_requests, older llama.cpp /slots - and that answer is the width. It is
     re-read every minute, so a server restarted with a different --parallel is obeyed.
     A hosted endpoint is never probed; llm.cloud_slots is its declared width.
  2. ONE GATE. The number is enforced by a process-wide gate every model request passes
     through, and a second gate bounds sub-agent runs. A caller over the wait bound fails
     with a sentence naming `/limits`, instead of sitting until its transport timeout and
     being retried - the retry that grows a server-side queue.
  3. A CHILD IS CAPPED. `agent.subagent_output_cap` bounds one child's output, including
     the cut-off-mid-think escalation; the main conversation keeps the box's ceiling.
  4. THE LEVER IS IN CHAT. `/limits` shows the numbers, where each came from and what is
     running; a number pins one, `auto` gives it back to the endpoint, and the change
     applies to the next request without a restart.

    python tests/test_limits.py
"""
import json
import sys
import tempfile
import threading
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
TESTS = BASE / "tests"
sys.path.insert(0, str(TESTS))

import run_scenario  # noqa: E402

FAILS = []


def check(cond, what, detail=""):
    if not cond:
        FAILS.append(what)
        print(f"FAIL {what}: {detail}")
    else:
        print(f"ok   {what}")


def main():
    workdir = Path(tempfile.mkdtemp(prefix="fblimits-"))
    try:
        run_scenario.stage_install(workdir, 24000)
        fb = run_scenario.load(workdir)
        url = "http://127.0.0.1:8081/v1"
        real_props, real_local = fb._llama_props, fb._is_local_url
        real_meta, real_ttl = fb._metadata_json, fb._SLOTS_TTL
        fb._is_local_url = lambda u: True
        fb._SLOTS_CACHE.clear()

        # ---------------------------------------------------------- what the box serves
        fb._llama_props = lambda u: {"default_generation_settings": {"n_ctx": 4096},
                                     "total_slots": 3}
        fb._metadata_json = lambda u, timeout=3.0: None
        fb._SLOTS_CACHE.clear()
        slots, source, pinned = fb.endpoint_capacity(url)
        check(slots == 3, "llama.cpp's /props total_slots is the width", (slots, source))
        check("total_slots" in source and not pinned,
              "it is read, not pinned, and the source is named", source)
        check(fb.endpoint_slots(url) == 3, "endpoint_slots returns the same number")

        fb._llama_props = lambda u: None
        fb._metadata_json = (
            lambda u, timeout=3.0:
            {"max_running_requests": 4} if u.endswith("/get_server_info") else None)
        fb._SLOTS_CACHE.clear()
        slots, source, _ = fb.endpoint_capacity(url)
        check(slots == 4 and "SGLang" in source,
              "SGLang's max_running_requests is read", (slots, source))

        fb._metadata_json = (
            lambda u, timeout=3.0:
            {"max_concurrent_requests": 6} if u.endswith("/info") else None)
        fb._SLOTS_CACHE.clear()
        slots, source, _ = fb.endpoint_capacity(url)
        check(slots == 6 and "TGI" in source,
              "TGI's max_concurrent_requests is read", (slots, source))

        fb._metadata_json = (
            lambda u, timeout=3.0:
            [{"id": 0}, {"id": 1}] if u.endswith("/slots") else None)
        fb._SLOTS_CACHE.clear()
        slots, source, _ = fb.endpoint_capacity(url)
        check(slots == 2 and "/slots" in source,
              "an older llama.cpp build's /slots array is read", (slots, source))

        fb._metadata_json = lambda u, timeout=3.0: None
        fb._SLOTS_CACHE.clear()
        check(fb.endpoint_slots(url) == 0,
              "an endpoint that says nothing returns 0, never a guess")

        # The answer is not frozen at process start: a server restarted with a different
        # --parallel is obeyed within the TTL (0 here, the shortest possible).
        fb._llama_props = lambda u: {"default_generation_settings": {}, "total_slots": 2}
        fb._SLOTS_CACHE.clear()
        check(fb.endpoint_slots(url) == 2, "the first answer is cached and used")
        fb._SLOTS_TTL = 0
        fb._llama_props = lambda u: {"default_generation_settings": {}, "total_slots": 5}
        check(fb.endpoint_slots(url) == 5,
              "a restarted server's new slot count is re-read")
        fb._SLOTS_TTL = real_ttl

        # A hosted endpoint is DECLARED, never probed: an off-LAN metadata GET is not
        # something this harness does.
        probed = []
        fb._is_local_url = lambda u: False
        fb._llama_props = lambda u: probed.append(u) or {"total_slots": 9}
        fb.CONFIG["llm"]["cloud_slots"] = 8
        slots, source, pinned = fb.endpoint_capacity("https://api.example.com/v1")
        check(slots == 8 and "cloud_slots" in source and not probed,
              "an off-LAN endpoint is its declared width, never probed",
              (slots, source, probed))

        # ------------------------------- the pin, and what the widths actually enforce
        fb._is_local_url = lambda u: True
        fb._llama_props = lambda u: {"default_generation_settings": {}, "total_slots": 4}
        fb._metadata_json = lambda u, timeout=3.0: None
        fb._SLOTS_CACHE.clear()
        fb.CONFIG["llm"]["max_parallel"] = 2
        check(fb.request_limit(url) == 2, "llm.max_parallel pins the request width")
        fb.CONFIG["llm"]["max_parallel"] = 0
        check(fb.request_limit(url) == 4,
              "0 follows the endpoint's own answer")
        fb.CONFIG["agent"]["max_subagents"] = 1
        check(fb.subagent_limit(url) == 1, "agent.max_subagents pins the child width")
        fb.CONFIG["agent"]["max_subagents"] = 0
        check(fb.subagent_limit(url) == 4, "0 follows the request width")

        fb.CONFIG["llm"]["max_tokens_ceiling"] = 65536
        fb.CONFIG["agent"]["subagent_output_cap"] = 8192
        check(fb.max_output_ceiling("sub-1-1") == 8192,
              "a child's escalation is capped at agent.subagent_output_cap")
        check(fb.max_output_ceiling("mm-chan") == 65536,
              "...while the conversation keeps the box's ceiling")
        fb.CONFIG["agent"]["subagent_output_cap"] = 0
        check(fb.max_output_ceiling("sub-1-1") == 65536,
              "0 gives a child the box's ceiling (the old behaviour)")

        # ------------------------------------------------------------- one gate, tested
        fb._REQUEST_GATES.clear()
        fb._llama_props = lambda u: {"default_generation_settings": {}, "total_slots": 2}
        fb._SLOTS_CACHE.clear()
        fb.CONFIG["llm"]["max_parallel"] = 0
        fb.CONFIG["llm"]["max_queue"] = 8
        live = {"now": 0, "max": 0}
        lock = threading.Lock()
        start = threading.Barrier(4)
        errs = []

        def worker():
            start.wait()
            try:
                with fb.model_request_slot(url):
                    with lock:
                        live["now"] += 1
                        live["max"] = max(live["max"], live["now"])
                    time.sleep(0.15)
                    with lock:
                        live["now"] -= 1
            except Exception as e:                             # noqa: BLE001
                errs.append(repr(e))

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        check(not errs, "four racing requests all complete", errs)
        check(not [t for t in threads if t.is_alive()], "none of them is stuck")
        check(live["max"] == 2,
              "four requests against a two-request endpoint run two at a time",
              live["max"])
        snap = next((s for s in fb.gate_snapshots()
                     if s["what"].startswith("a model")), None)
        check(snap is not None and snap["served"] == 4 and snap["peak"] == 2,
              "the gate counts what it served and the peak it reached",
              snap)

        # The width is read on every acquire: a pin applies to the next request, no
        # restart and no new gate.
        fb.CONFIG["llm"]["max_parallel"] = 1
        live = {"now": 0, "max": 0}
        start = threading.Barrier(2)

        def worker_one():
            start.wait()
            with fb.model_request_slot(url):
                with lock:
                    live["now"] += 1
                    live["max"] = max(live["max"], live["now"])
                time.sleep(0.05)
                with lock:
                    live["now"] -= 1

        threads = [threading.Thread(target=worker_one, daemon=True) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        check(live["max"] == 1, "a pin to 1 bites the next two requests", live["max"])
        fb.CONFIG["llm"]["max_parallel"] = 0

        # A full wait list fails fast and names the door, instead of queueing at the
        # server until its own timeout and being retried.
        fb.CONFIG["llm"]["max_parallel"] = 1
        fb.CONFIG["llm"]["max_queue"] = 1
        gate = fb._gate_for(fb._REQUEST_GATES, "http://127.0.0.1:8081",
                            "a model request")
        gate.acquire(lambda: 1, lambda: 1)
        got = []

        def over_cap():
            try:
                with fb.model_request_slot(url):
                    got.append("got")
            except Exception as e:                             # noqa: BLE001
                got.append(e)

        t = threading.Thread(target=over_cap, daemon=True)
        t.start()
        deadline = time.time() + 3
        while time.time() < deadline and gate.snapshot()["waiting"] < 1:
            time.sleep(0.01)
        try:
            gate.acquire(lambda: 1, lambda: 1)
            refused = ""
        except fb.InfraError as e:
            refused = str(e)
        check("/limits" in refused,
              "a request over the wait bound fails with the lever named", refused)
        gate.release()
        t.join(timeout=5)
        check(got == ["got"], "the waiter that was inside the bound still got its slot", got)
        check(gate.snapshot()["refused"] == 1, "...and the refusal is counted",
              gate.snapshot())
        fb.CONFIG["llm"]["max_parallel"] = 0
        fb.CONFIG["llm"]["max_queue"] = 8

        ev = threading.Event()
        ev.set()
        waiting_gate = fb._SlotGate("http://127.0.0.1:8081", "a model request")
        waiting_gate.acquire(lambda: 1, lambda: 8)
        try:
            waiting_gate.acquire(lambda: 1, lambda: 8, cancel_event=ev)
            stopped = False
        except fb.OperatorStop:
            stopped = True
        check(stopped, "a stop flag breaks a queued request out instead of waiting")
        waiting_gate.release()

        # ------------------------------------------------------------------ the lever
        fb._llama_props = lambda u: {"default_generation_settings": {}, "total_slots": 4}
        fb._SLOTS_CACHE.clear()
        text = fb._limits_reply("")
        check("Concurrency on" in text, "`limits` prints the concurrency block", text[:120])
        check("auto" in text, "...and says the width is automatic", text[:400])
        check("requests   4" in text or "requests  4" in text,
              "...with the endpoint's own number", text[:400])

        code = fb._verb_limits(["requests", "1"])
        check(code == 0, "`limits requests 1` succeeds", code)
        check(fb.request_limit(url) == 1, "...and the next request obeys it")
        saved = json.loads((workdir / "config.json").read_text(encoding="utf-8"))
        check(saved["llm"].get("max_parallel") == 1,
              "...and it survives a reload, because it is in config.json",
              saved["llm"].get("max_parallel"))
        check("pinned" in fb._limits_reply(""),
              "the block now says the width is pinned")

        code = fb._verb_limits(["requests", "auto"])
        check(code == 0, "`limits requests auto` succeeds", code)
        check(fb.request_limit(url) == 4, "...and follows the endpoint again")
        saved = json.loads((workdir / "config.json").read_text(encoding="utf-8"))
        check("max_parallel" not in saved["llm"],
              "...by removing the override rather than storing a stale number")

        code = fb._verb_limits(["tokens", "8192"])
        check(code == 0 and fb.max_output_ceiling("sub-1-1") == 8192,
              "`limits tokens 8192` caps a child's output", code)
        code = fb._verb_limits(["ceiling", "32768"])
        check(code == 0 and fb.max_output_ceiling("mm-1") == 32768
              and fb.max_output_ceiling("sub-1-1") == 8192,
              "`limits ceiling` caps the cut-off retry, and a child stays under it",
              (code, fb.max_output_ceiling("mm-1"), fb.max_output_ceiling("sub-1-1")))
        fb._verb_limits(["tokens", "auto"])
        fb._verb_limits(["ceiling", "auto"])
        code = fb._verb_limits(["subagents", "1"])
        check(code == 0 and fb.subagent_limit(url) == 1,
              "`limits subagents 1` caps child runs", code)
        fb._verb_limits(["subagents", "auto"])
        fb._verb_limits(["queue", "2"])
        check(fb.wait_list_limit() == 2, "`limits queue 2` caps the wait list")
        fb._verb_limits(["reset"])
        check(fb.wait_list_limit() == 8 and fb.request_limit(url) == 4
              and fb.subagent_limit(url) == 4,
              "`limits reset` returns every lever to the shipped answer")

        check(fb._verb_limits(["requests", "banana"]) == 2,
              "a non-number is refused, not stored")
        check(fb._verb_limits(["nonsense"]) == 2, "an unknown lever is refused")
        check(fb._verb_limits(["requests", "-1"]) == 2, "a negative width is refused")

        kind, reply = fb._web_command("/limits", "web-1")
        check(kind == "reply" and "Concurrency on" in reply,
              "the page answers /limits", (kind, reply[:80]))

        st = fb.status_text("mm-1")
        check("concurrency:" in st, "/status carries the concurrency line", st[-300:])

        # A display read must never wait on the endpoint. Four metadata routes against a
        # dead box measured 8.1s on a Windows runner, and a chat command that had not
        # answered looked like a hung bot; /limits and /status read the cached answer and
        # refresh it behind the scenes.
        fb._SLOTS_CACHE.clear()
        real_probe = fb._probe_slots
        fb._probe_slots = lambda base: (time.sleep(4), (3, "slow test probe"))[1]
        try:
            t0 = time.time()
            block = fb.limits_text()
            took = time.time() - t0
        finally:
            fb._probe_slots = real_probe
        check(took < 1.0,
              "/limits answers at once instead of waiting on a metadata GET",
              "%.1fs" % took)
        check("asking the endpoint" in block or "Concurrency on" in block,
              "...and says the endpoint has not answered yet", block[:200])

        # A stop that arrived before a child started must return at once, ahead of the
        # gate and its probe - not queue for a slot first.
        ev = threading.Event()
        ev.set()
        t0 = time.time()
        out = fb.tool_delegate_task(
            {"task": "Say the word ok."},
            {"depth": 0, "cancel_event": ev, "session_key": "mm-stop", "report": {}})
        took = time.time() - t0
        check("Stopped" in out and took < 2.0,
              "a child stopped before it starts returns at once, ahead of the gate",
              (out[:60], round(took, 2)))

        if FAILS:
            print("\n%d FAILED: %s" % (len(FAILS), ", ".join(FAILS)))
            return 1
        print("\nall concurrency-limit checks passed")
        return 0
    finally:
        import shutil
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
