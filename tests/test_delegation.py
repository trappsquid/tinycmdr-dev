"""Delegation: a child prompt, a shared context block, a per-child budget and its cost.

A child inherited the FULL main prompt - the Mattermost framing, "narrate as you go",
ask_user, and an instruction to delegate that its own depth check refuses - and had no
wall-clock of its own (one hung child held a thread for the parent's whole 75 minutes). A
batch had no way to share one Goal/Contract block, so N children each restated the same
interfaces: context is shared, each task is self-contained, the child's prompt is
purpose-built, and a settled child always returns the same typed shape plus what it cost.

    python tests/test_delegation.py
"""
import json
import shutil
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


CONTRACT_ANSWER = (
    "did the thing\n\n```result\n"
    '{"status": "ok", "summary": "did it", "evidence": ["e"], '
    '"blockers": [], "followups": []}\n```\n')


def main():
    workdir = Path(tempfile.mkdtemp(prefix="fbdelegate-"))
    try:
        run_scenario.stage_install(workdir, 24000)
        fb = run_scenario.load(workdir)
        # The hidden-name inventory and the custom shelf only exist while tool
        # disclosure is on; it ships off since 2026-12-07 and this suite grades the
        # prompt shape of the disclosing build (the default is pinned in
        # tests/test_safety_surface.py).
        fb.CONFIG["agent"]["tool_disclosure"] = True
        A = fb.AGENT
        real_run = A.run

        # ---- the child prompt: same rules, minus what a child cannot do
        main_prompt = fb.build_system_prompt()
        sub_prompt = fb.build_system_prompt(subagent=True)
        check(len(sub_prompt) < len(main_prompt), "the child prompt is shorter",
              (len(sub_prompt), len(main_prompt)))
        check("SUB-AGENT" in sub_prompt and "no operator" in sub_prompt.lower()
              or "no operator" in sub_prompt,
              "it says there is no operator", sub_prompt[:200])
        check("You are a SUB-AGENT" in sub_prompt,
              "the child identity replaced the main-agent identity", sub_prompt[:260])
        check("put operator-owned decisions in `blockers`" in sub_prompt,
              "the child gets the blockers contract", sub_prompt[-800:])
        check("Never `ask_user` for permission" not in sub_prompt,
              "the parent permission rule did not survive into the child",
              sub_prompt[-800:])
        check("Keep the operator oriented" not in sub_prompt,
              "it drops the narration instruction")
        check("use `ask_user` and wait" not in sub_prompt,
              "it drops ask_user")
        check("Completion: you are executing ONE assignment" in sub_prompt,
              "it states the completion rule")
        check("verify your changes" in sub_prompt
              and "No, do not use ask_user" not in sub_prompt,
              "it keeps the core verification contract", sub_prompt[-400:])

        # ---- the child prompt carries no pointer to a block it does not carry -----------
        # `custom_block` is gated off for a child, and the hidden-tool inventory pointed at it
        # anyway ("the custom tools listed at the end of this prompt"), on every box with a
        # drop-in tool - a dead pointer in the one line that tells the model what it can call
        # (run 22, A-2026-10-07-57).
        fb.REGISTRY.custom["probe_tool"] = {"schema": {"type": "function", "function": {
            "name": "probe_tool", "description": "a drop-in probe",
            "parameters": {"type": "object", "properties": {}}}}}
        try:
            main_p = fb.build_system_prompt()
            sub_p = fb.build_system_prompt(subagent=True)
        finally:
            fb.REGISTRY.custom.pop("probe_tool", None)
        check("More tools on this box, by category" in main_p
              and "custom tools listed at the end of this prompt" in main_p,
              "the parent prompt carries the custom shelf and says so",
              main_p[-600:])
        check("More tools on this box, by category" not in sub_p,
              "the child prompt carries no custom shelf",
              "the child got a custom shelf")
        check("custom tools listed at the end" not in sub_p,
              "...and does not point at one",
              "the child prompt names a block it does not carry")
        check("Also on this box, not in your tool list" in sub_p,
              "the child still gets the hidden-name inventory",
              "the inventory line is gone")

        # ---- a child prompt makes no metadata request -----------------------------
        # The child's prompt is built BEFORE its cancel event is read. A probe there made a
        # stopped child wait for the endpoint's connect timeout (Windows CI: 17.7s against a
        # 5s check), so the profile comes from the window this thread already has.
        _probes = []
        _real_win = A._endpoint_window
        A._endpoint_window = lambda *a, **k: (_probes.append(1), 0)[1]
        try:
            fb.build_system_prompt(subagent=True, compact=A._prompt_profile(probe=False))
            _probed = bool(_probes)
        finally:
            A._endpoint_window = _real_win
        check(not _probed, "a child prompt is built without a metadata request", _probes)

        # ---- the child's TOOL LIST follows the ceiling it was minted under -------
        # A read-only child received every core schema and had the command refused at
        # call time: a wasted turn, and a list that advertised what it may not do.
        fb._SUB_CAPS["sub-1-1"] = "read"
        try:
            _ro = [x["function"]["name"] for x in fb.select_tool_schemas("sub-1-1")]
        finally:
            fb._SUB_CAPS.pop("sub-1-1", None)
        check("shell" not in _ro and "write_file" not in _ro and "execute_code" not in _ro,
              "a read-only child is not SENT the shell or write schemas", _ro)
        check("read_file" in _ro and "search_files" in _ro,
              "...and keeps the read tools its task needs", _ro)
        fb._SUB_CAPS["sub-1-2"] = "write"
        try:
            _wr = [x["function"]["name"] for x in fb.select_tool_schemas("sub-1-2")]
        finally:
            fb._SUB_CAPS.pop("sub-1-2", None)
        check("write_file" in _wr and "shell" not in _wr,
              "a write child gets the write tools but no command door", _wr)
        check("shell" in [x["function"]["name"] for x in fb.select_tool_schemas("main")],
              "the parent still gets its whole list")

        # ---- one child: context rides the prompt, budget and prompt go to run()
        seen = {}

        def fake_run(session_key, user_text, **kw):
            seen["text"] = user_text
            seen["kw"] = kw
            seen["caps"] = fb._SUB_CAPS.get(session_key)
            A.last_usage[session_key] = {"calls": 2, "prompt": 100, "completion": 20}
            return CONTRACT_ANSWER

        A.run = fake_run
        try:
            out = fb._run_delegate_one("check /var", "GOAL: be safe; CONTRACT: nobody else",
                                       None, 30, {"depth": 0, "model": "m0"})
        finally:
            A.run = real_run
        check("GOAL" in seen["text"] and "check /var" in seen["text"],
              "the shared context is prepended to the task", seen["text"][:120])
        check(seen["kw"].get("max_seconds") == 30.0,
              "the per-child wall clock is passed", seen["kw"].get("max_seconds"))
        check(seen["kw"].get("system_prompt") == sub_prompt,
              "the child gets the subagent prompt")
        check(seen["kw"].get("depth") == 1, "depth advances", seen["kw"].get("depth"))
        check(seen.get("caps") == "read",
              "...and the ceiling is on record for the session its tool list is built for",
              seen.get("caps"))
        check("sub-agent cost" in out and "2 call(s)" in out,
              "the cost line is attached", out[-200:])
        check("status ok" in out, "the typed result is rendered", out[:160])
        check(A.model_overrides == {} and "last_usage" in dir(A),
              "the child's model override is cleaned up", A.model_overrides)

        # ---- a crash still yields the typed shape
        def boom(session_key, user_text, **kw):
            raise RuntimeError("child exploded")

        A.run = boom
        try:
            out = fb._run_delegate_one("x", "", None, 5, {"depth": 0})
        finally:
            A.run = real_run
        check("RuntimeError" in out and "failed" in out.lower(),
              "a crashing child is reported, not raised", out[:200])

        # ---- a batch: ordered output, one worker per endpoint slot at most
        order = []

        def slow_run(session_key, user_text, **kw):
            order.append(user_text.split()[0])
            time.sleep(0.05)
            A.last_usage.pop(session_key, None)
            return CONTRACT_ANSWER

        A.run = slow_run
        try:
            out = fb._run_delegate_batch(
                [{"task": "alpha"}, {"task": "beta", "name": "B"},
                 {"task": "gamma"}], "shared context here", {"depth": 0})
        finally:
            A.run = real_run
        a, b, g = out.index("--- sub-agent 1/3"), out.index("--- sub-agent 2/3"), \
            out.index("--- sub-agent 3/3")
        check(a < b < g, "batch results come back in input order", (a, b, g))
        check("(B)" in out, "a named entry keeps its label", out[:200])
        check("shared context here" not in out,
              "the shared context is not echoed, only used", out[:200])

        # ---- bad batch entries are named, never half-run
        out = fb._run_delegate_batch([{"task": "ok"}, {"name": "no task"}], "", {"depth": 0})
        check(out.startswith("ERROR") and "tasks[1]" in out,
              "a malformed entry refuses the whole batch", out[:120])

        # ---- stacked callers: one gate, the box's slots between them all ---------
        # batch_workers sizes the BATCH pool; it does not serialize the calls. Two
        # delegate_task calls in one assistant turn run on two of those executor
        # threads, and each call used to size its OWN pool - two 2-task batches put
        # four children, four model requests, on a two-slot endpoint at once. The
        # gate is process-wide, so it also holds for a second lane that never sees
        # this one (two lanes delegating at once stacked the same way).
        real_slots = fb.endpoint_slots
        getattr(fb, "_DELEGATE_GATES", {}).clear()
        fb.endpoint_slots = lambda url: 2
        live = {"now": 0, "max": 0}
        live_lock = threading.Lock()
        start = threading.Barrier(2)
        errs = []

        def gated_run(session_key, user_text, **kw):
            with live_lock:
                live["now"] += 1
                live["max"] = max(live["max"], live["now"])
            time.sleep(0.15)
            with live_lock:
                live["now"] -= 1
            A.last_usage.pop(session_key, None)
            return CONTRACT_ANSWER

        def racer():
            start.wait()
            try:
                fb._run_delegate_batch([{"task": "one"}, {"task": "two"}], "",
                                       {"depth": 0})
            except Exception as e:                             # noqa: BLE001
                errs.append(repr(e))

        A.run = gated_run
        try:
            threads = []
            for _ in range(2):
                t = threading.Thread(target=racer, daemon=True)
                t.start()
                threads.append(t)
            for t in threads:
                t.join(timeout=15)
        finally:
            A.run = real_run
            fb.endpoint_slots = real_slots
        check(not errs, "both racing batches completed", errs)
        check(not [t for t in threads if t.is_alive()],
              "the racing batches finished", len([t for t in threads if t.is_alive()]))
        check(live["max"] <= 2,
              "two 2-task batches on a 2-slot box run at most 2 children at once",
              live["max"])
        check(live["max"] == 2, "...and both slots are actually used", live["max"])

        # ---- the tool door
        check(fb.tool_delegate_task({}, {"depth": 0}).startswith("ERROR"),
              "no task and no tasks is an ERROR")
        check(fb.tool_delegate_task({"task": "x"}, {"depth": 1}).startswith("ERROR"),
              "a grandchild is refused")

        # ---- tool_done is relayed to the parent's reporter
        seen_relay = []

        def tool_done(name, args, output, elapsed, src=None):
            seen_relay.append((name, src))

        relay = fb._relay_callbacks({"report": {"tool_done": tool_done}}, "sub:t")
        relay["progress_done_cb"]("shell", {}, "out", 1.0)
        check(seen_relay and seen_relay[0][1] == "sub:t",
              "the child's completed tool calls reach the parent lane", seen_relay)

        # Operator-only doors must not be handed to a sub-agent even under read/write tiers.
        fb._SUB_CAPS["sub-schema-check"] = "read"
        try:
            sub_names = {s["function"]["name"]
                         for s in fb.select_tool_schemas("sub-schema-check", disclose=False)}
            check("ask_user" not in sub_names and "render_ui" not in sub_names
                  and "send_file" not in sub_names,
                  "sub-agent schemas exclude operator-only doors", sorted(sub_names))
        finally:
            fb._SUB_CAPS.pop("sub-schema-check", None)

        # _run_delegate_one sizes its answer cap to the PARENT's window, not the child's.
        _saved_env_cache = getattr(fb.AGENT, "_envelope_cache", None)
        fb._PROMPT_ENV.window = 200000
        fb._PROMPT_ENV.source = "server"
        fb.AGENT._envelope_cache = {
            "window": 200000, "source": "server", "at": fb.now_mono(),
            "_thread": threading.get_ident(),
        }
        orig_run = fb.AGENT.run
        def _fake_child_run(k, *a, **kw):
            fb._PROMPT_ENV.window = 8192
            fb._PROMPT_ENV.source = "server"
            fb.AGENT._envelope_cache = {
                "window": 8192, "source": "server", "at": fb.now_mono(),
                "_thread": threading.get_ident(),
            }
            return "x" * 6000
        fb.AGENT.run = _fake_child_run
        try:
            res = fb._run_delegate_one("work", "", "", 30, {"session_key": "p-win"}, "read")
            check("x" * 5000 in res and "sub-agent answer trimmed" not in res,
                  "sub-agent render cap uses parent window captured before child ran",
                  len(res))
        finally:
            fb.AGENT.run = orig_run
            fb.AGENT._envelope_cache = _saved_env_cache

        # ---- v1.2.13: git-worktree isolated sub-agent ----------------------------
        import os as _os
        import subprocess as _sp
        _git_bin = shutil.which("git")
        if _git_bin:
            _repo = workdir / "wt-repo"
            _repo.mkdir()
            _g_env = {**_os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.com",
                      "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.com"}
            _sp.run([_git_bin, "init", "-q"], cwd=str(_repo), env=_g_env, check=True)
            (_repo / "app.txt").write_text("base\n", encoding="utf-8")
            _sp.run([_git_bin, "add", "app.txt"], cwd=str(_repo), env=_g_env, check=True)
            _sp.run([_git_bin, "commit", "-q", "-m", "init"], cwd=str(_repo), env=_g_env, check=True)

            _seen_wt = []
            _saved_run_wt = fb.AGENT.run

            def _wt_child_run(k, prompt, *a, **kw):
                for line in str(prompt).splitlines():
                    if "isolated git worktree" in line:
                        _seen_wt.append(line)
                # Extract the worktree path from the prompt and modify app.txt there
                import re as _re
                m = _re.search(r"isolated git worktree at (.+?) - ", str(prompt))
                if m:
                    p = Path(m.group(1).strip())
                    (p / "app.txt").write_text("base\nchild-change\n", encoding="utf-8")
                return "child finished in worktree"

            _saved_cwd = _os.getcwd()
            fb.AGENT.run = _wt_child_run
            try:
                _os.chdir(str(_repo))
                wt_out = fb._run_delegate_one("edit app.txt", "", "", 30,
                                              {"session_key": "p-wt"}, "full", worktree=True)
            finally:
                _os.chdir(_saved_cwd)
                fb.AGENT.run = _saved_run_wt

            check("child finished in worktree" in wt_out and "+child-change" in wt_out,
                  "worktree=True isolates child edits and returns their git diff",
                  wt_out[:240])
            check((_repo / "app.txt").read_text(encoding="utf-8") == "base\n",
                  "...leaving the parent working tree untouched",
                  (_repo / "app.txt").read_text(encoding="utf-8"))

        # ---- v1.2.15: KV-cache-sharing forked sub-agent ---------------------------
        _seen_fork = {}
        _saved_run_fk = fb.AGENT.run
        _saved_sub_m = fb.CONFIG["agent"].get("subagent_model")

        def _fork_child_run(k, prompt, *a, **kw):
            _seen_fork["system_prompt"] = kw.get("system_prompt")
            _seen_fork["initial_messages"] = kw.get("initial_messages")
            _seen_fork["model"] = fb.AGENT.model_overrides.get(k)
            return "forked analysis complete"

        fb.CONFIG["agent"]["subagent_model"] = "aux-other"
        fb.AGENT.run = _fork_child_run
        with fb._FORK_SNAPSHOTS_LOCK:
            fb._FORK_SNAPSHOTS["p-fork"] = {
                "system_prompt": "FROZEN PARENT SYSTEM PROMPT",
                "model": "main-parent",
                "messages": [
                    {"role": "user", "content": "inspect repo"},
                    {"role": "assistant", "content": "checked files"},
                ],
            }
        try:
            _parent_ctx = {
                "session_key": "p-fork",
                "model": "main-parent",
            }
            fk_out = fb._run_delegate_one("review findings", "", "ignored-override", 30,
                                          _parent_ctx, "read", fork=True)
        finally:
            with fb._FORK_SNAPSHOTS_LOCK:
                fb._FORK_SNAPSHOTS.pop("p-fork", None)
            fb.AGENT.run = _saved_run_fk
            fb.CONFIG["agent"]["subagent_model"] = _saved_sub_m

        check("forked analysis complete" in fk_out
              and _seen_fork.get("system_prompt") == "FROZEN PARENT SYSTEM PROMPT"
              and _seen_fork.get("model") == "main-parent"
              and len(_seen_fork.get("initial_messages") or []) == 2,
              "fork=True inherits parent system_prompt, model, and history prefix for KV cache",
              _seen_fork)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    print()
    if FAILS:
        print("%d check(s) failed" % len(FAILS))
        return 1
    print("all delegation checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
